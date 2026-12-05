"""Read-only inspection of offline proposals and recorded Shadow advice."""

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
    shadow = commands.add_parser("shadow", help="inspect original saved Shadow advice")
    shadow.add_argument("decision_id", type=int)
    shadow.add_argument("--counterfactual-config", type=Path, help="explicit alternate policy configuration")
    shadow.add_argument("--exclude-profile", action="append", default=[], help="exclude from a counterfactual pool")
    coverage = commands.add_parser("coverage", help="report exact Shadow opportunities and proposals")
    coverage.add_argument("--run-id", type=int)
    coverage.add_argument("--live", action="store_true", help="report actual live assignment decisions")
    plan = commands.add_parser("plan-review", help="compute exact approval bindings from reviewed Planner JSON")
    plan.add_argument("input", type=Path)
    plan.add_argument("--cwd", type=Path, required=True)
    plan.add_argument("--goal", required=True)
    plan.add_argument("--max-tasks", type=int, default=20)
    coverage.add_argument("--profile", action="append", default=[], help="requested profile to include even if absent")
    coverage.add_argument("--evidence-db", type=Path, help="trusted, provenance-screened evidence Store for linkage")
    for command in (config, evaluate, counterfactual):
        command.add_argument("--config", type=Path, help="explicit offline policy configuration JSON")


def _exact_number(text):
    value = float(text)
    if Decimal(text) != Decimal(str(value)):
        raise ValueError("JSON numbers must round-trip through their decimal representation")
    return value


def run(args):
    import sqlite3
    from dataclasses import asdict

    from . import exploration
    from .requested_evidence import read, require
    from .router import encode

    try:
        command = args.exploration_cmd
        path = getattr(args, "config", None)
        config = exploration.Config(**read(path, parse_float=_exact_number)) if path is not None else None
        if command in ("shadow", "coverage"):
            result = _recorded(args)
        elif command == "plan-review":
            from . import gitutil
            from .exploration_live import plan_binding, workspace_snapshot
            from .exploration_shadow import task_binding
            from .planner import parse_plan

            plan = parse_plan(encode(read(args.input)), args.max_tasks)
            base = gitutil.head_commit(args.cwd)
            workspace = workspace_snapshot(args.cwd, base)
            require(workspace is not None, "workspace cannot be bound to live approval")
            result = {"plan_sha256": plan_binding(args.goal, plan, args.cwd, base, workspace=workspace),
                      "tasks": {task.key: task_binding(args.goal, task, args.cwd, base) for task in plan}}
        elif command == "config":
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
    except (OSError, sqlite3.Error, ValueError, TypeError, LookupError, AttributeError, ArithmeticError,
            RecursionError) as exc:
        detail = ("unable to read or validate saved exploration records"
                  if command in ("shadow", "coverage") else str(exc))
        print(f"orch routing exploration: {detail}", file=sys.stderr)
        return 2
    return 0


def _recorded(args):
    from contextlib import ExitStack, closing

    from . import exploration
    from .config import default_db_path
    from .exploration_shadow import checked_advice
    from .requested_evidence import read, require
    from .store import Store, connect_existing

    with ExitStack() as resources:
        store = resources.enter_context(closing(Store(args.db or default_db_path(), read_only=True)))
        store.conn.execute("BEGIN")
        if args.exploration_cmd == "coverage":
            from .exploration_report import live_report, report

            profiles = exploration.Config(allow_profiles=args.profile).allow_profiles
            evidence = None
            if args.evidence_db is not None:
                evidence = resources.enter_context(closing(connect_existing(args.evidence_db, read_only=True)))
                evidence.execute("BEGIN")
            coverage = live_report if args.live else report
            return coverage(store, run_id=args.run_id, requested=profiles, evidence=evidence)
        decision = store.routing_decision(args.decision_id)
        require(decision is not None, "no such routing decision")
        advice = checked_advice(decision)
        require(advice is not None, "no saved exploration Shadow advice")
        result = {"kind": "orch_exploration_shadow_inspection_v1", "advice": advice,
                  "advice_sha256": decision["exploration_shadow_sha256"], "actual": decision["actual"]}
        if args.counterfactual_config is not None or args.exclude_profile:
            require(advice["proposal"] is not None, "no saved proposal inputs for counterfactual")
            config = (exploration.Config(**read(args.counterfactual_config, parse_float=_exact_number))
                      if args.counterfactual_config is not None else None)
            result["counterfactual"] = exploration.counterfactual(advice["proposal"], config,
                                                                exclude_profiles=args.exclude_profile)
        return result
