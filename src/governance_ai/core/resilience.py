"""Clasificación y cortacircuitos seguros para dependencias externas.

Este módulo no hace I/O de red. Traduce respuestas y excepciones a estados
operativos acotados y persiste únicamente metadatos de enfriamiento, nunca
credenciales ni cuerpos de respuesta.
"""
from __future__ import annotations

import json
import math
import os
import socket
import threading
import time
import urllib.error
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from pathlib import Path
from typing import Mapping

from governance_ai.core.i18n import t_default

from governance_ai.core.platform import (
    atomic_write_json,
    ensure_private_directory,
    read_json,
    state_dir,
)


class FailureCategory(str, Enum):
    NONE = "OK"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    RATE_LIMITED = "RATE_LIMITED"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    GATEWAY_ERROR = "GATEWAY_ERROR"
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    INVALID_REQUEST = "INVALID_REQUEST"
    INVALID_CONFIG = "INVALID_CONFIG"
    MALFORMED_RESPONSE = "MALFORMED_RESPONSE"


@dataclass(frozen=True, slots=True)
class ResilienceVerdict:
    category: FailureCategory
    retryable: bool = False
    retry_after: float | None = None
    status: int | None = None
    detail: str = ""

    @property
    def blocked(self) -> bool:
        return self.category in {
            FailureCategory.QUOTA_EXCEEDED,
            FailureCategory.RATE_LIMITED,
            FailureCategory.SERVICE_UNAVAILABLE,
            FailureCategory.GATEWAY_ERROR,
            FailureCategory.TIMEOUT,
            FailureCategory.NETWORK_ERROR,
        }


QUOTA_TERMS = (
    "quota", "insufficient_quota", "insufficient quota", "allowance",
    "billing", "credit balance", "credits exhausted", "usage limit",
    "plan limit", "capacity exhausted",
)
_MAX_DETAIL_BYTES = 4096
_PROVIDER_RE = __import__("re").compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def _body_text(body: object) -> str:
    """Normaliza una respuesta solo para clasificarla, sin devolverla."""
    if isinstance(body, bytes):
        return body[:_MAX_DETAIL_BYTES].decode("utf-8", errors="replace")
    if isinstance(body, str):
        return body[:_MAX_DETAIL_BYTES]
    if isinstance(body, (dict, list, tuple)):
        try:
            return json.dumps(body, ensure_ascii=False)[:_MAX_DETAIL_BYTES]
        except (TypeError, ValueError):
            return ""
    return ""


def _header(headers: Mapping[str, object] | None, name: str) -> str | None:
    if not headers:
        return None
    for key, value in headers.items():
        if isinstance(key, str) and key.casefold() == name.casefold():
            return str(value) if value is not None else None
    return None


def parse_retry_after(
    value: object,
    *,
    maximum: float = 60.0,
    now: datetime | None = None,
) -> float | None:
    """Parsea segundos o fecha HTTP y devuelve un intervalo acotado."""
    if (isinstance(maximum, bool) or not isinstance(maximum, (int, float))
            or not math.isfinite(maximum) or maximum < 0):
        raise ValueError("maximum debe ser finito y no negativo")
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        try:
            target = parsedate_to_datetime(raw)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            current = now or datetime.now(timezone.utc)
            seconds = (target - current).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds):
        return None
    return min(maximum, max(0.0, seconds))


def classify_http(
    status: int,
    body: object = None,
    headers: Mapping[str, object] | None = None,
    *,
    maximum_retry_after: float = 60.0,
    now: datetime | None = None,
) -> ResilienceVerdict:
    """Clasifica una respuesta HTTP sin conservar su contenido."""
    if status in range(200, 300):
        return ResilienceVerdict(FailureCategory.NONE, status=status)
    text = _body_text(body).casefold()
    retry_after = parse_retry_after(
        _header(headers, "Retry-After"),
        maximum=maximum_retry_after,
        now=now,
    )
    if status in (402, 429) and any(term in text for term in QUOTA_TERMS):
        return ResilienceVerdict(
            FailureCategory.QUOTA_EXCEEDED, retry_after=retry_after,
            status=status, detail="quota response",
        )
    if status == 403 and any(term in text for term in QUOTA_TERMS):
        return ResilienceVerdict(
            FailureCategory.QUOTA_EXCEEDED, retry_after=retry_after,
            status=status, detail="quota response",
        )
    if status == 429:
        return ResilienceVerdict(
            FailureCategory.RATE_LIMITED, retryable=True,
            retry_after=retry_after, status=status, detail="rate limited",
        )
    if status == 402:
        return ResilienceVerdict(
            FailureCategory.QUOTA_EXCEEDED, retry_after=retry_after,
            status=status, detail="billing response",
        )
    if status == 401:
        return ResilienceVerdict(
            FailureCategory.INVALID_CREDENTIALS, status=status,
            detail="authentication rejected",
        )
    if status == 403:
        return ResilienceVerdict(
            FailureCategory.PERMISSION_DENIED, status=status,
            detail="permission rejected",
        )
    if status == 400:
        category = (
            FailureCategory.INVALID_CONFIG
            if any(term in text for term in ("config", "configuration", "invalid url"))
            else FailureCategory.INVALID_REQUEST
        )
        return ResilienceVerdict(category, status=status, detail="invalid request")
    if status in (502,):
        return ResilienceVerdict(
            FailureCategory.GATEWAY_ERROR, retryable=True,
            retry_after=retry_after, status=status, detail="gateway error",
        )
    if status in (503, 504):
        return ResilienceVerdict(
            FailureCategory.SERVICE_UNAVAILABLE, retryable=True,
            retry_after=retry_after, status=status, detail="service unavailable",
        )
    if 500 <= status <= 599:
        return ResilienceVerdict(
            FailureCategory.SERVICE_UNAVAILABLE, status=status,
            detail="server error",
        )
    return ResilienceVerdict(
        FailureCategory.MALFORMED_RESPONSE, status=status,
        detail="unexpected HTTP response",
    )


def classify_exception(exc: BaseException) -> ResilienceVerdict:
    """Clasifica fallos de transporte sin copiar el mensaje sensible."""
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return ResilienceVerdict(
            FailureCategory.TIMEOUT, retryable=True, detail="timeout",
        )
    if isinstance(exc, urllib.error.HTTPError):
        return classify_http(exc.code, headers=exc.headers)
    if isinstance(exc, (urllib.error.URLError, OSError, ConnectionError)):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return ResilienceVerdict(
                FailureCategory.TIMEOUT, retryable=True, detail="timeout",
            )
        if any(
            marker in str(value).casefold()
            for value in (exc, reason)
            if value is not None
            for marker in ("timed out", "timeout")
        ):
            return ResilienceVerdict(
                FailureCategory.TIMEOUT, retryable=True, detail="timeout",
            )
        return ResilienceVerdict(
            FailureCategory.NETWORK_ERROR, retryable=True, detail="network error",
        )
    if isinstance(exc, (ValueError, json.JSONDecodeError)):
        return ResilienceVerdict(
            FailureCategory.MALFORMED_RESPONSE, detail="malformed response",
        )
    return ResilienceVerdict(
        FailureCategory.MALFORMED_RESPONSE, detail="unexpected client error",
    )


def _configured_cooldown() -> float:
    raw = os.environ.get("GOVAI_RESILIENCE_COOLDOWN", "60")
    message = t_default("resilience.invalid_cooldown")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(message) from exc
    if not math.isfinite(value) or not 1 <= value <= 3600:
        raise ValueError(message)
    return value


class PersistentCircuitBreaker:
    """Cortacircuitos por proveedor con estado mínimo y escritura atómica."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        cooldown: float | None = None,
        clock: callable = time.time,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._cooldown = None if cooldown is None else float(cooldown)
        if self._cooldown is not None and (
            not math.isfinite(self._cooldown) or self._cooldown < 1
        ):
            raise ValueError("cooldown debe ser finito y al menos un segundo")
        self._clock = clock
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        """Resuelve tarde el estado por defecto, después de cargar env."""
        return self._path or state_dir() / "circuit_breakers.json"

    @property
    def cooldown(self) -> float:
        """Resuelve tarde el cooldown configurado por el proceso."""
        return _configured_cooldown() if self._cooldown is None else self._cooldown

    @contextmanager
    def _file_lock(self):
        """Bloquea el archivo compartido también entre procesos."""
        ensure_private_directory(self.path.parent)
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _provider(provider: str) -> str:
        if not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider):
            raise ValueError("proveedor de resiliencia inválido")
        return provider

    def _load(self) -> dict[str, dict[str, object]]:
        data = read_json(self.path, {})
        if not isinstance(data, dict):
            return {}
        return {
            key: value for key, value in data.items()
            if isinstance(key, str) and isinstance(value, dict)
        }

    def _save(self, data: dict[str, dict[str, object]]) -> None:
        if data:
            ensure_private_directory(self.path.parent)
            atomic_write_json(self.path, data, indent=2, sort_keys=True)
        else:
            self.path.unlink(missing_ok=True)

    def is_blocked(self, provider: str) -> ResilienceVerdict | None:
        key = self._provider(provider)
        with self._lock, self._file_lock():
            data = self._load()
            row = data.get(key)
            if not row:
                return None
            try:
                retry_at = float(row["retry_at"])
                if isinstance(row["retry_at"], bool) or not math.isfinite(retry_at):
                    raise ValueError("invalid retry timestamp")
            except (KeyError, TypeError, ValueError, OverflowError):
                data.pop(key, None)
                self._save(data)
                return None
            remaining = retry_at - float(self._clock())
            if remaining <= 0:
                data.pop(key, None)
                self._save(data)
                return None
            try:
                category = FailureCategory(str(row["category"]))
            except (KeyError, ValueError):
                category = FailureCategory.SERVICE_UNAVAILABLE
            return ResilienceVerdict(
                category, retryable=False, retry_after=remaining,
                status=int(row["status"]) if isinstance(row.get("status"), int) else None,
                detail="provider cooldown active",
            )

    def record(self, provider: str, verdict: ResilienceVerdict) -> None:
        if not verdict.blocked:
            return
        key = self._provider(provider)
        delay = max(
            self.cooldown,
            verdict.retry_after if verdict.retry_after and verdict.retry_after > 0 else 0.0,
        )
        delay = min(3600.0, max(1.0, float(delay)))
        row: dict[str, object] = {
            "observed_at": float(self._clock()),
            "retry_at": float(self._clock()) + delay,
            "provider": key,
            "category": verdict.category.value,
        }
        if verdict.status is not None:
            row["status"] = verdict.status
        with self._lock, self._file_lock():
            data = self._load()
            data[key] = row
            self._save(data)

    def record_success(self, provider: str) -> None:
        key = self._provider(provider)
        with self._lock, self._file_lock():
            data = self._load()
            if key in data:
                data.pop(key, None)
                self._save(data)

    def reset(self, provider: str | None = None) -> None:
        with self._lock, self._file_lock():
            if provider is None:
                self._save({})
                return
            key = self._provider(provider)
            data = self._load()
            if key in data:
                data.pop(key, None)
                self._save(data)


GLOBAL_CIRCUIT_BREAKER = PersistentCircuitBreaker()


__all__ = [
    "FailureCategory",
    "GLOBAL_CIRCUIT_BREAKER",
    "PersistentCircuitBreaker",
    "ResilienceVerdict",
    "classify_exception",
    "classify_http",
    "parse_retry_after",
]
