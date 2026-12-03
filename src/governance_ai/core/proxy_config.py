"""Shared proxy retry configuration and loopback health inspection."""
from __future__ import annotations

import http.client
import json

from governance_ai.core.validation import positive_float_env, positive_int_env

TRANSPORT_SETTINGS = {
    "PROXY_UPSTREAM_TIMEOUT": (30.0, positive_float_env, {}),
    "PROXY_RETRIES": (3, positive_int_env, {}),
    "PROXY_RETRY_DELAY": (1.0, positive_float_env, {"allow_zero": True}),
}


def transport_value(name, *, env=None):
    default, validator, options = TRANSPORT_SETTINGS[name]
    return validator(name, default, env=env, **options)


def read_transport(port: int, *, timeout: float = 1.0):
    """Read only validated retry settings from the existing loopback health API."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        if response.status != 200:
            return None
        raw = response.read(8193)
        if len(raw) > 8192:
            return None
        payload = json.loads(raw)
        if (not isinstance(payload, dict) or payload.get("status") != "ok"
                or payload.get("service") != "otel-langfuse-proxy"):
            return None
        values = payload.get("transport")
        if not isinstance(values, dict) or set(values) != set(TRANSPORT_SETTINGS):
            return None
        return {key: transport_value(key, env={key: str(value)}) for key, value in values.items()}
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        connection.close()
