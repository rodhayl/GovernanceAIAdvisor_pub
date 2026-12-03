"""Composición y presentación de gobernanza para el Agent.

El launcher no decide nada: construye el contexto de la sesión, pide una
`Decision` a `GovernanceService` y traduce sus códigos de razón. Qué presupuesto
aplica, qué acción gana y qué modelo se degrada vive en
`governance_ai.governance`, que no sabe que existe un CLI.

Aquí solo hay adaptadores finos:

* la **composición** (Langfuse como fuente, TOML local o strings centrales como
  configuración, reloj real y traza de auditoría);
* el **presenter** que convierte códigos en texto i18n;
* la **aplicación** de la decisión sobre el entorno y los argumentos del CLI.

Un bloqueo levanta `SessionCancelled` antes de que exista ningún proceso hijo:
la sesión no llega a arrancar, no se mata después.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from governance_ai.core import governance_config
from governance_ai.core.clock import SystemClock
from governance_ai.core.validation import positive_int_env
from governance_ai.core.i18n import detect as _detect, t as _t
from governance_ai.core.platform import parse_csv_list, state_dir, user_id
from governance_ai.governance.models import (
    Action, AuditEvent, Decision, LaunchContext, Period, Scope, Violation,
    ticket_prefix,
)
from governance_ai.governance.service import GovernanceService

LANG = _detect("")

#: Días de gasto que mira el enforcement previo a una sesión.
WINDOW_DAYS = governance_config.DEFAULT_WINDOW_DAYS
MAX_WINDOW_DAYS = governance_config.MAX_WINDOW_DAYS


def T(key: str, **kw) -> str:
    return _t(key, LANG, **kw)


class SessionCancelled(RuntimeError):
    """La política impide arrancar la sesión; el launcher no ejecuta el CLI."""


class JsonlAuditSink:
    """Traza local de decisiones: una línea JSON por evento.

    No es un almacén nuevo, es un fichero en el directorio de estado que ya
    existe. Solo lleva códigos: jamás prompt, respuesta, ruta ni argumentos.
    Un fallo escribiendo no puede cambiar una decisión ya tomada, así que el
    servicio lo absorbe.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path else state_dir() / "governance-audit.jsonl"

    def record(self, event: AuditEvent) -> None:
        payload = {
            "ts": (event.occurred_at or datetime.now(timezone.utc)).isoformat(),
            "kind": event.kind,
            "actor": event.actor,
            "action": event.action.value if event.action else None,
            "scope": event.scope.as_dict(),
            "rules": list(event.rule_ids),
            "reason_codes": list(parse_csv_list(event.detail)),
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False) + "\n")


# --- composición -------------------------------------------------------------
def service(budgets_toml: str | None = None, policy_toml: str | None = None, *,
            audit_sink=None) -> GovernanceService:
    """Servicio de gobernanza para el Agent.

    Sin argumentos usa los TOML del usuario. Con ellos usa los strings que el
    Server distribuye: un valor central vacío enmascara el fichero local a
    propósito, para que "sin presupuestos" signifique eso y no "los tuyos".
    """
    from governance_ai.langfuse.governance_source import LangfuseUsageSource
    from governance_ai.reporting import costs

    if budgets_toml is None and policy_toml is None:
        configuration = governance_config.LocalConfigurationSource()
    else:
        configuration = governance_config.CentralConfigurationSource(
            budgets_toml, policy_toml)
    return GovernanceService(
        LangfuseUsageSource(identities=costs.IDENTITIES, teams=costs.TEAMS),
        configuration, SystemClock(),
        audit_sink=JsonlAuditSink() if audit_sink is None else audit_sink)


def requested_model(args: list[str], *, cli: str = "codex") -> str | None:
    """Modelo que la persona pidió explícitamente, si lo pidió."""
    options = ("--model", "-m") if cli == "codex" else ("--model",)
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if any(arg.startswith(option + "=") for option in options):
            return arg.split("=", 1)[1] or None
        if arg in options and index + 1 < len(args):
            value = args[index + 1]
            return value if not value.startswith("-") else None
    return None


def context(cli: str, env: dict[str, str], ticket: str,
            args: list[str]) -> LaunchContext:
    """Lo que el Agent sabe antes de arrancar: quién, qué ticket y si hay TTY."""
    key = ticket if ticket and ticket != "untracked" else None
    project = ticket_prefix(key)
    model = requested_model(args, cli=cli)
    return LaunchContext(
        cli=cli,
        scope=Scope(ticket=key, project=project, user=user_id(), model=model),
        # Sin terminal no hay a quién preguntar, y GOVAI_NONINTERACTIVE es la
        # forma explícita de decirlo en CI.
        interactive=bool(sys.stdin.isatty()) and env.get("GOVAI_NONINTERACTIVE") != "1",
        requested_model=model,
    )


# --- presentación ------------------------------------------------------------
def _key(violation: Violation) -> str:
    values = violation.scope.as_dict()
    return next(iter(values.values()), T("agent.scope_organization"))


def _budget_line(violation: Violation) -> str:
    spent = float(violation.observed or 0)
    limit = float(violation.limit or 0)
    if violation.code == "budget_unknown":
        return T("agent.budget_unknown", t=_key(violation),
                 error=violation.detail or "")
    if violation.code == "budget_warning":
        return T("agent.budget_warning", t=_key(violation), spent=spent, limit=limit,
                 pct=violation.percentage if violation.percentage is not None else 0.0)
    if violation.period is Period.MONTHLY:
        # Un techo mensual se dice en meses; llamarlo "de 1.00" escondería que
        # el periodo comparado es el mes en curso y no la ventana consultada.
        return T("agent.budget_exceeded_monthly", t=_key(violation),
                 spent=spent, limit=limit)
    return T("agent.budget_exceeded", t=_key(violation), spent=spent, limit=limit)


def _violation_line(violation: Violation) -> str:
    if violation.code == "backend_unavailable":
        return T("agent.backend_unavailable", error=violation.detail or "")
    if violation.code == "policy_invalid_config":
        return T("agent.invalid_config", error=violation.detail or "")
    if violation.code.startswith("budget_"):
        return _budget_line(violation)
    return ""


def messages(decision: Decision) -> list[str]:
    """Qué se le enseña a la persona. Un aviso sin causa visible no sirve."""
    lines = [line for line in (_violation_line(item) for item in decision.violations)
             if line]
    if decision.action is Action.DOWNGRADE and decision.effective_model:
        lines.append(T("agent.downgrade", model=decision.effective_model))
    if "downgrade_without_model" in decision.reason_codes:
        lines.append(T("agent.downgrade_without_model"))
    return lines


def blocked_message(decision: Decision) -> str:
    """Por qué no arranca la sesión. Sin TTY no es lo mismo que prohibida."""
    return (T("agent.confirm_requires_tty")
            if "confirm_without_tty" in decision.reason_codes
            else T("agent.blocked"))


# --- aplicación --------------------------------------------------------------
def decide(cli: str, env: dict[str, str], ticket: str,
           args: list[str], *, govai: GovernanceService | None = None) -> Decision:
    """Decisión de gobernanza para esta sesión, ya auditada por el servicio."""
    days = positive_int_env("GOVAI_GOVERNANCE_WINDOW_DAYS", WINDOW_DAYS, maximum=MAX_WINDOW_DAYS, env=env)
    return (govai or service()).evaluate(context(cli, env, ticket, args), days=days)


def apply(decision: Decision, cli: str, env: dict[str, str], *,
          confirm=input, stream=None) -> str | None:
    """Aplica la decisión al entorno y devuelve el modelo efectivo, si cambia.

    Todo lo que la persona debe saber va a ``stderr``: la salida del CLI es
    suya, no del gobernador. El destino se resuelve al llamar, no al definir,
    para que redirigirlo siga funcionando.
    """
    target = sys.stderr if stream is None else stream
    for line in messages(decision):
        print(line, file=target)

    if decision.blocks_session:
        raise SessionCancelled(blocked_message(decision))
    if decision.action is Action.CONFIRM:
        accepted = set(parse_csv_list(T("agent.confirm_yes")))
        if confirm(T("agent.confirm_prompt")).strip().lower() not in accepted:
            raise SessionCancelled(T("agent.cancelled"))
        return None
    if decision.action is Action.DOWNGRADE and decision.effective_model:
        if cli == "claude":
            # Claude lee el modelo también del entorno; Codex solo del argumento.
            env["ANTHROPIC_MODEL"] = decision.effective_model
        return decision.effective_model
    return None


__all__ = [
    "JsonlAuditSink", "SessionCancelled", "WINDOW_DAYS", "apply", "blocked_message",
    "context", "decide", "messages", "requested_model", "service",
]
