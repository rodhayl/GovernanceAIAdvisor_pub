#!/usr/bin/env python3
"""governance_ai.agent.proxy_runtime — traductor OTLP local: Claude Code / Codex -> Langfuse.

Por qué existe (ver PLAN_MVP.md §0.5 y riesgo R11): Claude Code emite los tokens
como `input_tokens` / `output_tokens`, mientras que Langfuse solo deriva uso y
coste de `gen_ai.usage.*`. Sin traducción, cada traza llega con totalCost = 0 y
el sistema de gobernanza de coste no gobierna ningún coste.

Este proceso escucha OTLP/HTTP+JSON en 127.0.0.1, reescribe los atributos y
reenvía la traza a Langfuse Cloud. No persiste nada: es un traductor sin estado,
no un backend.

Uso:
    LANGFUSE_PUBLIC_KEY=... LANGFUSE_SECRET_KEY=... scripts/otel-langfuse-proxy.py

Variables:
    LANGFUSE_HOST   (default https://cloud.langfuse.com)
    PROXY_PORT      (default 4318)
"""
import base64
import contextvars
from collections.abc import Iterable
from datetime import datetime, timezone
import hashlib
import http.client
import json
import math
import os
import re
import struct
import sys
import threading
import time
import urllib.parse as _urlparse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from governance_ai import __version__
from governance_ai.core.proxy_config import transport_value
from governance_ai.core.proxy_events import (
    _RECENT_EVENTS_LOCK,
    _events_file,
    get_recent_events as get_recent_events,
)
from governance_ai.core.resilience import parse_retry_after
from governance_ai.core.platform import basic_auth, config_dir, langfuse_host, parse_csv_list, state_dir  # noqa: F401
from governance_ai.core.validation import (
    load_mapping_file,
    boolean_env,
    positive_float_env,
    positive_int_env,
    validate_port,
)

HOST = langfuse_host()


def _port_env(name: str, default: int) -> int:
    return validate_port(os.environ.get(name), name, default=default, allow_zero=False)


PORT = _port_env("PROXY_PORT", 4318)
UPSTREAM = f"{HOST}/api/public/otel/v1/traces"
AUTH = ""  # lo rellena _auth() al arrancar el servidor
_REMOTE_IDENTITY = contextvars.ContextVar("govai_remote_identity", default=None)
_UPSTREAM_DEADLINE = contextvars.ContextVar("govai_upstream_deadline", default=None)


def set_remote_identity(identity: dict | None):
    """Set trusted attribution for the current request and return a reset token."""
    return _REMOTE_IDENTITY.set(identity)


def reset_remote_identity(token) -> None:
    _REMOTE_IDENTITY.reset(token)


def set_upstream_deadline(deadline: float | None):
    return _UPSTREAM_DEADLINE.set(deadline)


def reset_upstream_deadline(token) -> None:
    _UPSTREAM_DEADLINE.reset(token)

_positive_int_env = positive_int_env


def _finite_nonnegative_env(name: str, default: float) -> float:
    return positive_float_env(name, default, allow_zero=True)


UPSTREAM_TIMEOUT = transport_value("PROXY_UPSTREAM_TIMEOUT")
RETRIES = transport_value("PROXY_RETRIES")
RETRY_DELAY = transport_value("PROXY_RETRY_DELAY")  # 1s, 2s, 4s…
RETRYABLE_STATUS_CODES = {429, 502, 503, 504}
MAX_BACKOFF_SECONDS = 60.0


class UpstreamResult(tuple):
    def __new__(cls, status: int, body: bytes, headers: dict[str, str] | None = None):
        instance = super().__new__(cls, (status, body))
        instance.status = status
        instance.body = body
        instance.headers = headers or {}
        return instance


PostResult = UpstreamResult
ForwardResult = UpstreamResult


def _parse_retry_after(header_val: str | None, now: float | None = None) -> float | None:
    current = datetime.fromtimestamp(now, timezone.utc) if now is not None else None
    return parse_retry_after(header_val, maximum=MAX_BACKOFF_SECONDS, now=current)


# Los exporters reales suelen enviar lotes pequeños. Los límites dejan margen
# para una tanda grande de spans sin permitir que una cabecera o una expansión
# comprimida reserve memoria sin control. El cuerpo descomprimido admite cuatro
# veces el cuerpo HTTP porque gzip puede comprimir bastante un lote JSON.
MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
MAX_DECOMPRESSED_BODY_BYTES = 32 * 1024 * 1024
MAX_HTTP_LINE_BYTES = 8 * 1024
MAX_TRAILER_BYTES = 64 * 1024
MAX_TRAILERS = 64
MAX_UPSTREAM_RESPONSE_BYTES = 1 * 1024 * 1024


class PayloadLimitError(ValueError):
    """El cuerpo o una de sus expansiones supera el límite del proxy."""


class UpstreamResponseError(ValueError):
    """La respuesta de Langfuse supera el límite o tiene framing inválido."""

def _auth() -> str:
    """Se resuelve al arrancar el servidor, no al importar: así el módulo es
    testeable sin credenciales."""
    try:
        pk, sk = os.environ["LANGFUSE_PUBLIC_KEY"], os.environ["LANGFUSE_SECRET_KEY"]
    except KeyError as exc:
        sys.exit(f"falta {exc.args[0]} en el entorno")
    return basic_auth(pk, sk)

# Tokens: nombre emitido por el CLI -> nombre que Langfuse entiende.
# OJO (spike Codex 2026-07-10): Codex emite gen_ai.usage.* NATIVOS en sus spans de
# API y, ADEMÁS, totales agregados en codex.turn.token_usage.*. Estos últimos NO
# deben mapearse: Langfuse suma el usage de todas las observaciones del trace y
# contaríamos cada token dos veces.
TOKEN_MAP = {
    "input_tokens": "gen_ai.usage.input_tokens",
    "output_tokens": "gen_ai.usage.output_tokens",
    "cache_read_tokens": "gen_ai.usage.cache_read_input_tokens",
    "cache_creation_tokens": "gen_ai.usage.cache_creation_input_tokens",
    "gen_ai.usage.prompt_tokens": "gen_ai.usage.input_tokens",
    "gen_ai.usage.completion_tokens": "gen_ai.usage.output_tokens",
}

# Filtro de unidades (PHASE1 etapa 3): una sesión trivial de Codex emitió 311 spans.
# Langfuse cuenta trazas y observaciones como unidades. Con PROXY_COST_ONLY=1 solo se
# reenvían spans con tokens (los que producen coste); el resto se descarta.
COST_ONLY = boolean_env("PROXY_COST_ONLY")


def _load_identities() -> dict:
    """Mapa variante->canónica (PHASE2 O5): Claude imputa el email de la cuenta
    Anthropic y Codex el git config user.email; sin esto, una persona son dos."""
    return load_mapping_file("GOVAI_IDENTITIES", "identities.toml", "identities")


IDENTITIES = _load_identities()


def _kv(key, value):
    return {"key": key, "value": value}


def _as_text_scalar(value):
    """Extrae únicamente un escalar de texto (stringValue); descarta booleanos, números y estructuras."""
    if not isinstance(value, dict):
        return None
    if any(k in value for k in ("boolValue", "intValue", "doubleValue", "arrayValue", "kvlistValue", "bytesValue")):
        return None
    raw = value.get("stringValue")
    if isinstance(raw, str) and not isinstance(raw, bool):
        return raw
    return None


_MAX_INT_VALUE = 2**63 - 1  # 9_223_372_036_854_775_807
_MAX_UINT64_VALUE = 2**64 - 1  # OTLP timestamps are uint64 on the wire


def _uint64_value(value):
    """Return a canonical non-negative OTLP uint64 integer, or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= _MAX_UINT64_VALUE else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 20 or not raw.isdigit():
            return None
        try:
            parsed = int(raw)
        except (ValueError, OverflowError):
            return None
        return parsed if parsed <= _MAX_UINT64_VALUE else None
    return None


def _as_str(value):
    """Convierte un valor OTLP escalar a str; descarta booleanos y estructuras complejas."""
    if not isinstance(value, dict):
        return None
    if any(k in value for k in ("boolValue", "arrayValue", "kvlistValue", "bytesValue")):
        return None
    if "stringValue" in value:
        raw = value["stringValue"]
        return raw if isinstance(raw, str) and not isinstance(raw, bool) else None
    if "intValue" in value:
        raw = value["intValue"]
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return str(raw) if (0 <= raw <= _MAX_INT_VALUE or (-_MAX_INT_VALUE <= raw < 0)) else None
        if isinstance(raw, str):
            raw_s = raw.strip()
            digits = raw_s[1:] if raw_s.startswith("-") else raw_s
            if digits.isdigit() and len(digits) <= 18:
                return raw_s
        return None
    if "doubleValue" in value:
        raw = value["doubleValue"]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        try:
            d = float(raw)
            if math.isfinite(d) and not math.isnan(d):
                return str(raw)
        except (ValueError, OverflowError):
            return None
        return None
    return None


def _to_int_value(value):
    """Langfuse espera un número; acepta únicamente enteros exactos no negativos dentro de límites operativos."""
    if not isinstance(value, dict):
        return None
    if any(k in value for k in ("boolValue", "arrayValue", "kvlistValue", "bytesValue")):
        return None
    if "intValue" in value:
        raw = value["intValue"]
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return {"intValue": str(raw)} if (0 <= raw <= _MAX_INT_VALUE) else None
        if isinstance(raw, str):
            raw_s = raw.strip()
            if raw_s.isdigit() and len(raw_s) <= 18:
                try:
                    n = int(raw_s)
                    return {"intValue": str(n)} if (0 <= n <= _MAX_INT_VALUE) else None
                except (ValueError, OverflowError):
                    return None
        return None
    if "stringValue" in value:
        raw = value["stringValue"]
        if isinstance(raw, bool) or not isinstance(raw, str):
            return None
        raw_s = raw.strip()
        if raw_s.isdigit() and len(raw_s) <= 18:
            try:
                n = int(raw_s)
                return {"intValue": str(n)} if (0 <= n <= _MAX_INT_VALUE) else None
            except (ValueError, OverflowError):
                return None
        return None
    if "doubleValue" in value:
        raw = value["doubleValue"]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        try:
            d = float(raw)
            if math.isfinite(d) and not math.isnan(d) and d >= 0.0 and d <= _MAX_INT_VALUE and d.is_integer():
                return {"intValue": str(int(d))}
        except (ValueError, OverflowError):
            return None
        return None
    return None


def _to_float_value(value):
    """Return an OTLP double value without losing sub-dollar precision.
    Acepta únicamente valores de coma flotante finitos no negativos.
    Rechaza booleanos, infinitos, NaN, negativos y desbordamientos.
    """
    if not isinstance(value, dict):
        return None
    if any(k in value for k in ("boolValue", "arrayValue", "kvlistValue", "bytesValue")):
        return None
    if "doubleValue" in value:
        raw = value["doubleValue"]
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            return None
        if isinstance(raw, str) and (not raw.strip() or len(raw.strip()) > 128):
            return None
        try:
            d = float(raw)
            if math.isfinite(d) and not math.isnan(d) and d >= 0.0:
                return {"doubleValue": d}
        except (ValueError, TypeError, OverflowError):
            return None
        return None
    if "stringValue" in value:
        raw = value["stringValue"]
        if isinstance(raw, bool) or not isinstance(raw, str):
            return None
        raw_s = raw.strip()
        if not raw_s or len(raw_s) > 128:
            return None
        try:
            d = float(raw_s)
            if math.isfinite(d) and not math.isnan(d) and d >= 0.0:
                return {"doubleValue": d}
        except (ValueError, TypeError, OverflowError):
            return None
        return None
    if "intValue" in value:
        raw = value["intValue"]
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            if raw < 0 or raw > _MAX_INT_VALUE:
                return None
            try:
                d = float(raw)
                if math.isfinite(d) and not math.isnan(d) and d >= 0.0:
                    return {"doubleValue": d}
            except (ValueError, TypeError, OverflowError):
                return None
            return None
        if isinstance(raw, str):
            raw_s = raw.strip()
            if not raw_s or len(raw_s) > 18 or not raw_s.isdigit():
                return None
            try:
                d = float(raw_s)
                if math.isfinite(d) and not math.isnan(d) and d >= 0.0:
                    return {"doubleValue": d}
            except (ValueError, TypeError, OverflowError):
                return None
            return None
    return None


def _is_safe_model_name(raw: str) -> bool:
    if not isinstance(raw, str):
        return False
    val = raw.strip()
    if not val or len(val) > 128:
        return False
    if ".." in val or "\\" in val or val.startswith(("/", ".", "~")) or val.endswith("/"):
        return False
    if val.startswith("file:"):
        return False
    return bool(re.fullmatch(r"[a-zA-Z0-9_.:-]+(/[a-zA-Z0-9_.:-]+)*", val))


def _is_safe_ticket_id(raw: str) -> bool:
    if not isinstance(raw, str):
        return False
    val = raw.strip()
    return val == "untracked" or bool(re.fullmatch(r"[A-Za-z0-9_]+-[0-9]+", val))


def _is_safe_user_id(raw: str) -> bool:
    if not isinstance(raw, str):
        return False
    val = raw.strip()
    if not val or len(val) > 256:
        return False
    if ".." in val or "/" in val or "\\" in val or val.startswith((".", "~")):
        return False
    return bool(re.fullmatch(r"[a-zA-Z0-9_.@+-]{1,256}", val))


def _is_safe_session_id(raw: str) -> bool:
    if not isinstance(raw, str):
        return False
    val = raw.strip()
    if not val or len(val) > 128:
        return False
    if ".." in val or "/" in val or "\\" in val or val.startswith((".", "~")):
        return False
    return bool(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", val))


def _stable_hex(parts, length):
    value = "\x1f".join(str(part) for part in parts if part is not None)
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:length]


def logs_to_traces(payload: dict) -> tuple[dict, int]:
    """Convert Claude Code ``api_request`` log events into cost-only spans.

    Claude Code documents metrics/logs as its stable accounting surface while
    distributed traces remain beta.  Recent releases can therefore emit valid
    trace observations with no usage.  The launcher sends logs as OTLP/JSON to
    this proxy; this function keeps only accounting attributes and creates one
    generation span per API request.  Prompt/response bodies and all other log
    events are intentionally ignored.
    """
    resource_spans = []
    converted = 0
    for resource_log in payload.get("resourceLogs", []):
        resource = resource_log.get("resource", {"attributes": []})
        resource_attrs = {
            item.get("key", ""): _as_text_scalar(item.get("value", {}))
            for item in resource.get("attributes", [])
        }
        ticket = resource_attrs.get("ticket.id", "untracked")
        if not (ticket and _is_safe_ticket_id(ticket)):
            ticket = "untracked"
        scopes = []
        for scope_log in resource_log.get("scopeLogs", []):
            spans = []
            for record in scope_log.get("logRecords", []):
                attrs = {
                    item.get("key", ""): item.get("value", {})
                    for item in record.get("attributes", [])
                }
                event_name = _as_text_scalar(attrs.get("event.name", {}))
                if event_name != "api_request":
                    continue
                raw_session = _as_text_scalar(attrs.get("session.id", {}))
                session = raw_session if (raw_session and _is_safe_session_id(raw_session)) else "session"
                request = (_as_text_scalar(attrs.get("request_id", {}))
                           or _as_text_scalar(attrs.get("client_request_id", {}))
                           or _as_text_scalar(attrs.get("event.sequence", {}))
                           or str(converted))
                start_raw = (record.get("timeUnixNano")
                             or record.get("observedTimeUnixNano")
                             or str(time.time_ns()))
                start = _uint64_value(start_raw)
                if start is None:
                    start = time.time_ns()
                duration_val = attrs.get("duration_ms", {})
                duration_ms = 0.0
                if isinstance(duration_val, dict):
                    if "doubleValue" in duration_val and isinstance(duration_val["doubleValue"], (int, float)) and not isinstance(duration_val["doubleValue"], bool):
                        try:
                            duration_ms = float(duration_val["doubleValue"])
                        except (ValueError, TypeError, OverflowError):
                            duration_ms = 0.0
                    elif "intValue" in duration_val and not isinstance(duration_val["intValue"], bool):
                        try:
                            duration_ms = float(duration_val["intValue"])
                        except (ValueError, TypeError, OverflowError):
                            duration_ms = 0.0
                    elif "stringValue" in duration_val and isinstance(duration_val["stringValue"], str) and not isinstance(duration_val["stringValue"], bool):
                        try:
                            duration_ms = float(duration_val["stringValue"])
                        except (ValueError, TypeError, OverflowError):
                            duration_ms = 0.0
                try:
                    if not math.isfinite(duration_ms) or duration_ms < 0.0:
                        duration_ms = 0.0
                    duration_ns = max(int(duration_ms * 1_000_000), 1)
                except (TypeError, ValueError, OverflowError):
                    duration_ns = 1
                end = min(start + duration_ns, _MAX_UINT64_VALUE)

                span_attrs = []
                for key in ("input_tokens", "output_tokens", "cache_read_tokens",
                            "cache_creation_tokens", "model", "session.id"):
                    if key in attrs:
                        span_attrs.append(_kv(key, attrs[key]))
                if "request_id" in attrs:
                    span_attrs.append(_kv("gen_ai.response.id", attrs["request_id"]))
                if "cost_usd" in attrs:
                    cost = _to_float_value(attrs["cost_usd"])
                    if cost is not None:
                        # Langfuse's native OTel mapping treats this as total cost.
                        span_attrs.append(_kv("gen_ai.usage.cost", cost))

                spans.append({
                    "traceId": _stable_hex((ticket, session), 32),
                    "spanId": _stable_hex((ticket, session, request), 16),
                    "name": "claude_code.api_request",
                    "kind": 3,
                    "startTimeUnixNano": str(start),
                    "endTimeUnixNano": str(end),
                    "attributes": span_attrs,
                })
                converted += 1
            if spans:
                scopes.append({
                    "scope": scope_log.get("scope", {"name": "claude-code-logs"}),
                    "spans": spans,
                })
        if scopes:
            resource_spans.append({"resource": resource, "scopeSpans": scopes})
    return {"resourceSpans": resource_spans}, converted


def _safe_int_val(by_key: dict, key: str) -> int:
    if key in by_key and isinstance(by_key[key], dict):
        tv = _to_int_value(by_key[key].get("value", {}))
        if tv and "intValue" in tv:
            try:
                return int(tv["intValue"])
            except (ValueError, TypeError, OverflowError):
                pass
    return 0


def _safe_float_val(by_key: dict, key: str) -> float:
    if key in by_key and isinstance(by_key[key], dict):
        fv = _to_float_value(by_key[key].get("value", {}))
        if fv and "doubleValue" in fv:
            return fv["doubleValue"]
    return 0.0


def transform(payload: dict) -> tuple[dict, int]:
    """Reescribe atributos in-place. Devuelve (payload, nº de spans tocados)."""
    touched = 0
    if not isinstance(payload, dict):
        return {"resourceSpans": []}, 0

    resource_spans = payload.get("resourceSpans")
    if not isinstance(resource_spans, list):
        payload["resourceSpans"] = []
        return payload, 0

    # Pasada previa: modelo por traza. En Codex, los tokens viajan en un span
    # (handle_responses) y el `model` en OTRO (el de turno): sin esta propagación,
    # el span de coste queda sin modelo, Langfuse no tarifica y el filtro
    # cost-only descarta justo el span que sabía el modelo.
    trace_models: dict = {}
    for rs in resource_spans:
        if not isinstance(rs, dict):
            continue
        scope_spans = rs.get("scopeSpans")
        if not isinstance(scope_spans, list):
            continue
        for ss in scope_spans:
            if not isinstance(ss, dict):
                continue
            spans = ss.get("spans")
            if not isinstance(spans, list):
                continue
            for span in spans:
                if not isinstance(span, dict):
                    continue
                attrs = span.get("attributes")
                if isinstance(attrs, list):
                    for a in attrs:
                        if isinstance(a, dict) and a.get("key") in ("gen_ai.request.model", "model"):
                            v = _as_text_scalar(a.get("value", {}))
                            if v and _is_safe_model_name(v) and "traceId" in span:
                                trace_models.setdefault(span["traceId"], v)

    for rs in resource_spans:
        if not isinstance(rs, dict):
            continue
        res_attrs = {}
        res = rs.get("resource")
        if isinstance(res, dict) and isinstance(res.get("attributes"), list):
            for a in res["attributes"]:
                if isinstance(a, dict) and "key" in a:
                    res_attrs[a["key"]] = a.get("value", {})

        raw_ticket = _as_text_scalar(res_attrs.get("ticket.id", {}))
        ticket = raw_ticket if (raw_ticket and _is_safe_ticket_id(raw_ticket)) else "untracked"
        raw_user = _as_text_scalar(res_attrs.get("user.id", {}))
        res_user = raw_user if (raw_user and _is_safe_user_id(raw_user)) else None
        # Rollup v3: epic/padre inyectados por el launcher desde Jira, si existen.
        hierarchy = {}
        for k in ("epic.id", "parent.id"):
            if k in res_attrs:
                hval = _as_text_scalar(res_attrs[k])
                if hval and _is_safe_ticket_id(hval):
                    hierarchy[k] = hval

        scope_spans = rs.get("scopeSpans")
        if not isinstance(scope_spans, list):
            continue

        for ss in scope_spans:
            if not isinstance(ss, dict):
                continue
            spans = ss.get("spans")
            if not isinstance(spans, list):
                continue
            for span in spans:
                if not isinstance(span, dict):
                    continue
                attrs = span.get("attributes")
                if not isinstance(attrs, list):
                    attrs = []
                    span["attributes"] = attrs

                by_key = {a["key"]: a for a in attrs if isinstance(a, dict) and "key" in a}
                changed = False

                # 1. Tokens -> gen_ai.usage.*  (B1: sin esto, totalCost = 0)
                mapped_now: set[str] = set()
                for src, dst in TOKEN_MAP.items():
                    if src in by_key and dst not in by_key:
                        num = _to_int_value(by_key[src].get("value", {}))
                        if num is not None:
                            kv_item = _kv(dst, num)
                            attrs.append(kv_item)
                            by_key[dst] = kv_item
                            mapped_now.add(dst)
                            changed = True

                # 1b. Claude Code informa input_tokens YA NETO, con la caché aparte.
                #     Langfuse 4.x lo interpreta al revés: toma input_tokens como bruto
                #     y calcula input - cache_read por su cuenta. Medido contra 4.8.0,
                #     el fixture claude-trace-b (2774 netos + 10743 de caché) acaba en
                #     input=0 y pierde el 99,3 % del importe. Se emite el bruto para que
                #     la resta de Langfuse aterrice en el número real. Solo se aplica a
                #     lo recién mapeado: una segunda pasada no vuelve a sumar.
                if "gen_ai.usage.input_tokens" in mapped_now:
                    cached_total = 0
                    for key in ("gen_ai.usage.cache_read_input_tokens",
                                "gen_ai.usage.cache_creation_input_tokens"):
                        if key in by_key:
                            num = _to_int_value(by_key[key].get("value", {}))
                            if num is not None:
                                cached_total += int(num["intValue"])
                    if cached_total:
                        net = _to_int_value(by_key["gen_ai.usage.input_tokens"].get("value", {}))
                        if net is not None:
                            by_key["gen_ai.usage.input_tokens"]["value"] = {
                                "intValue": str(int(net["intValue"]) + cached_total)}
                            changed = True

                # 2. ticket.id (y jerarquía v3) a metadata de primer nivel del trace (B3)
                if "langfuse.trace.metadata.ticket.id" not in by_key:
                    kv_item = _kv("langfuse.trace.metadata.ticket.id", {"stringValue": ticket})
                    attrs.append(kv_item)
                    by_key["langfuse.trace.metadata.ticket.id"] = kv_item
                    changed = True
                for hk, hv in hierarchy.items():
                    meta_key = f"langfuse.trace.metadata.{hk}"
                    if meta_key not in by_key:
                        kv_item = _kv(meta_key, {"stringValue": hv})
                        attrs.append(kv_item)
                        by_key[meta_key] = kv_item
                        changed = True

                # 3. userId real: el CLI pisa user.id con un hash anónimo (B2).
                #    Preferimos user.email del span; si no, el user.id del recurso.
                real_user = _as_text_scalar(by_key["user.email"].get("value", {})) if "user.email" in by_key else res_user
                real_user = IDENTITIES.get(real_user, real_user)
                if real_user and not _is_safe_user_id(real_user):
                    real_user = None
                if real_user:
                    if "user.id" in by_key:
                        by_key["user.id"]["value"] = {"stringValue": real_user}
                    else:
                        kv_item = _kv("user.id", {"stringValue": real_user})
                        attrs.append(kv_item)
                        by_key["user.id"] = kv_item
                    changed = True

                # 4a. Contabilidad de caché de Codex (spike 2026-07-10)
                DOTTED = "gen_ai.usage.cache_read.input_tokens"
                if DOTTED in by_key:
                    by_key[DOTTED]["key"] = "gen_ai.usage.cache_read_input_tokens"
                    by_key["gen_ai.usage.cache_read_input_tokens"] = by_key.pop(DOTTED)
                    changed = True

                # 4b. Codex emite el modelo como `model`
                has_usage = any(isinstance(a, dict) and a.get("key", "").startswith("gen_ai.usage.") for a in attrs)
                if has_usage and "gen_ai.request.model" not in by_key:
                    cand_model = (_as_text_scalar(by_key["model"].get("value", {})) if "model" in by_key
                                  else trace_models.get(span.get("traceId", "_")))
                    if cand_model and _is_safe_model_name(cand_model):
                        kv_item = _kv("gen_ai.request.model", {"stringValue": cand_model})
                        attrs.append(kv_item)
                        by_key["gen_ai.request.model"] = kv_item
                        changed = True

                # 5. Marcar como generation lo que tenga modelo
                if "gen_ai.request.model" in by_key and "langfuse.observation.type" not in by_key:
                    kv_item = _kv("langfuse.observation.type", {"stringValue": "generation"})
                    attrs.append(kv_item)
                    by_key["langfuse.observation.type"] = kv_item
                    changed = True

                span["attributes"] = attrs
                touched += 1 if changed else 0

        # 6. Filtro de cupo: descartar spans sin tokens (PROXY_COST_ONLY=1).
        if COST_ONLY:
            for ss in rs.get("scopeSpans", []):
                if isinstance(ss, dict) and isinstance(ss.get("spans"), list):
                    ss["spans"] = [
                        sp for sp in ss["spans"]
                        if isinstance(sp, dict) and any(
                            isinstance(a, dict) and a.get("key", "").startswith("gen_ai.usage.")
                            for a in sp.get("attributes", [])
                        )
                    ]
    return payload, touched


def _record_int_value(value: object) -> int:
    """Normaliza contadores internos sin convertir enteros arbitrariamente grandes."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if 0 <= value <= _MAX_INT_VALUE else 0
    if isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 18 or not raw.isdigit():
            return 0
        try:
            parsed = int(raw)
        except (ValueError, OverflowError):
            return 0
        return parsed if parsed <= _MAX_INT_VALUE else 0
    if isinstance(value, float):
        try:
            if math.isfinite(value) and value >= 0.0 and value.is_integer() and value <= _MAX_INT_VALUE:
                return int(value)
        except (ValueError, OverflowError):
            pass
    return 0


def record_event(evt: dict) -> None:
    if not isinstance(evt, dict):
        return
    clean_evt: dict[str, object] = {}
    if "timestamp" in evt:
        raw_ts = evt["timestamp"]
        ts = raw_ts.strip() if isinstance(raw_ts, str) else ""
        if len(ts) <= 32 and not any(c in ts for c in ("\r", "\n", "\x00")) and not _PATH_PATTERN.search(ts):
            clean_evt["timestamp"] = ts
    if "cli" in evt:
        raw_cli = evt["cli"]
        cli = raw_cli.strip().lower() if isinstance(raw_cli, str) else ""
        clean_evt["cli"] = "codex" if cli == "codex" else "claude"
    if "model" in evt:
        value_m = evt["model"]
        raw_m = value_m.strip() if isinstance(value_m, str) else ""
        if _is_safe_model_name(raw_m) and not _PATH_PATTERN.search(raw_m):
            clean_evt["model"] = raw_m
        else:
            clean_evt["model"] = "unknown"
    if "input_tokens" in evt:
        clean_evt["input_tokens"] = _record_int_value(evt["input_tokens"])
    if "output_tokens" in evt:
        clean_evt["output_tokens"] = _record_int_value(evt["output_tokens"])
    if "cache_tokens" in evt:
        clean_evt["cache_tokens"] = _record_int_value(evt["cache_tokens"])
    if "cost" in evt:
        raw_cost = evt["cost"]
        try:
            c = 0.0 if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float, str)) else float(raw_cost)
            clean_evt["cost"] = max(0.0, c) if math.isfinite(c) else 0.0
        except (ValueError, TypeError, OverflowError):
            clean_evt["cost"] = 0.0
    if "ticket" in evt:
        value_t = evt["ticket"]
        raw_t = value_t.strip() if isinstance(value_t, str) else ""
        if _is_safe_ticket_id(raw_t) and not _PATH_PATTERN.search(raw_t):
            clean_evt["ticket"] = raw_t
        else:
            clean_evt["ticket"] = "untracked"
    if "trace_id" in evt:
        value_tr = evt["trace_id"]
        raw_tr = value_tr.strip() if isinstance(value_tr, str) else ""
        if not _PATH_PATTERN.search(raw_tr) and re.fullmatch(r"[0-9a-fA-F]{1,64}", raw_tr):
            clean_evt["trace_id"] = raw_tr
        else:
            clean_evt["trace_id"] = "unknown"

    try:
        line = json.dumps(clean_evt, ensure_ascii=False, allow_nan=False) + "\n"
    except (TypeError, ValueError, OverflowError):
        return
    with _RECENT_EVENTS_LOCK:
        try:
            fpath = _events_file()
            fpath.parent.mkdir(parents=True, exist_ok=True)
            with open(fpath, "a", encoding="utf-8") as f:
                f.write(line)
            if fpath.exists():
                lines = fpath.read_text(encoding="utf-8").splitlines()
                if len(lines) > 200:
                    fpath.write_text("\n".join(lines[-100:]) + "\n", encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass


def _record_payload_events(payload: dict) -> None:
    if not isinstance(payload, dict):
        return
    for rs in payload.get("resourceSpans", []):
        if not isinstance(rs, dict):
            continue
        res_attrs = {}
        res = rs.get("resource")
        if isinstance(res, dict) and isinstance(res.get("attributes"), list):
            for a in res["attributes"]:
                if isinstance(a, dict) and "key" in a:
                    res_attrs[a["key"]] = a.get("value", {})

        raw_ticket = _as_text_scalar(res_attrs.get("ticket.id", {}))
        ticket = raw_ticket if (raw_ticket and _is_safe_ticket_id(raw_ticket)) else "untracked"
        service_name = _as_text_scalar(res_attrs.get("service.name", {}) or {}) or ""

        for ss in rs.get("scopeSpans", []):
            if not isinstance(ss, dict):
                continue
            for span in ss.get("spans", []):
                if not isinstance(span, dict):
                    continue
                attrs = span.get("attributes")
                if not isinstance(attrs, list):
                    continue
                by_key = {a["key"]: a for a in attrs if isinstance(a, dict) and "key" in a}
                has_usage = any(k.startswith("gen_ai.usage.") for k in by_key)
                if has_usage:
                    cand_model = (_as_text_scalar(by_key["gen_ai.request.model"].get("value", {}))
                                 if "gen_ai.request.model" in by_key
                                 else _as_text_scalar(by_key["model"].get("value", {})) if "model" in by_key
                                 else None)
                    model_val = cand_model if (cand_model and _is_safe_model_name(cand_model)) else "unknown"
                    in_tok = _safe_int_val(by_key, "gen_ai.usage.input_tokens")
                    out_tok = _safe_int_val(by_key, "gen_ai.usage.output_tokens")
                    cache_r = _safe_int_val(by_key, "gen_ai.usage.cache_read_input_tokens")
                    cache_c = _safe_int_val(by_key, "gen_ai.usage.cache_creation_input_tokens")
                    cost_val = _safe_float_val(by_key, "gen_ai.usage.cost")
                    span_name = span.get("name") or ""
                    cli_val = "codex" if "codex" in str(span_name).lower() or "codex" in str(service_name).lower() else "claude"
                    cand_span_ticket = (_as_text_scalar(by_key["langfuse.trace.metadata.ticket.id"].get("value", {}))
                                       if "langfuse.trace.metadata.ticket.id" in by_key else None)
                    span_ticket = cand_span_ticket if (cand_span_ticket and _is_safe_ticket_id(cand_span_ticket)) else ticket
                    record_event({
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "cli": cli_val,
                        "model": model_val,
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "cache_tokens": cache_r + cache_c,
                        "cost": cost_val,
                        "ticket": span_ticket,
                        "trace_id": span.get("traceId", "unknown"),
                    })


# ---------------------------------------------------------------------------
# Decodificador OTLP/protobuf (stdlib pura).
#
# Claude Code exporta las trazas SOLO en http/protobuf (con http/json manda un
# body vacío) y además con Transfer-Encoding: chunked. Langfuse acepta JSON a la
# salida, así que basta con decodificar: nunca hay que re-codificar protobuf.
# Wire format: tag = (field_no << 3) | wire_type; 0=varint, 1=fixed64,
# 2=length-delimited, 5=fixed32.

def _varint(buf, i):
    val = shift = 0
    while True:
        if i >= len(buf):
            raise ValueError("varint protobuf truncado")
        b = buf[i]
        i += 1
        if shift == 63 and b > 1:
            raise ValueError("varint protobuf fuera de uint64")
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7
        if shift > 63:
            raise ValueError("varint protobuf demasiado largo")


def _fields(buf):
    """Itera (field_no, wire_type, valor_crudo) de un mensaje protobuf."""
    i, n = 0, len(buf)
    while i < n:
        tag, i = _varint(buf, i)
        fno, wt = tag >> 3, tag & 7
        if wt == 0:
            val, i = _varint(buf, i)
        elif wt == 1:
            if i + 8 > n:
                raise ValueError("campo fixed64 protobuf truncado")
            val = buf[i:i + 8]
            i += 8
        elif wt == 2:
            ln, i = _varint(buf, i)
            if i + ln > n:
                raise ValueError("campo protobuf truncado")
            val = buf[i:i + ln]
            i += ln
        elif wt == 5:
            if i + 4 > n:
                raise ValueError("campo fixed32 protobuf truncado")
            val = buf[i:i + 4]
            i += 4
        else:
            raise ValueError(f"wire type {wt} no soportado")
        yield fno, wt, val


def _pb_anyvalue(buf):
    for fno, _, v in _fields(buf):
        if fno == 1:
            return {"stringValue": v.decode("utf-8", "replace")}
        if fno == 2:
            return {"boolValue": bool(v)}
        if fno == 3:
            # AnyValue.int_value es int64: varint en complemento a dos.
            signed = v - (1 << 64) if v >= (1 << 63) else v
            return {"intValue": str(signed)}  # OTLP/JSON representa int64 como string.
        if fno == 4:
            return {"doubleValue": struct.unpack("<d", v)[0]}
        if fno == 5:
            vals = [_pb_anyvalue(x) for f, _, x in _fields(v) if f == 1]
            return {"arrayValue": {"values": vals}}
        if fno == 6:
            kvs = [_pb_keyvalue(x) for f, _, x in _fields(v) if f == 1]
            return {"kvlistValue": {"values": kvs}}
        if fno == 7:
            return {"bytesValue": base64.b64encode(v).decode()}
    return {}


def _pb_keyvalue(buf):
    kv = {"key": "", "value": {}}
    for fno, _, v in _fields(buf):
        if fno == 1:
            kv["key"] = v.decode("utf-8", "replace")
        elif fno == 2:
            kv["value"] = _pb_anyvalue(v)
    return kv


def _pb_event(buf):
    ev = {}
    for fno, _, v in _fields(buf):
        if fno == 1:
            ev["timeUnixNano"] = str(struct.unpack("<Q", v)[0])
        elif fno == 2:
            ev["name"] = v.decode("utf-8", "replace")
        elif fno == 3:
            ev.setdefault("attributes", []).append(_pb_keyvalue(v))
    return ev


def _pb_span(buf):
    sp = {"attributes": []}
    for fno, wt, v in _fields(buf):
        if fno == 1:
            sp["traceId"] = v.hex()
        elif fno == 2:
            sp["spanId"] = v.hex()
        elif fno == 4:
            sp["parentSpanId"] = v.hex()
        elif fno == 5:
            sp["name"] = v.decode("utf-8", "replace")
        elif fno == 6:
            sp["kind"] = v
        elif fno == 7:
            sp["startTimeUnixNano"] = str(struct.unpack("<Q", v)[0])
        elif fno == 8:
            sp["endTimeUnixNano"] = str(struct.unpack("<Q", v)[0])
        elif fno == 9:
            sp["attributes"].append(_pb_keyvalue(v))
        elif fno == 11:
            sp.setdefault("events", []).append(_pb_event(v))
        elif fno == 15:
            st = {}
            for f2, _, v2 in _fields(v):
                if f2 == 2:
                    st["message"] = v2.decode("utf-8", "replace")
                elif f2 == 3:
                    st["code"] = v2
            sp["status"] = st
    return sp


def decode_traces_pb(data: bytes) -> dict:
    """ExportTraceServiceRequest (protobuf) -> dict con la forma OTLP/JSON."""
    out = {"resourceSpans": []}
    for fno, _, rs_buf in _fields(data):
        if fno != 1:
            continue
        rs = {"resource": {"attributes": []}, "scopeSpans": []}
        for f2, _, v2 in _fields(rs_buf):
            if f2 == 1:  # Resource
                for f3, _, v3 in _fields(v2):
                    if f3 == 1:
                        rs["resource"]["attributes"].append(_pb_keyvalue(v3))
            elif f2 == 2:  # ScopeSpans
                ss = {"scope": {}, "spans": []}
                for f3, _, v3 in _fields(v2):
                    if f3 == 1:
                        for f4, _, v4 in _fields(v3):
                            if f4 == 1:
                                ss["scope"]["name"] = v4.decode("utf-8", "replace")
                            elif f4 == 2:
                                ss["scope"]["version"] = v4.decode("utf-8", "replace")
                    elif f3 == 2:
                        ss["spans"].append(_pb_span(v3))
                rs["scopeSpans"].append(ss)
        out["resourceSpans"].append(rs)
    return out


# Allowlist de atributos (PHASE3 E8): la gobernanza de coste NO necesita el
# contenido de nadie. Por defecto solo viajan a Langfuse los atributos de
# contabilidad/atribución; cualquier otro (prompts, rutas, contexto…) se
# descarta, y los events de span (posibles portadores de texto) también.
# Desactivable con PROXY_ALLOW_CONTENT=1, que se lee en cada petición
# (`is_scrub_enabled`) y no como constante de importación: una constante
# congela la decisión de privacidad en el instante del import y hace
# imposible probar el interruptor sin recargar el módulo.

# Contabilidad: enteros no negativos
_ACCOUNTING_INT_KEYS = frozenset({
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.cache_read_input_tokens",
    "gen_ai.usage.cache_creation_input_tokens",
    "gen_ai.usage.total_tokens",
    "codex.turn.token_usage.input_tokens",
    "codex.turn.token_usage.output_tokens",
    "codex.turn.token_usage.cache_read_input_tokens",
    "codex.turn.token_usage.cache_creation_input_tokens",
    "codex.usage.input_tokens",
    "codex.usage.output_tokens",
    "codex.usage.cache_read_input_tokens",
    "codex.usage.cache_creation_input_tokens",
})

# Contabilidad: coste flotante no negativo
_ACCOUNTING_COST_KEYS = frozenset({
    "gen_ai.usage.cost",
    "cost_usd",
})

# Atribución y metadatos admitidos (escalares de texto/identificador)
_ATTRIBUTION_KEYS = frozenset({
    "ticket.id",
    "epic.id",
    "parent.id",
    "langfuse.trace.metadata.ticket.id",
    "langfuse.trace.metadata.epic.id",
    "langfuse.trace.metadata.parent.id",
    "user.id",
    "device.id",
    "session.id",
    "team.id",
    "team.name",
    "service.name",
    "service.version",
    "service.environment",
    "provider",
    "span.type",
    "gen_ai.response.id",
    "model",
    "gen_ai.request.model",
})

# Tipo de observación fija
_OBSERVATION_TYPE_KEYS = frozenset({
    "langfuse.observation.type",
})

_ALLOWED_EXACT_KEYS = frozenset(
    _ACCOUNTING_INT_KEYS
    | _ACCOUNTING_COST_KEYS
    | _ATTRIBUTION_KEYS
    | _OBSERVATION_TYPE_KEYS
)

_PATH_PATTERN = re.compile(
    r'(?:'
    r'[a-zA-Z]:[\\/][^\s]*|'                # Windows drive: C:\... or C:/...
    r'\\\\(?:[^\s\\]+\\)+[^\s]*|'          # UNC path: \\server\share\...
    r'/(?:[^\s]+/)+[^\s]*|'                # Multi-segment POSIX path: /a/b
    r'/(?:bin|boot|dev|etc|home|lib|lib64|media|mnt|opt|proc|root|run|sbin|srv|sys|tmp|usr|var|secret)[\\/][^\s]*|'
    r'/(?:[^\s]*secret[^\s]*)|'            # Any path containing secret: /secret
    r'(?:\.\.|\.)[\\/][^\s]*|'             # Relative path: ../ or ./
    r'\.\.[\\/]?|'                         # Traversal: ..
    r'~[\\/][^\s]*|'                       # Home directory: ~/
    r'file:[\\/][^\s]*'                    # File URI: file:/...
    r')',
    re.IGNORECASE,
)

_KNOWN_SAFE_OPERATIONS = frozenset({
    "claude_code.api_request",
    "claude-code-logs",
    "session_task.turn",
    "handle_responses",
    "codex.turn",
    "api_request",
    "generation",
    "chat",
    "exec_cmd",
    "read_file",
    "write_file",
    "edit_file",
    "cmd",
    "bash",
    "sh",
    "ai_query",
    "llm_generation",
    "chat_generation",
    "embedding",
    "agent_execution",
    "operation",
})


def is_scrub_enabled() -> bool:
    # Remote ingress is always privacy-preserving, even if an operator
    # accidentally enables the local development override in its environment.
    return _REMOTE_IDENTITY.get() is not None or not boolean_env("PROXY_ALLOW_CONTENT")


def is_key_allowed(key: str) -> bool:
    return isinstance(key, str) and key in _ALLOWED_EXACT_KEYS


def sanitize_text(text: str) -> str:
    if not isinstance(text, str):
        return ""
    return _PATH_PATTERN.sub("[REDACTED_PATH]", text)


def safe_operation_name(name: str) -> str:
    if not isinstance(name, str):
        return "operation"
    sanitized = sanitize_text(name).strip()
    if not sanitized:
        return "operation"
    if sanitized in _KNOWN_SAFE_OPERATIONS:
        return sanitized
    first = sanitized.split()[0]
    if first in _KNOWN_SAFE_OPERATIONS:
        return first
    return "operation"


def validate_attribute(attr: dict) -> dict | None:
    """Valida clave, tipo y valor de un atributo OTLP; descarta desconocidos o estructurados."""
    if not isinstance(attr, dict) or "key" not in attr:
        return None
    key = attr["key"]
    if not is_key_allowed(key):
        return None
    val_dict = attr.get("value")
    if not isinstance(val_dict, dict):
        return None
    if any(k in val_dict for k in ("arrayValue", "kvlistValue", "bytesValue", "boolValue")):
        return None

    if key in _ACCOUNTING_INT_KEYS:
        tv = _to_int_value(val_dict)
        if tv is not None:
            return {"key": key, "value": tv}
        return None

    if key in _ACCOUNTING_COST_KEYS:
        fv = _to_float_value(val_dict)
        if fv is not None:
            return {"key": key, "value": fv}
        return None

    if key in _OBSERVATION_TYPE_KEYS:
        raw = _as_str(val_dict)
        if raw == "generation":
            return {"key": key, "value": {"stringValue": "generation"}}
        return None

    else:
        if "stringValue" not in val_dict or not isinstance(val_dict["stringValue"], str) or isinstance(val_dict["stringValue"], bool):
            return None
        raw = val_dict["stringValue"].strip()
        if not raw or any(c in raw for c in ("\r", "\n", "\x00")):
            return None
        if _PATH_PATTERN.search(raw):
            return None
        if len(raw) > 256:
            return None

        # Contratos estrictos por campo
        if key in {
            "ticket.id", "epic.id", "parent.id",
            "langfuse.trace.metadata.ticket.id",
            "langfuse.trace.metadata.epic.id",
            "langfuse.trace.metadata.parent.id",
        }:
            if not _is_safe_ticket_id(raw):
                return None
        elif key == "user.id":
            if not _is_safe_user_id(raw):
                return None
        elif key == "service.name":
            if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", raw) or ".." in raw or raw.startswith("."):
                return None
        elif key in ("model", "gen_ai.request.model"):
            if not _is_safe_model_name(raw):
                return None
        elif key == "session.id":
            if not _is_safe_session_id(raw):
                return None
        elif key in _ATTRIBUTION_KEYS:
            if ".." in raw or "/" in raw or "\\" in raw or raw.startswith((".", "~")) or raw.startswith("file:"):
                return None
            if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", raw):
                return None
        return {"key": key, "value": {"stringValue": raw}}

    return None


def _hex_identifier(value: object, *, bits: int, minimum_digits: int) -> str | None:
    """Normaliza IDs de spans/enlaces con el mismo contrato OTLP."""
    width = bits // 4
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return f"{value:0{width}x}" if value >= 0 and value.bit_length() <= bits else None
    if isinstance(value, str):
        text = value.strip().lower()
        if minimum_digits <= len(text) <= width and re.fullmatch(r"[0-9a-f]+", text):
            return text.zfill(width)
    return None


def scrub_content(payload: dict) -> int:
    """Elimina atributos fuera de la allowlist, events, mensajes de error en status y normaliza nombres/recursos."""
    removed = 0
    if not isinstance(payload, dict):
        return 0

    # Cerrar campos raíz del sobre OTLP: solo admitir 'resourceSpans'
    for k in list(payload.keys()):
        if k != "resourceSpans":
            payload.pop(k)
            removed += 1

    resource_spans = payload.get("resourceSpans")
    if not isinstance(resource_spans, list):
        payload["resourceSpans"] = []
        return removed

    valid_rs_list = []
    for rs in resource_spans:
        if not isinstance(rs, dict):
            removed += 1
            continue

        # Cerrar campos de resourceSpans: solo admitir 'resource' y 'scopeSpans' (pop schemaUrl)
        for k in list(rs.keys()):
            if k not in ("resource", "scopeSpans"):
                rs.pop(k)
                removed += 1

        # 1. Limpiar resource.attributes y cerrar campos de resource
        if "resource" in rs:
            resource = rs["resource"]
            if not isinstance(resource, dict):
                rs.pop("resource")
                removed += 1
            else:
                for k in list(resource.keys()):
                    if k != "attributes":
                        resource.pop(k)
                        removed += 1
                res_attrs = resource.get("attributes")
                if isinstance(res_attrs, list):
                    kept_res = []
                    for a in res_attrs:
                        valid = validate_attribute(a)
                        if valid is not None:
                            kept_res.append(valid)
                        else:
                            removed += 1
                    resource["attributes"] = kept_res
                else:
                    resource["attributes"] = []

        scope_spans = rs.get("scopeSpans")
        if not isinstance(scope_spans, list):
            rs["scopeSpans"] = []
            valid_rs_list.append(rs)
            continue

        valid_ss_list = []
        for ss in scope_spans:
            if not isinstance(ss, dict):
                removed += 1
                continue

            for k in list(ss.keys()):
                if k not in ("scope", "spans"):
                    ss.pop(k)
                    removed += 1

            # 2. Limpiar scope.attributes y normalizar scope.name
            if "scope" in ss:
                scope = ss["scope"]
                if not isinstance(scope, dict):
                    ss.pop("scope")
                    removed += 1
                else:
                    for k in list(scope.keys()):
                        if k not in ("name", "version", "attributes"):
                            scope.pop(k)
                            removed += 1
                    if "attributes" in scope:
                        if isinstance(scope["attributes"], list):
                            kept_scope = []
                            for a in scope["attributes"]:
                                valid = validate_attribute(a)
                                if valid is not None:
                                    kept_scope.append(valid)
                                else:
                                    removed += 1
                            scope["attributes"] = kept_scope
                        else:
                            scope.pop("attributes")
                            removed += 1
                    if "name" in scope:
                        if isinstance(scope["name"], str):
                            scope["name"] = safe_operation_name(scope["name"])
                        else:
                            scope["name"] = "operation"
                    if "version" in scope and not (
                        isinstance(scope["version"], str)
                        and re.fullmatch(r"[a-zA-Z0-9_.-]{1,32}", scope["version"])
                    ):
                        scope.pop("version", None)
                        removed += 1

            spans = ss.get("spans")
            if not isinstance(spans, list):
                ss["spans"] = []
                valid_ss_list.append(ss)
                continue

            valid_spans_list = []
            for span in spans:
                if not isinstance(span, dict):
                    removed += 1
                    continue

                # Cerrar campos de span
                for k in list(span.keys()):
                    if k not in (
                        "traceId", "spanId", "parentSpanId", "name", "kind",
                        "startTimeUnixNano", "endTimeUnixNano", "attributes",
                        "status", "links",
                    ):
                        span.pop(k)
                        removed += 1

                for field, bits, minimum_digits, fallback in (
                    ("traceId", 128, 16, "0" * 32),
                    ("spanId", 64, 16, "0" * 16),
                    ("parentSpanId", 64, 16, None),
                ):
                    if field not in span:
                        continue
                    normalized = _hex_identifier(span[field], bits=bits,
                                                 minimum_digits=minimum_digits)
                    if normalized is not None:
                        span[field] = normalized
                    else:
                        removed += 1
                        if fallback is None:
                            span.pop(field)
                        else:
                            span[field] = fallback

                # 3. Normalizar span["name"] a nombre seguro de operacion
                if "name" in span:
                    if isinstance(span["name"], str):
                        span["name"] = safe_operation_name(span["name"])
                    else:
                        span["name"] = "operation"

                # Validación de kind
                if "kind" in span:
                    k_val = span["kind"]
                    if isinstance(k_val, bool):
                        span.pop("kind")
                        removed += 1
                    elif isinstance(k_val, int) and 0 <= k_val <= 5:
                        span["kind"] = k_val
                    elif isinstance(k_val, str) and k_val in ("0", "1", "2", "3", "4", "5"):
                        span["kind"] = int(k_val)
                    else:
                        span.pop("kind")
                        removed += 1

                # Validación de timestamps OTLP uint64
                for ts_field in ("startTimeUnixNano", "endTimeUnixNano"):
                    if ts_field in span:
                        normalized_ts = _uint64_value(span[ts_field])
                        if normalized_ts is None:
                            span[ts_field] = "0"
                            removed += 1
                        else:
                            span[ts_field] = str(normalized_ts)

                # 4. Eliminar span["status"]["message"] (stacktraces/errores) y validar code
                if "status" in span:
                    st = span["status"]
                    if not isinstance(st, dict):
                        span.pop("status")
                        removed += 1
                    else:
                        for k in list(st.keys()):
                            if k != "code":
                                st.pop(k, None)
                                removed += 1
                        code_val = st.get("code")
                        if isinstance(code_val, bool):
                            st["code"] = 0
                            removed += 1
                        elif (isinstance(code_val, int) and 0 <= code_val <= 2) or (
                            isinstance(code_val, str) and code_val in ("0", "1", "2")
                        ):
                            st["code"] = int(code_val)
                        else:
                            st["code"] = 0
                            removed += 1

                # 5. Limpiar y validar span["links"]
                if "links" in span:
                    if not isinstance(span["links"], list):
                        span.pop("links")
                        removed += 1
                    else:
                        kept_links = []
                        for link in span["links"]:
                            if not isinstance(link, dict):
                                removed += 1
                                continue
                            for k in list(link.keys()):
                                if k not in ("traceId", "spanId"):
                                    link.pop(k, None)
                                    removed += 1
                            norm_t = _hex_identifier(link.get("traceId"), bits=128,
                                                     minimum_digits=16)
                            norm_s = _hex_identifier(link.get("spanId"), bits=64,
                                                     minimum_digits=16)

                            if norm_t and norm_s:
                                link["traceId"] = norm_t
                                link["spanId"] = norm_s
                                kept_links.append(link)
                            else:
                                removed += 1
                        span["links"] = kept_links

                # 6. Limpiar span["attributes"]
                attrs = span.get("attributes")
                if isinstance(attrs, list):
                    kept_attrs = []
                    for a in attrs:
                        valid = validate_attribute(a)
                        if valid is not None:
                            kept_attrs.append(valid)
                        else:
                            removed += 1
                    span["attributes"] = kept_attrs
                else:
                    span["attributes"] = []

                # 7. Eliminar span["events"]
                if span.pop("events", None):
                    removed += 1

                valid_spans_list.append(span)

            ss["spans"] = valid_spans_list
            valid_ss_list.append(ss)

        rs["scopeSpans"] = valid_ss_list
        valid_rs_list.append(rs)

    payload["resourceSpans"] = valid_rs_list
    identity = _REMOTE_IDENTITY.get()
    if isinstance(identity, dict):
        # Client-supplied attribution is untrusted.  Replace it at the
        # resource level so every forwarded trace has the authenticated owner
        # and device, regardless of span/resource placement.
        for rs in valid_rs_list:
            resource = rs.setdefault("resource", {})
            attrs = resource.setdefault("attributes", [])
            attrs = [a for a in attrs if a.get("key") not in {"user.id", "device.id"}]
            for key in ("user.id", "device.id"):
                value = identity.get(key)
                if isinstance(value, str):
                    attrs.append({"key": key, "value": {"stringValue": value}})
            resource["attributes"] = attrs
            for scope_spans in rs.get("scopeSpans", []):
                for span in scope_spans.get("spans", []):
                    span["attributes"] = [
                        attr for attr in span.get("attributes", [])
                        if attr.get("key") not in {"user.id", "device.id"}
                    ]
    return removed


def suspect_spans(payload: dict) -> int:
    """Spans que anuncian un modelo pero no traen NINGÚN atributo de tokens que
    conozcamos: la firma de que un upgrade del CLI (la señal de traces es beta)
    renombró los atributos y volvimos al coste 0 sin ruido. PHASE1.md etapa 2."""
    known = set(TOKEN_MAP) | set(TOKEN_MAP.values())
    n = 0
    for rs in payload.get("resourceSpans", []):
        for ss in rs.get("scopeSpans", []):
            for span in ss.get("spans", []):
                keys = {a["key"] for a in span.get("attributes", [])}
                if "gen_ai.request.model" in keys and not (keys & known):
                    n += 1
    return n


# Conexión persistente a Langfuse (PHASE2 O1): una por hilo del servidor, evita
# rehacer el handshake TLS en cada export. threading.local porque cada petición
# entrante puede atenderse en un hilo distinto.
_conn_local = threading.local()


def get_upstream_url() -> str:
    host = langfuse_host()
    return f"{host}/api/public/otel/v1/traces"


def _connection() -> tuple[http.client.HTTPConnection, str]:
    up = _urlparse.urlsplit(get_upstream_url())
    conn_key = (up.scheme, up.hostname, up.port)
    current_key = getattr(_conn_local, "conn_key", None)
    conn = getattr(_conn_local, "conn", None)
    timeout = UPSTREAM_TIMEOUT
    deadline = _UPSTREAM_DEADLINE.get()
    if isinstance(deadline, (float, int)):
        timeout = min(timeout, max(0.05, deadline - time.monotonic()))
    if conn is None or current_key != conn_key:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        cls = http.client.HTTPSConnection if up.scheme == "https" else http.client.HTTPConnection
        conn = cls(up.hostname, up.port, timeout=timeout)
        _conn_local.conn = conn
        _conn_local.conn_key = conn_key
    else:
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(conn.timeout)
    return conn, up.path


def _read_upstream_response(response) -> bytes:
    """Lee la respuesta de Langfuse con un tope antes de conservarla."""
    headers = getattr(response, "headers", {})
    get_all = getattr(headers, "get_all", None)
    content_lengths = get_all("Content-Length") if callable(get_all) else None
    if content_lengths is None:
        declared_raw = headers.get("Content-Length") if hasattr(headers, "get") else None
        content_lengths = [] if declared_raw is None else [declared_raw]
    if isinstance(content_lengths, str):
        content_lengths = [content_lengths]
    if len(content_lengths) > 1:
        raise UpstreamResponseError("Content-Length upstream ambiguo")

    transfer_values = get_all("Transfer-Encoding") if callable(get_all) else None
    if transfer_values is None:
        transfer_raw = headers.get("Transfer-Encoding") if hasattr(headers, "get") else None
        transfer_values = [] if transfer_raw is None else [transfer_raw]
    if isinstance(transfer_values, str):
        transfer_values = [transfer_values]
    transfer_encodings = [item.lower()
                          for value in transfer_values
                          for item in parse_csv_list(str(value))]
    if transfer_encodings and (transfer_encodings != ["chunked"] or content_lengths):
        raise UpstreamResponseError("framing upstream ambiguo")

    declared_raw = content_lengths[0] if content_lengths else None
    declared = None
    if declared_raw is not None:
        declared_text = str(declared_raw).strip()
        if not re.fullmatch(r"[0-9]+", declared_text):
            raise UpstreamResponseError("Content-Length upstream inválido")
        try:
            declared = int(declared_text)
        except (TypeError, ValueError) as exc:
            raise UpstreamResponseError("Content-Length upstream inválido") from exc
        if declared < 0 or declared > MAX_UPSTREAM_RESPONSE_BYTES:
            raise UpstreamResponseError("respuesta upstream demasiado grande")
    body = response.read(MAX_UPSTREAM_RESPONSE_BYTES + 1)
    if not isinstance(body, bytes) or len(body) > MAX_UPSTREAM_RESPONSE_BYTES:
        raise UpstreamResponseError("respuesta upstream demasiado grande")
    if declared is not None and len(body) != declared:
        raise UpstreamResponseError("respuesta upstream truncada")
    return body


def _close_upstream_connection(conn) -> None:
    try:
        conn.close()
    finally:
        _conn_local.conn = None
        _conn_local.conn_key = None


def _post_on_connection(conn, path: str, body: bytes) -> PostResult:
    conn.request("POST", path, body=body, headers={
        "Content-Type": "application/json",
        "Authorization": f"Basic {AUTH}",
        "x-langfuse-ingestion-version": "4",
    })
    response = conn.getresponse()
    close_connection = bool(getattr(response, "will_close", False))
    headers = {k.lower(): v for k, v in response.getheaders()} if hasattr(response, "getheaders") else {}
    try:
        return PostResult(response.status, _read_upstream_response(response), headers)
    finally:
        close = getattr(response, "close", None)
        if close is not None:
            close()
        if close_connection:
            _close_upstream_connection(conn)


def _post_once(body: bytes) -> PostResult:
    conn, path = _connection()
    try:
        return _post_on_connection(conn, path, body)
    except UpstreamResponseError:
        _close_upstream_connection(conn)
        raise
    except Exception:
        _close_upstream_connection(conn)
        conn, path = _connection()
        try:
            return _post_on_connection(conn, path, body)
        except Exception:
            _close_upstream_connection(conn)
            raise


def forward(body: bytes, *, sleeper=None, time_fn=None) -> ForwardResult:
    """POST a Langfuse con reintentos exponenciales ante 429, 502, 503, 504 o error de red.
    Errores no transitorios (400, 401, 403, 404, 500) no se reintentan."""
    _sleep = sleeper or time.sleep
    _now = time_fn or time.time
    _monotonic = time.monotonic
    last = ForwardResult(0, b"sin intentos", {})
    for attempt in range(RETRIES):
        deadline = _UPSTREAM_DEADLINE.get()
        if isinstance(deadline, (float, int)) and deadline <= _monotonic():
            break
        try:
            res = _post_once(body)
            status = res[0]
            body_bytes = res[1]
            headers = getattr(res, "headers", {})
            if status not in RETRYABLE_STATUS_CODES and status != 0:
                return ForwardResult(status, body_bytes, headers)
            last = ForwardResult(status, body_bytes, headers)
        except UpstreamResponseError as e:
            # El framing o el límite de una respuesta no es transitorio; repetir
            # contra el mismo upstream solo duplica carga y retrasa el 502.
            return ForwardResult(0, str(e).encode()[:300], {})
        except Exception as e:  # noqa: BLE001
            last = ForwardResult(0, str(e).encode()[:300], {})
        if attempt < RETRIES - 1:
            base_delay = RETRY_DELAY * (2 ** attempt)
            parsed_ra = _parse_retry_after(last.headers.get("retry-after"), now=_now())
            delay = max(base_delay, parsed_ra) if parsed_ra is not None else base_delay
            delay = min(delay, MAX_BACKOFF_SECONDS)
            if isinstance(deadline, (float, int)):
                remaining = max(0.0, deadline - _monotonic())
                if remaining <= 0:
                    break
                delay = min(delay, remaining)
            print(f"  [proxy] intento {attempt + 1}/{RETRIES} fallido "
                  f"(HTTP {last[0]}), reintento en {delay:g}s", file=sys.stderr, flush=True)
            _sleep(delay)
    return last


def _varint_bytes(value: int) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("protobuf varint must be a non-negative integer")
    output = bytearray()
    while value >= 0x80:
        output.append((value & 0x7F) | 0x80)
        value >>= 7
    output.append(value)
    return bytes(output)


def _partial_success_response(rejected: int, error: str | None,
                              *, protobuf: bool, logs: bool) -> bytes:
    field_name = "rejectedLogRecords" if logs else "rejectedSpans"
    if not rejected and not error:
        return b"" if protobuf else b'{"partialSuccess":{}}'
    if protobuf:
        # Export{Trace,Logs}PartialSuccess use field 1 for the count and
        # field 2 for the message; the outer response uses field 1.
        inner = bytes((8,)) + _varint_bytes(rejected)
        if error:
            encoded = error.encode("utf-8")
            inner += bytes((18,)) + _varint_bytes(len(encoded)) + encoded
        return bytes((10,)) + _varint_bytes(len(inner)) + inner
    partial = {field_name: str(rejected)}
    if error:
        partial["errorMessage"] = error
    return json.dumps({"partialSuccess": partial},
                      separators=(",", ":")).encode("utf-8")


def _http_to_grpc_status(http_code: int) -> int:
    mapping = {
        400: 3,   # INVALID_ARGUMENT
        401: 16,  # UNAUTHENTICATED
        403: 7,   # PERMISSION_DENIED
        404: 5,   # NOT_FOUND
        429: 8,   # RESOURCE_EXHAUSTED
        501: 12,  # UNIMPLEMENTED
        502: 13,  # UNAVAILABLE
        503: 13,  # UNAVAILABLE
        504: 4,   # DEADLINE_EXCEEDED
    }
    return mapping.get(http_code, 2)


def _status_error_response(code: int, message: str, *, protobuf: bool) -> bytes:
    """Encode an OTLP/gRPC-over-HTTP Status error body."""
    if protobuf:
        payload = bytes((8,)) + _varint_bytes(code)
        msg_bytes = message.encode("utf-8")
        payload += bytes((18,)) + _varint_bytes(len(msg_bytes)) + msg_bytes
        return bytes(payload)
    return json.dumps({"code": code, "message": message}, separators=(",", ":")).encode("utf-8")



def _upstream_ack(body: bytes) -> tuple[int, bool]:
    if not body:
        return 0, False
    try:
        document = json.loads(body)
    except (TypeError, ValueError) as exc:
        raise UpstreamResponseError("acknowledgment upstream inválido") from exc
    if not isinstance(document, dict):
        raise UpstreamResponseError("acknowledgment upstream inválido")
    partial = document.get("partialSuccess", {})
    if partial is None:
        partial = {}
    if not isinstance(partial, dict):
        raise UpstreamResponseError("acknowledgment upstream inválido")
    raw_count = partial.get("rejectedSpans", partial.get("rejectedLogRecords", 0))
    if isinstance(raw_count, bool):
        raise UpstreamResponseError("acknowledgment upstream inválido")
    try:
        rejected = int(raw_count)
    except (TypeError, ValueError) as exc:
        raise UpstreamResponseError("acknowledgment upstream inválido") from exc
    if rejected < 0 or str(rejected) != str(raw_count).strip():
        raise UpstreamResponseError("acknowledgment upstream inválido")
    has_error = "errorMessage" in partial
    if has_error and not isinstance(partial["errorMessage"], str):
        raise UpstreamResponseError("acknowledgment upstream inválido")
    return rejected, has_error


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 obligatorio: el exporter de Claude Code usa keep-alive + chunked.
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silenciar el log por defecto
        pass

    def _read_body(self) -> bytes:
        """Body con Content-Length o Transfer-Encoding: chunked (lo que usa el
        exporter JS de Claude Code; con Content-Length a secas se leerían 0 bytes)."""
        self._body_reusable = True
        try:
            transfer_raw = self.headers.get_all("Transfer-Encoding") or []
            transfer_encodings = [item.lower()
                                  for value in transfer_raw
                                  for item in parse_csv_list(value)]
            content_lengths = self.headers.get_all("Content-Length") or []
            if len(content_lengths) > 1:
                self._body_reusable = False
                raise ValueError("Content-Length repetido")
            if transfer_encodings:
                if transfer_encodings != ["chunked"] or content_lengths:
                    self._body_reusable = False
                    raise ValueError("Transfer-Encoding no soportado")
                self._body_reusable = False
                return self._read_chunked_body()
            if not content_lengths:
                return b""
            length_text = content_lengths[0].strip()
            if not re.fullmatch(r"[0-9]+", length_text):
                raise ValueError("Content-Length inválido")
            try:
                length = int(length_text)
            except (TypeError, ValueError) as exc:
                raise ValueError("Content-Length inválido") from exc
            if length < 0:
                raise ValueError("Content-Length negativo")
            if length > MAX_REQUEST_BODY_BYTES:
                self._body_reusable = False
                raise PayloadLimitError("cuerpo HTTP demasiado grande")
            raw = self._read_exact(length)
            if len(raw) != length:
                self._body_reusable = False
                raise ValueError("cuerpo con Content-Length truncado")
            return raw
        except ValueError:
            # Un framing inválido no permite saber dónde empieza la siguiente
            # petición. Aunque no se haya leído ningún byte, hay que cerrar.
            self._body_reusable = False
            self.close_connection = True
            raise

    def _read_exact(self, size: int) -> bytes:
        result = bytearray()
        while len(result) < size:
            part = self.rfile.read(size - len(result))
            if not part:
                break
            result.extend(part)
        return bytes(result)

    def _read_line_limited(self) -> bytes:
        line = self.rfile.readline(MAX_HTTP_LINE_BYTES + 1)
        if not line:
            raise ValueError("chunked body truncado")
        if len(line) > MAX_HTTP_LINE_BYTES:
            raise PayloadLimitError("línea HTTP demasiado larga")
        return line

    def _read_chunked_body(self) -> bytes:
        body = bytearray()
        while True:
            size_line = self._read_line_limited()
            if not size_line.endswith((b"\r\n", b"\n")):
                raise ValueError("chunked body sin fin de línea")
            size_text = size_line.split(b";", 1)[0].strip()
            if not re.fullmatch(rb"[0-9a-fA-F]+", size_text):
                raise ValueError("tamaño chunk inválido")
            size = int(size_text, 16)
            if size == 0:
                trailer_bytes = 0
                trailers = 0
                while True:
                    trailer = self._read_line_limited()
                    trailer_bytes += len(trailer)
                    trailers += 1
                    if trailer_bytes > MAX_TRAILER_BYTES or trailers > MAX_TRAILERS:
                        raise PayloadLimitError("trailers HTTP demasiado grandes")
                    if trailer in (b"\r\n", b"\n"):
                        return bytes(body)
            if size > MAX_REQUEST_BODY_BYTES - len(body):
                raise PayloadLimitError("cuerpo HTTP demasiado grande")
            chunk = self._read_exact(size)
            if len(chunk) != size:
                raise ValueError("chunked body truncado")
            if self._read_exact(2) != b"\r\n":
                raise ValueError("chunked body sin CRLF")
            body.extend(chunk)

    @staticmethod
    def _decompress_gzip_limited(data: bytes) -> bytes:
        if not isinstance(data, bytes):
            raise ValueError("cuerpo gzip no binario")
        output = bytearray()
        remaining_data = data
        while remaining_data:
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            pending = remaining_data
            while pending:
                remaining = MAX_DECOMPRESSED_BODY_BYTES - len(output)
                if remaining < 0:
                    raise PayloadLimitError("cuerpo descomprimido demasiado grande")
                piece = decoder.decompress(pending, remaining + 1)
                output.extend(piece)
                if len(output) > MAX_DECOMPRESSED_BODY_BYTES:
                    raise PayloadLimitError("cuerpo descomprimido demasiado grande")
                if decoder.eof:
                    break
                pending = decoder.unconsumed_tail
                if not pending:
                    break
            if not decoder.eof:
                raise ValueError("gzip truncado")
            remaining = MAX_DECOMPRESSED_BODY_BYTES - len(output)
            tail = decoder.flush(remaining + 1)
            output.extend(tail)
            if len(output) > MAX_DECOMPRESSED_BODY_BYTES:
                raise PayloadLimitError("cuerpo descomprimido demasiado grande")
            remaining_data = decoder.unused_data
        return bytes(output)

    def do_GET(self):
        if self.path not in ("/health", "/healthz"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({
            "status": "ok",
            "service": "otel-langfuse-proxy",
            "version": __version__,
            "pid": os.getpid(),
            "transport": {"PROXY_UPSTREAM_TIMEOUT": UPSTREAM_TIMEOUT,
                          "PROXY_RETRIES": RETRIES, "PROXY_RETRY_DELAY": RETRY_DELAY},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply(self, status: int, body: bytes, ctype: str = "application/json",
               headers: Iterable[tuple[str, str]] = ()) -> None:
        """Única salida del handler. Marca `_replied` y SIEMPRE emite
        Content-Length: el servidor habla HTTP/1.1, así que una respuesta sin
        longitud ni chunked obliga al cliente a leer hasta el cierre de la
        conexión. Con keep-alive —lo que usan los exporters OTLP reales— ese
        cierre no llega y el CLI se queda colgado hasta su propio timeout.
        `urllib` no lo detecta porque manda `Connection: close`."""
        self._replied = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, str(v))
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):
        self._replied = False
        try:
            # La lectura del cuerpo y el gunzip van DENTRO del guardado: una
            # cabecera de chunk no hexadecimal o un gzip corrupto son entrada
            # hostil como cualquier otra, y fuera de aquí reventaban el hilo
            # del handler sin responder nada.
            raw = self._read_body()
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = self._decompress_gzip_limited(raw)

            if not raw:
                # Claude Code manda POSTs vacíos con http/json: no son un error.
                return self._reply(200, b"{}")

            is_logs = self.path.rstrip("/").endswith("/v1/logs")
            if is_logs and "protobuf" in self.headers.get("Content-Type", ""):
                print("  [proxy] logs protobuf no soportados; configura http/json",
                      file=sys.stderr, flush=True)
                return self._reply(415, b"")
            if "protobuf" in self.headers.get("Content-Type", ""):
                try:
                    payload = decode_traces_pb(raw)
                except Exception as e:  # noqa: BLE001
                    print(f"  [proxy] protobuf indescifrable ({e}); descartado",
                          file=sys.stderr, flush=True)
                    return self._reply(400, b"")
            else:
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    print("  [proxy] payload no-JSON con Content-Type JSON; descartado",
                          file=sys.stderr, flush=True)
                    return self._reply(415, b"")

            if not isinstance(payload, dict):
                print("  [proxy] payload JSON no es un objeto; descartado",
                      file=sys.stderr, flush=True)
                return self._reply(400, b'{"error":"invalid_payload"}')

            if is_logs:
                payload, converted = logs_to_traces(payload)
                if not converted:
                    # Acknowledge non-accounting events without forwarding prompts,
                    # assistant responses, hook details, or empty OTLP requests.
                    return self._reply(200, b'{"partialSuccess":{}}')

            # ANTES de traducir: si un span trae modelo pero ningún token conocido,
            # el CLI cambió sus atributos y el coste volvería a 0 en silencio.
            n_suspect = suspect_spans(payload)
            if n_suspect:
                print(f"  [proxy] AVISO: {n_suspect} span(s) con modelo y sin tokens conocidos "
                      "(¿cambió el CLI tras un upgrade? revisa TOKEN_MAP)",
                      file=sys.stderr, flush=True)

            payload, touched = transform(payload)
            if is_scrub_enabled():
                scrub_content(payload)
            _record_payload_events(payload)
            request_protobuf = "protobuf" in self.headers.get("Content-Type", "").lower()
            try:
                forward_bytes = json.dumps(payload, allow_nan=False).encode()
            except (ValueError, OverflowError) as exc:
                print(f"  [proxy] error serializando payload JSON ({exc}); descartado",
                      file=sys.stderr, flush=True)
                return self._reply(400, b'{"error":"invalid_numeric_values"}')
            forward_res = forward(forward_bytes)
            status = forward_res[0]
            body = forward_res[1]
            print(f"  [proxy] {touched} span(s) traducidos -> Langfuse HTTP {status}",
                  file=sys.stderr, flush=True)
            if status == 0:
                print("  [proxy] error de red en upstream", file=sys.stderr, flush=True)

            response_type = ("application/x-protobuf" if request_protobuf
                             else "application/json")
            if 200 <= status < 300:
                try:
                    rejected, has_error = _upstream_ack(body)
                except UpstreamResponseError:
                    print("  [proxy] acknowledgment upstream inválido",
                          file=sys.stderr, flush=True)
                    return self._reply(
                        502, _status_error_response(
                            13, "upstream acknowledgment invalid",
                            protobuf=request_protobuf),
                        response_type)
                diagnostic = "upstream partial success" if has_error else None
                response_body = _partial_success_response(
                    rejected, diagnostic, protobuf=request_protobuf, logs=is_logs)
                return self._reply(200, response_body, response_type)

            grpc_code = _http_to_grpc_status(status or 502)
            response_body = _status_error_response(
                grpc_code, "upstream delivery failed", protobuf=request_protobuf)
            resp_headers: list[tuple[str, str]] = []
            if hasattr(forward_res, "headers") and "retry-after" in forward_res.headers:
                resp_headers.append(("Retry-After", forward_res.headers["retry-after"]))
            return self._reply(status or 502, response_body, response_type, headers=resp_headers)
        except PayloadLimitError:
            self.close_connection = True
            if self._replied:
                return
            try:
                self._reply(413, b'{"error":"payload_too_large"}')
            except Exception:  # noqa: BLE001
                self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            # Solo el tipo: el mensaje de una excepción puede arrastrar el
            # fragmento de payload que la provocó, y eso es justo el contenido
            # que el proxy promete no registrar.
            print(f"  [proxy] error procesando payload: {type(exc).__name__}",
                  file=sys.stderr, flush=True)
            if self._replied:
                # El fallo llegó después de contestar (por ejemplo al escribir
                # el cuerpo). Una segunda respuesta corrompería el flujo: se
                # cierra la conexión y se deja que el cliente reintente.
                self.close_connection = True
                return
            try:
                self._reply(400, b'{"error":"invalid_payload"}')
            except Exception:  # noqa: BLE001
                self.close_connection = True


class ProxyServer(ThreadingHTTPServer):
    """Silencia resets/broken pipes de probes; conserva errores reales."""

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def serve() -> int:
    global AUTH
    is_scrub_enabled()  # Validar el override local antes de abrir el listener.
    AUTH = _auth()
    print(f"otel-langfuse-proxy escuchando en http://127.0.0.1:{PORT}/v1/traces -> {UPSTREAM}",
          file=sys.stderr, flush=True)
    ProxyServer(("127.0.0.1", PORT), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
