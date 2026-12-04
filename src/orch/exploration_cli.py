"""File-only commands for inspecting frozen exploration proposals."""

import sys
from decimal import Decimal
from pathlib import Path


def options(parser):
    commands = parser.add_subparsers(dest="exploration_cmd", required=True)
    config = commands.add_parser("config", help="validate and show an offline configuration")
    evaluate = commands.add_parser("evaluate", help="propose from saved routing-show JSON")
    evaluate.add_argument("input", type=Path)
    evaluate.add_argument("--execution-uid", help="stable execution UID when absent from the routing record")
    evaluate.add_argument("--task-safety", type=Path, help="explicit safety facts for this decision")
    replay = commands.add_parser("replay", help="validate and show the original saved proposal")
    replay.add_argument("input", type=Path)
    counterfactual = commands.add_parser("counterfactual", help="evaluate a hypothetical change to a saved proposal")
    counterfactual.add_argument("input", type=Path)
    counterfactual.add_argument("--exclude-profile", action="append", default=[])
    for command in (config, evaluate, counterfactual):
        command.add_argument("--config", type=Path, help="explicit offline policy configuration JSON")


def _exact_number(text):
    value = float(text)
    if Decimal(text) != Decimal(str(value)):
        raise ValueError("JSON numbers must round-trip through their decimal representation")
    return value


def run(args):
    from dataclasses import asdict

    from . import exploration
    from .requested_evidence import read
    from .router import encode

    try:
        command = args.exploration_cmd
        path = getattr(args, "config", None)
        config = exploration.Config(**read(path, parse_float=_exact_number)) if path is not None else None
        if command == "config":
            result = asdict(config or exploration.Config())
        elif command == "evaluate":
            result = exploration.evaluate(read(args.input), config or exploration.Config(),
                                          execution_uid=args.execution_uid,
                                          task_safety=read(args.task_safety) if args.task_safety else None)
        elif command == "replay":
            result = exploration.replay(read(args.input, parse_float=_exact_number))
        else:
            result = exploration.counterfactual(read(args.input, parse_float=_exact_number), config,
                                               exclude_profiles=args.exclude_profile)
        print(encode(result))
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RecursionError) as exc:
        print(f"orch routing exploration: {exc}", file=sys.stderr)
        return 2
    return 0
