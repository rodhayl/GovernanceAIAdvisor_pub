"""Private client configuration for authenticated remote OTLP.

The server returns the remote endpoint as device metadata, while the device
bearer is returned only once when the device is created.  ``config pull`` has
both values in memory, so this module keeps their hand-off in the existing
private ``env`` file instead of introducing another credential store.
"""
from __future__ import annotations

import hmac
import re
import urllib.parse
from pathlib import Path

from governance_ai.core.config_bundle import publication
from governance_ai.core.platform import (
    atomic_write_text,
    env_path,
    validate_telemetry_endpoint,
)


REMOTE_ENDPOINT_ENV = "GOVAI_REMOTE_OTLP_ENDPOINT"
REMOTE_TOKEN_ENV = "GOVAI_REMOTE_OTLP_TOKEN"
REMOTE_CONFIG_KEYS = frozenset({REMOTE_ENDPOINT_ENV, REMOTE_TOKEN_ENV})
_DEVICE_ID = re.compile(r"^[0-9a-f]{32}$")
_DEVICE_SECRET = re.compile(r"^[A-Za-z0-9_-]{40,}$")
_DEVICE_TOKEN = "govai_dev_"


def validate_remote_endpoint(raw: object) -> str | None:
    """Return a safe HTTPS endpoint or ``None``.

    Remote agents must never be configured with HTTP, URL credentials, a
    query-string token, or a fragment.  Reuse the common host/port validation
    after applying the stricter remote-only rules.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = raw.strip()
    if any(char.isspace() or ord(char) < 32 for char in candidate):
        return None
    try:
        parsed = urllib.parse.urlsplit(candidate)
        if (
            parsed.scheme.lower() != "https"
            or not parsed.netloc
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        # Accessing .port/.hostname deliberately happens inside the guarded
        # block because urllib raises ValueError for malformed ports/brackets.
        if not parsed.hostname:
            return None
        _ = parsed.port
    except (AttributeError, ValueError):
        return None
    normalized = validate_telemetry_endpoint(candidate)
    if normalized is None or not normalized.startswith("https://"):
        return None
    return normalized


def logs_endpoint(raw: object) -> str | None:
    """Derive the Claude Code OTLP/JSON logs endpoint from a trace endpoint."""
    endpoint = validate_remote_endpoint(raw)
    if endpoint is None:
        return None
    parsed = urllib.parse.urlsplit(endpoint)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1/traces"):
        path = f"{path[:-len('traces')]}logs"
    elif path.endswith("/v1/logs"):
        pass
    elif path.endswith("/v1"):
        path = f"{path}/logs"
    else:
        path = f"{path}/v1/logs" if path else "/v1/logs"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _token_matches_device(token: object, device_id: object) -> bool:
    if (
        not isinstance(token, str)
        or not isinstance(device_id, str)
        or not _DEVICE_ID.fullmatch(device_id)
        or not token.startswith(_DEVICE_TOKEN)
    ):
        return False
    value = token[len(_DEVICE_TOKEN):]
    token_device, separator, secret = value.partition("_")
    return (
        bool(separator)
        and bool(_DEVICE_SECRET.fullmatch(secret))
        and hmac.compare_digest(token_device, device_id)
        and len(token) <= 512
        and not any(char.isspace() or ord(char) < 32 for char in token)
    )


def remote_environment_updates(bundle: object, bearer: str) -> dict[str, str]:
    """Build private env updates from a device config response.

    An absent endpoint is intentional for legacy/config-only pulls and leaves
    any existing remote setup untouched.  If the server sends remote metadata,
    it must describe the same per-device token used for the pull.
    """
    if not isinstance(bundle, dict) or "otlp_endpoint" not in bundle:
        return {}
    trace_endpoint = validate_remote_endpoint(bundle.get("otlp_endpoint"))
    if trace_endpoint is None or not _token_matches_device(bearer, bundle.get("device_id")):
        raise ValueError("invalid remote device metadata")
    scopes = {
        item.strip()
        for item in str(bundle.get("scopes", "")).split(",")
        if item.strip()
    }
    # A config-only device remains a supported central-config client.  Its
    # endpoint metadata is intentionally ignored because it cannot send OTLP;
    # only devices that also have otlp:write receive a remote Claude setup.
    if "otlp:write" not in scopes:
        return {}
    # Store the trace-shaped endpoint for compatibility with Codex and derive
    # Claude's /v1/logs endpoint only when launching.  The token is never
    # returned from this helper or included in an error.
    return {
        REMOTE_ENDPOINT_ENV: trace_endpoint,
        REMOTE_TOKEN_ENV: bearer,
    }


def remote_configuration_removals(bundle: object) -> frozenset[str]:
    """Return remote keys to clear when a device cannot write OTLP."""
    if not isinstance(bundle, dict) or "otlp_endpoint" not in bundle:
        return frozenset()
    scopes = {
        item.strip()
        for item in str(bundle.get("scopes", "")).split(",")
        if item.strip()
    }
    return REMOTE_CONFIG_KEYS if "otlp:write" not in scopes else frozenset()


def render_private_env(
    path: Path | str,
    updates: dict[str, str],
    *,
    removals: set[str] | frozenset[str] = frozenset(),
) -> str:
    """Render the existing env file while updating/removing selected keys."""
    target = Path(path)
    try:
        lines = target.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError) as exc:
        raise OSError("private env is unreadable") from exc

    values = dict(updates)
    output: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            output.append(line)
            continue
        key, _, _value = stripped.partition("=")
        key = key.strip()
        if key in removals:
            continue
        if key in values:
            if key not in seen:
                output.append(f"{key}={values[key]}")
                seen.add(key)
            continue
        output.append(line)

    for key, value in values.items():
        if key not in seen and key not in removals:
            output.append(f"{key}={value}")
    return "\n".join(output).rstrip("\n") + "\n"


def clear_remote_configuration(path: Path | str | None = None) -> bool:
    """Remove remote endpoint/token while preserving the rest of ``env``."""
    target = Path(path) if path is not None else env_path()
    with publication(target.parent):
        if not target.exists():
            return False
        try:
            before = target.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            return False
        after = render_private_env(target, {}, removals=REMOTE_CONFIG_KEYS)
        if before == after:
            return False
        atomic_write_text(target, after)
        return True
