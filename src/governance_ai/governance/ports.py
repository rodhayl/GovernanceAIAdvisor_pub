"""Puertos del dominio de gobernanza: Protocols, ninguna implementación concreta.

Los adaptadores viven fuera (`langfuse/`, `core/`, `apps/`). Aquí solo se declara
qué necesita el dominio, para que Langfuse, TOML, SQLite, JSONL o un webhook sean
detalles sustituibles y no dependencias del cálculo.
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterable, Protocol, runtime_checkable

from governance_ai.governance.models import (
    AuditEvent, GovernanceConfiguration, Notification, OutcomeQuery,
    UsageQuery, UsageRecord, WorkItemOutcome,
)


class UsageSourceError(RuntimeError):
    """El backend de uso no pudo responder.

    El dominio la traduce a ``unknown``/``degraded``; nunca a coste cero.
    """


class OutcomeSourceError(RuntimeError):
    """El backend de resultados de trabajo (Jira, Trello, etc.) no pudo responder.

    El dominio la traduce a ``degraded``; nunca a throughput ni métricas cero.
    """


@runtime_checkable
class UsageSource(Protocol):
    def records(self, query: UsageQuery) -> Iterable[UsageRecord]:
        """Registros normalizados del intervalo ``[query.start, query.end)``.

        Una llamada por snapshot: el adaptador pagina internamente y no consulta
        una vez por ticket, equipo o modelo.
        """


@runtime_checkable
class OutcomeSource(Protocol):
    def outcomes(self, query: OutcomeQuery) -> Iterable[WorkItemOutcome]:
        """Work items normalizados del intervalo ``[query.start, query.end)``."""


@runtime_checkable
class ConfigurationSource(Protocol):
    def load(self) -> GovernanceConfiguration:
        """Configuración ya validada, venga de TOML local o de strings centrales."""


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Instante actual con timezone. El dominio no llama a ``datetime.now``."""


@runtime_checkable
class AuditSink(Protocol):
    def record(self, event: AuditEvent) -> None:
        """Persiste el evento. Ocurre después de la decisión y no la cambia."""


@runtime_checkable
class NotificationSink(Protocol):
    def send(self, notification: Notification) -> None:
        """Entrega el aviso. Un fallo aquí no pierde el snapshot ni la decisión."""


__all__ = [
    "AuditSink", "Clock", "ConfigurationSource", "NotificationSink",
    "OutcomeSource", "OutcomeSourceError", "UsageSource", "UsageSourceError",
]
