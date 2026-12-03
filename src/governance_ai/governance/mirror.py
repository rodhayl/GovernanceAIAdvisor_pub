"""Espejos de ticket derivados del snapshot autorizado.

Un espejo es lo que se escribe **fuera** de Langfuse: el comentario de Jira, la
tarjeta de Trello, el CSV que alguien pega en una reunión. Nunca es el dato.

Por eso este módulo solo transforma: recibe un `GovernanceSnapshot` ya medido y
las evaluaciones de presupuesto que le corresponden, y produce `MirrorEntry`
inmutables. No lee del backend, no suma trazas por su cuenta y no conoce ningún
proveedor. Si un proveedor volviera a agregar coste, dos espejos del mismo
ticket podrían discrepar y no habría forma de saber cuál miente; con este DTO la
única respuesta posible es la del snapshot.

La reconciliación hace el camino inverso: compara lo que se escribió (el estado
de sync) con lo que hoy dice la fuente de verdad y nombra la deriva. Tampoco
recalcula: pregunta.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence

from governance_ai.governance.models import (
    ZERO, BudgetEvaluation, Dimension, GovernanceSnapshot, ticket_prefix,
)

#: Marcador estable del comentario. Cambiarlo duplicaría todos los espejos ya
#: escritos, porque el upsert los encuentra exactamente por esta cadena.
MARKER = "[governance-ai]"


@dataclass(frozen=True, slots=True)
class MirrorEntry:
    """Lo que un proveedor debe escribir para un ticket, ya calculado.

    ``cost`` es el coste medido en la ventana, en `Decimal`: el proveedor lo
    formatea, no lo deriva. ``users`` viene de la columna de acompañamiento del
    snapshot y son identidades ya canonizadas.
    """

    ticket: str
    #: Ventana medida, en días. El texto escrito debe decirla: "$3 USD" sin
    #: periodo no es comparable con nada. Se guarda tal cual la midió el
    #: snapshot y se formatea con `%g`, para no escribir "30.0 días" ni
    #: redondear a cero una ventana de horas.
    days: float
    cost: Decimal = ZERO
    traces: int = 0
    users: tuple[str, ...] = ()
    #: Reglas que vigilan este ticket, para que el espejo pueda decir contra qué
    #: se compara sin volver a casar patrones.
    rule_ids: tuple[str, ...] = ()
    #: Estado de presupuesto más restrictivo observado, o ``None`` si no hay
    #: ninguna regla aplicable.
    budget_state: str | None = None

    @property
    def marker(self) -> str:
        return MARKER

    @property
    def state_key(self) -> str:
        """Clave estable del espejo, independiente del proveedor."""
        return f"{self.ticket}|{self.days:g}"

    def text(self) -> str:
        """Cuerpo del espejo. Cifras y códigos; ni prompt, ni ruta, ni modelo."""
        people = ", ".join(self.users) or "—"
        line = (f"{MARKER} Coste de IA acumulado ({self.days:g} días): "
                f"${self.cost:.4f} USD en {self.traces} sesión(es) de {people}. "
                f"Detalle: cost-by-ticket.py {self.ticket}")
        if self.rule_ids:
            line += (f" Presupuesto: {self.budget_state or 'ok'} "
                     f"({', '.join(self.rule_ids)})")
        return line


@dataclass(frozen=True, slots=True)
class Drift:
    """Diferencia entre lo escrito en un espejo y lo que hoy mide Langfuse."""

    ticket: str
    provider: str
    code: str
    mirrored: Decimal | None = None
    measured: Decimal | None = None

    @property
    def difference(self) -> Decimal | None:
        if self.mirrored is None or self.measured is None:
            return None
        return self.measured - self.mirrored


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """Resultado de comparar espejos contra la fuente de verdad."""

    drifts: tuple[Drift, ...] = ()
    checked: int = 0
    degraded: bool = False
    degraded_reason: str | None = None
    #: Tickets con gasto medido y ningún espejo escrito todavía.
    unmirrored: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.drifts and not self.degraded


#: Por debajo de esto no hay novedad: es el mismo epsilon del estado de sync,
#: expresado una sola vez para que reconciliar y escribir no discrepen.
EPSILON = Decimal("0.0001")

_SEVERITY = {"ok": 0, "unknown": 1, "invalid_config": 2, "warning": 3,
             "exceeded": 4}


def _worst(states: Sequence[str]) -> str | None:
    return max(states, key=lambda state: _SEVERITY.get(state, 0), default=None)


def entries(snapshot: GovernanceSnapshot,
            evaluations: Sequence[BudgetEvaluation] = (),
            *, prefixes: Sequence[str] = ()) -> tuple[MirrorEntry, ...]:
    """Espejos derivados del snapshot. Un backend caído no produce espejos.

    Escribir "0 USD" porque no se pudo leer sería peor que no escribir: el
    comentario quedaría diciendo que el ticket no costó nada.
    """
    if snapshot.degraded or snapshot.query.dimension is not Dimension.TICKET:
        return ()
    allowed = {prefix.strip().casefold() for prefix in (prefixes or ())
               if isinstance(prefix, str) and prefix.strip()}
    rules: dict[str, list[BudgetEvaluation]] = {}
    for evaluation in evaluations:
        rules.setdefault(evaluation.key, []).append(evaluation)

    built: list[MirrorEntry] = []
    for row in snapshot.rows:
        # Sin ticket no hay espejo: el gasto sin atribución se ve en cobertura,
        # no se le inventa una tarjeta donde escribirlo.
        if not row.key:
            continue
        prefix = ticket_prefix(row.key)
        if allowed and (not prefix or prefix.casefold() not in allowed):
            continue
        applicable = rules.get(row.key, [])
        built.append(MirrorEntry(
            ticket=row.key,
            days=snapshot.query.measured_days,
            cost=row.cost,
            traces=row.traces,
            users=tuple(user for user in row.context if user),
            rule_ids=tuple(item.rule.id for item in applicable),
            budget_state=_worst([item.state.value for item in applicable]),
        ))
    return tuple(built)


def _written_cost(raw: object) -> Decimal:
    value = raw.get("cost") if isinstance(raw, dict) else raw
    cost = Decimal(str(value))
    if not cost.is_finite() or cost < ZERO:
        raise ValueError("mirror cost is not finite and non-negative")
    return cost


def reconcile(entries_: Sequence[MirrorEntry], written: Mapping[str, object],
              *, provider: str, degraded: bool = False,
              degraded_reason: str | None = None) -> Reconciliation:
    """Compara los espejos escritos con lo que hoy mide la fuente de verdad.

    ``written`` es el estado de sync tal cual: claves ``proveedor:ticket``. Un
    backend caído no produce "todo correcto": produce un resultado degradado,
    porque no se ha comprobado nada.
    """
    if degraded:
        return Reconciliation(degraded=True, degraded_reason=degraded_reason)

    drifts: list[Drift] = []
    unmirrored: list[str] = []
    measured_tickets: set[str] = set()

    for entry in entries_:
        measured_tickets.add(entry.ticket)
        raw = written.get(f"{provider}:{entry.state_key}")
        if raw is None:
            raw = written.get(f"{provider}:{entry.ticket}")
        if raw is None:
            unmirrored.append(entry.ticket)
            continue
        try:
            mirrored = _written_cost(raw)
            if isinstance(raw, dict):
                written_text = raw.get("text")
                if isinstance(written_text, str) and written_text != entry.text():
                    drifts.append(Drift(ticket=entry.ticket, provider=provider,
                                        code="mirror.stale", mirrored=mirrored,
                                        measured=entry.cost))
                    continue
        except Exception:  # noqa: BLE001
            drifts.append(Drift(ticket=entry.ticket, provider=provider,
                                code="mirror.unreadable", measured=entry.cost))
            continue
        if abs(entry.cost - mirrored) > EPSILON:
            drifts.append(Drift(ticket=entry.ticket, provider=provider,
                                code="mirror.stale", mirrored=mirrored,
                                measured=entry.cost))

    # Detectar transición de cero actividad: tickets en written que han caducado en la ventana
    prefix_str = f"{provider}:"
    seen_aged: set[str] = set()
    for key, raw in written.items():
        if not key.startswith(prefix_str):
            continue
        rest = key[len(prefix_str):]
        ticket = rest.split("|", 1)[0]
        if ticket in measured_tickets or ticket in seen_aged:
            continue
        seen_aged.add(ticket)
        try:
            mirrored = _written_cost(raw)
            if mirrored > ZERO:
                drifts.append(Drift(ticket=ticket, provider=provider,
                                    code="mirror.stale", mirrored=mirrored,
                                    measured=ZERO))
        except Exception:  # noqa: BLE001
            drifts.append(Drift(ticket=ticket, provider=provider,
                                code="mirror.unreadable", measured=ZERO))

    return Reconciliation(drifts=tuple(drifts), checked=len(entries_) + len(seen_aged),
                          unmirrored=tuple(unmirrored))


__all__ = ["EPSILON", "MARKER", "Drift", "MirrorEntry", "Reconciliation",
           "entries", "reconcile"]
