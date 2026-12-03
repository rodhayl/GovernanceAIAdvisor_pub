"""Transiciones de estado y deduplicación de avisos. Sin red, sin ficheros.

Un aviso útil se manda **cuando algo cambia**. Reenviar «GOV-1 sigue superado»
cada mañana entrena a la gente a ignorar el canal, y con él el día en que el
aviso sí era nuevo. Aquí se compara el estado observado con el que se recordaba
y solo las transiciones producen `Notification`.

La recuperación también es una transición: volver a estar dentro de presupuesto
se anuncia una vez, porque si no, nadie sabe cuándo dejar de mirar.

Un estado que no se pudo medir (`unknown`) no es una recuperación. Tratarlo como
tal cerraría la alerta justo cuando el backend dejó de responder, que es cuando
menos se puede afirmar nada. Por eso `unknown` es un estado propio y solo emite
aviso al entrar en él.
"""
from __future__ import annotations

from typing import Sequence

from governance_ai.governance.models import BudgetEvaluation, Notification, Scope, Severity

#: Gravedad de cada estado. `ok` es informativo: es la recuperación.
SEVERITY = {
    "exceeded": Severity.CRITICAL,
    "warning": Severity.WARNING,
    "unknown": Severity.WARNING,
    "invalid_config": Severity.WARNING,
    "ok": Severity.INFO,
}

#: Estados que se recuerdan pero no se anuncian al entrar por primera vez: sin
#: historial previo, «esto está bien» no es noticia.
QUIET_ON_FIRST_SIGHT = ("ok",)


def _key(rule_id: str, scope: Scope, period: str) -> str:
    coordinates = ",".join(f"{name}={value}"
                           for name, value in sorted(scope.as_dict().items()))
    return f"{rule_id}|{coordinates}|{period}"


def state_key(notification: Notification) -> str:
    """La misma clave que en `states`, para saber qué aviso quedó sin entregar."""
    if notification.source_state_key is not None:
        return notification.source_state_key
    return _key(notification.rule_id or notification.code, notification.scope,
                notification.period)


def evaluation_key(evaluation: BudgetEvaluation) -> str:
    scope = Scope().with_dimension(evaluation.rule.dimension, evaluation.key)
    return _key(evaluation.rule.id, scope, evaluation.rule.period.value)


def states(evaluations: Sequence[BudgetEvaluation]) -> dict[str, str]:
    """Estado actual por regla y scope, listo para comparar con el recordado."""
    return {evaluation_key(evaluation): evaluation.state.value
            for evaluation in evaluations}


def transitions(current: dict[str, str], previous: dict[str, str] | None = None,
                *, evaluations: Sequence[BudgetEvaluation] = ()
                ) -> tuple[Notification, ...]:
    """Avisos por cambio de estado, deduplicados y en orden estable.

    ``previous`` vacío significa "primera vez que se mira": se anuncian los
    estados que merecen atención, no los que ya estaban bien.
    """
    previous = previous or {}
    detail_by_key = {evaluation_key(evaluation): evaluation
                     for evaluation in evaluations}

    emitted: dict[str, Notification] = {}
    for key in sorted(current):
        state = current[key]
        before = previous.get(key)
        if state == before:
            continue
        if before is None and state in QUIET_ON_FIRST_SIGHT:
            continue
        evaluation = detail_by_key.get(key)
        rule_id, _, rest = key.partition("|")
        scope = (Scope().with_dimension(evaluation.rule.dimension, evaluation.key)
                 if evaluation else Scope())
        if evaluation is None:
            # evaluation_key guarda un único eje. No dividir el valor por
            # comas: una identidad puede contenerlas legítimamente.
            coordinate = rest.rpartition("|")[0]
            name, separator, value = coordinate.partition("=")
            if separator and name in Scope.__dataclass_fields__:
                scope = Scope(**{name: value})
        notification = Notification(
            code=f"budget.{state}", severity=SEVERITY.get(state, Severity.WARNING),
            state=state, previous_state=before, rule_id=rule_id, scope=scope,
            period=rest.rpartition("|")[2],
            observed=evaluation.observed if evaluation else None,
            limit=evaluation.limit if evaluation else None,
            detail=evaluation.detail if evaluation else None,
            source_state_key=key)
        emitted.setdefault(notification.dedupe_key, notification)

    # Las claves que desaparecen no se anuncian: que un ticket deje de tener
    # gasto en la ventana no es una recuperación, es que salió de la ventana.
    return tuple(emitted.values())


def prune(current: dict[str, str], previous: dict[str, str] | None,
          *, keep: int = 5000) -> dict[str, str]:
    """Estado a recordar: lo observado ahora, más lo anterior, acotado.

    El fichero de estado no puede crecer sin fin —un ticket nuevo cada día lo
    haría—, pero olvidar demasiado pronto reabre alertas ya avisadas. Se
    conserva lo actual entero y se recorta lo viejo por orden estable.
    """
    merged = dict(previous or {})
    merged.update(current)
    if len(merged) <= keep:
        return merged
    protected = set(current)
    older = [key for key in sorted(merged) if key not in protected]
    for key in older[:len(merged) - keep]:
        merged.pop(key, None)
    return merged


__all__ = ["QUIET_ON_FIRST_SIGHT", "SEVERITY", "evaluation_key", "prune",
           "state_key", "states", "transitions"]
