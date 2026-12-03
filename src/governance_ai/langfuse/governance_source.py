"""Adaptador Langfuse -> `UsageSource`: normaliza, no calcula.

Aquí se traduce la forma cruda de Langfuse (trazas paginadas, observaciones
paginadas y la Metrics API) al `UsageRecord` del dominio. Nada de este módulo
decide presupuestos, políticas ni totales: eso pasa después, sobre registros ya
normalizados.

Lecturas por snapshot, como máximo una por tipo de dato:

* trazas: una lectura paginada;
* observaciones: una lectura paginada, solo si la consulta pide grano de
  observación (modelo, tokens, caché, tarifas);
* Metrics API: una sola llamada agregada cuando se pide coste por modelo sin
  filtro de ticket ni de usuario, que es el camino barato que ya existía.

Nunca una llamada por ticket, equipo o modelo.
"""
from __future__ import annotations

import urllib.error
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable, Mapping

from governance_ai.core.clock import SystemClock
from governance_ai.core.validation import parse_iso_datetime, safe_decimal
from governance_ai.governance.models import (
    Dimension, Scope, UsageQuery, UsageRecord, ticket_prefix,
)
from governance_ai.governance.ports import UsageSourceError
from governance_ai.langfuse import backend

#: Claves de ``usageDetails`` que Langfuse usa para cada tipo de token.
INPUT_KEYS = ("input", "promptTokens", "prompt_tokens")
OUTPUT_KEYS = ("output", "completionTokens", "completion_tokens")
CACHE_READ_KEYS = ("cache_read_input_tokens", "cacheReadInputTokens")
CACHE_CREATION_KEYS = ("cache_creation_input_tokens", "cacheCreationInputTokens")

_decimal = safe_decimal


def _int(mapping: Mapping, keys: tuple[str, ...]) -> int:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            try:
                if isinstance(value, bool):
                    return 0
                parsed = Decimal(str(value))
                if (not parsed.is_finite()
                        or parsed != parsed.to_integral_value()):
                    return 0
                return int(parsed)
            except (InvalidOperation, TypeError, ValueError, OverflowError):
                return 0
    return 0


def _metric_tokens(value) -> int:
    """Acepta solo totales enteros; nunca trunca tokens fraccionarios."""
    try:
        parsed = Decimal(str(value))
        if (not parsed.is_finite()
                or parsed != parsed.to_integral_value()):
            return 0
        return int(parsed)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return 0


def _metadata(trace: Mapping) -> dict:
    """Aplana ``metadata`` y ``metadata.resourceAttributes`` en un solo mapa."""
    raw = trace.get("metadata")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("Langfuse metadata debe ser un objeto")
    nested = raw.get("resourceAttributes")
    if nested is not None and not isinstance(nested, dict):
        raise ValueError("Langfuse resourceAttributes debe ser un objeto")
    merged = dict(nested) if isinstance(nested, dict) else {}
    merged.update({key: value for key, value in raw.items()
                   if key != "resourceAttributes"})
    return merged


def _attribute(trace: Mapping, name: str) -> str | None:
    value = _metadata(trace).get(name)
    return str(value) if value not in (None, "") else None


def _strict_attribute(trace: Mapping, name: str) -> str | None:
    """Lee una identidad de metadata sin convertir objetos en claves."""
    value = _metadata(trace).get(name)
    if value in (None, ""):
        return None
    if (not isinstance(value, str) or not value.strip()
            or value != value.strip()):
        raise ValueError(f"Langfuse {name} debe ser texto no vacío")
    return value


def _text_field(mapping: Mapping, name: str) -> str | None:
    """Valida campos de identidad sin fabricar claves desde objetos JSON."""
    value = mapping.get(name)
    if value is not None and (not isinstance(value, str)
                              or (name in {"id", "traceId",
                                           "providedModelName", "model"}
                                  and value != value.strip())):
        raise ValueError(f"Langfuse {name} debe ser texto o None")
    return value


def unknown_instant(query: UsageQuery) -> datetime:
    """Dónde colocar un registro cuya marca de tiempo no se puede leer.

    El último instante de la ventana consultada, no «ahora» ni su principio:
    «ahora» coincide con el final abierto ``[inicio, fin)`` y el registro
    desaparecería del informe; el principio lo sacaría de cualquier periodo de
    calendario más corto —el mes en curso, por ejemplo— aunque el gasto acabe de
    ocurrir.
    """
    now = SystemClock().now()
    target = min(now, query.end) - timedelta(microseconds=1)
    return max(query.start, target)


def _timestamp(raw, fallback: datetime | None = None) -> datetime:
    """Instante en UTC; una marca ilegible no puede tumbar un informe entero."""
    default = fallback or SystemClock().now()
    dt = raw if isinstance(raw, datetime) else parse_iso_datetime(raw)
    if dt is None:
        return default
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _within(query: UsageQuery, records: list[UsageRecord]) -> list[UsageRecord]:
    """Recorta al intervalo exacto ``[inicio, fin)`` que pidió la consulta.

    Ninguna de las dos lecturas de Langfuse acota por el final: a las trazas se
    les pide «desde» y a las observaciones un número de días que termina en
    «ahora», que casi nunca es el fin de la ventana. Sin este recorte, un
    informe del 10 al 11 de agosto incluía gasto del 12. Se filtra después de
    normalizar, sobre marcas ya en UTC, y no cuesta ninguna llamada extra.
    """
    return [record for record in records if query.contains(record.timestamp)]


def project_of(ticket: str | None) -> str | None:
    """Proyecto = prefijo del ticket. ``GOV-42`` pertenece a ``GOV``."""
    return ticket_prefix(ticket)


class LangfuseUsageSource:
    """`UsageSource` sobre el seam único `governance_ai.langfuse.backend`.

    ``identities`` canonicaliza el usuario (el mismo mapa que aplica el proxy) y
    ``teams`` traduce el email canónico a equipo. Ambos son configuración, no
    dominio, y por eso se resuelven aquí.
    """

    def __init__(self, identities: Mapping[str, str] | None = None,
                 teams: Mapping[str, str] | None = None) -> None:
        self._identities = dict(identities or {})
        self._teams = dict(teams or {})

    # -- normalización -----------------------------------------------------
    def canonical_user(self, user_id) -> str | None:
        if user_id in (None, ""):
            return None
        if (not isinstance(user_id, str) or not user_id.strip()
                or user_id != user_id.strip()):
            raise ValueError("Langfuse userId debe ser texto no vacío")
        return self._identities.get(user_id, user_id)

    def _scope(self, trace: Mapping) -> Scope:
        ticket = backend.ticket_of(trace)
        ticket = None if ticket == "untracked" else ticket
        raw_user = trace["userId"] if "userId" in trace else None
        if raw_user in (None, ""):
            raw_user = _strict_attribute(trace, "user.id")
        user = self.canonical_user(raw_user)
        return Scope(
            ticket=ticket,
            project=project_of(ticket),
            epic=_strict_attribute(trace, "epic.id"),
            user=user,
            team=self._teams.get(user) if user else None,
        )

    def trace_record(self, trace: Mapping,
                     fallback: datetime | None = None) -> UsageRecord:
        observations = trace.get("observations")
        if observations is None:
            observations = []
        trace_id = _text_field(trace, "id") or ""
        try:
            if isinstance(observations, list):
                observation_count = len(observations)
            elif (isinstance(observations, int)
                  and not isinstance(observations, bool)
                  and observations >= 0):
                observation_count = observations
            else:
                raise ValueError("debe ser una lista o un entero no negativo")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "Langfuse observations debe ser una lista o un entero no negativo") from exc
        return UsageRecord(
            trace_id=trace_id,
            timestamp=_timestamp(trace.get("timestamp"), fallback),
            cost=_decimal(trace.get("totalCost")),
            scope=self._scope(trace),
            observations=observation_count,
        )

    def observation_record(self, observation: Mapping, scope: Scope,
                           fallback: datetime | None = None) -> UsageRecord:
        usage = observation.get("usageDetails")
        if usage is None:
            usage = {}
        elif not isinstance(usage, dict):
            raise ValueError("Langfuse usageDetails debe ser un objeto")
        model = (_text_field(observation, "providedModelName")
                 or _text_field(observation, "model") or None)
        trace_id = _text_field(observation, "traceId") or ""
        observation_id = _text_field(observation, "id")
        cost = observation.get("calculatedTotalCost")
        if cost is None:
            cost = observation.get("totalCost")
        input_tokens = _int(usage, INPUT_KEYS)
        output_tokens = _int(usage, OUTPUT_KEYS)
        cache_read = _int(usage, CACHE_READ_KEYS)
        cache_creation = _int(usage, CACHE_CREATION_KEYS)
        if not (input_tokens or output_tokens or cache_read or cache_creation):
            # Algunas observaciones solo traen el total agregado.
            output_tokens = _int(usage, ("total",))
        return UsageRecord(
            trace_id=trace_id,
            observation_id=observation_id or f"{trace_id}:{model}",
            timestamp=_timestamp(observation.get("startTime")
                                 or observation.get("timestamp"), fallback),
            cost=_decimal(cost),
            scope=Scope(ticket=scope.ticket, project=scope.project, epic=scope.epic,
                        user=scope.user, team=scope.team, model=str(model) if model else None),
            input_tokens=input_tokens, output_tokens=output_tokens,
            cache_read_tokens=cache_read, cache_creation_tokens=cache_creation,
            observations=0,
        )

    # -- lecturas ----------------------------------------------------------
    def _traces(self, query: UsageQuery) -> list[UsageRecord]:
        fallback = unknown_instant(query)
        return [self.trace_record(trace, fallback)
                for trace in backend.traces(since=query.start, until=query.end)]

    def _observations(self, query: UsageQuery, scopes: Mapping[str, Scope]
                      ) -> list[UsageRecord]:
        days = max(1, int(query.measured_days + 0.999))
        fallback = unknown_instant(query)
        records = []
        for observation in backend.observations(days, since=query.start, until=query.end):
            # Validar antes de usarlo como clave evita que una lista/objeto
            # malformado provoque TypeError fuera del error de fuente normalizado.
            trace_id = _text_field(observation, "traceId") or ""
            records.append(self.observation_record(
                observation, scopes.get(trace_id, Scope()), fallback))
        return records

    def _model_metrics(self, query: UsageQuery) -> list[UsageRecord]:
        """Una consulta agregada para el coste por modelo de toda la organización."""
        rows = backend.metrics({
            "view": "observations",
            "metrics": [{"measure": "totalCost", "aggregation": "sum"},
                        {"measure": "totalTokens", "aggregation": "sum"}],
            "dimensions": [{"field": "providedModelName"}],
            "fromTimestamp": query.start.isoformat(),
            "toTimestamp": query.end.isoformat(),
        })
        records = []
        for index, row in enumerate(rows):
            model = _text_field(row, "providedModelName")
            total_tokens = _metric_tokens(row.get("sum_totalTokens") or 0)
            records.append(UsageRecord(
                trace_id=f"metrics:{index}",
                observation_id=f"metrics:{index}",
                timestamp=query.start,
                cost=_decimal(row.get("sum_totalCost")),
                scope=Scope(model=model if model else None),
                # La Metrics API devuelve el total; el desglose no viaja.
                output_tokens=total_tokens,
                observations=0,
            ))
        return records

    def records(self, query: UsageQuery) -> Iterable[UsageRecord]:
        filtered = any((query.scope.ticket, query.scope.user, query.scope.project,
                        query.scope.team, query.scope.epic, query.scope.organization))
        if query.allow_aggregate and query.dimension is Dimension.MODEL and filtered:
            query = replace(query, allow_aggregate=False, include_traces=True,
                            include_observations=True)
        try:
            if (query.allow_aggregate and query.dimension is Dimension.MODEL
                    and not filtered):
                return self._model_metrics(query)
            if query.include_traces and query.include_observations:
                raw_traces, raw_observations = backend.usage_bundle(
                    query.start, query.end)
                fallback = unknown_instant(query)
                traces = [self.trace_record(trace, fallback)
                          for trace in raw_traces]
                scopes = {record.trace_id: record.scope for record in traces}
                observations = [self.observation_record(
                    observation,
                    scopes.get(_text_field(observation, "traceId") or "", Scope()),
                    fallback) for observation in raw_observations]
                return _within(query, [*traces, *observations])
            traces = self._traces(query) if query.include_traces else []
            if not query.include_observations:
                return _within(query, traces)
            # El scope de una observación se toma de su traza aunque esa traza
            # caiga fuera del intervalo: recortar antes dejaría sin ticket a una
            # observación que sí pertenece a la ventana.
            scopes = {record.trace_id: record.scope for record in traces}
            return _within(query, [*traces, *self._observations(query, scopes)])
        except urllib.error.HTTPError as exc:
            # El cuerpo de error también pertenece a una respuesta remota: no
            # lo leas completo solo para mostrar un diagnóstico corto.
            body = exc.read(201)[:200].decode(errors="replace") if exc.fp else ""
            raise UsageSourceError(f"Langfuse HTTP {exc.code}: {body}") from exc
        except (OSError, ValueError, KeyError) as exc:
            raise UsageSourceError(f"{type(exc).__name__}: {exc}") from exc


__all__ = ["LangfuseUsageSource", "project_of", "unknown_instant"]
