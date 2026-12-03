"""Composición read-only de las fuentes Jira/Trello configuradas."""
from __future__ import annotations
import os
from typing import Iterable
from governance_ai.governance.models import OutcomeQuery, WorkItemOutcome
from governance_ai.governance.ports import OutcomeSource, OutcomeSourceError


class FailedOutcomeSource(OutcomeSource):
    """Puerto de resultados que conserva un fallo de configuración explícito."""

    configuration_error = True

    def __init__(self, error: str) -> None:
        self._error = str(error) or "fuente de resultados no disponible"

    @property
    def error(self) -> str:
        return self._error

    def outcomes(self, query: OutcomeQuery) -> Iterable[WorkItemOutcome]:
        del query
        raise OutcomeSourceError(self._error)


class CombinedOutcomeSource(OutcomeSource):
    def __init__(self, *sources: OutcomeSource) -> None:
        if not sources:
            raise ValueError("se requiere al menos una fuente de resultados")
        self._sources = tuple(sources)
        self.configuration_error = any(
            getattr(source, "configuration_error", False)
            for source in self._sources)

    def outcomes(self, query: OutcomeQuery) -> Iterable[WorkItemOutcome]:
        # Una fuente inválida no debe permitir que otra fuente haga I/O antes
        # de devolver un resultado que ya sabemos que no es publicable.
        for source in self._sources:
            if getattr(source, "configuration_error", False):
                raise OutcomeSourceError(getattr(
                    source, "error", "configuración de resultados inválida"))
        rows: list[WorkItemOutcome] = []
        seen: set[str] = set()
        try:
            for source in self._sources:
                for item in source.outcomes(query):
                    if (not isinstance(item.ticket, str)
                            or not item.ticket.strip()
                            or item.ticket != item.ticket.strip()
                            or not isinstance(item.provider, str)
                            or not item.provider.strip()
                            or item.provider != item.provider.strip()):
                        raise OutcomeSourceError(
                            "resultado de fuente con identidad textual inválida")
                    ticket_key = item.ticket.strip().casefold()
                    if ticket_key in seen:
                        raise OutcomeSourceError(
                            f"resultado duplicado para ticket {item.ticket}")
                    seen.add(ticket_key)
                    rows.append(item)
        except OutcomeSourceError:
            raise
        except Exception as exc:  # noqa: BLE001 — frontera de adaptadores
            raise OutcomeSourceError(
                "fallo al combinar fuentes de resultados") from exc
        return tuple(rows)


def configured_outcome_sources_dict(
    cfg: object,
    *,
    env: dict[str, str] | None = None,
    lang: str = "es",
) -> dict[str, OutcomeSource]:
    """Construye un diccionario con las fuentes individuales Jira/Trello configuradas."""
    from governance_ai.core.i18n import t
    from governance_ai.core.validation import credential_state
    from governance_ai.providers.jira_outcomes import JiraOutcomeSource
    from governance_ai.providers.trello_outcomes import TrelloOutcomeSource, parse_board_map

    sources: dict[str, OutcomeSource] = {}
    env = os.environ if env is None else env

    jira_keys = ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")
    jira_ready, jira_missing = credential_state(jira_keys, env=env)
    if jira_ready:
        sources["jira"] = JiraOutcomeSource(
            base_url=env["JIRA_BASE_URL"], email=env["JIRA_EMAIL"],
            api_token=env["JIRA_API_TOKEN"],
            status_mapping=getattr(cfg, "jira_status_map", None) or None,
            sprint_field=getattr(cfg, "jira_sprint_field", ""),
            epic_field=getattr(cfg, "jira_epic_field", ""),
            estimate_field=getattr(cfg, "jira_estimate_field", ""),
            **cfg.transport_options)
    elif jira_missing:
        sources["jira"] = FailedOutcomeSource(
            t("ui.jira_credentials_incomplete", lang).format(missing=", ".join(jira_missing)))

    trello_keys = ("TRELLO_KEY", "TRELLO_TOKEN", "TRELLO_BOARD_MAP")
    trello_ready, trello_missing = credential_state(trello_keys, env=env)
    if trello_ready:
        try:
            sources["trello"] = TrelloOutcomeSource(
                api_url=env.get("TRELLO_API", "https://api.trello.com"),
                key=env["TRELLO_KEY"], token=env["TRELLO_TOKEN"],
                board_map=parse_board_map(env["TRELLO_BOARD_MAP"]),
                list_mapping=getattr(cfg, "trello_list_map", None) or None,
                epic_label_prefix=getattr(cfg, "trello_epic_label_prefix", ""),
                estimate_custom_field=getattr(cfg, "trello_estimate_custom_field", ""),
                **cfg.transport_options)
        except ValueError as exc:
            sources["trello"] = FailedOutcomeSource(
                t("ui.health_invalid_config", lang).format(error=str(exc)))
    elif trello_missing:
        sources["trello"] = FailedOutcomeSource(
            t("ui.trello_credentials_incomplete", lang).format(missing=", ".join(trello_missing)))

    return sources


__all__ = [
    "CombinedOutcomeSource",
    "FailedOutcomeSource",
    "configured_outcome_sources_dict",
]
