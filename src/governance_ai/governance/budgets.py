"""Motor de presupuestos: qué reglas aplican, sobre qué gasto y con qué estado.

Puro y determinista. Recibe registros ya normalizados y reglas ya validadas, y
devuelve una evaluación por regla aplicable. No lee ficheros, no consulta red y
no traduce nada: los estados son códigos, no frases.

Tres decisiones que conviene no perder de vista:

* **Todas las reglas aplicables se evalúan**, no solo la más específica. Un
  ticket puede estar dentro de su límite y a la vez reventar el de su proyecto;
  ocultar la segunda sería mentir. La especificidad solo desempata reglas de la
  *misma* dimensión y clave.
* **Un límite cero es un límite**, no una regla desactivada: cualquier gasto por
  encima de cero lo supera y el porcentaje no se calcula dividiendo por cero.
* **Sin datos no hay veredicto.** Un backend caído produce ``unknown``, jamás un
  ``ok`` optimista.
"""
from __future__ import annotations

import fnmatch
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from typing import Sequence

from governance_ai.governance.analytics import split_grain, total_cost, zone
from governance_ai.governance.models import (
    ZERO, BudgetEvaluation, BudgetRule, BudgetState, Dimension,
    GovernanceConfiguration, Period, Scope, Severity, UsageRecord, Violation,
    rule_rank,
)


def _midnight(day: date, where: tzinfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=where).astimezone(timezone.utc)


def period_window(period: Period, now: datetime,
                  fallback: tuple[datetime, datetime],
                  timezone_name: str = "UTC") -> tuple[datetime, datetime]:
    """Ventana ``[inicio, fin)`` del periodo que contiene a ``now``.

    ``range`` no tiene calendario propio: usa la ventana que el usuario pidió.
    Eso es lo que hace honesto un presupuesto legacy evaluado con ``--days 7``.

    El resto sí son periodos de calendario, y el calendario es el de la zona que
    la organización declaró: a las 22:30Z de un 10 de agosto en Madrid ya es el
    día 11, y cortar en UTC le habría cargado ese gasto al día anterior. Los
    límites se calculan sobre la fecha local y se devuelven en UTC, que es lo
    único que se compara. Se opera con fechas y no sumando ``timedelta`` al
    instante local a propósito: el día del cambio de hora dura 23 o 25 horas y
    la resta dejaría una hora de gasto sin periodo al que pertenecer.
    """
    if period is Period.RANGE:
        return fallback
    where = zone(timezone_name)
    today = now.astimezone(where).date()
    if period is Period.DAILY:
        return _midnight(today, where), _midnight(today + timedelta(days=1), where)
    if period is Period.WEEKLY:
        monday = today - timedelta(days=today.weekday())
        return _midnight(monday, where), _midnight(monday + timedelta(days=7), where)
    first = today.replace(day=1)
    following = (first.replace(year=first.year + 1, month=1) if first.month == 12
                 else first.replace(month=first.month + 1))
    return _midnight(first, where), _midnight(following, where)


def rule_matches(rule: BudgetRule, key: str | None) -> bool:
    """La organización siempre casa; el resto exige clave y patrón fnmatch."""
    if rule.dimension is Dimension.ORGANIZATION:
        return True
    if key is None:
        # Sin atribución no se puede afirmar que una regla de ticket aplique.
        return False
    # ``fnmatch`` aplica ``os.path.normcase`` y por tanto cambia de semántica
    # entre Windows y POSIX. Los IDs de gobierno no son rutas: una misma
    # configuración debe casar exactamente igual en todas las plataformas.
    return fnmatch.fnmatchcase(key, rule.match)


def applicable(rules: Sequence[BudgetRule], scope: Scope) -> tuple[BudgetRule, ...]:
    """Reglas habilitadas y válidas que casan con algún eje del scope."""
    found = []
    for rule in rules:
        if not rule.enabled or rule.invalid_reason:
            continue
        if rule_matches(rule, scope.value(rule.dimension)):
            found.append(rule)
    return tuple(found)


def winning(rules: Sequence[BudgetRule]) -> tuple[BudgetRule, ...]:
    """Una sola regla por dimensión: mayor prioridad, luego más específica.

    El desempate final es el id, para que dos ejecuciones con la misma
    configuración elijan siempre la misma regla.
    """
    best: dict[Dimension, BudgetRule] = {}
    for rule in rules:
        current = best.get(rule.dimension)
        if current is None or _rank(rule) > _rank(current):
            best[rule.dimension] = rule
    return tuple(best[dimension] for dimension in Dimension if dimension in best)


_rank = rule_rank


def _state(observed: Decimal, rule: BudgetRule
           ) -> tuple[BudgetState, float | None, float | None]:
    if rule.limit <= ZERO:
        # Un techo de cero no admite porcentaje: o hay gasto o no lo hay.
        if observed > ZERO:
            return BudgetState.EXCEEDED, None, None
        return BudgetState.OK, None, None
    fraction = float(observed / rule.limit)
    if observed > rule.limit:
        return BudgetState.EXCEEDED, fraction, None
    for threshold in sorted(rule.warn_at, reverse=True):
        if fraction >= threshold:
            return BudgetState.WARNING, fraction, threshold
    return BudgetState.OK, fraction, None


def observed_cost(records: Sequence[UsageRecord], rule: BudgetRule,
                  scope: Scope, window: tuple[datetime, datetime]) -> Decimal:
    """Gasto del periodo para la clave que la regla vigila.

    Asigna el dinero por el tiempo de observación. Si una traza tiene
    observaciones, se suman sus observaciones en la ventana; si no tiene
    observaciones, se usa el registro de traza.
    """
    start, end = window
    key = scope.value(rule.dimension)
    traces, observations = split_grain(records)
    obs_by_trace = {r.trace_id for r in observations}
    if rule.dimension is Dimension.MODEL:
        candidates = observations
    else:
        candidates = [
            *observations,
            *(t for t in traces if t.trace_id not in obs_by_trace),
        ]
    selected = []
    for record in candidates:
        if not (start <= record.timestamp < end):
            continue
        if rule.dimension is not Dimension.ORGANIZATION:
            if record.scope.value(rule.dimension) != key:
                continue
        selected.append(record)
    return total_cost(selected)


def evaluate(records: Sequence[UsageRecord], configuration: GovernanceConfiguration,
             scope: Scope, *, now: datetime,
             window: tuple[datetime, datetime],
             read_window: tuple[datetime, datetime] | None = None,
             degraded: bool = False) -> tuple[BudgetEvaluation, ...]:
    """Evalúa todos los límites jerárquicos aplicables al scope dado."""
    if not configuration.valid:
        return tuple(
            BudgetEvaluation(rule=rule, key=scope.value(rule.dimension) or "*",
                             observed=ZERO, state=BudgetState.INVALID_CONFIG,
                             detail="; ".join(configuration.errors))
            for rule in winning(configuration.budgets))

    evaluations = []
    covered_start = read_window[0] if read_window is not None else window[0]
    for rule in winning(applicable(configuration.budgets, scope)):
        key = scope.value(rule.dimension) or "*"
        if degraded:
            evaluations.append(BudgetEvaluation(
                rule=rule, key=key, observed=ZERO, state=BudgetState.UNKNOWN,
                detail="backend no disponible"))
            continue
        p_window = period_window(rule.period, now, window,
                                 configuration.timezone_name)
        if rule.period is not Period.RANGE and covered_start > p_window[0]:
            evaluations.append(BudgetEvaluation(
                rule=rule, key=key, observed=ZERO, state=BudgetState.UNKNOWN,
                detail="cobertura incompleta para el periodo"))
            continue
        spent = observed_cost(records, rule, scope, p_window)
        state, percentage, threshold = _state(spent, rule)
        evaluations.append(BudgetEvaluation(
            rule=rule, key=key, observed=spent, state=state,
            percentage=percentage, threshold=threshold))
    return tuple(evaluations)


def evaluate_rows(records: Sequence[UsageRecord],
                  configuration: GovernanceConfiguration, dimension: Dimension,
                  keys: Sequence[str | None], *, now: datetime,
                  window: tuple[datetime, datetime],
                  read_window: tuple[datetime, datetime] | None = None,
                  degraded: bool = False) -> tuple[BudgetEvaluation, ...]:
    """Evalúa una misma dimensión sobre muchas claves en una sola pasada.

    Es lo que necesita ``govai budget --all``: una lista de tickets, cada uno
    contra la regla que le corresponde, sin releer la fuente por ticket.
    """
    evaluations = []
    for key in keys:
        scope = Scope().with_dimension(dimension, key)
        for evaluation in evaluate(records, configuration, scope, now=now,
                                   window=window, read_window=read_window,
                                   degraded=degraded):
            if evaluation.rule.dimension is dimension:
                evaluations.append(evaluation)
    return tuple(evaluations)


SEVERITY = {
    BudgetState.EXCEEDED: Severity.CRITICAL,
    BudgetState.WARNING: Severity.WARNING,
    BudgetState.UNKNOWN: Severity.WARNING,
    BudgetState.INVALID_CONFIG: Severity.CRITICAL,
}

CODE = {
    BudgetState.EXCEEDED: "budget_exceeded",
    BudgetState.WARNING: "budget_warning",
    BudgetState.UNKNOWN: "budget_unknown",
    BudgetState.INVALID_CONFIG: "budget_invalid_config",
}


def violations(evaluations: Sequence[BudgetEvaluation]) -> tuple[Violation, ...]:
    """Solo lo que merece atención; ``ok`` no es un hallazgo."""
    found = []
    for evaluation in evaluations:
        if evaluation.state is BudgetState.OK:
            continue
        found.append(Violation(
            code=CODE[evaluation.state],
            severity=SEVERITY[evaluation.state],
            rule_id=evaluation.rule.id,
            scope=Scope().with_dimension(evaluation.rule.dimension,
                                         evaluation.key if evaluation.key != "*" else None),
            observed=evaluation.observed,
            limit=evaluation.rule.limit,
            percentage=evaluation.percentage,
            period=evaluation.rule.period,
            detail=evaluation.detail,
        ))
    return tuple(found)


__all__ = [
    "CODE", "SEVERITY", "applicable", "evaluate", "evaluate_rows", "observed_cost",
    "period_window", "rule_matches", "violations", "winning", "zone",
]
