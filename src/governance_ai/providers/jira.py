#!/usr/bin/env python3
"""governance_ai.providers.jira — PHASE2 v2: escribe el coste de IA de cada ticket EN el ticket de Jira.

Para cada ticket con gasto en la ventana, hace upsert de un comentario marcado
(o actualiza un campo custom si JIRA_COST_FIELD está definido). Idempotente: el
comentario lleva el marcador [governance-ai] y se actualiza, nunca se duplica.

Entorno (en ~/.config/governance-ai/env, junto a las claves de Langfuse):
    JIRA_BASE_URL=https://example.atlassian.net
    JIRA_EMAIL=developer@example.invalid
    JIRA_API_TOKEN=...            # token de API con scope de escritura de issues
    JIRA_COST_FIELD=customfield_10042   # opcional: campo numérico "AI Cost (USD)"

Uso:
    scripts/jira-sync.py            # sincroniza los últimos 30 días
    scripts/jira-sync.py --days 7 --dry-run
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from governance_ai.core.file_lock import LockTimeout
from governance_ai.core.http_redirect import open_authenticated, site_identity
from governance_ai.core.i18n import t, t_default
from governance_ai.core.platform import (
    TICKET_RE,
    apply_env_file,
    basic_auth,
    json_dumps_bytes,
    langfuse_host,
)
from governance_ai.core.validation import provider_arg_parser, required_env
from governance_ai.governance.mirror import MARKER
from governance_ai.providers import sync_state, writeback_timeout, writeback_pagination
from governance_ai.providers.http_retry import execute_json_request

apply_env_file()

LF_HOST = langfuse_host()
_open = open_authenticated
_site_identity = site_identity
_env = required_env


def destination_identity(base: str, field: str | None = None) -> str:
    mode = f"field:{field}" if field else "comment"
    return f"jira|{_site_identity(base)}|{mode}"


def lf_costs(days: int, prefixes=None, service=None) -> tuple[object, tuple]:
    """Espejos del periodo. El proveedor no suma trazas: pide el snapshot."""
    from governance_ai.reporting import governance_views as views
    if prefixes is not None and not prefixes:
        snapshot, _ = views.mirrors(days=days, svc=service)
        return snapshot, ()
    snapshot, entries = views.mirrors(days=days, prefixes=sorted(prefixes or ()), svc=service)
    return snapshot, tuple(entry for entry in entries
                           if TICKET_RE.match(entry.ticket))


class Jira:
    def __init__(self, *, timeout: float | None = None,
                 page_size: int | None = None, max_pages: int | None = None):
        self.timeout = writeback_timeout(timeout)
        self.page_size, self.max_pages = writeback_pagination(page_size, max_pages)
        self.base = _env("JIRA_BASE_URL").rstrip("/")
        self.auth = basic_auth(_env("JIRA_EMAIL"), _env("JIRA_API_TOKEN"))

    def destination_identity(self, field: str | None = None) -> str:
        return destination_identity(self.base, field)

    def _call(self, method, path, payload=None):
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=json_dumps_bytes(payload) if payload is not None else None,
            method=method,
            headers={"Authorization": f"Basic {self.auth}",
                     "Content-Type": "application/json"})
        return execute_json_request(req, opener=_open, timeout=self.timeout)

    def _find_marker_comment(self, key: str):
        """Find the marker through Jira's bounded comment pagination.

        Jira returns comments in pages addressed by ``startAt`` and
        ``maxResults``.  ``isLast``/``total`` stop normal traversal; the page
        cap and progress check protect the write-back from a broken or mocked
        endpoint that never advances.
        """
        start_at = 0
        for _ in range(self.max_pages):
            query = urllib.parse.urlencode({
                "startAt": start_at,
                "maxResults": self.page_size,
            })
            status, page = self._call(
                "GET", f"/rest/api/3/issue/{key}/comment?{query}")
            if status != 200:
                return status, page, None
            if not isinstance(page, dict) or not isinstance(page.get("comments"), list):
                return 0, {"error": "respuesta incoherente leyendo comentarios"}, None
            comments = page["comments"]
            is_last = page.get("isLast")
            if is_last is not None and not isinstance(is_last, bool):
                return 0, {"error": "respuesta Jira sin isLast booleano"}, None
            for comment in comments:
                if not isinstance(comment, dict):
                    return 0, {"error": "comentario Jira con forma incoherente"}, None
                if MARKER in json.dumps(comment.get("body", {})):
                    comment_id = comment.get("id")
                    if (not isinstance(comment_id, str) or not comment_id
                            or comment_id != comment_id.strip()):
                        return 0, {"error": "comentario Jira marcado sin id"}, None
                    return status, page, comment_id

            has_pagination = "startAt" in page or "total" in page
            if not comments and not has_pagination:
                if is_last is False:
                    return 0, {"error": "paginación Jira vacía antes del final"}, None
                return status, page, None
            page_start = page.get("startAt")
            total = page.get("total")
            if (isinstance(page_start, bool) or not isinstance(page_start, int)
                    or page_start < 0 or isinstance(total, bool)
                    or not isinstance(total, int) or total < 0):
                return 0, {"error": "paginación Jira incoherente"}, None
            if page_start != start_at:
                return 0, {"error": "respuesta Jira saltó un cursor"}, None
            next_start = page_start + len(comments)
            if next_start > total:
                return 0, {"error": "paginación Jira excede total declarado"}, None
            if is_last is True and next_start < total:
                return 0, {"error": "paginación Jira contradice isLast"}, None
            if is_last is False and next_start >= total:
                return 0, {"error": "paginación Jira contradice isLast"}, None
            if not comments and next_start < total:
                return 0, {"error": "paginación Jira vacía antes del final"}, None
            if is_last is True or next_start == total:
                return status, page, None
            if not comments or next_start <= start_at:
                return 0, {"error": "cursor Jira estancado"}, None
            # This endpoint documents startAt/total, but does not guarantee
            # isLast.  Progress plus the declared total is the safe fallback.
            start_at = next_start
        return 0, {"error": "límite de páginas de comentarios Jira alcanzado"}, None

    def upsert_comment(self, key: str, text: str, dry: bool) -> str:
        status, comments, existing = self._find_marker_comment(key)
        if status != 200:
            return f"ERROR leyendo comentarios ({status}): {comments.get('error')}"
        body = {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": text}]}]}
        if dry:
            return f"dry-run: {'actualizaría comentario ' + existing if existing else 'crearía comentario'}"
        if existing:
            status, r = self._call("PUT", f"/rest/api/3/issue/{key}/comment/{existing}",
                                   {"body": body})
            return f"comentario actualizado ({status})" if status == 200 \
                else f"ERROR actualizando ({status}): {r.get('error')}"
        status, r = self._call("POST", f"/rest/api/3/issue/{key}/comment", {"body": body})
        return f"comentario creado ({status})" if status == 201 \
            else f"ERROR creando ({status}): {r.get('error')}"

    def set_field(self, key: str, field: str, value: float, dry: bool) -> str:
        if dry:
            return f"dry-run: pondría {field}={value}"
        status, r = self._call("PUT", f"/rest/api/3/issue/{key}",
                               {"fields": {field: round(value, 4)}})
        return f"campo {field} actualizado ({status})" if status == 204 \
            else f"ERROR campo ({status}): {r.get('error')}"


def jira_prefixes_from_providers() -> set[str] | None:
    """Si providers.toml enruta prefijos a jira, no intentes tickets de Trello/otros.

    Sin esto, un dry-run/REAL sobre todos los tickets de Langfuse intenta GOV-* en
    Jira y devuelve 404 (el prefijo vive en Trello u otro tablero).
    """
    from governance_ai.providers import dispatcher
    return dispatcher.prefixes_for_provider("jira")


def main(argv: list[str] | None = None, *, service=None, http_timeout: float | None = None,
         page_size: int | None = None, max_pages: int | None = None) -> int:
    ap = provider_arg_parser(
        prefixes_help="solo estos prefijos de ticket, p. ej. GOV,OPS "
                      "(lo usa ticket-sync.py para despachar por proveedor)",
    )
    args = ap.parse_args(argv)

    from governance_ai.providers import dispatcher
    try:
        writeback_timeout(http_timeout)
        writeback_pagination(page_size, max_pages)
        prefixes = dispatcher.resolve_effective_prefixes("jira", args.prefixes, allow_env=True)
    except ValueError as exc:
        print(t("providers.invalid_config", error=exc), file=sys.stderr)
        return 1

    if not prefixes and service is None:
        print(t("providers.jira_no_prefixes"))
        return 0
    if args.prefixes is None and "GOVAI_PREFIXES" not in os.environ and dispatcher.has_providers_config():
        print(t("providers.jira_file_prefixes", prefixes=','.join(sorted(prefixes))))

    snapshot, entries = (lf_costs(args.days, prefixes) if service is None else
                         lf_costs(args.days, prefixes, service=service))
    if getattr(snapshot, "degraded", False):
        # Un espejo de ceros sobre un backend caído es peor que no escribir.
        print(f"Gasto no comprobable ({snapshot.degraded_reason}); "
              "no se escribe ningún espejo.")
        return 1
    if not prefixes:
        print(t("providers.jira_no_prefixes"))
        return 0
    if not entries:
        print("Sin tickets con gasto en la ventana; nada que sincronizar.")
        return 0

    failures = skipped = 0
    try:
        # El lock cubre también la búsqueda de marcador: dos procesos no pueden
        # observar ausencia y crear dos comentarios para el mismo espejo.
        with sync_state.operation_lock():
            state = sync_state.load()
            options = {"timeout": http_timeout, "page_size": page_size, "max_pages": max_pages}
            jira = Jira(**{key: value for key, value in options.items() if value is not None})
            field = os.environ.get("JIRA_COST_FIELD")
            destination = destination_identity(
                getattr(jira, "base", os.environ.get("JIRA_BASE_URL", "")), field)
            for entry in sorted(entries, key=lambda item: item.ticket):
                ticket, cost = entry.ticket, float(entry.cost)
                writer = (lambda: jira.set_field(ticket, field, cost, args.dry_run)) if field \
                    else (lambda: jira.upsert_comment(ticket, entry.text(), args.dry_run))
                result, is_skipped = sync_state.sync_ticket(
                    state, "jira", entry, writer, destination=destination,
                    dry_run=args.dry_run, force=args.force,
                )
                if is_skipped:
                    skipped += 1
                    continue
                print(f"{ticket}: ${cost:.4f} -> {result}")
                if result.startswith("ERROR"):
                    failures += 1
    except LockTimeout:
        print(t_default("sync.lock_timeout"),
              file=sys.stderr)
        return 1
    if skipped:
        print(sync_state.format_sync_summary(skipped, dry_run=args.dry_run))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
