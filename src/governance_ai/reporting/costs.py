#!/usr/bin/env python3
"""governance_ai.reporting.costs — presenter del snapshot de gobernanza.

Responde "¿cuánto costó PROJ-123?" desde la terminal. Complementa el dashboard
nativo de Langfuse; no lo sustituye.

Desde la extracción del dominio (ADR-002) este módulo **no calcula**: pide un
`GovernanceSnapshot` a `GovernanceService` y lo renderiza en tabla, CSV o JSON.
La agregación, la cobertura, la caché, las unidades y el forecast viven en
`governance/analytics.py`, y la lectura de Langfuse en
`langfuse/governance_source.py`.

Uso:
    scripts/cost-by-ticket.py                 # todos los tickets, últimos 30 días
    scripts/cost-by-ticket.py GOV-42          # solo ese ticket
    scripts/cost-by-ticket.py --days 7
"""
import argparse
import json
import os
import sys
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Mapping

from governance_ai.core.platform import langfuse_host, reconfigure_utf8
from governance_ai.reporting.capture import (
    capture_run, make_report_error_handler,
)

reconfigure_utf8()

HOST = langfuse_host()

from governance_ai.core.clock import SystemClock
from governance_ai.core.governance_config import (
    CentralConfigurationSource, LocalConfigurationSource,
    monthly_unit_limit as _unit_limit)
from governance_ai.core.i18n import detect as _detect, t as _t
from governance_ai.core.validation import (
    load_mapping_file, parse_mapping_toml, positive_int,
)
from governance_ai.governance import Dimension, Scope, UsageQuery
from governance_ai.governance.models import require_positive_int
from governance_ai.governance.serialization import snapshot_dict
from governance_ai.governance.service import GovernanceService
from governance_ai.langfuse import backend
from governance_ai.langfuse.governance_source import LangfuseUsageSource


@dataclass(frozen=True, slots=True)
class Presentation:
    """Idioma y mapas con los que se renderiza *esta* llamada.

    Antes eran cuatro globales mutables que `capture` reasignaba y restauraba.
    Aunque el lock evitaba la carrera, cualquier lectura del módulo durante la
    llamada veía la configuración de otro: un informe del Server podía cambiar,
    por un instante, lo que veía el resto del proceso. Ahora es un valor
    inmutable en un `ContextVar`, así que cada hilo o tarea lleva el suyo.
    """

    lang: str
    identities: Mapping[str, str] = field(default_factory=dict)
    teams: Mapping[str, str] = field(default_factory=dict)
    #: Presupuestos centrales del Server. ``None`` = usar el TOML local.
    budgets: str | None = None


_CONTEXT: ContextVar[Presentation | None] = ContextVar("govai_presentation",
                                                       default=None)


def context() -> Presentation:
    """Contexto activo; el de por defecto se lee del entorno una sola vez."""
    active = _CONTEXT.get()
    if active is not None:
        return active
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = Presentation(lang=_detect(""), identities=_load_identities(),
                                teams=_load_teams())
    return _DEFAULT


_DEFAULT: Presentation | None = None


def __getattr__(name: str):
    """`costs.LANG`/`IDENTITIES`/`TEAMS`/`BUDGETS` siguen leyéndose desde fuera.

    Son de solo lectura: quien quiera cambiarlos usa `capture`, que abre un
    contexto acotado en lugar de reasignar estado del módulo.
    """
    field_of = {"LANG": "lang", "IDENTITIES": "identities", "TEAMS": "teams",
                "BUDGETS": "budgets"}.get(name)
    if field_of is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(context(), field_of)


from governance_ai.reporting.governance_views import MISSING_LABEL, context_of_row

MODE_DIMENSION = {"ticket": Dimension.TICKET, "user": Dimension.USER,
                  "team": Dimension.TEAM, "epic": Dimension.EPIC,
                  "model": Dimension.MODEL}


def T(key, **kw):
    return _t(key, context().lang, **kw)


_mapping_from_toml = parse_mapping_toml


def capture(argv: list[str] | None = None, *, lang: str | None = None,
            identities_toml: str | None = None, teams_toml: str | None = None,
            budgets_toml: str | None = None) -> tuple[int, str]:
    """Run the CLI renderer in-process and capture its stable textual contract.

    ``budgets_toml`` es la configuración que distribuye el Server. Antes viajaba
    escribiéndola en un fichero temporal y apuntando ``GOVAI_BUDGETS`` a él
    durante la llamada: eso hacía que un informe del Server pudiera cambiar, por
    un instante, la configuración que veía cualquier otro hilo del proceso. Ahora
    se pasa como valor, igual que identidades y equipos.

    El lock sigue existiendo, pero ya solo por `redirect_stdout`: la salida
    estándar es del proceso entero y dos capturas simultáneas se entrelazarían.
    La configuración vive en un `ContextVar` y no necesita exclusión.
    """
    try:
        presentation = context()
        if lang:
            presentation = replace(presentation, lang=_detect(lang))
        if identities_toml is not None:
            presentation = replace(
                presentation, identities=_mapping_from_toml(identities_toml, "identities"))
        if teams_toml is not None:
            presentation = replace(
                presentation, teams=_mapping_from_toml(teams_toml, "teams"))
        presentation = replace(presentation, budgets=budgets_toml)
    except (OSError, TimeoutError, UnicodeError, ValueError) as exc:
        message = _t("cli.report_unavailable", _detect(lang or "")).format(error=str(exc))
        return 1, message
    token = _CONTEXT.set(presentation)
    try:
        return capture_run(main, argv, on_error=make_report_error_handler(T))
    finally:
        _CONTEXT.reset(token)


def monthly_unit_limit() -> int:
    """Límite configurable; el default conservador no sustituye el contrato real."""
    return _unit_limit()


def _load_identities() -> dict:
    """Mismo mapa que usa el proxy (O5); aquí cubre además las trazas históricas."""
    return load_mapping_file("GOVAI_IDENTITIES", "identities.toml", "identities")


def _load_teams() -> dict:
    """PHASE3 E2: email canónico -> equipo, en teams.toml junto al env."""
    return load_mapping_file("GOVAI_TEAMS", "teams.toml", "teams")


def canon_user(uid) -> str:
    identities = context().identities
    return identities.get(uid, uid) if uid else uid


def _auth() -> str:
    """Valida credenciales con mensaje claro; el acceso real vive en el backend."""
    for var in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        if not os.environ.get(var):
            sys.exit(f"falta {var} en el entorno")
    return backend.auth()


def fetch_traces(auth_unused: str, since):
    """Compat: delega en el seam del backend (PHASE6 P-1)."""
    import urllib.error
    try:
        yield from backend.traces(since=since)
    except urllib.error.HTTPError as e:
        sys.exit(f"Langfuse HTTP {e.code}: {e.read()[:200].decode(errors='replace')}")


ticket_of = backend.ticket_of


def group_of(trace: dict, mode: str) -> str:
    """Compat: la clave de agrupación que produciría el dominio, ya etiquetada."""
    active = context()
    source = LangfuseUsageSource(active.identities, active.teams)
    dimension = MODE_DIMENSION.get(mode, Dimension.TICKET)
    return _label(source.trace_record(trace).scope.value(dimension), dimension)


def service() -> GovernanceService:
    """Composición local: Langfuse como fuente, TOML del usuario como configuración.

    Si `capture` recibió configuración central, esa manda: un valor vacío del
    Server significa "sin presupuestos", no "usa el budgets.toml del portátil".
    """
    active = context()
    configuration = (CentralConfigurationSource(active.budgets)
                     if active.budgets is not None else LocalConfigurationSource())
    return GovernanceService(LangfuseUsageSource(active.identities, active.teams),
                             configuration, SystemClock())


def _label(key, dimension: Dimension) -> str:
    if key is not None:
        return key
    if dimension is Dimension.MODEL:
        return T("cli.no_model")
    return MISSING_LABEL.get(dimension, "untracked")


def _query(days: int, dimension: Dimension, *, ticket: str | None = None,
           user: str | None = None, include_traces: bool = True,
           include_observations: bool = False,
           allow_aggregate: bool = False) -> UsageQuery:
    days = require_positive_int(days, name="days")
    now = SystemClock().now()
    return UsageQuery(
        start=now - timedelta(days=days), end=now, dimension=dimension,
        scope=Scope(ticket=ticket, user=canon_user(user) if user else None),
        include_traces=include_traces, include_observations=include_observations,
        allow_aggregate=allow_aggregate,
    )


def _fail_if_degraded(snapshot) -> None:
    """Un backend caído se dice; no se convierte en un informe de cero dólares."""
    if snapshot.degraded:
        # El motivo técnico se conserva, pero envuelto en el mensaje que la UI y
        # el server ya saben interpretar: informe no disponible, no coste cero.
        sys.exit(T("cli.report_unavailable",
                   error=snapshot.degraded_reason or "backend"))


def by_model(auth: str, since, days: int, *, ticket: str | None = None,
             user: str | None = None, csv_output: bool = False,
             json_output: bool = False) -> int:
    """Cost by model, preserving ticket/user filters when the user supplied them."""
    filtered = bool(ticket or user)
    snapshot = service().snapshot(_query(
        days, Dimension.MODEL, ticket=ticket, user=user,
        include_traces=filtered, include_observations=filtered,
        allow_aggregate=not filtered))
    _fail_if_degraded(snapshot)

    rows = [{"model": _label(row.key, Dimension.MODEL),
             "cost_usd": float(row.cost), "tokens": row.total_tokens}
            for row in snapshot.rows]
    total = float(snapshot.total_cost)
    total_tokens = sum(row["tokens"] for row in rows)

    if json_output:
        print(json.dumps({
            "days": days,
            "mode": "model",
            "cost_usd": round(total, 10),
            "tokens": total_tokens,
            "rows": rows,
        }, ensure_ascii=False))
        return 0

    if csv_output:
        from governance_ai.reporting import governance_views as views
        print(views.render_csv(
            ("model", "cost_usd", "tokens"),
            ((row["model"], f"{row['cost_usd']:.6f}", row["tokens"]) for row in rows),
        ))
        return 0

    from governance_ai.reporting import governance_views as views
    print("\n".join(views.model_table_lines(snapshot, lang=context().lang, days=days)))
    return 0


def forecast(auth: str) -> int:
    """F5 (PHASE4): burn-rate de la ventana medida -> proyección de fin de mes."""
    snapshot = service().snapshot(_query(7, Dimension.TICKET))
    _fail_if_degraded(snapshot)
    projection = snapshot.forecast
    print(T("cli.last_seven", total=float(projection.observed_cost),
            rate=float(projection.burn_rate)))
    print(T("cli.month_projection", projected=float(projection.projected_cost),
            days=projection.days_in_month,
            month=SystemClock().now().strftime("%Y-%m")))
    fraction = projection.limit_fraction
    if fraction is not None:
        status = T("cli.would_exceed" if fraction > 1 else "cli.within_budget")
        print(T("cli.budget_projection", monthly=float(projection.monthly_limit),
                pct=fraction, status=status))
        return 1 if fraction > 1 else 0
    return 0


def cache_savings(auth: str, since, days: int) -> int:
    """F6 (PHASE4): cuánta entrada vino de caché (los datos ya viajan)."""
    snapshot = service().snapshot(_query(
        days, Dimension.MODEL, include_traces=False, include_observations=True))
    _fail_if_degraded(snapshot)
    cache = snapshot.cache
    if not cache.total_input:
        print(T("cli.no_input_tokens", days=days))
        return 0
    print(T("cli.input_total", total=cache.total_input, days=days))
    print(T("cli.from_cache", cached=cache.cache_read_tokens, pct=cache.ratio))
    print(T("cli.full_rate", tokens=cache.input_tokens))
    print(T("cli.cache_note"))
    return 0


def snapshot_json(days: int = 30, dimension: Dimension = Dimension.TICKET,
                  **kwargs) -> dict:
    """Contrato estructurado con `schema_version`, compartido por UI, Server y piloto."""
    return snapshot_dict(service().snapshot(_query(days, dimension, **kwargs)))


def main(argv: list[str] | None = None) -> int:
    try:
        context()
    except (OSError, TimeoutError, UnicodeError, ValueError) as exc:
        print(_t("cli.report_unavailable", _detect(""), error=str(exc)))
        return 1
    ap = argparse.ArgumentParser(
        description=T("cli.description"))
    ap.add_argument("ticket", nargs="?", help=T("cli.help_ticket"))
    ap.add_argument("--days", type=positive_int, default=30, help=T("cli.help_days"))
    ap.add_argument("--json", action="store_true", help=T("cli.help_json"))
    ap.add_argument("--by-user", action="store_true", help=T("cli.help_by_user"))
    ap.add_argument("--by-team", action="store_true", help=T("cli.help_by_team"))
    ap.add_argument("--by-epic", action="store_true", help=T("cli.help_by_epic"))
    ap.add_argument("--by-model", action="store_true", help=T("cli.help_by_model"))
    ap.add_argument("--csv", action="store_true", help=T("cli.help_csv"))
    ap.add_argument("--user", help=T("cli.help_user"))
    ap.add_argument("--forecast", action="store_true",
                    help=T("cli.help_forecast"))
    ap.add_argument("--cache", action="store_true",
                    help=T("cli.help_cache"))
    args = ap.parse_args(argv)

    auth = _auth()
    if args.forecast:
        return forecast(auth)
    if args.cache:
        return cache_savings(auth, None, args.days)
    if args.by_model:
        return by_model(auth, None, args.days, ticket=args.ticket, user=args.user,
                        csv_output=args.csv, json_output=args.json)

    mode = ("user" if args.by_user else "team" if args.by_team
            else "epic" if args.by_epic else "ticket")
    dimension = MODE_DIMENSION[mode]
    snapshot = service().snapshot(_query(
        args.days, dimension, ticket=args.ticket, user=args.user))
    _fail_if_degraded(snapshot)

    limit = snapshot.units.monthly_limit or monthly_unit_limit()
    if not snapshot.rows:
        if args.json:
            print(json.dumps({"days": args.days, "mode": mode, "cost_usd": 0.0,
                              "traces": 0, "observations": 0, "langfuse_units": 0,
                              "monthly_unit_limit": limit, "rows": []}))
            return 0
        print(T("cli.no_traces", days=args.days,
                suffix=(T("cli.for_ticket", ticket=args.ticket) if args.ticket else "")))
        return 0

    label = T({"user": "cli.user", "team": "cli.team",
               "epic": "cli.epic", "ticket": "cli.ticket"}[mode])
    ctx = T("cli.tickets") if mode == "user" else T("cli.devs")
    context_missing = "untracked" if mode == "user" else "-"

    def context_of(row):
        return context_of_row(row, missing_label=context_missing)

    total = float(snapshot.total_cost)
    trace_count = snapshot.traces
    obs = snapshot.observations
    units = snapshot.units.units
    untracked_fraction = (snapshot.coverage.fraction(Dimension.TICKET)
                          if mode == "ticket" else 0.0)

    if args.json:
        print(json.dumps({
            "days": args.days,
            "mode": mode,
            "cost_usd": round(total, 10),
            "traces": trace_count,
            "observations": obs,
            "langfuse_units": units,
            "monthly_unit_limit": limit,
            "window_limit_fraction": snapshot.units.window_fraction,
            "untracked_fraction": untracked_fraction,
            "rows": [
                {"key": _label(row.key, dimension), "cost_usd": float(row.cost),
                 "traces": row.traces, "observations": row.observations,
                 "context": context_of(row)}
                for row in snapshot.rows
            ],
        }, ensure_ascii=False))
        return 0

    if args.csv:
        from governance_ai.reporting import governance_views as views
        print(views.render_csv(
            (label.lower(), "coste_usd", "trazas", "observaciones", ctx.lower()),
            ((_label(row.key, dimension), f"{float(row.cost):.6f}",
              row.traces, row.observations, "; ".join(context_of(row)))
             for row in snapshot.rows),
        ))
        return 0

    from governance_ai.reporting import governance_views as views
    print("\n".join(views.table_lines(snapshot, dimension=dimension, lang=context().lang,
                                      days=args.days, ticket=args.ticket,
                                      unit_limit=limit)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
