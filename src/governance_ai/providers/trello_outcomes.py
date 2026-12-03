"""Adaptador read-only de resultados de work items desde Trello (OutcomeSource).

Implementa la lectura de tarjetas y acciones de tableros configurados en Trello,
normalizando las listas a las cinco etapas canónicas del dominio (`WorkItemStage`).

Reglas estrictas del encargo 31.2:
- Extrae únicamente el ID de ticket de los nombres de tarjetas y lo descarta de inmediato;
  jamás conserva nombres, descripciones ni comentarios.
- Mapeo explícito y case-insensitive de listas. Lista ausente o no mapeada queda `UNKNOWN`, jamás `BACKLOG`.
- Consulta tableros configurados, tarjetas `all`, listas del tablero y acciones `createCard`/`updateCard:idList`
  con paginación acotada mediante `before`.
- Paginación acotada, detección de cursor estancado y `OutcomeSourceError` ante fallos HTTP,
  JSON corrupto, respuesta incoherente o límite alcanzado. Un fallo nunca devuelve lista vacía.
- Credenciales redactadas en excepciones y mensajes de error.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import time
from typing import Any, Callable, Iterable, Mapping

from governance_ai.core.i18n import t_default
from governance_ai.core.http_redirect import open_authenticated
from governance_ai.core.platform import TICKET_BOUNDED_RE
from governance_ai.core.validation import (
    parse_iso_datetime as _parse_datetime,
)
from governance_ai.governance.analytics import filter_outcomes
from governance_ai.governance.models import (
    OutcomeQuery, Scope, TransitionEvent, WorkItemOutcome, WorkItemStage,
    ticket_prefix,
)
from governance_ai.governance.ports import OutcomeSource, OutcomeSourceError
from governance_ai.providers.http_retry import (
    RetryPolicy, fetch_outcome_page, validate_outcome_transport,
)
from governance_ai.providers.outcome_config import normalize_stage_name, stage_mapping

_open = open_authenticated
UTC = timezone.utc
MAX_TRELLO_CLOCK_SKEW = timedelta(seconds=5)
PARENT_TICKET_RE = re.compile(r"[A-Z][A-Z0-9]*-[A-Z0-9]+")


def resolve_card_ticket(card: Mapping[str, Any], board_prefix: str) -> str | None:
    """Contrato unificado de resolución de ticket para tarjetas Trello.

    Prioridad:
    1. Clave de ticket explícita en el nombre de la tarjeta coincidente con el prefijo
       del tablero. Si el título contiene un ticket de otro proyecto, se descarta para
       evitar atribuciones cruzadas erróneas sin recurrir a idShort.
       Si contiene múltiples tickets distintos, se descarta por ambiguo.
    2. Fallback a idShort de la tarjeta como '{PREFIX}-{idShort}'.
    """
    name = card.get("name")
    if isinstance(name, str):
        matches = [m.upper() for m in TICKET_BOUNDED_RE.findall(name)]
        distinct_matches = sorted(set(matches))
        if len(distinct_matches) == 1:
            ticket = distinct_matches[0]
            proj = ticket_prefix(ticket)
            if proj and proj.casefold() == board_prefix.casefold():
                return ticket
            return None
        if len(distinct_matches) > 1:
            return None

    raw_id_short = card.get("idShort")
    if (raw_id_short is not None
            and isinstance(raw_id_short, int)
            and not isinstance(raw_id_short, bool)
            and raw_id_short > 0):
        return f"{board_prefix.upper()}-{raw_id_short}"
    return None

DEFAULT_TRELLO_LIST_MAP: dict[str, WorkItemStage] = {
    "backlog": WorkItemStage.BACKLOG,
    "to do": WorkItemStage.BACKLOG,
    "todo": WorkItemStage.BACKLOG,
    "ideas": WorkItemStage.BACKLOG,
    "upcoming": WorkItemStage.BACKLOG,
    "doing": WorkItemStage.ACTIVE,
    "in progress": WorkItemStage.ACTIVE,
    "wip": WorkItemStage.ACTIVE,
    "started": WorkItemStage.ACTIVE,
    "review": WorkItemStage.REVIEW,
    "in review": WorkItemStage.REVIEW,
    "qa": WorkItemStage.REVIEW,
    "testing": WorkItemStage.REVIEW,
    "done": WorkItemStage.DONE,
    "completed": WorkItemStage.DONE,
    "closed": WorkItemStage.DONE,
    "finished": WorkItemStage.DONE,
}


def parse_board_map(raw: str) -> dict[str, str]:
    """Parsea ``PREFIJO=BOARD_ID`` sin aceptar entradas ambiguas."""
    if not isinstance(raw, str):
        raise ValueError("TRELLO_BOARD_MAP debe ser texto")
    if not raw.strip():
        return {}
    out: dict[str, str] = {}
    for pair in raw.split(","):
        prefix, separator, board = pair.partition("=")
        if (not separator or not prefix.strip() or not board.strip()
                or "=" in board):
            raise ValueError(
                "TRELLO_BOARD_MAP debe usar PREFIJO=BOARD_ID separado por comas")
        clean_prefix = prefix.strip()
        clean_board = board.strip()
        prefix_key = clean_prefix.casefold()
        if any(existing.casefold() == prefix_key for existing in out):
            raise ValueError("TRELLO_BOARD_MAP contiene prefijos duplicados")
        out[clean_prefix] = clean_board
    return out


def _board_map_from_env() -> dict[str, str]:
    return parse_board_map(os.environ.get("TRELLO_BOARD_MAP", ""))


def _validated_board_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("board_map debe ser una tabla")
    out: dict[str, str] = {}
    for prefix, board in value.items():
        if (not isinstance(prefix, str) or not prefix.strip()
                or not isinstance(board, str) or not board.strip()):
            raise ValueError("board_map exige prefijo e ID de tablero no vacíos")
        clean_prefix = prefix.strip()
        clean_board = board.strip()
        prefix_key = clean_prefix.casefold()
        if any(existing.casefold() == prefix_key for existing in out):
            raise ValueError("board_map contiene prefijos duplicados")
        out[clean_prefix] = clean_board
    return out


class TrelloOutcomeSource(OutcomeSource):
    """Adaptador de resultados para Trello."""

    def __init__(
        self,
        api_url: str | None = None,
        key: str | None = None,
        token: str | None = None,
        board_map: dict[str, str] | None = None,
        list_mapping: dict[str, WorkItemStage | str] | None = None,
        epic_label_prefix: str | None = None,
        estimate_custom_field: str | None = None,
        timeout: float = 30.0,
        max_pages: int = 50,
        max_retries: int = 2,
        retry_max_delay: float = 2.0,
        sleeper: Callable[[float], None] = time.sleep,
        transport: Callable[[str, str, dict[str, str], bytes | None], tuple[int, Any]] | None = None,
        retry_base_delay: float = 0.25,
        page_size: int = 100,
    ) -> None:
        validate_outcome_transport(timeout, max_pages)
        self.api_url = (api_url or os.environ.get("TRELLO_API", "https://api.trello.com")).rstrip("/")
        self.key = key if key is not None else os.environ.get("TRELLO_KEY", "")
        self.token = token if token is not None else os.environ.get("TRELLO_TOKEN", "")
        self.board_map = (_validated_board_map(board_map)
                          if board_map is not None else _board_map_from_env())
        self.epic_label_prefix = (epic_label_prefix if epic_label_prefix is not None
                                  else os.environ.get("TRELLO_EPIC_LABEL_PREFIX", "")).strip()
        self.estimate_custom_field = (estimate_custom_field if estimate_custom_field is not None
                                      else os.environ.get("TRELLO_ESTIMATE_CUSTOM_FIELD", "")).strip()
        self.timeout = timeout
        if not isinstance(page_size, int) or isinstance(page_size, bool) or not 1 <= page_size <= 100:
            raise ValueError(t_default("outcomes.invalid_page_size"))
        self.page_size = page_size
        self.max_pages = max_pages
        self.retry_policy = RetryPolicy(max_retries=max_retries,
                                        max_delay=retry_max_delay, base_delay=retry_base_delay)
        self.sleeper = sleeper
        self.transport = transport

        self._list_map = stage_mapping(
            DEFAULT_TRELLO_LIST_MAP, list_mapping, "list_mapping")

    def _request(self, method: str, path: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
        p = dict(params or {})
        if self.key:
            p["key"] = self.key
        if self.token:
            p["token"] = self.token

        query_str = urllib.parse.urlencode(p)
        base = f"{self.api_url}{path}" if path.startswith("/") else path
        url = f"{base}?{query_str}" if query_str else base
        headers = {"Accept": "application/json"}

        return fetch_outcome_page(
            method,
            url,
            headers,
            None,
            transport=self.transport,
            open_fn=_open,
            timeout=self.timeout,
            retry_policy=self.retry_policy,
            sleeper=self.sleeper,
            api_label="Trello API",
            transport_label="Trello",
            error_cls=OutcomeSourceError,
            secrets=(self.key, self.token),
        )

    def normalize_stage(self, list_name: str | None) -> WorkItemStage:
        clean = normalize_stage_name(list_name)
        return self._list_map.get(clean, WorkItemStage.UNKNOWN) if clean else WorkItemStage.UNKNOWN

    def outcomes(self, query: OutcomeQuery) -> Iterable[WorkItemOutcome]:
        if query.provider is not None and query.provider.lower() != "trello":
            return []
        if not self.board_map:
            raise OutcomeSourceError("TRELLO_BOARD_MAP es obligatorio para leer resultados de Trello")

        outcomes_list: list[WorkItemOutcome] = []

        for prefix, board_id in sorted(self.board_map.items()):
            if query.scope.project and query.scope.project.upper() != prefix.upper():
                continue

            # 1. Leer listas del tablero
            status_code, lists_data = self._request("GET", f"/1/boards/{board_id}/lists", {"fields": "id,name"})
            if not isinstance(lists_data, list):
                raise OutcomeSourceError(f"Respuesta incoherente leyendo listas de Trello (board {board_id}, HTTP {status_code})")

            list_id_to_name: dict[str, str] = {}
            for item in lists_data:
                if (not isinstance(item, dict)
                        or not isinstance(item.get("id"), str)
                        or not item["id"].strip()
                        or item["id"] != item["id"].strip()
                        or not isinstance(item.get("name"), str)):
                    raise OutcomeSourceError(
                        f"Respuesta incoherente en listas de Trello (board {board_id}, HTTP {status_code})")
                if item["id"] in list_id_to_name:
                    raise OutcomeSourceError(
                        f"Respuesta incoherente: lista Trello duplicada (board {board_id})")
                list_id_to_name[item["id"]] = item["name"]

            # 2. Leer tarjetas del tablero
            status_code, cards_data = self._request(
                "GET", f"/1/boards/{board_id}/cards/all",
                {"fields": "id,name,idShort,idList,dateLastActivity,due,labels",
                 "checklists": "all", "checklist_fields": "checkItems",
                 "customFieldItems": "true"}
            )
            if not isinstance(cards_data, list):
                raise OutcomeSourceError(f"Respuesta incoherente leyendo tarjetas de Trello (board {board_id}, HTTP {status_code})")

            # Extraer IDs de ticket y descartar el texto de la tarjeta
            card_info_by_id: dict[str, dict[str, Any]] = {}
            seen_ticket_keys: set[str] = set()
            for c in cards_data:
                if (not isinstance(c, dict) or not isinstance(c.get("id"), str)
                        or not c["id"].strip()
                        or c["id"] != c["id"].strip()
                        or not isinstance(c.get("name"), str)):
                    raise OutcomeSourceError(
                        f"Respuesta incoherente en tarjetas de Trello (board {board_id}, HTTP {status_code})")
                cid = str(c.get("id", ""))
                if cid in card_info_by_id:
                    raise OutcomeSourceError(
                        f"Respuesta incoherente: tarjeta Trello duplicada (board {board_id})")
                raw_id_short = c.get("idShort")
                if (raw_id_short is not None
                        and (not isinstance(raw_id_short, int)
                             or isinstance(raw_id_short, bool)
                             or raw_id_short <= 0)):
                    raise OutcomeSourceError(
                        f"Respuesta incoherente en tarjeta Trello (board {board_id})")
                raw_id_list = c.get("idList")
                if (not isinstance(raw_id_list, str)
                        or not raw_id_list.strip()
                        or raw_id_list != raw_id_list.strip()):
                    raise OutcomeSourceError(
                        f"Respuesta incoherente en tarjeta Trello (board {board_id})")

                ticket_key = resolve_card_ticket(c, prefix)
                if not ticket_key:
                    continue

                if query.scope.ticket and query.scope.ticket.upper() != ticket_key.upper():
                    continue
                ticket_identity = ticket_key.casefold()
                if ticket_identity in seen_ticket_keys:
                    raise OutcomeSourceError(
                        f"Respuesta incoherente: ticket Trello duplicado (board {board_id})")
                seen_ticket_keys.add(ticket_identity)

                def metadata_error() -> OutcomeSourceError:
                    # Nunca incluir nombre, descripción, comentarios, URL ni
                    # valores crudos: el ticket y el board bastan para operar.
                    return OutcomeSourceError(
                        f"Metadata incoherente en Trello (ticket {ticket_key}, "
                        f"board {board_id})")

                raw_checklists = c.get("checklists")
                if raw_checklists is not None:
                    if not isinstance(raw_checklists, list):
                        raise metadata_error()
                    for checklist in raw_checklists:
                        if not isinstance(checklist, dict) or not isinstance(
                                checklist.get("checkItems"), list):
                            raise metadata_error()
                        for item in checklist["checkItems"]:
                            if not isinstance(item, dict) or not isinstance(
                                    item.get("state"), str) or item["state"] not in {
                                        "complete", "incomplete"}:
                                raise metadata_error()

                raw_custom_fields = c.get("customFieldItems")
                if raw_custom_fields is not None:
                    if not isinstance(raw_custom_fields, list):
                        raise metadata_error()
                    if any(not isinstance(item, dict) or not item.get("idCustomField")
                           for item in raw_custom_fields):
                        raise metadata_error()
                    if any(not isinstance(item.get("idCustomField"), str)
                           or not item["idCustomField"].strip()
                           or item["idCustomField"] != item["idCustomField"].strip()
                           for item in raw_custom_fields):
                        raise metadata_error()
                    if any(item.get("value") is not None
                           and not isinstance(item.get("value"), dict)
                           for item in raw_custom_fields):
                        raise metadata_error()

                raw_labels = c.get("labels")
                if raw_labels is not None:
                    if not isinstance(raw_labels, list):
                        raise metadata_error()
                    if any(not isinstance(label, dict)
                           or not isinstance(label.get("name"), str)
                           for label in raw_labels):
                        raise metadata_error()

                # ALMACENAR ÚNICAMENTE METADATA NORMALIZADA (sin name, desc ni comentarios)
                labels = tuple(sorted({
                    str(label.get("name", "")).strip()
                    for label in (c.get("labels") or []) if isinstance(label, dict)
                    and str(label.get("name", "")).strip()
                }))
                epic = None
                if self.epic_label_prefix:
                    for label in labels:
                        if label.lower().startswith(self.epic_label_prefix.lower()):
                            candidate = label[len(self.epic_label_prefix):].strip(" :#-")
                            if PARENT_TICKET_RE.fullmatch(candidate.upper()):
                                epic = candidate.upper()
                                break
                checklist_items = [item for checklist in (c.get("checklists") or [])
                                   if isinstance(checklist, dict)
                                   for item in (checklist.get("checkItems") or [])
                                   if isinstance(item, dict)]
                estimate = None
                if self.estimate_custom_field:
                    for item in raw_custom_fields or []:
                        if item["idCustomField"] != self.estimate_custom_field:
                            continue
                        raw_value = item.get("value")
                        if raw_value is None:
                            estimate = None
                        elif not isinstance(raw_value, dict):
                            raise metadata_error()
                        else:
                            value = raw_value.get("number")
                            if value in (None, ""):
                                estimate = None
                            else:
                                try:
                                    parsed = Decimal(str(value))
                                except (ArithmeticError, ValueError):
                                    raise metadata_error() from None
                                if not parsed.is_finite() or parsed < Decimal(0):
                                    raise metadata_error()
                                estimate = parsed
                        break
                card_info_by_id[cid] = {
                    "ticket": ticket_key,
                    "idList": raw_id_list,
                    "dateLastActivity": c.get("dateLastActivity"),
                    "due": c.get("due"),
                    "labels": labels,
                    "epic": epic,
                    "checklist_total": len(checklist_items) if c.get("checklists") is not None else None,
                    "checklist_completed": sum(item.get("state") == "complete" for item in checklist_items)
                    if c.get("checklists") is not None else None,
                    "estimate": estimate,
                }

            if not card_info_by_id:
                continue

            # 3. Leer acciones del tablero (createCard, updateCard:idList) con paginación acotada
            all_actions: list[dict[str, Any]] = []
            seen_action_ids: set[str] = set()
            before: str | None = None
            page_count = 0
            seen_befores: set[str] = set()

            while True:
                page_count += 1
                if page_count > self.max_pages:
                    raise OutcomeSourceError(f"Extrapasado el máximo de páginas ({self.max_pages}) en acciones Trello")

                params: dict[str, Any] = {
                    "filter": "createCard,updateCard:idList",
                    "limit": self.page_size,
                }
                if before:
                    params["before"] = before

                status_code, actions_data = self._request("GET", f"/1/boards/{board_id}/actions", params)
                if not isinstance(actions_data, list):
                    raise OutcomeSourceError(f"Respuesta incoherente leyendo acciones de Trello (board {board_id}, HTTP {status_code})")
                if any(not isinstance(action, dict)
                       or not isinstance(action.get("type"), str)
                       or not action["type"].strip()
                       or not isinstance(action.get("data"), dict)
                       for action in actions_data):
                    raise OutcomeSourceError(
                        f"Respuesta incoherente en acciones de Trello (board {board_id}, HTTP {status_code})")

                if not actions_data:
                    break

                last_id: str | None = None
                if len(actions_data) >= self.page_size:
                    last_id = actions_data[-1].get("id")
                    if (not isinstance(last_id, str) or not last_id.strip()
                            or last_id != last_id.strip()):
                        raise OutcomeSourceError(
                            f"Cursor inválido en paginación de acciones Trello (board {board_id})")
                    if last_id in seen_befores or last_id == before:
                        raise OutcomeSourceError(
                            "Cursor estancado detectado en paginación de acciones Trello")
                    if any(isinstance(action, dict)
                           and action.get("id") == last_id
                           for action in actions_data[:-1]):
                        raise OutcomeSourceError(
                            "Cursor estancado detectado en paginación de acciones Trello")

                for action in actions_data:
                    if (not isinstance(action.get("id"), str)
                            or not action["id"].strip()
                            or action["id"] != action["id"].strip()
                            or _parse_datetime(action.get("date")) is None):
                        raise OutcomeSourceError(
                            f"Respuesta incoherente en acciones de Trello (board {board_id})")
                    if action["id"] in seen_action_ids:
                        raise OutcomeSourceError(
                            f"Respuesta incoherente: acción Trello duplicada (board {board_id})")
                    seen_action_ids.add(action["id"])
                    card_ref = action["data"].get("card")
                    if (not isinstance(card_ref, dict)
                            or not isinstance(card_ref.get("id"), str)
                            or not card_ref["id"].strip()
                            or card_ref["id"] != card_ref["id"].strip()):
                        raise OutcomeSourceError(
                            f"Respuesta incoherente en acciones de Trello (board {board_id})")
                    action_data = action["data"]
                    for field_name in ("old", "listBefore", "listAfter"):
                        field_value = action_data.get(field_name)
                        if field_value is not None and not isinstance(field_value, dict):
                            raise OutcomeSourceError(
                                f"Respuesta incoherente en acciones de Trello (board {board_id})")
                        if isinstance(field_value, dict):
                            for identity_name in ("id", "name"):
                                identity_value = field_value.get(identity_name)
                                if (identity_value is not None
                                             and (not isinstance(identity_value, str)
                                             or not identity_value.strip()
                                             or identity_value != identity_value.strip())):
                                    raise OutcomeSourceError(
                                        f"Respuesta incoherente en acciones de Trello (board {board_id})")
                    old = action_data.get("old") or {}
                    if ("idList" in old
                            and (not isinstance(old["idList"], str)
                                 or not old["idList"].strip()
                                 or old["idList"] != old["idList"].strip())):
                        raise OutcomeSourceError(
                            f"Respuesta incoherente en acciones de Trello (board {board_id})")
                    if action["type"] == "updateCard":
                        movement_signalled = (
                            "idList" in old
                            or "listBefore" in action_data
                            or "listAfter" in action_data
                        )
                        if movement_signalled:
                            list_before = action_data.get("listBefore")
                            list_after = action_data.get("listAfter")
                            if not (
                                isinstance(list_before, dict)
                                and isinstance(list_after, dict)
                                and any(
                                    isinstance(list_before.get(identity_name), str)
                                    and list_before[identity_name].strip()
                                    for identity_name in ("id", "name")
                                )
                                and any(
                                    isinstance(list_after.get(identity_name), str)
                                    and list_after[identity_name].strip()
                                    for identity_name in ("id", "name")
                                )
                            ):
                                raise OutcomeSourceError(
                                    f"Respuesta incoherente en acciones de Trello (board {board_id})")

                all_actions.extend(actions_data)

                if len(actions_data) < self.page_size:
                    break
                assert last_id is not None
                seen_befores.add(last_id)
                before = last_id

            # Agrupar acciones por card ID
            actions_by_card: dict[str, list[dict[str, Any]]] = {cid: [] for cid in card_info_by_id}
            for act in all_actions:
                data = act["data"]
                card_ref = data["card"]
                cid = card_ref["id"]
                if cid in actions_by_card:
                    actions_by_card[cid].append(act)

            # 4. Construir WorkItemOutcome para cada tarjeta
            for cid, info in card_info_by_id.items():
                ticket_key = info["ticket"]
                list_id = info["idList"]
                current_list_name = list_id_to_name.get(list_id)
                current_stage = self.normalize_stage(current_list_name)

                card_actions = actions_by_card.get(cid, [])
                # Ordenar por el instante real, no por el texto ISO: Trello
                # suele devolver ``Z``, pero respuestas válidas pueden usar
                # offsets distintos. El orden lexicográfico de esos textos no
                # coincide necesariamente con el cronológico y, sin
                # dateLastActivity, se usa la última acción como updated_at.
                card_actions.sort(key=lambda a: _parse_datetime(a.get("date"))
                                  or datetime.max.replace(tzinfo=UTC))

                created_at: datetime | None = None
                transitions: list[TransitionEvent] = []

                for act in card_actions:
                    act_date = _parse_datetime(act.get("date"))
                    if not act_date:
                        raise OutcomeSourceError(
                            f"Acción Trello inválida para ticket {ticket_key}")

                    act_type = act["type"]
                    act_data = act["data"]

                    if act_type == "createCard":
                        if created_at is None or act_date < created_at:
                            created_at = act_date

                    elif act_type == "updateCard" and (
                        "idList" in (act_data.get("old") or {})
                        or (act_data.get("listBefore") and act_data.get("listAfter"))
                    ):
                        list_before_data = act_data.get("listBefore") or {}
                        list_after_data = act_data.get("listAfter") or {}
                        from_name = list_before_data.get("name") or list_id_to_name.get(
                            list_before_data.get("id", ""))
                        to_name = list_after_data.get("name") or list_id_to_name.get(
                            list_after_data.get("id", ""))

                        from_st = self.normalize_stage(from_name)
                        to_st = self.normalize_stage(to_name)

                        transitions.append(TransitionEvent(
                            timestamp=act_date,
                            from_stage=from_st,
                            to_stage=to_st,
                            source_state=to_name or from_name,
                        ))

                raw_last_activity = info.get("dateLastActivity")
                if (raw_last_activity not in (None, "")
                        and _parse_datetime(raw_last_activity) is None):
                    raise OutcomeSourceError(
                        f"Tarjeta Trello de {ticket_key} tiene dateLastActivity inválida")
                updated_at = _parse_datetime(raw_last_activity)
                if updated_at is None and card_actions:
                    updated_at = _parse_datetime(card_actions[-1].get("date"))

                if not created_at:
                    if re.fullmatch(r"[0-9a-fA-F]{24}", cid):
                        created_at = datetime.fromtimestamp(int(cid[:8], 16), tz=UTC)
                    else:
                        raise OutcomeSourceError(
                            f"Tarjeta Trello de {ticket_key} sin createCard ni ObjectId válido")

                if not updated_at:
                    updated_at = created_at
                if updated_at < created_at:
                    # Trello puede fechar dateLastActivity unos milisegundos antes
                    # que la acción createCard del mismo alta. Normalizamos sólo
                    # ese pequeño desfase; una cronología materialmente imposible
                    # sigue degradando la fuente en vez de inventar datos.
                    if created_at - updated_at <= MAX_TRELLO_CLOCK_SKEW:
                        updated_at = created_at
                    else:
                        raise OutcomeSourceError(
                            f"Tarjeta Trello de {ticket_key} tiene actualización anterior a creación")

                if any(t.timestamp < created_at for t in transitions):
                    raise OutcomeSourceError(
                        f"Historial Trello anterior a creación para ticket {ticket_key}")
                if any(t.timestamp > updated_at for t in transitions):
                    raise OutcomeSourceError(
                        f"Historial Trello posterior a actualización para ticket {ticket_key}")
                transitions.sort(key=lambda t: t.timestamp)

                completed_at: datetime | None = None
                if current_stage is WorkItemStage.DONE:
                    done_transitions = [t for t in transitions if t.to_stage is WorkItemStage.DONE]
                    completed_at = done_transitions[-1].timestamp if done_transitions else None

                raw_due = info.get("due")
                if raw_due not in (None, "") and _parse_datetime(raw_due) is None:
                    raise OutcomeSourceError(
                        f"Tarjeta Trello de {ticket_key} tiene due inválida")
                due_date = _parse_datetime(raw_due)

                scope = Scope(
                    project=prefix,
                    ticket=ticket_key,
                    epic=info.get("epic"),
                )

                outcome = WorkItemOutcome(
                    ticket=ticket_key,
                    provider="trello",
                    created_at=created_at,
                    updated_at=updated_at,
                    completed_at=completed_at,
                    scope=scope,
                    due_date=due_date,
                    estimate=info.get("estimate"),
                    labels=info.get("labels", ()),
                    parent_ticket=info.get("epic"),
                    checklist_total=info.get("checklist_total"),
                    checklist_completed=info.get("checklist_completed"),
                    current_stage=current_stage,
                    transitions=tuple(transitions),
                )
                outcomes_list.append(outcome)

        return filter_outcomes(outcomes_list, query)


__all__ = [
    "DEFAULT_TRELLO_LIST_MAP",
    "TICKET_BOUNDED_RE",
    "TrelloOutcomeSource",
    "parse_board_map",
    "resolve_card_ticket",
]
