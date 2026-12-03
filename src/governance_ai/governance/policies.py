"""Resolución de políticas: de violaciones a una `Decision` explicable.

Puro y determinista. Entra el contexto de lanzamiento, la configuración y las
violaciones ya calculadas; sale una acción con sus códigos de razón, los ids de
las reglas que la justifican y, si procede, el modelo efectivo.

Las reglas del juego:

* **Nunca `allow` por accidente.** Configuración inválida o backend caído usan
  ``backend_failure`` (``warn`` o ``block``), jamás un permiso silencioso.
* **La acción más restrictiva gana** cuando varias reglas disparan a la vez. Es
  la única composición que no puede relajar una decisión ya tomada.
* **La resolución es determinista**: prioridad, luego especificidad, luego id.
  Un empate real ya se rechazó al validar la configuración, no aquí.
* **`downgrade` sin modelo de destino no degrada nada**, así que se convierte en
  ``warn`` con un código propio en vez de fingir que hizo algo.
* El dominio emite códigos; la traducción es del presentador.
"""
from __future__ import annotations

import fnmatch
from typing import Sequence

from governance_ai.governance.models import (
    Action, Decision, GovernanceConfiguration, LaunchContext, PolicyRule, Scope,
    Severity, Violation, most_restrictive, rule_rank,
)

#: CLI -> campo de la regla que declara su modelo de degradado.
DOWNGRADE_FIELD = {
    "claude": "downgrade_model_claude",
    "codex": "downgrade_model_codex",
}


def rule_matches(rule: PolicyRule, scope: Scope) -> bool:
    key = scope.value(rule.dimension)
    if key is None:
        return rule.match == "*"
    # No usar ``fnmatch``: su ``normcase`` vuelve los patrones dependientes del
    # sistema operativo. Tickets/proyectos son IDs, no rutas de Windows.
    return fnmatch.fnmatchcase(key, rule.match)


_rank = rule_rank


def triggered(configuration: GovernanceConfiguration, scope: Scope,
              violations: Sequence[Violation]) -> tuple[PolicyRule, ...]:
    """Reglas cuyo disparador ``when`` coincide con alguna violación activa.

    Se conserva como mucho una regla por disparador: la de mayor prioridad y
    especificidad. Así dos reglas de proyecto no se pisan entre sí, pero un
    ``budget_exceeded`` y un ``budget_warning`` siguen pudiendo convivir.
    """
    codes = {violation.code for violation in violations}
    best: dict[str, PolicyRule] = {}
    for rule in configuration.policies:
        if not rule.enabled or rule.invalid_reason:
            continue
        if rule.when not in codes or not rule_matches(rule, scope):
            continue
        current = best.get(rule.when)
        if current is None or _rank(rule) > _rank(current):
            best[rule.when] = rule
    return tuple(best[key] for key in sorted(best))


def downgrade_model(rule: PolicyRule, cli: str) -> str | None:
    field = DOWNGRADE_FIELD.get(cli.lower())
    return getattr(rule, field, None) if field else None


def resolve(context: LaunchContext, configuration: GovernanceConfiguration,
            violations: Sequence[Violation] = (), *,
            degraded: bool = False, degraded_reason: str | None = None) -> Decision:
    """Decisión de enforcement para una sesión concreta."""
    scope = context.scope

    if not configuration.valid:
        # Una política que no se puede leer no se puede aplicar: se dice.
        return Decision(
            action=configuration.backend_failure,
            reason_codes=("invalid_config",),
            violations=(Violation(code="policy_invalid_config",
                                  severity=Severity.CRITICAL, scope=scope,
                                  detail="; ".join(configuration.errors)),),
            effective_model=context.requested_model, scope=scope, degraded=True)

    if degraded:
        return Decision(
            action=configuration.backend_failure,
            reason_codes=("backend_unavailable",),
            violations=(Violation(code="backend_unavailable",
                                  severity=Severity.WARNING, scope=scope,
                                  detail=degraded_reason),),
            effective_model=context.requested_model, scope=scope, degraded=True)

    rules = triggered(configuration, scope, violations)
    if not rules:
        return Decision(action=Action.ALLOW, reason_codes=("no_rule",),
                        violations=tuple(violations),
                        effective_model=context.requested_model, scope=scope)

    actions: list[Action] = []
    codes: list[str] = []
    rule_ids: list[str] = []
    effective = context.requested_model
    for rule in rules:
        action = rule.action
        if action is Action.DOWNGRADE:
            target = downgrade_model(rule, context.cli)
            if not target:
                # Degradar sin destino sería un allow disfrazado.
                action = Action.WARN
                codes.append("downgrade_without_model")
            elif target != effective:
                effective = target
        if action is Action.CONFIRM and not context.interactive:
            # Sin TTY nadie puede confirmar: la única lectura segura es bloquear.
            action = Action.BLOCK
            codes.append("confirm_without_tty")
        actions.append(action)
        codes.append(rule.when)
        rule_ids.append(rule.id)

    action = most_restrictive(actions)
    if action is Action.BLOCK:
        # Un bloqueo no arranca ninguna sesión, así que no hay modelo efectivo.
        effective = context.requested_model
    return Decision(action=action, reason_codes=tuple(dict.fromkeys(codes)),
                    violations=tuple(violations), rule_ids=tuple(rule_ids),
                    effective_model=effective, scope=scope)


__all__ = ["DOWNGRADE_FIELD", "downgrade_model", "resolve", "rule_matches",
           "triggered"]
