"""Analítica pura: agregación, cobertura, caché, unidades y forecast.

Todas las funciones son deterministas y sin efectos: reciben registros ya
normalizados y devuelven value objects. No hay red, entorno, ficheros ni reloj
implícito; el instante actual siempre entra como argumento.

El grano importa. Las preguntas por ticket, usuario, equipo, proyecto y epic se
responden con registros de traza; las de modelo, tokens, caché y tarifas, con
registros de observación. Sumar ambos granos duplicaría el coste, así que cada
función selecciona el suyo explícitamente.
"""
from __future__ import annotations

import calendar
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from governance_ai.governance.models import (
    ZERO, BaselineConfig, BaselineImpact, CacheStats, CohortImpactSummary, CohortThresholds, Coverage, Dimension, EvidenceState, ExposureCohort,
    Forecast, MappingCoverage, MetricRow, OutcomeMetrics, OutcomeQuery,
    MetricDistribution, PortfolioRow, PricingState, Scope, StageDurations, TicketImpact, UnitUsage, UnpricedModel,
    UsageQuery, UsageRecord, WorkItemOutcome, WorkItemStage,
)

#: Dimensiones cuya autoridad es la traza.
TRACE_DIMENSIONS = (Dimension.TICKET, Dimension.USER, Dimension.TEAM,
                    Dimension.PROJECT, Dimension.EPIC)


def split_grain(records: Iterable[UsageRecord]
                ) -> tuple[list[UsageRecord], list[UsageRecord]]:
    """Separa registros de traza y de observación en una sola pasada."""
    traces: list[UsageRecord] = []
    observations: list[UsageRecord] = []
    for record in records:
        (observations if record.is_observation else traces).append(record)
    return traces, observations


def matches(scope: Scope, filter_scope: Scope) -> bool:
    """Un filtro vacío no filtra; cada campo presente debe coincidir exacto."""
    for dimension in Dimension:
        wanted = filter_scope.value(dimension)
        if wanted is not None and scope.value(dimension) != wanted:
            return False
    return True


def filter_records(records: Iterable[UsageRecord], scope: Scope) -> list[UsageRecord]:
    return [record for record in records if matches(record.scope, scope)]


def _sortable(value: str | None) -> tuple[int, str]:
    """Ordena valores ausentes al final sin comparar ``None`` con ``str``."""
    return (1, "") if value is None else (0, value)


def aggregate(records: Sequence[UsageRecord], dimension: Dimension,
              context: Dimension | None = None) -> tuple[MetricRow, ...]:
    """Filas ordenadas por coste descendente, estables ante empate.

    ``context`` es la columna de acompañamiento: usuarios cuando se agrupa por
    ticket o epic, tickets cuando se agrupa por usuario.
    """
    buckets: "OrderedDict[str | None, dict]" = OrderedDict()
    for record in records:
        key = record.scope.value(dimension)
        row = buckets.get(key)
        if row is None:
            row = buckets[key] = {
                "cost": ZERO, "traces": 0, "observations": 0, "input": 0,
                "output": 0, "cache_read": 0, "cache_creation": 0,
                "context": OrderedDict(),
            }
        row["cost"] += record.cost
        row["traces"] += 0 if record.is_observation else 1
        row["observations"] += record.observations
        row["input"] += record.input_tokens
        row["output"] += record.output_tokens
        row["cache_read"] += record.cache_read_tokens
        row["cache_creation"] += record.cache_creation_tokens
        if context is not None:
            row["context"][record.scope.value(context)] = None

    rows = [MetricRow(
        key=key, cost=row["cost"], traces=row["traces"],
        observations=row["observations"], input_tokens=row["input"],
        output_tokens=row["output"], cache_read_tokens=row["cache_read"],
        cache_creation_tokens=row["cache_creation"],
        context=tuple(sorted(row["context"], key=_sortable)),
    ) for key, row in buckets.items()]
    rows.sort(key=lambda row: row.cost, reverse=True)
    return tuple(rows)


def coverage(traces: Sequence[UsageRecord]) -> Coverage:
    """Atribución ausente por dimensión, medida en trazas."""
    missing: dict[str, int] = {}
    unlaunched = 0
    for record in traces:
        for dimension in TRACE_DIMENSIONS:
            if record.scope.value(dimension) is None:
                missing[dimension.value] = missing.get(dimension.value, 0) + 1
        if not record.launched:
            unlaunched += 1
    return Coverage(total_traces=len(traces), missing=missing,
                    unlaunched_traces=unlaunched)


def cache_stats(observations: Sequence[UsageRecord]) -> CacheStats:
    return CacheStats(
        input_tokens=sum(record.input_tokens for record in observations),
        cache_read_tokens=sum(record.cache_read_tokens for record in observations),
        cache_creation_tokens=sum(
            record.cache_creation_tokens for record in observations),
    )


def unit_usage(traces: Sequence[UsageRecord], monthly_limit: int) -> UnitUsage:
    """Unidades observadas = trazas + observaciones. No es el consumo contractual."""
    return UnitUsage(traces=len(traces),
                     observations=sum(record.observations for record in traces),
                     monthly_limit=max(0, monthly_limit))


def unpriced_models(observations: Sequence[UsageRecord]) -> tuple[UnpricedModel, ...]:
    """Modelos con tokens y coste cero: gasto subestimado, no gasto ahorrado."""
    found: "OrderedDict[str, list[int]]" = OrderedDict()
    for record in observations:
        if record.pricing is not PricingState.UNPRICED or not record.scope.model:
            continue
        entry = found.setdefault(record.scope.model, [0, 0])
        entry[0] += 1
        entry[1] += record.total_tokens
    return tuple(UnpricedModel(model=model, observations=count, tokens=tokens)
                 for model, (count, tokens) in sorted(found.items()))


def unapproved_models(observations: Sequence[UsageRecord],
                      approved: Sequence[str]) -> tuple[str, ...]:
    """Sin lista de aprobados no hay incumplimiento que declarar."""
    if not approved:
        return ()
    allowed = set(approved)
    return tuple(sorted({record.scope.model for record in observations
                         if record.scope.model and record.scope.model not in allowed}))


def month_forecast(observed_cost: Decimal, measured_days: float, now: datetime,
                   monthly_limit: Decimal | None = None,
                   *, available: bool = True) -> Forecast:
    """Proyecta el mes desde la ventana medida, no desde una semana asumida."""
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    if measured_days <= 0 or not available:
        return Forecast(observed_cost=observed_cost, measured_days=max(0.0, measured_days),
                        days_in_month=days_in_month, projected_cost=ZERO,
                        monthly_limit=monthly_limit, available=False)
    rate = observed_cost / Decimal(str(measured_days))
    return Forecast(observed_cost=observed_cost, measured_days=measured_days,
                    days_in_month=days_in_month,
                    projected_cost=rate * days_in_month,
                    monthly_limit=monthly_limit, available=True)


def context_dimension(dimension: Dimension) -> Dimension | None:
    """La columna de acompañamiento histórica: personas o tickets."""
    if dimension is Dimension.USER:
        return Dimension.TICKET
    if dimension in (Dimension.TICKET, Dimension.EPIC, Dimension.TEAM,
                     Dimension.PROJECT):
        return Dimension.USER
    return None


def total_cost(records: Sequence[UsageRecord]) -> Decimal:
    return sum((record.cost for record in records), ZERO)


def zone(name: str) -> tzinfo:
    """Zona organizacional resuelta a partir de su nombre IANA."""
    if not name or name.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


#: Cómo se nombra la cubeta de cada instante. La clave es ordenable como texto
#: para que la serie salga cronológica sin volver a parsear fechas.
BUCKETS = {
    "day": lambda moment: moment.date().isoformat(),
    "week": lambda moment: (moment.date()
                            - timedelta(days=moment.date().weekday())).isoformat(),
    "month": lambda moment: moment.strftime("%Y-%m"),
}


def time_series(records: Sequence[UsageRecord], *, bucket: str = "week",
                timezone_name: str = "UTC") -> tuple[tuple[str, Decimal], ...]:
    """Gasto por cubeta temporal en orden cronológico, respetando el tiempo de observación.

    Solo aparecen las cubetas con gasto observado: rellenar los huecos con cero
    afirmaría que no hubo consumo, cuando lo único que consta es que no se midió.
    """
    key = BUCKETS.get(bucket)
    if key is None:
        raise ValueError(f"cubeta temporal desconocida: {bucket!r}")
    where = zone(timezone_name)
    traces, observations = split_grain(records)
    obs_by_trace = {r.trace_id for r in observations}
    effective_records = [
        *observations,
        *(t for t in traces if t.trace_id not in obs_by_trace),
    ]
    totals: dict[str, Decimal] = {}
    for record in effective_records:
        if record.cost <= ZERO:
            continue
        moment = record.timestamp.astimezone(where)
        label = key(moment)
        totals[label] = totals.get(label, ZERO) + record.cost
    return tuple(sorted(totals.items()))


def analyze(records: Iterable[UsageRecord], query: UsageQuery, *,
            now: datetime, monthly_unit_limit: int = 0,
            monthly_limit: Decimal | None = None,
            approved_models: Sequence[str] = ()) -> dict:
    """Calcula, en una sola pasada, todo lo que un snapshot necesita.

    Devuelve las piezas sueltas para que ``service`` las componga junto con la
    evaluación de presupuestos, que necesita configuración además de datos.
    """
    traces, observations = split_grain(records)
    traces = filter_records(traces, query.scope)
    observations = filter_records(observations, query.scope)

    grain = observations if query.dimension is Dimension.MODEL else traces
    rows = aggregate(grain, query.dimension, context_dimension(query.dimension))
    cost = total_cost(grain)
    return {
        "rows": rows,
        "total_cost": cost,
        "traces": len(traces),
        "observations": sum(record.observations for record in traces),
        "units": unit_usage(traces, monthly_unit_limit),
        "coverage": coverage(traces),
        "cache": cache_stats(observations),
        "unpriced": unpriced_models(observations),
        "unapproved_models": unapproved_models(observations, approved_models),
        "forecast": month_forecast(cost, query.measured_days, now, monthly_limit),
    }


def compute_item_durations(
    item: WorkItemOutcome, until: datetime | None = None
) -> StageDurations:
    """Calcula los tiempos transcurridos en cada etapa canónica para un work item.

    Garantías del contrato:
    * No suma dos veces intervalos (las transiciones son secuenciales disjuntas).
    * No acepta timestamps naive (lanza ValueError).
    * No convierte `unknown` en backlog (las horas en unknown quedan en unknown).
    * Ordena las transiciones cronológicamente sin fallar ante eventos desordenados.
    """
    if item.created_at.tzinfo is None or item.updated_at.tzinfo is None:
        raise ValueError("WorkItemOutcome exige timestamps timezone-aware")
    if item.completed_at is not None and item.completed_at.tzinfo is None:
        raise ValueError("WorkItemOutcome exige completed_at timezone-aware")
    if until is not None and until.tzinfo is None:
        raise ValueError("until exige instante timezone-aware")

    sorted_transitions = sorted(item.transitions, key=lambda t: t.timestamp)
    for t in sorted_transitions:
        if t.timestamp.tzinfo is None:
            raise ValueError("TransitionEvent exige timestamp timezone-aware")

    durations: dict[WorkItemStage, timedelta] = {stage: timedelta(0) for stage in WorkItemStage}

    natural_end = item.completed_at if item.completed_at is not None else item.updated_at
    end_time = min(natural_end, until) if until is not None else natural_end
    if end_time <= item.created_at:
        return StageDurations.zero()

    transitions_until_end = [t for t in sorted_transitions
                             if t.timestamp < end_time]
    current_time = item.created_at
    current_stage = (sorted_transitions[0].from_stage
                     if sorted_transitions else item.current_stage)

    for t in transitions_until_end:
        t_time = t.timestamp
        if t_time > current_time:
            dt = t_time - current_time
            durations[current_stage] += dt
            current_time = t_time
        current_stage = t.to_stage

    if end_time > current_time:
        dt = end_time - current_time
        durations[current_stage] += dt

    return StageDurations.from_mapping(durations)


def calculate_mapping_coverage(outcomes: Iterable[WorkItemOutcome]) -> MappingCoverage:
    """Calcula la cobertura de mapeo de estados canónicos."""
    total_items = 0
    unknown_items = 0
    total_transitions = 0
    unknown_transitions = 0

    for item in outcomes:
        total_items += 1
        has_unknown = item.current_stage is WorkItemStage.UNKNOWN
        for t in item.transitions:
            total_transitions += 1
            if t.from_stage is WorkItemStage.UNKNOWN or t.to_stage is WorkItemStage.UNKNOWN:
                unknown_transitions += 1
                has_unknown = True
        if has_unknown:
            unknown_items += 1

    return MappingCoverage(
        total_items=total_items,
        unknown_items=unknown_items,
        total_transitions=total_transitions,
        unknown_transitions=unknown_transitions,
    )


def calculate_avg_timedelta(durations: Sequence[timedelta]) -> timedelta | None:
    if not durations:
        return None
    total = sum(durations, timedelta(0))
    return total / len(durations)


def calculate_median_timedelta(durations: Sequence[timedelta]) -> timedelta | None:
    if not durations:
        return None
    sorted_d = sorted(durations)
    n = len(sorted_d)
    if n % 2 == 1:
        return sorted_d[n // 2]
    mid1 = sorted_d[n // 2 - 1]
    mid2 = sorted_d[n // 2]
    return (mid1 + mid2) / 2


def filter_outcomes(
    outcomes: Iterable[WorkItemOutcome], query: OutcomeQuery
) -> list[WorkItemOutcome]:
    """Filtra work items por scope, proveedor e intervalo semiabierto ``[start, end)``."""
    result: list[WorkItemOutcome] = []
    for item in outcomes:
        if (query.provider is not None
                and item.provider.casefold() != query.provider.casefold()):
            continue
        if not matches(item.scope, query.scope):
            continue
        # Incluye WIP que ya estaba abierto al comenzar la ventana aunque no haya
        # cambiado dentro de ella. Un filtro por ``updated_at`` lo haría desaparecer
        # y sesgaría cycle time y cobertura hacia el trabajo recién tocado.
        in_window = (item.created_at < query.end and
                     (item.completed_at is None or item.completed_at >= query.start))
        if in_window:
            result.append(item)
    return result


def _outcome_as_of(item: WorkItemOutcome, until: datetime | None = None,
                   *, completion_inclusive: bool = False) -> WorkItemOutcome:
    """Recorta un resultado al instante conocido, sin consultar otra fuente.

    Las fuentes entregan el historial actual aunque la consulta sea una ventana
    histórica. Un baseline no puede usar transiciones posteriores a su final ni
    marcar como completado un ticket que terminó después de ese instante.
    ``completion_inclusive`` conserva el contrato histórico de ``TicketImpact``:
    su snapshot admite el estado observado exactamente en ``until``; la analítica
    de ``OutcomeQuery`` usa el límite estricto de ``[start, end)``.
    """
    if until is None:
        return item
    all_transitions = tuple(sorted(item.transitions, key=lambda event: event.timestamp))
    transitions = tuple(event for event in all_transitions
                        if (event.timestamp <= until if completion_inclusive
                            else event.timestamp < until))
    completion_ok = (item.completed_at is not None and
                     (item.completed_at <= until if completion_inclusive
                      else item.completed_at < until))
    completed_at = item.completed_at if completion_ok else None
    current_stage = item.current_stage
    update_included = (item.updated_at <= until if completion_inclusive
                       else item.updated_at < until)
    if not update_included:
        if transitions:
            current_stage = transitions[-1].to_stage
        elif all_transitions:
            current_stage = all_transitions[0].from_stage
        else:
            current_stage = WorkItemStage.UNKNOWN
    if update_included:
        reopenings = item.total_reopenings
    else:
        reopenings = sum(
            1 for event in transitions
            if event.from_stage is WorkItemStage.DONE
            and event.to_stage in (WorkItemStage.ACTIVE,
                                   WorkItemStage.REVIEW,
                                   WorkItemStage.BACKLOG))
    return replace(item, completed_at=completed_at, current_stage=current_stage,
                   transitions=transitions, reopenings=reopenings)


def analyze_outcomes(
    outcomes: Iterable[WorkItemOutcome],
    query: OutcomeQuery | None = None,
    *,
    degraded: bool = False,
    degraded_reason: str | None = None,
) -> OutcomeMetrics:
    """Calcula analítica pura sobre resultados de work items.

    Si ``degraded`` es True (por fallo en OutcomeSource), no inventa throughput ni
    métricas cero: devuelve ``OutcomeMetrics(degraded=True, degraded_reason=...)`` con
    sus campos cuantitativos en ``None``.
    """
    if degraded:
        return OutcomeMetrics(
            degraded=True,
            degraded_reason=degraded_reason or "fuente de resultados degradada",
        )

    items = list(outcomes)
    if query is not None:
        items = filter_outcomes(items, query)
        items = [_outcome_as_of(item, query.end) for item in items]

    total_items = len(items)

    def completed_at_in_window(item: WorkItemOutcome) -> datetime | None:
        if item.completed_at is None:
            return None
        if query is not None and not query.contains(item.completed_at):
            return None
        return item.completed_at

    completed_list = [item for item in items
                      if completed_at_in_window(item) is not None]
    open_list = [item for item in items
                 if completed_at_in_window(item) is None]

    lead_times: list[timedelta] = []
    cycle_times: list[timedelta] = []
    review_times: list[timedelta] = []
    reopenings_total = 0
    defects_total = 0

    for item in items:
        durations = compute_item_durations(item, until=query.end if query else None)
        reopenings_total += item.total_reopenings
        defects_total += len(item.linked_defects)

        completed_at = completed_at_in_window(item)
        if completed_at is not None and completed_at >= item.created_at:
            lead_times.append(completed_at - item.created_at)

        if durations.active > timedelta(0) or completed_at is not None:
            cycle_times.append(durations.active + durations.review)

        if durations.review > timedelta(0) or completed_at is not None:
            review_times.append(durations.review)

    coverage = calculate_mapping_coverage(items)

    return OutcomeMetrics(
        throughput=len(completed_list),
        completed_items=len(completed_list),
        open_items=len(open_list),
        total_items=total_items,
        lead_time_avg=calculate_avg_timedelta(lead_times),
        lead_time_median=calculate_median_timedelta(lead_times),
        cycle_time_avg=calculate_avg_timedelta(cycle_times),
        cycle_time_median=calculate_median_timedelta(cycle_times),
        review_time_avg=calculate_avg_timedelta(review_times),
        review_time_median=calculate_median_timedelta(review_times),
        reopenings_total=reopenings_total,
        defects_total=defects_total,
        coverage=coverage,
        degraded=False,
        degraded_reason=None,
    )


def join_ticket_impacts(
    records: Iterable[UsageRecord], outcomes: Iterable[WorkItemOutcome], *,
    thresholds: CohortThresholds = CohortThresholds(),
    until: datetime | None = None,
    approved_models: Sequence[str] = (),
) -> tuple[TicketImpact, ...]:
    """Une por ticket sin sumar observaciones ni trazas duplicadas."""
    outcome_by_ticket: dict[str, WorkItemOutcome] = {}
    ticket_labels: dict[str, str] = {}

    def ticket_key(value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("ticket debe ser texto no vacío")
        return value.strip().casefold()

    for item in outcomes:
        key = ticket_key(item.ticket)
        if key in outcome_by_ticket:
            raise ValueError(f"resultado duplicado para ticket {item.ticket}")
        outcome_by_ticket[key] = item
        ticket_labels.setdefault(key, item.ticket)

    trace_by_id: dict[str, UsageRecord] = {}
    observations_by_ticket: dict[str, list[UsageRecord]] = {}
    for record_index, record in enumerate(records):
        ticket = record.scope.ticket
        if not ticket:
            continue
        key = ticket_key(ticket)
        ticket_labels.setdefault(key, ticket)
        if record.is_observation:
            observations_by_ticket.setdefault(key, []).append(record)
            continue
        trace_key = record.trace_id or f"__anonymous__:{record_index}"
        previous = trace_by_id.get(trace_key)
        if previous is not None and previous != record:
            raise ValueError(f"traza duplicada incoherente {record.trace_id}")
        trace_by_id[trace_key] = record

    traces_by_ticket: dict[str, list[UsageRecord]] = {}
    for trace in trace_by_id.values():
        key = ticket_key(trace.scope.ticket)
        ticket_labels.setdefault(key, trace.scope.ticket)
        traces_by_ticket.setdefault(key, []).append(trace)

    rows: list[TicketImpact] = []
    tickets = sorted(set(outcome_by_ticket) | set(traces_by_ticket) |
                     set(observations_by_ticket))
    for ticket_key_value in tickets:
        ticket = ticket_labels[ticket_key_value]
        item = outcome_by_ticket.get(ticket_key_value)
        traces = sorted(traces_by_ticket.get(ticket_key_value, ()),
                        key=lambda r: (r.timestamp, r.trace_id))
        observations = observations_by_ticket.get(ticket_key_value, ())
        cost = sum((trace.cost for trace in traces), ZERO)
        sessions = len(traces)
        if sessions == 0:
            cohort = ExposureCohort.NO_AI
        elif (cost >= thresholds.heavy_min_cost or
              sessions >= thresholds.heavy_min_sessions):
            cohort = ExposureCohort.AI_HEAVY
        else:
            cohort = ExposureCohort.LOW
        effective_item = (_outcome_as_of(
            item, until, completion_inclusive=True) if item else None)
        durations = (compute_item_durations(effective_item, until=until)
                     if effective_item else None)
        completed_at = effective_item.completed_at if effective_item else None
        reopenings = effective_item.total_reopenings if effective_item else None
        evidence = [record.scope for record in (*traces, *observations)]
        outcome_scope = item.scope if item else Scope(ticket=ticket)
        def merged_value(name: str) -> str | None:
            authoritative = getattr(outcome_scope, name)
            if authoritative is not None:
                return authoritative
            values = {getattr(candidate, name) for candidate in evidence
                      if getattr(candidate, name) is not None}
            return next(iter(values)) if len(values) == 1 else None
        scope = Scope(
            organization=merged_value("organization"), team=merged_value("team"),
            project=merged_value("project"), epic=merged_value("epic"),
            ticket=ticket, user=merged_value("user"),
        )
        models = tuple(sorted({record.scope.model for record in observations
                               if record.scope.model}))
        guardrails: list[str] = []
        if item is None:
            guardrails.append("outcome_missing")
        elif effective_item.current_stage is WorkItemStage.UNKNOWN:
            guardrails.append("stage_unmapped")
        if any(record.pricing is PricingState.UNPRICED for record in observations):
            guardrails.append("unpriced_model")
        if approved_models and any(model not in approved_models for model in models):
            guardrails.append("unapproved_model")
        rows.append(TicketImpact(
            ticket=ticket, scope=scope, provider=item.provider if item else None,
            issue_type=item.issue_type if item else None,
            estimate=item.estimate if item else None,
            current_stage=effective_item.current_stage if effective_item else None,
            completed=completed_at is not None if item else None,
            lead_time=((completed_at - item.created_at)
                       if item and completed_at is not None else None),
            cycle_time=((durations.active + durations.review) if durations else None),
            review_time=durations.review if durations else None,
            reopenings=reopenings,
            linked_defects=len(effective_item.linked_defects) if effective_item else None,
            ai_cost=cost, sessions=sessions,
            active_days=len({trace.timestamp.date() for trace in traces}),
            traces=tuple(trace.trace_id for trace in traces if trace.trace_id),
            models=models,
            transitions=effective_item.transitions if effective_item else (),
            guardrails=tuple(guardrails), cohort=cohort,
        ))
    return tuple(rows)


def _aggregate_impact_metrics(
    group: Sequence[TicketImpact], with_outcome: Sequence[TicketImpact]
) -> dict[str, Any]:
    """Calcula el bloque común de tiempos promedio y defectos para grupos de impacto."""
    return {
        "lead_time_avg": calculate_avg_timedelta(
            [row.lead_time for row in with_outcome if row.lead_time is not None]),
        "cycle_time_avg": calculate_avg_timedelta(
            [row.cycle_time for row in with_outcome if row.cycle_time is not None]),
        "review_time_avg": calculate_avg_timedelta(
            [row.review_time for row in with_outcome if row.review_time is not None]),
        "reopenings": sum(row.reopenings or 0 for row in with_outcome),
        "linked_defects": sum(row.linked_defects or 0 for row in with_outcome),
        "guardrail_tickets": sum(bool(row.guardrails) for row in group),
    }


def summarize_ticket_impacts(rows: Sequence[TicketImpact]
                             ) -> tuple[CohortImpactSummary, ...]:
    """Agrega por cohorte y conserva denominadores visibles para comparar muestras."""
    summaries: list[CohortImpactSummary] = []
    for cohort in ExposureCohort:
        group = [row for row in rows if row.cohort is cohort]
        with_outcome = [row for row in group if row.has_outcome]
        summaries.append(CohortImpactSummary(
            cohort=cohort,
            tickets=len(group),
            with_outcome=len(with_outcome),
            completed=sum(row.completed is True for row in with_outcome),
            ai_cost=sum((row.ai_cost for row in group), ZERO),
            sessions=sum(row.sessions for row in group),
            **_aggregate_impact_metrics(group, with_outcome),
        ))
    return tuple(summaries)


def rollup_ticket_impacts(rows: Sequence[TicketImpact], dimension: Dimension
                          ) -> tuple[PortfolioRow, ...]:
    """Agrega tickets directamente, sin promediar promedios ni ocultar huérfanos."""
    if dimension not in (Dimension.EPIC, Dimension.TEAM, Dimension.PROJECT):
        raise ValueError("portfolio admite epic, team o project")
    groups: dict[str | None, list[TicketImpact]] = {}
    for row in rows:
        groups.setdefault(row.scope.value(dimension), []).append(row)
    result = []
    for key in sorted(groups, key=lambda value: (value is None, value or "")):
        group = groups[key]
        with_outcome = [row for row in group if row.has_outcome]
        result.append(PortfolioRow(
            dimension=dimension, key=key, tickets=len(group),
            with_outcome=len(with_outcome),
            completed=sum(row.completed is True for row in with_outcome),
            ai_cost=sum((row.ai_cost for row in group), ZERO),
            sessions=sum(row.sessions for row in group),
            active_days=sum(row.active_days for row in group),
            **_aggregate_impact_metrics(group, with_outcome),
            no_ai=sum(row.cohort is ExposureCohort.NO_AI for row in group),
            low=sum(row.cohort is ExposureCohort.LOW for row in group),
            ai_heavy=sum(row.cohort is ExposureCohort.AI_HEAVY for row in group),
        ))
    return tuple(result)


def _duration_hours(value: timedelta) -> Decimal:
    microseconds = ((value.days * 86400 + value.seconds) * 1_000_000
                    + value.microseconds)
    return Decimal(microseconds) / Decimal("3600000000")


def _distribution(values: Sequence[timedelta]) -> MetricDistribution | None:
    if not values:
        return None
    hours = sorted(_duration_hours(value) for value in values)
    if any(value < ZERO or not value.is_finite() for value in hours):
        raise ValueError("la métrica contiene duraciones inválidas")
    n = len(hours)
    mean = sum(hours, ZERO) / Decimal(n)
    middle = n // 2
    median = (hours[middle] if n % 2
              else (hours[middle - 1] + hours[middle]) / Decimal(2))
    deviation = None
    if n >= 2:
        variance = sum(((value - mean) ** 2 for value in hours), ZERO) / Decimal(n)
        deviation = variance.sqrt()
    return MetricDistribution(n=n, mean_hours=mean, median_hours=median,
        standard_deviation_hours=deviation, minimum_hours=hours[0],
        maximum_hours=hours[-1])


def _sample_identity(rows: Sequence[TicketImpact], attribute: str) -> tuple[str | None, bool]:
    values = {getattr(row.scope, attribute) if attribute == "team"
              else row.issue_type for row in rows}
    present = {value for value in values if value is not None}
    if len(present) > 1:
        raise ValueError(f"muestra mezcla {attribute}")
    return (next(iter(present)) if present else None, None in values)


def compare_baseline_impact(
    current_rows: Sequence[TicketImpact], baseline_rows: Sequence[TicketImpact], *,
    config: BaselineConfig = BaselineConfig(),
) -> BaselineImpact:
    """Compara tickets directamente; describe asociación, nunca efecto causal."""
    current_rows, baseline_rows = tuple(current_rows), tuple(baseline_rows)
    current_team, current_team_missing = _sample_identity(current_rows, "team")
    baseline_team, baseline_team_missing = _sample_identity(baseline_rows, "team")
    current_type, current_type_missing = _sample_identity(current_rows, "issue_type")
    baseline_type, baseline_type_missing = _sample_identity(baseline_rows, "issue_type")
    field = config.metric.value
    current_values = [getattr(row, field) for row in current_rows
                      if getattr(row, field) is not None]
    baseline_values = [getattr(row, field) for row in baseline_rows
                       if getattr(row, field) is not None]
    current = _distribution(current_values)
    baseline = _distribution(baseline_values)
    warnings = ["observational_not_causal"]
    if current_team_missing or baseline_team_missing or not current_team or not baseline_team:
        warnings.append("team_missing")
    elif current_team != baseline_team:
        warnings.append("team_mismatch")
    if current_type_missing or baseline_type_missing or not current_type or not baseline_type:
        warnings.append("issue_type_missing")
    elif current_type != baseline_type:
        warnings.append("issue_type_mismatch")
    if len(current_values) < len(current_rows):
        warnings.append("current_metric_missing")
    if len(baseline_values) < len(baseline_rows):
        warnings.append("baseline_metric_missing")
    if current is None or current.n < config.min_sample_size:
        warnings.append("current_sample_small")
    if baseline is None or baseline.n < config.min_sample_size:
        warnings.append("baseline_sample_small")
    if ((current and current.standard_deviation_hours is None)
            or (baseline and baseline.standard_deviation_hours is None)):
        warnings.append("dispersion_unavailable")
    estimates_current = sum(row.estimate is not None for row in current_rows)
    estimates_baseline = sum(row.estimate is not None for row in baseline_rows)
    if estimates_current < len(current_rows) or estimates_baseline < len(baseline_rows):
        warnings.append("estimate_partial")
    if config.hourly_cost is None:
        warnings.append("hourly_cost_missing")
    blocking = {"team_missing", "team_mismatch", "issue_type_missing",
                "issue_type_mismatch", "current_sample_small",
                "baseline_sample_small", "dispersion_unavailable",
                "current_metric_missing", "baseline_metric_missing"}
    state = (EvidenceState.INSUFFICIENT if blocking.intersection(warnings)
             else EvidenceState.SUFFICIENT)
    difference = ratio = hours_saved = benefit = net = None
    current_ai_cost = sum((row.ai_cost for row in current_rows), ZERO)
    if state is EvidenceState.SUFFICIENT and current and baseline:
        difference = current.mean_hours - baseline.mean_hours
        if baseline.mean_hours == ZERO:
            warnings.append("baseline_zero")
        else:
            ratio = difference / baseline.mean_hours
        hours_saved = -difference * Decimal(current.n)
        if config.hourly_cost is not None:
            benefit = hours_saved * config.hourly_cost
            net = benefit - current_ai_cost
    return BaselineImpact(
        config=config, state=state,
        team=current_team if current_team == baseline_team else None,
        issue_type=current_type if current_type == baseline_type else None,
        current=current, baseline=baseline, current_total=len(current_rows),
        baseline_total=len(baseline_rows),
        observed_difference_hours=difference, observed_change_ratio=ratio,
        observed_hours_saved=hours_saved, current_ai_cost=current_ai_cost,
        estimated_benefit=benefit, estimated_net_benefit=net,
        current_estimate_coverage=(estimates_current, len(current_rows)),
        baseline_estimate_coverage=(estimates_baseline, len(baseline_rows)),
        warnings=tuple(dict.fromkeys(warnings)))


__all__ = [
    "BUCKETS", "TRACE_DIMENSIONS", "aggregate", "analyze", "analyze_outcomes",
    "cache_stats", "calculate_avg_timedelta", "calculate_mapping_coverage",
    "calculate_median_timedelta", "compute_item_durations", "context_dimension",
    "coverage", "filter_outcomes", "filter_records", "join_ticket_impacts", "matches", "month_forecast",
    "split_grain", "time_series", "total_cost", "unapproved_models", "unit_usage",
    "unpriced_models", "summarize_ticket_impacts", "rollup_ticket_impacts",
    "compare_baseline_impact",
]
