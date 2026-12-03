"""Composición y presentación de gobernanza para CLI, panel local y Server.

Las tres superficies hacían la misma cuenta tres veces —una agregando trazas a
mano, otra reparseando el CSV de otro informe, otra casando patrones fnmatch por
su cuenta— y por eso podían discrepar. Aquí hay una sola composición del
servicio y un solo conjunto de presentadores; el dominio sigue sin saber que
existen HTTP, HTML ni CSV.

Dos invariantes que este módulo protege:

* El `AccessScope` se aplica **al construir el servicio**, envolviendo el puerto
  de lectura. Ninguna vista puede consultar por debajo de su alcance.
* Un backend caído se dice, no se rellena con ceros: cada presentador tiene una
  salida explícita de "no comprobable".
"""
from __future__ import annotations

import csv
import io
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Sequence
from urllib.parse import urlencode

from governance_ai.core.clock import SystemClock
from governance_ai.core.governance_config import (
    CentralConfigurationSource, LocalConfigurationSource,
)
from governance_ai.core.i18n import t as _t
from governance_ai.core.validation import parse_mapping_toml
from governance_ai.governance import budgets as budget_engine
from governance_ai.governance import mirror
from governance_ai.governance.access import (
    AccessScope, ScopedOutcomeSource, ScopedUsageSource,
)
from governance_ai.governance.mirror import MirrorEntry
from governance_ai.governance.models import (
    MISSING, BaselineImpactSnapshot, BudgetReport, BudgetState, CostSeries, Dimension, GovernanceSnapshot,
    PortfolioSnapshot, Scope, TicketImpact, TicketImpactSnapshot, UsageQuery,
    require_positive_int,
)
from governance_ai.governance.service import GovernanceService
from governance_ai.web import TableLink

#: Nombre público de cada dimensión en las URL y en la CLI.
DIMENSIONS = {dimension.value: dimension for dimension in Dimension}


def T(key: str, lang: str, **kw) -> str:
    return _t(key, lang, **kw)


# --- composición -------------------------------------------------------------
def _mapping(text: str | None, section: str, fallback: dict) -> dict:
    """Mapa central si el Server lo distribuye; el local si no hay nada central."""
    if text is None:
        return fallback
    return parse_mapping_toml(text, section)


def service(access: AccessScope | None = None, *, budgets_toml: str | None = None,
            policy_toml: str | None = None, identities_toml: str | None = None,
            teams_toml: str | None = None, central: bool = False,
            audit_sink=None, notification_sink=None, clock=None,
            source=None, outcome_source=None) -> GovernanceService:
    """Servicio compartido, ya recortado al alcance de quien pregunta.

    ``central=True`` usa los strings del Server aunque vengan vacíos: si la
    organización dice "sin presupuestos", el TOML local no debe colarse detrás.
    ``source`` existe para las pruebas herméticas, que inyectan una fuente falsa
    sin tocar la red.
    """
    if source is None:
        from governance_ai.langfuse.governance_source import LangfuseUsageSource
        from governance_ai.reporting import costs
        source = LangfuseUsageSource(
            identities=_mapping(identities_toml, "identities", costs.IDENTITIES),
            teams=_mapping(teams_toml, "teams", costs.TEAMS))
    if access is not None:
        source = ScopedUsageSource(source, access)
        if outcome_source is not None:
            outcome_source = ScopedOutcomeSource(outcome_source, access)
    configuration = (CentralConfigurationSource(budgets_toml, policy_toml)
                     if central else LocalConfigurationSource())
    return GovernanceService(source, configuration, clock or SystemClock(),
                             audit_sink=audit_sink,
                             notification_sink=notification_sink,
                             outcome_source=outcome_source)


# --- consultas ---------------------------------------------------------------
def now_utc() -> datetime:
    return SystemClock().now()


def query(*, days: int = 30, dimension: Dimension = Dimension.TICKET,
          scope: Scope = Scope(), observations: bool = False,
          now: datetime | None = None,
          timezone_name: str = "UTC", allow_aggregate: bool = False) -> UsageQuery:
    """Ventana móvil de ``days`` días hasta ahora.

    No tiene calendario —son 24 h por día, contadas hacia atrás—, así que la
    zona solo viaja con la consulta. El servicio la reemplaza por la de la
    configuración antes de evaluar, de modo que ninguna superficie decide por su
    cuenta en qué calendario vive la organización.
    """
    days = require_positive_int(days, name="days")
    moment = now or now_utc()
    return UsageQuery(
        start=moment - timedelta(days=days), end=moment,
        dimension=dimension, scope=scope, timezone_name=timezone_name,
        include_observations=observations or dimension is Dimension.MODEL,
        allow_aggregate=allow_aggregate)


def duration_days(value: timedelta | None) -> str:
    return "—" if value is None else f"{value.total_seconds() / 86400:.1f} d"


def format_money(amount: Decimal | float | None, *, currency: str = "USD", symbol: bool = True) -> str:
    """Formatea una cantidad monetaria con 4 decimales: '$1.2345' o 'USD 1.2345'."""
    if amount is None:
        return "—"
    val = float(amount)
    if symbol and currency == "USD":
        return f"${val:.4f}"
    return f"{currency} {val:.4f}"


def impact_summary_rows(snapshot: TicketImpactSnapshot, lang: str
                        ) -> list[list[object]]:
    """Filas compartidas con denominadores visibles; no afirma causalidad."""
    rows: list[list[object]] = []
    for summary in snapshot.summaries:
        completion = ("—" if summary.completion_rate is None
                      else f"{summary.completion_rate:.0%}")
        rows.append([
            T("srv.cohort_" + summary.cohort.value, lang),
            summary.tickets, summary.with_outcome, completion,
            duration_days(summary.cycle_time_avg), format_money(summary.ai_cost),
            summary.sessions, summary.guardrail_tickets,
        ])
    return rows


def impact_ticket_rows(snapshot: TicketImpactSnapshot, lang: str
                       ) -> list[list[object]]:
    return [[
        row.ticket, T("srv.cohort_" + row.cohort.value, lang),
        format_money(row.ai_cost), row.sessions, row.active_days,
        row.current_stage.value if row.current_stage else T("srv.no_outcome", lang),
        duration_days(row.cycle_time),
        row.reopenings if row.reopenings is not None else "—",
        len(row.guardrails),
    ] for row in snapshot.rows]


def impact_timeline_rows(row: TicketImpact) -> list[list[object]]:
    return [[event.timestamp.isoformat(), event.from_stage.value,
             event.to_stage.value, event.source_state or "—"]
            for event in row.transitions]


UNASSIGNED = "__unassigned__"


def portfolio_key(value: str | None) -> str:
    return value if value is not None else UNASSIGNED


def portfolio_rows(snapshot: PortfolioSnapshot, lang: str, *, base_href: str,
                   filters: dict[str, object]) -> list[list[object]]:
    """Filas navegables de portfolio con los filtros de la consulta intactos."""
    result = []
    for row in snapshot.rows:
        label = row.key or T("srv.unassigned", lang)
        params = {**filters, "by": snapshot.dimension.value,
                  "key": portfolio_key(row.key)}
        coverage = ("—" if row.outcome_coverage is None
                    else f"{row.outcome_coverage:.0%}")
        result.append([
            TableLink(label, f"{base_href}?{urlencode(params)}"),
            row.tickets, row.completed, coverage,
            duration_days(row.cycle_time_avg), format_money(row.ai_cost, symbol=False),
            row.sessions, row.reopenings, row.linked_defects,
            f"{row.no_ai} / {row.low} / {row.ai_heavy}",
            row.guardrail_tickets,
        ])
    return result


def portfolio_kpis(snapshot: PortfolioSnapshot, lang: str
                   ) -> list[tuple[str, object, str]]:
    tickets = sum(row.tickets for row in snapshot.rows)
    outcomes = sum(row.with_outcome for row in snapshot.rows)
    completed = sum(row.completed for row in snapshot.rows)
    cost = sum((row.ai_cost for row in snapshot.rows), Decimal("0"))
    coverage = "—" if not tickets else f"{outcomes / tickets:.0%}"
    return [
        (T("srv.items", lang), tickets, snapshot.dimension.value),
        (T("srv.throughput", lang), completed, ""),
        (T("srv.outcome_coverage", lang), coverage, f"{outcomes}/{tickets}"),
        (T("srv.cost_usd", lang), format_money(cost), "Langfuse"),
    ]


def decimal_text(value: Decimal | None, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:.2f}{suffix}"


def baseline_kpis(snapshot: BaselineImpactSnapshot, lang: str
                  ) -> list[tuple[str, object, str]]:
    value = snapshot.comparison
    if value is None:
        return []
    state = T("srv.evidence_" + value.state.value, lang)
    change = ("—" if value.observed_change_ratio is None
              else f"{value.observed_change_ratio:.1%}")
    return [
        (T("srv.evidence", lang), state,
         f"{value.current.n if value.current else 0}/{value.baseline.n if value.baseline else 0}"),
        (T("srv.observed_change", lang), change,
         T("srv.metric_" + value.config.metric.value, lang)),
        (T("srv.estimated_benefit", lang),
         decimal_text(value.estimated_benefit, " USD"),
         T("srv.requires_hourly_cost", lang)),
        (T("srv.estimated_net_benefit", lang),
         decimal_text(value.estimated_net_benefit, " USD"),
         T("srv.after_ai_cost", lang)),
    ]


def baseline_distribution_rows(snapshot: BaselineImpactSnapshot, lang: str
                               ) -> list[list[object]]:
    value = snapshot.comparison
    if value is None:
        return []
    result = []
    for label_key, distribution, total in (
        ("srv.current_sample", value.current, value.current_total),
        ("srv.baseline_sample", value.baseline, value.baseline_total),
    ):
        result.append([
            T(label_key, lang), distribution.n if distribution else 0, total,
            decimal_text(distribution.mean_hours if distribution else None, " h"),
            decimal_text(distribution.median_hours if distribution else None, " h"),
            decimal_text(distribution.standard_deviation_hours if distribution else None, " h"),
            ("—" if distribution is None else
             f"{distribution.minimum_hours:.2f}–{distribution.maximum_hours:.2f} h"),
        ])
    return result


def baseline_formula_rows(snapshot: BaselineImpactSnapshot, lang: str
                          ) -> list[list[object]]:
    value = snapshot.comparison
    if value is None:
        return []
    return [
        [T("srv.observed_difference", lang),
         decimal_text(value.observed_difference_hours, " h"),
         T("srv.formula_difference", lang)],
        [T("srv.observed_hours_saved", lang),
         decimal_text(value.observed_hours_saved, " h"),
         T("srv.formula_hours", lang)],
        [T("srv.estimated_benefit", lang),
         decimal_text(value.estimated_benefit, " USD"),
         T("srv.formula_benefit", lang)],
        [T("srv.ai_cost_current", lang),
         decimal_text(value.current_ai_cost, " USD"), "Langfuse"],
        [T("srv.estimated_net_benefit", lang),
         decimal_text(value.estimated_net_benefit, " USD"),
         T("srv.formula_net", lang)],
    ]


def baseline_warning_labels(snapshot: BaselineImpactSnapshot, lang: str) -> list[str]:
    if snapshot.comparison_error:
        return [T("srv.baseline_error_" + snapshot.comparison_error, lang)]
    if snapshot.comparison is None:
        return []
    return [T("srv.baseline_warning_" + code, lang)
            for code in snapshot.comparison.warnings]


def baseline_ticket_rows(snapshot: BaselineImpactSnapshot, lang: str, *,
                         impact_href: str, filters: dict[str, object]
                         ) -> list[list[object]]:
    metric = snapshot.comparison.config.metric.value if snapshot.comparison else "cycle_time"
    rows = []
    for sample_key, tickets in (("srv.current_sample", snapshot.current_tickets),
                                ("srv.baseline_sample", snapshot.baseline_tickets)):
        for row in tickets:
            duration = getattr(row, metric)
            rows.append([
                T(sample_key, lang),
                TableLink(row.ticket, f"{impact_href}?{urlencode({**filters, 'ticket': row.ticket})}"),
                row.scope.team or "—", row.issue_type or "—",
                duration_days(duration), format_money(row.ai_cost),
                "—" if row.estimate is None else str(row.estimate),
            ])
    return rows


def portfolio_ticket_rows(snapshot: PortfolioSnapshot, lang: str, *,
                          selected_key: str, impact_href: str,
                          filters: dict[str, object]) -> list[list[object]]:
    """Drill-down del rollup seleccionado hacia el detalle de ticket."""
    if not selected_key:
        return []
    wanted = None if selected_key == UNASSIGNED else selected_key
    rows = [row for row in snapshot.tickets
            if row.scope.value(snapshot.dimension) == wanted]
    return [[
        TableLink(row.ticket, f"{impact_href}?{urlencode({**filters, 'ticket': row.ticket})}"),
        T("srv.cohort_" + row.cohort.value, lang),
        format_money(row.ai_cost, symbol=False), row.sessions,
        row.current_stage.value if row.current_stage else T("srv.no_outcome", lang),
        duration_days(row.cycle_time), len(row.guardrails),
    ] for row in rows]


def month_query(*, dimension: Dimension = Dimension.TICKET,
                now: datetime | None = None,
                timezone_name: str = "UTC") -> UsageQuery:
    """Mes natural en curso, ``[día 1, ahora)``, en la zona configurada.

    Aquí la zona sí cambia la ventana: el día 1 de la organización no tiene por
    qué ser el día 1 en UTC.
    """
    moment = now or now_utc()
    where = budget_engine.zone(timezone_name)
    first = moment.astimezone(where).date().replace(day=1)
    start = datetime.combine(first, time.min, tzinfo=where).astimezone(timezone.utc)
    return UsageQuery(start=start, end=moment, dimension=dimension,
                      timezone_name=timezone_name)


def mirrors(*, days: int = 30, prefixes: Sequence[str] | None = None,
            svc: GovernanceService | None = None,
            now: datetime | None = None
            ) -> tuple[GovernanceSnapshot, tuple[MirrorEntry, ...]]:
    """Espejos del periodo, medidos por el servicio compartido.

    Devuelve también el snapshot para que quien escriba pueda distinguir "no hay
    gasto" de "no se pudo medir": son la misma lista vacía y desenlaces opuestos.
    """
    svc = svc if svc is not None else service()
    window = query(days=days, dimension=Dimension.TICKET, now=now)
    # Una sola lectura para las dos cosas: el coste que va en el comentario y el
    # estado del presupuesto que lo acompaña deben venir del mismo instante.
    snapshot, report = svc.snapshot_with_budgets(window)
    return snapshot, mirror.entries(snapshot, report.evaluations, prefixes=prefixes)


# --- presentadores -----------------------------------------------------------
def unverifiable(reason: str | None, lang: str) -> str:
    return T("gov.unverifiable", lang, error=reason or "")


def budget_lines(report: BudgetReport, lang: str) -> list[str]:
    """Una línea por clave con gasto: dentro, superado, sin presupuesto o desconocido."""
    lines: dict[str, str] = {}
    for evaluation in report.evaluations:
        spent, limit = float(evaluation.observed), float(evaluation.limit)
        if evaluation.state is BudgetState.UNKNOWN:
            lines[evaluation.key] = unverifiable(evaluation.detail, lang)
            continue
        if evaluation.state is BudgetState.INVALID_CONFIG:
            lines[evaluation.key] = T("gov.rule_invalid", lang, rule=evaluation.rule.id,
                                      detail=evaluation.detail or "")
            continue
        key = ("cli.over_budget" if evaluation.state is BudgetState.EXCEEDED
               else "cli.in_budget")
        lines[evaluation.key] = T(key, lang, t=evaluation.key, spent=spent,
                                  limit=limit, pct=spent / limit if limit else 1.0)
    for key, observed in report.unbudgeted:
        lines.setdefault(key, T("cli.no_budget", lang, t=key, spent=float(observed)))
    return [lines[key] for key in sorted(lines)]


def budget_text(svc: GovernanceService, *, days: int = 30, lang: str = "es",
                now: datetime | None = None, scope: Scope = Scope()) -> str:
    """Estado de todos los presupuestos por ticket contra el gasto medido."""
    configuration = svc.configuration
    if not any(rule.enabled and rule.dimension is Dimension.TICKET
               for rule in configuration.budgets):
        return T("cli.no_budgets_file", lang)
    report = svc.budget_report(query(days=days, now=now, scope=scope),
                               keys=[scope.ticket] if scope.ticket else None,
                               dimension=Dimension.TICKET,
                               missing_label=MISSING)
    if report.degraded:
        return unverifiable(report.degraded_reason, lang)
    return "\n".join(budget_lines(report, lang)) or T("srv.no_data", lang)


def project_budget_text(svc: GovernanceService, access: AccessScope, *,
                        days: int = 30, lang: str = "es",
                        now: datetime | None = None) -> str:
    """Gasto de cada proyecto del cliente contra el límite acordado."""
    if not access.prefixes:
        return T("srv.no_projects", lang)
    report = svc.budget_report(query(days=days, dimension=Dimension.PROJECT, now=now),
                               keys=list(access.prefixes), dimension=Dimension.PROJECT)
    if report.degraded:
        return unverifiable(report.degraded_reason, lang)
    observed = {key: amount for key, amount in report.unbudgeted}
    rules = {}
    for evaluation in report.evaluations:
        observed[evaluation.key] = evaluation.observed
        rules[evaluation.key] = evaluation.rule

    lines = []
    for prefix in access.prefixes:
        spent = float(observed.get(prefix, Decimal(0)))
        rule = rules.get(prefix)
        if rule is None:
            # Un presupuesto acordado suele estar declarado sobre tickets
            # ("GOV-*"), no sobre el proyecto. Se le pregunta al dominio qué
            # regla gobernaría un ticket de ese proyecto en lugar de volver a
            # casar patrones aquí.
            rule = next((item for item in svc.governing_rules(
                Scope(project=prefix, ticket=f"{prefix}-1"))
                if item.dimension is Dimension.TICKET), None)
        if rule is None:
            lines.append(T("srv.budget_none", lang, prefix=prefix, spent=spent))
            continue
        limit = float(rule.limit)
        lines.append(T("srv.budget_agreed", lang, prefix=prefix, spent=spent,
                       limit=limit, pct=spent / limit if limit else 1.0))
    return "\n".join(lines)


def forecast_text(svc: GovernanceService, *, days: int = 7, lang: str = "es",
                  now: datetime | None = None) -> str:
    """Proyección de fin de mes con las mismas cadenas que la CLI histórica."""
    snapshot = svc.snapshot(query(days=days, now=now))
    if snapshot.degraded:
        return unverifiable(snapshot.degraded_reason, lang)
    projection = snapshot.forecast
    moment = now or now_utc()
    lines = [
        T("cli.last_seven", lang, total=float(projection.observed_cost),
          rate=float(projection.burn_rate)),
        T("cli.month_projection", lang, projected=float(projection.projected_cost),
          days=projection.days_in_month, month=moment.strftime("%Y-%m")),
    ]
    fraction = projection.limit_fraction
    if fraction is not None:
        status = T("cli.would_exceed" if fraction > 1 else "cli.within_budget", lang)
        lines.append(T("cli.budget_projection", lang,
                       monthly=float(projection.monthly_limit), pct=fraction,
                       status=status))
    return "\n".join(lines)


def cache_text(svc: GovernanceService, *, days: int = 7, lang: str = "es",
               now: datetime | None = None) -> str:
    """Cuánta entrada vino de caché. No promete ahorro: la tarifa no es nuestra."""
    snapshot = svc.snapshot(query(days=days, dimension=Dimension.MODEL, now=now))
    if snapshot.degraded:
        return unverifiable(snapshot.degraded_reason, lang)
    cache = snapshot.cache
    if not cache.total_input:
        return T("cli.no_input_tokens", lang, days=days)
    return "\n".join([
        T("cli.input_total", lang, total=cache.total_input, days=days),
        T("cli.from_cache", lang, cached=cache.cache_read_tokens, pct=cache.ratio),
        T("cli.full_rate", lang, tokens=cache.input_tokens),
        T("cli.cache_note", lang),
    ])


def rule_lines(svc: GovernanceService, lang: str) -> list[str]:
    """Qué reglas están vigentes, para que un incumplimiento sea explicable."""
    configuration = svc.configuration
    lines = [
        T("gov.rule_row", lang, id=rule.id, scope=rule.dimension.value,
          match=rule.match, limit=float(rule.limit), period=rule.period.value)
        for rule in configuration.budgets if rule.enabled and not rule.invalid_reason
    ]
    return lines or [T("gov.no_rules", lang)]


def violation_lines(snapshot: GovernanceSnapshot, lang: str) -> list[str]:
    if snapshot.degraded:
        return [unverifiable(snapshot.degraded_reason, lang)]
    if not snapshot.violations:
        return [T("gov.no_violations", lang)]
    return [
        T("gov.rule_row", lang, id=violation.rule_id or violation.code,
          scope=next(iter(violation.scope.as_dict().values()), "organization"),
          match=violation.code, limit=float(violation.limit or 0),
          period=violation.period.value if violation.period else "range")
        for violation in snapshot.violations
    ]


def spend_line(snapshot: GovernanceSnapshot, query_: UsageQuery, lang: str) -> str:
    """Cuánto se gastó en la ventana consultada, con la ventana a la vista.

    El total sin los días al lado invita a compararlo con otro periodo distinto.
    """
    return T("gov.spend", lang) + ": " + T(
        "gov.spend_total", lang, total=float(snapshot.total_cost),
        days=query_.measured_days, traces=snapshot.traces)


def decision_lines(decision) -> list[str]:
    """La decisión tal cual la aplicaría el launcher, sin traducir.

    Son códigos de razón e identificadores de regla: quien depura una política
    necesita el término exacto que aparece en el TOML y en la auditoría, no su
    versión localizada.
    """
    lines = [
        f"action: {decision.action.value}",
        f"reason_codes: {', '.join(decision.reason_codes) or '-'}",
        f"rules: {', '.join(decision.rule_ids) or '-'}",
    ]
    if decision.effective_model:
        lines.append(f"model: {decision.effective_model}")
    import json as _json
    lines += ["  " + _json.dumps(row, ensure_ascii=False)
              for row in decision.explain()]
    return lines


#: Etiqueta visible de cada dimensión cuando falta la atribución. El dominio
#: devuelve ``None``; la palabra la decide la presentación.
MISSING_LABEL = {
    Dimension.TICKET: "untracked",
    Dimension.USER: "<sin-usuario>",
    Dimension.TEAM: "<sin-equipo>",
    Dimension.EPIC: "<sin-epic>",
    Dimension.PROJECT: "<sin-proyecto>",
}

#: Título de columna por dimensión, y qué se enseña como contexto de cada fila.
_COLUMN = {Dimension.USER: "cli.user", Dimension.TEAM: "cli.team",
           Dimension.EPIC: "cli.epic", Dimension.TICKET: "cli.ticket"}


def context_of_row(row, *, missing_label: str = "-") -> list[str]:
    """Valores de contexto ordenados para una fila del snapshot de gobernanza."""
    return sorted(value if value is not None else missing_label
                  for value in row.context)


def label_of(key: str | None, dimension: Dimension, lang: str) -> str:
    if key is not None:
        return key
    if dimension is Dimension.MODEL:
        return T("cli.no_model", lang)
    return MISSING_LABEL.get(dimension, "untracked")


def table_lines(snapshot: GovernanceSnapshot, *, dimension: Dimension, lang: str,
                days: int, ticket: str | None = None,
                unit_limit: int | None = None) -> list[str]:
    """La tabla histórica de coste, ahora con un solo autor.

    La escribían por separado la CLI y el informe semanal, así que un cambio de
    columna en una dejaba a la otra contando distinto. El texto se conserva
    literal: lo leen scripts y capturas de pantalla que no se van a reescribir.
    """
    if snapshot.degraded:
        return [unverifiable(snapshot.degraded_reason, lang)]
    if not snapshot.rows:
        return [T("cli.no_traces", lang, days=days,
                  suffix=(T("cli.for_ticket", lang, ticket=ticket) if ticket else ""))]

    by_user = dimension is Dimension.USER
    context_missing = "untracked" if by_user else "-"

    def context_of(row):
        return context_of_row(row, missing_label=context_missing)

    label = T(_COLUMN.get(dimension, "cli.ticket"), lang)
    ctx = T("cli.tickets" if by_user else "cli.devs", lang)
    lines = [f"{label:<28} {T('cli.cost', lang):>11} {T('cli.traces', lang):>8} "
             f"{T('cli.obs', lang):>6}  {ctx}"]
    for row in snapshot.rows:
        lines.append(f"{label_of(row.key, dimension, lang):<28} "
                     f"{float(row.cost):>11.4f} {row.traces:>8} {row.observations:>6}  "
                     f"{', '.join(context_of(row)) or '-'}")
    lines.append("")
    lines.append(T("cli.total", lang, total=float(snapshot.total_cost),
                   traces=snapshot.traces, obs=snapshot.observations,
                   units=snapshot.units.units, pct=snapshot.units.window_fraction,
                   limit=snapshot.units.monthly_limit or unit_limit or 0, days=days))
    lines.append(T("cli.units_note", lang))
    untracked = (snapshot.coverage.fraction(Dimension.TICKET)
                 if dimension is Dimension.TICKET else 0.0)
    if untracked:
        lines.append(T("cli.untracked", lang, pct=untracked))
    return lines


def model_table_lines(snapshot: GovernanceSnapshot, *, lang: str,
                      days: int) -> list[str]:
    """Coste y tokens por modelo. Sin trazas: una traza usa varios modelos."""
    if snapshot.degraded:
        return [unverifiable(snapshot.degraded_reason, lang)]
    lines = [f"{T('cli.model', lang):<32} {T('cli.cost', lang):>11} "
             f"{T('cli.tokens', lang):>12}"]
    for row in snapshot.rows:
        lines.append(f"{label_of(row.key, Dimension.MODEL, lang):<32} "
                     f"{float(row.cost):>11.4f} {row.total_tokens:>12}")
    lines.append("")
    lines.append(T("cli.model_total", lang, total=float(snapshot.total_cost),
                   days=days))
    return lines


def csv_cell(value: object) -> object:
    """Neutraliza texto que las hojas de cálculo pueden ejecutar como fórmula."""
    if isinstance(value, str) and value.lstrip(" \t").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def render_csv(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    """Genera CSV seguro contra inyección de fórmulas con terminador LF."""
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(tuple(headers))
    for row in rows:
        writer.writerow(tuple(csv_cell(val) for val in row))
    return output.getvalue().rstrip("\n")


def rows_csv(snapshot: GovernanceSnapshot, *, header: str = "ticket,coste_usd,trazas"
             ) -> str:
    """CSV mínimo de la vista de cliente: clave, coste y trazas. Sin personas."""
    return render_csv(
        header.split(","),
        ((row.key or MISSING, f"{float(row.cost):.6f}", row.traces) for row in snapshot.rows),
    )


def client_csv(svc: GovernanceService, access: AccessScope, *, days: int = 30,
               lang: str = "es", now: datetime | None = None) -> str:
    if access.sees_nothing:
        return T("srv.no_project_data", lang)
    snapshot = svc.snapshot(query(days=days, now=now))
    if snapshot.degraded:
        return unverifiable(snapshot.degraded_reason, lang)
    if not snapshot.rows:
        return T("srv.no_project_data", lang)
    return rows_csv(snapshot)


def cost_series(svc: GovernanceService, *, weeks: int = 8, bucket: str = "week",
                now: datetime | None = None) -> CostSeries:
    return svc.series(query(days=weeks * 7, now=now), bucket=bucket)


__all__ = [
    "DIMENSIONS", "MISSING_LABEL", "budget_lines", "budget_text", "cache_text",
    "client_csv", "cost_series", "decision_lines", "forecast_text", "label_of",
    "mirrors", "model_table_lines", "month_query", "now_utc", "project_budget_text",
    "query",
    "csv_cell", "rows_csv", "rule_lines", "service", "spend_line", "table_lines",
    "unverifiable", "violation_lines",
]
