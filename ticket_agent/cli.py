"""Handle support tickets using a settings file."""

from __future__ import annotations

import argparse
import sys
from datetime import date

from . import inboxes, tools
from .classify import ClaudeClassifier, ReplayClassifier
from .config import load
from .models import ConfigError, ServiceDown
from .runner import run
from .state import State


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ticket-agent", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check a settings file")
    go = commands.add_parser("run", help="handle new tickets once")
    for command in (check, go):
        command.add_argument("config", help="path to agent.yaml")
    go.add_argument("--dry-run", action="store_true", help="show decisions, save and send nothing")
    go.add_argument("--replay", metavar="FILE", help="use saved answers instead of calling Claude")
    go.add_argument("--state", help="where to remember handled tickets (default: next to config)")
    go.add_argument("--today", type=date.fromisoformat, help="pretend it is this date (YYYY-MM-DD)")
    args = parser.parse_args(argv)

    sys.path.insert(0, ".")  # so `type: python` finds modules in the current folder
    try:
        config = load(args.config)
        connected = {n: tools.build(n, o, config.base) for n, o in config.tools.items()}
        inbox = inboxes.build(config.inbox, config.base)
        if args.command == "check":
            print(f"OK: {len(config.types)} ticket types, {len(connected)} tools, "
                  f"{config.mode} mode")
            return 0
        classifier = ReplayClassifier(args.replay) if args.replay else ClaudeClassifier(config)
        path = ":memory:" if args.dry_run and not args.state else (
            args.state or config.base / "state.db")
        state = State(path)
        try:
            totals = run(config, inbox, classifier, connected, state, args.today, args.dry_run)
        finally:
            state.close()
    except ConfigError as error:
        print(f"Settings problem: {error}", file=sys.stderr)
        return 1
    except ServiceDown as error:
        print(f"Stopped: {error}. Remaining tickets will be tried next run.", file=sys.stderr)
        return 2
    print(", ".join(f"{n} {action}" for action, n in sorted(totals.items())) or "No new tickets")
    return 0
