"""Installed ``govai`` command.

The command is intentionally a thin router. Application behavior lives in the
agent, local UI and server entry points; shared business behavior lives below
``governance_ai`` and never depends on a repository checkout.
"""
from __future__ import annotations

import argparse
import sys

from governance_ai import __version__
from governance_ai.core.validation import positive_int


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # These two mature CLIs have their own parsers and option surface. Preserve
    # their exact argument order instead of duplicating it in the umbrella CLI.
    if argv[:1] == ["cost"]:
        from governance_ai.reporting.costs import main as costs_main
        return costs_main(argv[1:])
    if argv[:1] == ["budget"]:
        from governance_ai.reporting.budgets import main as budgets_main
        return budgets_main(argv[1:])
    if argv[:1] == ["governance"]:
        from governance_ai.reporting.governance_cli import main as governance_main
        return governance_main(argv[1:])
    parser = argparse.ArgumentParser(prog="govai")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="surface")
    launch = sub.add_parser("launch", help="launch Codex or Claude with attribution")
    launch.add_argument("client", choices=("codex", "claude"))
    launch.add_argument("arguments", nargs=argparse.REMAINDER)
    proxy = sub.add_parser("proxy", help="local OTLP proxy")
    proxy.add_argument("action", choices=("serve",))
    hook = sub.add_parser("hook", help="agent hook entry points")
    hook.add_argument("event", choices=("session-start",))
    agent = sub.add_parser("agent", help="install/remove AI client integration")
    agent.add_argument("action", choices=("configure", "unconfigure"))
    agent.add_argument("client", choices=("codex", "claude"))
    agent.add_argument("--command", dest="command_path")
    agent.add_argument("--project")
    ui = sub.add_parser("ui", help="local developer dashboard")
    ui.add_argument("action", choices=("serve",))
    server = sub.add_parser("server", help="organization server")
    server.add_argument("action", choices=("serve",))
    doctor = sub.add_parser("doctor", help="validate the installed telemetry path")
    doctor.add_argument("--json", action="store_true")
    config = sub.add_parser("config", help="manage shared Agent configuration")
    config_sub = config.add_subparsers(dest="config_action")
    config_pull = config_sub.add_parser("pull")
    config_pull.add_argument("server")
    config_pull.add_argument("--token", default="")
    config_remote = config_sub.add_parser(
        "remote-claude", help="manage private remote Claude telemetry")
    config_remote.add_argument("action", choices=("clear",))
    cost = sub.add_parser("cost", help="report task cost from Langfuse")
    cost.add_argument("arguments", nargs=argparse.REMAINDER)
    budget = sub.add_parser("budget", help="check task budgets")
    budget.add_argument("arguments", nargs=argparse.REMAINDER)
    governance = sub.add_parser(
        "governance", help="budget status, decision explanation and stable export")
    governance.add_argument("arguments", nargs=argparse.REMAINDER)
    sync = sub.add_parser("sync", help="write cost back to configured ticket providers")
    sync.add_argument("--days", type=positive_int, default=30)
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--force", action="store_true")
    pilot = sub.add_parser("pilot", help="collect or inspect the local pilot")
    pilot.add_argument("action", choices=("collect", "report"))
    weekly = sub.add_parser("weekly-report", help="generate the weekly HTML report")
    weekly.add_argument("--stdout", action="store_true")
    weekly.add_argument("--lang")
    args = parser.parse_args(argv)
    if not args.surface:
        parser.print_help()
        return 0
    if args.surface == "launch":
        from governance_ai.agent.launcher import main as launch_main
        return launch_main([args.client, *args.arguments])
    if args.surface == "proxy":
        from governance_ai.agent.proxy import main as proxy_main
        return proxy_main()
    if args.surface == "hook":
        from governance_ai.agent.hook import main as hook_main
        return hook_main()
    if args.surface == "agent":
        from governance_ai.agent.setup import main as setup_main
        action = "install" if args.action == "configure" else "uninstall"
        setup_args = [action, args.client]
        if args.command_path:
            setup_args += ["--command", args.command_path]
        if args.project:
            setup_args += ["--project", args.project]
        return setup_main(setup_args)
    if args.surface == "ui":
        from apps.local_ui.main import main as ui_main
        return ui_main([])
    if args.surface == "server":
        from apps.server.main import main as server_main
        return server_main([])
    if args.surface == "doctor":
        from governance_ai.diagnostics import main as doctor_main
        return doctor_main(["--json"] if args.json else [])
    if args.surface == "config":
        if args.config_action == "pull":
            from governance_ai.config_sync import main as config_main
            config_args = [args.server]
            if args.token:
                config_args += ["--token", args.token]
            return config_main(config_args)
        if args.config_action == "remote-claude":
            from governance_ai.core.remote_config import clear_remote_configuration
            from governance_ai.core.i18n import t_default
            cleared = clear_remote_configuration()
            print(t_default("cfg.remote_cleared" if cleared else "cfg.remote_absent"))
            return 0
        parser.error("config requires pull or remote-claude")
    if args.surface == "sync":
        from governance_ai.providers.dispatcher import run as sync_run
        return sync_run(days=args.days, dry_run=args.dry_run, force=args.force)[0]
    if args.surface == "pilot":
        from governance_ai.reporting import pilot as pilot_module
        rc, output = (pilot_module.collect_daily() if args.action == "collect"
                      else pilot_module.report())
        print(output)
        return rc
    if args.surface == "weekly-report":
        from governance_ai.reporting.weekly import main as weekly_main
        weekly_args = ["--stdout"] if args.stdout else []
        if args.lang:
            weekly_args += ["--lang", args.lang]
        return weekly_main(weekly_args)
    raise AssertionError(args.surface)


if __name__ == "__main__":
    raise SystemExit(main())
