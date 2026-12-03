#!/usr/bin/env python3
"""governance_ai.reporting.budgets — presentador de la evaluación de presupuestos.

Ya no decide nada. Compone `GovernanceService` sobre Langfuse y los TOML del
usuario, y traduce las `BudgetEvaluation` que devuelve el dominio al texto y a
los exit codes que doctor, CI y cron llevan usando desde PHASE2.

Contrato conservado, byte a byte:

    scripts/check-budget.py            # ticket de la rama actual
    scripts/check-budget.py GOV-200    # ticket concreto
    scripts/check-budget.py --all      # todos los tickets con gasto (30 días)

Exit 0 = dentro de presupuesto (o sin presupuesto definido);
1 = superado, configuración inválida o evaluación no comprobable.
Nuevo, y solo aditivo: ``--json`` publica la misma evaluación estructurada que
consumen UI, Server y alertas, sin texto traducido por medio.

El formato histórico `[budgets]` / `[global] monthly` sigue funcionando: lo
traduce el parser en `core/governance_config.py`, no este módulo.
"""
import argparse
import json
import sys
from contextvars import ContextVar
from datetime import timedelta

from governance_ai.core import governance_config
from governance_ai.core.clock import SystemClock
from governance_ai.core.platform import ticket_id
from governance_ai.reporting import add_reporting_args
from governance_ai.reporting.capture import (
    capture_run, make_report_error_handler,
)
from governance_ai.core.i18n import detect as _detect, t as _t
from governance_ai.governance import serialization
from governance_ai.governance.models import (
    MISSING, SCHEMA_VERSION, BudgetState, Dimension, UsageQuery,
    require_positive_int,
)
from governance_ai.governance.service import GovernanceService
#: Idioma de *esta* llamada. Mismo motivo que en `costs`: una global mutable
#: hacía que la petición en inglés de un usuario cambiara el idioma que veía
#: cualquier otra lectura del módulo mientras durase.
_LANG: ContextVar[str | None] = ContextVar("govai_budget_lang", default=None)


def lang() -> str:
    active = _LANG.get()
    return active if active is not None else _detect("")


def __getattr__(name: str):
    """`budgets.LANG` sigue siendo legible desde fuera; ya no asignable."""
    if name == "LANG":
        return lang()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def T(key, **kw):
    return _t(key, lang(), **kw)


def capture(argv: list[str] | None = None, *, lang: str | None = None) -> tuple[int, str]:
    """Run the budget renderer in-process for the UI, server, and alerts."""
    token = _LANG.set(_detect(lang) if lang else _LANG.get())
    try:
        return capture_run(main, argv, on_error=make_report_error_handler(T))
    finally:
        _LANG.reset(token)


# --- composición -------------------------------------------------------------
def service() -> GovernanceService:
    """Langfuse como fuente, TOML del usuario como configuración, reloj real."""
    from governance_ai.langfuse.governance_source import LangfuseUsageSource
    from governance_ai.reporting import costs
    return GovernanceService(
        LangfuseUsageSource(identities=costs.IDENTITIES, teams=costs.TEAMS),
        governance_config.LocalConfigurationSource(), SystemClock())


def _line(evaluation) -> str:
    if evaluation.state is BudgetState.UNKNOWN:
        return T("gov.unverifiable", error=evaluation.detail or "")
    if evaluation.state is BudgetState.INVALID_CONFIG:
        return T("gov.rule_invalid", rule=evaluation.rule.id, detail=evaluation.detail or "")
    spent = float(evaluation.observed)
    limit = float(evaluation.rule.limit)
    pct = evaluation.percentage if evaluation.percentage is not None else 1.0
    key = evaluation.key
    if evaluation.state is BudgetState.EXCEEDED:
        return T("cli.over_budget", t=key, spent=spent, limit=limit, pct=pct)
    return T("cli.in_budget", t=key, spent=spent, limit=limit, pct=pct)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ticket", nargs="?")
    ap.add_argument("--all", action="store_true")
    add_reporting_args(ap, json_help="evaluación estructurada, sin texto traducido")
    args = ap.parse_args(argv)

    govai = service()
    configuration = govai.configuration
    if not configuration.budgets and configuration.valid:
        if args.json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "budgets": [],
                              "violations": [], "warnings": list(configuration.warnings)},
                             ensure_ascii=False))
            return 0
        print(T("cli.no_budgets_file"))
        return 0

    ticket = args.ticket
    if not ticket and not args.all:
        ticket = ticket_id() or MISSING

    now = SystemClock().now()
    days = require_positive_int(args.days, name="days")
    query = UsageQuery(start=now - timedelta(days=days), end=now,
                       dimension=Dimension.TICKET)
    report = govai.budget_report(query, None if args.all else [ticket],
                                 missing_label=MISSING)
    if report.degraded:
        sys.exit(T("cli.report_unavailable", error=report.degraded_reason or ""))
    failed = bool(report.errors) or any(
        item.state in {BudgetState.UNKNOWN, BudgetState.INVALID_CONFIG}
        for item in report.evaluations)

    if args.json:
        print(json.dumps({
            "schema_version": SCHEMA_VERSION,
            "budgets": [serialization.budget_dict(item)
                        for item in report.evaluations],
            "violations": [serialization.violation_dict(item)
                           for item in report.violations],
            "unbudgeted": [{"key": key, "observed": str(spent)}
                           for key, spent in report.unbudgeted],
            "warnings": list(report.warnings),
            "errors": list(report.errors),
        }, ensure_ascii=False))
        return 1 if report.exceeded or failed else 0

    if report.errors:
        print(T("cli.report_unavailable", error="; ".join(report.errors)))
    over = 0
    by_key = {item.key: item for item in report.evaluations}
    spent_by_key = {key: float(spent) for key, spent in report.unbudgeted}
    # Orden estable por clave, como hacía la versión histórica con --all.
    for key in sorted(set(by_key) | set(spent_by_key)):
        evaluation = by_key.get(key)
        if evaluation is None:
            print(T("cli.no_budget", t=key, spent=spent_by_key.get(key, 0.0)))
            continue
        if evaluation.state is BudgetState.EXCEEDED:
            over += 1
        print(_line(evaluation))
    return 1 if over or failed else 0


if __name__ == "__main__":
    sys.exit(main())
