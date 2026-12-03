"""Safe JSON configuration for Codex and Claude Code hooks."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shlex
import shutil
import sys

from governance_ai.core.platform import (
    atomic_write_json, atomic_write_text, codex_home, codex_hook_state, file_sha256, read_json,
)
from governance_ai.core.i18n import t_default


_hash = file_sha256


def _command(executable: str) -> str:
    path = pathlib.Path(executable)
    if os.name == "nt":
        # Codex Windows builds can execute hook strings through either the
        # configured PowerShell or cmd.  An explicit cmd front door handles our
        # .cmd shim and keeps paths with spaces valid in both shells.
        return f'cmd.exe /d /s /c ""{path}" hook session-start"'
    return f"{shlex.quote(str(path))} hook session-start"


def _target(client: str, project: str | None = None) -> pathlib.Path:
    if client == "codex":
        return codex_home() / "hooks.json"
    if client != "claude":
        raise RuntimeError(f"cliente no soportado: {client}")
    base = pathlib.Path(project).expanduser().resolve() if project else pathlib.Path.home()
    return base / ".claude/settings.json"


def _read(path: pathlib.Path) -> dict:
    if not path.exists():
        return {}
    value = read_json(path)
    if value is None:
        raise RuntimeError(f"JSON inválido; no se modificó {path}")
    if not isinstance(value, dict):
        raise RuntimeError(f"la raíz de {path} no es un objeto JSON")
    return value


def _atomic_json(path: pathlib.Path, value: dict) -> None:
    atomic_write_json(path, value, indent=2, ensure_ascii=False)


def _session_groups(data: dict) -> list:
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise RuntimeError(t_default("agent.invalid_hook_structure"))
    groups = hooks.get("SessionStart", [])
    if not isinstance(groups, list):
        raise RuntimeError(t_default("agent.invalid_hook_structure"))
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
            raise RuntimeError(t_default("agent.invalid_hook_structure"))
        for hook in group.get("hooks", []):
            if not isinstance(hook, dict) or not isinstance(hook.get("command", ""), str):
                raise RuntimeError(t_default("agent.invalid_hook_structure"))
    return groups


def _commands(data: dict):
    for group in _session_groups(data):
        for hook in group.get("hooks", []):
            yield hook.get("command", "")


def _stale_owned_commands(data: dict, executable: str, client: str) -> set[str]:
    """Find only commands attributable to this install or its legacy hook."""
    current = _command(executable)
    executable_text = os.path.normcase(os.path.normpath(executable))
    legacy_script = codex_home() / "hooks" / "session-start-hook.py"
    legacy_owned = False
    if client == "codex" and legacy_script.is_file():
        try:
            legacy_owned = (
                "Portable SessionStart hook for Claude Code and Codex CLI"
                in legacy_script.read_text(encoding="utf-8-sig")
            )
        except OSError:
            pass
    stale = set()
    for candidate in _commands(data):
        if not isinstance(candidate, str):
            continue
        try:
            parts = shlex.split(candidate)
        except ValueError:
            continue
        same_runtime = (len(parts) == 3 and parts[1:] == ["hook", "session-start"]
                        and os.path.normcase(os.path.normpath(parts[0])) == executable_text)
        same_legacy = (legacy_owned and len(parts) == 2
                       and os.path.normcase(os.path.normpath(parts[1]))
                       == os.path.normcase(str(legacy_script))
                       and (os.path.normcase(os.path.normpath(parts[0]))
                            == os.path.normcase(sys.executable)
                            or parts[0].lower() in {"python", "python3", "python.exe",
                                                    "python3.exe", "py", "py.exe"}))
        if candidate != current and (same_runtime or same_legacy):
            stale.add(candidate)
    return stale


def _trust_key(target: pathlib.Path, data: dict, command: str) -> str:
    for group_index, group in enumerate(_session_groups(data)):
        for handler_index, hook in enumerate(group.get("hooks", [])):
            if hook.get("command") == command:
                return f"{target}:session_start:{group_index}:{handler_index}"
    return ""


def _trusted_hash(key: str) -> str:
    if not key:
        return ""
    trusted = codex_hook_state(codex_home() / "config.toml", key).get("trusted_hash", "")
    return trusted if isinstance(trusted, str) else ""


def _write_install_state(target: pathlib.Path, client: str, command: str,
                         backup: pathlib.Path, previous_trusted_hash: str,
                         *, adopted: bool = False) -> None:
    state = target.with_name(target.name + ".govai-state.json")
    value = {"client": client, "target": str(target), "command": command,
              "installed_hash": _hash(target),
              "backup": str(backup) if backup.exists() else "",
              "adopted": adopted}
    if client == "codex":
        value.update({"trust_key": _trust_key(target, _read(target), command),
                      "previous_trusted_hash": previous_trusted_hash})
    _atomic_json(state, value)


def install(client: str, executable: str, project: str | None = None) -> dict:
    target = _target(client, project)
    command = _command(executable)
    data = _read(target)
    stale = _stale_owned_commands(data, executable, client)
    state = target.with_name(target.name + ".govai-state.json")
    if command in set(_commands(data)) and not stale:
        previous_state = _read(state) if state.is_file() else {}
        if not previous_state or (client == "codex"
                                  and not previous_state.get("trust_key")):
            key = _trust_key(target, data, command)
            backup = target.with_name(target.name + ".govai-backup")
            _write_install_state(
                target, client, command, backup, _trusted_hash(key),
                adopted=not bool(previous_state) or bool(previous_state.get("adopted")),
            )
        return {"changed": False, "target": str(target), "command": command}

    backup = target.with_name(target.name + ".govai-backup")
    if target.exists() and not backup.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, backup)
    for previous in stale:
        _remove_command(data, previous)
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault("SessionStart", [])
    if command not in set(_commands(data)):
        group = {"hooks": [{"type": "command", "command": command, "timeout": 10,
                            "statusMessage": "Resolviendo ticket desde la rama…"}]}
        if client == "claude":
            group["matcher"] = "startup|resume|clear"
        groups.append(group)
    key = _trust_key(target, data, command) if client == "codex" else ""
    previous_trusted_hash = _trusted_hash(key)
    original = target.read_bytes() if target.exists() else None
    _atomic_json(target, data)
    try:
        _write_install_state(target, client, command, backup, previous_trusted_hash)
    except OSError as exc:
        try:
            if original is None:
                target.unlink(missing_ok=True)
            else:
                atomic_write_text(target, original.decode("utf-8"))
        except OSError as recovery_error:
            raise RuntimeError(t_default("agent.hook_recovery_failed").format(
                path=target)) from recovery_error
        raise RuntimeError(t_default("agent.hook_state_failed")) from exc
    return {"changed": True, "target": str(target), "command": command,
            "requires_trust": client == "codex"}


def _remove_command(data: dict, command: str) -> bool:
    session = _session_groups(data)
    changed = False
    kept_groups = []
    for group in session:
        hooks = group.get("hooks", []) or []
        kept = [hook for hook in hooks if hook.get("command") != command]
        changed |= len(kept) != len(hooks)
        if kept:
            updated = dict(group)
            updated["hooks"] = kept
            kept_groups.append(updated)
    if changed:
        if kept_groups:
            data["hooks"]["SessionStart"] = kept_groups
        else:
            data.get("hooks", {}).pop("SessionStart", None)
            if not data.get("hooks"):
                data.pop("hooks", None)
    return changed


def uninstall(client: str, project: str | None = None) -> dict:
    target = _target(client, project)
    state_path = target.with_name(target.name + ".govai-state.json")
    state = _read(state_path) if state_path.exists() else {}
    command = state.get("command", "")
    if not command:
        return {"changed": False, "target": str(target), "reason": "sin estado propio"}
    backup = pathlib.Path(state["backup"]) if state.get("backup") else None
    if target.exists() and _hash(target) == state.get("installed_hash"):
        if state.get("adopted"):
            data = _read(target)
            changed = _remove_command(data, command)
            if changed:
                _atomic_json(target, data)
        elif backup and backup.exists():
            os.replace(backup, target)
            changed = True
        else:
            target.unlink()
            changed = True
    elif target.exists():
        data = _read(target)
        changed = _remove_command(data, command)
        if changed:
            _atomic_json(target, data)
    else:
        changed = False
    state_path.unlink(missing_ok=True)
    return {"changed": changed, "target": str(target),
            "preserved_external_changes": bool(target.exists() and backup and backup.exists())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="govai agent configure")
    parser.add_argument("action", choices=("install", "uninstall"))
    parser.add_argument("client", choices=("codex", "claude"))
    parser.add_argument("--command")
    parser.add_argument("--project")
    args = parser.parse_args(argv)
    try:
        if args.action == "install":
            if not args.command:
                parser.error("install requiere --command")
            result = install(args.client, args.command, args.project)
        else:
            result = uninstall(args.client, args.project)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
