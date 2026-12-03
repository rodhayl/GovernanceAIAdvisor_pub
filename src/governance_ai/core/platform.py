#!/usr/bin/env python3
"""Platform-neutral paths, environment loading, and small OS primitives.

This module is deliberately dependency-free.  The developer installation uses
it from both PowerShell and POSIX shells; the multi-user server does not use it.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Mapping

from governance_ai.core.http_redirect import default_ssl_context, read_response_limited
from governance_ai.core.i18n import t_default
from governance_ai.governance.models import ticket_prefix as ticket_prefix

APP_NAME = "governance-ai"
DEFAULT_LANGFUSE_HOST = "https://cloud.langfuse.com"
TICKET_PATTERN = re.compile(r"([A-Z]+-[0-9]+)")
TICKET_OVERRIDE_RE = re.compile(r"^[A-Z]+-[0-9]+$")
TICKET_RE = TICKET_OVERRIDE_RE
TICKET_CANONICAL_RE = re.compile(r"^([A-Z]+)-([0-9]+)$")
TICKET_BOUNDED_RE = re.compile(
    r"(?<![A-Z0-9_-])([A-Z][A-Z0-9]*-[0-9]+)(?![A-Z0-9_-])", re.IGNORECASE
)
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def langfuse_host(env: Mapping[str, str] | None = None) -> str:
    """Resuelve la URL canónica de Langfuse sin barra final."""
    environ = os.environ if env is None else env
    return environ.get("LANGFUSE_HOST", DEFAULT_LANGFUSE_HOST).rstrip("/")


def parse_ticket_parts(ticket: str | None) -> tuple[str, int] | None:
    """Divide un identificador de ticket 'PROJ-123' en ('PROJ', 123)."""
    if not ticket or not isinstance(ticket, str):
        return None
    match = TICKET_CANONICAL_RE.match(ticket.strip())
    if not match:
        return None
    try:
        return match.group(1), int(match.group(2))
    except ValueError:
        return None


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return platform.system() == "Darwin"


def config_dir() -> Path:
    if is_windows():
        return Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / APP_NAME
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_NAME


def state_dir() -> Path:
    if "GOVAI_STATE_DIR" in os.environ:
        return Path(os.environ["GOVAI_STATE_DIR"])
    if is_windows():
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / APP_NAME
    if is_macos():
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / APP_NAME


def cache_dir() -> Path:
    if "GOVAI_CACHE_DIR" in os.environ:
        return Path(os.environ["GOVAI_CACHE_DIR"])
    if is_windows():
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / APP_NAME / "Cache"
    if is_macos():
        return Path.home() / "Library" / "Caches" / APP_NAME
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / APP_NAME


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))


def env_path() -> Path:
    return config_dir() / "env"


def load_env(path: Path | None = None, *, strict: bool = False) -> dict[str, str]:
    """Load the project env format without executing it as shell code."""
    path = path or env_path()
    values: dict[str, str] = {}
    try:
        if not path.exists():
            return values
        set_private_permissions(path)
        if path.parent.exists():
            set_private_permissions(path.parent, is_dir=True)
        # Windows PowerShell 5.1 writes a UTF-8 BOM by default.  utf-8-sig is
        # also valid for BOM-less POSIX files and prevents a hidden prefix on
        # the first variable name.
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        if strict:
            raise ValueError(f"{path.name}: configuración existente ilegible") from exc
        # A broken or ACL-protected optional env file must not prevent the
        # local runtime or automated tests from starting; process variables win.
        return values
    for line_number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            if strict:
                raise ValueError(f"{path.name}: línea {line_number} sin formato KEY=VAL")
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if strict:
            if not ENV_KEY.fullmatch(key):
                raise ValueError(f"{path.name}: clave inválida en línea {line_number}")
            if key in values:
                raise ValueError(f"{path.name}: clave duplicada '{key}'")
        if (len(value) >= 2 and value[0] == value[-1] and value[0] in "'\""):
            value = value[1:-1]
        values[key] = value
    return values


def merged_environment(*, strict: bool = False) -> dict[str, str]:
    env = load_env(strict=strict)
    env.update(os.environ)
    return env


def apply_env_file(path: Path | None = None) -> None:
    """Load native user configuration without executing shell syntax.

    Existing process variables win, which keeps CI and explicit overrides safe.
    """
    for key, value in load_env(path).items():
        os.environ.setdefault(key, value)


def basic_auth(public_key: str, secret_key: str) -> str:
    return base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()


def basic_auth_header(public_key: str, secret_key: str) -> dict[str, str]:
    """Cabecera HTTP Authorization Basic."""
    return {"Authorization": f"Basic {basic_auth(public_key, secret_key)}"}


def bearer_auth_header(token: str) -> dict[str, str]:
    """Cabecera HTTP Authorization Bearer."""
    return {"Authorization": f"Bearer {token.strip()}"}


def decode_process_output(data: bytes | None) -> str:
    """Decode UTF-8 first, then common Windows console encodings."""
    if not data:
        return ""
    for encoding in ("utf-8", "cp850", "cp1252", "mbcs", "latin-1"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def validate_telemetry_endpoint(raw_url: str) -> str | None:
    """Valida estrictamente que el endpoint de telemetría sea HTTP o HTTPS con host y puerto válidos.

    Devuelve el endpoint normalizado y sanitizado (sin credenciales ni query/fragment,
    con path /v1/traces si estaba vacío o '/') o None si es inválido.
    Garantiza que nunca escapa ValueError ni ninguna otra excepción.
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    candidate = raw_url.strip()
    # Rechazar caracteres de control o espacios en cualquier posición de la URL
    if any(c <= " " or c in ("\r", "\n", "\t", "\x00") for c in candidate):
        return None

    try:
        parsed = urllib.parse.urlsplit(candidate)
    except Exception:
        return None

    scheme = parsed.scheme.lower() if parsed.scheme else ""
    if scheme not in ("http", "https"):
        return None

    if not parsed.netloc:
        return None

    # Extraer netloc sin credenciales (user:pass@)
    netloc_clean = parsed.netloc.split("@")[-1] if "@" in parsed.netloc else parsed.netloc
    if not netloc_clean:
        return None

    try:
        hostname = parsed.hostname
        port_num = parsed.port
    except ValueError:
        return None
    if not hostname or netloc_clean.endswith(":"):
        return None
    if port_num is None:
        port_num = 443 if scheme == "https" else 80
    if not 1 <= port_num <= 65535:
        return None

    # urlsplit elimina los corchetes de hostname; deben reponerse al serializar.
    if ":" in hostname:
        if not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", netloc_clean):
            return None
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return None
        hostname = f"[{hostname}]"
    else:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", hostname):
            return None
        if hostname.startswith(".") or hostname.endswith(".") or ".." in hostname:
            return None

    path = parsed.path
    if not path or path == "/":
        path = "/v1/traces"

    # Construir endpoint sanitizado y normalizado (sin credenciales, query ni fragmento)
    normalized_netloc = f"{hostname}:{port_num}"
    return urllib.parse.urlunsplit((scheme, normalized_netloc, path, "", ""))


def sanitize_endpoint_url(url: str) -> str:
    """Sanitiza una URL eliminando credenciales (user:password) y parámetros de consulta."""
    if not isinstance(url, str) or not url.strip():
        return "http://127.0.0.1:4318/v1/traces"
    valid = validate_telemetry_endpoint(url)
    if valid is not None:
        return valid
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        netloc = parsed.netloc.split("@")[-1] if "@" in parsed.netloc else parsed.netloc
        host = netloc.split(":")[0] if ":" in netloc else netloc
        safe_host = "".join(c for c in host if c > " " and c not in ("\r", "\n", "\t", "\x00")) or "127.0.0.1"
        path = parsed.path or "/v1/traces"
        return urllib.parse.urlunsplit((parsed.scheme or "http", safe_host, path, "", ""))
    except Exception:
        return "http://127.0.0.1:4318/v1/traces"


def proxy_alive(url: str, *, timeout: float = 1.0) -> bool:
    valid = validate_telemetry_endpoint(url)
    if not valid:
        return False
    try:
        parsed = urllib.parse.urlsplit(valid)
        path = parsed.path or ""
        prefix = path.split("/v1/", 1)[0].rstrip("/") if "/v1/" in path else ""
        health_path = f"{prefix}/health" if prefix else "/health"
        health = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, health_path, "", ""))
        allow_legacy_ca = parsed.scheme.lower() == "https" and "/otlp/" in path
        ctx = (
            default_ssl_context(allow_legacy_ca=allow_legacy_ca)
            if parsed.scheme.lower() == "https" else None
        )
        with urllib.request.urlopen(health, timeout=timeout, context=ctx) as response:
            if response.status != 200:
                return False
            data = read_response_limited(response)
            payload = json.loads(data.decode("utf-8", "replace"))
            return isinstance(payload, dict) and payload.get("service") == "otel-langfuse-proxy"
    except (OSError, ValueError, http.client.HTTPException):
        return False


def _deep_merge_dict(base: dict, update: dict) -> None:
    for k, v in update.items():
        if k in base and isinstance(base[k], dict) and isinstance(v, dict):
            _deep_merge_dict(base[k], v)
        else:
            base[k] = v


def _parse_config_override_arg(raw_arg: str) -> tuple[str, object] | None:
    """Parsea un override -c/--config con clave TOML válida y valor interpretado como TOML."""
    if "=" not in raw_arg:
        return None
    key, val_str = raw_arg.split("=", 1)
    key = key.strip()
    val_str = val_str.strip()
    if not key:
        return None
    key_parts = key.split(".")
    for part in key_parts:
        if not part or not re.fullmatch(r"[a-zA-Z0-9_-]+", part):
            return None
    if any(c in val_str for c in ("\r", "\n", "\x00")):
        return None
    # Intento 1: parsear como valor TOML estándar (bool, int, float, string entrecomillado, array, inline table)
    try:
        doc = tomllib.loads(f"v = {val_str}")
        return key, doc["v"]
    except Exception:
        pass
    # Intento 2: valor escalar en formato CLI sin comillas (ej. model=gpt-4o, protocol=binary, endpoint=http://...)
    if re.fullmatch(r"[a-zA-Z0-9_.:/-]+", val_str):
        return key, val_str
    return None


def inspect_codex_telemetry(
    config_path: Path | str | None = None,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    *,
    proxy_timeout: float = 1.0,
) -> tuple[bool, str, str | None]:
    """Valida la configuración y receptor efectivo de telemetría de Codex.

    Devuelve (ok, error_code, effective_endpoint).
    """
    unsupported_args: list[str] = []
    config_overrides: dict[str, object] = {}
    selected_profile: str | None = None
    profile_flag: str = "--profile"

    if args:
        i = 0
        while i < len(args):
            arg = args[i]
            if arg == "--":
                break
            if arg in ("--config", "-c"):
                if i + 1 < len(args):
                    candidate = args[i + 1]
                    i += 2
                    res = _parse_config_override_arg(candidate)
                    if res is not None:
                        config_overrides[res[0]] = res[1]
                    else:
                        unsupported_args.append(arg)
                else:
                    unsupported_args.append(arg)
                    i += 1
                continue
            elif arg.startswith("--config=") or arg.startswith("-c="):
                opt, rest = arg.split("=", 1)
                i += 1
                res = _parse_config_override_arg(rest)
                if res is not None:
                    config_overrides[res[0]] = res[1]
                else:
                    unsupported_args.append(opt)
                continue
            elif arg in ("--profile", "-p"):
                profile_flag = arg
                if i + 1 < len(args):
                    cand_prof = args[i + 1].strip()
                    i += 2
                    if cand_prof and re.fullmatch(r"[a-zA-Z0-9_-]+", cand_prof):
                        selected_profile = cand_prof
                    else:
                        unsupported_args.append(arg)
                else:
                    unsupported_args.append(arg)
                    i += 1
                continue
            elif arg.startswith("--profile=") or arg.startswith("-p="):
                opt, rest = arg.split("=", 1)
                profile_flag = opt
                i += 1
                cand_prof = rest.strip()
                if cand_prof and re.fullmatch(r"[a-zA-Z0-9_-]+", cand_prof):
                    selected_profile = cand_prof
                else:
                    unsupported_args.append(opt)
                continue
            elif any(arg.startswith(prefix) for prefix in ("--trace-exporter", "--otel-")):
                # Redactar valor sensible omitiendo cualquier dato tras '='
                opt_name = arg.split("=", 1)[0]
                unsupported_args.append(opt_name)
                i += 1
                continue
            i += 1

    if unsupported_args:
        return False, f"unsupported_args:{unsupported_args[0]}", None

    effective_codex_home = Path(env["CODEX_HOME"]) if env and "CODEX_HOME" in env else codex_home()
    if config_path is not None:
        resolved_path = Path(config_path)
    else:
        resolved_path = effective_codex_home / "config.toml"

    if not resolved_path.is_file():
        return False, f"missing_config:{resolved_path}", None

    try:
        raw_bytes = resolved_path.read_bytes()
    except OSError as exc:
        return False, f"unreadable_config:{resolved_path}:{exc}", None

    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return False, f"invalid_config:{resolved_path}:{exc}", None

    if not isinstance(data, dict):
        return False, f"invalid_config:{resolved_path}:no es una tabla", None

    if selected_profile:
        # Documentación oficial de Codex CLI: --profile/-p carga $CODEX_HOME/NAME.config.toml
        profile_file = effective_codex_home / f"{selected_profile}.config.toml"
        try:
            resolved_home = effective_codex_home.resolve()
            resolved_profile = profile_file.resolve()
            resolved_profile.relative_to(resolved_home)
        except (ValueError, RuntimeError):
            return False, f"unsupported_args:{profile_flag}", None

        if profile_file.is_file():
            try:
                prof_bytes = profile_file.read_bytes()
                prof_data = tomllib.loads(prof_bytes.decode("utf-8"))
                if not isinstance(prof_data, dict):
                    return False, f"invalid_config:{profile_file}:perfil no es una tabla", None
                _deep_merge_dict(data, prof_data)
            except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
                return False, f"invalid_config:{profile_file}:{exc}", None
            except OSError as exc:
                return False, f"unreadable_config:{profile_file}:{exc}", None
        else:
            # Perfil desconocido o no encontrado: redacción estricta, NUNCA incluir el valor del perfil
            return False, f"unsupported_args:{profile_flag}", None

    # Aplicar overrides en memoria
    for override_key, override_val in config_overrides.items():
        parts = override_key.split(".")
        curr = data
        for part in parts[:-1]:
            if part not in curr or not isinstance(curr[part], dict):
                curr[part] = {}
            curr = curr[part]
        curr[parts[-1]] = override_val

    root_te = data.get("trace_exporter")
    otel_sec = data.get("otel")
    otel_te = otel_sec.get("trace_exporter") if isinstance(otel_sec, dict) else None

    clean_root_te = root_te.strip().strip("'\"").lower() if isinstance(root_te, str) else None
    clean_otel_te = otel_te.strip().strip("'\"").lower() if isinstance(otel_te, str) else None

    if (clean_root_te in ("none", "false", "0")) or (
        clean_otel_te in ("none", "false", "0")
    ) or (root_te is False) or (otel_te is False):
        return False, "exporter_disabled", None

    te_table: dict[str, object] | None = None
    if isinstance(otel_sec, dict):
        te = otel_sec.get("trace_exporter")
        if isinstance(te, dict):
            if "otlp-http" in te:
                if not isinstance(te["otlp-http"], dict):
                    return False, f"invalid_config:{resolved_path}:[otel.trace_exporter.otlp-http] no es tabla", None
                te_table = te["otlp-http"]
            else:
                return False, "no_exporter", None
        elif isinstance(te, str) and te.strip().lower() == "otlp-http":
            te_table = {}
        elif te is not None:
            return False, "no_exporter", None
    elif isinstance(root_te, str) and root_te.strip().lower() == "otlp-http":
        te_table = {}
    elif root_te is not None:
        return False, "no_exporter", None

    if te_table is None:
        return False, "no_exporter", None

    proto = te_table.get("protocol")
    if proto is not None:
        if not isinstance(proto, str) or proto.strip().lower() not in (
            "json", "binary"
        ):
            return False, f"invalid_config:{resolved_path}:protocolo no soportado", None

    effective_env = env if env is not None else os.environ

    # Validar LANGFUSE_PROXY_URL si está presente en el entorno
    env_proxy_url = effective_env.get("LANGFUSE_PROXY_URL")
    if env_proxy_url is not None:
        valid_env_url = validate_telemetry_endpoint(env_proxy_url)
        if valid_env_url is None:
            return False, f"invalid_config:{resolved_path}:endpoint inválido", None

    # Validar puerto derivado de PROXY_PORT si está presente
    default_port = effective_env.get("PROXY_PORT", "4318")
    derived_url = f"http://127.0.0.1:{default_port}/v1/traces"
    valid_derived_url = validate_telemetry_endpoint(derived_url)
    if valid_derived_url is None:
        return False, f"invalid_config:{resolved_path}:endpoint inválido", None

    default_url = (validate_telemetry_endpoint(env_proxy_url) if env_proxy_url else None) or valid_derived_url

    toml_endpoint = te_table.get("endpoint")
    raw_endpoint = toml_endpoint if toml_endpoint is not None else default_url
    valid_endpoint = validate_telemetry_endpoint(raw_endpoint)
    if valid_endpoint is None:
        return False, f"invalid_config:{resolved_path}:endpoint inválido", None
    endpoint = valid_endpoint

    if not proxy_alive(endpoint, timeout=proxy_timeout):
        sanitized_ep = sanitize_endpoint_url(endpoint)
        return False, f"proxy_unreachable:{sanitized_ep}", sanitized_ep

    return True, "ok", endpoint


def ticket_id(cwd: Path | None = None) -> str:
    cwd = cwd or Path.cwd()
    override = os.environ.get("GOVAI_TICKET", "").strip()
    if override and TICKET_OVERRIDE_RE.fullmatch(override):
        return override
    pull_request_branch = os.environ.get("GITHUB_HEAD_REF", "").strip()
    if pull_request_branch:
        match = TICKET_PATTERN.search(pull_request_branch)
        if match:
            return match.group(1)
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "symbolic-ref", "--short", "HEAD"],
            capture_output=True, timeout=2, check=False,
        )
        branch = decode_process_output(result.stdout).strip()
    except (OSError, subprocess.SubprocessError):
        branch = ""
    match = TICKET_PATTERN.search(branch)
    return match.group(1) if match else "untracked"


def user_id(cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(
            ["git", "config", "user.email"], cwd=str(cwd or Path.cwd()),
            capture_output=True, timeout=2, check=False,
        )
        value = decode_process_output(result.stdout).strip()
    except (OSError, subprocess.SubprocessError):
        value = ""
    return value or os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
) -> None:
    """Escribe texto de forma atómica mediante fichero temporal, fsync y reemplazo."""
    target = Path(path)
    ensure_private_directory(target.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    tmp_path = Path(tmp_name)
    os.close(fd)
    try:
        set_private_permissions(tmp_path)
        with open(tmp_path, "w", encoding=encoding, newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def atomic_write_json(
    path: Path | str,
    value: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
    ensure_ascii: bool = False,
) -> None:
    """Escribe un objeto JSON de forma atómica mediante fichero temporal y reemplazo."""
    raw = json.dumps(
        value,
        indent=indent,
        sort_keys=sort_keys,
        ensure_ascii=ensure_ascii,
    ) + "\n"
    atomic_write_text(path, raw, encoding="utf-8")


def write_json(path: Path | str, value: object) -> None:
    atomic_write_json(path, value)


def upsert_env(path: Path | str, updates: Mapping[str, str]) -> None:
    """Actualiza o añade variables clave-valor preservando comentarios y formato."""
    target = Path(path)
    lines = target.read_text(encoding="utf-8-sig").splitlines() if target.exists() else []
    kv: dict[str, str] = {}
    order: list[tuple[str, str]] = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            order.append(("raw", line))
            continue
        k, _, v = s.partition("=")
        k = k.strip()
        kv[k] = v.strip()
        order.append(("kv", k))
    for k, v in updates.items():
        if k in kv:
            kv[k] = v
        else:
            order.append(("kv", k))
            kv[k] = v
    out: list[str] = []
    seen: set[str] = set()
    for kind, val in order:
        if kind == "raw":
            out.append(val)
        elif val not in seen:
            seen.add(val)
            out.append(f"{val}={kv[val]}")
    atomic_write_text(target, "\n".join(out) + "\n")


def read_json(path: Path | str, default: Any = None) -> Any:
    """Lee un fichero JSON soportando UTF-8 (con o sin BOM); devuelve default ante errores."""
    target = Path(path)
    if not target.is_file():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return default


def codex_hook_state(config_path: Path, key: str) -> dict:
    """Lee una entrada de confianza sin aceptar tablas malformadas ni mutarla."""
    value = read_toml(config_path)
    for part in ("hooks", "state", key):
        if not isinstance(value, dict):
            return {}
        value = value.get(part)
    return value if isinstance(value, dict) else {}


def codex_session_start_hash(group: dict, handler: dict) -> str:
    """Huella del handler command normalizado (contrato Codex 0.172.0)."""
    if not isinstance(group, dict) or not isinstance(handler, dict):
        return ""
    if set(group) - {"matcher", "hooks"} or set(handler) - {
            "type", "command", "commandWindows", "command_windows", "timeout",
            "async", "statusMessage", "additionalContextLimit"}:
        return ""
    command = handler.get("command")
    if "commandWindows" in handler and "command_windows" in handler:
        return ""
    windows_command = handler.get("commandWindows", handler.get("command_windows"))
    if (handler.get("type") != "command" or not isinstance(command, str)
            or (windows_command is not None and not isinstance(windows_command, str))):
        return ""
    if is_windows() and windows_command is not None:
        command = windows_command
    timeout = handler.get("timeout", 600)
    if timeout is None:
        timeout = 600
    asynchronous = handler.get("async", False)
    matcher = group.get("matcher")
    message = handler.get("statusMessage")
    limit = handler.get("additionalContextLimit")
    if (not command.strip() or type(timeout) is not int or not 0 <= timeout < 2**63
            or type(asynchronous) is not bool
            or (matcher is not None and not isinstance(matcher, str))
            or (message is not None and not isinstance(message, str))
            or (limit is not None and (type(limit) is not int or not 0 <= limit < 2**63))):
        return ""
    normalized = {"type": "command", "command": command,
                  "timeout": max(1, timeout), "async": asynchronous}
    if message is not None:
        normalized["statusMessage"] = message
    if limit is not None and limit != 2500:
        normalized["additionalContextLimit"] = limit
    identity = {"event_name": "session_start", "hooks": [normalized]}
    if matcher is not None:
        identity["matcher"] = matcher
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def read_toml(path: Path | str, default: Any = None) -> Any:
    """Lee un fichero TOML soportando UTF-8 (con o sin BOM); devuelve default ante errores."""
    target = Path(path)
    if not target.is_file():
        return default
    try:
        return tomllib.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        return default


def parse_csv_list(
    value: str | Iterable[str] | None,
    *,
    dedupe: bool = False,
    strip_chars: str = " \t\r\n",
) -> tuple[str, ...]:
    """Parsea una lista separada por comas o iterable de cadenas descartando elementos vacíos."""
    if value is None:
        return ()
    if isinstance(value, str):
        items = [part.strip(strip_chars) for part in value.split(",")]
    else:
        items = [str(part).strip(strip_chars) for part in value]
    cleaned = [part for part in items if part]
    if dedupe:
        seen: set[str] = set()
        deduped: list[str] = []
        for item in cleaned:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        return tuple(deduped)
    return tuple(cleaned)


def find_powershell() -> str | None:
    """Detect available PowerShell executable ('pwsh' or 'powershell')."""
    return shutil.which("pwsh") or shutil.which("powershell")


def reconfigure_utf8() -> None:
    """Configura stdout/stderr en UTF-8 reemplazando caracteres no mapeables."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding=getattr(stream, "encoding", None) or "utf-8",
                               errors="replace")


def file_sha256(path: Path | str) -> str:
    """Calcula SHA-256 de un fichero de forma determinista y eficiente por bloques."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _get_windows_identity() -> str:
    domain = os.environ.get("USERDOMAIN")
    username = os.environ.get("USERNAME")
    if domain and username:
        return f"{domain}\\{username}"
    return username or ""


def _protect_windows_acl(target: Path, *, is_dir: bool = False) -> None:
    identity = _get_windows_identity()
    if not identity:
        raise PermissionError(t_default("platform.acl_identity_missing"))
    perm = f"{identity}:(OI)(CI)(F)" if is_dir else f"{identity}:(F)"
    try:
        result = subprocess.run(
            ["icacls.exe", str(target), "/inheritance:r", "/grant:r", perm, "/c"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PermissionError(t_default("platform.acl_failed")) from exc
    if result.returncode:
        raise PermissionError(t_default("platform.acl_failed"))


def set_private_permissions(path: Path | str, *, is_dir: bool = False) -> None:
    """Fija permisos restrictivos o propaga el fallo sin declarar éxito."""
    target = Path(path)
    if is_windows():
        _protect_windows_acl(target, is_dir=is_dir)
        return
    current_mode = target.stat().st_mode & 0o777
    desired_mode = 0o700 if is_dir else 0o600
    if current_mode != desired_mode:
        target.chmod(desired_mode)


def ensure_private_directory(path: Path | str) -> Path:
    """Crea un directorio y toda su cadena con permisos restrictivos."""
    target = Path(path)
    missing: list[Path] = []
    current = target
    while not current.exists() and current != current.parent:
        missing.append(current)
        current = current.parent
    target.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing):
        set_private_permissions(directory, is_dir=True)
    set_private_permissions(target, is_dir=True)
    return target


def write_private_text(path: Path | str, value: str, *, encoding: str = "utf-8") -> None:
    """Escribe texto privado; valida la codificación antes de abrir el destino.

    La publicación transaccional del bundle gestiona el reemplazo del staging.
    Para reemplazar un archivo existente de forma atómica usa atomic_write_text.
    """
    raw = value.encode(encoding)
    target = Path(path)
    ensure_private_directory(target.parent)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        set_private_permissions(target)
        stream.truncate(0)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def json_dumps_bytes(
    value: Any,
    *,
    sort_keys: bool = False,
    ensure_ascii: bool = True,
    default: Any = None,
    indent: int | None = None,
) -> bytes:
    """Serializa un objeto a JSON codificado en bytes UTF-8."""
    return json.dumps(
        value,
        sort_keys=sort_keys,
        ensure_ascii=ensure_ascii,
        default=default,
        indent=indent,
    ).encode("utf-8")


def timestamp_tag(*, micro: bool = False, now: datetime.datetime | None = None) -> str:
    """Genera una marca temporal segura para nombres de archivo (%Y%m%d-%H%M%S[-f])."""
    dt = now or datetime.datetime.now(datetime.timezone.utc)
    fmt = "%Y%m%d-%H%M%S-%f" if micro else "%Y%m%d-%H%M%S"
    return dt.strftime(fmt)
