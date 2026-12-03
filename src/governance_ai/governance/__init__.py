"""Dominio compartido de gobernanza de coste y uso.

API pública deliberadamente pequeña. Agent, CLI, UI local y Server consumen
`GovernanceService`; nadie agrega coste ni resuelve reglas por su cuenta.

El paquete solo depende de la biblioteca estándar: no importa `apps`, `agent`,
`reporting`, `langfuse`, `providers`, HTTP, SQLite, entorno, argparse ni i18n.
`tests/test_governance_architecture.py` falla si esa frontera se rompe.
"""
from governance_ai.governance.analytics import (
    analyze_outcomes, calculate_avg_timedelta, calculate_mapping_coverage,
    calculate_median_timedelta, compute_item_durations, filter_outcomes,
    compare_baseline_impact, join_ticket_impacts, rollup_ticket_impacts, summarize_ticket_impacts,
)
from governance_ai.governance.models import (
    ACTION_STRENGTH, MISSING, SCHEMA_VERSION, Action, AuditEvent,
    BaselineConfig, BaselineImpact, BaselineImpactSnapshot, BaselineKind, BaselineMetric, BudgetEvaluation,
    BudgetRule, BudgetState, CacheStats, CohortImpactSummary, CohortThresholds, Coverage, Decision,
    Dimension, EvidenceState, ExposureCohort, Forecast,
    GovernanceConfiguration, GovernanceSnapshot, LaunchContext, MappingCoverage,
    MetricDistribution, OutcomeFieldCoverage,
    MetricRow, Notification, OutcomeMetrics, OutcomeQuery, Period, PolicyRule,
    PortfolioRow, PortfolioSnapshot, PricingState, Scope, Severity, StageDurations, TicketImpact,
    TicketImpactSnapshot, TransitionEvent,
    UnitUsage, UnpricedModel, UsageQuery, UsageRecord, Violation, WorkItemOutcome,
    WorkItemStage, most_restrictive,
)
from governance_ai.governance.outcome_health import OutcomeHealth, inspect_outcome_source
from governance_ai.governance.ports import (
    AuditSink, Clock, ConfigurationSource, NotificationSink, OutcomeSource,
    OutcomeSourceError, UsageSource, UsageSourceError,
)
from governance_ai.governance.service import (
    GovernanceService, StaticConfiguration, organization_monthly_limit,
)

__all__ = [
    "GovernanceService", "StaticConfiguration", "organization_monthly_limit",
    "ACTION_STRENGTH", "MISSING", "SCHEMA_VERSION", "Action", "AuditEvent",
    "BaselineConfig", "BaselineImpact", "BaselineImpactSnapshot", "BaselineKind", "BaselineMetric",
    "AuditSink", "BudgetEvaluation", "BudgetRule", "BudgetState", "CacheStats",
    "Clock", "CohortImpactSummary", "CohortThresholds", "ConfigurationSource", "Coverage", "Decision", "Dimension",
    "EvidenceState", "ExposureCohort",
    "Forecast", "GovernanceConfiguration", "GovernanceSnapshot", "LaunchContext",
    "MappingCoverage", "MetricDistribution", "OutcomeFieldCoverage", "MetricRow", "Notification", "NotificationSink",
    "OutcomeHealth", "OutcomeMetrics", "OutcomeQuery", "OutcomeSource",
    "OutcomeSourceError",
    "Period", "PolicyRule", "PortfolioRow", "PortfolioSnapshot", "PricingState", "Scope", "Severity",
    "StageDurations", "TicketImpact", "TicketImpactSnapshot", "TransitionEvent",
    "UnitUsage", "UnpricedModel",
    "UsageQuery", "UsageRecord", "UsageSource", "UsageSourceError", "Violation",
    "WorkItemOutcome", "WorkItemStage", "analyze_outcomes",
    "calculate_avg_timedelta", "calculate_mapping_coverage",
    "calculate_median_timedelta", "compute_item_durations", "filter_outcomes",
    "compare_baseline_impact", "inspect_outcome_source", "join_ticket_impacts", "rollup_ticket_impacts", "summarize_ticket_impacts",
    "most_restrictive",
]
