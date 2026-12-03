"""`govai governance status|explain|export|reconcile`.

Cuatro preguntas que antes solo se podían responder abriendo el panel o el
Server: en qué estado están los presupuestos, por qué una sesión recibiría la
decisión que recibe, cómo sacar ese mismo estado en un formato estable para otra
herramienta, y si lo escrito en los tickets sigue coincidiendo con la fuente de
verdad. Todas leen del mismo `GovernanceService` que usa el launcher, de modo
que la CLI no puede decir una cifra distinta de la que aplica la política.

`explain` **no** audita: explicar no es lanzar, y un evento de auditoría por cada
consulta convertiría la traza de decisiones reales en ruido.
"""
from __future__ import annotations

import argparse
import json
import sys

from governance_ai.core.i18n import detect as _detect
from governance_ai.governance import serialization
from governance_ai.governance.models import Dimension, LaunchContext, Scope, ticket_prefix
from governance_ai.reporting import add_reporting_args, governance_views as views

FORMATS = ("json", "csv")


def _service(args):
    return views.service()


def _lang(args) -> str:
    return _detect(getattr(args, "lang", "") or "")


def _dimension(name: str) -> Dimension:
    return views.DIMENSIONS.get(name, Dimension.TICKET)


def status(args) -> int:
    lang = _lang(args)
    service = _service(args)
    configuration = service.configuration
    scope = Scope(ticket=args.ticket) if args.ticket else Scope()
    query = views.query(days=args.days, dimension=_dimension(args.dimension),
                        scope=scope)
    snapshot = service.snapshot(query)

    if args.json:
        payload = serialization.snapshot_dict(snapshot)
        payload["configuration"] = {
            "valid": configuration.valid,
            "schema": configuration.schema,
            "warnings": list(configuration.warnings),
            "errors": list(configuration.errors),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if not snapshot.degraded and configuration.valid else 1

    for warning in configuration.warnings:
        print(f"! {warning}", file=sys.stderr)
    for error in configuration.errors:
        print(f"x {error}", file=sys.stderr)
    if snapshot.degraded:
        print(views.unverifiable(snapshot.degraded_reason, lang))
        return 1
    print(views.spend_line(snapshot, query, lang))
    print(views.budget_text(service, days=args.days, lang=lang, scope=scope))
    if snapshot.violations:
        print("\n" + views.T("gov.violations", lang) + ":")
        for violation in snapshot.violations:
            print(f"  - {violation.code} {violation.scope.as_dict()} "
                  f"{violation.observed}/{violation.limit}")
    else:
        print("\n" + views.T("gov.no_violations", lang))
    return 0 if configuration.valid else 1


def explain(args) -> int:
    """Por qué esta sesión recibiría esta decisión. No arranca nada ni audita."""
    service = _service(args)
    ticket = args.ticket or None
    model = args.model or None
    context = LaunchContext(
        cli=args.cli,
        scope=Scope(ticket=ticket,
                    project=ticket_prefix(ticket),
                    user=args.user or None,
                    model=model),
        interactive=False, requested_model=model)
    decision = service.evaluate(context, days=args.days)
    if args.json:
        print(json.dumps(serialization.decision_dict(decision), ensure_ascii=False,
                         indent=2))
        return 0
    for line in views.decision_lines(decision):
        print(line)
    return 0


def export(args) -> int:
    service = _service(args)
    query = views.query(days=args.days, dimension=_dimension(args.dimension))
    snapshot = service.snapshot(query)
    if snapshot.degraded:
        # Exportar un fichero con ceros sería peor que no exportar nada: quien
        # lo consuma no podría distinguirlo de un mes sin gasto.
        print(views.unverifiable(snapshot.degraded_reason, _lang(args)),
              file=sys.stderr)
        return 1
    if args.format == "json":
        print(json.dumps(serialization.snapshot_dict(snapshot), ensure_ascii=False,
                         indent=2))
        return 0
    print(views.render_csv(
        (args.dimension, "cost_usd", "traces", "observations", "total_tokens"),
        ((row.key or "untracked", f"{float(row.cost):.6f}",
          row.traces, row.observations, row.total_tokens)
         for row in snapshot.rows),
    ))
    return 0


def reconcile(args) -> int:
    """Qué dice el espejo del ticket frente a lo que hoy mide Langfuse.

    No reescribe nada: nombrar la deriva y arreglarla son decisiones distintas,
    y la segunda es `govai sync`. Salir 0 con un backend caído sería afirmar que
    los espejos están al día sin haberlos comparado con nada.
    """
    from governance_ai.governance import mirror as mirror_engine
    from governance_ai.providers import sync_state

    snapshot, entries = views.mirrors(days=args.days, svc=_service(args))
    result = mirror_engine.reconcile(
        entries, sync_state.load(), provider=args.provider,
        degraded=snapshot.degraded, degraded_reason=snapshot.degraded_reason)

    if args.json:
        print(json.dumps({
            "schema_version": serialization.SCHEMA_VERSION,
            "provider": args.provider,
            "days": args.days,
            "checked": result.checked,
            "degraded": result.degraded,
            "degraded_reason": result.degraded_reason,
            "unmirrored": list(result.unmirrored),
            "drifts": [{"ticket": drift.ticket, "code": drift.code,
                        "mirrored": serialization.money(drift.mirrored),
                        "measured": serialization.money(drift.measured)}
                       for drift in result.drifts],
        }, ensure_ascii=False, indent=2))
        return 0 if result.clean else 1

    if result.degraded:
        print(views.unverifiable(result.degraded_reason, _lang(args)), file=sys.stderr)
        return 1
    for drift in result.drifts:
        print(f"{drift.ticket}: {drift.code} espejo={drift.mirrored} "
              f"medido={drift.measured}")
    for ticket in result.unmirrored:
        print(f"{ticket}: mirror.missing (nunca escrito en {args.provider})")
    if result.clean and not result.unmirrored:
        print(f"{result.checked} ticket(s) comprobados: sin deriva.")
    return 0 if result.clean else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="govai governance")
    parser.add_argument("--lang")
    sub = parser.add_subparsers(dest="action", required=True)

    status_parser = sub.add_parser("status", help="estado de presupuestos y gasto")
    add_reporting_args(status_parser)
    status_parser.add_argument("--dimension", default="ticket", choices=sorted(views.DIMENSIONS))
    status_parser.add_argument("--ticket", default="")
    status_parser.set_defaults(handler=status)

    explain_parser = sub.add_parser("explain", help="decisión que recibiría una sesión")
    explain_parser.add_argument("--ticket", default="")
    explain_parser.add_argument("--cli", default="claude", choices=("claude", "codex"))
    explain_parser.add_argument("--user", default="")
    explain_parser.add_argument("--model", default="")
    add_reporting_args(explain_parser)
    explain_parser.set_defaults(handler=explain)

    export_parser = sub.add_parser("export", help="snapshot en un formato estable")
    add_reporting_args(export_parser, json_flag=False)
    export_parser.add_argument("--dimension", default="ticket", choices=sorted(views.DIMENSIONS))
    export_parser.add_argument("--format", default="json", choices=FORMATS)
    export_parser.set_defaults(handler=export)

    reconcile_parser = sub.add_parser(
        "reconcile", help="compara los espejos escritos con la fuente de verdad")
    add_reporting_args(reconcile_parser)
    reconcile_parser.add_argument("--provider", default="jira")
    reconcile_parser.set_defaults(handler=reconcile)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    return int(args.handler(args) or 0)


__all__ = ["build_parser", "explain", "export", "main", "reconcile", "status"]


if __name__ == "__main__":
    raise SystemExit(main())
