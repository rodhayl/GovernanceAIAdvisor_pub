"""Diccionarios estables para JSON. Sin i18n, sin HTML, sin texto visible.

Este es el contrato que comparten CLI, UI local, Server, piloto y mirrors. Si dos
superficies enseñan cifras distintas, la diferencia tiene que aparecer aquí.

El dinero se serializa como cadena decimal para no perder precisión al viajar por
JSON. Los adaptadores que hoy exigen ``float`` lo convierten en su presenter, no
en el dominio.
"""
from __future__ import annotations

from decimal import Decimal

from governance_ai.governance.models import (
    SCHEMA_VERSION, BaselineImpact, BaselineImpactSnapshot, BudgetEvaluation, CacheStats, CostSeries, Coverage, Decision,
    Forecast, GovernanceSnapshot, MetricRow, Notification, Scope,
    TicketImpact, TicketImpactSnapshot, UnitUsage,
    UnpricedModel, UsageQuery, Violation,
)


def money(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def scope_dict(scope: Scope) -> dict:
    return scope.as_dict()


def query_dict(query: UsageQuery) -> dict:
    return {
        "start": query.start.isoformat(),
        "end": query.end.isoformat(),
        "dimension": query.dimension.value,
        "timezone": query.timezone_name,
        "measured_days": query.measured_days,
        "scope": scope_dict(query.scope),
    }


def row_dict(row: MetricRow) -> dict:
    return {
        "key": row.key,
        "cost": money(row.cost),
        "traces": row.traces,
        "observations": row.observations,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "cache_creation_tokens": row.cache_creation_tokens,
        "total_tokens": row.total_tokens,
        "context": list(row.context),
    }


def coverage_dict(coverage: Coverage) -> dict:
    return {
        "total_traces": coverage.total_traces,
        "missing": dict(sorted(coverage.missing.items())),
        "unlaunched_traces": coverage.unlaunched_traces,
    }


def cache_dict(cache: CacheStats) -> dict:
    return {
        "input_tokens": cache.input_tokens,
        "cache_read_tokens": cache.cache_read_tokens,
        "cache_creation_tokens": cache.cache_creation_tokens,
        "total_input": cache.total_input,
        "ratio": cache.ratio,
    }


def units_dict(units: UnitUsage) -> dict:
    return {
        "traces": units.traces,
        "observations": units.observations,
        "units": units.units,
        "monthly_limit": units.monthly_limit,
        "window_fraction": units.window_fraction,
    }


def forecast_dict(forecast: Forecast) -> dict:
    return {
        "available": forecast.available,
        "observed_cost": money(forecast.observed_cost),
        "measured_days": forecast.measured_days,
        "days_in_month": forecast.days_in_month,
        "burn_rate": money(forecast.burn_rate),
        "projected_cost": money(forecast.projected_cost),
        "monthly_limit": money(forecast.monthly_limit),
        "limit_fraction": forecast.limit_fraction,
    }


def unpriced_dict(entry: UnpricedModel) -> dict:
    return {"model": entry.model, "observations": entry.observations,
            "tokens": entry.tokens}


def budget_dict(evaluation: BudgetEvaluation) -> dict:
    return {
        "rule_id": evaluation.rule.id,
        "dimension": evaluation.rule.dimension.value,
        "match": evaluation.rule.match,
        "period": evaluation.rule.period.value,
        "currency": evaluation.rule.currency,
        "key": evaluation.key,
        "observed": money(evaluation.observed),
        "limit": money(evaluation.limit),
        "state": evaluation.state.value,
        "percentage": evaluation.percentage,
        "threshold": evaluation.threshold,
        "detail": evaluation.detail,
    }


def violation_dict(violation: Violation) -> dict:
    return {
        "code": violation.code,
        "severity": violation.severity.value,
        "rule_id": violation.rule_id,
        "scope": scope_dict(violation.scope),
        "observed": money(violation.observed),
        "limit": money(violation.limit),
        "percentage": violation.percentage,
        "period": violation.period.value if violation.period else None,
        "detail": violation.detail,
    }


def series_dict(series: CostSeries) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "bucket": series.bucket,
        "points": [{"bucket": label, "cost": money(amount)}
                   for label, amount in series.points],
        "total": money(series.total),
        "degraded": series.degraded,
        "degraded_reason": series.degraded_reason,
    }


def snapshot_dict(snapshot: GovernanceSnapshot) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "query": query_dict(snapshot.query),
        "total_cost": money(snapshot.total_cost),
        "traces": snapshot.traces,
        "observations": snapshot.observations,
        "units": units_dict(snapshot.units),
        "coverage": coverage_dict(snapshot.coverage),
        "cache": cache_dict(snapshot.cache),
        "forecast": forecast_dict(snapshot.forecast),
        "unpriced": [unpriced_dict(entry) for entry in snapshot.unpriced],
        "unapproved_models": list(snapshot.unapproved_models),
        "budgets": [budget_dict(entry) for entry in snapshot.budgets],
        "violations": [violation_dict(entry) for entry in snapshot.violations],
        "rows": [row_dict(row) for row in snapshot.rows],
        "degraded": snapshot.degraded,
        "degraded_reason": snapshot.degraded_reason,
    }


def decision_dict(decision: Decision) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "action": decision.action.value,
        "reason_codes": list(decision.reason_codes),
        "rule_ids": list(decision.rule_ids),
        "effective_model": decision.effective_model,
        "scope": scope_dict(decision.scope),
        "degraded": decision.degraded,
        "violations": [violation_dict(entry) for entry in decision.violations],
        "explain": [dict(entry) for entry in decision.explain()],
    }


def notification_dict(notification: Notification) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "code": notification.code,
        "severity": notification.severity.value,
        "state": notification.state,
        "previous_state": notification.previous_state,
        "rule_id": notification.rule_id,
        "scope": scope_dict(notification.scope),
        "period": notification.period,
        "observed": money(notification.observed),
        "limit": money(notification.limit),
        "detail": notification.detail,
        "dedupe_key": notification.dedupe_key,
    }


def _seconds(value) -> float | None:
    return None if value is None else value.total_seconds()


def ticket_impact_dict(row: TicketImpact) -> dict:
    return {"ticket": row.ticket, "scope": scope_dict(row.scope),
            "provider": row.provider, "issue_type": row.issue_type,
            "estimate": money(row.estimate),
            "current_stage": row.current_stage.value if row.current_stage else None,
            "completed": row.completed, "lead_time_seconds": _seconds(row.lead_time),
            "cycle_time_seconds": _seconds(row.cycle_time),
            "review_time_seconds": _seconds(row.review_time),
            "reopenings": row.reopenings, "linked_defects": row.linked_defects,
            "ai_cost": money(row.ai_cost), "sessions": row.sessions,
            "active_days": row.active_days, "traces": list(row.traces),
            "models": list(row.models),
            "transitions": [{"timestamp": event.timestamp.isoformat(),
                             "from_stage": event.from_stage.value,
                             "to_stage": event.to_stage.value,
                             "source_state": event.source_state}
                            for event in row.transitions],
            "guardrails": list(row.guardrails), "cohort": row.cohort.value,
            "has_outcome": row.has_outcome}


def cohort_impact_summary_dict(summary) -> dict:
    return {"cohort": summary.cohort.value, "tickets": summary.tickets,
            "with_outcome": summary.with_outcome, "completed": summary.completed,
            "completion_rate": summary.completion_rate,
            "ai_cost": money(summary.ai_cost), "sessions": summary.sessions,
            "lead_time_avg_seconds": _seconds(summary.lead_time_avg),
            "cycle_time_avg_seconds": _seconds(summary.cycle_time_avg),
            "review_time_avg_seconds": _seconds(summary.review_time_avg),
            "reopenings": summary.reopenings,
            "linked_defects": summary.linked_defects,
            "guardrail_tickets": summary.guardrail_tickets}


def ticket_impact_snapshot_dict(snapshot: TicketImpactSnapshot) -> dict:
    return {"schema_version": SCHEMA_VERSION,
            "rows": [ticket_impact_dict(row) for row in snapshot.rows],
            "summaries": [cohort_impact_summary_dict(summary)
                          for summary in snapshot.summaries],
            "degraded": snapshot.degraded,
            "usage_degraded": snapshot.usage_degraded,
            "outcomes_degraded": snapshot.outcomes_degraded,
            "degraded_reason": snapshot.degraded_reason}


def portfolio_row_dict(row) -> dict:
    return {"dimension": row.dimension.value, "key": row.key,
            "tickets": row.tickets, "with_outcome": row.with_outcome,
            "outcome_coverage": row.outcome_coverage,
            "completed": row.completed, "completion_rate": row.completion_rate,
            "ai_cost": money(row.ai_cost), "sessions": row.sessions,
            "active_days": row.active_days,
            "lead_time_avg_seconds": _seconds(row.lead_time_avg),
            "cycle_time_avg_seconds": _seconds(row.cycle_time_avg),
            "review_time_avg_seconds": _seconds(row.review_time_avg),
            "reopenings": row.reopenings, "linked_defects": row.linked_defects,
            "guardrail_tickets": row.guardrail_tickets,
            "exposure": {"no_ai": row.no_ai, "low": row.low,
                         "ai_heavy": row.ai_heavy}}


def portfolio_snapshot_dict(snapshot) -> dict:
    return {"schema_version": SCHEMA_VERSION, "dimension": snapshot.dimension.value,
            "rows": [portfolio_row_dict(row) for row in snapshot.rows],
            "tickets": [ticket_impact_dict(row) for row in snapshot.tickets],
            "degraded": snapshot.degraded,
            "usage_degraded": snapshot.usage_degraded,
            "outcomes_degraded": snapshot.outcomes_degraded,
            "degraded_reason": snapshot.degraded_reason}


def metric_distribution_dict(value) -> dict | None:
    if value is None:
        return None
    return {"n": value.n, "mean_hours": money(value.mean_hours),
            "median_hours": money(value.median_hours),
            "standard_deviation_hours": money(value.standard_deviation_hours),
            "minimum_hours": money(value.minimum_hours),
            "maximum_hours": money(value.maximum_hours)}


def baseline_impact_dict(value: BaselineImpact) -> dict:
    return {"kind": value.config.kind.value, "metric": value.config.metric.value,
            "min_sample_size": value.config.min_sample_size,
            "hourly_cost": money(value.config.hourly_cost),
            "state": value.state.value, "sufficient": value.sufficient,
            "team": value.team, "issue_type": value.issue_type,
            "current": metric_distribution_dict(value.current),
            "baseline": metric_distribution_dict(value.baseline),
            "current_total": value.current_total,
            "baseline_total": value.baseline_total,
            "observed_difference_hours": money(value.observed_difference_hours),
            "observed_change_ratio": money(value.observed_change_ratio),
            "observed_hours_saved": money(value.observed_hours_saved),
            "current_ai_cost": money(value.current_ai_cost),
            "estimated_benefit": money(value.estimated_benefit),
            "estimated_net_benefit": money(value.estimated_net_benefit),
            "current_estimate_coverage": list(value.current_estimate_coverage),
            "baseline_estimate_coverage": list(value.baseline_estimate_coverage),
            "warnings": list(value.warnings)}


def baseline_impact_snapshot_dict(snapshot: BaselineImpactSnapshot) -> dict:
    return {"schema_version": SCHEMA_VERSION,
            "comparison": (baseline_impact_dict(snapshot.comparison)
                           if snapshot.comparison else None),
            "current_tickets": [ticket_impact_dict(row)
                                for row in snapshot.current_tickets],
            "baseline_tickets": [ticket_impact_dict(row)
                                 for row in snapshot.baseline_tickets],
            "degraded": snapshot.degraded,
            "usage_degraded": snapshot.usage_degraded,
            "outcomes_degraded": snapshot.outcomes_degraded,
            "degraded_reason": snapshot.degraded_reason,
            "comparison_error": snapshot.comparison_error}


__all__ = [
    "baseline_impact_dict", "baseline_impact_snapshot_dict", "budget_dict", "cache_dict", "coverage_dict", "decision_dict", "forecast_dict",
    "cohort_impact_summary_dict", "money", "notification_dict", "portfolio_row_dict", "portfolio_snapshot_dict", "query_dict", "row_dict", "scope_dict",
    "series_dict", "snapshot_dict", "ticket_impact_dict",
    "ticket_impact_snapshot_dict", "units_dict", "unpriced_dict", "violation_dict",
]
