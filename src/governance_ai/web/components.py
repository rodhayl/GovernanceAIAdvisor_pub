"""Reusable Tabler-backed HTML components shared by Local UI and Server."""
from __future__ import annotations

import html
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any, Iterable, Mapping, Sequence

from governance_ai.core.i18n import t
from governance_ai.core.platform import json_dumps_bytes

TABLER_VERSION = "1.4.0"
ASSET_PREFIX = "/assets"


@dataclass(frozen=True, slots=True)
class TableLink:
    """Enlace tipado para tablas; texto y destino siempre se escapan."""

    label: str
    href: str


def _table_cell(value: object) -> tuple[str, str]:
    if isinstance(value, TableLink):
        return (value.label,
                f'<a href="{html.escape(value.href, quote=True)}">'
                f'{html.escape(value.label)}</a>')
    text = str(value)
    return text, html.escape(text)


render_table_cell = _table_cell


@lru_cache(maxsize=8)
def asset_bytes(name: str) -> bytes:
    if name not in {"tabler-1.4.0.min.css", "govai.css", "govai.js"}:
        raise FileNotFoundError(name)
    return resources.files("governance_ai.web.assets").joinpath(name).read_bytes()


def status_badge(state: str, label: str) -> str:
    classes = {
        "ok": "bg-success-lt text-success", "success": "bg-success-lt text-success",
        "warning": "bg-warning-lt text-warning", "warn": "bg-warning-lt text-warning",
        "fail": "bg-danger-lt text-danger", "error": "bg-danger-lt text-danger",
        "degraded": "bg-orange-lt text-orange", "unknown": "bg-secondary-lt text-secondary",
    }
    return f'<span class="badge {classes.get(state.lower(), classes["unknown"])}">{html.escape(label)}</span>'


def button_link(href: str, label: str, *, primary: bool = False,
                quiet: bool = False) -> str:
    css = "btn-primary" if primary else "btn-ghost-secondary" if quiet else "btn-outline-secondary"
    return f'<a class="btn {css}" href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'


def card(title: str, body: str, *, subtitle: str = "", actions: str = "",
         css_class: str = "") -> str:
    subtitle_html = f'<div class="text-secondary mt-1">{html.escape(subtitle)}</div>' if subtitle else ""
    actions_html = f'<div class="card-actions">{actions}</div>' if actions else ""
    return (f'<section class="card gov-card {html.escape(css_class)}">'
            f'<div class="card-header"><div><h2 class="card-title">{html.escape(title)}</h2>'
            f'{subtitle_html}</div>{actions_html}</div><div class="card-body">{body}</div></section>')


def kpi_grid(items: Sequence[tuple[str, object, str]]) -> str:
    """Resumen ejecutivo reusable; todos sus valores son texto seguro."""
    cards = []
    for label, value, note in items:
        note_html = (f'<div class="gov-kpi-note">{html.escape(note)}</div>'
                     if note else "")
        cards.append(
            f'<div class="gov-kpi"><div class="gov-kpi-label">{html.escape(label)}</div>'
            f'<div class="gov-kpi-value">{html.escape(str(value))}</div>{note_html}</div>')
    return '<div class="gov-kpis">' + "".join(cards) + "</div>"


def data_table(headers: Sequence[str], rows: Iterable[Sequence[object]], *,
               caption: str = "", empty: str = "No data", row_header: bool = False) -> str:
    rows = tuple(tuple(row) for row in rows)
    caption_html = f'<caption>{html.escape(caption)}</caption>' if caption else ""
    heads = "".join(f'<th scope="col">{html.escape(value)}</th>' for value in headers)
    if not rows:
        body = f'<tr><td colspan="{max(1, len(headers))}" class="text-center text-secondary py-5">{html.escape(empty)}</td></tr>'
    else:
        rendered = []
        for row in rows:
            cells = []
            for index, value in enumerate(row):
                plain, rendered_value = _table_cell(value)
                tag = "th" if row_header and index == 0 else "td"
                scope = ' scope="row"' if tag == "th" else ""
                numeric = plain.replace("$", "").replace("€", "").replace("%", "").replace(",", "").strip()
                try:
                    float(numeric)
                    css = ' class="text-end font-monospace"'
                except ValueError:
                    css = ""
                cells.append(f'<{tag}{scope}{css}>{rendered_value}</{tag}>')
            rendered.append("<tr>" + "".join(cells) + "</tr>")
        body = "".join(rendered)
    return (f'<div class="table-responsive" tabindex="0"><table class="table table-vcenter table-hover">'
            f'{caption_html}<thead><tr>{heads}</tr></thead><tbody>{body}</tbody></table></div>')


def breadcrumb(items: Sequence[tuple[str, str | None]]) -> str:
    rendered = []
    for label, href in items:
        if href:
            rendered.append(f'<li class="breadcrumb-item"><a href="{html.escape(href, quote=True)}">{html.escape(label)}</a></li>')
        else:
            rendered.append(f'<li class="breadcrumb-item active" aria-current="page">{html.escape(label)}</li>')
    return '<nav aria-label="Breadcrumb"><ol class="breadcrumb mb-2">' + "".join(rendered) + "</ol></nav>"


def render_shell(*, lang: str, title: str, subtitle: str, content: str,
                 nav: Sequence[tuple[str, str, str]], active: str,
                 home_label: str, home_href: str = "/", account: str = "",
                 other_lang_href: str = "", brand: str = "GovernanceAIAdvisor",
                 accent: str = "#206bc4", breadcrumbs: Sequence[tuple[str, str | None]] = (),
                 header_badges: str = "", extra_script: str = "") -> str:
    safe_accent = accent if accent.startswith("#") and len(accent) in (4, 7) else "#206bc4"
    nav_html = []
    for key, href, label in nav:
        current = key == active
        current_attr = ' aria-current="page"' if current else ""
        nav_html.append(
            f'<li class="nav-item"><a class="nav-link{" active" if current else ""}"{current_attr} '
            f'href="{html.escape(href, quote=True)}"><span class="nav-link-title">{html.escape(label)}</span></a></li>')
    crumb_items = tuple(breadcrumbs) or ((home_label, home_href), (title, None))
    account_html = f'<div class="gov-account">{account}</div>' if account else ""
    lang_html = button_link(other_lang_href, "EN" if lang == "es" else "ES", quiet=True) if other_lang_href else ""
    theme_title = "Tema" if lang == "es" else "Theme"
    back_title = "← Volver" if lang == "es" else "← Back"
    back_button = ('<button type="button" class="btn btn-ghost-secondary" '
                   f'onclick="history.back()">{back_title}</button>')
    skip_label = t("web.skip_content", lang)
    return f'''<!doctype html><html lang="{html.escape(lang)}" data-bs-theme="light"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="AI cost and delivery governance"><title>{html.escape(title)} · {html.escape(brand)}</title>
<link rel="stylesheet" href="{ASSET_PREFIX}/tabler-1.4.0.min.css"><link rel="stylesheet" href="{ASSET_PREFIX}/govai.css">
<style>:root{{--gov-accent:{safe_accent};--tblr-primary:{safe_accent};}}</style>
<script>try{{document.documentElement.dataset.bsTheme=localStorage.getItem('govai-theme')||'light'}}catch(e){{}}</script>
</head><body><a class="gov-skip-link" href="#main">{html.escape(skip_label)}</a><div class="gov-layout"><aside class="gov-sidebar nav-bar" aria-label="Main navigation">
<div class="gov-brand"><a href="{html.escape(home_href, quote=True)}">{html.escape(brand)}</a><small>AI delivery intelligence</small></div>
<ul class="navbar-nav">{"".join(nav_html)}</ul></aside><div class="gov-main"><header class="gov-topbar header-bar"><div>{breadcrumb(crumb_items)}
<h1>{html.escape(title)}</h1><p>{html.escape(subtitle)}</p></div><div class="gov-toolbar">{header_badges}
{back_button}<label class="gov-theme">{theme_title}<select aria-label="{theme_title}" onchange="govaiTheme(this.value)"><option value="light">Light</option><option value="dark">Dark</option><option value="slate">Slate</option></select></label>
{lang_html}{account_html}</div></header><main id="main" class="gov-content module-body">{content}</main></div></div>
<script src="{ASSET_PREFIX}/govai.js"></script>{extra_script}</body></html>'''


STANDARD_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
    ("Content-Security-Policy",
     "default-src 'self'; style-src 'self' 'unsafe-inline'; "
     "script-src 'self' 'unsafe-inline'; base-uri 'none'; "
     "frame-ancestors 'none'; form-action 'self'"),
)


def safe_socket_write(wfile: object, data: bytes) -> bool:
    """Escribe bytes en el socket descartando desconexiones limpias del cliente."""
    try:
        wfile.write(data)  # type: ignore[attr-defined]
        return True
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
        return False


def send_http_response(
    handler: Any,
    code: int,
    body: str | bytes,
    *,
    ctype: str = "text/html; charset=utf-8",
    headers: Iterable[tuple[str, str]] = (),
    cookies: Iterable[str] = (),
    cache_control: str | None = None,
) -> None:
    """Envía una respuesta HTTP estructurada con cabeceras de seguridad y tamaño acotado."""
    data = body if isinstance(body, bytes) else body.encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(data)))
    for name, value in STANDARD_SECURITY_HEADERS:
        handler.send_header(name, value)
    if cache_control:
        handler.send_header("Cache-Control", cache_control)
    for name, value in headers:
        handler.send_header(name, value)
    for ck in cookies:
        handler.send_header("Set-Cookie", ck)
    handler.end_headers()
    safe_socket_write(handler.wfile, data)


def send_http_redirect(
    handler: Any,
    location: str,
    *,
    code: int = 303,
    cookies: Iterable[str] = (),
    headers: Iterable[tuple[str, str]] = (),
    cache_control: str = "no-store",
) -> None:
    """Envía una redirección HTTP (Location) con cabeceras de seguridad."""
    all_headers = (("Location", location), *headers)
    send_http_response(
        handler,
        code,
        b"",
        cookies=cookies,
        headers=all_headers,
        cache_control=cache_control,
    )


def send_http_json(
    handler: Any,
    code: int,
    data: Any,
    *,
    cookies: Iterable[str] = (),
    headers: Iterable[tuple[str, str]] = (),
    cache_control: str = "no-store",
) -> None:
    """Envía una respuesta HTTP JSON estructurada con cabeceras de seguridad."""
    if isinstance(data, (bytes, str)):
        raw = data if isinstance(data, bytes) else data.encode("utf-8")
    else:
        raw = json_dumps_bytes(data, ensure_ascii=False, indent=None)
    send_http_response(
        handler,
        code,
        raw,
        ctype="application/json; charset=utf-8",
        cookies=cookies,
        headers=headers,
        cache_control=cache_control,
    )


def sparkline_points(
    values: Sequence[float],
    *,
    width: float = 560,
    height: float = 90,
    padding_y: float = 14,
    offset_y: float = 6,
) -> str:
    """Calcula la cadena de coordenadas 'x,y x,y ...' para un elemento SVG polyline."""
    if not values:
        return ""
    top = max(values) or 1.0
    step = width / max(1, len(values) - 1)
    usable_h = height - padding_y
    return " ".join(f"{i*step:.0f},{height - (v/top)*usable_h - offset_y:.0f}" for i, v in enumerate(values))


def alert_callout(message: str, *, kind: str = "error") -> str:
    """Caja de alerta para avisos y errores de texto, nunca HTML."""
    border = "#ef4444"
    text_color = "#fca5a5"
    icon = "❌" if kind == "error" else "⚠️" if kind == "warning" else "ℹ️"
    return f'<div class="card" style="border-color:{border};"><p style="color:{text_color};">{icon} {html.escape(message)}</p></div>'


class QueryParameterError(ValueError):
    """Error de validación en parámetros de consulta HTTP."""

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason
        self.detail = reason
        super().__init__(f"{name}: {reason}")


def query_param_int(
    params: Mapping[str, list[str]],
    name: str,
    default: int,
    maximum: int,
    *,
    error_factory: type[Exception] = QueryParameterError,
) -> int:
    values = params.get(name)
    if not values:
        return default
    if len(values) != 1:
        raise error_factory(name, "must appear exactly once")
    raw = values[0].strip()
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise error_factory(name, "must be an integer") from exc
    if value < 1 or value > maximum:
        raise error_factory(name, f"must be between 1 and {maximum}")
    return value


def query_param_dimension(
    params: Mapping[str, list[str]],
    valid_dimensions: Mapping[str, Any],
    default: Any,
    *,
    error_factory: type[Exception] = QueryParameterError,
) -> Any:
    values = params.get("dimension")
    if values and len(values) != 1:
        raise error_factory("dimension", "must appear exactly once")
    raw = (values[0] if values else "").strip()
    val_key = raw.lower()
    if values and val_key not in valid_dimensions:
        raise error_factory("dimension", "unknown dimension")
    return valid_dimensions.get(val_key, default)


def reject_duplicate_params(
    params: Mapping[str, list[str]],
    *,
    error_factory: type[Exception] = QueryParameterError,
) -> None:
    """Verifica que ningún parámetro de consulta aparezca repetido."""
    for name, values in params.items():
        if len(values) != 1:
            raise error_factory(name, "must appear exactly once")


def query_param_identity(
    params: Mapping[str, list[str]],
    name: str,
    default: str = "",
    *,
    error_factory: type[Exception] = QueryParameterError,
) -> str:
    """Lee una identidad de consulta (ticket, team, etc.) rechazando espacios periféricos."""
    values = params.get(name)
    if values and len(values) != 1:
        raise error_factory(name, "must appear exactly once")
    value = values[0] if values else default
    if not isinstance(value, str) or value != value.strip():
        raise error_factory(name, "must not have surrounding whitespace")
    return value


def asset_response(path_or_name: str) -> tuple[int, bytes, str]:
    """Resuelve un recurso estático devolviendo (status_code, data, content_type)."""
    name = path_or_name.rsplit("/", 1)[-1]
    ctype = (
        "text/css; charset=utf-8" if name.endswith(".css")
        else "application/javascript; charset=utf-8" if name.endswith(".js")
        else "text/plain; charset=utf-8"
    )
    try:
        return 200, asset_bytes(name), ctype
    except (FileNotFoundError, KeyError):
        return 404, b"not found", "text/plain; charset=utf-8"


class FormBodyError(ValueError):
    """Cuerpo de formulario inválido o malformado."""


class FormBodyTooLarge(FormBodyError):
    """Cuerpo de formulario que supera el límite de tamaño."""


def read_form_bytes(
    rfile: object,
    headers: object,
    max_bytes: int = 1024 * 1024,
) -> bytes:
    """Lee el cuerpo de un formulario HTTP validando Content-Length y límites de tamaño."""
    lengths = getattr(headers, "get_all", lambda k: None)("Content-Length")
    if lengths is None:
        raw_len = getattr(headers, "get", lambda k, d=None: None)("Content-Length")
        lengths = [] if raw_len is None else [raw_len]
    if len(lengths) != 1:
        raise FormBodyError("missing or ambiguous content length")
    try:
        n = int(str(lengths[0]).strip())
    except (TypeError, ValueError) as exc:
        raise FormBodyError("invalid content length") from exc
    if n < 0:
        raise FormBodyError("invalid content length")
    if n > max_bytes:
        raise FormBodyTooLarge("request body too large")
    raw = getattr(rfile, "read")(n)
    if len(raw) != n:
        raise FormBodyError("truncated request body")
    return raw


def read_form_params(
    rfile: object,
    headers: object,
    max_bytes: int = 1024 * 1024,
) -> dict[str, list[str]]:
    """Lee y decodifica parámetros de formulario HTTP asegurando codificación UTF-8."""
    import urllib.parse

    raw = read_form_bytes(rfile, headers, max_bytes)
    try:
        decoded = raw.decode("utf-8")
        return urllib.parse.parse_qs(decoded, keep_blank_values=True, errors="strict")
    except UnicodeError as exc:
        raise FormBodyError("invalid request body encoding") from exc


def render_csrf_input(csrf_token: str) -> str:
    """Genera un input hidden seguro para tokens CSRF."""
    return f'<input type="hidden" name="csrf" value="{html.escape(csrf_token, quote=True)}">'


__all__ = [
    "FormBodyError",
    "FormBodyTooLarge",
    "QueryParameterError",
    "STANDARD_SECURITY_HEADERS",
    "TABLER_VERSION",
    "TableLink",
    "alert_callout",
    "asset_bytes",
    "asset_response",
    "breadcrumb",
    "button_link",
    "card",
    "data_table",
    "kpi_grid",
    "query_param_dimension",
    "query_param_identity",
    "query_param_int",
    "read_form_bytes",
    "read_form_params",
    "reject_duplicate_params",
    "render_csrf_input",
    "render_shell",
    "render_table_cell",
    "safe_socket_write",
    "send_http_json",
    "send_http_redirect",
    "send_http_response",
    "sparkline_points",
    "status_badge",
]
