#!/usr/bin/env python3
"""governance_ai.langfuse.backend — PHASE6 P-1: el seam único hacia el backend de trazas.

TODA la lectura de Langfuse pasa por aquí (4 accesos: trazas, observaciones,
métricas y el endpoint de ingesta OTLP que usa el proxy). Cambiar de Langfuse
Cloud a self-hosted = cambiar LANGFUSE_HOST. Cambiar a OTRO producto = tocar
solo este fichero (con la advertencia documentada en PHASE6.md §2: otro vendor
no calcula coste por modelo — se evalúa solo si Langfuse cambia precios/API).
"""
import json
import http.client
import io
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from datetime import datetime, timedelta
from decimal import Decimal

from governance_ai.core.clock import SystemClock
from governance_ai.core.i18n import t_default
from governance_ai.core.platform import (
    apply_env_file,
    basic_auth,
    langfuse_host,
)
from governance_ai.core.http_redirect import (
    HTTPResponseError,
    MAX_RESPONSE_BYTES,
    open_authenticated,
    read_response_limited,
)
from governance_ai.core.resilience import (
    GLOBAL_CIRCUIT_BREAKER,
    FailureCategory,
    classify_exception,
    classify_http,
)
from governance_ai.core.validation import (
    positive_float_env,
    positive_int_env,
    parse_iso_datetime,
    safe_decimal,
)

apply_env_file()

_positive_int_env = positive_int_env
_finite_float_env = positive_float_env
ResponseBodyError = HTTPResponseError
_read_response_limited = read_response_limited
MAX_RESPONSE_BYTES = MAX_RESPONSE_BYTES

HOST = langfuse_host()
OTEL_INGEST_PATH = "/api/public/otel/v1/traces"
_TRACE_ATTRIBUTION_KEYS = ("ticket.id", "epic.id", "user.id")

TRANSPORT_SETTINGS = {
    "GOVAI_LANGFUSE_TIMEOUT": (30.0, positive_float_env, {}),
    "GOVAI_LANGFUSE_V2_PAGE_LIMIT": (100, positive_int_env, {"maximum": 1000}),
    "GOVAI_LANGFUSE_MAX_PAGES": (1000, positive_int_env, {}),
    "GOVAI_LANGFUSE_RETRIES": (2, positive_int_env, {}),
    "GOVAI_LANGFUSE_BACKOFF": (0.25, positive_float_env, {}),
    "GOVAI_LANGFUSE_BREAKER_COOLDOWN": (15.0, positive_float_env, {"allow_zero": True}),
}


def transport_value(name, *, env=None):
    default, validator, options = TRANSPORT_SETTINGS[name]
    return validator(name, default, env=env, **options)


#: Timeout de lectura. Generoso a propósito: una consulta paginada lenta pero
#: viva no es un fallo. Ajustable para instalaciones self-hosted lentas.
TIMEOUT = transport_value("GOVAI_LANGFUSE_TIMEOUT")
# The v2 query must never request prompt, response, or request-body content.
# Keep this closed in code; an environment override must not widen the privacy
# boundary for a production process.
V2_SAFE_FIELDS = "core,metadata,model,usage,trace_context"
V2_PAGE_LIMIT = transport_value("GOVAI_LANGFUSE_V2_PAGE_LIMIT")
MAX_PAGES = transport_value("GOVAI_LANGFUSE_MAX_PAGES")

RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
RETRY_MAX = transport_value("GOVAI_LANGFUSE_RETRIES")
RETRY_BACKOFF = transport_value("GOVAI_LANGFUSE_BACKOFF")
MAX_BACKOFF = 2.0


def _current_timeout(timeout: float | None = None) -> float:
    if timeout is not None:
        return float(timeout)
    return _finite_float_env("GOVAI_LANGFUSE_TIMEOUT", TIMEOUT)

#: Cortacircuitos. Una vista del panel lanza varias consultas independientes;
#: medido con la fuente caída, `/panel/coste` hacía 4 llamadas y pagaba el mismo
#: fallo de conexión en las 4 (2,05 s cada una = 8,3 s de página en blanco antes
#: de pintar la tarjeta de "no comprobable"). Con un host colgado en vez de
#: rechazado serían 4 x TIMEOUT. Tras un fallo de conexión, las siguientes
#: llamadas dentro de la ventana fallan al instante con el mismo error, así que
#: el render degradado cuesta un intento, no uno por consulta.
#:
#: Solo abre ante fallos de CONEXIÓN. Un 4xx/5xx significa que el servicio está
#: vivo y contesta: eso es un error de la consulta, no de la fuente, y no debe
#: silenciar las consultas siguientes.
BREAKER_COOLDOWN = transport_value("GOVAI_LANGFUSE_BREAKER_COOLDOWN")

_breaker: dict[str, tuple[float, BaseException]] = {}


def transport_snapshot():
    return {"GOVAI_LANGFUSE_TIMEOUT": TIMEOUT, "GOVAI_LANGFUSE_V2_PAGE_LIMIT": V2_PAGE_LIMIT,
            "GOVAI_LANGFUSE_MAX_PAGES": MAX_PAGES, "GOVAI_LANGFUSE_RETRIES": RETRY_MAX,
            "GOVAI_LANGFUSE_BACKOFF": RETRY_BACKOFF, "GOVAI_LANGFUSE_BREAKER_COOLDOWN": BREAKER_COOLDOWN}


def configure_transport(values):
    """Apply a complete validated startup snapshot before serving requests."""
    global TIMEOUT, V2_PAGE_LIMIT, MAX_PAGES, RETRY_MAX, RETRY_BACKOFF, BREAKER_COOLDOWN
    if set(values) != set(TRANSPORT_SETTINGS):
        raise ValueError("incomplete Langfuse transport settings")
    effective = {key: os.environ.get(key, str(value)) for key, value in values.items()}
    parsed = {key: transport_value(key, env=effective) for key in TRANSPORT_SETTINGS}
    TIMEOUT, V2_PAGE_LIMIT, MAX_PAGES, RETRY_MAX, RETRY_BACKOFF, BREAKER_COOLDOWN = (
        parsed["GOVAI_LANGFUSE_TIMEOUT"], parsed["GOVAI_LANGFUSE_V2_PAGE_LIMIT"],
        parsed["GOVAI_LANGFUSE_MAX_PAGES"], parsed["GOVAI_LANGFUSE_RETRIES"],
        parsed["GOVAI_LANGFUSE_BACKOFF"], parsed["GOVAI_LANGFUSE_BREAKER_COOLDOWN"])


_open = open_authenticated


def reset_breaker() -> None:
    """Olvida el estado del cortacircuitos (aislamiento entre pruebas)."""
    _breaker.clear()
    GLOBAL_CIRCUIT_BREAKER.reset("langfuse")


def _breaker_open_for(host: str):
    """Devuelve la excepción a relanzar si el corte sigue vigente, o None."""
    if BREAKER_COOLDOWN <= 0:
        return None
    entry = _breaker.get(host)
    if entry is None:
        return None
    opened_at, exc = entry
    if time.monotonic() - opened_at < BREAKER_COOLDOWN:
        return exc
    # Semiabierto: pasada la ventana se vuelve a intentar de verdad, para que
    # una fuente recuperada se note sin reiniciar el panel.
    _breaker.pop(host, None)
    return None


def _get(path: str, params: dict, timeout=None):
    host = HOST
    persistent_pending = GLOBAL_CIRCUIT_BREAKER.is_blocked("langfuse")
    if persistent_pending is not None:
        raise urllib.error.HTTPError(
            f"{host}{path}", persistent_pending.status or 429,
            persistent_pending.detail,
            {"Retry-After": str(int(persistent_pending.retry_after or 1))},
            None,
        )
    pending = _breaker_open_for(host)
    if pending is not None:
        raise pending
    effective_timeout = _current_timeout(timeout)
    max_retries = _positive_int_env("GOVAI_LANGFUSE_RETRIES", RETRY_MAX)
    base_backoff = _finite_float_env("GOVAI_LANGFUSE_BACKOFF", RETRY_BACKOFF)

    query_str = urllib.parse.urlencode(params)
    url = f"{host}{path}?{query_str}" if query_str else f"{host}{path}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Basic {auth()}"})

    for attempt in range(max_retries + 1):
        try:
            with _open(req, timeout=effective_timeout) as resp:
                body = json.loads(_read_response_limited(resp))
            _breaker.pop(host, None)
            GLOBAL_CIRCUIT_BREAKER.record_success("langfuse")
            return body
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read(4097)[:4096]
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                exc.close()
            # La clasificación solo necesita un prefijo acotado, pero no debe
            # dejar el HTTPError sin cuerpo para el llamante que lo registre.
            replay = io.BytesIO(body)
            exc.fp = replay
            exc.file = replay
            exc.read = replay.read
            headers = exc.headers if hasattr(exc, "headers") else None
            verdict = classify_http(
                exc.code, body, headers, maximum_retry_after=3600.0,
            )
            if verdict.category in {
                FailureCategory.QUOTA_EXCEEDED,
                FailureCategory.RATE_LIMITED,
            }:
                GLOBAL_CIRCUIT_BREAKER.record("langfuse", verdict)
            if verdict.retryable and attempt < max_retries:
                delay = verdict.retry_after
                if delay is None:
                    delay = base_backoff * (2 ** attempt)
                time.sleep(min(MAX_BACKOFF, max(base_backoff * (2 ** attempt), delay)))
                continue
            # El servicio responde: no es fallo de fuente.
            raise
        except (http.client.HTTPException, UnicodeDecodeError) as exc:
            raise HTTPResponseError(t_default("http.invalid_response")) from exc
        except (urllib.error.URLError, OSError) as exc:
            verdict = classify_exception(exc)
            # Se conserva el contrato histórico: los timeouts se reintentan;
            # un rechazo de conexión abre el corte tras un único intento.
            if verdict.category is FailureCategory.TIMEOUT and attempt < max_retries:
                delay = verdict.retry_after
                if delay is None:
                    delay = base_backoff * (2 ** attempt)
                time.sleep(min(MAX_BACKOFF, max(base_backoff * (2 ** attempt), delay)))
                continue
            if verdict.category in {FailureCategory.TIMEOUT, FailureCategory.NETWORK_ERROR}:
                _breaker[host] = (time.monotonic(), exc)
            raise


def auth() -> str:
    return basic_auth(os.environ["LANGFUSE_PUBLIC_KEY"], os.environ["LANGFUSE_SECRET_KEY"])


def _paged(path: str, since: datetime, until: datetime | None = None):
    is_obs = "observations" in path
    seen_ids: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        if is_obs:
            params = {"limit": 100, "page": page,
                      "fromStartTime": since.isoformat()}
            if until is not None:
                params["toStartTime"] = until.isoformat()
        else:
            params = {"limit": 100, "page": page,
                      "fromTimestamp": since.isoformat()}
            if until is not None:
                params["toTimestamp"] = until.isoformat()
        body = _get(path, params)
        if not isinstance(body, dict):
            raise ValueError("Langfuse legacy devolvió una respuesta inválida")
        data = body.get("data", [])
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ValueError("Langfuse legacy devolvió data inválido")
        for row in data:
            identifier = row.get("id")
            if isinstance(identifier, str) and identifier:
                if identifier in seen_ids:
                    raise ValueError(t_default("langfuse.duplicate_record"))
                seen_ids.add(identifier)
        yield from data
        meta = body.get("meta", {})
        if not isinstance(meta, dict):
            raise ValueError("Langfuse legacy devolvió meta inválido")
        total_pages = meta.get("totalPages", page)
        if isinstance(total_pages, bool):
            raise ValueError("Langfuse legacy devolvió totalPages inválido")
        if isinstance(total_pages, float) and not total_pages.is_integer():
            raise ValueError("Langfuse legacy devolvió totalPages inválido")
        try:
            total_pages = int(total_pages)
        except (TypeError, ValueError) as exc:
            raise ValueError("Langfuse legacy devolvió totalPages inválido") from exc
        if total_pages == 0:
            if not data:
                return
            raise ValueError("Langfuse legacy devolvió totalPages inválido")
        if total_pages < 1:
            raise ValueError("Langfuse legacy devolvió totalPages inválido")
        if page >= total_pages:
            return
    raise ValueError("Langfuse legacy superó el máximo de páginas")


def _paged_v2(since: datetime, until: datetime):
    """Observaciones v2 acotadas y paginadas por cursor, sin campos de contenido."""
    cursor = None
    seen: set[str] = set()
    fields = V2_SAFE_FIELDS
    page_limit = _positive_int_env("GOVAI_LANGFUSE_V2_PAGE_LIMIT", V2_PAGE_LIMIT, 1000)
    for _page in range(MAX_PAGES):
        params = {
            "fields": fields,
            "limit": page_limit,
            "fromStartTime": since.isoformat(),
            "toStartTime": until.isoformat(),
        }
        if cursor:
            params["cursor"] = cursor
        body = _get("/api/public/v2/observations", params)
        if not isinstance(body, dict):
            raise ValueError("Langfuse v2 devolvió una respuesta inválida")
        data = body.get("data")
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ValueError("Langfuse v2 devolvió data inválido")
        yield from data
        meta = body.get("meta")
        if meta is None:
            meta = {}
        if not isinstance(meta, dict):
            raise ValueError("Langfuse v2 devolvió meta inválido")
        next_cursor = meta.get("cursor")
        if next_cursor is None or next_cursor == "":
            return
        if not isinstance(next_cursor, str) or not next_cursor.strip():
            raise ValueError("Langfuse v2 devolvió cursor inválido")
        if next_cursor in seen:
            raise ValueError("cursor Langfuse v2 estancado")
        seen.add(next_cursor)
        cursor = next_cursor
    raise ValueError("Langfuse v2 superó el máximo de páginas")


def _cost(value) -> Decimal:
    return safe_decimal(value)


def _obs_cost(row: dict) -> Decimal:
    """Calculated cost takes precedence over totalCost if present."""
    cost_val = row.get("calculatedTotalCost")
    if cost_val is None:
        cost_val = row.get("totalCost")
    return _cost(cost_val)


def _extract_obs_ids(in_window_obs: list[dict]) -> list[str]:
    """Preserve only source identities; missing IDs make the response invalid."""
    obs_ids = [o.get("id") for o in in_window_obs]
    if any(not isinstance(oid, str) or not oid.strip() or oid != oid.strip()
           for oid in obs_ids):
        raise ValueError(t_default("langfuse.invalid_identity"))
    if len(set(obs_ids)) != len(obs_ids):
        raise ValueError(t_default("langfuse.duplicate_observation"))
    return obs_ids


def _earliest_start(values, default):
    earliest = None
    for value in values:
        candidate, current = parse_iso_datetime(value), parse_iso_datetime(earliest)
        if earliest is None or (candidate < current if candidate is not None and current is not None
                                else value < earliest):
            earliest = value
    return default if earliest is None else earliest


def _traces_from_observations(rows):
    """Reconstruye el grano de traza sin descargar prompt/respuesta ni hacer N+1."""
    grouped: "OrderedDict[str, dict]" = OrderedDict()
    seen_observations: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Langfuse v2 devolvió una observación inválida")
        trace_id = row.get("traceId")
        observation_id = row.get("id")
        start_time = row.get("startTime")
        if (not isinstance(trace_id, str) or not trace_id.strip()
                or trace_id != trace_id.strip()
                or not isinstance(observation_id, str) or not observation_id.strip()
                or observation_id != observation_id.strip()
                or not isinstance(start_time, str) or not start_time.strip()
                or start_time != start_time.strip()):
            raise ValueError("Langfuse v2 devolvió identificadores o fecha inválidos")
        if observation_id in seen_observations:
            raise ValueError(t_default("langfuse.duplicate_observation"))
        seen_observations.add(observation_id)
        raw_user_id = row.get("userId")
        if (raw_user_id not in (None, "")
                and (not isinstance(raw_user_id, str) or not raw_user_id.strip())):
            raise ValueError("Langfuse v2 devolvió userId inválido")
        trace = grouped.setdefault(trace_id, {
            "id": trace_id, "timestamp": start_time,
            "totalCost": Decimal(0), "metadata": {}, "observations": [],
            "userId": raw_user_id or None,
        })
        if raw_user_id:
            if trace["userId"] not in (None, raw_user_id):
                raise ValueError(
                    "Langfuse v2 devolvió userId conflictivo para una traza")
            trace["userId"] = raw_user_id
        trace["totalCost"] += _obs_cost(row)
        trace["observations"].append(observation_id)
        metadata = row.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Langfuse v2 devolvió metadata inválida")
        if isinstance(metadata, dict):
            # Solo la atribución llega al grano de traza. El resto puede ser
            # contenido sensible y, además, sobrescribir silenciosamente el
            # ticket de otra observación de la misma traza.
            effective = {}
            nested = metadata.get("resourceAttributes")
            if nested is not None and not isinstance(nested, dict):
                raise ValueError(
                    "Langfuse v2 devolvió resourceAttributes inválidos")
            if isinstance(nested, dict):
                effective.update({key: nested[key]
                                  for key in _TRACE_ATTRIBUTION_KEYS
                                  if key in nested and nested[key] not in (None, "")})
            effective.update({key: metadata[key]
                              for key in _TRACE_ATTRIBUTION_KEYS
                              if key in metadata and metadata[key] not in (None, "")})
            for key, value in effective.items():
                if (key in trace["metadata"]
                        and trace["metadata"][key] != value):
                    raise ValueError(
                        "Langfuse v2 devolvió metadata de atribución conflictiva "
                        "para una traza")
                trace["metadata"][key] = value
        trace["timestamp"] = _earliest_start((trace["timestamp"], start_time), start_time)
    for trace in grouped.values():
        trace["totalCost"] = str(trace["totalCost"])
        yield trace


def _normalize_legacy_bundle(since: datetime, until: datetime):
    """Normaliza trazas y observaciones del par legacy acotando el coste al periodo."""
    traces_rows = list(_paged("/api/public/traces", since, until))
    observation_rows = list(_paged("/api/public/observations", since, until))
    traces_by_id = {}
    for t in traces_rows:
        if isinstance(t, dict):
            tid = t.get("id")
            if not isinstance(tid, str) or not tid.strip() or tid != tid.strip():
                raise ValueError(t_default("langfuse.invalid_identity"))
            traces_by_id[tid] = dict(t)
    obs_by_trace: dict[str, list[dict]] = {}
    for obs in observation_rows:
        if isinstance(obs, dict):
            tid = obs.get("traceId")
            if isinstance(tid, str) and tid.strip():
                obs_by_trace.setdefault(tid, []).append(obs)
    normalized_traces = []
    for tid, t in traces_by_id.items():
        in_window_obs = obs_by_trace.get(tid, [])
        if in_window_obs:
            in_window_cost = sum((_obs_cost(o) for o in in_window_obs), Decimal(0))
            t["totalCost"] = str(in_window_cost)
            t["observations"] = _extract_obs_ids(in_window_obs)
        else:
            t["totalCost"] = str(_cost(t.get("totalCost")))
            t["observations"] = list(t.get("observations") or [])
        normalized_traces.append(t)
    for tid, in_window_obs in obs_by_trace.items():
        if tid not in traces_by_id:
            in_window_cost = sum((_obs_cost(o) for o in in_window_obs), Decimal(0))
            trace_payload = None
            try:
                single = _get(f"/api/public/traces/{tid}", {})
                if isinstance(single, dict) and single.get("id") == tid:
                    trace_payload = dict(single)
            except Exception:
                pass
            if trace_payload is None:
                earliest = _earliest_start(
                    (o.get("startTime") for o in in_window_obs if o.get("startTime")),
                    since.isoformat())
                trace_payload = {
                    "id": tid,
                    "timestamp": earliest,
                    "metadata": {},
                    "userId": next((o.get("userId") for o in in_window_obs if o.get("userId")), None),
                }
            if not trace_payload.get("metadata"):
                for o in in_window_obs:
                    if isinstance(o.get("metadata"), dict) and o["metadata"]:
                        trace_payload["metadata"] = dict(o["metadata"])
                        break
            trace_payload["totalCost"] = str(in_window_cost)
            trace_payload["observations"] = _extract_obs_ids(in_window_obs)
            normalized_traces.append(trace_payload)
    return normalized_traces, observation_rows


def usage_bundle(since: datetime, until: datetime):
    """Una sola lectura v2 devuelve ambos granos normalizados por el adaptador."""
    try:
        rows = list(_paged_v2(since, until))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        # Compatibilidad explícita con self-hosted Langfuse v3.
        return _normalize_legacy_bundle(since, until)
    # Un servidor v2 real siempre entrega traceId. Un self-hosted antiguo o un
    # doble hermético puede aceptar la ruta desconocida y devolver forma v1 con
    # HTTP 200; se detecta por contrato y se consulta el par legacy explícito.
    if rows:
        for row in rows:
            for field in ("traceId", "id", "startTime"):
                if field in row:
                    value = row[field]
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError(
                            f"Langfuse v2 devolvió {field} con tipo o valor inválido")
    if rows and any(not row.get("traceId") or not row.get("id")
                    or not row.get("startTime") for row in rows):
        traces_rows = list(_paged("/api/public/traces", since, until))
        observation_rows = list(_paged("/api/public/observations", since, until))
        return traces_rows, observation_rows
    return list(_traces_from_observations(rows)), rows


def traces(days: int = 30, since: datetime = None,
            until: datetime = None):
    """Itera las trazas de la ventana exacta [since, until)."""
    now = SystemClock().now()
    end = until or now
    start = since or end - timedelta(days=days)
    if end <= start:
        raise ValueError("Langfuse trace window must have a positive length")
    trace_rows, _ = usage_bundle(start, end)
    yield from trace_rows


def observations(days: int = 30, since: datetime = None,
                 until: datetime = None):
    """Itera las observaciones de la ventana exacta [since, until)."""
    now = SystemClock().now()
    end = until or now
    start = since or end - timedelta(days=days)
    if end <= start:
        raise ValueError("Langfuse observation window must have a positive length")
    _, rows = usage_bundle(start, end)
    yield from rows


def metrics(query: dict):
    """Metrics API: una consulta agregada (p. ej. coste por modelo)."""
    try:
        body = _get("/api/public/v2/metrics", {"query": json.dumps(query)})
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        body = _get("/api/public/metrics", {"query": json.dumps(query)})
    if not isinstance(body, dict):
        raise ValueError("Langfuse Metrics API devolvió una respuesta inválida")
    data = body.get("data", [])
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise ValueError("Langfuse Metrics API devolvió data inválido")
    return data


def ticket_of(trace: dict) -> str:
    """Extracción canónica del ticket de una traza (plana o anidada)."""
    md = trace.get("metadata")
    if md is None:
        md = {}
    elif not isinstance(md, dict):
        raise ValueError("Langfuse metadata debe ser un objeto")
    if isinstance(md, dict):
        flat_ticket = md.get("ticket.id")
        if flat_ticket not in (None, ""):
            if (not isinstance(flat_ticket, str) or not flat_ticket.strip()
                    or flat_ticket != flat_ticket.strip()):
                raise ValueError("Langfuse ticket.id debe ser texto no vacío")
            return flat_ticket
        nested = md.get("resourceAttributes")
        if nested is None:
            nested = {}
        elif not isinstance(nested, dict):
            raise ValueError("Langfuse resourceAttributes debe ser un objeto")
        if isinstance(nested, dict):
            nested_ticket = nested.get("ticket.id")
            if nested_ticket not in (None, ""):
                if (not isinstance(nested_ticket, str) or not nested_ticket.strip()
                        or nested_ticket != nested_ticket.strip()):
                    raise ValueError("Langfuse ticket.id debe ser texto no vacío")
                return nested_ticket
    return "untracked"
