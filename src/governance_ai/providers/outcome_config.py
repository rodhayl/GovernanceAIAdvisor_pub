"""Pure configuration contract for Jira/Trello delivery outcomes."""
from __future__ import annotations

from dataclasses import dataclass
import tomllib

from governance_ai.core.i18n import t_default

from governance_ai.governance.models import WorkItemStage


def normalize_stage_name(raw: str | None) -> str:
    """Normaliza un nombre de estado o lista a minúsculas limpiando espacios."""
    return str(raw).strip().casefold() if raw else ""


def stage_mapping(defaults: dict[str, WorkItemStage], overrides: object,
                  label: str) -> dict[str, WorkItemStage]:
    """Combina defaults y overrides de los adaptadores sin normalizar etapas inválidas."""
    result = dict(defaults)
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError(f"{label} debe ser una tabla")
    seen: set[str] = set()
    for name, stage in (overrides or {}).items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{label} contiene un nombre inválido")
        normalized_name = name.strip().casefold()
        if normalized_name in seen:
            raise ValueError(f"{label} contiene nombres duplicados")
        seen.add(normalized_name)
        if isinstance(stage, WorkItemStage):
            value = stage
        elif isinstance(stage, str):
            value = WorkItemStage(stage)
        else:
            raise ValueError(f"{label} contiene una etapa inválida")
        result[normalized_name] = value
    return result


def _stage_pairs(section: object, label: str) -> tuple[tuple[str, WorkItemStage], ...]:
    if section is None:
        return ()
    if not isinstance(section, dict):
        raise ValueError(f"{label} debe ser una tabla TOML")
    pairs = []
    seen: set[str] = set()
    for source, target in section.items():
        if not isinstance(source, str) or not source.strip():
            raise ValueError(f"{label} contiene un nombre vacío")
        source_name = source.strip()
        source_key = source_name.casefold()
        if source_key in seen:
            raise ValueError(f"{label} contiene nombres duplicados")
        seen.add(source_key)
        try:
            stage = WorkItemStage(str(target).strip().lower())
        except ValueError as exc:
            raise ValueError(f"{label}.{source} usa etapa inválida") from exc
        pairs.append((source_name, stage))
    return tuple(sorted(pairs, key=lambda pair: pair[0].lower()))


def parse_inline_stage_mapping(raw: str) -> dict[str, WorkItemStage]:
    """Parse ``source=stage`` pairs used by the local read-only preview."""
    if not isinstance(raw, str):
        raise ValueError("el mapeo inline debe ser texto")
    if not raw.strip():
        return {}
    result: dict[str, WorkItemStage] = {}
    seen: set[str] = set()
    for pair in raw.split(","):
        source, sep, target = pair.partition("=")
        if not sep or not source.strip():
            raise ValueError("cada mapeo debe usar nombre=etapa")
        source_name = source.strip()
        source_key = source_name.casefold()
        if source_key in seen:
            raise ValueError("el mapeo inline contiene nombres duplicados")
        seen.add(source_key)
        try:
            result[source_name] = WorkItemStage(target.strip().lower())
        except ValueError as exc:
            raise ValueError(f"etapa inválida para {source_name}") from exc
    return result


@dataclass(frozen=True, slots=True)
class OutcomeConfiguration:
    jira_status: tuple[tuple[str, WorkItemStage], ...] = ()
    jira_sprint_field: str = "customfield_10020"
    jira_epic_field: str = "customfield_10014"
    jira_estimate_field: str = ""
    trello_lists: tuple[tuple[str, WorkItemStage], ...] = ()
    trello_epic_label_prefix: str = ""
    trello_estimate_custom_field: str = ""
    timeout_seconds: float = 8.0
    page_size: int = 100
    max_pages: int = 10
    max_retries: int = 2
    retry_base_delay: float = 0.25
    retry_max_delay: float = 2.0

    @property
    def transport_options(self) -> dict[str, int | float]:
        return {"timeout": self.timeout_seconds, "max_pages": self.max_pages, "page_size": self.page_size,
                "max_retries": self.max_retries, "retry_base_delay": self.retry_base_delay,
                "retry_max_delay": self.retry_max_delay}

    @property
    def jira_status_map(self) -> dict[str, WorkItemStage]:
        return dict(self.jira_status)

    @property
    def trello_list_map(self) -> dict[str, WorkItemStage]:
        return dict(self.trello_lists)


def _reject_unknown_keys(section: object, allowed: set[str], label: str) -> None:
    if not isinstance(section, dict):
        return
    unknown = sorted(set(section) - allowed)
    if unknown:
        raise ValueError(f"{label} contiene claves desconocidas: {', '.join(unknown)}")


def parse_outcome_config(raw: str) -> OutcomeConfiguration:
    if not isinstance(raw, str):
        raise ValueError("outcomes.toml debe ser texto")
    if not raw.strip():
        return OutcomeConfiguration()
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"outcomes.toml inválido: {exc}") from exc
    _reject_unknown_keys(data, {"jira", "trello", "transport"}, "raíz")
    transport = data.get("transport", {})
    if not isinstance(transport, dict):
        raise ValueError(t_default("outcomes.invalid_transport"))
    _reject_unknown_keys(transport, {"timeout_seconds", "page_size", "max_pages", "max_retries",
                                     "retry_base_delay", "retry_max_delay"}, "transport")
    defaults = OutcomeConfiguration()
    timeout = transport.get("timeout_seconds", defaults.timeout_seconds)
    page_size = transport.get("page_size", defaults.page_size)
    pages = transport.get("max_pages", defaults.max_pages)
    retries = transport.get("max_retries", defaults.max_retries)
    base_delay = transport.get("retry_base_delay", defaults.retry_base_delay)
    max_delay = transport.get("retry_max_delay", defaults.retry_max_delay)
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not 0.1 <= timeout <= 120
            or not isinstance(pages, int) or isinstance(pages, bool)
            or not 1 <= pages <= 1000
            or not isinstance(page_size, int) or isinstance(page_size, bool)
            or not 1 <= page_size <= 100
            or not isinstance(retries, int) or isinstance(retries, bool) or not 0 <= retries <= 10
            or any(isinstance(value, bool) or not isinstance(value, (int, float))
                   or not 0 <= value <= 120 for value in (base_delay, max_delay))):
        raise ValueError(t_default("outcomes.invalid_transport"))
    jira = data.get("jira", {})
    trello = data.get("trello", {})
    if not isinstance(jira, dict) or not isinstance(trello, dict):
        raise ValueError("jira y trello deben ser tablas TOML")
    _reject_unknown_keys(jira, {"status", "fields"}, "jira")
    _reject_unknown_keys(trello, {"lists", "fields"}, "trello")
    jira_fields = jira.get("fields", {})
    trello_fields = trello.get("fields", {})
    if not isinstance(jira_fields, dict) or not isinstance(trello_fields, dict):
        raise ValueError("jira.fields y trello.fields deben ser tablas TOML")
    _reject_unknown_keys(jira_fields, {"sprint", "epic", "estimate"}, "jira.fields")
    _reject_unknown_keys(
        trello_fields, {"epic_label_prefix", "estimate_custom_field"}, "trello.fields")

    def field(section: dict, key: str, default: str = "") -> str:
        value = section.get(key, default)
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ValueError(f"{key} debe ser texto de una línea")
        return value.strip()

    return OutcomeConfiguration(
        timeout_seconds=float(timeout), max_pages=pages, page_size=page_size,
        max_retries=retries, retry_base_delay=float(base_delay), retry_max_delay=float(max_delay),
        jira_status=_stage_pairs(jira.get("status"), "jira.status"),
        jira_sprint_field=field(jira_fields, "sprint", "customfield_10020"),
        jira_epic_field=field(jira_fields, "epic", "customfield_10014"),
        jira_estimate_field=field(jira_fields, "estimate"),
        trello_lists=_stage_pairs(trello.get("lists"), "trello.lists"),
        trello_epic_label_prefix=field(trello_fields, "epic_label_prefix"),
        trello_estimate_custom_field=field(trello_fields, "estimate_custom_field"),
    )


__all__ = [
    "OutcomeConfiguration",
    "normalize_stage_name",
    "stage_mapping",
    "parse_inline_stage_mapping",
    "parse_outcome_config",
]
