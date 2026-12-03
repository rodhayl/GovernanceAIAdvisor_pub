"""Portable SessionStart hook shared by Codex and Claude Code."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from governance_ai.core.platform import ticket_id


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        payload = {}
    raw_cwd = payload.get("cwd") if isinstance(payload, dict) else None
    cwd = Path(raw_cwd if isinstance(raw_cwd, str) and raw_cwd and "\0" not in raw_cwd
               else os.getcwd())
    current = ticket_id(cwd)
    launched = os.environ.get("TICKET_ID", "<sin-wrapper>")
    env_file = os.environ.get("CLAUDE_ENV_FILE")
    if env_file:
        with open(env_file, "a", encoding="utf-8") as stream:
            # Claude Code evaluates CLAUDE_ENV_FILE as shell code even on Windows
            # when the Claude process is backed by Bash.  Keep POSIX syntax as the
            # safe default; PowerShell is an explicit opt-in for hosts that really
            # source the file with PowerShell.
            powershell = os.environ.get(
                "GOVAI_HOOK_ENV_SHELL", "bash").lower() in ("powershell", "pwsh")
            stream.write((f"$env:TICKET_ID = '{current}'\n" if powershell
                          else f"export TICKET_ID={current}\n"))

    context = f"Ticket de Jira activo para esta sesión: {current}."
    mismatch = launched not in ("<sin-wrapper>", current)
    if mismatch:
        context += (f" ATENCION: la telemetria se lanzó como {launched}. "
                    "Cierra y relanza la sesión para reatribuir el coste.")
    result = {"hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": context}}
    if mismatch:
        result["systemMessage"] = (
            f"Telemetria etiquetada como {launched}; la rama indica {current}.")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
