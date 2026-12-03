#!/usr/bin/env python3
"""Local governance panel: all user-facing developer workflows in one place.

Sirve en 127.0.0.1 (nunca expuesto a la red). Las operaciones propias usan la
API Python compartida y las integraciones reales configuradas.

Uso:
    govai ui serve                 # http://127.0.0.1:4390
    GOVAI_UI_PORT=4400 govai ui serve
"""
import html
import json
import os
import pathlib
import re
import secrets
import subprocess
import urllib.parse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_ROOT = pathlib.Path(__file__).resolve().parents[2]
# Capture deployment overrides before imports that load the private env file.
_HIERARCHY_OVERRIDES = {key: value for key, value in os.environ.items()
                        if key.startswith("GOVAI_HIERARCHY_")}
_LANGFUSE_OVERRIDES = {key: value for key, value in os.environ.items()
                       if key.startswith("GOVAI_LANGFUSE_")}
_PROXY_OVERRIDES = {key: value for key, value in os.environ.items() if key.startswith("PROXY_")}
_WEBHOOK_OVERRIDES = {key: value for key, value in os.environ.items() if key == "GOVAI_WEBHOOK_TIMEOUT"}
_WRITEBACK_OVERRIDES = {key: value for key, value in os.environ.items() if key.startswith("GOVAI_WRITEBACK_")}
_PULL_OVERRIDES = {key: value for key, value in os.environ.items() if key.startswith("GOVAI_CONFIG_PULL_")}
_EXECUTION_OVERRIDES = {key: value for key, value in os.environ.items()
                        if key in {"GOVAI_UI_COMMAND_TIMEOUT", "GOVAI_GOVERNANCE_WINDOW_DAYS", "GOVAI_LOCK_TIMEOUT"}}
from governance_ai.core.i18n import detect, t
from governance_ai.core.config_bundle import BundleRecoveryError, publication
from governance_ai.core.platform import (
    apply_env_file, config_dir, decode_process_output,
    find_powershell, is_windows, langfuse_host, ticket_id,
    load_env, upsert_env,
)
# Load configuration explicitly before importing its consumers. Service managers
# need not parse this file or turn its saved values into deployment overrides.
ENV_FILE = config_dir() / "env"
apply_env_file(ENV_FILE)
from governance_ai.core.validation import (
    InvalidConfiguration,
    credential_state,
    port_from_env,
    positive_float_env, positive_int_env,
    validate_port,
    tokens_match,
)
from governance_ai import config_sync, diagnostics
from governance_ai.core import governance_config, file_lock
from governance_ai.langfuse import backend
from governance_ai.core import proxy_config as proxy
from governance_ai.providers import (
    DEFAULT_WRITEBACK_TIMEOUT, DEFAULT_WRITEBACK_PAGE_SIZE, DEFAULT_WRITEBACK_MAX_PAGES,
    dispatcher, jira, jira_hierarchy, trello,
)
from governance_ai.providers.jira_outcomes import JiraOutcomeSource, DEFAULT_JIRA_STATUS_MAP
from governance_ai.providers.trello_outcomes import (
    TrelloOutcomeSource, DEFAULT_TRELLO_LIST_MAP, parse_board_map,
)
from governance_ai.providers.outcome_config import parse_inline_stage_mapping, parse_outcome_config
from governance_ai.providers.outcomes import (
    CombinedOutcomeSource, FailedOutcomeSource, configured_outcome_sources_dict,
)
from governance_ai.governance.outcome_health import inspect_outcome_source
from governance_ai.governance.models import OutcomeQuery
from governance_ai.governance import serialization
from governance_ai.governance.models import (BaselineConfig, BaselineKind,
    BaselineMetric, CohortThresholds, MISSING, Dimension, LaunchContext, Scope)
from governance_ai.reporting import checks, costs, governance_views as views, pilot, weekly
from governance_ai.reporting.capture import capture_run
from governance_ai.web import (
    FormBodyError, FormBodyTooLarge, QueryParameterError,
    alert_callout, asset_response, card as shared_card, data_table as shared_table,
    kpi_grid as shared_kpis, query_param_dimension, query_param_identity,
    query_param_int, read_form_params, reject_duplicate_params,
    render_shell, send_http_json, send_http_redirect, send_http_response,
    sparkline_points, status_badge as shared_badge,
)

DEFAULT_UI_COMMAND_TIMEOUT = 60.0
LOCK_SETTINGS = {
    "GOVAI_LOCK_TIMEOUT": (file_lock.DEFAULT_TIMEOUT, "srv.lock_timeout", file_lock.timeout_value),
}
COMMAND_SETTINGS = {
    "GOVAI_UI_COMMAND_TIMEOUT": (DEFAULT_UI_COMMAND_TIMEOUT, "ui.command_timeout", positive_float_env),
}
GOVERNANCE_SETTINGS = {
    "GOVAI_GOVERNANCE_WINDOW_DAYS": (governance_config.DEFAULT_WINDOW_DAYS, "ui.governance_window_days",
                                     partial(positive_int_env, maximum=governance_config.MAX_WINDOW_DAYS)),
}
HIERARCHY_SETTINGS = {
    "GOVAI_HIERARCHY_TIMEOUT": (jira_hierarchy.JIRA_TIMEOUT, "ui.hierarchy_timeout", positive_float_env),
    "GOVAI_HIERARCHY_CACHE_TTL_SECONDS": (jira_hierarchy.TTL, "ui.hierarchy_ttl", positive_float_env),
    "GOVAI_HIERARCHY_CACHE_MAX_ENTRIES": (jira_hierarchy.DEFAULT_CACHE_MAX_ENTRIES, "ui.hierarchy_entries", positive_int_env),
}
LANGFUSE_SETTINGS = {
    key: (default, "ui." + key.lower(), partial(validator, **options))
    for key, (default, validator, options) in backend.TRANSPORT_SETTINGS.items()
}
PROXY_SETTINGS = {
    key: (default, "ui." + key.lower(), partial(validator, **options))
    for key, (default, validator, options) in proxy.TRANSPORT_SETTINGS.items()
}
PULL_SETTINGS = {
    key: (default, "ui." + key.lower(), partial(validator, **options))
    for key, (default, validator, options) in config_sync.PULL_SETTINGS.items()
}
WEBHOOK_SETTINGS = {
    "GOVAI_WEBHOOK_TIMEOUT": (pilot.DEFAULT_WEBHOOK_TIMEOUT, "srv.webhook_timeout", positive_float_env),
}
WRITEBACK_SETTINGS = {
    "GOVAI_WRITEBACK_TIMEOUT": (DEFAULT_WRITEBACK_TIMEOUT, "srv.writeback_timeout", positive_float_env),
    "GOVAI_WRITEBACK_PAGE_SIZE": (DEFAULT_WRITEBACK_PAGE_SIZE, "srv.writeback_page_size", partial(positive_int_env, maximum=100)),
    "GOVAI_WRITEBACK_MAX_PAGES": (DEFAULT_WRITEBACK_MAX_PAGES, "srv.writeback_max_pages", partial(positive_int_env, maximum=1000)),
}

# This token is scoped to one local UI process and is never accepted from a URL.
_CSRF_TOKEN = secrets.token_urlsafe(32)
MUTATING_ACTIONS = frozenset({
    "jira-sync", "jira-force", "trello-sync", "trello-force",
    "dispatch-real", "pilot-daily", "cache", "hierarchy-settings", "langfuse-settings", "proxy-settings",
    "webhook-settings",
    "writeback-settings",
    "pull-settings", "command-settings", "governance-settings", "lock-settings",
})
SYNC_CONFIRM_ACTIONS = frozenset({
    "jira-sync", "jira-force", "trello-sync", "trello-force", "dispatch-real",
})
PORT = port_from_env("GOVAI_UI_PORT", 4390, allow_zero=True)


_credential_state = credential_state


def _env_value_present(key):
    value = os.environ.get(key)
    return isinstance(value, str) and bool(value.strip())


_decode_subprocess = decode_process_output


def run(cmd, timeout=None):
    try:
        if timeout is None:
            timeout = positive_float_env("GOVAI_UI_COMMAND_TIMEOUT", DEFAULT_UI_COMMAND_TIMEOUT)
        child_env = dict(os.environ)
        runtime_paths = [str(APP_ROOT / "src"), str(APP_ROOT)]
        if child_env.get("PYTHONPATH"):
            runtime_paths.append(child_env["PYTHONPATH"])
        child_env["PYTHONPATH"] = os.pathsep.join(runtime_paths)
        # Sin text=True: en Windows, doctor.ps1 y otros emiten cp1252 y
        # el decoder UTF-8 de subprocess deja stdout=None (UnicodeDecodeError
        # en el reader thread) y el panel devolvía "NoneType + str".
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, env=child_env)
        stdout = _decode_subprocess(r.stdout)
        stderr = _decode_subprocess(r.stderr)
        out = (stdout + (("\n" + stderr) if stderr.strip() else "")).strip()
        return r.returncode, out or "(sin salida)"
    except subprocess.TimeoutExpired:
        return 124, f"timeout tras {timeout}s"
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


def capture_main(function, argv=None):
    """Capture a legacy-shaped module main without crossing a process boundary."""
    return capture_run(function, list(argv or []), empty_fallback="(sin salida)")


def powershell(*args):
    executable = find_powershell() or "powershell"
    return [executable, "-NoProfile", *map(str, args)]


def windows_ticket(_q):
    return 0, ticket_id()


def windows_service(_q):
    return run(powershell(APP_ROOT / "installers/windows/install.ps1", "-Action", "status"))


def _q(q, key, default=""):
    val = q.get(key, default)
    if isinstance(val, (list, tuple)):
        return val[0] if val else default
    return str(val) if val is not None else default


InvalidLocalQuery = QueryParameterError


def _positive_query_int(q, name: str, default: int, maximum: int) -> int:
    return query_param_int(q, name, default, maximum, error_factory=InvalidLocalQuery)


def _days(q, default="30", maximum=365) -> int:
    return _positive_query_int(q, "days", int(default), maximum)


def _dimension(q, default=Dimension.TICKET):
    return query_param_dimension(q, views.DIMENSIONS, default, error_factory=InvalidLocalQuery)


def _reject_duplicate_query_values(q) -> None:
    reject_duplicate_params(q, error_factory=InvalidLocalQuery)


def _identity_query(q, name: str, default="") -> str:
    """Read an exact identity without silently changing its meaning."""
    return query_param_identity(q, name, default, error_factory=InvalidLocalQuery)


def _lang(q) -> str:
    return detect(_q(q, "lang", ""))


def run_budget(q):
    """Presupuestos leídos del dominio, no capturando la stdout de otro main.

    El panel y el Server evaluaban lo mismo por caminos distintos y podían
    discrepar; ahora comparten `GovernanceService` y solo difieren en el render.
    """
    lang = _lang(q)
    ticket = _identity_query(q, "ticket")
    service = views.service()
    configuration = service.configuration
    if not configuration.budgets and configuration.valid:
        return 0, t("cli.no_budgets_file", lang)
    report = service.budget_report(views.query(days=_days(q)),
                                   [ticket] if ticket else None,
                                   missing_label=MISSING)
    if report.degraded:
        # No comprobable no es cero: un panel en verde por un backend caído
        # es peor que un panel que reconoce que no pudo mirar.
        return 1, views.unverifiable(report.degraded_reason, lang)
    lines = views.budget_lines(report, lang)
    return (1 if report.exceeded else 0), "\n".join(lines) or t("srv.no_data", lang)


def run_governance(q):
    """Cockpit local: gasto medido, presupuestos, incumplimientos y reglas."""
    lang = _lang(q)
    service = views.service()
    query = views.query(days=_days(q), dimension=_dimension(q))
    snapshot = service.snapshot(query)
    if snapshot.degraded:
        return 1, views.unverifiable(snapshot.degraded_reason, lang)
    blocks = [views.spend_line(snapshot, query, lang),
              views.budget_text(service, days=_days(q), lang=lang),
              t("gov.violations", lang) + ":\n"
              + "\n".join(views.violation_lines(snapshot, lang)),
              t("gov.rules", lang) + ":\n" + "\n".join(views.rule_lines(service, lang))]
    if not service.configuration.valid:
        blocks.insert(0, t("gov.config_errors", lang) + ":\n"
                      + "\n".join(service.configuration.errors))
    return (0 if service.configuration.valid else 1), "\n\n".join(blocks)


def run_governance_json(q):
    """El mismo snapshot en el formato estable que consumen otras herramientas."""
    service = views.service()
    snapshot = service.snapshot(views.query(
        days=_days(q), dimension=_dimension(q)))
    payload = serialization.snapshot_dict(snapshot)
    return (1 if snapshot.degraded else 0), json.dumps(payload, ensure_ascii=False,
                                                       indent=2)


def run_governance_explain(q):
    """Qué decisión recibiría esta sesión y por qué. No lanza nada ni audita."""
    ticket = _identity_query(q, "ticket") or ticket_id() or ""
    cli = _q(q, "cli", "claude").strip()
    if "cli" in q and not cli:
        raise InvalidLocalQuery("cli", "must be claude or codex")
    if cli not in ("claude", "codex"):
        raise InvalidLocalQuery("cli", "must be claude or codex")
    model = _q(q, "model").strip() or None
    context = LaunchContext(
        cli=cli,
        scope=Scope(ticket=ticket or None,
                    project=ticket.split("-", 1)[0] if "-" in ticket else None,
                    user=_identity_query(q, "user") or None,
                    model=model),
        interactive=False, requested_model=model)
    decision = views.service().evaluate(context, days=_days(q))
    return 0, "\n".join(views.decision_lines(decision))


def run_hierarchy(q):
    ticket = _identity_query(q, "ticket") or ticket_id() or "GOV-1"
    try:
        return 0, jira_hierarchy.format_attributes(ticket) or "(sin jerarquía)"
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def run_dispatch(q, dry: bool):
    days = _positive_query_int(q, "days", 30, 365)
    try:
        return dispatcher.run(days=days, dry_run=dry, emit=None)
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def run_cost(q):
    ticket = _identity_query(q, "ticket")
    args = ([ticket] if ticket else [])
    args += ["--days", str(_positive_query_int(q, "days", 30, 365))]
    mode = _q(q, "mode")
    if "mode" in q and mode not in ("user", "team", "epic", "model"):
        raise InvalidLocalQuery("mode", "unknown cost dimension")
    if mode in ("user", "team", "epic", "model"):
        args.append(f"--by-{mode}")
    if _q(q, "csv") == "1":
        args.append("--csv")
    return costs.capture(args)


def run_provider(module, q, *, dry=False, force=False, days=None):
    actual_days = days if days is not None else _positive_query_int(q, "days", 30, 365)
    args = ["--days", str(actual_days)]
    if dry:
        args.append("--dry-run")
    if force:
        args.append("--force")
    if "prefixes" in q:
        args.extend(["--prefixes", _q(q, "prefixes")])
    return capture_main(module.main, args)


def run_cache(q):
    return costs.capture(["--cache", "--days",
                          str(_positive_query_int(q, "days", 30, 365))])


def run_outcome_health(q):
    """Preview read-only: no comments, fields or cards are modified."""
    lang = _q(q, "lang", "es")
    requested = _q(q, "provider", "all").lower()
    if requested not in {"all", "jira", "trello"}:
        raise InvalidLocalQuery("provider", "must be all, jira, or trello")
    now = datetime.now(timezone.utc)
    query = OutcomeQuery(start=now - timedelta(days=_days(q)), end=now)
    saved_cfg, saved_error = _read_local_outcome_config()
    if saved_error and not any(key in q for key in (
            "jira_mapping", "trello_mapping", "jira_sprint", "jira_epic",
            "jira_estimate", "trello_epic", "trello_estimate")):
        return 1, t("ui.health_invalid_config", lang).format(error=saved_error)

    def configured_value(query_key, config_value, env_key, default=""):
        if query_key in q:
            return _q(q, query_key)
        if saved_cfg is not None:
            return config_value
        return os.environ.get(env_key, default)

    try:
        if "jira_mapping" in q:
            jira_mapping = parse_inline_stage_mapping(_q(q, "jira_mapping"))
        else:
            jira_mapping = (saved_cfg.jira_status_map if saved_cfg is not None
                            else parse_inline_stage_mapping(
                                os.environ.get("JIRA_STATUS_MAP", "")))
        if "trello_mapping" in q:
            trello_mapping = parse_inline_stage_mapping(_q(q, "trello_mapping"))
        else:
            trello_mapping = (saved_cfg.trello_list_map if saved_cfg is not None
                              else parse_inline_stage_mapping(
                                  os.environ.get("TRELLO_LIST_MAP", "")))
    except ValueError as exc:
        return 1, t("ui.health_invalid_config", lang).format(error=str(exc))
    transport_config = saved_cfg or parse_outcome_config("")
    candidates = []
    if requested in ("all", "jira"):
        configured, missing = _credential_state(
            ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"))
        if missing:
            jira_source = FailedOutcomeSource(
                t("ui.jira_credentials_incomplete", lang).format(
                    missing=", ".join(missing)))
        elif configured:
            jira_source = JiraOutcomeSource(
                status_mapping=jira_mapping or None,
                sprint_field=configured_value(
                    "jira_sprint", saved_cfg.jira_sprint_field if saved_cfg else "",
                    "JIRA_SPRINT_FIELD", "customfield_10020"),
                epic_field=configured_value(
                    "jira_epic", saved_cfg.jira_epic_field if saved_cfg else "",
                    "JIRA_EPIC_FIELD", "customfield_10014"),
                estimate_field=configured_value(
                    "jira_estimate", saved_cfg.jira_estimate_field if saved_cfg else "",
                    "JIRA_ESTIMATE_FIELD"),
                **transport_config.transport_options)
        else:
            jira_source = None
        candidates.append(("Jira", jira_source))
    if requested in ("all", "trello"):
        configured, missing = _credential_state(
            ("TRELLO_KEY", "TRELLO_TOKEN", "TRELLO_BOARD_MAP"))
        if missing:
            trello_source = FailedOutcomeSource(
                t("ui.trello_credentials_incomplete", lang).format(
                    missing=", ".join(missing)))
        elif configured:
            try:
                trello_source = TrelloOutcomeSource(
                    list_mapping=trello_mapping or None,
                    epic_label_prefix=configured_value(
                        "trello_epic", saved_cfg.trello_epic_label_prefix if saved_cfg else "",
                        "TRELLO_EPIC_LABEL_PREFIX"),
                    estimate_custom_field=configured_value(
                        "trello_estimate", saved_cfg.trello_estimate_custom_field if saved_cfg else "",
                        "TRELLO_ESTIMATE_CUSTOM_FIELD"),
                    **transport_config.transport_options)
            except ValueError as exc:
                return 1, t("ui.health_invalid_config", lang).format(error=str(exc))
        else:
            trello_source = None
        candidates.append(("Trello", trello_source))
    lines, failed = [], False
    for name, source in candidates:
        lines.append(f"== {name} ==")
        if source is None:
            failed = True
            lines.append(t("ui.health_not_configured", lang))
            continue
        health = inspect_outcome_source(name.lower(), source, query)
        if health.degraded:
            failed = True
            message_key = ("ui.health_invalid_config"
                           if not health.configured else "ui.health_unavailable")
            lines.append(t(message_key, lang).format(
                error=health.error or ""))
            continue
        item_ratio = health.coverage.item_ratio
        transition_ratio = health.coverage.transition_ratio
        def field_ratio(field):
            ratio = health.field_coverage.ratio(field)
            return "N/A" if ratio is None else f"{ratio:.0%}"
        lines.extend([
            t("ui.health_items", lang).format(
                total=health.total_items or 0,
                completed=health.completed_items or 0),
            t("ui.health_mapping", lang).format(
                items=f"{item_ratio:.0%}" if item_ratio is not None else "N/A",
                transitions=(f"{transition_ratio:.0%}"
                             if transition_ratio is not None else "N/A")),
            t("ui.health_freshness", lang).format(
                timestamp=(health.freshness.isoformat() if health.freshness
                           else t("ui.no_data", lang))),
            t("ui.health_fields", lang).format(fields=", ".join(
                f"{field} {count}/{health.field_coverage.total_items} ({field_ratio(field)})"
                for field, count in health.field_coverage.populated) or t("ui.no_data", lang)),
        ])
    return (1 if failed else 0), "\n".join(lines)


def run_runtime_settings(query, settings, overrides, saved_key):
    updates = {}
    for key, (default, _label, validator) in settings.items():
        if key not in query:
            continue
        if key in overrides:
            raise InvalidLocalQuery(key, "environment override")
        try:
            updates[key] = str(validator(key, default, env={key: query[key][0]}))
        except ValueError as exc:
            raise InvalidLocalQuery(key, "invalid number") from exc
    if not updates:
        raise InvalidLocalQuery("settings", "empty update")
    try:
        with publication(ENV_FILE.parent):
            load_env(ENV_FILE, strict=True)
            upsert_env(ENV_FILE, updates)
    except (OSError, ValueError, BundleRecoveryError) as exc:
        raise InvalidConfiguration(t("ui.hierarchy_write_failed")) from exc
    return 0, t(saved_key, detect(query.get("lang", [""])[0]))


def run_hierarchy_settings(query):
    return run_runtime_settings(query, HIERARCHY_SETTINGS, _HIERARCHY_OVERRIDES, "ui.hierarchy_saved")


def run_langfuse_settings(query):
    return run_runtime_settings(query, LANGFUSE_SETTINGS, _LANGFUSE_OVERRIDES, "ui.langfuse_saved")


def run_proxy_settings(query):
    return run_runtime_settings(query, PROXY_SETTINGS, _PROXY_OVERRIDES, "ui.proxy_saved")


ACTIONS = {
    "lock-settings": lambda q: run_runtime_settings(q, LOCK_SETTINGS, _EXECUTION_OVERRIDES, "ui.lock_saved"),
    "command-settings": lambda q: run_runtime_settings(q, COMMAND_SETTINGS, _EXECUTION_OVERRIDES, "ui.command_saved"),
    "governance-settings": lambda q: run_runtime_settings(q, GOVERNANCE_SETTINGS, _EXECUTION_OVERRIDES, "ui.hierarchy_saved"),
    "pull-settings": lambda q: run_runtime_settings(q, PULL_SETTINGS, _PULL_OVERRIDES, "ui.pull_saved"),
    "writeback-settings": lambda q: run_runtime_settings(q, WRITEBACK_SETTINGS, _WRITEBACK_OVERRIDES, "ui.writeback_saved"),
    "webhook-settings": lambda q: run_runtime_settings(q, WEBHOOK_SETTINGS, _WEBHOOK_OVERRIDES, "ui.webhook_saved"),
    "proxy-settings": run_proxy_settings,
    "langfuse-settings": run_langfuse_settings,
    "hierarchy-settings": run_hierarchy_settings,
    "guide": lambda q: (0, quickstart_guide(_q(q, "lang", "es"), _q(q, "mode"))),
    "claude-guide": lambda q: (0, claude_guide(_q(q, "lang", "es"))),
    "codex-guide": lambda q: (0, codex_guide(_q(q, "lang", "es"))),
    "doctor": lambda q: diagnostics.capture(lang=_q(q, "lang", "es")),
    "doctor-json": lambda q: diagnostics.capture(
        as_json=True, lang=_q(q, "lang", "es")),
    "cost": run_cost,
    "budget": run_budget,
    "governance": run_governance,
    "governance-json": run_governance_json,
    "governance-explain": run_governance_explain,
    "pilot": lambda q: pilot.report(),
    "pilot-daily": lambda q: pilot.collect_daily(),
    "jira-dry": lambda q: run_provider(jira, q, dry=True),
    "jira-sync": lambda q: run_provider(jira, q),
    "jira-force": lambda q: run_provider(jira, q, force=True),
    "trello-dry": lambda q: run_provider(trello, q, dry=True),
    "trello-sync": lambda q: run_provider(trello, q),
    "trello-force": lambda q: run_provider(trello, q, force=True),
    "dispatch-dry": lambda q: run_dispatch(q, dry=True),
    "dispatch-real": lambda q: run_dispatch(q, dry=False),
    "hierarchy": run_hierarchy,
    "providers-smoke": lambda q: run_provider_smoke(),
    "providers-jira": lambda q: run_provider(jira, q, dry=True, days=1),
    "providers-trello": lambda q: run_provider(trello, q, dry=True, days=1),
    "outcomes-health": run_outcome_health,
    "service": windows_service if is_windows() else lambda q: run(["bash", "-c",
                              "systemctl --user status governance-ai-proxy --no-pager -n0; "
                              "journalctl --user -u governance-ai-proxy -n 15 --no-pager"]),
    "ticket": windows_ticket,
    "forecast": lambda q: costs.capture(["--forecast"]),
    "cache": run_cache,
    "leaks": lambda q: checks.capture(),
    "report": lambda q: (0, weekly.render(_q(q, "lang", "es"))),
}


def quickstart_guide(lang: str, mode: str = "") -> str:
    def _(k: str) -> str:
        return t(k, lang)

    lines = [
        _("ui.qs_step1"),
        _("ui.qs_step2"),
        _("ui.qs_step3"),
        _("ui.qs_step4"),
        _("ui.qs_step5"),
        _("ui.qs_step6"),
        _("ui.qs_step7"),
        _("ui.qs_step8"),
    ]
    if mode:
        lines.insert(0, f"Modo actual: {mode}")
    return "\n".join([_("ui.quickstart_panel"), "", *lines, "", _("ui.qs_tip")])


def claude_guide(lang: str) -> str:
    def _(k: str) -> str:
        return t(k, lang)

    return "\n".join([
        _("ui.claude_guide"),
        "",
        _("ui.claude_step1"),
        _("ui.claude_step2"),
        _("ui.claude_step3"),
        _("ui.claude_step4"),
        _("ui.claude_step5"),
    ])


def codex_guide(lang: str) -> str:
    def _(k: str) -> str:
        return t(k, lang)

    return "\n".join([
        _("ui.codex_guide"),
        "",
        _("ui.codex_step1"),
        _("ui.codex_step2"),
        _("ui.codex_step3"),
        _("ui.codex_step4"),
        _("ui.codex_step5"),
    ])


def estado_pill(estado: str, texto: str) -> str:
    """Componente reutilizable de estado: OK / AVISO / FALLO / DESCONOCIDO / NO VERIFICABLE."""
    st = (estado or "").lower()
    if st in ("ok", "success", "pass", "priced"):
        cls = "pill-ok"
        icon = "✅"
    elif st in ("aviso", "warning", "warn", "exceeded"):
        cls = "pill-warning"
        icon = "⚠️"
    elif st in ("fallo", "fail", "error"):
        cls = "pill-fail"
        icon = "❌"
    elif st in ("no_verificable", "degraded", "unverifiable"):
        cls = "pill-unverifiable"
        icon = "⛔"
    else:
        cls = "pill-unknown"
        icon = "❓"
    shared_state = {
        "pill-ok": "ok", "pill-warning": "warning", "pill-fail": "fail",
        "pill-unverifiable": "degraded", "pill-unknown": "unknown",
    }[cls]
    return shared_badge(shared_state, f"{icon} {texto}")


def tarjeta(titulo: str, cuerpo: str, comando: str | None = None, lang: str = "es") -> str:
    """Bloque con título, cuerpo y opcionalmente el comando CLI exacto con botón de copiar."""
    cmd_block = ""
    if comando:
        cmd_escaped = html.escape(comando)
        btn_copy = html.escape(t("ui.copy_cmd", lang))
        copied_msg = html.escape(t("ui.copied", lang))
        cmd_block = f'''
        <div class="cmd-box">
            <code>{cmd_escaped}</code>
            <button type="button" class="btn-copy" onclick="copyText('{cmd_escaped}', this, '{copied_msg}')" aria-label="{btn_copy}">📋 {btn_copy}</button>
        </div>'''
    return shared_card(titulo, cuerpo + cmd_block)


def tabla(cabeceras: list[str], filas: list[list[object]], lang: str = "es") -> str:
    """Tabla accesible con <th scope="col">, alineación numérica a la derecha y estado vacío explícito."""
    return shared_table(cabeceras, filas, empty=t("ui.no_data", lang), row_header=True)


def accion(label: str, action: str, params: dict | None = None, peligro: bool = False, confirmacion: str | None = None, lang: str = "es") -> str:
    """Botón de acción que exige confirmación si es peligroso y pinta spinner/resultado en su tarjeta."""
    if peligro and not confirmacion:
        raise ValueError("accion(peligro=True) exige confirmacion explicita")
    cls = "btn btn-danger" if peligro else "btn btn-outline-secondary"
    label_esc = html.escape(label)
    params_json = json.dumps(params or {})
    conf_arg = json.dumps(confirmacion) if confirmacion else "null"
    res_id = f"res_{action.replace('-', '_')}_{abs(hash(label)) % 100000}"
    return f'''<div class="action-wrap">
        <button type="button" class="{cls}" onclick="triggerAction('{action}', {html.escape(params_json)}, {conf_arg}, this, '{res_id}')">{label_esc}</button>
        <div id="{res_id}" class="action-card-result" style="display:none;margin-top:8px;"></div>
    </div>'''



def local_diagnostics(lang: str) -> list[dict]:
    try:
        return diagnostics.inspect(proxy_timeout=0.15, lang=lang)
    except Exception:
        return []


def diagnostic_status(checks: list[dict], ids: tuple[str, ...] = ()) -> str:
    selected = [item for item in checks
                if item.get("id") in ids] if ids else checks
    statuses = [item.get("status") for item in selected if item.get("status") != "info"]
    if "fail" in statuses:
        return "fail"
    if (not statuses or any(status != "ok" for status in statuses)
            or (ids and set(ids) != {item.get("id") for item in selected})):
        return "unknown"
    return "ok"


def render_estado_body(lang: str, query: dict, *, checks_list=None) -> str:
    def _(k: str) -> str:
        return t(k, lang)

    service = views.service()
    cfg = service.configuration

    if checks_list is None:
        checks_list = local_diagnostics(lang)
    verdict_status = diagnostic_status(checks_list)
    if not cfg.valid:
        verdict_status = "fail"
    if verdict_status == "ok":
        verdict_title = t("ui.verdict_ok", lang)
        first_fail_msg = t("ui.all_checks_passed", lang)
    elif verdict_status == "fail":
        verdict_title = t("ui.verdict_fail", lang)
        first_fail = next((c for c in checks_list if c.get("status") == "fail"), None)
        first_fail_msg = (f"{first_fail['check']}: {first_fail.get('fix', '')}"
                          if first_fail else t("ui.configuration_invalid", lang))
    else:
        verdict_title = t("ui.verdict_unverifiable", lang)
        first_fail_msg = t("ui.diagnostics_unavailable", lang)

    verdict_html = f'''
    <div class="verdict-banner">
        <div class="verdict-text">
            <h2>{html.escape(verdict_title)}</h2>
            <p>{html.escape(first_fail_msg)}</p>
            <p>{html.escape(_("ui.diagnostics_scope"))}</p>
        </div>
        <div>{estado_pill(verdict_status, verdict_title)}</div>
    </div>'''

    grouped: dict[str, list[dict]] = {
        "base": [], "claude": [], "codex": [], "service": [], "branch": [], "providers": []
    }
    for c in checks_list:
        cat = c.get("category", "base")
        if cat in grouped:
            grouped[cat].append(c)
        else:
            grouped["base"].append(c)

    def render_check_group(title_key: str, items: list[dict], extra_info: str = "") -> str:
        rows = []
        for item in items:
            st = item.get("status", "unknown")
            chk = item.get("check", "")
            fix = item.get("fix", "")
            fix_html = f'<div style="margin-top:4px;font-size:.82rem;color:var(--muted)"><code>{html.escape(fix)}</code></div>' if fix else ""
            rows.append(f'<div style="margin-bottom:8px;">{estado_pill(st, chk)} {fix_html}</div>')
        content = "".join(rows) + (f"<p>{extra_info}</p>" if extra_info else "")
        return tarjeta(_(title_key), content, lang=lang)

    cards = [
        render_check_group("ui.card_env_base", grouped["base"],
                           f"{_('ui.tz_org')}: <b>{cfg.timezone_name}</b> | {_('ui.currency')}: <b>{cfg.currency}</b>"
                           + (alert_callout(f"Errors: {cfg.errors}") if cfg.errors else "")),
        render_check_group("ui.card_claude", grouped["claude"]),
        render_check_group("ui.card_codex", grouped["codex"]),
        render_check_group("ui.card_service", grouped["service"]),
        render_check_group("ui.card_branch", grouped["branch"]),
    ]

    actions_card = tarjeta(
        f"{_('ui.check_actions')}",
        f'''
        <div class="fieldbar">
            {accion(_('ui.btn_doctor'), 'doctor', lang=lang)}
            {accion(_('ui.btn_doctor_json'), 'doctor-json', lang=lang)}
            {accion(_('ui.btn_service'), 'service', lang=lang)}
            {accion(_('ui.btn_leaks'), 'leaks', lang=lang)}
        </div>
        ''',
        comando="govai doctor",
        lang=lang,
    )
    cards.append(actions_card)

    nonce_card = tarjeta(
        f"🔐 {_('ui.nonce_title')}",
        f'''
        <p>{_('ui.nonce_desc')}</p>
        <button type="button" class="btn primary" onclick="generateNonce('{lang}')">{_('ui.nonce_btn')}</button>
        <div id="nonce-display" style="margin-top:10px;display:none;"></div>
        <p style="margin-top:8px;font-size:.82rem;color:var(--muted)">{_('ui.nonce_protocol').format(link='<a href="/docs/MANUAL_TEST_CODEX.md" target="_blank">docs/MANUAL_TEST_CODEX.md</a>')}</p>
        ''',
        lang=lang,
    )
    cards.append(nonce_card)

    return verdict_html + f'<div class="card-grid">{"".join(cards)}</div>'


def render_agente_body(lang: str, query: dict, *, checks_list=None) -> str:
    def _(k: str) -> str:
        return t(k, lang)

    svc = views.service()
    current_branch_ticket = ticket_id() or "untracked"

    checks = local_diagnostics(lang) if checks_list is None else checks_list
    hooks_status = diagnostic_status(checks, (
        "codex_hooks", "codex_hook", "codex_trust", "codex_otel", "claude_hook"))
    chain_links = [
        ("ui.chain_git", "unknown", os.environ.get("GIT_BRANCH") or _("ui.pill_unknown")),
        ("ui.chain_ticket", "ok" if current_branch_ticket != "untracked" else "warning", current_branch_ticket),
        ("ui.chain_hooks", hooks_status, _("ui.chain_hooks_config")),
        ("ui.chain_proxy", diagnostic_status(checks, ("proxy",)), _("diag.proxy")),
        ("ui.chain_langfuse", "unknown", _("ui.chain_langfuse_unverified")),
    ]

    links_html = []
    for idx, (title_k, st, val) in enumerate(chain_links):
        links_html.append(f'''
        <div class="chain-link">
            <div class="link-name">{_ (title_k)}</div>
            <div>{estado_pill(st, val)}</div>
        </div>''')
        if idx < len(chain_links) - 1:
            links_html.append('<div class="chain-arrow" aria-hidden="true"></div>')

    chain_html = f'''
    <div class="panel">
        <h2>🔗 {_('ui.chain_title')}</h2>
        <p>{html.escape(_("ui.diagnostics_scope"))}</p>
        <div class="chain-diagram">{"".join(links_html)}</div>
    </div>'''

    from governance_ai.core.proxy_events import get_recent_events
    events = get_recent_events(limit=20)
    table_headers = ["Timestamp", "CLI", "Model", "In", "Out", "Cache", "Cost", "Ticket", "Trace ID"]
    table_rows = []
    for ev in events:
        table_rows.append([
            ev.get("timestamp", ""),
            ev.get("cli", ""),
            ev.get("model", ""),
            ev.get("input_tokens", 0),
            ev.get("output_tokens", 0),
            ev.get("cache_tokens", 0),
            f"{ev.get('cost', 0.0):.4f} {svc.configuration.currency}",
            ev.get("ticket", ""),
            ev.get("trace_id", "")[:12] + "…",
        ])

    events_html = tarjeta(
        f"📊 {_('ui.events_title')}",
        f'''
        <p style="font-size:.85rem;color:var(--muted)">🔒 {_('ui.events_privacy_notice')}</p>
        <p style="font-size:.85rem;color:var(--muted)">💡 {_('ui.codex_diff_notice')}</p>
        {tabla(table_headers, table_rows, lang=lang)}
        ''',
        lang=lang,
    )

    sim_card = tarjeta(
        f"🎲 {_('ui.sim_title')}",
        f'''
        <p>{_('ui.sim_desc')}</p>
        <div class="fieldbar">
            <input id="sim-ticket" placeholder="Ticket" value="{current_branch_ticket}" size="12">
            <input id="sim-user" placeholder="User" value="dev@example.com" size="18">
            <select id="sim-cli" aria-label="{html.escape(_('ui.sim_cli'), quote=True)}">
                <option value="claude">Claude Code</option>
                <option value="codex">Codex</option>
            </select>
            <input id="sim-model" placeholder="Model" value="claude-opus-4-8" size="16">
            <button type="button" class="btn primary" onclick="runSim('{lang}')">{_('ui.sim_btn')}</button>
        </div>
        <div id="sim-result" style="display:none;margin-top:10px;"></div>
        ''',
        lang=lang,
    )

    return chain_html + f'<div class="card-grid">{events_html}{sim_card}</div>'


def render_fuente_body(lang: str, query: dict) -> str:
    def _(k: str) -> str:
        return t(k, lang)

    svc = views.service()
    cfg = svc.configuration
    days_val = _days(query)
    q_obj = views.query(days=days_val, timezone_name=cfg.timezone_name)

    snapshot, _report = svc.snapshot_with_budgets(q_obj)

    start_tz = q_obj.start.isoformat()
    end_tz = q_obj.end.isoformat()

    window_card = tarjeta(
        f"🗓️ {_('ui.window_title')}",
        f'''
        <p><b>{_('ui.window_semiopen')}:</b> <code>[{start_tz}, {end_tz})</code></p>
        <p><b>{_('ui.tz_org')}:</b> {cfg.timezone_name} | <b>{_('ui.currency')}:</b> {cfg.currency}</p>
        <p><b>{_('ui.measured_days')}:</b> {q_obj.measured_days:.2f} {_('ui.of_days')} {days_val} {_('ui.requested_days')}.</p>
        ''',
        lang=lang,
    )

    dual_grain_card = tarjeta(
        f"⚖️ {_('ui.dual_grain_title')}",
        f'<p>{_("ui.dual_grain_desc")}</p>',
        lang=lang,
    )

    units_count = snapshot.units.units
    units_limit = snapshot.units.monthly_limit or cfg.monthly_unit_limit
    percent = min(100.0, (units_count / units_limit * 100.0) if units_limit else 0.0)

    meter_card = tarjeta(
        f"📈 {_('ui.units_title')}",
        f'''
        <p>{_('ui.units_desc')}</p>
        <div class="unit-meter-bar"><div class="unit-meter-fill" style="width:{percent:.1f}%;"></div></div>
        <p>{_('ui.monthly_usage')}: <b>{units_count}</b> / {units_limit} {_('ui.units')} ({percent:.1f}%).</p>
        ''',
        lang=lang,
    )

    host = langfuse_host()
    conn_st = estado_pill("degraded" if snapshot.degraded else "ok",
                          _('ui.conn_degraded') if snapshot.degraded else _('ui.conn_ok'))
    conn_card = tarjeta(
        f"🔌 {_('ui.conn_title')}",
        f'''
        <p><b>{_('ui.host_label')}:</b> {html.escape(host)}</p>
        <p><b>{_('ui.mode_label_header')}:</b> {conn_st}</p>
        {f"<p class='gov-degraded-detail'>{_('ui.reason')}: {html.escape(snapshot.degraded_reason or '')}</p>" if snapshot.degraded else ""}
        <div class="actions">{accion(_('ui.btn_doctor'), 'doctor', lang=lang)}</div>
        ''',
        lang=lang,
    )

    return f'<div class="card-grid">{window_card}{dual_grain_card}{meter_card}{conn_card}</div>'


def render_coste_body(lang: str, query: dict) -> str:
    def _(k: str) -> str:
        return t(k, lang)

    svc = views.service()
    cfg = svc.configuration
    days_val = _days(query)
    dim_val = query.get("dimension", ["ticket"])[0]
    dim_enum = _dimension(query)
    ticket_filter = _identity_query(query, "ticket") or ticket_id()

    q_obj = views.query(days=days_val, dimension=dim_enum, timezone_name=cfg.timezone_name)
    # El desglose puede estar en cualquier dimensión, pero este KPI siempre
    # representa el ticket actual.  Pedir el BudgetReport por ticket mantiene
    # ambas cifras en la misma lectura y evita que cambiar a user/team/model
    # convierta el gasto del ticket en cero.
    snapshot, ticket_report = svc.snapshot_with_budgets(
        q_obj, dimension=views.Dimension.TICKET)
    t_eval = next(
        (b for b in getattr(ticket_report, "evaluations", ())
         if b.key == ticket_filter),
        None,
    )
    t_cost = t_eval.observed if t_eval is not None else next(
        (cost for key, cost in getattr(ticket_report, "unbudgeted", ())
         if key == ticket_filter),
        Decimal("0"),
    )

    if snapshot.degraded:
        ticket_st = estado_pill("degraded", views.unverifiable(snapshot.degraded_reason, lang))
        spend_info = f'<p style="margin:0;">{_("ui.accumulated_spend")}: <b>{html.escape(views.unverifiable(snapshot.degraded_reason, lang))}</b></p>'
    else:
        ticket_st = estado_pill(t_eval.state.value, t_eval.state.value.upper()) if t_eval else estado_pill("no_budget", t("ui.no_budget", lang))
        spend_info = f'<p style="margin:0;">{_("ui.accumulated_spend")}: <b>{t_cost:.4f} {cfg.currency}</b></p>'

    limit_str = t_eval.limit if t_eval else _("ui.no_limit")

    top_card = tarjeta(
        f"🎫 {_('ui.ticket_cost_title')}: <code>{html.escape(ticket_filter)}</code>",
        f'''
        <div class="verdict-banner" style="margin-bottom:0;">
            <div>
                {spend_info}
                <p style="margin:0;">{_("ui.budget_limit")}: <b>{limit_str}</b></p>
            </div>
            <div>{ticket_st}</div>
        </div>
        ''',
        lang=lang,
    )

    options_dim = "".join(f'<option value="{d.value}"' + (' selected' if d.value == dim_val else '') + f'>{d.value.capitalize()}</option>' for d in views.DIMENSIONS.values())
    filters_bar = f'''
    <form method="GET" action="/panel/coste" class="fieldbar" style="margin-top:14px;">
        <input type="hidden" name="lang" value="{lang}">
        <label>{_("ui.label_days")}: <input type="number" name="days" value="{days_val}" min="1" max="365" size="4"></label>
        <label>{_("ui.label_dimension")}: <select name="dimension">{options_dim}</select></label>
        <label>{_("ui.label_ticket")}: <input type="text" name="ticket" value="{html.escape(ticket_filter)}" size="12"></label>
        <button type="submit" class="btn primary">{_("ui.filter_btn")}</button>
        {accion(_('ui.csv_btn'), 'cost', params={'days': str(days_val), 'csv': '1'}, lang=lang)}
    </form>'''

    if snapshot.degraded:
        breakdown_content = f'''
        <div class="panel" style="border-color:#e67e22;background:rgba(230,126,34,.1);">
            <h3>⛔ {html.escape(views.unverifiable(snapshot.degraded_reason, lang))}</h3>
            <p>{_("ui.degraded_notice")}</p>
        </div>'''
    else:
        if dim_enum is Dimension.MODEL:
            lines_text = "\n".join(views.model_table_lines(snapshot, lang=lang, days=days_val))
        else:
            lines_text = "\n".join(views.table_lines(snapshot, dimension=dim_enum, lang=lang, days=days_val, ticket=ticket_filter))
        breakdown_content = f'<pre class="card-out" style="background:rgba(0,0,0,.3);padding:14px;border-radius:12px;overflow-x:auto;">{html.escape(lines_text)}</pre>'

    breakdown_card = tarjeta(
        f"📊 {_('ui.breakdown_title')}",
        filters_bar + breakdown_content,
        comando=f"govai cost --days {days_val}",
        lang=lang,
    )

    degraded_text = views.unverifiable(snapshot.degraded_reason, lang) if snapshot.degraded else None
    series_obj = None if snapshot.degraded else views.cost_series(svc, weeks=2, bucket="day")
    if snapshot.degraded:
        trend_content = f'<p class="empty-state gov-degraded-message">⛔ {html.escape(degraded_text)}</p>'
    elif getattr(series_obj, "degraded", False):
        msg = views.unverifiable(getattr(series_obj, "degraded_reason", ""), lang)
        trend_content = f'<p class="empty-state gov-degraded-message">⛔ {html.escape(msg)}</p>'
    elif getattr(series_obj, "points", None):
        points = series_obj.points
        vals = [
            float(getattr(p, "cost", p[1] if isinstance(p, (tuple, list)) else 0))
            for p in points
        ]
        top = max(vals) or 1.0
        w, h = 560, 90
        pts = sparkline_points(vals, width=w, height=h, padding_y=14, offset_y=6)
        def point_label(point):
            if isinstance(point, (tuple, list)):
                return str(point[0]) if point else ""
            return str(getattr(point, "key", ""))

        lbl_start = point_label(points[0])
        lbl_end = point_label(points[-1])
        trend_content = (f'<svg viewBox="0 0 {w} {h}" style="width:100%;max-width:{w}px;height:auto;"><polyline points="{pts}" fill="none" '
                         f'stroke="var(--accent, #61d4b3)" stroke-width="2"/>'
                         f'<text x="4" y="12" font-size="10" fill="var(--muted, #888)">{html.escape(str(lbl_start))} … '
                         f'{html.escape(str(lbl_end))} · max: {html.escape(views.format_money(top, currency=cfg.currency))}'
                         f'</text></svg>')
    else:
        trend_content = f'<p class="empty-state">{_("ui.trend_empty")}</p>'

    trend_card = tarjeta(
        f"📈 {_('ui.trend_title')}",
        trend_content,
        lang=lang,
    )

    forecast_card = tarjeta(
        f"🔮 {_('ui.forecast_card_title')}",
        f'<pre style="background:transparent;padding:0;">{html.escape(degraded_text if snapshot.degraded else views.forecast_text(svc, days=days_val, lang=lang))}</pre>',
        lang=lang,
    )

    cache_card = tarjeta(
        f"⚡ {_('ui.cache_card_title')}",
        f'<pre style="background:transparent;padding:0;">{html.escape(degraded_text if snapshot.degraded else views.cache_text(svc, days=days_val, lang=lang))}</pre>',
        lang=lang,
    )

    rules_text = "\n".join(views.rule_lines(svc, lang=lang))
    violations_text = "\n".join(views.violation_lines(snapshot, lang=lang))
    err_banner = alert_callout(f"Errors: {cfg.errors}") if cfg.errors else ""
    rules_card = tarjeta(
        f"📜 {_('ui.rules_title')}",
        f'{err_banner}<pre style="background:transparent;padding:0;">{html.escape(rules_text)}\n\n{html.escape(violations_text)}</pre>',
        lang=lang,
    )

    return f'<div class="stack">{top_card}{breakdown_card}<div class="card-grid">{trend_card}{forecast_card}{cache_card}{rules_card}</div></div>'



def render_salud_body(lang: str, query: dict) -> str:
    def _(key: str) -> str:
        return html.escape(t(key, lang))

    saved_cfg, saved_error = _read_local_outcome_config()
    jira_ready, jira_missing = _credential_state(
        ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"))
    trello_ready, trello_missing = _credential_state(
        ("TRELLO_KEY", "TRELLO_TOKEN", "TRELLO_BOARD_MAP"))
    if trello_ready:
        try:
            parse_board_map(os.environ.get("TRELLO_BOARD_MAP", ""))
        except ValueError:
            trello_ready = False

    def provider_card(name, ready, mapping_count, requirements):
        state = "ok" if ready else "warning"
        label = (t("ui.health_configured", lang) if ready
                 else t("ui.health_not_configured", lang))
        requirements_html = "".join(
            f'<li><code>{html.escape(key)}</code> '
            f'{estado_pill("ok" if _env_value_present(key) else "warning", t("ui.health_present", lang) if _env_value_present(key) else t("ui.health_missing", lang))}</li>'
            for key in requirements
        )
        body = (f'<p>{estado_pill(state, label)}</p>'
                f'<ul class="health-list">{requirements_html}</ul>'
                f'<p>{_("ui.health_default_mappings")}: <b>{mapping_count}</b></p>')
        return tarjeta(name, body, lang=lang)

    source_cards = "".join([
        provider_card("Jira", jira_ready,
                      len(saved_cfg.jira_status or DEFAULT_JIRA_STATUS_MAP)
                      if saved_cfg is not None else len(DEFAULT_JIRA_STATUS_MAP),
                      ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")),
        provider_card("Trello", trello_ready,
                      len(saved_cfg.trello_lists or DEFAULT_TRELLO_LIST_MAP)
                      if saved_cfg is not None else len(DEFAULT_TRELLO_LIST_MAP),
                      ("TRELLO_KEY", "TRELLO_TOKEN", "TRELLO_BOARD_MAP")),
    ])
    jira_mapping = (",".join(f"{name}={stage.value}" for name, stage in saved_cfg.jira_status)
                    if saved_cfg is not None else os.environ.get("JIRA_STATUS_MAP", ""))
    trello_mapping = (",".join(f"{name}={stage.value}" for name, stage in saved_cfg.trello_lists)
                      if saved_cfg is not None else os.environ.get("TRELLO_LIST_MAP", ""))
    jira_sprint = (saved_cfg.jira_sprint_field if saved_cfg is not None
                   else os.environ.get("JIRA_SPRINT_FIELD", "customfield_10020"))
    jira_epic = (saved_cfg.jira_epic_field if saved_cfg is not None
                 else os.environ.get("JIRA_EPIC_FIELD", "customfield_10014"))
    jira_estimate = (saved_cfg.jira_estimate_field if saved_cfg is not None
                     else os.environ.get("JIRA_ESTIMATE_FIELD", ""))
    trello_epic = (saved_cfg.trello_epic_label_prefix if saved_cfg is not None
                   else os.environ.get("TRELLO_EPIC_LABEL_PREFIX", ""))
    trello_estimate = (saved_cfg.trello_estimate_custom_field if saved_cfg is not None
                       else os.environ.get("TRELLO_ESTIMATE_CUSTOM_FIELD", ""))
    config_notice = (f'<p class="text-danger">{html.escape(t("ui.health_invalid_config", lang).format(error=saved_error))}</p>'
                     if saved_error else "")
    preview = tarjeta(
        f'🔎 {_("ui.health_preview_title")}',
        f'<p>{_("ui.health_preview_desc")}</p>{config_notice}<div class="fieldbar">'
        f'<label>{_("ui.health_source")} <select id="health-provider">'
        f'<option value="all">Jira + Trello</option><option value="jira">Jira</option>'
        f'<option value="trello">Trello</option></select></label>'
        f'<label>{_("ui.health_window")} <select id="health-days">'
        f'<option value="7">7</option><option value="30" selected>30</option>'
        f'<option value="90">90</option></select></label>'
        f'</div><details class="mt-3"><summary>{_("ui.health_config_title")}</summary>'
        f'<div class="fieldbar"><label>Jira status=stage<input id="health-jira-map" value="{html.escape(jira_mapping, quote=True)}"></label>'
        f'<label>Trello list=stage<input id="health-trello-map" value="{html.escape(trello_mapping, quote=True)}"></label>'
        f'<label>Jira sprint field<input id="health-jira-sprint" value="{html.escape(jira_sprint, quote=True)}"></label>'
        f'<label>Jira epic field<input id="health-jira-epic" value="{html.escape(jira_epic, quote=True)}"></label>'
        f'<label>Jira estimate field<input id="health-jira-estimate" value="{html.escape(jira_estimate, quote=True)}"></label>'
        f'<label>Trello epic label prefix<input id="health-trello-epic" value="{html.escape(trello_epic, quote=True)}"></label>'
        f'<label>Trello estimate field ID<input id="health-trello-estimate" value="{html.escape(trello_estimate, quote=True)}"></label></div></details>'
        f'<div class="mt-3"><button type="button" class="btn btn-primary" onclick="previewOutcomeHealth(this)">'
        f'{_("ui.health_run")}</button></div>'
        f'<div id="health-preview-result" class="action-card-result" aria-live="polite"></div>',
        lang=lang,
    )
    method = tarjeta(
        f'🧭 {_("ui.health_method_title")}',
        f'<p>{_("ui.health_method_desc")}</p>'
        f'<p>{_("ui.health_unknown_desc")}</p>',
        lang=lang,
    )
    return (f'<div class="verdict-banner"><div class="verdict-text">'
            f'<h2>{_("ui.health_title")}</h2><p>{_("ui.health_intro")}</p>'
            f'</div></div><div class="card-grid">{source_cards}</div>'
            f'<div class="card-grid">{preview}{method}</div>')


def _local_outcome_source():
    cfg, error = _read_local_outcome_config()
    if error:
        return FailedOutcomeSource(t("ui.outcomes_invalid_file", "es").format(error=error))
    cfg = cfg or parse_outcome_config("")
    sources = list(configured_outcome_sources_dict(cfg).values())
    return CombinedOutcomeSource(*sources) if sources else None


def _read_local_outcome_config():
    """Carga la configuración canónica local y conserva errores para salud."""
    path = config_dir() / "outcomes.toml"
    try:
        if not path.is_file():
            return None, None
        return parse_outcome_config(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        return None, str(exc)


def render_impacto_body(lang: str, query: dict) -> str:
    def _(key: str) -> str:
        return html.escape(t(key, lang))

    days = _days(query, maximum=90)
    ticket = _identity_query(query, "ticket")
    heavy_cost = _q(query, "heavy_cost", "10")
    heavy_sessions = _q(query, "heavy_sessions", "5")
    portfolio_by = _q(query, "by")
    portfolio_selected = _identity_query(query, "key")
    portfolio_context = (
        f'<input type="hidden" name="by" value="{html.escape(portfolio_by, quote=True)}">'
        f'<input type="hidden" name="key" value="{html.escape(portfolio_selected, quote=True)}">'
        if portfolio_by and portfolio_selected else "")
    form = (f'<form method="get" action="/panel/impacto" class="card card-body">'
            f'<input type="hidden" name="lang" value="{lang}"><input type="hidden" name="run" value="1">'
            f'{portfolio_context}'
            f'<div class="fieldbar"><label>{_("ui.label_days")}<input type="number" name="days" min="1" max="90" value="{days}"></label>'
            f'<label>{_("ui.label_ticket")}<input name="ticket" value="{html.escape(ticket, quote=True)}"></label>'
            f'<label>{_("srv.heavy_cost")}<input type="number" min="0.01" step="0.01" name="heavy_cost" value="{html.escape(heavy_cost, quote=True)}"></label>'
            f'<label>{_("srv.heavy_sessions")}<input type="number" min="1" name="heavy_sessions" value="{html.escape(heavy_sessions, quote=True)}"></label>'
            f'<button class="btn btn-primary">{_("ui.impact_run")}</button></div></form>')
    intro = f'<div class="verdict-banner"><div class="verdict-text"><h2>{_("srv.impact")}</h2><p>{_("srv.impact_intro")}</p></div></div>'
    if _q(query, "run") != "1":
        return (intro + form + '<div class="card-grid">' +
                tarjeta(t("ui.impact_method", lang),
                    f'<p>{_("ui.impact_method_desc")}</p>', lang=lang) + '</div>')
    _, outcome_config_error = _read_local_outcome_config()
    if outcome_config_error:
        return intro + form + tarjeta(t("srv.impact", lang),
            f'<p>{html.escape(views.unverifiable(t("ui.outcomes_invalid_file", lang).format(error=outcome_config_error), lang))}</p>')
    source = _local_outcome_source()
    if source is None:
        return intro + form + tarjeta(t("srv.impact", lang),
            f'<p>{html.escape(views.unverifiable(t("ui.health_not_configured", lang), lang))}</p>', lang=lang)
    try:
        thresholds = CohortThresholds(Decimal(heavy_cost), int(heavy_sessions))
    except (ValueError, ArithmeticError):
        return intro + form + tarjeta(t("srv.impact", lang),
            f'<p>{_("ui.health_invalid_config").format(error=_("ui.impact_invalid_thresholds"))}</p>', lang=lang)
    svc = views.service(outcome_source=source)
    snapshot = svc.ticket_impacts(views.query(days=days, dimension=Dimension.TICKET,
        scope=Scope(ticket=ticket or None), observations=True), thresholds=thresholds)
    if snapshot.degraded:
        return intro + form + tarjeta(t("srv.impact", lang),
            f'<p>{html.escape(views.unverifiable(snapshot.degraded_reason, lang))}</p>', lang=lang)
    summary_table = shared_table((t("srv.cohort", lang), t("srv.items", lang),
        t("srv.outcome_sample", lang), t("srv.completion_rate", lang),
        t("srv.cycle_avg", lang), t("srv.cost_usd", lang), t("srv.sessions", lang),
        t("srv.guardrails", lang)), views.impact_summary_rows(snapshot, lang),
        empty=t("srv.empty", lang))
    table = shared_table((t("srv.ticket", lang), t("srv.cohort", lang), t("srv.cost_usd", lang),
        t("srv.sessions", lang), t("srv.active_days", lang), t("srv.status", lang),
        t("srv.cycle_time", lang), t("srv.reopenings", lang), t("srv.guardrails", lang)),
        views.impact_ticket_rows(snapshot, lang), empty=t("srv.empty", lang))
    detail = ""
    if ticket:
        match = next((row for row in snapshot.rows if row.ticket == ticket), None)
        if match:
            evidence = (f'<dl><dt>{_("srv.provider")}</dt><dd>{html.escape(match.provider or t("srv.no_outcome", lang))}</dd>'
                        f'<dt>{_("srv.models")}</dt><dd>{html.escape(", ".join(match.models) or "—")}</dd>'
                        f'<dt>{_("srv.trace_evidence")}</dt><dd><code>{html.escape(", ".join(match.traces) or "—")}</code></dd>'
                        f'<dt>{_("srv.guardrails")}</dt><dd>{html.escape(", ".join(match.guardrails) or "—")}</dd></dl>')
            evidence += shared_table((t("srv.timestamp", lang), t("srv.from_stage", lang),
                t("srv.to_stage", lang), t("srv.source_state", lang)),
                views.impact_timeline_rows(match), empty=t("srv.empty", lang))
            detail = shared_card(t("srv.ticket_detail", lang).format(ticket=ticket), evidence)
    return (intro + form + '<div class="card-grid">'
            + shared_card(t("srv.cohort_comparison", lang), summary_table)
            + shared_card(t("srv.impact_table", lang), table) + '</div>' + detail)


def render_portfolio_body(lang: str, query: dict) -> str:
    """Portfolio real Jira/Trello + Langfuse con drill-down sin nuevas lecturas."""
    def _(key: str) -> str:
        return html.escape(t(key, lang))

    days = _days(query, maximum=90)
    by_name = _q(query, "by", "epic")
    dimensions = {"epic": Dimension.EPIC, "team": Dimension.TEAM,
                  "project": Dimension.PROJECT}
    if "by" in query and by_name not in dimensions:
        raise InvalidLocalQuery("by", "must be epic, team, or project")
    dimension = dimensions.get(by_name, Dimension.EPIC)
    selected_key = _identity_query(query, "key")
    heavy_cost = _q(query, "heavy_cost", "10")
    heavy_sessions = _q(query, "heavy_sessions", "5")
    options = "".join(
        f'<option value="{name}"{" selected" if value is dimension else ""}>'
        f'{_("srv.dimension_" + name)}</option>'
        for name, value in (("epic", Dimension.EPIC), ("team", Dimension.TEAM),
                            ("project", Dimension.PROJECT)))
    form = (f'<form method="get" action="/panel/portfolio" class="card card-body">'
            f'<input type="hidden" name="lang" value="{lang}"><input type="hidden" name="run" value="1">'
            f'<div class="fieldbar"><label>{_("ui.label_days")}<input type="number" name="days" min="1" max="90" value="{days}"></label>'
            f'<label>{_("srv.portfolio_dimension")}<select name="by">{options}</select></label>'
            f'<label>{_("srv.heavy_cost")}<input type="number" min="0.01" step="0.01" name="heavy_cost" value="{html.escape(heavy_cost, quote=True)}"></label>'
            f'<label>{_("srv.heavy_sessions")}<input type="number" min="1" name="heavy_sessions" value="{html.escape(heavy_sessions, quote=True)}"></label>'
            f'<button class="btn btn-primary">{_("gov.apply")}</button></div></form>')
    intro = (f'<div class="verdict-banner"><div class="verdict-text">'
             f'<h2>{_("srv.portfolio")}</h2><p>{_("srv.portfolio_intro")}</p></div></div>')
    if _q(query, "run") != "1":
        return (intro + form + '<div class="card-grid">'
                + shared_card(t("srv.portfolio_table", lang),
                    f'<p>{_("srv.portfolio_intro")}</p>') + '</div>')
    _, outcome_config_error = _read_local_outcome_config()
    if outcome_config_error:
        return intro + form + shared_card(t("srv.portfolio", lang),
            f'<p>{html.escape(views.unverifiable(t("ui.outcomes_invalid_file", lang).format(error=outcome_config_error), lang))}</p>')
    source = _local_outcome_source()
    if source is None:
        return intro + form + shared_card(t("srv.portfolio", lang),
            f'<p>{html.escape(views.unverifiable(t("ui.health_not_configured", lang), lang))}</p>')
    try:
        thresholds = CohortThresholds(Decimal(heavy_cost), int(heavy_sessions))
    except (ValueError, ArithmeticError):
        return intro + form + shared_card(t("srv.portfolio", lang),
            f'<p>{_("ui.impact_invalid_thresholds")}</p>')
    snapshot = views.service(outcome_source=source).portfolio(
        views.query(days=days, dimension=Dimension.TICKET, observations=True),
        dimension=dimension, thresholds=thresholds)
    if snapshot.degraded:
        return intro + form + shared_card(t("srv.portfolio", lang),
            f'<p>{html.escape(views.unverifiable(snapshot.degraded_reason, lang))}</p>')
    filters = {"lang": lang, "run": 1, "days": days,
               "heavy_cost": heavy_cost, "heavy_sessions": heavy_sessions}
    portfolio_table = shared_table(
        (dimension.value.title(), t("srv.items", lang), t("srv.throughput", lang),
         t("srv.outcome_coverage", lang), t("srv.cycle_avg", lang),
         t("srv.cost_usd", lang), t("srv.sessions", lang),
         t("srv.reopenings", lang), t("srv.linked_defects", lang),
         t("srv.exposure_distribution", lang), t("srv.guardrails", lang)),
        views.portfolio_rows(snapshot, lang, base_href="/panel/portfolio",
                             filters=filters), empty=t("srv.empty", lang),
        row_header=True)
    drilldown = ""
    if selected_key:
        group = (t("srv.unassigned", lang) if selected_key == views.UNASSIGNED
                 else selected_key)
        ticket_table = shared_table(
            (t("srv.ticket", lang), t("srv.cohort", lang), t("srv.cost_usd", lang),
             t("srv.sessions", lang), t("srv.status", lang),
             t("srv.cycle_time", lang), t("srv.guardrails", lang)),
            views.portfolio_ticket_rows(
                snapshot, lang, selected_key=selected_key,
                impact_href="/panel/impacto",
                filters={**filters, "by": dimension.value, "key": selected_key}),
            empty=t("srv.empty", lang), row_header=True)
        drilldown = shared_card(
            t("srv.portfolio_drilldown", lang).format(group=group), ticket_table)
    return (intro + form + shared_kpis(views.portfolio_kpis(snapshot, lang))
            + shared_card(t("srv.portfolio_table", lang), portfolio_table) + drilldown)


def render_baseline_body(lang: str, query: dict) -> str:
    """Comparación read-only real con economía condicionada a inputs explícitos."""
    def _(key: str) -> str:
        return html.escape(t(key, lang))

    current_days = _days(query, maximum=90)
    baseline_days = _positive_query_int(query, "baseline_days", 30, 90)
    kind_name = _q(query, "kind", "temporal")
    metric_name = _q(query, "metric", "cycle_time")
    team = _identity_query(query, "team")
    issue_type = _identity_query(query, "issue_type")
    min_sample = _q(query, "min_sample", "3")
    hourly_cost = _q(query, "hourly_cost")
    kind_options = "".join(
        f'<option value="{name}"{" selected" if kind_name == name else ""}>'
        f'{_("srv.baseline_" + name)}</option>' for name in ("temporal", "cohort"))
    metric_options = "".join(
        f'<option value="{name}"{" selected" if metric_name == name else ""}>'
        f'{_("srv.metric_" + name)}</option>'
        for name in ("cycle_time", "lead_time", "review_time"))
    form = (f'<form method="get" action="/panel/baseline" class="card card-body">'
            f'<input type="hidden" name="lang" value="{lang}"><input type="hidden" name="run" value="1">'
            f'<div class="gov-form-grid"><label>{_("srv.baseline_kind")}<select name="kind">{kind_options}</select></label>'
            f'<label>{_("srv.current_days")}<input type="number" name="days" min="1" max="90" value="{current_days}"></label>'
            f'<label>{_("srv.baseline_days")}<input type="number" name="baseline_days" min="1" max="90" value="{baseline_days}"></label>'
            f'<label>{_("srv.baseline_metric")}<select name="metric">{metric_options}</select></label>'
            f'<label>{_("srv.team_filter")}<input name="team" value="{html.escape(team, quote=True)}"></label>'
            f'<label>{_("srv.issue_type_filter")}<input name="issue_type" value="{html.escape(issue_type, quote=True)}"></label>'
            f'<label>{_("srv.min_sample")}<input type="number" name="min_sample" min="1" value="{html.escape(min_sample, quote=True)}"></label>'
            f'<label>{_("srv.hourly_cost")}<input type="number" name="hourly_cost" min="0.01" step="0.01" value="{html.escape(hourly_cost, quote=True)}"></label>'
            f'<div class="gov-form-action"><button class="btn btn-primary">{_("srv.run_baseline")}</button></div></div></form>')
    intro = (f'<div class="verdict-banner"><div class="verdict-text">'
             f'<h2>{_("srv.baseline")}</h2><p>{_("srv.baseline_intro")}</p></div></div>')
    if _q(query, "run") != "1":
        return intro + form
    _, outcome_config_error = _read_local_outcome_config()
    if outcome_config_error:
        return intro + form + shared_card(t("srv.baseline", lang),
            f'<p>{html.escape(views.unverifiable(t("ui.outcomes_invalid_file", lang).format(error=outcome_config_error), lang))}</p>')
    source = _local_outcome_source()
    if source is None:
        return intro + form + shared_card(t("srv.baseline", lang),
            f'<p>{html.escape(views.unverifiable(t("ui.health_not_configured", lang), lang))}</p>')
    try:
        config = BaselineConfig(kind=BaselineKind(kind_name),
            metric=BaselineMetric(metric_name), min_sample_size=int(min_sample),
            hourly_cost=Decimal(hourly_cost) if hourly_cost else None)
    except (ValueError, ArithmeticError):
        return intro + form + shared_card(t("srv.baseline", lang),
            f'<p>{_("ui.health_invalid_config").format(error=_("ui.impact_invalid_thresholds"))}</p>')
    current_query = views.query(days=current_days, dimension=Dimension.TICKET,
                                observations=True)
    baseline_query = (views.query(days=baseline_days, dimension=Dimension.TICKET,
                                  observations=True, now=current_query.start)
                      if config.kind is BaselineKind.TEMPORAL else None)
    snapshot = views.service(outcome_source=source).baseline_impact(
        current_query, baseline_query=baseline_query, config=config,
        team=team or None, issue_type=issue_type or None)
    if snapshot.degraded:
        return intro + form + shared_card(t("srv.baseline", lang),
            f'<p>{html.escape(views.unverifiable(snapshot.degraded_reason, lang))}</p>')
    warnings = "".join(f'<li>{html.escape(label)}</li>'
                       for label in views.baseline_warning_labels(snapshot, lang))
    distribution = shared_table(
        (t("srv.current_sample", lang), t("srv.sample_size", lang),
         t("srv.sample_total", lang), t("srv.mean", lang),
         t("srv.median", lang), t("srv.dispersion", lang), t("srv.range", lang)),
        views.baseline_distribution_rows(snapshot, lang), empty=t("srv.empty", lang))
    formula = shared_table((t("srv.formula", lang), t("srv.total", lang),
                            t("srv.formula_detail", lang)),
        views.baseline_formula_rows(snapshot, lang), empty=t("srv.empty", lang))
    filters = {"lang": lang, "days": current_days, "baseline_days": baseline_days,
               "kind": kind_name, "metric": metric_name, "team": team,
               "issue_type": issue_type, "min_sample": min_sample,
               "hourly_cost": hourly_cost}
    tickets = shared_table(
        (t("srv.current_sample", lang), t("srv.ticket", lang),
         t("srv.dimension_team", lang), t("srv.issue_type_filter", lang),
         t("srv.baseline_metric", lang), t("srv.cost_usd", lang),
         t("srv.estimate_coverage", lang)),
        views.baseline_ticket_rows(snapshot, lang, impact_href="/panel/impacto",
                                   filters=filters), empty=t("srv.empty", lang))
    return (intro + form + shared_kpis(views.baseline_kpis(snapshot, lang))
            + shared_card(t("srv.distributions", lang), distribution)
            + shared_card(t("srv.formula", lang), formula)
            + shared_card(t("srv.baseline_warnings", lang), f'<ul>{warnings}</ul>')
            + shared_card(t("srv.baseline_tickets", lang), tickets))


def render_integraciones_body(lang: str, query: dict) -> str:
    """Estado y comprobaciones seguras de las integraciones reales soportadas."""
    def _(key: str) -> str:
        return html.escape(t(key, lang))

    try:
        providers = _configured_providers()
        providers_error = None
    except ValueError as exc:
        providers = {}
        providers_error = str(exc)
    jira_ready, _jira_missing = _credential_state(
        ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"))
    trello_ready, _trello_missing = _credential_state(
        ("TRELLO_KEY", "TRELLO_TOKEN", "TRELLO_BOARD_MAP"))
    if trello_ready:
        try:
            parse_board_map(os.environ.get("TRELLO_BOARD_MAP", ""))
        except ValueError:
            trello_ready = False

    def provider(name: str, ready: bool, action: str, detail: str) -> str:
        badge = estado_pill("ok" if ready else "warning",
                            t("ui.health_configured", lang) if ready
                            else t("ui.health_not_configured", lang))
        button = (accion(t("ui.integration_verify", lang), action, lang=lang)
                  if ready else "")
        return tarjeta(name, f'<p>{badge}</p><p>{html.escape(detail)}</p>'
                       f'<div class="actions">{button}</div>', lang=lang)

    routing = (t("ui.integration_invalid_config", lang).format(
                   error=html.escape(providers_error))
               if providers_error else
               ", ".join(f"{prefix} → {target}" for prefix, target in
                         sorted(providers.items())) or t("ui.integration_no_routing", lang))
    safe_card = tarjeta(
        t("ui.integration_safe_title", lang),
        f'<p>{_("ui.integration_safe_desc")}</p>'
        f'<div class="actions">'
        f'{accion(t("ui.dispatch_dry", lang), "dispatch-dry", lang=lang)}</div>',
        lang=lang,
    )
    return (
        f'<div class="verdict-banner"><div class="verdict-text">'
        f'<h2>{_("ui.integrations_title")}</h2>'
        f'<p>{_("ui.integrations_intro")}</p></div>'
        f'{estado_pill("ok", t("ui.mode_real", lang))}</div>'
        f'<div class="card-grid">'
        f'{provider("Jira", jira_ready, "providers-jira", routing)}'
        f'{provider("Trello", trello_ready, "providers-trello", routing)}'
        f'</div>'
        f'{safe_card}{render_hierarchy_settings(lang)}'
        f'{render_runtime_settings(lang, LOCK_SETTINGS, _EXECUTION_OVERRIDES, "lock-settings", "srv.lock_timeout", "ui.lock_apply", running={"GOVAI_LOCK_TIMEOUT": file_lock.default_timeout()})}'
        f'{render_runtime_settings(lang, GOVERNANCE_SETTINGS, _EXECUTION_OVERRIDES, "governance-settings", "ui.governance_settings", "ui.governance_apply")}'
        f'{render_runtime_settings(lang, COMMAND_SETTINGS, _EXECUTION_OVERRIDES, "command-settings", "ui.command_settings", "ui.command_apply", running={"GOVAI_UI_COMMAND_TIMEOUT": positive_float_env("GOVAI_UI_COMMAND_TIMEOUT", DEFAULT_UI_COMMAND_TIMEOUT)})}'
        f'{render_runtime_settings(lang, LANGFUSE_SETTINGS, _LANGFUSE_OVERRIDES, "langfuse-settings", "ui.langfuse_settings", "ui.langfuse_apply", running=backend.transport_snapshot())}'
        f'{render_proxy_settings(lang)}'
        f'{render_runtime_settings(lang, PULL_SETTINGS, _PULL_OVERRIDES, "pull-settings", "ui.pull_settings", "ui.pull_apply")}'
        f'{render_runtime_settings(lang, WRITEBACK_SETTINGS, _WRITEBACK_OVERRIDES, "writeback-settings", "ui.writeback_settings", "ui.writeback_apply", running={key: validator(key, default) for key, (default, _label, validator) in WRITEBACK_SETTINGS.items()})}'
        f'{render_runtime_settings(lang, WEBHOOK_SETTINGS, _WEBHOOK_OVERRIDES, "webhook-settings", "srv.webhook_timeout", "ui.webhook_apply", running={"GOVAI_WEBHOOK_TIMEOUT": positive_float_env("GOVAI_WEBHOOK_TIMEOUT", pilot.DEFAULT_WEBHOOK_TIMEOUT)})}'
    )


def render_hierarchy_settings(lang):
    return render_runtime_settings(lang, HIERARCHY_SETTINGS, _HIERARCHY_OVERRIDES,
                                   "hierarchy-settings", "ui.hierarchy_settings", "ui.hierarchy_apply")


def render_proxy_settings(lang):
    running = proxy.read_transport(validate_port(os.environ.get("PROXY_PORT"), "PROXY_PORT", default=4318))
    return render_runtime_settings(lang, PROXY_SETTINGS, _PROXY_OVERRIDES, "proxy-settings",
                                   "ui.proxy_settings", "ui.proxy_apply", running=running,
                                   running_key="ui.proxy_running",
                                   notice=t("ui.proxy_unverified", lang) if running is None else "")


def render_runtime_settings(lang, settings, overrides, action, heading, apply_key, *, running=None,
                            running_key="srv.operational_running", notice=""):
    try:
        effective = load_env(ENV_FILE, strict=True)
        effective.update(overrides)
        fields = []
        for key, (default, label, validator) in settings.items():
            value = validator(key, default, env=effective)
            fixed = key in overrides
            step = "1" if getattr(validator, "func", validator) is positive_int_env else "any"
            fields.append(
                f'<label>{html.escape(t(label, lang))}'
                f'<input type="number" min="0" step="{step}" name="{key}" '
                f'value="{value}" {"disabled" if fixed else "required"}></label>'
                + (f'<p>{html.escape(t(running_key, lang).format(value=running[key]))}</p>'
                   if running is not None else "")
                + (f'<p>{html.escape(t("ui.hierarchy_fixed", lang).format(variable=key))}</p>' if fixed else ""))
    except (ValueError, OSError) as exc:
        raise InvalidConfiguration(t("ui.hierarchy_write_failed", lang)) from exc
    result_id = "res_" + action.replace("-", "_")
    form = (
        f'<p>{html.escape(t(apply_key, lang))}</p>'
        + (f'<p>{html.escape(notice)}</p>' if notice else "")
        + f'<form onsubmit="event.preventDefault();triggerAction(\'{action}\', '
        f'Object.fromEntries(new FormData(this)), null, this.querySelector(\'button\'), \'{result_id}\')">'
        + "".join(fields)
        + f'<button type="submit" class="btn btn-primary">{html.escape(t("srv.save", lang))}</button></form>'
        f'<div id="{result_id}" class="action-card-result" aria-live="polite"></div>')
    return tarjeta(t(heading, lang), form, lang=lang)


def render_module_page(module: str, query: dict, lang: str) -> str:
    def _(k: str) -> str:
        return html.escape(t(k, lang))

    other_lang = "en" if lang == "es" else "es"

    mode_pill_html = estado_pill("ok", t("ui.mode_real", lang))

    branch_ticket = ticket_id() or "untracked"
    ticket_pill_html = estado_pill("ok" if branch_ticket != "untracked" else "unknown", f"Ticket: {branch_ticket}")

    checks_list = local_diagnostics(lang)
    doctor_status = diagnostic_status(checks_list)
    doc_pill_html = estado_pill(doctor_status, t("ui.doctor_" + doctor_status, lang))

    nav_items = [
        ("estado", t("ui.nav_estado", lang)),
        ("agente", t("ui.nav_agente", lang)),
        ("fuente", t("ui.nav_fuente", lang)),
        ("salud", t("ui.nav_salud", lang)),
        ("coste", t("ui.nav_coste", lang)),
        ("impacto", t("ui.nav_impacto", lang)),
        ("portfolio", t("ui.nav_portfolio", lang)),
        ("baseline", t("ui.nav_baseline", lang)),
        ("integraciones", t("ui.nav_integraciones", lang)),
    ]

    if module == "estado":
        body_content = render_estado_body(lang, query, checks_list=checks_list)
    elif module == "agente":
        body_content = render_agente_body(lang, query, checks_list=checks_list)
    elif module == "fuente":
        body_content = render_fuente_body(lang, query)
    elif module == "coste":
        body_content = render_coste_body(lang, query)
    elif module == "salud":
        body_content = render_salud_body(lang, query)
    elif module == "impacto":
        body_content = render_impacto_body(lang, query)
    elif module == "portfolio":
        body_content = render_portfolio_body(lang, query)
    elif module == "baseline":
        body_content = render_baseline_body(lang, query)
    elif module == "integraciones":
        body_content = render_integraciones_body(lang, query)
    else:
        body_content = render_estado_body(lang, query, checks_list=checks_list)

    raw_panel = f'''
    <details open class="panel raw-output-panel">
        <summary><h2>{_('ui.cmd_output')}</h2></summary>
        <div id="status"></div>
        <pre id="out" aria-live="polite">{_('ui.hint')}</pre>
    </details>'''

    shared_nav = [(m_id, f"/panel/{m_id}?lang={lang}", m_label)
                  for m_id, m_label in nav_items]
    page_title = dict(nav_items).get(module, t("ui.nav_estado", lang))
    return render_shell(
        lang=lang, title=page_title, subtitle=t("ui.subtitle", lang),
        content=body_content + raw_panel + f'<span style="display:none">{_("ui.cost_btn")}</span>',
        nav=shared_nav, active=module, home_label=t("ui.nav_estado", lang),
        home_href=f"/panel/estado?lang={lang}",
        other_lang_href=f"/panel/{module}?lang={other_lang}",
        brand=t("ui.title", lang), accent=os.environ.get("GOVAI_BRAND_COLOR", "#206bc4"),
        header_badges=mode_pill_html + ticket_pill_html + doc_pill_html,
        extra_script=f'''<script>
function escapeHtml(str) {{
  return (str || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}}

async function triggerAction(action, params, confirmText, btnEl, resultId) {{
  if (confirmText) {{
    if (!confirm(confirmText)) return;
  }}
  const el = document.getElementById('out'), st = document.getElementById('status');
  const cardRes = resultId ? document.getElementById(resultId) : null;
  if (btnEl) btnEl.disabled = true;
  if (cardRes) {{ cardRes.style.display = 'block'; cardRes.innerHTML = '<div class="spinner">⏳ {_("ui.loading")}</div>'; }}
  st.textContent = '⏳ {_("ui.running")} ' + action + '…'; el.textContent = '';
  const qs = new URLSearchParams(params || {{}});
  if (!qs.has('lang')) {{ qs.set('lang', '{lang}'); }}
  const mutating = {json.dumps(sorted(MUTATING_ACTIONS))}.includes(action);
  const method = mutating ? 'POST' : 'GET';
  if (mutating) {{
    qs.set('csrf', {json.dumps(_CSRF_TOKEN)});
    if ({json.dumps(sorted(SYNC_CONFIRM_ACTIONS))}.includes(action)) qs.set('confirm', 'SYNC');
  }}
  const request = {{method}};
  if (mutating) {{
    request.headers = {{'Content-Type': 'application/x-www-form-urlencoded',
                        'X-CSRF-Token': {json.dumps(_CSRF_TOKEN)}}};
    request.body = qs;
  }} else {{
    request.url = '/api/' + action + '?' + qs;
  }}
  try {{
    const r = await fetch(mutating ? '/api/' + action : request.url, request);
    const text = await r.text();
    el.textContent = text;
    if (cardRes) {{ cardRes.innerHTML = '<pre class="card-out">' + escapeHtml(text) + '</pre>'; }}
    const functionalExit = r.headers.get('X-GovAI-Exit-Code') || (r.ok ? '0' : '1');
    st.textContent = (r.ok && functionalExit === '0' ? '✅' : '⚠️ {_("ui.exit_bad")}') + ' ' + action + ' — ' + new Date().toLocaleTimeString();
  }} catch (err) {{
    if (cardRes) {{ cardRes.innerHTML = '<div class="err-out">{_("ui.error_prefix")}: ' + escapeHtml(err.message) + '</div>'; }}
    st.textContent = '❌ {_("ui.error_prefix")}: ' + err.message;
  }} finally {{
    if (btnEl) btnEl.disabled = false;
  }}
}}

function copyText(text, btnEl, msgText) {{
  navigator.clipboard.writeText(text).then(() => {{
    const orig = btnEl.textContent;
    btnEl.textContent = '✓ ' + (msgText || 'Copied!');
    setTimeout(() => {{ btnEl.textContent = orig; }}, 2000);
  }}).catch(() => {{}});
}}

function generateNonce(lang) {{
  const array = new Uint32Array(1);
  window.crypto.getRandomValues(array);
  const nonce = (100000 + (array[0] % 900000)).toString();
  const ticket = 'CDEX-' + nonce;
  const disp = document.getElementById('nonce-display');
  if (disp) {{
    disp.style.display = 'block';
    const verifyLabel = lang === 'en' ? 'Verify attributed cost:' : 'Comprobar coste atribuido:';
    disp.innerHTML = '<p style="font-weight:600;margin-bottom:4px;">Linux / macOS:</p>' +
      '<div class="cmd-box"><code>export GOVAI_TICKET=' + ticket + ' && govai launch codex</code></div>' +
      '<p style="font-weight:600;margin-top:8px;margin-bottom:4px;">Windows (PowerShell):</p>' +
      '<div class="cmd-box"><code>$env:GOVAI_TICKET = \\'' + ticket + '\\'; govai launch codex</code></div>' +
      '<p style="font-weight:600;margin-top:8px;margin-bottom:4px;">' + verifyLabel + '</p>' +
      '<div class="cmd-box"><code>govai cost ' + ticket + ' --days 1</code></div>' +
      '<p style="font-size:.82rem;color:var(--muted);margin-top:6px;">{_("ui.nonce_hint")}</p>';
  }}
}}

function runSim(lang) {{
  const ticket = document.getElementById('sim-ticket').value || 'GOV-1';
  const user = document.getElementById('sim-user').value || 'dev@example.com';
  const cli = document.getElementById('sim-cli').value || 'claude';
  const model = document.getElementById('sim-model').value || 'claude-opus-4-8';
  triggerAction('governance-explain', {{ticket, user, cli, model}}, null, null, 'sim-result');
}}

function previewOutcomeHealth(btnEl) {{
  const provider = document.getElementById('health-provider').value;
  const days = document.getElementById('health-days').value;
  const field = id => document.getElementById(id).value;
  triggerAction('outcomes-health', {{provider, days,
    jira_mapping: field('health-jira-map'), trello_mapping: field('health-trello-map'),
    jira_sprint: field('health-jira-sprint'), jira_epic: field('health-jira-epic'),
    jira_estimate: field('health-jira-estimate'), trello_epic: field('health-trello-epic'),
    trello_estimate: field('health-trello-estimate')}}, null, btnEl, 'health-preview-result');
}}
</script>''')


def _configured_providers() -> dict[str, str]:
    path = pathlib.Path(os.environ.get("GOVAI_PROVIDERS", config_dir() / "providers.toml"))
    try:
        exists = path.exists()
    except OSError:
        raise ValueError("no se pudo leer providers.toml") from None
    if not exists:
        return {}
    try:
        return dispatcher.parse_providers(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(str(exc)) from None


def run_provider_smoke() -> tuple[int, str]:
    lines = []
    rc = 0
    try:
        providers = _configured_providers()
        providers_error = None
    except ValueError as exc:
        providers = {}
        providers_error = str(exc)
    if providers_error:
        lines.append("providers.toml: inválido: " + providers_error)
        rc = 1
    elif providers:
        lines.append("providers.toml: " + ", ".join(f"{prefix}={provider}" for prefix, provider in sorted(providers.items())))
        dispatch_rc, dispatch_out = dispatcher.run(days=1, dry_run=True, emit=None)
        lines.append("\n== dispatcher ==")
        lines.append(dispatch_out)
        rc |= dispatch_rc
    else:
        lines.append("providers.toml: no configurado; el dispatcher no tiene nada que probar")
        rc = 1

    jira_configured, jira_missing = _credential_state(
        ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"))
    if jira_configured:
        jira_rc, jira_out = run_provider(jira, {}, dry=True, days=1)
        lines.append("\n== jira ==")
        lines.append(jira_out)
        rc |= jira_rc
    elif jira_missing:
        lines.append("\n== jira ==\nConfiguración incompleta; faltan: "
                     + ", ".join(jira_missing))
        rc = rc or 1
    else:
        lines.append("\n== jira ==\nJira no configurado en el entorno")
        rc = rc or 1

    trello_configured, trello_missing = _credential_state(
        ("TRELLO_KEY", "TRELLO_TOKEN", "TRELLO_BOARD_MAP"))
    trello_error = None
    if trello_configured:
        try:
            parse_board_map(os.environ.get("TRELLO_BOARD_MAP", ""))
        except ValueError as exc:
            trello_error = str(exc)
    if trello_configured and trello_error is None:
        trello_rc, trello_out = run_provider(trello, {}, dry=True, days=1)
        lines.append("\n== trello ==")
        lines.append(trello_out)
        rc |= trello_rc
    elif trello_error:
        lines.append("\n== trello ==\nTRELLO_BOARD_MAP inválido: " + trello_error)
        rc = rc or 1
    elif trello_missing:
        lines.append("\n== trello ==\nConfiguración incompleta; faltan: "
                     + ", ".join(trello_missing))
        rc = rc or 1
    else:
        lines.append("\n== trello ==\nTrello no configurado en el entorno")
        rc = rc or 1

    return rc, "\n".join(lines)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    @staticmethod
    def _is_unavailable(action, output):
        """Reconoce estados degradados también en los mensajes localizados."""
        normalized = (output or "").casefold()
        return (
            "informe no disponible temporalmente" in normalized
            or "report temporarily unavailable" in normalized
            or "no comprobable" in normalized
            or "cannot be verified" in normalized
            or "not verifiable" in normalized
            or (action == "governance-json"
                and '"degraded": true' in normalized)
        )

    def _send(self, code, body, ctype="text/plain; charset=utf-8", headers=None):
        hdr_list = list((headers or {}).items()) if isinstance(headers, dict) else list(headers or ())
        if ctype.startswith("application/json"):
            send_http_json(self, code, body, headers=hdr_list)
            return
        send_http_response(self, code, body, ctype=ctype, headers=hdr_list)

    def _send_redirect(self, location, code=302):
        send_http_redirect(self, location, code=code)

    def _local_host_allowed(self):
        raw = self.headers.get("Host", "")
        try:
            parsed = urllib.parse.urlsplit("//" + raw)
            hostname = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return False
        return (not parsed.path and hostname in {"127.0.0.1", "localhost", "::1"}
                and port == int(self.server.server_address[1]))

    def _local_origin_allowed(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            parsed = urllib.parse.urlsplit(origin)
            hostname = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return False
        return (parsed.scheme == "http" and not parsed.path
                and not parsed.query and not parsed.fragment
                and hostname in {"127.0.0.1", "localhost", "::1"}
                and port == int(self.server.server_address[1]))

    def _read_post_query(self, url):
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            self._send(415, t("ui.local_content_type_invalid", detect("")))
            return None
        try:
            body = read_form_params(self.rfile, self.headers, 1024 * 1024)
        except FormBodyTooLarge:
            self._send(413, t("ui.local_request_invalid", detect("")))
            return None
        except (FormBodyError, OSError):
            self._send(400, t("ui.local_request_invalid", detect("")))
            return None
        query = urllib.parse.parse_qs(url.query, keep_blank_values=True)
        for name, values in body.items():
            query.setdefault(name, []).extend(values)
        return query

    def _authorize_mutation(self, query, action):
        lang = detect(query.get("lang", [""])[0]) if query else detect("")
        if not self._local_host_allowed():
            self._send(403, t("ui.local_host_invalid", lang))
            return False
        if not self._local_origin_allowed():
            self._send(403, t("ui.local_origin_invalid", lang))
            return False
        fetch_site = self.headers.get("Sec-Fetch-Site", "").strip().lower()
        if fetch_site and fetch_site not in {"same-origin", "same-site", "none"}:
            self._send(403, t("ui.local_origin_invalid", lang))
            return False
        supplied = (query.get("csrf", [""])[0] if query else "")
        header = self.headers.get("X-CSRF-Token", "")
        if not (tokens_match(supplied, _CSRF_TOKEN)
                or tokens_match(header, _CSRF_TOKEN)):
            self._send(403, t("ui.local_csrf_invalid", lang))
            return False
        try:
            _reject_duplicate_query_values(query)
        except InvalidLocalQuery as exc:
            self._send(400, t("srv.invalid_query", lang).format(parameter=exc.name))
            return False
        if action in SYNC_CONFIRM_ACTIONS and query.get("confirm", []) != ["SYNC"]:
            self._send(403, t("srv.sync_confirmation_invalid", lang))
            return False
        return True

    def _send_action(self, action, query):
        fn = ACTIONS.get(action)
        if not fn:
            return self._send(404, t("ui.unknown_action").format(action=html.escape(action)))
        try:
            _reject_duplicate_query_values(query)
            rc, out = fn(query)
        except InvalidLocalQuery as exc:
            return self._send(
                400, t("srv.invalid_query", detect(
                    query.get("lang", [""])[0])).format(parameter=exc.name),
                "text/plain; charset=utf-8")
        except InvalidConfiguration as exc:
            return self._send(
                503, t("cli.report_unavailable", detect(
                    query.get("lang", [""])[0])).format(
                    error=html.escape(str(exc))),
                "text/plain; charset=utf-8")
        is_csv = action == "cost" and query.get("csv", [""])[0] == "1"
        ctype = ("text/csv; charset=utf-8" if is_csv
                 else "application/json"
                 if action in ("doctor-json", "governance-json")
                 else "text/html; charset=utf-8" if action == "report"
                 else "text/plain; charset=utf-8")
        unavailable = self._is_unavailable(action, out)
        code = 503 if unavailable else 200
        headers = {"X-GovAI-Exit-Code": str(int(rc or 0))}
        if is_csv:
            headers["Content-Disposition"] = "attachment; filename=governance-ai-costs.csv"
        return self._send(code, out, ctype, headers)

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        if not url.path.startswith("/api/"):
            return self._send(405, t("ui.local_post_required", detect("")),
                              headers={"Allow": "GET"})
        action = url.path[5:]
        if action not in MUTATING_ACTIONS:
            return self._send(405, t("ui.local_read_only", detect("")),
                              headers={"Allow": "GET"})
        query = self._read_post_query(url)
        if query is None or not self._authorize_mutation(query, action):
            return None
        return self._send_action(action, query)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path.startswith("/assets/"):
            code, data, ctype = asset_response(url.path)
            return self._send(code, data, ctype)
        if url.path.startswith("/docs/"):
            doc_name = url.path[len("/docs/"):].strip("/")
            if not re.fullmatch(r"[a-zA-Z0-9_.-]+", doc_name) or ".." in doc_name:
                return self._send(404, "no encontrado")
            doc_file = APP_ROOT / "docs" / doc_name
            if not doc_file.is_file():
                from governance_ai.lifecycle import install_root
                doc_file = install_root() / "current" / "docs" / doc_name
            if doc_file.is_file():
                return self._send(200, doc_file.read_bytes(), "text/markdown; charset=utf-8")
            return self._send(404, "no encontrado")
        if url.path in ("/", "/index.html"):
            q_str = f"?{url.query}" if url.query else ""
            return self._send_redirect(f"/panel/estado{q_str}")
        if url.path.startswith("/panel/"):
            module = url.path[len("/panel/"):].strip("/")
            if module not in ("estado", "agente", "fuente", "salud", "coste", "impacto", "portfolio", "baseline", "integraciones"):
                return self._send(404, "no encontrado")
            query = urllib.parse.parse_qs(url.query, keep_blank_values=True)
            lang = detect(query.get("lang", [""])[0], self.headers.get("Accept-Language", ""))
            try:
                _reject_duplicate_query_values(query)
                body = render_module_page(module, query, lang)
            except InvalidLocalQuery as exc:
                return self._send(
                    400, t("srv.invalid_query", lang).format(parameter=exc.name),
                    "text/plain; charset=utf-8")
            except InvalidConfiguration as exc:
                return self._send(
                    503, t("cli.report_unavailable", lang).format(
                        error=html.escape(str(exc))),
                    "text/plain; charset=utf-8")
            return self._send(200, body, "text/html; charset=utf-8")
        if url.path.startswith("/api/"):
            action = url.path[5:]
            if action in MUTATING_ACTIONS:
                return self._send(
                    405, t("ui.local_post_required", detect("")),
                    headers={"Allow": "POST"})
            query = urllib.parse.parse_qs(url.query, keep_blank_values=True)
            return self._send_action(action, query)
        return self._send(404, "no encontrado")


def main(argv=None):
    print(f"panel de gobernanza: http://127.0.0.1:{PORT}  (Ctrl-C para salir)")
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
