"""Adaptador read-only de resultados de work items desde Jira Cloud (OutcomeSource).

Implementa la lectura paginada de tickets y transiciones de estado de Jira Cloud,
normalizando los estados a las cinco etapas canónicas del dominio (`WorkItemStage`).

Reglas strictly contractuales del encargo 31.2:
- No almacena telemetría ni texto de tickets (no guarda títulos, descripciones ni comentarios).
- Mapeo explícito y case-insensitive. Estado ausente o no mapeado queda `UNKNOWN`, jamás `BACKLOG`.
- Usa `POST /rest/api/3/search/jql` (enhanced search con `nextPageToken`) y
  `POST /rest/api/3/changelog/bulkfetch` filtrado a `status`, hasta 1000 issues por lote.
- Paginación acotada, detección de cursor estancado y `OutcomeSourceError` ante fallos HTTP,
  JSON corrupto, respuesta incoherente o límite alcanzado. Un fallo nunca devuelve lista vacía.
- Credenciales redactadas en excepciones y mensajes de error.
"""
from __future__ import annotations

from datetime import date, datetime, time as datetime_time, timezone
from decimal import Decimal
import os
import time
from typing import Any, Callable, Iterable

from governance_ai.core.i18n import t_default
from governance_ai.core.http_redirect import open_authenticated
from governance_ai.core.platform import basic_auth, json_dumps_bytes
from governance_ai.core.validation import (
    parse_iso_datetime as _parse_datetime,
    parse_positive_decimal as _parse_decimal,
)
from governance_ai.governance.models import (
    OutcomeQuery, Scope, TransitionEvent, WorkItemOutcome, WorkItemStage,
)
from governance_ai.governance.analytics import filter_outcomes
from governance_ai.governance.ports import OutcomeSource, OutcomeSourceError
from governance_ai.providers.http_retry import (
    RetryPolicy, fetch_outcome_page, validate_outcome_transport,
)
from governance_ai.providers.outcome_config import normalize_stage_name, stage_mapping

_open = open_authenticated
UTC = timezone.utc


def _parse_jira_due_date(value: Any) -> datetime | None:
    """Normaliza el due date de Jira, que puede ser fecha sin hora o ISO completo."""
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value.strip())
        except ValueError:
            pass
        else:
            return datetime.combine(day, datetime_time.min, tzinfo=UTC)
    return _parse_datetime(value)

DEFAULT_JIRA_STATUS_MAP: dict[str, WorkItemStage] = {
    "backlog": WorkItemStage.BACKLOG,
    "to do": WorkItemStage.BACKLOG,
    "todo": WorkItemStage.BACKLOG,
    "open": WorkItemStage.BACKLOG,
    "selected for development": WorkItemStage.BACKLOG,
    "in progress": WorkItemStage.ACTIVE,
    "in development": WorkItemStage.ACTIVE,
    "coding": WorkItemStage.ACTIVE,
    "wip": WorkItemStage.ACTIVE,
    "in review": WorkItemStage.REVIEW,
    "code review": WorkItemStage.REVIEW,
    "qa": WorkItemStage.REVIEW,
    "testing": WorkItemStage.REVIEW,
    "in testing": WorkItemStage.REVIEW,
    "done": WorkItemStage.DONE,
    "closed": WorkItemStage.DONE,
    "resolved": WorkItemStage.DONE,
    "completed": WorkItemStage.DONE,
}


class JiraOutcomeSource(OutcomeSource):
    """Adaptador de resultados para Jira Cloud."""

    def __init__(
        self,
        base_url: str | None = None,
        email: str | None = None,
        api_token: str | None = None,
        status_mapping: dict[str, WorkItemStage | str] | None = None,
        sprint_field: str | None = None,
        epic_field: str | None = None,
        estimate_field: str | None = None,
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
        self.base_url = (base_url if base_url is not None else os.environ.get("JIRA_BASE_URL", "")).rstrip("/")
        self.email = email if email is not None else os.environ.get("JIRA_EMAIL", "")
        self.api_token = api_token if api_token is not None else os.environ.get("JIRA_API_TOKEN", "")
        self.timeout = timeout
        if not isinstance(page_size, int) or isinstance(page_size, bool) or not 1 <= page_size <= 100:
            raise ValueError(t_default("outcomes.invalid_page_size"))
        self.page_size = page_size
        self.max_pages = max_pages
        self.retry_policy = RetryPolicy(max_retries=max_retries,
                                        max_delay=retry_max_delay, base_delay=retry_base_delay)
        self.sleeper = sleeper
        self.transport = transport
        self.sprint_field = sprint_field if sprint_field is not None else os.environ.get(
            "JIRA_SPRINT_FIELD", "customfield_10020")
        self.epic_field = epic_field if epic_field is not None else os.environ.get(
            "JIRA_EPIC_FIELD", "customfield_10014")
        self.estimate_field = estimate_field if estimate_field is not None else os.environ.get(
            "JIRA_ESTIMATE_FIELD", "")

        self._status_map = stage_mapping(
            DEFAULT_JIRA_STATUS_MAP, status_mapping, "status_mapping")

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.email and self.api_token:
            creds = basic_auth(self.email, self.api_token)
            headers["Authorization"] = f"Basic {creds}"
        elif self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        return headers

    def _request(self, method: str, path: str, body_dict: dict[str, Any] | None = None) -> tuple[int, Any]:
        if self.transport is None and not self.base_url:
            raise OutcomeSourceError("JIRA_BASE_URL es obligatorio para leer resultados de Jira")
        url = f"{self.base_url}{path}" if path.startswith("/") else path
        headers = self._auth_headers()
        body_bytes = json_dumps_bytes(body_dict) if body_dict is not None else None
        return fetch_outcome_page(
            method,
            url,
            headers,
            body_bytes,
            transport=self.transport,
            open_fn=_open,
            timeout=self.timeout,
            retry_policy=self.retry_policy,
            sleeper=self.sleeper,
            api_label="Jira REST API",
            transport_label="Jira",
            error_cls=OutcomeSourceError,
            secrets=(self.api_token, self.email),
        )

    def normalize_stage(self, status_name: str | None) -> WorkItemStage:
        clean = normalize_stage_name(status_name)
        return self._status_map.get(clean, WorkItemStage.UNKNOWN) if clean else WorkItemStage.UNKNOWN

    def outcomes(self, query: OutcomeQuery) -> Iterable[WorkItemOutcome]:
        if query.provider is not None and query.provider.lower() != "jira":
            return []

        def jql_literal(value: str) -> str:
            return value.replace("\\", "\\\\").replace('"', '\\"')

        # Construir JQL basándose en el query
        jql_parts: list[str] = []
        if query.scope.project:
            jql_parts.append(f'project = "{jql_literal(query.scope.project)}"')
        if query.scope.ticket:
            jql_parts.append(f'issue = "{jql_literal(query.scope.ticket)}"')

        start_str = query.start.strftime("%Y-%m-%d %H:%M")
        end_str = query.end.strftime("%Y-%m-%d %H:%M")
        jql_parts.append(f'created < "{end_str}"')
        jql_parts.append(f'(resolutiondate IS EMPTY OR resolutiondate >= "{start_str}")')
        jql = " AND ".join(jql_parts)

        issues: list[dict[str, Any]] = []
        next_page_token: str | None = None
        page_count = 0
        seen_tokens: set[str] = set()

        while True:
            page_count += 1
            if page_count > self.max_pages:
                raise OutcomeSourceError(f"Extrapasado el máximo de páginas ({self.max_pages}) en búsqueda Jira JQL")

            requested_fields = [
                "status", "issuetype", "priority", "created", "updated",
                "resolutiondate", "project", "parent", "timetracking",
                "duedate", "issuelinks",
            ]
            requested_fields.extend(field for field in (
                self.sprint_field, self.epic_field, self.estimate_field
            ) if field and field not in requested_fields)
            payload: dict[str, Any] = {
                "jql": jql,
                "maxResults": self.page_size,
                "fields": requested_fields,
            }
            if next_page_token:
                payload["nextPageToken"] = next_page_token

            status_code, data = self._request("POST", "/rest/api/3/search/jql", payload)
            if not isinstance(data, dict):
                raise OutcomeSourceError(f"Respuesta incoherente de Jira JQL search (HTTP {status_code})")

            page_issues = data.get("issues")
            if not isinstance(page_issues, list):
                raise OutcomeSourceError("Respuesta Jira JQL search sin campo 'issues' válido")
            if any(not isinstance(issue, dict) for issue in page_issues):
                raise OutcomeSourceError("Respuesta Jira JQL search contiene un issue inválido")

            issues.extend(page_issues)

            new_token = data.get("nextPageToken")
            is_last = data.get("isLast", False)
            if not isinstance(is_last, bool):
                raise OutcomeSourceError("Campo isLast inválido en Jira JQL search")

            if is_last:
                break

            if new_token is None:
                raise OutcomeSourceError(
                    "Respuesta Jira no terminal sin cursor nextPageToken")

            if not isinstance(new_token, str):
                raise OutcomeSourceError("Cursor nextPageToken inválido en Jira")

            if not new_token.strip():
                raise OutcomeSourceError("Cursor nextPageToken vacío en Jira")

            if not page_issues:
                raise OutcomeSourceError(
                    "Respuesta Jira JQL search vacía con cursor no terminal")

            if new_token in seen_tokens:
                raise OutcomeSourceError("Cursor estancado detectado en nextPageToken de Jira")

            seen_tokens.add(new_token)
            next_page_token = new_token

        if not issues:
            return []

        seen_issue_ids: set[str] = set()
        seen_issue_keys: set[str] = set()
        for issue in issues:
            issue_id = issue.get("id")
            issue_key = issue.get("key")
            if (not isinstance(issue_id, str) or not issue_id.strip()
                    or issue_id != issue_id.strip()
                    or not isinstance(issue_key, str) or not issue_key.strip()
                    or issue_key != issue_key.strip()):
                raise OutcomeSourceError(
                    "Respuesta Jira JQL search contiene un issue con id/key inválidos")
            if issue_id in seen_issue_ids or issue_key.casefold() in seen_issue_keys:
                raise OutcomeSourceError(
                    "Respuesta Jira JQL search contiene issues duplicados")
            seen_issue_ids.add(issue_id)
            seen_issue_keys.add(issue_key.casefold())

        # Bulkfetch changelogs en lotes de hasta 1000 issues
        issue_keys = [issue["key"] for issue in issues]
        issue_id_to_key = {
            issue["id"]: issue["key"]
            for issue in issues
        }
        changelogs_by_key: dict[str, list[dict[str, Any]]] = {key: [] for key in issue_keys}

        batch_size = 1000
        for i in range(0, len(issue_keys), batch_size):
            batch = issue_keys[i:i + batch_size]
            bulk_token: str | None = None
            bulk_seen: set[str] = set()
            bulk_pages = 0
            while True:
                bulk_pages += 1
                if bulk_pages > self.max_pages:
                    raise OutcomeSourceError(
                        f"Extrapasado el máximo de páginas ({self.max_pages}) en changelog Jira")
                bulk_payload: dict[str, Any] = {
                    "issueIdsOrKeys": batch,
                    "fieldIds": ["status"],
                    "maxResults": 1000,
                }
                if bulk_token:
                    bulk_payload["nextPageToken"] = bulk_token
                status_code, bulk_data = self._request(
                    "POST", "/rest/api/3/changelog/bulkfetch", bulk_payload)
                if not isinstance(bulk_data, dict):
                    raise OutcomeSourceError(f"Error en Jira changelog bulkfetch (HTTP {status_code})")
                ch_items = bulk_data.get("issueChangeLogs")
                if not isinstance(ch_items, list):
                    raise OutcomeSourceError(
                        "Respuesta Jira changelog sin campo 'issueChangeLogs' válido")
                for item in ch_items:
                    if not isinstance(item, dict):
                        raise OutcomeSourceError("Entrada incoherente en changelog Jira")
                    issue_id = item.get("issueId")
                    if (not isinstance(issue_id, str) or not issue_id.strip()
                            or issue_id != issue_id.strip()):
                        raise OutcomeSourceError(
                            "Entrada Jira changelog con issueId inválido")
                    key = issue_id_to_key.get(issue_id, issue_id if issue_id in changelogs_by_key else "")
                    histories = item.get("changeHistories")
                    if not key or not isinstance(histories, list):
                        raise OutcomeSourceError("Entrada incompleta en changelog Jira")
                    if any(not isinstance(history, dict) for history in histories):
                        raise OutcomeSourceError("Historial incoherente en changelog Jira")
                    changelogs_by_key[key].extend(histories)
                new_bulk_token = bulk_data.get("nextPageToken")
                if new_bulk_token is None:
                    break
                if not isinstance(new_bulk_token, str):
                    raise OutcomeSourceError("Cursor nextPageToken inválido en changelog Jira")
                if not new_bulk_token.strip():
                    raise OutcomeSourceError(
                        "Cursor nextPageToken vacío en changelog Jira")
                if new_bulk_token == bulk_token or new_bulk_token in bulk_seen:
                    raise OutcomeSourceError("Cursor estancado detectado en changelog Jira")
                bulk_seen.add(str(new_bulk_token))
                bulk_token = str(new_bulk_token)

        # Construir WorkItemOutcome para cada issue
        outcomes_list: list[WorkItemOutcome] = []
        for issue in issues:
            key = issue["key"]
            fields = issue.get("fields")
            if not isinstance(fields, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene fields inválidos")

            created_at = _parse_datetime(fields.get("created"))
            updated_at = _parse_datetime(fields.get("updated"))
            if not created_at or not updated_at:
                raise OutcomeSourceError(f"Ticket Jira {key} sin created/updated válido")

            if updated_at < created_at:
                raise OutcomeSourceError(f"Ticket Jira {key} tiene updated anterior a created")

            raw_status = fields.get("status")
            if raw_status is not None and not isinstance(raw_status, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene status inválido")
            status_name = raw_status.get("name") if isinstance(raw_status, dict) else None
            if status_name is not None and not isinstance(status_name, str):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene status inválido")
            current_stage = self.normalize_stage(status_name)

            # Scope
            project_obj = fields.get("project")
            if project_obj is not None and not isinstance(project_obj, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene project inválido")
            project_key = project_obj.get("key") if isinstance(project_obj, dict) else None
            if (project_key is not None
                    and (not isinstance(project_key, str)
                         or not project_key.strip()
                         or project_key != project_key.strip())):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene project.key inválido")
            parent_obj = fields.get("parent")
            if parent_obj is not None and not isinstance(parent_obj, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene parent inválido")
            parent_key = parent_obj.get("key") if isinstance(parent_obj, dict) else None
            if (parent_key is not None
                    and (not isinstance(parent_key, str)
                         or not parent_key.strip()
                         or parent_key != parent_key.strip())):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene parent.key inválido")
            parent_fields = parent_obj.get("fields") if isinstance(parent_obj, dict) else None
            if parent_fields is not None and not isinstance(parent_fields, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene parent.fields inválido")
            parent_type_obj = parent_fields.get("issuetype") if isinstance(parent_fields, dict) else None
            if parent_type_obj is not None and not isinstance(parent_type_obj, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene parent.issuetype inválido")
            parent_type_name = parent_type_obj.get("name") if isinstance(parent_type_obj, dict) else None
            if parent_type_name is not None and not isinstance(parent_type_name, str):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene parent.issuetype.name inválido")
            parent_type = parent_type_name or ""
            epic_value = fields.get(self.epic_field) if self.epic_field else None
            if isinstance(epic_value, dict):
                epic_value = epic_value.get("key") or epic_value.get("value")
            elif epic_value is not None and not isinstance(epic_value, str):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene epic inválido")
            if (epic_value is not None
                    and (not isinstance(epic_value, str)
                         or not epic_value.strip()
                         or epic_value != epic_value.strip())):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene epic inválido")
            epic_key = parent_key if parent_key and "epic" in parent_type.lower() else epic_value

            scope = Scope(
                project=str(project_key) if project_key else None,
                epic=str(epic_key) if epic_key else None,
                ticket=key,
            )

            # Transiciones desde changelog
            raw_histories = changelogs_by_key.get(key, [])
            transitions: list[TransitionEvent] = []

            for history in raw_histories:
                if not isinstance(history, dict):
                    raise OutcomeSourceError(
                        f"Historial incoherente en Jira para ticket {key}")
                h_time = _parse_datetime(history.get("created"))
                if not h_time:
                    raise OutcomeSourceError(
                        f"Historial Jira inválido para ticket {key}: created")
                if h_time < created_at:
                    raise OutcomeSourceError(
                        f"Historial Jira anterior a creación para ticket {key}")
                if h_time > updated_at:
                    raise OutcomeSourceError(
                        f"Historial Jira posterior a updated para ticket {key}")

                items = history.get("items")
                if not isinstance(items, list):
                    raise OutcomeSourceError(
                        f"Historial Jira inválido para ticket {key}: items")
                for item in items:
                    if not isinstance(item, dict):
                        raise OutcomeSourceError(
                            f"Historial Jira inválido para ticket {key}: item")
                    raw_field_id = item.get("fieldId")
                    if raw_field_id is None:
                        raw_field_id = item.get("field")
                    if raw_field_id is not None and not isinstance(raw_field_id, str):
                        raise OutcomeSourceError(
                            f"Historial Jira inválido para ticket {key}: fieldId")
                    field_id = (raw_field_id or "").strip().lower()
                    if field_id == "status":
                        from_str = item.get("fromString")
                        to_str = item.get("toString")
                        if ((from_str is not None and not isinstance(from_str, str))
                                or (to_str is not None and not isinstance(to_str, str))):
                            raise OutcomeSourceError(
                                f"Historial Jira inválido para ticket {key}: estado")
                        from_st = self.normalize_stage(from_str)
                        to_st = self.normalize_stage(to_str)
                        transitions.append(TransitionEvent(
                            timestamp=h_time,
                            from_stage=from_st,
                            to_stage=to_st,
                            source_state=to_str,
                        ))

            # Ordenar transiciones cronológicamente
            transitions.sort(key=lambda t: t.timestamp)

            # Resolution date & completed_at
            raw_resolution = fields.get("resolutiondate")
            if raw_resolution not in (None, "") and _parse_datetime(raw_resolution) is None:
                raise OutcomeSourceError(
                    f"Ticket Jira {key} tiene resolutiondate inválida")
            completed_at = _parse_datetime(raw_resolution)
            if current_stage is WorkItemStage.DONE:
                if completed_at is None:
                    done_transitions = [t for t in transitions if t.to_stage is WorkItemStage.DONE]
                    completed_at = done_transitions[-1].timestamp if done_transitions else None
            else:
                completed_at = None

            if completed_at is not None and completed_at < created_at:
                raise OutcomeSourceError(f"Ticket Jira {key} tiene cierre anterior a created")
            if completed_at is not None and completed_at > updated_at:
                raise OutcomeSourceError(f"Ticket Jira {key} tiene cierre posterior a updated")

            # Issue type & priority & estimate & due_date
            issue_type_obj = fields.get("issuetype")
            if issue_type_obj is not None and not isinstance(issue_type_obj, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene issuetype inválido")
            issue_type = issue_type_obj.get("name") if isinstance(issue_type_obj, dict) else None
            if (issue_type is not None
                    and (not isinstance(issue_type, str)
                         or not issue_type.strip()
                         or issue_type != issue_type.strip())):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene issuetype.name inválido")

            priority_obj = fields.get("priority")
            if priority_obj is not None and not isinstance(priority_obj, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene priority inválido")
            priority = priority_obj.get("name") if isinstance(priority_obj, dict) else None
            if (priority is not None
                    and (not isinstance(priority, str)
                         or not priority.strip()
                         or priority != priority.strip())):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene priority.name inválido")

            timetracking = fields.get("timetracking")
            if timetracking is not None and not isinstance(timetracking, dict):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene timetracking inválido")
            est_sec = timetracking.get("originalEstimateSeconds") if isinstance(timetracking, dict) else None
            custom_estimate = fields.get(self.estimate_field) if self.estimate_field else None
            estimate = _parse_decimal(custom_estimate)
            if (custom_estimate not in (None, "") and estimate is None):
                raise OutcomeSourceError(
                    f"Ticket Jira {key} tiene estimate inválido")
            if estimate is None and est_sec is not None:
                try:
                    estimate = _parse_decimal(
                        Decimal(str(est_sec)) / Decimal("3600"))
                except (ArithmeticError, TypeError, ValueError):
                    estimate = None
                if estimate is None:
                    raise OutcomeSourceError(
                        f"Ticket Jira {key} tiene originalEstimateSeconds inválido")

            sprint_value = fields.get(self.sprint_field) if self.sprint_field else None
            sprint = None
            if isinstance(sprint_value, list):
                if any(not isinstance(value, dict) for value in sprint_value):
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene sprint inválido")
                sprint_names = []
                for value in sprint_value:
                    sprint_name = value.get("name")
                    if sprint_name is not None and not isinstance(sprint_name, str):
                        raise OutcomeSourceError(f"Ticket Jira {key} tiene sprint.name inválido")
                    if sprint_name:
                        sprint_names.append(sprint_name.strip())
                sprint = sprint_names[-1] if sprint_names else None
            elif isinstance(sprint_value, dict):
                sprint_name = sprint_value.get("name")
                if sprint_name is not None and not isinstance(sprint_name, str):
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene sprint.name inválido")
                sprint = sprint_name.strip() or None if sprint_name else None
            elif isinstance(sprint_value, str) and len(sprint_value.strip()) <= 120:
                sprint = sprint_value.strip() or None
            elif sprint_value is not None:
                raise OutcomeSourceError(f"Ticket Jira {key} tiene sprint inválido")

            raw_due = fields.get("duedate")
            due_date = _parse_jira_due_date(raw_due)
            if raw_due not in (None, "") and due_date is None:
                raise OutcomeSourceError(f"Ticket Jira {key} tiene duedate inválida")

            # Linked defects
            defects: list[str] = []
            links = fields.get("issuelinks")
            if links is not None and not isinstance(links, list):
                raise OutcomeSourceError(f"Ticket Jira {key} tiene issuelinks inválido")
            links = links or []
            for link in links:
                if not isinstance(link, dict):
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene issuelink inválido")
                inward = link.get("inwardIssue")
                outward = link.get("outwardIssue")
                if inward is None and outward is None:
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene issuelink sin issue")
                if ((inward is not None and not isinstance(inward, dict))
                        or (outward is not None and not isinstance(outward, dict))):
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene issuelink.issue inválido")
                if inward is not None and outward is not None:
                    raise OutcomeSourceError(
                        f"Ticket Jira {key} tiene issuelink en ambas direcciones")
                other_issue = inward if inward is not None else outward
                other_key = other_issue.get("key")
                if (other_key is not None
                        and (not isinstance(other_key, str)
                             or not other_key.strip()
                             or other_key != other_key.strip())):
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene issuelink.key inválido")
                if not isinstance(other_key, str) or not other_key:
                    raise OutcomeSourceError(
                        f"Ticket Jira {key} tiene issuelink sin key")
                other_fields = other_issue.get("fields")
                if other_fields is not None and not isinstance(other_fields, dict):
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene issuelink.fields inválido")
                other_type_obj = other_fields.get("issuetype") if isinstance(other_fields, dict) else None
                if other_type_obj is not None and not isinstance(other_type_obj, dict):
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene issuelink.issuetype inválido")
                other_type_name = other_type_obj.get("name") if isinstance(other_type_obj, dict) else None
                if other_type_name is not None and not isinstance(other_type_name, str):
                    raise OutcomeSourceError(f"Ticket Jira {key} tiene issuelink.issuetype.name inválido")
                other_type = other_type_name or ""
                if other_key and ("bug" in other_type.lower() or "defect" in other_type.lower()):
                    defects.append(other_key)

            outcome = WorkItemOutcome(
                ticket=key,
                provider="jira",
                created_at=created_at,
                updated_at=updated_at,
                completed_at=completed_at,
                scope=scope,
                issue_type=issue_type,
                priority=priority,
                estimate=estimate,
                sprint=sprint,
                parent_ticket=str(parent_key) if parent_key else None,
                due_date=due_date,
                current_stage=current_stage,
                transitions=tuple(transitions),
                linked_defects=tuple(sorted(set(defects))),
            )
            outcomes_list.append(outcome)

        # El JQL limita la petición, pero el contrato normalizado vuelve a
        # comprobar alcance, proveedor y solapamiento temporal ante respuestas
        # API demasiado amplias.
        return filter_outcomes(outcomes_list, query)


__all__ = ["JiraOutcomeSource", "DEFAULT_JIRA_STATUS_MAP"]
