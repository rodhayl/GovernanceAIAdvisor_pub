"""Cross-platform Claude Code/Codex launcher with pre-start attribution."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from governance_ai.agent import governance
from governance_ai.agent.integrations import claude, codex
from governance_ai.core.platform import merged_environment, ticket_id, user_id
from governance_ai.providers.jira_hierarchy import format_attributes

ADAPTERS = {"claude": claude, "codex": codex}


def _codex_model_args(args: list[str], model: str) -> list[str]:
    """Enforce the policy model while preserving every unrelated Codex option."""
    clean = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            clean.extend(args[index:])
            break
        if arg in ("-m", "--model"):
            if index + 1 < len(args) and not args[index + 1].startswith("-"):
                index += 2
            else:
                index += 1
            continue
        if arg.startswith(("--model=", "-m=")):
            index += 1
            continue
        clean.append(arg)
        index += 1
    return ["--model", model, *clean]


def _claude_model_args(args: list[str], model: str) -> list[str]:
    """Normalize Claude's model options to the policy-approved model.

    Claude Code 2.1.227 expone `--model` y `--fallback-model`, y **no** tiene la
    forma corta `-m` (verificado con `claude --help`); tratarla como modelo se
    tragaría un argumento del usuario que significa otra cosa. `--fallback-model`
    sí se retira: dejarlo pasar permitiría que la sesión degradase sola a un modelo
    que la política no aprueba, que es justo lo que esta función existe para evitar.
    """
    normalized: list[str] = []
    model_inserted = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            if not model_inserted:
                normalized.extend(("--model", model))
                model_inserted = True
            normalized.extend(args[index:])
            break
        if arg in ("--model", "--fallback-model"):
            if arg == "--model" and not model_inserted:
                normalized.extend(("--model", model))
                model_inserted = True
            # Consume the value for the user's option when it is present.
            if index + 1 < len(args) and not args[index + 1].startswith("-"):
                index += 2
            else:
                index += 1
            continue
        if arg.startswith("--fallback-model="):
            index += 1
            continue
        if arg.startswith("--model="):
            if not model_inserted:
                normalized.extend(("--model", model))
                model_inserted = True
            index += 1
            continue
        normalized.append(arg)
        index += 1
    if not model_inserted:
        normalized.extend(("--model", model))
    return normalized


def build_environment(cli: str, cwd: Path | None = None, args: list[str] | None = None) -> tuple[dict[str, str], str]:
    if cli not in ADAPTERS:
        raise RuntimeError(f"CLI no soportado: {cli}")
    env = merged_environment(strict=True)
    ticket = ticket_id(cwd)
    env["TICKET_ID"] = ticket
    env["OTEL_RESOURCE_ATTRIBUTES"] = (
        f"ticket.id={ticket},user.id={user_id(cwd)},service.name={cli}-cli"
    )
    if env.get("JIRA_BASE_URL"):
        env["OTEL_RESOURCE_ATTRIBUTES"] += format_attributes(ticket, env=env)
    ADAPTERS[cli].configure_environment(env, args=args)
    return env, ticket


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in ADAPTERS:
        print("usage: govai launch {claude|codex} [args...]", file=sys.stderr)
        return 2
    cli, *args = argv
    try:
        env, ticket = build_environment(cli, args=args)
        # La decisión es del dominio; aquí solo se aplica. Un bloqueo levanta
        # SessionCancelled antes de que exista el proceso hijo.
        decision = governance.decide(cli, env, ticket, args)
        policy_model = governance.apply(decision, cli, env)
        if cli == "codex" and policy_model:
            args = _codex_model_args(args, policy_model)
        elif cli == "claude" and policy_model:
            args = _claude_model_args(args, policy_model)
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    executable = os.environ.get(f"GOVAI_{cli.upper()}_BIN", cli)
    try:
        return subprocess.run([executable, *args], env=env, check=False).returncode
    except FileNotFoundError:
        print(f"no se encontró {cli}; instala el CLI y vuelve a intentarlo", file=sys.stderr)
        return 127


if __name__ == "__main__":
    raise SystemExit(main())
