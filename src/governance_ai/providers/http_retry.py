"""Política HTTP acotada compartida por los adaptadores Jira/Trello.

No oculta fallos ni mantiene datos: únicamente espera un intervalo limitado y
repite respuestas explícitamente transitorias. El llamante sigue traduciendo la
última respuesta a su error de dominio.
"""
from __future__ import annotations

import json
import http.client
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping, TypeVar

from governance_ai.core.http_redirect import (
    HTTPResponseError,
    MAX_RESPONSE_BYTES,
    execute_json_request,
    read_response_limited,
)
from governance_ai.core.resilience import (
    GLOBAL_CIRCUIT_BREAKER,
    PersistentCircuitBreaker,
    classify_exception,
    classify_http,
    parse_retry_after,
)
from governance_ai.core.validation import redact_secrets
from governance_ai.core.i18n import t_default

T = TypeVar("T")
RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
MAX_CIRCUIT_RETRY_AFTER = 3600.0


def validate_outcome_transport(timeout: float, max_pages: int) -> None:
    """Shared constructor contract; TOML adds its own operator-facing bounds."""
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("timeout debe ser finito y positivo")
    if (not isinstance(max_pages, int) or isinstance(max_pages, bool)
            or max_pages < 1):
        raise ValueError("max_pages debe ser entero positivo")


def _verdict_for_breaker(verdict, headers: Mapping[str, str]):
    """Conserva Retry-After completo para el enfriamiento persistente."""
    raw = next(
        (value for name, value in headers.items()
         if isinstance(name, str) and name.casefold() == "retry-after"),
        None,
    )
    full_delay = parse_retry_after(raw, maximum=MAX_CIRCUIT_RETRY_AFTER)
    if full_delay is None:
        return verdict
    return replace(verdict, retry_after=full_delay)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_retries: int = 2
    base_delay: float = 0.25
    max_delay: float = 2.0

    def __post_init__(self) -> None:
        if (not isinstance(self.max_retries, int)
                or isinstance(self.max_retries, bool)
                or self.max_retries < 0):
            raise ValueError("max_retries no puede ser negativo")
        for name, value in (("base_delay", self.base_delay),
                            ("max_delay", self.max_delay)):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0):
                raise ValueError(f"{name} debe ser finito y no negativo")


def retry_after_seconds(value: str | None, *, maximum: float,
                        now: datetime | None = None) -> float | None:
    """Interpreta Retry-After (segundos o fecha HTTP) y lo acota."""
    if (isinstance(maximum, bool) or not isinstance(maximum, (int, float))
            or not math.isfinite(maximum) or maximum < 0):
        raise ValueError("maximum debe ser finito y no negativo")
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except (TypeError, ValueError):
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            current = now or datetime.now(timezone.utc)
            seconds = (target - current).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(maximum, seconds)


def execute_with_retry(
    operation: Callable[[], tuple[int, T, Mapping[str, str]]],
    *, policy: RetryPolicy = RetryPolicy(), sleeper: Callable[[float], None] = time.sleep,
    provider: str | None = None,
    breaker: PersistentCircuitBreaker | None = None,
) -> tuple[int, T]:
    """Ejecuta como máximo ``1 + max_retries`` intentos, nunca infinitos."""
    active_breaker = breaker or GLOBAL_CIRCUIT_BREAKER
    if provider:
        blocked = active_breaker.is_blocked(provider)
        if blocked is not None:
            return (
                blocked.status or 429,
                {"error": blocked.category.value},  # type: ignore[return-value]
            )
    for attempt in range(policy.max_retries + 1):
        try:
            status, payload, headers = operation()
        except Exception as exc:
            verdict = classify_exception(exc)
            if provider and verdict.blocked:
                if verdict.retryable and attempt < policy.max_retries:
                    delay = verdict.retry_after
                    if delay is None:
                        delay = min(policy.max_delay, policy.base_delay * (2 ** attempt))
                    sleeper(delay)
                    continue
                active_breaker.record(provider, verdict)
            raise
        verdict = classify_http(
            status, payload, headers, maximum_retry_after=policy.max_delay,
        )
        if provider:
            if verdict.category.value == "OK":
                active_breaker.record_success(provider)
            elif not verdict.retryable or attempt >= policy.max_retries:
                active_breaker.record(
                    provider, _verdict_for_breaker(verdict, headers),
                )
        if status not in RETRYABLE_STATUS or not verdict.retryable or attempt >= policy.max_retries:
            return status, payload
        delay = verdict.retry_after
        if delay is None:
            delay = min(policy.max_delay, policy.base_delay * (2 ** attempt))
        sleeper(delay)
    raise AssertionError("bucle de reintentos inalcanzable")


def fetch_outcome_page(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body_bytes: bytes | None,
    *,
    transport: Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, Any]] | None,
    open_fn: Callable[..., Any],
    timeout: float,
    retry_policy: RetryPolicy,
    sleeper: Callable[[float], None],
    api_label: str,
    transport_label: str,
    error_cls: type[Exception],
    secrets: tuple[str | None, ...],
) -> tuple[int, Any]:
    """Petición HTTP paginada con reintentos, bounds y sanitización de credenciales."""
    def attempt() -> tuple[int, Any, dict[str, str]]:
        if transport is not None:
            status, data = transport(method, url, headers, body_bytes)
            return status, data, {}
        req = urllib.request.Request(url, data=body_bytes, headers=dict(headers), method=method)
        try:
            with open_fn(req, timeout=timeout) as resp:
                raw = read_response_limited(resp)
                data = json.loads(raw) if raw else {}
                return resp.status, data, dict(resp.headers.items())
        except urllib.error.HTTPError as err:
            try:
                raw_err = err.read(501)[:500].decode("utf-8", errors="replace")
            finally:
                err.close()
            try:
                data = json.loads(raw_err) if raw_err else {}
            except json.JSONDecodeError:
                data = raw_err
            return err.code, data, dict(err.headers.items()) if err.headers else {}

    provider = transport_label.casefold() if transport is None else None
    try:
        status, data = execute_with_retry(
            attempt,
            policy=retry_policy,
            sleeper=sleeper,
            provider=provider,
        )
    except error_cls:
        raise
    except HTTPResponseError as err:
        raise error_cls(f"Respuesta HTTP inválida en {api_label} ({err})") from err
    except (http.client.HTTPException, UnicodeDecodeError) as err:
        raise error_cls(t_default("http.invalid_response")) from err
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as err:
        msg = redact_secrets(str(err), *secrets)
        raise error_cls(f"Error de red o JSON en {api_label} ({msg})") from err
    except Exception as exc:
        if transport is None:
            raise
        msg = redact_secrets(str(exc), *secrets)
        raise error_cls(f"Fallo en transporte {transport_label}: {msg}") from exc

    if status != 200:
        err_detail = json.dumps(data) if isinstance(data, (dict, list)) else str(data)
        msg = redact_secrets(f"HTTP {status}: {err_detail}", *secrets)
        raise error_cls(f"Error HTTP en {api_label} ({msg})")

    return status, data


__all__ = [
    "HTTPResponseError",
    "MAX_RESPONSE_BYTES",
    "RETRYABLE_STATUS",
    "RetryPolicy",
    "execute_json_request",
    "execute_with_retry",
    "fetch_outcome_page",
    "read_response_limited",
    "retry_after_seconds",
]
