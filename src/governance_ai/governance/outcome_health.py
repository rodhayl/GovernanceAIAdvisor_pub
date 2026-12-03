"""Read-only health summary for Jira/Trello outcome sources."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .analytics import analyze_outcomes, filter_outcomes
from .models import MappingCoverage, OutcomeFieldCoverage, OutcomeQuery
from .ports import OutcomeSource, OutcomeSourceError


@dataclass(frozen=True, slots=True)
class OutcomeHealth:
    provider: str
    configured: bool = True
    reachable: bool = True
    total_items: int | None = None
    completed_items: int | None = None
    freshness: datetime | None = None
    coverage: MappingCoverage = MappingCoverage()
    field_coverage: OutcomeFieldCoverage = OutcomeFieldCoverage()
    error: str | None = None

    @property
    def degraded(self) -> bool:
        return not self.configured or not self.reachable


def inspect_outcome_source(
    provider: str, source: OutcomeSource, query: OutcomeQuery
) -> OutcomeHealth:
    """Read a bounded source and distinguish empty data from a failed read."""
    configured = not bool(getattr(source, "configuration_error", False))
    if not configured:
        return OutcomeHealth(
            provider=provider, configured=False, reachable=False,
            error=str(getattr(source, "error",
                              "configuración de resultados inválida")),
        )
    try:
        items = tuple(filter_outcomes(source.outcomes(query), query))
    except OutcomeSourceError as exc:
        return OutcomeHealth(provider=provider, configured=configured,
                             reachable=False, error=str(exc))
    metrics = analyze_outcomes(items, query)
    freshness = max((item.updated_at for item in items), default=None)
    optional_fields = {
        "issue_type": lambda item: item.issue_type is not None,
        "priority": lambda item: item.priority is not None,
        "estimate": lambda item: item.estimate is not None,
        "sprint": lambda item: item.sprint is not None,
        "parent": lambda item: item.parent_ticket is not None or item.scope.epic is not None,
        "due_date": lambda item: item.due_date is not None,
        "labels": lambda item: bool(item.labels),
        "checklists": lambda item: item.checklist_total is not None,
    }
    populated = tuple(
        (name, sum(1 for item in items if predicate(item)))
        for name, predicate in optional_fields.items()
    )
    return OutcomeHealth(
        provider=provider, configured=configured,
        total_items=metrics.total_items,
        completed_items=metrics.completed_items,
        freshness=freshness,
        coverage=metrics.coverage,
        field_coverage=OutcomeFieldCoverage(len(items), populated),
    )


__all__ = ["OutcomeHealth", "inspect_outcome_source"]
