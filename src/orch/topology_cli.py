"""Offline analysis and read-only replay of topology advice."""

from __future__ import annotations

from pathlib import Path


def add_arguments(parser):
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path, help="versioned topology decision input JSON")
    source.add_argument("--run-id", type=int, help="saved advice in an explicit --db")
    parser.add_argument("--stage", choices=("pre_plan", "post_plan"), default="post_plan")
    parser.add_argument("--policy", metavar="default|FILE")
    parser.add_argument("--hints", type=Path, help="supplement unknown Phase 7C task facts")
    parser.add_argument("--evidence", type=Path, help="inspect a Phase 7B portable evidence artifact")
    parser.add_argument("--cutoff", help="ISO 8601 calibration cutoff")
    parser.add_argument("--until", help="ISO 8601 end of holdout")
    parser.add_argument("--reviewed-report-sha256")


def load_policy(setting):
    from .requested_evidence import read
    from .topology_advisor import TopologyPolicy

    return TopologyPolicy() if setting == "default" else TopologyPolicy(**read(Path(setting)))


def _inputs(data, stage):
    from .cold_start import TaskHints, task_features
    from .topology_advisor import (
        VERSION,
        Admission,
        Node,
        TopologyLimits,
        WorkflowBudget,
        ownership,
    )

    if (set(data) - {"version", "limits", "task", "plan", "admission", "shared_state", "as_of", "workflow_budget"}
            or type(data["version"]) is not int or data["version"] != VERSION):
        raise ValueError("invalid topology input")
    limits = TopologyLimits(**data["limits"])
    task = dict(data.get("task", {}))
    context = {"requirements": {name: {"value": value, "source": "explicit"} for name, value in (
        ("task_type", task.pop("category", None)), ("size", task.pop("size", None)),
        ("permission", limits.permission), ("workspace", limits.workspace),
    )}}
    facts = task_features(context, hints=TaskHints(**task))
    plan = data.get("plan")
    if stage == "pre_plan" and plan is not None:
        raise ValueError("pre-plan cannot consume a plan")
    nodes = None
    if plan is not None:
        if not isinstance(plan, list):
            raise ValueError("invalid topology plan")
        nodes = []
        for row in plan:
            if not isinstance(row, dict) or set(row) - {"id", "depends_on", "files"}:
                raise ValueError("invalid topology plan node")
            nodes.append(Node(row["id"], row.get("depends_on"), ownership(row.get("files"))))
        nodes = tuple(nodes)
    budget = data.get("workflow_budget")
    return (limits, facts, nodes, Admission(**data.get("admission", {})), data.get("shared_state", "unknown"),
            WorkflowBudget(**budget) if budget is not None else None)


def run(args):
    import json
    import sqlite3
    import sys
    from contextlib import closing

    from .cold_start import CalibrationSnapshot, TaskHints, apply_hints, replay_features
    from .requested_cli import timestamp
    from .requested_evidence import read, require
    from .router import _digest
    from .store import Store
    from .topology_advisor import (
        VERSION,
        Admission,
        Node,
        TopologyLimits,
        TopologyPolicy,
        WorkflowBudget,
        dependency_structure,
        recommend,
        reconcile_plan,
        topology_history,
        validate_boundary,
    )

    try:
        saved = None
        if args.run_id is not None:
            require(args.db is not None, "--run-id requires an explicit --db")
            with closing(Store(args.db, read_only=True)) as store:
                row = store.run(args.run_id)
                require(row is not None, "unknown run")
                stored = json.loads(row["config_json"]).get("topology_advice", {})
                saved = stored[args.stage]
                execution = {"topology": row["topology"], "reason": row["topology_reason"]}
                as_of = row["created_at"]
            original = saved["advice"]
            require(original["version"] == VERSION and original["stage"] == args.stage
                    and _digest(original) == saved["sha256"]
                    and _digest(original["policy"]) == original["policy_sha256"], "invalid stored advice digest")
            limits = TopologyLimits(**original["limits"])
            facts = replay_features(original["features"])
            nodes = None if original["plan"] is None else tuple(Node(**n) for n in original["plan"])
            admission = Admission(**original["admission"])
            shared = original["shared_state"]["value"]
            default_policy = TopologyPolicy(**original["policy"])
            plan_source = original.get("plan_source") or "operator"
            budget = original.get("workflow_budget")
            budget = WorkflowBudget(**budget) if budget is not None else None
            validate_boundary(args.stage, facts, nodes)
            require(original.get("plan_sha256") is None or _digest(original["plan"]) == original["plan_sha256"],
                    "invalid stored topology graph digest")
            require(shared in ("unknown", "shared", "isolated") and plan_source in ("operator", "planner"),
                    "invalid stored topology scope")
        else:
            data = read(args.input)
            as_of = data.get("as_of")
            execution = None
        options = (args.evidence, args.cutoff, args.until, args.reviewed_report_sha256)
        supplied = any(option is not None for option in options)
        if saved and not (args.hints or args.policy or supplied):
            result = {**saved, "replay": "recorded"}
        else:
            if not saved:
                limits, facts, nodes, admission, shared, budget = _inputs(data, args.stage)
                default_policy = TopologyPolicy()
                plan_source = "operator"
            policy = load_policy(args.policy) if args.policy else default_policy
            hints = read(args.hints) if args.hints else None
            if hints is not None:
                if hints.keys() & {"worker_concurrency", "agents", "ownership", "files", "plan", "dependencies",
                                   "depends_on", "shared_state", "admission", "budget_slots", "workflow_budget"}:
                    print("orch routing topology: topology_hint_targets_frozen_structure", file=sys.stderr)
                    return 2
                if args.stage == "post_plan":
                    facts = reconcile_plan(facts, nodes, dependency_structure(nodes), plan_source)
                facts = apply_hints(facts, TaskHints(**hints))
            history = original["history"] if saved else None
            if supplied:
                require(all(option is not None for option in options), "all historical evidence options are required")
                frozen = CalibrationSnapshot(read(args.evidence), timestamp(args.cutoff), timestamp(args.until))

                class FileLookup:
                    def snapshot(self):
                        return frozen

                history = topology_history(FileLookup(), args.reviewed_report_sha256, as_of)
            advice = recommend(args.stage, facts, limits, policy, nodes=nodes, admission=admission,
                               shared_state=shared, history=history, budget=budget, plan_source=plan_source)
            if hints is not None:
                advice["hints"] = hints
            result = {"advice": advice, "sha256": _digest(advice), "replay": "counterfactual" if saved else "offline"}
            if saved:
                result["recorded"] = saved
        result["actual_execution"] = execution
        print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
    except (OSError, sqlite3.Error, AttributeError, LookupError, TypeError, ValueError, ArithmeticError, RecursionError):
        print("orch routing topology: invalid or unavailable topology input or advice", file=sys.stderr)
        return 2
    return 0
