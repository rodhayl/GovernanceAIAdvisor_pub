"""Codex telemetry adapter.

Codex reads the exporter from its stable user config; the launcher supplies only
resource attributes that must exist before the child process starts.
"""
from __future__ import annotations


from governance_ai.core.remote_config import REMOTE_TOKEN_ENV
from governance_ai.core.i18n import detect, t
from governance_ai.core.platform import inspect_codex_telemetry, sanitize_endpoint_url


def configure_environment(env: dict[str, str], args: list[str] | None = None) -> None:
    # A remote Claude pull and a Codex launch can share one process environment,
    # but the device bearer is not a Codex setting and must never cross the
    # adapter boundary.
    env.pop(REMOTE_TOKEN_ENV, None)
    env.pop("GOVAI_AGENT_TOKEN", None)
    try:
        ok, code, endpoint = inspect_codex_telemetry(args=args, env=env)
    except Exception as exc:
        lang = detect("")
        raise RuntimeError(t("codex.invalid_config", lang, path="config.toml", error=str(exc))) from None

    if ok:
        return

    lang = detect("")
    if code.startswith("missing_config:"):
        path = code.split(":", 1)[1]
        raise RuntimeError(t("codex.missing_config", lang, path=path))
    if code.startswith("unreadable_config:"):
        parts = code.split(":", 2)
        path = parts[1] if len(parts) > 1 else "config.toml"
        err = parts[2] if len(parts) > 2 else "error"
        raise RuntimeError(t("codex.unreadable_config", lang, path=path, error=err))
    if code.startswith("invalid_config:"):
        parts = code.split(":", 2)
        path = parts[1] if len(parts) > 1 else "config.toml"
        err = parts[2] if len(parts) > 2 else "error"
        raise RuntimeError(t("codex.invalid_config", lang, path=path, error=err))
    if code == "exporter_disabled":
        raise RuntimeError(t("codex.exporter_disabled", lang))
    if code == "no_exporter":
        raise RuntimeError(t("codex.no_exporter", lang))
    if code.startswith("unsupported_args:"):
        bad_args = code.split(":", 1)[1]
        raise RuntimeError(t("codex.unsupported_config", lang, args=bad_args))
    if code.startswith("proxy_unreachable:"):
        ep = sanitize_endpoint_url(code.split(":", 1)[1])
        raise RuntimeError(t("codex.proxy_unreachable", lang, endpoint=ep))
    sanitized = sanitize_endpoint_url(endpoint or "http://127.0.0.1:4318/v1/traces")
    raise RuntimeError(t("codex.proxy_unreachable", lang, endpoint=sanitized))

