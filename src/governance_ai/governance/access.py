"""Alcance de acceso: qué parte del gasto puede ver quien pregunta.

Se aplica **una sola vez**, en el puerto de lectura, y por eso ninguna vista
puede saltárselo por descuido: si el registro no entra, no hay tabla, CSV, SVG
ni exportación que pueda enseñarlo. Antes cada vista repetía su propio filtro
de prefijos y bastaba con olvidar uno para filtrar datos de otro cliente.

Dos reglas que este módulo hace explícitas:

* Cero prefijos en un alcance restringido significa **cero datos**, nunca
  "todos": una lista vacía no puede degradarse en "sin filtro".
* `GOV` cubre `GOV-*` y jamás `GOVX-*`: el aislamiento es por clave de proyecto
  completa, no por coincidencia de texto.

Solo depende de los value objects del dominio y de la biblioteca estándar.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable

from governance_ai.governance.models import (
    Dimension, Scope, UsageRecord, WorkItemOutcome,
)

#: Ejes que identifican a una persona o a su equipo.
PEOPLE_DIMENSIONS = (Dimension.USER, Dimension.TEAM)


@dataclass(frozen=True, slots=True)
class AccessScope:
    """Qué proyectos y qué ejes puede ver un rol."""

    prefixes: tuple[str, ...] = ()
    #: ``True`` para admin/manager: ven la organización entera.
    unrestricted: bool = False
    #: ``False`` recorta los ejes que identifican personas antes de renderizar.
    people: bool = True

    @classmethod
    def everything(cls, *, people: bool = True) -> "AccessScope":
        return cls(unrestricted=True, people=people)

    @classmethod
    def nothing(cls) -> "AccessScope":
        return cls()

    @classmethod
    def of_projects(cls, projects: str | Iterable[str] | None, *,
                    people: bool = False) -> "AccessScope":
        """Alcance de un cliente a partir de la lista de prefijos que tiene asignada."""
        items = projects.split(",") if isinstance(projects, str) else list(projects or ())
        cleaned = {item.strip().rstrip("-") for item in items}
        return cls(prefixes=tuple(sorted(item for item in cleaned if item)),
                   people=people)

    @property
    def sees_nothing(self) -> bool:
        return not self.unrestricted and not self.prefixes

    def allows_ticket(self, ticket: str | None) -> bool:
        if self.unrestricted:
            return True
        if not ticket:
            return False
        return any(ticket == prefix or ticket.startswith(prefix + "-")
                   for prefix in self.prefixes)

    def allows(self, scope: Scope) -> bool:
        """Un registro entra si su ticket o su proyecto pertenecen al alcance."""
        if self.unrestricted:
            return True
        # Un ticket es la identidad más específica. Si está presente, un
        # `project` contradictorio no puede convertir OPS-1 en un registro GOV;
        # el proyecto solo sirve para datos sin ticket.
        if scope.ticket:
            return self.allows_ticket(scope.ticket)
        return bool(scope.project) and scope.project in self.prefixes

    def allows_dimension(self, dimension: Dimension) -> bool:
        """Un eje que nombra personas no se agrupa si el rol no puede verlas."""
        return self.people or dimension not in PEOPLE_DIMENSIONS

    def redact(self, scope: Scope) -> Scope:
        return scope if self.people else replace(scope, user=None, team=None)

    def apply(self, record: UsageRecord) -> UsageRecord:
        redacted = self.redact(record.scope)
        return record if redacted is record.scope else replace(record, scope=redacted)


class ScopedUsageSource:
    """`UsageSource` que aplica un `AccessScope` en el punto de lectura.

    Es el único sitio donde el recorte ocurre: el servicio, las evaluaciones de
    presupuesto, las series y las exportaciones trabajan ya sobre datos que el
    rol puede ver. Un alcance vacío devuelve una secuencia vacía sin llegar a
    tocar el backend, que es lo que debe pasar con un cliente sin proyectos.
    """

    def __init__(self, inner, access: AccessScope) -> None:
        self._inner = inner
        self._access = access

    @property
    def access(self) -> AccessScope:
        return self._access

    def records(self, query) -> tuple[UsageRecord, ...]:
        if self._access.sees_nothing:
            return ()
        if self._access.unrestricted and self._access.people:
            return tuple(self._inner.records(query))
        if not self._access.unrestricted and query.allow_aggregate:
            # Los agregados sin atribución no permiten aplicar los prefijos.
            query = replace(query, allow_aggregate=False, include_traces=True,
                            include_observations=True)
        return tuple(self._access.apply(record)
                     for record in self._inner.records(query)
                     if self._access.allows(record.scope))


class ScopedOutcomeSource:
    """`OutcomeSource` recortado con las mismas reglas que el de uso.

    Coste y resultados deben compartir exactamente el mismo alcance: si solo se
    recorta Langfuse, una futura vista de impacto puede casar tickets de Jira o
    Trello de otro proyecto con la consulta del cliente.
    """

    def __init__(self, inner, access: AccessScope) -> None:
        self._inner = inner
        self._access = access

    @property
    def access(self) -> AccessScope:
        return self._access

    @property
    def configuration_error(self) -> bool:
        """Conserva el estado de configuración de la fuente envuelta.

        El servicio consulta esta señal antes de leer uso. Si el alcance
        oculta la señal, una configuración inválida de Jira/Trello puede
        terminar diagnosticándose por el fallo posterior de Langfuse.
        """
        return bool(getattr(self._inner, "configuration_error", False))

    @property
    def error(self) -> str:
        """Expone el detalle estable de una fuente de resultados degradada."""
        return str(getattr(self._inner, "error",
                           "configuración de resultados inválida"))

    def outcomes(self, query) -> tuple[WorkItemOutcome, ...]:
        if self._access.sees_nothing:
            return ()
        result: list[WorkItemOutcome] = []
        for item in self._inner.outcomes(query):
            if not self._access.allows(item.scope):
                continue
            redacted = self._access.redact(item.scope)
            result.append(item if redacted is item.scope
                          else replace(item, scope=redacted))
        return tuple(result)


__all__ = ["AccessScope", "PEOPLE_DIMENSIONS", "ScopedOutcomeSource",
           "ScopedUsageSource"]
