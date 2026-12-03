"""Authenticated remote OTLP ingress.

This is deliberately a thin edge around the existing privacy-preserving
translator.  It never stores telemetry and never forwards the device bearer
token: the translator creates its own server-side Langfuse Authorization
header.  The public deployment exposes this process only behind HTTPS Nginx;
the default standalone bind is loopback.
"""
from __future__ import annotations

import ipaddress
import http.client
import json
import os
import sys
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from http.server import ThreadingHTTPServer

from governance_ai.agent import proxy_runtime as proxy
from governance_ai.core.validation import port_from_env, positive_float_env, positive_int_env, tokens_match


def _duration_env(name: str, default: float, minimum: float) -> float:
    value = positive_float_env(name, default)
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum:g}")
    return value


HOST = os.environ.get("GOVAI_REMOTE_OTLP_HOST", "127.0.0.1")
PORT = port_from_env("GOVAI_REMOTE_OTLP_PORT", 4319)
MAX_CONCURRENCY = positive_int_env("GOVAI_REMOTE_MAX_CONCURRENCY", 16)
RATE_LIMIT = positive_int_env("GOVAI_REMOTE_RATE_LIMIT", 120)
RATE_WINDOW = _duration_env("GOVAI_REMOTE_RATE_WINDOW", 60.0, 1.0)
_http_gate = os.environ.get("GOVAI_REMOTE_ALLOW_HTTP", "0").strip()
if _http_gate not in {"0", "1"}:
    raise ValueError("GOVAI_REMOTE_ALLOW_HTTP: 0/1")
ALLOW_HTTP = _http_gate == "1"
DOMAIN = os.environ.get("GOVAI_DOMAIN", "localhost").strip().lower()
SERVER_INTERNAL_URL = os.environ.get(
    "GOVAI_SERVER_INTERNAL_URL", "http://govai-server:4490"
).rstrip("/")
INTERNAL_SECRET = os.environ.get("GOVAI_INTERNAL_SERVICE_SECRET", "")
PREAUTH_RATE_LIMIT = positive_int_env("GOVAI_REMOTE_PREAUTH_RATE_LIMIT", 30)
PREAUTH_RATE_WINDOW = _duration_env("GOVAI_REMOTE_PREAUTH_RATE_WINDOW", 60.0, 1.0)
PREAUTH_CONCURRENCY = positive_int_env("GOVAI_REMOTE_PREAUTH_CONCURRENCY", 4)
AUTH_TIMEOUT = positive_float_env("GOVAI_REMOTE_AUTH_TIMEOUT", 2.0)
REMOTE_TIMEOUT = _duration_env("GOVAI_REMOTE_TIMEOUT", 15.0, 0.1)

_slots = threading.BoundedSemaphore(MAX_CONCURRENCY)
_preauth_slots = threading.BoundedSemaphore(PREAUTH_CONCURRENCY)
_rate_lock = threading.Lock()
_rate: dict[str, deque[float]] = defaultdict(deque)
_preauth_rate: dict[str, deque[float]] = defaultdict(deque)
_rate_cleanup_at: dict[str, float] = {}
_metrics = defaultdict(int)
_metrics_lock = threading.Lock()


def _count(name: str) -> None:
    with _metrics_lock:
        _metrics[name] += 1


def _is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def _allow_rate(bucket: str, history: dict[str, deque[float]], key: str,
                limit: int, window: float) -> bool:
    now = time.monotonic()
    with _rate_lock:
        if now >= _rate_cleanup_at.get(bucket, 0.0):
            for old_key in list(history):
                values = history[old_key]
                if not values or now - values[-1] > window:
                    del history[old_key]
            _rate_cleanup_at[bucket] = now + window
        events = history[key]
        while events and now - events[0] > window:
            events.popleft()
        if len(events) >= limit:
            return False
        events.append(now)
        return True


def _rate_allowed(key: str) -> bool:
    return _allow_rate("device", _rate, key, RATE_LIMIT, RATE_WINDOW)


def _preauth_allowed(key: str) -> bool:
    return _allow_rate("preauth", _preauth_rate, key, PREAUTH_RATE_LIMIT, PREAUTH_RATE_WINDOW)


def _valid_host(raw: str) -> bool:
    host = (raw or "").split(",", 1)[0].strip().lower()
    if not host:
        return False
    try:
        host = urllib.parse.urlsplit("//" + host).hostname or ""
    except ValueError:
        return False
    return host == DOMAIN or (DOMAIN == "localhost" and host in {"localhost", "127.0.0.1"})


def _proxy_boundary_verified(headers) -> bool:
    forwarded = headers.get("X-Forwarded-Proto", "").strip().lower()
    proof = headers.get("X-GovAI-Proxy-Secret", "")
    return (
        forwarded == "https"
        and tokens_match(proof, INTERNAL_SECRET)
        and _valid_host(headers.get("Host", ""))
    )


def request_client_ip(client_address, headers) -> str:
    """Return the real client IP only after proving the Nginx boundary."""
    socket_ip = client_address[0]
    if not _proxy_boundary_verified(headers):
        return socket_ip
    forwarded_ip = headers.get("X-Real-IP", "").strip()
    try:
        return ipaddress.ip_address(forwarded_ip).compressed
    except ValueError:
        return socket_ip


class RemoteHandler(proxy.Handler):
    """The inherited handler performs OTLP decoding, filtering and forwarding."""

    def log_message(self, *args):  # never log request headers or paths
        pass

    def _reply_edge(self, status: int, detail: str) -> None:
        # These replies happen before the inherited body reader runs.  Closing
        # is mandatory: otherwise unread attacker bytes can become the next
        # HTTP request on a keep-alive connection.
        self.close_connection = True
        body = json.dumps({"error": detail}, separators=(",", ":")).encode()
        self._reply(status, body)

    def _transport_allowed(self) -> bool:
        source = self.client_address[0]
        # HTTPS is terminated by the dedicated Nginx route.  An HTTP exception
        # is limited to an explicitly enabled local development simulation.
        if self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https":
            return _proxy_boundary_verified(self.headers)
        return ALLOW_HTTP and _is_loopback(source) and _valid_host(
            self.headers.get("Host", "")
        )

    def _authenticate(self):
        if urllib.parse.urlsplit(self.path).query:
            return None, "query_auth_forbidden"
        authorization = self.headers.get("Authorization", "")
        scheme, separator, token = authorization.partition(" ")
        if not separator or scheme.lower() != "bearer" or not token.strip():
            return None, "authentication_required"
        try:
            parsed = urllib.parse.urlsplit(SERVER_INTERNAL_URL)
            if parsed.scheme != "http" or not parsed.hostname or parsed.query or parsed.fragment:
                return None, "internal_misconfigured"
            port = parsed.port or 80
            conn = http.client.HTTPConnection(parsed.hostname, port, timeout=AUTH_TIMEOUT)
            try:
                conn.request("GET", "/internal/agent-auth", headers={
                    "Authorization": f"Bearer {token.strip()}",
                    "X-GovAI-Internal-Secret": INTERNAL_SECRET,
                    "Accept": "application/json",
                })
                response = conn.getresponse()
                body = response.read(16 * 1024)
            finally:
                conn.close()
            if response.status != 200:
                return None, "authentication_invalid"
            result = json.loads(body.decode("utf-8"))
            if not isinstance(result, dict) or not all(
                isinstance(result.get(key), str)
                for key in ("device_id", "user_id", "scopes")
            ):
                return None, "internal_invalid_response"
            return result, None
        except (OSError, ValueError, http.client.HTTPException):
            return None, "internal_unavailable"

    def do_GET(self):
        if self.path not in (
            "/health", "/healthz", "/metrics",
            "/otlp/health", "/otlp/healthz", "/otlp/metrics",
        ):
            return self._reply(404, b"")
        with _metrics_lock:
            counts = dict(_metrics)
        body = json.dumps({
            # Keep the existing launcher preflight contract while making the
            # mode explicit for operators.
            "status": "ok", "service": "otel-langfuse-proxy",
            "mode": "remote-ingress",
            "accepted": counts.get("accepted", 0),
            "rejected": sum(value for key, value in counts.items()
                            if key.startswith("reject_")),
        }, separators=(",", ":")).encode()
        return self._reply(200, body)

    def do_POST(self):
        try:
            parsed = urllib.parse.urlsplit(self.path)
        except ValueError:
            _count("reject_transport")
            return self._reply_edge(400, "invalid_path")
        if parsed.path not in (
            "/v1/traces", "/v1/logs",
            "/otlp/v1/traces", "/otlp/v1/logs",
        ):
            self.close_connection = True
            return self._reply(404, b"")
        if not self._transport_allowed():
            _count("reject_transport")
            return self._reply_edge(400, "https_required")
        source = request_client_ip(self.client_address, self.headers)
        if not _preauth_allowed(source):
            _count("reject_preauth_rate")
            return self._reply_edge(429, "rate_limited")
        if not _preauth_slots.acquire(blocking=False):
            _count("reject_preauth_concurrency")
            return self._reply_edge(429, "concurrency_limited")
        try:
            row, error = self._authenticate()
        finally:
            _preauth_slots.release()
        if not row:
            _count("reject_auth")
            return self._reply_edge(401 if error in {
                "authentication_required", "query_auth_forbidden"
            } else 403, error)
        if not _rate_allowed(f"{source}:{row['device_id']}"):
            _count("reject_rate")
            return self._reply_edge(429, "rate_limited")
        if not _slots.acquire(blocking=False):
            _count("reject_concurrency")
            return self._reply_edge(429, "concurrency_limited")
        identity = {"user.id": row["user_id"], "device.id": row["device_id"]}
        identity_token = proxy.set_remote_identity(identity)
        deadline_token = proxy.set_upstream_deadline(
            time.monotonic() + REMOTE_TIMEOUT
        )
        try:
            _count("accepted")
            return super().do_POST()
        finally:
            proxy.reset_upstream_deadline(deadline_token)
            proxy.reset_remote_identity(identity_token)
            _slots.release()


class RemoteServer(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(REMOTE_TIMEOUT)
        return request, address

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def serve() -> int:
    proxy.AUTH = proxy._auth()
    if HOST not in {"127.0.0.1", "::1", "localhost"} and not INTERNAL_SECRET:
        raise RuntimeError("GOVAI_INTERNAL_SERVICE_SECRET is required for remote ingress")
    if not ALLOW_HTTP and HOST not in {"127.0.0.1", "::1", "localhost", "0.0.0.0"}:
        # A non-loopback direct listener without TLS termination is unsafe.
        raise RuntimeError(
            "remote ingress must sit behind HTTPS Nginx or explicitly enable "
            "GOVAI_REMOTE_ALLOW_HTTP=1 for local development"
        )
    print(f"govai remote OTLP ingress listening on {HOST}:{PORT}", flush=True)
    RemoteServer((HOST, PORT), RemoteHandler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
