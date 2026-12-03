"""Portable diagnostics used by the installed CLI and local UI."""
from __future__ import annotations

import json
import os
import pathlib
import platform
import re
import shlex
import shutil

from governance_ai.core.platform import (
    codex_home,
    codex_hook_state,
    codex_session_start_hash,
    config_dir,
    inspect_codex_telemetry,
    load_env,
    proxy_alive,
    read_json,
    ticket_id,
    validate_telemetry_endpoint,
)
from governance_ai.core.i18n import detect, t


def _extract_hook_executable(command: str) -> str | None:
    """Devuelve el ejecutable del handler tal y como lo escribe el instalador.

    Las dos formas reales están en `agent/setup.py`: `cmd.exe /d /s /c "..."` en
    Windows y `shlex.quote(path) hook session-start` en POSIX. Partir por espacios
    rompía la ruta en cuanto el usuario tenía un espacio en su perfil —
    `C:\\Users\\Nombre Apellido\\...`— y el doctor pintaba rojo una instalación sana.
    """
    if "hook session-start" not in command:
        return None
    if command.strip().lower().startswith("cmd"):
        m = re.search(r'/[cC]\s+""?([^"]+)"?\s+hook\s+session-start', command, re.IGNORECASE)
        return m.group(1).strip().strip('"') if m else None
    try:
        parts = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        parts = command.split()
    if not parts:
        return None
    return parts[0].strip('"') if os.name == "nt" else parts[0]


def _is_executable_valid(exe: str | None) -> bool:
    """Un hook que apunta a un ejecutable inexistente no arranca: eso es rojo.

    Sin excepciones por nombre. Dar por bueno `govai` sin comprobarlo dejaría sin
    verificar justo el caso que instala el producto.
    """
    if not exe:
        return False
    if "/" in exe or "\\" in exe:
        return pathlib.Path(exe).is_file() and (os.name == "nt" or os.access(exe, os.X_OK))
    return shutil.which(exe) is not None


def _has_valid_session_start_hook(json_path: pathlib.Path) -> bool:
    data = read_json(json_path)
    if not isinstance(data, dict):
        return False
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        return False
    session_groups = hooks.get("SessionStart", [])
    if not isinstance(session_groups, list):
        return False
    for group in session_groups:
        if not isinstance(group, dict):
            continue
        hook_list = group.get("hooks", [])
        if not isinstance(hook_list, list):
            continue
        for h in hook_list:
            if isinstance(h, dict):
                cmd = h.get("command", "")
                if isinstance(cmd, str) and "hook session-start" in cmd:
                    exe = _extract_hook_executable(cmd)
                    if _is_executable_valid(exe):
                        return True
    return False


def _exporter_enabled(value: object) -> bool:
    """El bloque que instala el producto es `[otel.trace_exporter.otlp-http]`: una tabla.

    `trace_exporter = "none"` es la forma de apagarlo, y con el `bool()` a secas daba
    verde. Se aceptan la tabla no vacía y un nombre de exportador explícito, nunca el
    apagado.
    """
    if isinstance(value, dict):
        return bool(value)
    return isinstance(value, str) and value.strip().lower() not in ("", "none")


def _codex_otel_valid(config_path: pathlib.Path, env: dict[str, str] | None = None, proxy_timeout: float = 1.0) -> bool:
    if not config_path.is_file():
        return False
    try:
        import tomllib
        content = config_path.read_text(encoding="utf-8-sig")
        data = tomllib.loads(content)
        if not isinstance(data, dict):
            return False
        te = data.get("trace_exporter")
        otel = data.get("otel")
        otel_te = otel.get("trace_exporter") if isinstance(otel, dict) else None
        if te is not None and not _exporter_enabled(te):
            return False
        if otel_te is not None and not _exporter_enabled(otel_te):
            return False
    except Exception:
        return False
    try:
        ok, _, _ = inspect_codex_telemetry(config_path=config_path, env=env, proxy_timeout=proxy_timeout)
        return ok
    except Exception:
        return False


def _codex_hook_trusted(config: pathlib.Path, hooks: pathlib.Path) -> bool:
    """Comprueba la confianza de la definición actual, sin escribir aprobaciones."""
    state_path = hooks.with_name(hooks.name + ".govai-state.json")
    install_state = read_json(state_path)
    if not isinstance(install_state, dict):
        return False
    key = install_state.get("trust_key", "")
    if not isinstance(key, str) or not key.startswith(f"{hooks}:session_start:"):
        return False
    try:
        group_index, handler_index = (int(value) for value in key.rsplit(":", 2)[1:])
        if key != f"{hooks}:session_start:{group_index}:{handler_index}" or min(group_index, handler_index) < 0:
            return False
        group = read_json(hooks)["hooks"]["SessionStart"][group_index]
        handler = group["hooks"][handler_index]
        if not isinstance(handler, dict) or handler.get("command") != install_state.get("command"):
            return False
        expected = codex_session_start_hash(group, handler)
    except (TypeError, KeyError, IndexError, ValueError, UnicodeError):
        return False
    current = codex_hook_state(config, key)
    if current.get("enabled", True) is not True:
        return False
    trusted = current.get("trusted_hash", "")
    return bool(expected and isinstance(trusted, str) and trusted == expected)


def inspect(*, proxy_timeout: float = 1.0,
            lang: str | None = None) -> list[dict[str, str]]:
    env = load_env()
    merged = dict(env, **os.environ)
    # CODEX_HOME puede llegar desde el fichero de entorno gestionado por GovAI
    # o desde el proceso. Resolverlo después de fusionar ambos evita que
    # `doctor` inspeccione accidentalmente ~/.codex cuando el launcher usa otro
    # hogar de Codex. Las variables explícitas del proceso siguen ganando.
    effective_codex_home = pathlib.Path(merged.get("CODEX_HOME", str(codex_home())))
    hooks = effective_codex_home / "hooks.json"
    codex_config = effective_codex_home / "config.toml"
    claude = pathlib.Path.home() / ".claude/settings.json"
    checks: list[dict[str, str]] = []
    lang = detect(lang or "")

    try:
        _, _, codex_endpoint = inspect_codex_telemetry(
            config_path=codex_config, env=merged, proxy_timeout=proxy_timeout
        )
    except Exception:
        codex_endpoint = None

    effective_proxy_url = codex_endpoint or merged.get(
        "LANGFUSE_PROXY_URL", "http://127.0.0.1:4318/v1/traces"
    )

    def message(key: str, **values: object) -> str:
        value = t(key, lang)
        return value.format(**values) if values else value

    # `id` es la clave i18n sin prefijo: identificador estable e independiente del
    # idioma. `check` sigue siendo prosa traducida, así que casar contra ella hace
    # que un entorno en inglés se vuelva verde por no encontrar la cadena — un falso
    # verde peor que un rojo. Todo consumidor automático debe leer `id`.
    def add(key: str, ok: bool, fix: str = "", category: str = "base") -> None:
        checks.append({"id": key.split(".", 1)[-1], "check": message(key),
                       "status": "ok" if ok else "fail",
                       "fix": "" if ok else fix, "category": category})

    def info(key: str, category: str = "providers", **values: object) -> None:
        checks.append({"id": key.split(".", 1)[-1], "check": message(key, **values),
                       "status": "info", "fix": "", "category": category})

    add("diag.credentials", bool(merged.get("LANGFUSE_PUBLIC_KEY")
                                 and merged.get("LANGFUSE_SECRET_KEY")),
        message("diag.fill_env", path=config_dir() / "env"), category="base")
    valid_proxy = validate_telemetry_endpoint(effective_proxy_url)
    add("diag.proxy", bool(valid_proxy and proxy_alive(effective_proxy_url, timeout=proxy_timeout)),
        message("diag.start_proxy"), category="service")
    add("diag.codex_hooks", hooks.is_file(), message("diag.install_agent"), category="codex")
    add("diag.codex_hook", _has_valid_session_start_hook(hooks),
        message("diag.configure_codex"), category="codex")
    add("diag.codex_trust", _codex_hook_trusted(codex_config, hooks),
        message("diag.trust_codex"), category="codex")
    add("diag.codex_otel", _codex_otel_valid(codex_config, env=merged, proxy_timeout=proxy_timeout),
        message("diag.add_otel"), category="codex")
    add("diag.claude_hook", _has_valid_session_start_hook(claude),
        message("diag.configure_claude"), category="claude")
    add("diag.ticket", ticket_id() != "untracked", message("diag.use_ticket"), category="branch")

    if merged.get("JIRA_BASE_URL") and merged.get("JIRA_API_TOKEN"):
        detail = merged["JIRA_BASE_URL"]
        if merged.get("JIRA_COST_FIELD"):
            detail += f", {merged['JIRA_COST_FIELD']}"
        info("diag.jira_configured", detail=detail)
        if not merged.get("JIRA_COST_FIELD"):
            info("diag.jira_scale")
    else:
        info("diag.jira_missing")
    if merged.get("TRELLO_KEY") and merged.get("TRELLO_TOKEN"):
        info("diag.trello_configured",
             detail=merged.get("TRELLO_BOARD_MAP", "sin mapa de tableros"))
    else:
        info("diag.trello_missing")
    providers = config_dir() / "providers.toml"
    info("diag.providers_present" if providers.is_file() else "diag.providers_missing")
    return checks


def capture(*, as_json: bool = False, proxy_timeout: float = 1.0,
            lang: str | None = None) -> tuple[int, str]:
    inspect_options = {"lang": lang} if lang is not None else {}
    checks = inspect(proxy_timeout=proxy_timeout, **inspect_options)
    rc = 1 if any(item["status"] == "fail" for item in checks) else 0
    if as_json:
        system = platform.system().lower()
        name = "windows" if system == "windows" else ("macos" if system == "darwin" else "linux")
        return rc, json.dumps({"platform": name,
                               "total": len(checks),
                               "fails": sum(item["status"] == "fail" for item in checks),
                               "checks": checks}, ensure_ascii=False)
    lines = [f"[{item['status']}] {item['check']}"
             + (f" — {item['fix']}" if item["fix"] else "") for item in checks]
    return rc, "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import sys
    argv = sys.argv[1:] if argv is None else argv
    rc, output = capture(as_json="--json" in argv)
    print(output)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
