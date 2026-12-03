"""Política de redirecciones para peticiones que llevan credenciales."""
from __future__ import annotations

import json
import http.client
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from governance_ai.core.i18n import t_default


def default_ssl_context(*, allow_legacy_ca: bool = False) -> ssl.SSLContext:
    """Crea un contexto SSL con una relajación opcional y explícita.

    Mantiene ``check_hostname=True`` y ``CERT_REQUIRED`` contra el almacén de
    confianza del sistema. Solo relaja ``VERIFY_X509_STRICT`` cuando el llamador
    identifica explícitamente el Server remoto con la CA raíz heredada que no
    incluye ``X509v3 keyUsage``. La ruta normal conserva la política estricta
    completa de extensiones X.509. Nunca convierte una CA desconocida en
    confiable ni acepta certificados autofirmados fuera del almacén.
    """
    ctx = ssl.create_default_context()
    strict_flag = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if allow_legacy_ca and strict_flag:
        ctx.verify_flags &= ~strict_flag
    return ctx


class AuthenticatedRedirectError(urllib.error.URLError):
    """Una redirección autenticada intenta cambiar de origen."""

    def __init__(self) -> None:
        super().__init__(t_default("http.auth_redirect"))


def origin_key(value: str) -> tuple[str, str, int]:
    """Devuelve el origen HTTP efectivo, incluyendo esquema, host y puerto."""
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError(t_default("http.invalid_url"))
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(t_default("http.invalid_port")) from exc
    if port is None:
        port = 443 if parsed.scheme.lower() == "https" else 80
    return parsed.scheme.lower(), parsed.hostname.casefold(), port


class SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Permite redirects HTTP solo dentro del origen inicial."""

    def __init__(self, origin: tuple[str, str, int]) -> None:
        super().__init__()
        self.origin = origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if origin_key(newurl) != self.origin:
            raise AuthenticatedRedirectError()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_authenticated(request: urllib.request.Request, *, timeout: float):
    """Abre una petición siguiendo únicamente redirects del mismo origen."""
    path = urllib.parse.urlsplit(request.full_url).path.rstrip("/")
    # The central config envelope and remote OTLP endpoints are the authenticated
    # HTTPS requests made to the remote Server. Other HTTPS callers (Jira/Langfuse)
    # keep strict X.509 extension validation.
    allow_legacy_ca = path.endswith("/agent-config") or "/otlp/" in path
    opener = urllib.request.build_opener(
        SameOriginRedirectHandler(origin_key(request.full_url)),
        urllib.request.HTTPSHandler(
            context=default_ssl_context(allow_legacy_ca=allow_legacy_ca)
        ),
    )
    return opener.open(request, timeout=timeout)


def site_identity(value: str) -> str:
    """Devuelve la identidad normalizada del sitio (scheme://host:port/path) sin slash final."""
    scheme, host, port = origin_key(value)
    path = urllib.parse.urlsplit(value).path.rstrip("/")
    return f"{scheme}://{host}:{port}{path}"


MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class HTTPResponseError(ValueError):
    """Cuerpo de respuesta HTTP inválido o que excede el límite permitido."""


def read_response_limited(response, *, maximum: int = MAX_RESPONSE_BYTES) -> bytes:
    """Lee un cuerpo HTTP con límite duro y validación de Content-Length."""
    if (isinstance(maximum, bool) or not isinstance(maximum, int)
            or maximum < 1):
        raise ValueError("maximum debe ser entero positivo")
    headers = getattr(response, "headers", {})
    declared_raw = headers.get("Content-Length") if hasattr(headers, "get") else None
    declared = None
    if declared_raw is not None:
        try:
            declared = int(str(declared_raw).strip())
        except (TypeError, ValueError) as exc:
            raise HTTPResponseError("Content-Length inválido") from exc
        if declared < 0:
            raise HTTPResponseError("Content-Length inválido")
        if declared > maximum:
            raise HTTPResponseError("respuesta HTTP demasiado grande")
    raw = response.read(maximum + 1)
    if not isinstance(raw, bytes):
        raise HTTPResponseError("cuerpo HTTP no binario")
    if len(raw) > maximum:
        raise HTTPResponseError("respuesta HTTP demasiado grande")
    if declared is not None and len(raw) != declared:
        raise HTTPResponseError("respuesta HTTP truncada")
    return raw


def execute_json_request(
    request: urllib.request.Request,
    *,
    opener: Callable[..., Any] = open_authenticated,
    timeout: float = 30.0,
    max_error_len: int = 300,
) -> tuple[int, Any]:
    """Ejecuta una petición HTTP, lee la respuesta con límite y decodifica JSON de forma segura.

    Devuelve (status_code, parsed_data | error_dict).
    """
    try:
        with opener(request, timeout=timeout) as resp:
            raw = read_response_limited(resp)
            status = getattr(resp, "status", getattr(resp, "code", 200))
            return status, json.loads(raw) if raw else {}
    except HTTPResponseError as exc:
        return 0, {"error": str(exc)}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return 0, {"error": "respuesta JSON inválida"}
    except http.client.HTTPException:
        return 0, {"error": t_default("http.invalid_response")}
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, {"error": exc.read(max_error_len + 1)[:max_error_len].decode(errors="replace")}
        except (OSError, http.client.HTTPException):
            return 0, {"error": t_default("http.invalid_response")}
        finally:
            exc.close()
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return 0, {"error": str(reason)[:max_error_len]}


__all__ = [
    "AuthenticatedRedirectError",
    "HTTPResponseError",
    "MAX_RESPONSE_BYTES",
    "SameOriginRedirectHandler",
    "default_ssl_context",
    "execute_json_request",
    "open_authenticated",
    "origin_key",
    "read_response_limited",
    "site_identity",
]
