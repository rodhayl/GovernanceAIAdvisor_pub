"""Value objects inmutables del dominio de gobernanza.

Reglas que fija este módulo (y que las pruebas deben proteger):

* El dinero es ``Decimal``; nunca ``float``. La conversión a ``float`` ocurre solo
  en los adaptadores de compatibilidad que ya la exigen.
* Los intervalos son inclusivos al inicio y exclusivos al final: ``[start, end)``.
* ``unknown`` es un estado propio: jamás se representa como coste cero ni como
  ``allow`` silencioso.
* El dominio habla en *reason codes*, no en texto visible. La traducción vive en
  los presenters.

Este módulo solo puede importar la biblioteca estándar.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Mapping, Sequence

ZERO = Decimal("0")
SCHEMA_VERSION = 1


def require_positive_int(value: object, *, name: str = "valor") -> int:
    """Reject invalid programmatic input instead of silently clamping it."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} debe ser un entero positivo")
    return value


def _require_aware_datetime(
    value: object,
    *,
    error_msg: str,
) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(error_msg)
    return value


def _require_finite_decimal(
    value: object,
    *,
    error_msg: str,
    min_value: Decimal = ZERO,
) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value < min_value:
        raise ValueError(error_msg)
    return value


def _require_non_negative_int(
    value: object,
    *,
    error_msg: str,
) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(error_msg)
    return value


def _require_clean_str(
    value: object,
    *,
    error_msg: str,
) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(error_msg)
    return value


class PricingState(str, enum.Enum):
    """Por qué un registro tiene el coste que tiene."""

    PRICED = "priced"
    #: Hay tokens y modelo, pero Langfuse devolvió coste cero: falta la tarifa.
    UNPRICED = "unpriced"
    #: No hay tokens que tarificar; cero es el valor correcto, no una fuga.
    EMPTY = "empty"


class Dimension(str, enum.Enum):
    """Ejes de agrupación soportados por la analítica.

    ``ORGANIZATION`` es el eje degenerado: una sola cubeta con todo. Existe para
    que un límite organizacional se exprese como una regla más y no como un caso
    especial repartido por el código.
    """

    ORGANIZATION = "organization"
    TICKET = "ticket"
    USER = "user"
    TEAM = "team"
    PROJECT = "project"
    EPIC = "epic"
    MODEL = "model"


class Period(str, enum.Enum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    RANGE = "range"


class BudgetState(str, enum.Enum):
    OK = "ok"
    WARNING = "warning"
    EXCEEDED = "exceeded"
    #: El backend no pudo responder: no sabemos si se cumple el límite.
    UNKNOWN = "unknown"
    INVALID_CONFIG = "invalid_config"


class Severity(str, enum.Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class Action(str, enum.Enum):
    ALLOW = "allow"
    WARN = "warn"
    CONFIRM = "confirm"
    DOWNGRADE = "downgrade"
    BLOCK = "block"


#: Orden de restricción creciente. Cuando dos reglas de la misma prioridad y
#: especificidad coinciden, gana la acción más restrictiva.
ACTION_STRENGTH = {
    Action.ALLOW: 0,
    Action.WARN: 1,
    Action.CONFIRM: 2,
    Action.DOWNGRADE: 3,
    Action.BLOCK: 4,
}

#: Placeholders estables para atribución ausente. No son texto visible: los
#: presenters los traducen.
MISSING = "untracked"


@dataclass(frozen=True, slots=True)
class Scope:
    """Coordenadas de atribución de un registro o de una regla."""

    organization: str | None = None
    team: str | None = None
    project: str | None = None
    epic: str | None = None
    ticket: str | None = None
    user: str | None = None
    model: str | None = None

    def __post_init__(self) -> None:
        for name in ("organization", "team", "project", "epic", "ticket",
                     "user", "model"):
            value = getattr(self, name)
            if (value is not None
                    and (not isinstance(value, str)
                         or not value.strip()
                         or value != value.strip())):
                raise ValueError(f"Scope.{name} debe ser texto no vacío o None")

    def value(self, dimension: Dimension) -> str | None:
        if not isinstance(dimension, Dimension):
            raise ValueError("dimension debe ser Dimension")
        return getattr(self, dimension.value)

    def with_dimension(self, dimension: Dimension, value: str | None) -> "Scope":
        if not isinstance(dimension, Dimension):
            raise ValueError("dimension debe ser Dimension")
        return replace(self, **{dimension.value: value})

    def as_dict(self) -> dict[str, str]:
        return {name: value for name, value in (
            ("organization", self.organization), ("team", self.team),
            ("project", self.project), ("epic", self.epic),
            ("ticket", self.ticket), ("user", self.user), ("model", self.model),
        ) if value}


class TokenUsageMixin:
    """Propiedades comunes de consumo de tokens (input, output y caché)."""

    __slots__ = ()

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int

    @property
    def total_tokens(self) -> int:
        return (self.input_tokens + self.output_tokens
                + self.cache_read_tokens + self.cache_creation_tokens)


class QueryWindowMixin:
    """Propiedades comunes de ventana temporal para consultas analíticas."""

    __slots__ = ()

    start: datetime
    end: datetime

    @property
    def duration(self) -> timedelta:
        return self.end.astimezone(timezone.utc) - self.start.astimezone(timezone.utc)

    @property
    def measured_days(self) -> float:
        """Días realmente observados; nunca se asume una semana completa."""
        return self.duration.total_seconds() / 86400.0

    def contains(self, moment: datetime) -> bool:
        _require_aware_datetime(moment, error_msg="Moment exige instante timezone-aware")
        return (self.start.astimezone(timezone.utc) <= moment.astimezone(timezone.utc)
                < self.end.astimezone(timezone.utc))


def ticket_prefix(ticket: str | None) -> str | None:
    """Extrae el prefijo canónico de proyecto de un identificador de ticket ('PROJ-123' -> 'PROJ')."""
    if not ticket or not isinstance(ticket, str) or "-" not in ticket:
        return None
    part = ticket.split("-", 1)[0].strip()
    return part or None


@dataclass(frozen=True, slots=True)
class UsageRecord(TokenUsageMixin):
    """Una unidad de uso normalizada desde el backend de trazas.

    Hay dos granos y el discriminante es ``observation_id``:

    * **traza** (``observation_id is None``): autoridad del coste atribuido a
      ticket, usuario, equipo, proyecto y epic. ``observations`` cuenta cuántas
      observaciones agrupa.
    * **observación** (``observation_id`` presente): autoridad de modelo, tokens
      y caché. Hereda la atribución de su traza para que el filtrado por scope
      sea uniforme.

    Mezclar ambos granos en una misma suma duplica el coste; ``analytics`` elige
    siempre el grano que corresponde a la pregunta.

    ``cost`` es el coste calculado por Langfuse: GovernanceAIAdvisor nunca
    inventa tarifas.
    """

    trace_id: str
    timestamp: datetime
    cost: Decimal = ZERO
    observation_id: str | None = None
    scope: Scope = Scope()
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    observations: int = 1
    #: ``True`` cuando la sesión llegó por el launcher (atribución completa).
    launched: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.trace_id, str):
            raise ValueError("trace_id debe ser texto")
        if self.observation_id is not None and not isinstance(self.observation_id, str):
            raise ValueError("observation_id debe ser texto o None")
        if not isinstance(self.scope, Scope):
            raise ValueError("scope debe ser Scope")
        if not isinstance(self.launched, bool):
            raise ValueError("launched debe ser bool")
        _require_aware_datetime(self.timestamp, error_msg="UsageRecord exige timestamp timezone-aware")
        _require_finite_decimal(self.cost, error_msg="cost debe ser Decimal finito no negativo")
        for name in ("input_tokens", "output_tokens", "cache_read_tokens",
                     "cache_creation_tokens", "observations"):
            _require_non_negative_int(getattr(self, name), error_msg=f"{name} debe ser entero no negativo")

    @property
    def is_observation(self) -> bool:
        return self.observation_id is not None

    @property
    def pricing(self) -> PricingState:
        if self.total_tokens <= 0:
            return PricingState.EMPTY
        if self.cost > ZERO:
            return PricingState.PRICED
        return PricingState.UNPRICED if self.scope.model else PricingState.EMPTY


@dataclass(frozen=True, slots=True)
class UsageQuery(QueryWindowMixin):
    """Ventana temporal y alcance de una consulta de uso.

    El intervalo es semiabierto: ``[start, end)``. ``contains(moment)`` lo
    evalúa de forma canónica para que nadie vuelva a implementar la condición
    con ``<= end`` en un sitio y ``< end`` en otro.
    """

    start: datetime
    end: datetime
    dimension: Dimension = Dimension.TICKET
    scope: Scope = Scope()
    timezone_name: str = "UTC"
    #: Qué granos necesita la respuesta. Son necesidades de datos, no detalles
    #: de transporte: cada uno cuesta como mucho una lectura paginada, y pedir
    #: solo lo que se va a usar es lo que evita el N+1.
    include_traces: bool = True
    #: Grano de observación: modelo, tokens, caché y tarifas.
    include_observations: bool = False
    #: Permite responder con una agregación del backend en lugar de registros
    #: individuales. Solo es válido cuando la pregunta no necesita atribución.
    allow_aggregate: bool = False

    def __post_init__(self) -> None:
        _require_aware_datetime(self.start, error_msg="UsageQuery exige instantes con timezone")
        _require_aware_datetime(self.end, error_msg="UsageQuery exige instantes con timezone")
        if not isinstance(self.dimension, Dimension):
            raise ValueError("UsageQuery.dimension debe ser Dimension")
        if not isinstance(self.scope, Scope):
            raise ValueError("UsageQuery.scope debe ser Scope")
        if not isinstance(self.timezone_name, str) or not self.timezone_name.strip():
            raise ValueError("UsageQuery.timezone_name debe ser texto no vacío")
        for name in ("include_traces", "include_observations", "allow_aggregate"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} debe ser bool")
        if self.duration < timedelta(0):
            raise ValueError("UsageQuery exige end >= start")


@dataclass(frozen=True, slots=True)
class MetricRow(TokenUsageMixin):
    #: ``None`` cuando falta la atribución. El presenter decide qué etiqueta
    #: mostrar; el dominio no inventa "untracked" ni "<sin-usuario>".
    key: str | None
    cost: Decimal = ZERO
    traces: int = 0
    observations: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    context: tuple[str | None, ...] = ()


@dataclass(frozen=True, slots=True)
class Coverage:
    """Atribución ausente por dimensión, en trazas."""

    total_traces: int = 0
    missing: Mapping[str, int] = field(default_factory=dict)
    #: Trazas sin marca de launcher: coste real sin persona detrás.
    unlaunched_traces: int = 0

    def fraction(self, dimension: Dimension | str) -> float:
        name = dimension.value if isinstance(dimension, Dimension) else dimension
        if not self.total_traces:
            return 0.0
        return self.missing.get(name, 0) / self.total_traces


@dataclass(frozen=True, slots=True)
class CacheStats:
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_read_tokens

    @property
    def ratio(self) -> float:
        """Proporción de entrada servida desde caché. No promete ahorro en dinero."""
        return (self.cache_read_tokens / self.total_input) if self.total_input else 0.0


@dataclass(frozen=True, slots=True)
class UnitUsage:
    """Unidades Langfuse observadas = trazas + observaciones.

    No es el consumo contractual total de Langfuse: scores y otras aplicaciones
    del mismo proyecto quedan fuera de esta cuenta.
    """

    traces: int = 0
    observations: int = 0
    monthly_limit: int = 0

    @property
    def units(self) -> int:
        return self.traces + self.observations

    @property
    def window_fraction(self) -> float:
        return (self.units / self.monthly_limit) if self.monthly_limit else 0.0


@dataclass(frozen=True, slots=True)
class Forecast:
    """Proyección de fin de mes a partir de la ventana realmente medida."""

    observed_cost: Decimal = ZERO
    measured_days: float = 0.0
    days_in_month: int = 30
    projected_cost: Decimal = ZERO
    monthly_limit: Decimal | None = None
    available: bool = True

    @property
    def burn_rate(self) -> Decimal:
        if self.measured_days <= 0:
            return ZERO
        return self.observed_cost / Decimal(str(self.measured_days))

    @property
    def limit_fraction(self) -> float | None:
        if not self.monthly_limit or self.monthly_limit <= ZERO:
            return None
        return float(self.projected_cost / self.monthly_limit)


@dataclass(frozen=True, slots=True)
class UnpricedModel:
    model: str
    observations: int
    tokens: int


def pattern_specificity(match: str) -> int:
    """Exacto gana a glob; entre globs, el patrón más largo gana."""
    if "*" not in match and "?" not in match and "[" not in match:
        return 10_000 + len(match)
    return len(match.replace("*", ""))


@dataclass(frozen=True, slots=True)
class BudgetRule:
    """Un límite declarado. ``match`` es un patrón fnmatch sobre la dimensión."""

    id: str
    dimension: Dimension
    limit: Decimal
    period: Period = Period.MONTHLY
    match: str = "*"
    currency: str = "USD"
    warn_at: tuple[float, ...] = ()
    priority: int = 0
    enabled: bool = True
    #: Motivo por el que la regla no es evaluable, si la hay.
    invalid_reason: str | None = None

    @property
    def specificity(self) -> int:
        """Exacto gana a glob; entre globs, el patrón más largo gana."""
        return pattern_specificity(self.match)


@dataclass(frozen=True, slots=True)
class BudgetEvaluation:
    rule: BudgetRule
    key: str
    observed: Decimal
    state: BudgetState
    #: ``None`` cuando el estado es ``unknown``: no hay porcentaje que enseñar.
    percentage: float | None = None
    threshold: float | None = None
    detail: str | None = None

    @property
    def limit(self) -> Decimal:
        return self.rule.limit


@dataclass(frozen=True, slots=True)
class Violation:
    """Un hallazgo comparable entre superficies. ``detail`` no está traducido."""

    code: str
    severity: Severity
    scope: Scope = Scope()
    rule_id: str | None = None
    observed: Decimal | None = None
    limit: Decimal | None = None
    percentage: float | None = None
    #: Periodo del límite incumplido. Sin él, un presentador no puede decir si
    #: "10 USD" era un techo diario o mensual, y acabaría inventándoselo.
    period: Period | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class GovernanceSnapshot:
    query: UsageQuery
    rows: tuple[MetricRow, ...] = ()
    total_cost: Decimal = ZERO
    traces: int = 0
    observations: int = 0
    units: UnitUsage = UnitUsage()
    coverage: Coverage = Coverage()
    cache: CacheStats = CacheStats()
    forecast: Forecast = Forecast()
    unpriced: tuple[UnpricedModel, ...] = ()
    unapproved_models: tuple[str, ...] = ()
    budgets: tuple[BudgetEvaluation, ...] = ()
    violations: tuple[Violation, ...] = ()
    #: ``degraded`` marca una lectura parcial; nunca se presenta como cero real.
    degraded: bool = False
    degraded_reason: str | None = None

    @property
    def models(self) -> tuple[str, ...]:
        return tuple(sorted({row.key for row in self.rows if row.key is not None})) if \
            self.query.dimension is Dimension.MODEL else ()


@dataclass(frozen=True, slots=True)
class CostSeries:
    """Gasto por cubeta temporal, en orden cronológico.

    ``degraded`` viaja con la serie porque una lista vacía tiene dos causas muy
    distintas —no hubo gasto o no se pudo leer— y una gráfica plana no debe
    poder afirmar la primera cuando ocurrió la segunda.
    """

    bucket: str = "week"
    points: tuple[tuple[str, Decimal], ...] = ()
    degraded: bool = False
    degraded_reason: str | None = None

    @property
    def total(self) -> Decimal:
        return sum((amount for _, amount in self.points), ZERO)


@dataclass(frozen=True, slots=True)
class PolicyRule:
    id: str
    action: Action
    when: str = "budget_exceeded"
    dimension: Dimension = Dimension.TICKET
    match: str = "*"
    downgrade_model_claude: str | None = None
    downgrade_model_codex: str | None = None
    priority: int = 0
    enabled: bool = True
    invalid_reason: str | None = None

    @property
    def specificity(self) -> int:
        return pattern_specificity(self.match)


def rule_rank(rule: BudgetRule | PolicyRule) -> tuple[int, int, str]:
    """Criterio determinista de ordenación de reglas: prioridad, especificidad, id."""
    return (rule.priority, rule.specificity, rule.id)


@dataclass(frozen=True, slots=True)
class GovernanceConfiguration:
    """Resultado validado del parser, idéntico para TOML local y strings del Server."""

    budgets: tuple[BudgetRule, ...] = ()
    policies: tuple[PolicyRule, ...] = ()
    currency: str = "USD"
    timezone_name: str = "UTC"
    monthly_unit_limit: int = 50_000
    approved_models: tuple[str, ...] = ()
    #: ``warn`` o ``block`` cuando el backend no responde. Nunca ``allow``.
    backend_failure: Action = Action.WARN
    schema: int = 2
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.errors


@dataclass(frozen=True, slots=True)
class LaunchContext:
    """Lo que el Agent sabe antes de arrancar una sesión."""

    cli: str
    scope: Scope = Scope()
    interactive: bool = False
    requested_model: str | None = None


@dataclass(frozen=True, slots=True)
class Decision:
    action: Action
    reason_codes: tuple[str, ...] = ()
    violations: tuple[Violation, ...] = ()
    rule_ids: tuple[str, ...] = ()
    effective_model: str | None = None
    scope: Scope = Scope()
    degraded: bool = False

    @property
    def blocks_session(self) -> bool:
        return self.action is Action.BLOCK

    def explain(self) -> tuple[dict[str, object], ...]:
        """Trazabilidad estructurada: regla, scope, observado, límite y acción."""
        if not self.violations:
            return ({"action": self.action.value,
                     "reason_codes": list(self.reason_codes),
                     "scope": self.scope.as_dict(),
                     "rule_id": None},)
        return tuple({
            "action": self.action.value,
            "rule_id": violation.rule_id,
            "code": violation.code,
            "severity": violation.severity.value,
            "scope": violation.scope.as_dict(),
            "observed": str(violation.observed) if violation.observed is not None else None,
            "limit": str(violation.limit) if violation.limit is not None else None,
            "percentage": violation.percentage,
            "period": violation.period.value if violation.period else None,
            "detail": violation.detail,
        } for violation in self.violations)


@dataclass(frozen=True, slots=True)
class BudgetReport:
    """Evaluación de una dimensión sobre varias claves, en una sola lectura.

    ``unbudgeted`` lleva las claves con gasto pero sin regla que las vigile: no
    son un `ok`, son un hueco de cobertura y deben poder enseñarse como tal.
    """

    evaluations: tuple[BudgetEvaluation, ...] = ()
    unbudgeted: tuple[tuple[str, Decimal], ...] = ()
    violations: tuple[Violation, ...] = ()
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    degraded: bool = False
    degraded_reason: str | None = None

    @property
    def exceeded(self) -> bool:
        return any(item.state is BudgetState.EXCEEDED for item in self.evaluations)


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """Evento de auditoría. Jamás contiene prompt, respuesta, ruta ni credencial."""

    kind: str
    actor: str
    scope: Scope = Scope()
    action: Action | None = None
    rule_ids: tuple[str, ...] = ()
    detail: str | None = None
    occurred_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Notification:
    """Aviso deduplicable. La clave es ``rule_id + scope + period + state``."""

    code: str
    severity: Severity
    state: str
    previous_state: str | None = None
    rule_id: str | None = None
    scope: Scope = Scope()
    period: str = ""
    #: Cifras del momento del aviso. No entran en `dedupe_key`: si entraran, cada
    #: céntimo de más volvería a avisar de un estado que no ha cambiado.
    observed: Decimal | None = None
    limit: Decimal | None = None
    detail: str | None = None
    # Conserva la identidad persistida cuando no hay evaluación disponible.
    source_state_key: str | None = None

    @property
    def dedupe_key(self) -> str:
        if self.source_state_key is not None:
            return f"{self.source_state_key}|{self.state}"
        scope = ",".join(f"{k}={v}" for k, v in sorted(self.scope.as_dict().items()))
        return f"{self.rule_id or self.code}|{scope}|{self.period}|{self.state}"


def most_restrictive(actions: Sequence[Action]) -> Action:
    """La acción efectiva de un conjunto de reglas es la más restrictiva."""
    return max(actions, key=lambda action: ACTION_STRENGTH[action], default=Action.ALLOW)


class WorkItemStage(str, enum.Enum):
    """Etapas canónicas del ciclo de vida de un work item."""

    BACKLOG = "backlog"
    ACTIVE = "active"
    REVIEW = "review"
    DONE = "done"
    UNKNOWN = "unknown"


class ExposureCohort(str, enum.Enum):
    """Nivel de exposición IA observable; no implica rendimiento ni causalidad."""

    NO_AI = "no_ai"
    LOW = "low"
    AI_HEAVY = "ai_heavy"


class BaselineKind(str, enum.Enum):
    """Cómo se eligió la muestra de referencia explícita."""

    TEMPORAL = "temporal"
    COHORT = "cohort"


class BaselineMetric(str, enum.Enum):
    """Métrica temporal primaria de una comparación descriptiva."""

    CYCLE_TIME = "cycle_time"
    LEAD_TIME = "lead_time"
    REVIEW_TIME = "review_time"


class EvidenceState(str, enum.Enum):
    """Suficiencia de evidencia; nunca equivale a causalidad."""

    SUFFICIENT = "sufficient"
    INSUFFICIENT = "insufficient_evidence"


@dataclass(frozen=True, slots=True)
class BaselineConfig:
    """Parámetros explícitos para comparar y, opcionalmente, monetizar."""

    kind: BaselineKind = BaselineKind.TEMPORAL
    metric: BaselineMetric = BaselineMetric.CYCLE_TIME
    min_sample_size: int = 3
    hourly_cost: Decimal | None = None

    def __post_init__(self) -> None:
        if isinstance(self.kind, str) and not isinstance(self.kind, BaselineKind):
            try:
                object.__setattr__(self, "kind", BaselineKind(self.kind))
            except ValueError as exc:
                raise ValueError("kind de baseline no reconocido") from exc
        if not isinstance(self.kind, BaselineKind):
            raise ValueError("kind de baseline no reconocido")
        if isinstance(self.metric, str) and not isinstance(self.metric, BaselineMetric):
            try:
                object.__setattr__(self, "metric", BaselineMetric(self.metric))
            except ValueError as exc:
                raise ValueError("métrica de baseline no reconocida") from exc
        if not isinstance(self.metric, BaselineMetric):
            raise ValueError("métrica de baseline no reconocida")
        if (not isinstance(self.min_sample_size, int)
                or isinstance(self.min_sample_size, bool)
                or self.min_sample_size <= 0):
            raise ValueError("min_sample_size debe ser positivo")
        if (self.hourly_cost is not None
                and (not isinstance(self.hourly_cost, Decimal)
                     or not self.hourly_cost.is_finite() or self.hourly_cost <= ZERO)):
            raise ValueError("hourly_cost debe ser Decimal finito y positivo")


@dataclass(frozen=True, slots=True)
class CohortThresholds:
    """Umbrales visibles y configurables para clasificar exposición."""

    heavy_min_cost: Decimal = Decimal("10")
    heavy_min_sessions: int = 5

    def __post_init__(self) -> None:
        if (not isinstance(self.heavy_min_cost, Decimal)
                or not self.heavy_min_cost.is_finite()
                or self.heavy_min_cost <= ZERO
                or not isinstance(self.heavy_min_sessions, int)
                or isinstance(self.heavy_min_sessions, bool)
                or self.heavy_min_sessions <= 0):
            raise ValueError("los umbrales de cohorte deben ser positivos")


@dataclass(frozen=True, slots=True)
class TransitionEvent:
    """Evento de transición entre etapas canónicas."""

    timestamp: datetime
    from_stage: WorkItemStage
    to_stage: WorkItemStage
    source_state: str | None = None

    def __post_init__(self) -> None:
        _require_aware_datetime(self.timestamp, error_msg="TransitionEvent exige timestamp timezone-aware")
        if isinstance(self.from_stage, str) and not isinstance(self.from_stage, WorkItemStage):
            try:
                object.__setattr__(self, "from_stage", WorkItemStage(self.from_stage))
            except ValueError as exc:
                raise ValueError("TransitionEvent exige etapas canónicas") from exc
        if isinstance(self.to_stage, str) and not isinstance(self.to_stage, WorkItemStage):
            try:
                object.__setattr__(self, "to_stage", WorkItemStage(self.to_stage))
            except ValueError as exc:
                raise ValueError("TransitionEvent exige etapas canónicas") from exc
        if (not isinstance(self.from_stage, WorkItemStage)
                or not isinstance(self.to_stage, WorkItemStage)):
            raise ValueError("TransitionEvent exige etapas canónicas")
        if self.source_state is not None and not isinstance(self.source_state, str):
            raise ValueError("source_state debe ser texto o None")


@dataclass(frozen=True, slots=True)
class WorkItemOutcome:
    """Resultado normalizado de un work item (Jira, Trello, etc.)."""

    ticket: str
    provider: str
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    scope: Scope = Scope()
    issue_type: str | None = None
    priority: str | None = None
    estimate: Decimal | None = None
    sprint: str | None = None
    parent_ticket: str | None = None
    labels: tuple[str, ...] = ()
    checklist_total: int | None = None
    checklist_completed: int | None = None
    due_date: datetime | None = None
    current_stage: WorkItemStage = WorkItemStage.UNKNOWN
    transitions: tuple[TransitionEvent, ...] = ()
    reopenings: int = 0
    linked_defects: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_aware_datetime(self.created_at, error_msg="WorkItemOutcome exige timestamps timezone-aware")
        _require_aware_datetime(self.updated_at, error_msg="WorkItemOutcome exige timestamps timezone-aware")
        if self.completed_at is not None:
            _require_aware_datetime(self.completed_at, error_msg="WorkItemOutcome exige completed_at timezone-aware")
        if self.due_date is not None:
            _require_aware_datetime(self.due_date, error_msg="WorkItemOutcome exige due_date timezone-aware")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at no puede ser anterior a created_at")
        if self.completed_at is not None and self.completed_at < self.created_at:
            raise ValueError("completed_at no puede ser anterior a created_at")
        if self.completed_at is not None and self.completed_at > self.updated_at:
            raise ValueError("completed_at no puede ser posterior a updated_at")
        try:
            _require_clean_str(self.ticket, error_msg="WorkItemOutcome exige ticket y provider")
            _require_clean_str(self.provider, error_msg="WorkItemOutcome exige ticket y provider")
        except ValueError:
            raise ValueError("WorkItemOutcome exige ticket y provider")
        if not isinstance(self.scope, Scope):
            raise ValueError("WorkItemOutcome.scope debe ser Scope")
        for name in ("issue_type", "priority", "sprint", "parent_ticket"):
            value = getattr(self, name)
            if value is not None:
                _require_clean_str(value, error_msg=f"{name} debe ser texto no vacío o None")
        _require_non_negative_int(self.reopenings, error_msg="reopenings debe ser entero no negativo")
        if self.estimate is not None:
            _require_finite_decimal(self.estimate, error_msg="estimate debe ser Decimal finito no negativo")
        for name in ("checklist_total", "checklist_completed"):
            value = getattr(self, name)
            if value is not None:
                _require_non_negative_int(value, error_msg=f"{name} debe ser entero no negativo")
        if (self.checklist_completed is not None and self.checklist_total is not None
                and self.checklist_completed > self.checklist_total):
            raise ValueError("checklist_completed no puede superar checklist_total")
        if isinstance(self.current_stage, str) and not isinstance(
                self.current_stage, WorkItemStage):
            try:
                object.__setattr__(self, "current_stage", WorkItemStage(self.current_stage))
            except ValueError as exc:
                raise ValueError("current_stage exige etapa canónica") from exc
        if not isinstance(self.current_stage, WorkItemStage):
            raise ValueError("current_stage exige etapa canónica")
        if isinstance(self.transitions, list):
            object.__setattr__(self, "transitions", tuple(self.transitions))
        if isinstance(self.linked_defects, list):
            object.__setattr__(self, "linked_defects", tuple(self.linked_defects))
        if isinstance(self.labels, list):
            object.__setattr__(self, "labels", tuple(self.labels))
        if (not isinstance(self.transitions, tuple)
                or any(not isinstance(event, TransitionEvent)
                       for event in self.transitions)):
            raise ValueError("transitions debe contener TransitionEvent")
        for name in ("labels", "linked_defects"):
            values = getattr(self, name)
            if (not isinstance(values, tuple)
                    or any(not isinstance(value, str) or not value.strip()
                           or value != value.strip()
                           for value in values)):
                raise ValueError(f"{name} debe contener textos no vacíos")
        if any(event.timestamp < self.created_at for event in self.transitions):
            raise ValueError("una transición no puede ser anterior a created_at")
        if any(event.timestamp > self.updated_at for event in self.transitions):
            raise ValueError("una transición no puede ser posterior a updated_at")
        if self.scope.ticket is None:
            object.__setattr__(self, "scope", self.scope.with_dimension(
                Dimension.TICKET, self.ticket))
        elif self.scope.ticket != self.ticket:
            raise ValueError("scope.ticket debe coincidir con ticket")

    @property
    def calculated_reopenings(self) -> int:
        count = 0
        for t in self.transitions:
            if t.from_stage is WorkItemStage.DONE and t.to_stage in (
                WorkItemStage.ACTIVE, WorkItemStage.REVIEW, WorkItemStage.BACKLOG
            ):
                count += 1
        return count

    @property
    def total_reopenings(self) -> int:
        return max(self.reopenings, self.calculated_reopenings)

    @property
    def is_completed(self) -> bool:
        return self.completed_at is not None


@dataclass(frozen=True, slots=True)
class OutcomeQuery(QueryWindowMixin):
    """Consulta de resultados sobre el intervalo semiabierto ``[start, end)``."""

    start: datetime
    end: datetime
    scope: Scope = Scope()
    provider: str | None = None

    def __post_init__(self) -> None:
        _require_aware_datetime(self.start, error_msg="OutcomeQuery exige instantes con timezone")
        _require_aware_datetime(self.end, error_msg="OutcomeQuery exige instantes con timezone")
        if not isinstance(self.scope, Scope):
            raise ValueError("OutcomeQuery.scope debe ser Scope")
        if self.duration < timedelta(0):
            raise ValueError("OutcomeQuery exige end >= start")
        if self.provider is not None and not isinstance(self.provider, str):
            raise ValueError("OutcomeQuery.provider debe ser texto o None")


@dataclass(frozen=True, slots=True)
class StageDurations:
    """Tiempos acumulados por etapa canónica."""

    backlog: timedelta = timedelta(0)
    active: timedelta = timedelta(0)
    review: timedelta = timedelta(0)
    done: timedelta = timedelta(0)
    unknown: timedelta = timedelta(0)

    @classmethod
    def zero(cls) -> StageDurations:
        """Instancia inicial con todas las duraciones en cero."""
        return cls()

    @classmethod
    def from_mapping(cls, durations: Mapping[WorkItemStage, timedelta]) -> StageDurations:
        """Crea StageDurations a partir de un mapa de etapas canónicas."""
        return cls(
            backlog=durations.get(WorkItemStage.BACKLOG, timedelta(0)),
            active=durations.get(WorkItemStage.ACTIVE, timedelta(0)),
            review=durations.get(WorkItemStage.REVIEW, timedelta(0)),
            done=durations.get(WorkItemStage.DONE, timedelta(0)),
            unknown=durations.get(WorkItemStage.UNKNOWN, timedelta(0)),
        )

    @property
    def total(self) -> timedelta:
        return self.backlog + self.active + self.review + self.done + self.unknown


@dataclass(frozen=True, slots=True)
class MappingCoverage:
    """Cobertura de mapeo de estados canónicos."""

    total_items: int = 0
    unknown_items: int = 0
    total_transitions: int = 0
    unknown_transitions: int = 0

    @property
    def item_ratio(self) -> float | None:
        if not self.total_items:
            return None
        return (self.total_items - self.unknown_items) / self.total_items

    @property
    def transition_ratio(self) -> float | None:
        if not self.total_transitions:
            return None
        return (self.total_transitions - self.unknown_transitions) / self.total_transitions


@dataclass(frozen=True, slots=True)
class OutcomeFieldCoverage:
    """Población observable de metadatos opcionales, sin confundir vacío con fallo."""

    total_items: int = 0
    populated: tuple[tuple[str, int], ...] = ()

    def count(self, field_name: str) -> int:
        return dict(self.populated).get(field_name, 0)

    def ratio(self, field_name: str) -> float | None:
        if not self.total_items:
            return None
        return self.count(field_name) / self.total_items


@dataclass(frozen=True, slots=True)
class OutcomeMetrics:
    """Analítica pura de resultados para lead time, cycle time, review time, throughput y cobertura."""

    throughput: int | None = None
    completed_items: int | None = None
    open_items: int | None = None
    total_items: int | None = None
    lead_time_avg: timedelta | None = None
    lead_time_median: timedelta | None = None
    cycle_time_avg: timedelta | None = None
    cycle_time_median: timedelta | None = None
    review_time_avg: timedelta | None = None
    review_time_median: timedelta | None = None
    reopenings_total: int | None = None
    defects_total: int | None = None
    coverage: MappingCoverage = MappingCoverage()
    degraded: bool = False
    degraded_reason: str | None = None


@dataclass(frozen=True, slots=True)
class TicketImpact:
    """Unión explicable de uso Langfuse y resultado Jira/Trello por ticket."""

    ticket: str
    scope: Scope
    provider: str | None = None
    issue_type: str | None = None
    estimate: Decimal | None = None
    current_stage: WorkItemStage | None = None
    completed: bool | None = None
    lead_time: timedelta | None = None
    cycle_time: timedelta | None = None
    review_time: timedelta | None = None
    reopenings: int | None = None
    linked_defects: int | None = None
    ai_cost: Decimal = ZERO
    sessions: int = 0
    active_days: int = 0
    traces: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    transitions: tuple[TransitionEvent, ...] = ()
    guardrails: tuple[str, ...] = ()
    cohort: ExposureCohort = ExposureCohort.NO_AI

    def __post_init__(self) -> None:
        for name in ("lead_time", "cycle_time", "review_time"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, timedelta)
                                      or value < timedelta(0)):
                raise ValueError(f"{name} no puede ser negativo")
        if not isinstance(self.ticket, str) or not self.ticket.strip():
            raise ValueError("ticket debe ser texto no vacío")
        if not isinstance(self.scope, Scope):
            raise ValueError("scope debe ser Scope")
        for name in ("provider", "issue_type"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} debe ser texto o None")
        if self.current_stage is not None:
            if isinstance(self.current_stage, str) and not isinstance(
                    self.current_stage, WorkItemStage):
                try:
                    object.__setattr__(self, "current_stage", WorkItemStage(self.current_stage))
                except ValueError as exc:
                    raise ValueError("current_stage exige etapa canónica") from exc
            if not isinstance(self.current_stage, WorkItemStage):
                raise ValueError("current_stage exige etapa canónica")
        if self.completed is not None and not isinstance(self.completed, bool):
            raise ValueError("completed debe ser bool o None")
        _require_finite_decimal(self.ai_cost, error_msg="ai_cost debe ser Decimal finito no negativo")
        if self.estimate is not None:
            _require_finite_decimal(self.estimate, error_msg="estimate debe ser Decimal finito no negativo")
        for name in ("reopenings", "linked_defects"):
            value = getattr(self, name)
            if value is not None:
                _require_non_negative_int(value, error_msg=f"{name} debe ser entero no negativo o None")
        for name in ("sessions", "active_days"):
            _require_non_negative_int(getattr(self, name), error_msg=f"{name} debe ser entero no negativo")

    @property
    def has_outcome(self) -> bool:
        return self.provider is not None


@dataclass(frozen=True, slots=True)
class CohortImpactSummary:
    """Muestra y agregados descriptivos; nunca representa efecto causal."""

    cohort: ExposureCohort
    tickets: int = 0
    with_outcome: int = 0
    completed: int = 0
    ai_cost: Decimal = ZERO
    sessions: int = 0
    lead_time_avg: timedelta | None = None
    cycle_time_avg: timedelta | None = None
    review_time_avg: timedelta | None = None
    reopenings: int = 0
    linked_defects: int = 0
    guardrail_tickets: int = 0

    @property
    def completion_rate(self) -> float | None:
        return self.completed / self.with_outcome if self.with_outcome else None


class _DegradedSourceMixin:
    """Base mixin for snapshots tracking degraded usage and outcome sources."""

    __slots__ = ()

    @property
    def degraded(self) -> bool:
        return bool(getattr(self, "usage_degraded", False) or getattr(self, "outcomes_degraded", False))


@dataclass(frozen=True, slots=True)
class TicketImpactSnapshot(_DegradedSourceMixin):
    """Resultado de la unión; un fallo de fuente no se presenta como cohorte vacía."""

    rows: tuple[TicketImpact, ...] = ()
    summaries: tuple[CohortImpactSummary, ...] = ()
    usage_degraded: bool = False
    outcomes_degraded: bool = False
    degraded_reason: str | None = None


@dataclass(frozen=True, slots=True)
class PortfolioRow:
    """Rollup directo de tickets para una dimensión de portfolio."""

    dimension: Dimension
    key: str | None
    tickets: int = 0
    with_outcome: int = 0
    completed: int = 0
    ai_cost: Decimal = ZERO
    sessions: int = 0
    active_days: int = 0
    lead_time_avg: timedelta | None = None
    cycle_time_avg: timedelta | None = None
    review_time_avg: timedelta | None = None
    reopenings: int = 0
    linked_defects: int = 0
    guardrail_tickets: int = 0
    no_ai: int = 0
    low: int = 0
    ai_heavy: int = 0

    @property
    def outcome_coverage(self) -> float | None:
        return self.with_outcome / self.tickets if self.tickets else None

    @property
    def completion_rate(self) -> float | None:
        return self.completed / self.with_outcome if self.with_outcome else None


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot(_DegradedSourceMixin):
    """Portfolio explicable; conserva los fallos de sus fuentes."""

    dimension: Dimension = Dimension.EPIC
    rows: tuple[PortfolioRow, ...] = ()
    tickets: tuple[TicketImpact, ...] = ()
    usage_degraded: bool = False
    outcomes_degraded: bool = False
    degraded_reason: str | None = None


@dataclass(frozen=True, slots=True)
class MetricDistribution:
    """Distribución observable expresada en horas Decimal."""

    n: int
    mean_hours: Decimal
    median_hours: Decimal
    standard_deviation_hours: Decimal | None
    minimum_hours: Decimal
    maximum_hours: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.n, int) or isinstance(self.n, bool) or self.n <= 0:
            raise ValueError("n de distribución debe ser entero positivo")
        for val in (self.mean_hours, self.median_hours, self.minimum_hours, self.maximum_hours):
            _require_finite_decimal(val, error_msg="distribución inválida")
        if self.standard_deviation_hours is not None:
            _require_finite_decimal(self.standard_deviation_hours, error_msg="dispersión inválida")


@dataclass(frozen=True, slots=True)
class BaselineImpact:
    """Comparación observacional y cálculo económico condicionado a inputs explícitos."""

    config: BaselineConfig
    state: EvidenceState
    team: str | None = None
    issue_type: str | None = None
    current: MetricDistribution | None = None
    baseline: MetricDistribution | None = None
    current_total: int = 0
    baseline_total: int = 0
    observed_difference_hours: Decimal | None = None
    observed_change_ratio: Decimal | None = None
    observed_hours_saved: Decimal | None = None
    current_ai_cost: Decimal = ZERO
    estimated_benefit: Decimal | None = None
    estimated_net_benefit: Decimal | None = None
    current_estimate_coverage: tuple[int, int] = (0, 0)
    baseline_estimate_coverage: tuple[int, int] = (0, 0)
    warnings: tuple[str, ...] = ()

    @property
    def sufficient(self) -> bool:
        return self.state is EvidenceState.SUFFICIENT


@dataclass(frozen=True, slots=True)
class BaselineImpactSnapshot(_DegradedSourceMixin):
    """Caso de uso completo; insuficiencia no se confunde con fuente degradada."""

    comparison: BaselineImpact | None = None
    current_tickets: tuple[TicketImpact, ...] = ()
    baseline_tickets: tuple[TicketImpact, ...] = ()
    usage_degraded: bool = False
    outcomes_degraded: bool = False
    degraded_reason: str | None = None
    comparison_error: str | None = None


__all__ = [name for name in dir() if not name.startswith("_")]
