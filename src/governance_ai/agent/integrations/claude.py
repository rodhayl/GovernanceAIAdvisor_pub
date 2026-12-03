"""Claude Code telemetry adapter."""
from __future__ import annotations

from governance_ai.core.remote_config import (
    REMOTE_ENDPOINT_ENV,
    REMOTE_TOKEN_ENV,
    logs_endpoint,
)
from governance_ai.core.i18n import detect, t
from governance_ai.core.platform import proxy_alive, sanitize_endpoint_url


def configure_environment(env: dict[str, str], args: list[str] | None = None) -> None:
    del args
    remote_endpoint = env.get(REMOTE_ENDPOINT_ENV, "").strip()
    remote_token = env.get(REMOTE_TOKEN_ENV, "").strip()
    if remote_token and not remote_endpoint:
        raise RuntimeError(t(
            "claude.remote_missing_endpoint", detect(""),
        ))

    if remote_endpoint:
        logs = logs_endpoint(remote_endpoint)
        if not logs or not remote_token:
            raise RuntimeError(t(
                "claude.remote_invalid_config", detect(""),
            ))
        if not proxy_alive(logs):
            raise RuntimeError(t(
                "claude.remote_unreachable", detect(""),
                endpoint=sanitize_endpoint_url(logs),
            ))

        # Claude's stable accounting contract is the api_request log event.
        # Keep the bearer on the logs signal only.  Generic OTLP headers are
        # cleared so a stale local setting cannot authenticate another signal.
        auth = f"Authorization=Bearer {remote_token}"
        env.update({
            "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
            "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "0",
            "OTEL_TRACES_EXPORTER": "none",
            "OTEL_METRICS_EXPORTER": "none",
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": logs,
            "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
            "OTEL_EXPORTER_OTLP_LOGS_HEADERS": auth,
        })
        for key in (
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        ):
            env.pop(key, None)
        # The token is consumed to construct the child-only header.  It must
        # not become a separate child variable or a resource attribute.
        env.pop(REMOTE_TOKEN_ENV, None)
        env.pop("GOVAI_AGENT_TOKEN", None)
        return

    public = env.get("LANGFUSE_PUBLIC_KEY", "")
    secret = env.get("LANGFUSE_SECRET_KEY", "")
    if not public or not secret:
        raise RuntimeError("faltan LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY")
    configured_proxy = env.get("LANGFUSE_PROXY_URL", "")
    proxy = configured_proxy or f"http://127.0.0.1:{env.get('PROXY_PORT', '4318')}/v1/traces"
    if not proxy or not proxy_alive(proxy):
        safe_proxy = sanitize_endpoint_url(proxy)
        raise RuntimeError(
            f"el proxy de telemetría no responde en {safe_proxy}. "
            "Inicia el servicio ('govai doctor' o servicio de sistema) antes de lanzar Claude."
        )

    # Claude's stable accounting contract is the api_request log event.
    # Traces remain beta and current versions may emit them without usage;
    # exporting both would also double-count releases where traces contain
    # tokens. Exactly one accounting exporter is active (logs via proxy).
    base = proxy.rsplit("/v1/traces", 1)[0]
    env.update({
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "0",
        "OTEL_TRACES_EXPORTER": "none",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": proxy,
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": f"{base}/v1/logs",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/json",
    })
    for key in (
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    ):
        env.pop(key, None)
