#!/usr/bin/env python3
"""governance_ai.providers.trello — PHASE5 S5: escribe el coste de IA en la tarjeta de Trello.

Mismo contrato que jira-sync.py (--days, --dry-run, --force; upsert idempotente con
marcador). Convención de mapeo: el ticket de la rama sigue siendo [A-Z]+-[0-9]+;
el prefijo se traduce a tablero vía TRELLO_BOARD_MAP y el número es el idShort
de la tarjeta en ese tablero (visible en la URL de la tarjeta y en su carátula).

Entorno (junto a las claves de Langfuse):
    TRELLO_KEY=...              # https://trello.com/app-key
    TRELLO_TOKEN=...
    TRELLO_BOARD_MAP=GOV=abc123boardid,OPS=def456boardid
    GOVAI_PREFIXES=GOV,OPS       # lo inyecta ticket-sync.py
"""
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from governance_ai.core.file_lock import LockTimeout
from governance_ai.core.http_redirect import open_authenticated, site_identity
from governance_ai.core.i18n import t, t_default
from governance_ai.core.platform import (
    TICKET_CANONICAL_RE as TICKET_RE, apply_env_file, langfuse_host,
)
from governance_ai.core.validation import provider_arg_parser, required_env
from governance_ai.governance.mirror import MARKER
from governance_ai.governance.models import ticket_prefix
from governance_ai.providers import sync_state, writeback_timeout, writeback_pagination
from governance_ai.providers.trello_outcomes import parse_board_map, resolve_card_ticket
from governance_ai.providers.http_retry import execute_json_request

apply_env_file()

LF_HOST = langfuse_host()
# `TRELLO_API` se resuelve en `Trello.__init__`, no aquí: una constante de módulo
# congela el destino en el instante del import.
TICKET_NAME_BOUNDARY = r"(?<![A-Z0-9-]){ticket}(?![A-Z0-9-])"
_open = open_authenticated
_site_identity = site_identity
_env = required_env


def destination_identity(api: str, board: str, card_id: str | None = None) -> str:
    if card_id:
        return f"trello|{_site_identity(api)}|board:{board}|card:{card_id}|comment"
    return f"trello|{_site_identity(api)}|board:{board}|comment"


def board_map() -> dict:
    return parse_board_map(_env("TRELLO_BOARD_MAP"))


def lf_costs(days: int, prefixes: set[str] | None = None, service=None) -> tuple[object, tuple]:
    """Espejos del periodo. Mismo DTO que Jira: nadie reagrega coste dos veces."""
    from governance_ai.providers.jira import lf_costs as _jira_lf_costs

    return _jira_lf_costs(days=days, prefixes=prefixes, service=service)


class Trello:
    def __init__(self, *, timeout: float | None = None,
                 page_size: int | None = None, max_pages: int | None = None):
        self.timeout = writeback_timeout(timeout)
        self.page_size, self.max_pages = writeback_pagination(page_size, max_pages)
        self.key, self.token = _env("TRELLO_KEY"), _env("TRELLO_TOKEN")
        self.api = os.environ.get("TRELLO_API", "https://api.trello.com").rstrip("/")

    def destination_identity(self, board: str) -> str:
        return destination_identity(self.api, board)

    def _call(self, method, path, **params):
        params.update(key=self.key, token=self.token)
        url = f"{self.api}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, method=method)
        return execute_json_request(req, opener=_open, timeout=self.timeout)

    def find_card(self, board_id: str, id_short: int, ticket: str = ""):
        """Encuentra la tarjeta correspondiente al ticket usando el contrato unificado.
        Rechaza identidades ambiguas/duplicadas antes de escribir.
        """
        status, cards = self._call("GET", f"/1/boards/{board_id}/cards/all",
                                   fields="id,idShort,name,closed")
        if status in (400, 404):
            status, cards = self._call("GET", f"/1/boards/{board_id}/cards",
                                       fields="id,idShort,name,closed")
        if status != 200:
            detail = cards.get("error") if isinstance(cards, dict) else cards
            raise ValueError(f"error leyendo tarjetas Trello ({status}): {detail}")
        if not isinstance(cards, list):
            raise ValueError("respuesta incoherente leyendo tarjetas Trello")
        for card in cards:
            if not isinstance(card, dict):
                raise ValueError("tarjeta Trello con forma incoherente")
            card_id = card.get("id")
            if (not isinstance(card_id, str) or not card_id
                    or card_id != card_id.strip()):
                raise ValueError("tarjeta Trello sin id")

        prefix = ticket_prefix(ticket) or ""
        if not prefix:
            matching = [c for c in cards if c.get("idShort") == id_short]
            if len(matching) > 1:
                open_cards = [c for c in matching if not c.get("closed")]
                if len(open_cards) == 1:
                    return open_cards[0]["id"]
                raise ValueError(f"múltiples tarjetas para idShort {id_short}")
            return matching[0]["id"] if matching else None

        target_ticket = ticket.upper()
        matching_cards = []
        for c in cards:
            card_ticket = resolve_card_ticket(c, prefix)
            if card_ticket and card_ticket == target_ticket:
                matching_cards.append(c)

        if not matching_cards:
            return None
        if len(matching_cards) == 1:
            return matching_cards[0]["id"]

        open_cards = [c for c in matching_cards if not c.get("closed")]
        if len(open_cards) == 1:
            return open_cards[0]["id"]

        raise ValueError(f"identidad de tarjeta ambigua o duplicada para ticket {target_ticket}")

    def _find_marker_action(self, card_id: str):
        """Find a marked comment using Trello's bounded ``before`` pages."""
        before = None
        for _ in range(self.max_pages):
            params = {
                "filter": "commentCard",
                "limit": self.page_size,
            }
            if before:
                params["before"] = before
            status, actions = self._call(
                "GET", f"/1/cards/{card_id}/actions", **params)
            if status != 200:
                return status, actions, None
            if not isinstance(actions, list):
                return 0, {"error": "respuesta incoherente leyendo acciones Trello"}, None
            if not actions:
                return status, actions, None
            for action in actions:
                if not isinstance(action, dict):
                    return 0, {"error": "acción Trello con forma incoherente"}, None
                data = action.get("data", {})
                if not isinstance(data, dict):
                    return 0, {"error": "acción Trello sin metadata válida"}, None
                text = data.get("text") or ""
                if not isinstance(text, str):
                    return 0, {"error": "comentario Trello con texto inválido"}, None
                if MARKER in text:
                    action_id = action.get("id")
                    if (not isinstance(action_id, str) or not action_id
                            or action_id != action_id.strip()):
                        return 0, {"error": "acción Trello marcada sin id"}, None
                    return status, actions, action_id

            if len(actions) < self.page_size:
                return status, actions, None
            next_before = actions[-1].get("id")
            if (not isinstance(next_before, str) or not next_before
                    or next_before != next_before.strip()
                    or next_before == before):
                return 0, {"error": "cursor Trello estancado"}, None
            before = next_before
        return 0, {"error": "límite de páginas de acciones Trello alcanzado"}, None

    def upsert_comment(self, card_id: str, text: str, dry: bool) -> str:
        status, actions, existing = self._find_marker_action(card_id)
        if status != 200:
            return f"ERROR leyendo comentarios ({status}): {actions.get('error')}"
        if dry:
            return f"dry-run: {'actualizaría ' + existing if existing else 'crearía comentario'}"
        if existing:
            status, r = self._call("PUT", f"/1/actions/{existing}", text=text)
            return f"comentario actualizado ({status})" if status == 200 \
                else f"ERROR actualizando ({status}): {r.get('error')}"
        status, r = self._call("POST", f"/1/cards/{card_id}/actions/comments", text=text)
        return f"comentario creado ({status})" if status == 200 \
            else f"ERROR creando ({status}): {r.get('error')}"


def trello_prefixes_from_providers() -> set[str] | None:
    from governance_ai.providers import dispatcher
    return dispatcher.prefixes_for_provider("trello")


def main(argv: list[str] | None = None, *, service=None, http_timeout: float | None = None,
         page_size: int | None = None, max_pages: int | None = None) -> int:
    ap = provider_arg_parser(
        prefixes_help="solo estos prefijos de ticket, p. ej. GOV,OPS "
                      "(por defecto, GOVAI_PREFIXES del entorno)",
    )
    args = ap.parse_args(argv)

    from governance_ai.providers import dispatcher
    try:
        writeback_timeout(http_timeout)
        writeback_pagination(page_size, max_pages)
        assigned = dispatcher.resolve_effective_prefixes("trello", args.prefixes, allow_env=True)
    except ValueError as exc:
        print(t("providers.invalid_config", error=exc), file=sys.stderr)
        return 1

    if not assigned:
        print(t("providers.trello_no_prefixes"))
        return 0

    try:
        boards = {prefix.casefold(): board for prefix, board in board_map().items()}
    except (ValueError, SystemExit) as exc:
        print(t("providers.trello_config_error", error=exc), file=sys.stderr)
        return 1

    missing = [p for p in sorted(assigned) if p.casefold() not in boards]
    if missing:
        print(t("providers.trello_missing_board", missing=', '.join(missing)),
              file=sys.stderr)
        return 1

    snapshot, entries = (lf_costs(args.days, assigned) if service is None else
                         lf_costs(args.days, assigned, service=service))
    if getattr(snapshot, "degraded", False):
        print(f"Gasto no comprobable ({snapshot.degraded_reason}); "
              "no se escribe ningún espejo.")
        return 1
    failures = synced = skipped = 0
    try:
        with sync_state.operation_lock():
            state = sync_state.load()
            options = {"timeout": http_timeout, "page_size": page_size, "max_pages": max_pages}
            trello = Trello(**{key: value for key, value in options.items() if value is not None})
            for entry in sorted(entries, key=lambda item: item.ticket):
                ticket, cost = entry.ticket, float(entry.cost)
                prefix, num = TICKET_RE.match(ticket).groups()
                board = boards.get(prefix.casefold())
                if not board:
                    continue
                try:
                    card = trello.find_card(board, int(num), ticket)
                except ValueError as exc:
                    print(f"{ticket}: ERROR leyendo tarjetas: {exc}")
                    failures += 1
                    continue
                if not card:
                    print(f"{ticket}: sin tarjeta idShort={num} ni nombre con '{ticket}' "
                          f"en el tablero de {prefix}")
                    failures += 1
                    continue
                destination = destination_identity(
                    getattr(trello, "api", os.environ.get("TRELLO_API", "https://api.trello.com")),
                    board, card_id=card)
                result, is_skipped = sync_state.sync_ticket(
                    state, "trello", entry, lambda: trello.upsert_comment(card, entry.text(), args.dry_run),
                    destination=destination, dry_run=args.dry_run, force=args.force,
                )
                if is_skipped:
                    skipped += 1
                    continue
                print(f"{ticket}: ${cost:.4f} -> {result}")
                if result.startswith("ERROR"):
                    failures += 1
                synced += 1
    except LockTimeout:
        print(t_default("sync.lock_timeout"),
              file=sys.stderr)
        return 1
    if skipped:
        print(sync_state.format_sync_summary(skipped, dry_run=args.dry_run))
    if not synced and not failures and not skipped:
        print("Sin tickets que mapeen a tableros de Trello en la ventana.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
