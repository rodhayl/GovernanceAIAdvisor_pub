"""Casos de uso de gobernanza. Coordina puertos y dominio; no hace IO por su cuenta.

Es la única API que Agent, CLI, UI local y Server deben conocer. Todo lo que
entra son puertos (`UsageSource`, `ConfigurationSource`, `Clock`, sinks) y todo
lo que sale son value objects inmutables.

Un fallo del backend no se convierte nunca en cero ni en `allow`: produce un
snapshot ``degraded`` y, en enforcement, la acción configurada en
``backend_failure``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Sequence

from governance_ai.governance import alerts as alert_engine
from governance_ai.governance import analytics
from governance_ai.governance import budgets as budget_engine
from governance_ai.governance import policies as policy_engine
from governance_ai.governance.models import (
    Action, AuditEvent, BaselineConfig, BaselineImpactSnapshot, BaselineKind, BudgetReport, BudgetRule, CostSeries, Decision, Dimension,
    GovernanceConfiguration, GovernanceSnapshot, LaunchContext, Notification,
    CohortThresholds, ExposureCohort, OutcomeQuery, Period, PortfolioSnapshot, Scope, TicketImpactSnapshot, UsageQuery,
    require_positive_int,
)
from governance_ai.governance.ports import (
    AuditSink, Clock, ConfigurationSource, NotificationSink, OutcomeSource,
    OutcomeSourceError, UsageSource, UsageSourceError,
)


class StaticConfiguration:
    """`ConfigurationSource` para una configuración ya construida en memoria."""

    def __init__(self, configuration: GovernanceConfiguration) -> None:
        self._configuration = configuration

    def load(self) -> GovernanceConfiguration:
        return self._configuration


def organization_monthly_limit(configuration: GovernanceConfiguration) -> Decimal | None:
    """El techo mensual de la organización, si está declarado y habilitado."""
    rules = budget_engine.winning(tuple(
        rule for rule in configuration.budgets
        if rule.enabled and not rule.invalid_reason
        and rule.dimension is Dimension.ORGANIZATION
        and rule.period is Period.MONTHLY))
    return rules[0].limit if rules else None


class GovernanceService:
    def __init__(self, source: UsageSource, configuration: ConfigurationSource,
                 clock: Clock, audit_sink: AuditSink | None = None,
                 notification_sink: NotificationSink | None = None,
                 outcome_source: OutcomeSource | None = None) -> None:
        self._source = source
        self._configuration = configuration
        self._clock = clock
        self._audit_sink = audit_sink
        self._notification_sink = notification_sink
        self._outcome_source = outcome_source

    @property
    def configuration(self) -> GovernanceConfiguration:
        return self._configuration.load()

    @staticmethod
    def _zoned(query: UsageQuery,
               configuration: GovernanceConfiguration) -> UsageQuery:
        """La zona de la consulta la decide la configuración, no quien pregunta.

        Así ninguna superficie puede quedarse con la zona por defecto por olvido:
        la CLI, el panel y el Server construyen la ventana y el dominio le pone
        el calendario de la organización antes de evaluar nada.
        """
        if query.timezone_name == configuration.timezone_name:
            return query
        return replace(query, timezone_name=configuration.timezone_name)

    @staticmethod
    def _records_for_query(records: Sequence, query: UsageQuery) -> list:
        """Defiende el contrato aunque una fuente devuelva datos demasiado amplios.

        El puerto pide registros del intervalo y el servicio es la última
        frontera común para snapshot, presupuestos, series y enforcement. No se
        puede permitir que una implementación defectuosa convierta datos fuera
        de ventana o de scope en gasto visible. La selección de grano queda en
        el adaptador: una fuente puede devolver ambos granos y el análisis ya
        evita duplicarlos según la dimensión consultada.
        """
        return [record for record in records
                if query.contains(record.timestamp)
                and analytics.matches(record.scope, query.scope)]

    def _records_for_scope(self, records: list, scope: Scope) -> list:
        return [record for record in records
                if analytics.matches(record.scope, scope)]

    def _budget_read_plan(self, query: UsageQuery, rules: Sequence[BudgetRule],
                          now: datetime, tz_name: str) -> tuple[datetime, datetime, bool]:
        """Calcula la unión temporal y la necesidad de observaciones de las reglas aplicables."""
        read_start = query.start
        read_end = query.end
        needs_obs = query.include_observations
        for rule in rules:
            if not rule.enabled or rule.invalid_reason:
                continue
            if rule.dimension is Dimension.MODEL:
                needs_obs = True
            w_start, w_end = budget_engine.period_window(
                rule.period, now, (query.start, query.end), tz_name)
            if w_start < read_start:
                read_start = w_start
            if w_end > read_end:
                read_end = w_end
        read_end = min(read_end, query.end)
        return read_start, read_end, needs_obs

    def snapshot(self, query: UsageQuery) -> GovernanceSnapshot:
        configuration = self._configuration.load()
        query = self._zoned(query, configuration)
        now = self._clock.now()
        tz_name = configuration.timezone_name
        applicable_rules = budget_engine.applicable(configuration.budgets, query.scope)
        read_start, read_end, needs_obs = self._budget_read_plan(
            query, applicable_rules, now, tz_name)
        read_query = replace(query, start=read_start, end=read_end,
                             include_observations=needs_obs)
        try:
            records = list(self._source.records(read_query))
        except UsageSourceError as exc:
            return self._degraded_snapshot(query, configuration, now, str(exc))
        scope_records = self._records_for_scope(records, query.scope)
        display_records = [r for r in scope_records if query.contains(r.timestamp)]
        return self._snapshot_of(display_records, query, configuration, now,
                                 all_records=scope_records,
                                 read_window=(read_start, read_end))

    def _degraded_snapshot(self, query: UsageQuery,
                           configuration: GovernanceConfiguration, now,
                           reason: str) -> GovernanceSnapshot:
        # Sin datos no hay veredicto: se dice, no se rellena con ceros.
        evaluations = budget_engine.evaluate(
            (), configuration, query.scope, now=now,
            window=(query.start, query.end), degraded=True)
        return GovernanceSnapshot(
            query=query, degraded=True, degraded_reason=reason,
            budgets=evaluations,
            violations=budget_engine.violations(evaluations),
            forecast=analytics.month_forecast(
                Decimal(0), query.measured_days, now,
                organization_monthly_limit(configuration), available=False),
        )

    def _snapshot_of(self, records: list, query: UsageQuery,
                     configuration: GovernanceConfiguration,
                     now, all_records: list | None = None,
                     read_window: tuple[datetime, datetime] | None = None) -> GovernanceSnapshot:
        analysis = analytics.analyze(
            records, query, now=now,
            monthly_unit_limit=configuration.monthly_unit_limit,
            monthly_limit=organization_monthly_limit(configuration),
            approved_models=configuration.approved_models,
        )
        eval_records = all_records if all_records is not None else records
        evaluations = budget_engine.evaluate(
            eval_records, configuration, query.scope, now=now,
            window=(query.start, query.end),
            read_window=read_window)
        return GovernanceSnapshot(
            budgets=evaluations,
            violations=budget_engine.violations(evaluations),
            query=query,
            rows=analysis["rows"],
            total_cost=analysis["total_cost"],
            traces=analysis["traces"],
            observations=analysis["observations"],
            units=analysis["units"],
            coverage=analysis["coverage"],
            cache=analysis["cache"],
            forecast=analysis["forecast"],
            unpriced=analysis["unpriced"],
            unapproved_models=analysis["unapproved_models"],
        )

    def budget_report(self, query: UsageQuery, keys: Sequence[str] | None = None,
                      *, dimension: Dimension = Dimension.TICKET,
                      missing_label: str | None = None) -> BudgetReport:
        """Evalúa una dimensión sobre varias claves con **una sola** lectura.

        ``missing_label`` nombra el cubo sin atribución antes de casar patrones:
        un presupuesto histórico `"*"` sí vigilaba ese gasto y quitárselo al
        migrar dejaría dinero fuera de control.
        ``keys=None`` significa «todas las claves con gasto observado».
        """
        configuration = self._configuration.load()
        query = self._zoned(query, configuration)
        now = self._clock.now()
        tz_name = configuration.timezone_name
        candidate_rules = [r for r in configuration.budgets
                           if r.dimension is dimension or r.dimension is Dimension.ORGANIZATION]
        read_start, read_end, needs_obs = self._budget_read_plan(
            query, candidate_rules, now, tz_name)
        read_query = replace(query, start=read_start, end=read_end,
                             include_observations=needs_obs)
        try:
            records = list(self._source.records(read_query))
        except UsageSourceError as exc:
            return BudgetReport(warnings=configuration.warnings,
                                errors=configuration.errors,
                                degraded=True, degraded_reason=str(exc))
        scope_records = self._records_for_scope(records, query.scope)
        return self._report_of(scope_records, query, configuration, now, keys,
                               dimension=dimension, missing_label=missing_label,
                               read_window=(read_start, read_end))

    def _report_of(self, records: list, query: UsageQuery,
                   configuration: GovernanceConfiguration, now,
                   keys: Sequence[str] | None = None, *,
                   dimension: Dimension = Dimension.TICKET,
                   missing_label: str | None = None,
                   read_window: tuple[datetime, datetime] | None = None) -> BudgetReport:
        window = (query.start, query.end)
        if missing_label is not None:
            records = [
                record if record.scope.value(dimension) is not None
                else replace(record, scope=record.scope.with_dimension(
                    dimension, missing_label))
                for record in records]

        if keys is None:
            if dimension is Dimension.MODEL:
                keys = sorted({record.scope.value(dimension) for record in records
                               if record.is_observation
                               and record.scope.value(dimension)})
            else:
                keys = sorted({record.scope.value(dimension) for record in records
                               if record.scope.value(dimension)})

        evaluations: list = []
        unbudgeted: list[tuple[str, Decimal]] = []
        probe = BudgetRule(id="__probe__", dimension=dimension, limit=Decimal(0),
                           period=Period.RANGE, match="*")
        for key in keys:
            scope = Scope().with_dimension(dimension, key)
            found = [item for item in budget_engine.evaluate(
                records, configuration, scope, now=now, window=window,
                read_window=read_window)
                if item.rule.dimension is dimension]
            if found:
                evaluations.extend(found)
            else:
                unbudgeted.append(
                    (key, budget_engine.observed_cost(records, probe, scope, window)))

        return BudgetReport(
            evaluations=tuple(evaluations), unbudgeted=tuple(unbudgeted),
            violations=budget_engine.violations(evaluations),
            warnings=configuration.warnings, errors=configuration.errors)

    def snapshot_with_budgets(self, query: UsageQuery, *,
                              dimension: Dimension = Dimension.TICKET,
                              missing_label: str | None = None
                              ) -> tuple[GovernanceSnapshot, BudgetReport]:
        """Snapshot e informe de presupuestos derivados de **una sola** lectura.

        Quien escribe un espejo necesita las dos cosas a la vez: el coste que va
        en el comentario y el estado del presupuesto que lo acompaña. Pedirlas
        por separado son dos lecturas de la misma ventana, y una traza que
        aparezca entre ambas deja el comentario diciendo un coste que no
        justifica su propio estado. Aquí se lee una vez y ambos resultados salen
        del mismo conjunto inmutable de registros.
        """
        configuration = self._configuration.load()
        query = self._zoned(query, configuration)
        now = self._clock.now()
        tz_name = configuration.timezone_name
        applicable_rules = [r for r in configuration.budgets
                            if r.dimension is dimension or r.dimension is Dimension.ORGANIZATION
                            or budget_engine.rule_matches(r, query.scope.value(r.dimension))]
        read_start, read_end, needs_obs = self._budget_read_plan(
            query, applicable_rules, now, tz_name)
        read_query = replace(query, start=read_start, end=read_end,
                             include_observations=needs_obs)
        try:
            records = list(self._source.records(read_query))
        except UsageSourceError as exc:
            return (self._degraded_snapshot(query, configuration, now, str(exc)),
                    BudgetReport(warnings=configuration.warnings,
                                 errors=configuration.errors,
                                 degraded=True, degraded_reason=str(exc)))
        scope_records = self._records_for_scope(records, query.scope)
        display_records = [r for r in scope_records if query.contains(r.timestamp)]
        return (self._snapshot_of(display_records, query, configuration, now,
                                 all_records=scope_records,
                                 read_window=(read_start, read_end)),
                self._report_of(scope_records, query, configuration, now,
                                dimension=dimension, missing_label=missing_label,
                                read_window=(read_start, read_end)))

    def series(self, query: UsageQuery, *, bucket: str = "week") -> CostSeries:
        """Serie temporal de gasto para gráficas y tendencias.

        Comparte lectura, scope y recorte de acceso con el resto de vistas: una
        gráfica que sumara por su cuenta acabaría contando distinto que la tabla
        que tiene al lado.
        """
        configuration = self._configuration.load()
        query = self._zoned(query, configuration)
        read_query = replace(query, include_observations=True)
        try:
            records = list(self._source.records(read_query))
        except UsageSourceError as exc:
            return CostSeries(bucket=bucket, degraded=True, degraded_reason=str(exc))
        records = self._records_for_query(records, query)
        return CostSeries(bucket=bucket,
                          points=analytics.time_series(
                              records, bucket=bucket,
                              timezone_name=configuration.timezone_name))

    def ticket_impacts(self, query: UsageQuery, *,
                       thresholds: CohortThresholds = CohortThresholds()
                       ) -> TicketImpactSnapshot:
        """Une coste/exposición con resultados usando una lectura por fuente."""
        configuration = self._configuration.load()
        query = self._zoned(query, configuration)
        if self._outcome_source is None:
            return TicketImpactSnapshot(outcomes_degraded=True,
                                        degraded_reason="fuente de resultados no configurada")
        configuration_error = bool(getattr(
            self._outcome_source, "configuration_error", False))
        if configuration_error:
            # Una configuración inválida es una precondición fallida, no una
            # lectura degradada. Cortar aquí evita consultar Langfuse y evita
            # que una fuente sana de uso oculte el error de Jira/Trello.
            return TicketImpactSnapshot(
                outcomes_degraded=True,
                degraded_reason=str(getattr(
                    self._outcome_source, "error",
                    "configuración de resultados inválida")),
            )
        try:
            records = list(self._source.records(query))
        except UsageSourceError as exc:
            return TicketImpactSnapshot(usage_degraded=True, degraded_reason=str(exc))
        records = self._records_for_query(records, query)
        try:
            outcomes = list(self._outcome_source.outcomes(
                OutcomeQuery(query.start, query.end, scope=query.scope)))
        except OutcomeSourceError as exc:
            return TicketImpactSnapshot(outcomes_degraded=True,
                                        degraded_reason=str(exc))
        outcomes = analytics.filter_outcomes(
            outcomes, OutcomeQuery(query.start, query.end, scope=query.scope))
        try:
            rows = analytics.join_ticket_impacts(
                records, outcomes, thresholds=thresholds, until=query.end,
                approved_models=configuration.approved_models)
        except ValueError as exc:
            return TicketImpactSnapshot(usage_degraded=True, outcomes_degraded=True,
                                        degraded_reason=str(exc))
        return TicketImpactSnapshot(
            rows=rows, summaries=analytics.summarize_ticket_impacts(rows))

    def portfolio(self, query: UsageQuery, *, dimension: Dimension,
                  thresholds: CohortThresholds = CohortThresholds()
                  ) -> PortfolioSnapshot:
        """Rollup de una única unión ticket; no relee ninguna fuente."""
        if dimension not in (Dimension.EPIC, Dimension.TEAM, Dimension.PROJECT):
            raise ValueError("portfolio admite epic, team o project")
        impact = self.ticket_impacts(query, thresholds=thresholds)
        if impact.degraded:
            return PortfolioSnapshot(
                dimension=dimension, usage_degraded=impact.usage_degraded,
                outcomes_degraded=impact.outcomes_degraded,
                degraded_reason=impact.degraded_reason)
        return PortfolioSnapshot(
            dimension=dimension,
            rows=analytics.rollup_ticket_impacts(impact.rows, dimension),
            tickets=impact.rows)

    def baseline_impact(self, current_query: UsageQuery, *, config: BaselineConfig,
                        baseline_query: UsageQuery | None = None,
                        team: str | None = None, issue_type: str | None = None
                        ) -> BaselineImpactSnapshot:
        """Construye baseline temporal o de cohorte y conserva insuficiencia explícita."""
        current_snapshot = self.ticket_impacts(current_query)
        if current_snapshot.degraded:
            return BaselineImpactSnapshot(
                usage_degraded=current_snapshot.usage_degraded,
                outcomes_degraded=current_snapshot.outcomes_degraded,
                degraded_reason=current_snapshot.degraded_reason)
        if config.kind is BaselineKind.TEMPORAL:
            if baseline_query is None:
                raise ValueError("baseline temporal exige baseline_query")
            if baseline_query.end > current_query.start:
                raise ValueError("las ventanas temporal y baseline no pueden solaparse")
            baseline_snapshot = self.ticket_impacts(baseline_query)
            if baseline_snapshot.degraded:
                return BaselineImpactSnapshot(
                    usage_degraded=baseline_snapshot.usage_degraded,
                    outcomes_degraded=baseline_snapshot.outcomes_degraded,
                    degraded_reason=baseline_snapshot.degraded_reason)
            current_rows = current_snapshot.rows
            baseline_rows = baseline_snapshot.rows
        else:
            current_rows = tuple(row for row in current_snapshot.rows
                                 if row.cohort is not ExposureCohort.NO_AI
                                 and row.has_outcome)
            baseline_rows = tuple(row for row in current_snapshot.rows
                                  if row.cohort is ExposureCohort.NO_AI
                                  and row.has_outcome)
        def selected(rows):
            return tuple(row for row in rows
                         if (team is None or row.scope.team == team)
                         and (issue_type is None or row.issue_type == issue_type))
        current_rows, baseline_rows = selected(current_rows), selected(baseline_rows)
        try:
            comparison = analytics.compare_baseline_impact(
                current_rows, baseline_rows, config=config)
        except ValueError:
            return BaselineImpactSnapshot(
                current_tickets=current_rows, baseline_tickets=baseline_rows,
                comparison_error="sample_not_comparable")
        return BaselineImpactSnapshot(
            comparison=comparison, current_tickets=current_rows,
            baseline_tickets=baseline_rows)

    def notify(self, evaluated: GovernanceSnapshot | BudgetReport,
               previous_states: dict[str, str] | None = None
               ) -> tuple[tuple[Notification, ...], dict[str, str]]:
        """Avisa solo de lo que cambió y devuelve el estado a recordar.

        Acepta lo que ya tenga presupuestos evaluados —un snapshot de un scope
        concreto o el informe de todas las claves con gasto—, para que el
        llamante no tenga que volver a leer del backend solo para avisar.

        Entrega y memoria van juntas a propósito: recordar un estado que no se
        llegó a entregar silencia para siempre esa alerta. Lo que falla se deja
        sin consolidar —y solo eso— para que el siguiente intento lo reenvíe sin
        repetir los avisos que sí salieron.
        """
        evaluations = tuple(getattr(evaluated, "budgets", None)
                            or getattr(evaluated, "evaluations", ()))
        current = alert_engine.states(evaluations)
        if getattr(evaluated, "degraded", False):
            # Sin lectura no hay claves que evaluar, pero callar sería peor: lo
            # que se vigilaba pasa a `unknown`, que no es recuperación y avisa
            # una sola vez. Así una caída del backend no cierra alertas abiertas.
            current = {key: "unknown" for key in (previous_states or {})} | current
        pending = alert_engine.transitions(current, previous_states,
                                           evaluations=evaluations)
        delivered: list[Notification] = []
        undelivered: set[str] = set()
        for notification in pending:
            if self._notification_sink is None:
                delivered.append(notification)
                continue
            try:
                self._notification_sink.send(notification)
                delivered.append(notification)
            except Exception:  # noqa: BLE001
                undelivered.add(alert_engine.state_key(notification))
        consolidated = {key: state for key, state in current.items()
                        if key not in undelivered}
        return tuple(delivered), alert_engine.prune(consolidated, previous_states)

    def governing_rules(self, scope: Scope) -> tuple[BudgetRule, ...]:
        """Qué límites vigilan este scope, uno por dimensión y ya resueltos.

        Lo usan las vistas que necesitan enseñar *contra qué* se compara sin
        volver a casar patrones por su cuenta.
        """
        configuration = self._configuration.load()
        return budget_engine.winning(
            budget_engine.applicable(configuration.budgets, scope))

    def evaluate(self, context: LaunchContext, *, days: int = 30) -> Decision:
        """Decisión de enforcement previa a una sesión, con causa estructurada.

        Una sola lectura: el gasto del scope se consulta una vez y de ahí salen
        todas las evaluaciones jerárquicas. El launcher no vuelve a preguntar.
        """
        configuration = self._configuration.load()
        now = self._clock.now()
        if configuration.valid and not any(
                rule.enabled and not rule.invalid_reason
                for rule in configuration.policies):
            # Sin ninguna política aplicable no hay nada que decidir, así que
            # tampoco hay motivo para hacer esperar a la sesión por una lectura
            # del backend cuyo resultado no puede cambiar el desenlace.
            decision = Decision(action=Action.ALLOW, reason_codes=("no_policy",),
                                effective_model=context.requested_model,
                                scope=context.scope)
            self._audit(decision)
            return decision
        days = require_positive_int(days, name="days")
        tz_name = configuration.timezone_name
        req_start = now - timedelta(days=days)
        req_end = now
        scope = context.scope
        if context.requested_model and not scope.model:
            scope = scope.with_dimension(Dimension.MODEL, context.requested_model)
            context = replace(context, scope=scope)
        base_query = UsageQuery(start=req_start, end=req_end,
                                dimension=Dimension.TICKET, scope=scope,
                                timezone_name=tz_name)
        applicable_rules = budget_engine.winning(
            budget_engine.applicable(configuration.budgets, scope))
        read_start, read_end, needs_obs = self._budget_read_plan(
            base_query, applicable_rules, now, tz_name)
        read_query = replace(base_query, start=read_start, end=read_end,
                             include_observations=needs_obs)
        degraded_reason: str | None = None
        records: list = []
        try:
            records = list(self._source.records(read_query))
        except UsageSourceError as exc:
            degraded_reason = str(exc)

        evaluations = budget_engine.evaluate(
            records, configuration, context.scope, now=now,
            window=(req_start, req_end),
            read_window=(read_start, read_end),
            degraded=degraded_reason is not None)
        decision = policy_engine.resolve(
            context, configuration, budget_engine.violations(evaluations),
            degraded=degraded_reason is not None, degraded_reason=degraded_reason)
        self._audit(decision)
        return decision

    def explain(self, decision: Decision) -> tuple[dict[str, object], ...]:
        """Por qué se tomó la decisión: reglas, scope, observado y límite."""
        return decision.explain()

    def _audit(self, decision: Decision) -> None:
        """Auditar nunca cambia la decisión, ni siquiera si el sink falla."""
        if self._audit_sink is None:
            return
        try:
            self._audit_sink.record(AuditEvent(
                kind="governance.decision", actor=decision.scope.user or "unknown",
                scope=decision.scope, action=decision.action,
                rule_ids=decision.rule_ids,
                # Solo códigos: ni prompt, ni ruta, ni argumentos del CLI.
                detail=",".join(decision.reason_codes) or None,
                occurred_at=self._clock.now()))
        except Exception:  # noqa: BLE001
            pass


__all__ = ["GovernanceService", "StaticConfiguration", "organization_monthly_limit"]
