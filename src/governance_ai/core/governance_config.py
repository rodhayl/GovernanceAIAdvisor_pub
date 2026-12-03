"""Configuración de gobernanza: TOML local o strings centrales, un solo objeto.

Este módulo es el adaptador entre el mundo exterior (ficheros, entorno, SQLite
del Server) y `GovernanceConfiguration`. El dominio no sabe de dónde vino la
configuración; solo recibe reglas ya validadas.

Puertas de entrada estables, sin inventar ficheros nuevos: `budgets.toml` y
`policy.toml`. El schema v2 (`[meta]` + `[[rules]]`) convive con el formato
histórico (`[budgets]`, `[global] monthly`, `on_budget_exceeded`), que se
traduce a las mismas reglas y produce un warning de migración —nunca un error—
para que una instalación existente siga funcionando sin tocar nada.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from governance_ai.core.config_bundle import BundleRecoveryError, configuration_read_lock
from governance_ai.core.file_lock import LockTimeout
from governance_ai.core.platform import config_dir
from governance_ai.core.validation import FALSE_WORDS, TRUE_WORDS, parse_boolean
from governance_ai.governance.models import (
    Action, BudgetRule, Dimension, GovernanceConfiguration, Period, PolicyRule,
)

DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 3650
DEFAULT_UNIT_LIMIT = 50_000

#: Versiones del formato que este código sabe leer: 1 es el histórico
#: (`[budgets]`, `[global] monthly`) y 2 el actual (`[meta]` + `[[rules]]`).
SUPPORTED_SCHEMAS = {1, 2}

#: Nombre en TOML -> dimensión del dominio. ``prefix`` es el alias histórico de
#: proyecto porque los presupuestos por prefijo de ticket ya se llamaban así.
SCOPES = {
    "organization": Dimension.ORGANIZATION, "org": Dimension.ORGANIZATION,
    "global": Dimension.ORGANIZATION, "team": Dimension.TEAM,
    "project": Dimension.PROJECT, "prefix": Dimension.PROJECT,
    "epic": Dimension.EPIC, "ticket": Dimension.TICKET, "user": Dimension.USER,
    "model": Dimension.MODEL,
}

PERIODS = {period.value: period for period in Period}
ACTIONS = {action.value: action for action in Action}


def _decimal(value, field: str, errors: list[str]) -> Decimal | None:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        errors.append(f"{field}: '{value}' no es una cantidad válida")
        return None
    if not amount.is_finite():
        errors.append(f"{field}: una cantidad no finita no es válida")
        return None
    if amount < 0:
        errors.append(f"{field}: un límite negativo no significa nada")
        return None
    return amount


def _integer(value, field: str, errors: list[str], *, default: int = 0) -> int:
    """Entero de un TOML escrito a mano; un valor ilegible se cuenta, no explota.

    TOML ya distingue tipos, así que aquí solo llegan los descuidos: `priority =
    "alta"` en vez de `2`. Convertirlo con `int()` a pelo abortaba la
    composición del Agent, del panel o del Server con un `ValueError` en lugar
    de producir el `invalid_config` que el dominio sí sabe contar.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        errors.append(f"{field}: '{value}' es un booleano, se esperaba un entero")
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        errors.append(f"{field}: '{value}' no es un número entero")
        return default


#: Lo que se acepta como booleano escrito a mano. `bool("false")` es `True` en
#: Python, así que un despiste convertía una regla desactivada en activa.


def _boolean(value, field: str, errors: list[str], *, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text not in TRUE_WORDS and text not in FALSE_WORDS:
        errors.append(f"{field}: '{value}' no es un booleano (true o false)")
        return default
    return parse_boolean(text, default)


def _text(value, field: str, errors: list[str], *, default: str | None = None,
          empty_is_default: bool = True) -> str | None:
    """Texto de configuración sin convertir tablas/listas a claves operativas."""
    if value is None or (empty_is_default and value == ""):
        return default
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{field}: se esperaba texto no vacío")
        return default
    return value


def _timezone(name: str, errors: list[str]) -> str:
    """Zona IANA declarada por la organización, validada aquí y no al usarla.

    Se comprueba al parsear para que una zona imposible sea `invalid_config` —un
    estado que el dominio sabe contar— y no una excepción a mitad de un informe.
    ``UTC`` no se resuelve contra la base de datos: es el valor por defecto y
    debe funcionar aunque el sistema no traiga `tzdata`.
    """
    if name.upper() == "UTC":
        return name
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        errors.append(f"timezone: '{name}' no es una zona horaria conocida "
                      f"(nombre IANA como 'Europe/Madrid'; en un sistema sin "
                      f"base de datos de zonas hace falta el paquete tzdata)")
    return name


def _thresholds(value, rule_id: str, errors: list[str]) -> tuple[float, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        errors.append(f"{rule_id}: warn_at debe ser una lista de fracciones")
        return ()
    parsed = []
    for item in value:
        if isinstance(item, bool):
            errors.append(f"{rule_id}: warn_at '{item}' no es un número")
            continue
        try:
            fraction = float(item)
        except (TypeError, ValueError):
            errors.append(f"{rule_id}: warn_at '{item}' no es un número")
            continue
        if not 0 < fraction <= 1:
            errors.append(f"{rule_id}: warn_at {fraction} debe estar en (0, 1]")
            continue
        parsed.append(fraction)
    return tuple(sorted(parsed))


def _load_toml(text: str | None, label: str, errors: list[str]) -> dict:
    if text is None:
        return {}
    if not isinstance(text, str):
        errors.append(f"{label}: se esperaba texto TOML")
        return {}
    if not text.strip():
        return {}
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        errors.append(f"{label}: TOML inválido ({exc})")
        return {}


def _rules(document: dict, label: str, errors: list[str]) -> list:
    """Devuelve las reglas solo si la clave tiene la forma del TOML v2."""
    if "rules" not in document:
        return []
    value = document["rules"]
    if not isinstance(value, (list, tuple)):
        errors.append(f"{label} rules: se esperaba una lista de tablas")
        return []
    return value


def _read(path: str | os.PathLike | None, label: str,
          errors: list[str]) -> str | None:
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        errors.append(f"{label}: no se puede leer")
        return None


# --- presupuestos -----------------------------------------------------------
def _budget_rules_v2(document: dict, currency: str, errors: list[str]
                     ) -> list[BudgetRule]:
    rules: list[BudgetRule] = []
    for index, raw in enumerate(_rules(document, "budgets", errors)):
        if not isinstance(raw, dict):
            errors.append(f"budgets rules[{index}]: se esperaba una tabla")
            continue
        _unknown_keys(raw, {
            "id", "scope", "match", "period", "limit", "currency",
            "warn_at", "priority", "enabled",
        }, f"budgets rules[{index}]", errors)
        rule_id = _text(raw.get("id"), f"budgets rules[{index}].id", errors,
                        default=f"budget-{index}")
        scope_name = (_text(raw.get("scope"), f"{rule_id}: scope", errors,
                            default="ticket") or "ticket").lower()
        if scope_name not in SCOPES:
            errors.append(f"{rule_id}: scope '{scope_name}' desconocido")
            continue
        period_name = (_text(raw.get("period"), f"{rule_id}: period", errors,
                             default="monthly") or "monthly").lower()
        if period_name not in PERIODS:
            errors.append(f"{rule_id}: period '{period_name}' desconocido")
            continue
        limit = _decimal(raw.get("limit"), rule_id, errors)
        if limit is None:
            continue
        declared = (_text(raw.get("currency"), f"{rule_id}: currency", errors,
                          default=currency) or currency).strip().upper()
        invalid_reason = None
        if declared != currency:
            # Un despliegue tiene una moneda. `UsageRecord.cost` no lleva
            # ninguna y aquí no hay conversión, así que aceptar la regla sería
            # comparar unidades distintas y llamarlo presupuesto. Se conserva la
            # regla con su motivo para que el informe la nombre en vez de
            # hacerla desaparecer como si nadie vigilara ese gasto.
            invalid_reason = (f"moneda '{declared}' distinta de la del despliegue "
                              f"'{currency}'")
            errors.append(f"{rule_id}: {invalid_reason}; no hay conversión de divisa")
        dimension = SCOPES[scope_name]
        match = _text(raw.get("match"), f"{rule_id}: match", errors,
                      default="*") or "*"
        rules.append(BudgetRule(
            id=rule_id, dimension=dimension, limit=limit,
            period=PERIODS[period_name],
            match="*" if dimension is Dimension.ORGANIZATION else match,
            currency=declared, invalid_reason=invalid_reason,
            warn_at=_thresholds(raw.get("warn_at"), rule_id, errors),
            priority=_integer(raw.get("priority"), f"{rule_id}: priority", errors),
            enabled=_boolean(raw.get("enabled"), f"{rule_id}: enabled", errors),
        ))
    return rules


def _budget_rules_legacy(document: dict, currency: str, errors: list[str],
                         warnings: list[str]) -> list[BudgetRule]:
    """`[budgets]` por patrón y `[global] monthly`, tal y como se documentaron.

    Los presupuestos por patrón se evalúan sobre la ventana consultada, así que
    su periodo honesto es ``range`` y no ``monthly``: decir lo contrario haría
    creer que un `--days 7` compara contra un mes.
    """
    rules: list[BudgetRule] = []
    table = document.get("budgets")
    if table is not None and not isinstance(table, dict):
        errors.append("budgets: se esperaba una tabla")
        table = None
    if isinstance(table, dict) and table:
        warnings.append("budgets.toml usa [budgets]; migra a [[rules]] con schema = 2")
        for pattern, value in table.items():
            rule_id = f"legacy-budget-{pattern}"
            limit = _decimal(value, rule_id, errors)
            if limit is None:
                continue
            rules.append(BudgetRule(
                id=rule_id, dimension=Dimension.TICKET, limit=limit,
                period=Period.RANGE, match=str(pattern), currency=currency))
    global_table = document.get("global")
    if global_table is not None and not isinstance(global_table, dict):
        errors.append("global: se esperaba una tabla")
        global_table = None
    monthly = global_table.get("monthly") if isinstance(global_table, dict) else None
    if monthly is not None:
        warnings.append("budgets.toml usa [global] monthly; migra a una regla "
                        "scope = \"organization\"")
        limit = _decimal(monthly, "legacy-global-monthly", errors)
        if limit is not None:
            rules.append(BudgetRule(
                id="legacy-global-monthly", dimension=Dimension.ORGANIZATION,
                limit=limit, period=Period.MONTHLY, match="*", currency=currency))
    return rules


# --- políticas --------------------------------------------------------------
def _policy_rules_v2(document: dict, errors: list[str]) -> list[PolicyRule]:
    rules: list[PolicyRule] = []
    for index, raw in enumerate(_rules(document, "policy", errors)):
        if not isinstance(raw, dict):
            errors.append(f"policy rules[{index}]: se esperaba una tabla")
            continue
        _unknown_keys(raw, {
            "id", "action", "when", "scope", "match", "downgrade_model",
            "downgrade_model_claude", "downgrade_model_codex", "priority", "enabled",
        }, f"policy rules[{index}]", errors)
        rule_id = _text(raw.get("id"), f"policy rules[{index}].id", errors,
                        default=f"policy-{index}")
        action_name = (_text(raw.get("action"), f"{rule_id}: action", errors,
                             default="") or "").lower()
        if action_name not in ACTIONS:
            errors.append(f"{rule_id}: action '{action_name}' desconocida")
            continue
        scope_name = (_text(raw.get("scope"), f"{rule_id}: scope", errors,
                            default="ticket") or "ticket").lower()
        if scope_name not in SCOPES:
            errors.append(f"{rule_id}: scope '{scope_name}' desconocido")
            continue
        when = _text(raw.get("when"), f"{rule_id}: when", errors,
                     default="budget_exceeded") or "budget_exceeded"
        match = _text(raw.get("match"), f"{rule_id}: match", errors,
                      default="*") or "*"
        generic_model = raw.get("downgrade_model")
        claude_model = (raw["downgrade_model_claude"]
                        if "downgrade_model_claude" in raw else generic_model)
        codex_model = (raw["downgrade_model_codex"]
                       if "downgrade_model_codex" in raw else generic_model)
        rules.append(PolicyRule(
            id=rule_id, action=ACTIONS[action_name],
            when=when, dimension=SCOPES[scope_name], match=match,
            downgrade_model_claude=_text(
                claude_model, f"{rule_id}: downgrade_model_claude", errors),
            downgrade_model_codex=_text(
                codex_model, f"{rule_id}: downgrade_model_codex", errors),
            priority=_integer(raw.get("priority"), f"{rule_id}: priority", errors),
            enabled=_boolean(raw.get("enabled"), f"{rule_id}: enabled", errors),
        ))
    return rules


def _policy_rules_legacy(document: dict, errors: list[str],
                         warnings: list[str]) -> list[PolicyRule]:
    action_name = (_text(document.get("on_budget_exceeded"),
                         "on_budget_exceeded", errors, default="") or "").lower()
    if not action_name:
        return []
    warnings.append("policy.toml usa on_budget_exceeded; migra a [[rules]] con "
                    "schema = 2")
    if action_name not in ACTIONS:
        errors.append(f"on_budget_exceeded: acción '{action_name}' desconocida")
        return []
    generic = _text(document.get("downgrade_model"),
                    "downgrade_model", errors)
    return [PolicyRule(
        id="legacy-on-budget-exceeded", action=ACTIONS[action_name],
        when="budget_exceeded", dimension=Dimension.TICKET, match="*",
        downgrade_model_claude=_text(document.get("downgrade_model_claude"),
                                     "downgrade_model_claude", errors) or generic,
        downgrade_model_codex=_text(document.get("downgrade_model_codex"),
                                    "downgrade_model_codex", errors) or generic,
    )]


# --- validación cruzada -----------------------------------------------------
def _detect_duplicates(rules, kind: str, errors: list[str]) -> None:
    seen: dict[str, int] = {}
    for rule in rules:
        seen[rule.id] = seen.get(rule.id, 0) + 1
    for rule_id, count in seen.items():
        if count > 1:
            errors.append(f"{kind}: el id '{rule_id}' está repetido {count} veces")


def _detect_ambiguous(rules, kind: str, errors: list[str]) -> None:
    """Un empate de igual scope, patrón y prioridad es un error de configuración.

    Se detecta al validar, no durante una sesión: nadie debe descubrir que su
    política es ambigua cuando ya está intentando arrancar un CLI.
    """
    groups: dict[tuple, list] = {}
    for rule in rules:
        if not rule.enabled:
            continue
        groups.setdefault(
            (rule.dimension, rule.match, rule.priority), []).append(rule)
    for (dimension, match, priority), group in groups.items():
        if len(group) < 2:
            continue
        distinct = {getattr(rule, "limit", None) or getattr(rule, "action", None)
                    for rule in group}
        if len(distinct) > 1:
            ids = ", ".join(sorted(rule.id for rule in group))
            errors.append(
                f"{kind}: empate ambiguo en {dimension.value}/{match} "
                f"prioridad {priority} entre {ids}")


def _unknown_keys(document: object, allowed: set[str], label: str,
                  errors: list[str]) -> None:
    if not isinstance(document, dict):
        return
    for key in sorted(set(document) - allowed):
        errors.append(f"{label}: clave desconocida '{key}'")


def parse(budgets_toml: str | None = None, policy_toml: str | None = None, *,
          monthly_unit_limit: int | None = None) -> GovernanceConfiguration:
    """Construye la configuración validada desde los dos TOML, vengan de donde vengan."""
    warnings: list[str] = []
    errors: list[str] = []

    budgets_doc = _load_toml(budgets_toml, "budgets.toml", errors)
    policy_doc = _load_toml(policy_toml, "policy.toml", errors)

    _unknown_keys(budgets_doc, {"meta", "rules", "budgets", "global"},
                  "budgets.toml", errors)
    _unknown_keys(policy_doc, {
        "meta", "rules", "on_budget_exceeded", "downgrade_model",
        "downgrade_model_claude", "downgrade_model_codex", "backend_failure",
        # Alias vacío tolerado por el portal histórico. No define reglas y no
        # se acepta ninguna clave dentro: la configuración efectiva sigue
        # siendo exclusivamente `policy.toml` en su formato documentado.
        "policies",
    }, "policy.toml", errors)
    _unknown_keys(budgets_doc.get("meta"), {
        "schema", "currency", "timezone", "monthly_unit_limit", "approved_models",
    }, "budgets.toml meta", errors)
    _unknown_keys(policy_doc.get("meta"), {
        "schema", "backend_failure", "approved_models",
    }, "policy.toml meta", errors)
    legacy_policies = policy_doc.get("policies")
    if legacy_policies is not None and not isinstance(legacy_policies, dict):
        errors.append("policy.toml policies: se esperaba una tabla")
    else:
        _unknown_keys(legacy_policies, set(),
                      "policy.toml policies", errors)
    _unknown_keys(budgets_doc.get("global"), {"monthly"},
                  "budgets.toml global", errors)

    raw_meta = budgets_doc.get("meta")
    if raw_meta is not None and not isinstance(raw_meta, dict):
        errors.append("budgets.toml meta: se esperaba una tabla")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    raw_policy_meta = policy_doc.get("meta")
    if raw_policy_meta is not None and not isinstance(raw_policy_meta, dict):
        errors.append("policy.toml meta: se esperaba una tabla")
    policy_meta = raw_policy_meta if isinstance(raw_policy_meta, dict) else {}
    #: Una sola moneda por despliegue, normalizada una vez: el resto del sistema
    #: la compara por igualdad y nadie convierte.
    currency = (_text(meta.get("currency"), "currency", errors,
                      default="USD") or "USD").strip().upper() or "USD"
    timezone_name = _timezone(
        _text(meta.get("timezone"), "timezone", errors, default="UTC") or "UTC",
        errors)
    schemas = []
    for label, section in (("budgets.toml", meta), ("policy.toml", policy_meta)):
        if "schema" not in section:
            continue
        version = _integer(section["schema"], f"{label} schema", errors, default=1)
        schemas.append(version)
        if version not in SUPPORTED_SCHEMAS:
            errors.append(f"{label} schema: '{version}' no está soportado "
                          f"(admitidos: {', '.join(str(v) for v in sorted(SUPPORTED_SCHEMAS))})")
    # Conserva la precedencia histórica del valor informativo, validando ambos.
    schema = schemas[0] if schemas else 1

    budget_rules = _budget_rules_v2(budgets_doc, currency, errors)
    budget_rules += _budget_rules_legacy(budgets_doc, currency, errors, warnings)
    policy_rules = _policy_rules_v2(policy_doc, errors)
    policy_rules += _policy_rules_legacy(policy_doc, errors, warnings)

    _detect_duplicates(budget_rules, "budgets.toml", errors)
    _detect_duplicates(policy_rules, "policy.toml", errors)
    _detect_ambiguous(budget_rules, "budgets.toml", errors)
    _detect_ambiguous(policy_rules, "policy.toml", errors)

    failure_raw = (policy_meta["backend_failure"]
                   if "backend_failure" in policy_meta
                   else policy_doc.get("backend_failure"))
    failure_name = (_text(failure_raw, "backend_failure", errors,
                          default="warn") or "warn").lower()
    if failure_name not in {"warn", "block"}:
        errors.append(f"backend_failure: '{failure_name}' debe ser warn o block")
        failure_name = "warn"

    if "approved_models" in meta:
        approved = meta["approved_models"]
    elif "approved_models" in policy_meta:
        approved = policy_meta["approved_models"]
    else:
        approved = ()
    if isinstance(approved, str):
        approved = [approved]
    elif not isinstance(approved, (list, tuple)):
        errors.append("approved_models: se esperaba una lista de textos")
        approved = ()
    approved_text: list[str] = []
    for index, model in enumerate(approved):
        parsed_model = _text(model, f"approved_models[{index}]", errors,
                             empty_is_default=False)
        if parsed_model is not None:
            approved_text.append(parsed_model)

    if monthly_unit_limit is None:
        limit_raw = (meta["monthly_unit_limit"]
                     if "monthly_unit_limit" in meta else DEFAULT_UNIT_LIMIT)
    else:
        limit_raw = monthly_unit_limit
    limit = _integer(limit_raw, "monthly_unit_limit", errors,
                     default=DEFAULT_UNIT_LIMIT)
    if limit <= 0:
        errors.append("monthly_unit_limit: debe ser un entero positivo")

    return GovernanceConfiguration(
        budgets=tuple(budget_rules), policies=tuple(policy_rules),
        currency=currency, timezone_name=timezone_name,
        monthly_unit_limit=max(0, limit),
        approved_models=tuple(approved_text),
        backend_failure=ACTIONS[failure_name], schema=schema,
        warnings=tuple(warnings), errors=tuple(errors),
    )


def budgets_path() -> Path:
    return Path(os.environ.get("GOVAI_BUDGETS", str(config_dir() / "budgets.toml")))


def policy_path() -> Path:
    return Path(os.environ.get("GOVAI_POLICY", str(config_dir() / "policy.toml")))


def monthly_unit_limit() -> int:
    """Límite configurable; el default conservador no sustituye el contrato real."""
    raw = os.environ.get("GOVAI_LANGFUSE_MONTHLY_UNIT_LIMIT",
                         str(DEFAULT_UNIT_LIMIT))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


class LocalConfigurationSource:
    """`ConfigurationSource` sobre los TOML del usuario.

    Relee en cada ``load``: el operador edita `budgets.toml` y la siguiente
    consulta ya usa el valor nuevo, sin reiniciar el panel.
    """

    def __init__(self, budgets: str | os.PathLike | None = None,
                 policy: str | os.PathLike | None = None) -> None:
        self._budgets = budgets
        self._policy = policy

    def load(self) -> GovernanceConfiguration:
        read_errors: list[str] = []
        budgets_file = Path(self._budgets or budgets_path())
        policy_file = Path(self._policy or policy_path())
        try:
            with configuration_read_lock([budgets_file, policy_file]):
                budgets = _read(budgets_file, "budgets.toml", read_errors)
                policy = _read(policy_file, "policy.toml", read_errors)
        except (BundleRecoveryError, LockTimeout) as exc:
            # No interpretar una lectura parcial como una política válida.
            budgets = None
            policy = None
            read_errors.append(str(exc))
        configuration = parse(budgets, policy, monthly_unit_limit=monthly_unit_limit())
        if read_errors:
            return replace(configuration,
                           errors=(*configuration.errors, *read_errors))
        return configuration


class CentralConfigurationSource:
    """`ConfigurationSource` sobre los strings que el Server guarda en SQLite.

    Un valor central vacío enmascara deliberadamente el fichero local: si la
    organización dice "sin presupuestos", el TOML del desarrollador no debe
    colarse por detrás.
    """

    def __init__(self, budgets_toml: str | None, policy_toml: str | None = None,
                 *, monthly_unit_limit: int | None = None) -> None:
        self._budgets_toml = budgets_toml
        self._policy_toml = policy_toml
        self._limit = monthly_unit_limit

    def load(self) -> GovernanceConfiguration:
        return parse(self._budgets_toml, self._policy_toml,
                     monthly_unit_limit=self._limit)


def validate_bundle_section(
    name: str,
    value: str,
    *,
    budgets: str = "",
    policy: str = "",
) -> None:
    """Valida semánticamente una sección individual de la configuración central.

    Lanza ValueError si la sección o su contenido no son válidos.
    """
    if name in {"identities", "teams"}:
        from governance_ai.core.validation import validate_mapping_toml
        validate_mapping_toml(value, name)
    elif name == "providers":
        from governance_ai.providers.dispatcher import parse_providers
        parse_providers(value)
    elif name == "outcomes":
        from governance_ai.providers.outcome_config import parse_outcome_config
        parse_outcome_config(value)
    elif name in {"budgets", "policy"}:
        b = value if name == "budgets" else budgets
        p = value if name == "policy" else policy
        res = parse(b, p)
        if res.errors:
            raise ValueError("; ".join(res.errors))
    else:
        raise ValueError(f"unknown configuration section: {name}")


__all__ = [
    "CentralConfigurationSource", "DEFAULT_UNIT_LIMIT", "LocalConfigurationSource",
    "budgets_path", "monthly_unit_limit", "parse", "policy_path",
    "validate_bundle_section",
]
