"""Operator commands for immutable offline performance estimates."""

import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

from . import registry
from .calibration import digest
from .cold_start import task_features
from .requested_cli import timestamp
from .requested_evidence import is_hash, read, require


def options(parser):
    commands = parser.add_subparsers(dest="performance_cmd", required=True)
    prepare = commands.add_parser("prepare", help="freeze validated evidence from an explicit read-only Store")
    prepare.add_argument("--db", type=Path, required=True)
    prepare.add_argument("--as-of", type=timestamp, required=True)
    prepare.add_argument("--output", type=Path, required=True)
    generate = commands.add_parser("generate", help="publish a candidate named by its content digest")
    generate.add_argument("input", type=Path)
    generate.add_argument("--input-sha256", required=True)
    generate.add_argument("--implementation", required=True)
    generate.add_argument("--cutoff", type=timestamp, required=True)
    generate.add_argument("--until", type=timestamp)
    generate.add_argument("--directory", type=Path, required=True)
    for name in ("inspect", "readiness", "validate", "review", "lookup", "compare", "replay"):
        command = commands.add_parser(name)
        command.add_argument("snapshot", type=Path)
        command.add_argument("--sha256", required=True)
        if name == "review":
            command.add_argument("--comparison", required=True)
            command.add_argument("--verdict", required=True, choices=("approve", "reject"))
            command.add_argument("--output", type=Path, required=True)
        if name == "lookup":
            command.add_argument("--stratum", required=True)
        if name == "compare":
            command.add_argument("other", type=Path)
            command.add_argument("--other-sha256", required=True)
        if name == "replay":
            command.add_argument("--decision", type=Path, required=True)
            command.add_argument("--registry", type=Path, required=True)
            command.add_argument("--scope", type=Path, required=True)
            command.add_argument("--review", type=Path)
            command.add_argument("--trusted-review-sha256")


def _replay(args):
    from . import materialised as estimates
    from .router import VERSION, replay_ranking

    decision = read(args.decision)
    reg = registry.load(args.registry)
    require(decision["router_version"] == VERSION
            and decision["registry_hash"] == decision["policy"]["ranking_registry_hash"] == reg.content_hash
            and digest(decision["policy"]) == decision["policy_hash"],
            "replay requires the recorded decision, policy and original Registry")
    baseline = replay_ranking(decision["candidates"], decision["policy"])
    lookup = estimates.MaterialisedLookup(
        args.snapshot, args.sha256, read(args.scope), review=estimates.read(args.review, limit=64 * 1024) if args.review else None,
        trusted_review=args.trusted_review_sha256,
    )
    return {"projection": asdict(lookup.lookup(decision, task_features(decision["context"]), baseline)),
            "live_eligible": False, "replay": "historical_counterfactual"}


def execute(args):
    from . import materialised as estimates

    command = args.performance_cmd
    if command == "prepare":
        frozen = estimates.prepare(args.db, args.as_of)
        estimates.publish(args.output, frozen)
        return {"sha256": frozen["sha256"], "observations": len(frozen["records"])}
    if command == "generate":
        frozen = estimates.read(args.input)
        require(is_hash(args.input_sha256) and frozen["sha256"] == args.input_sha256, "frozen input digest mismatch")
        doc = estimates.generate(frozen, implementation=args.implementation, cutoff=args.cutoff, until=args.until)
        output = args.directory / f"{doc['sha256']}.json"
        estimates.publish(output, doc)
        return {"status": "candidate", "sha256": doc["sha256"], "snapshot": str(output)}
    if command == "replay":
        return _replay(args)
    doc = estimates.load(args.snapshot, args.sha256)
    result = {"sha256": doc["sha256"], "status": "validated", "report_sha256": doc["report_sha256"]}
    if command == "inspect":
        result.update({k: doc[k] for k in ("kind", "implementation", "cutoff", "until", "counts", "quality",
                                           "strict_exact_model", "topology", "calibration_input_sha256")})
        result.update(as_of=doc["input"]["as_of"], strata={k: v["key"] for k, v in doc["estimates"].items()})
    elif command == "readiness":
        result.update(readiness=doc["readiness"], review_required=True)
    elif command == "review":
        binding = estimates.review_binding(doc, args.comparison, args.verdict)
        estimates.publish(args.output, binding)
        result.update(review_sha256=binding["sha256"], verdict=args.verdict)
    elif command == "lookup":
        require(is_hash(args.stratum), "invalid stratum identity")
        estimate = doc["estimates"].get(args.stratum)
        result.update(status="descriptive" if estimate else "missing_evidence", estimate=estimate)
    elif command == "compare":
        other = estimates.load(args.other, args.other_sha256)
        left, right = doc["estimates"], other["estimates"]
        result.update(other=other["sha256"], same_policy=doc["policy_sha256"] == other["policy_sha256"],
                      strata={k: {"selected": left.get(k), "other": right.get(k)}
                              for k in sorted(left.keys() | right.keys()) if left.get(k) != right.get(k)})
    return result


def run(args):
    try:
        result = execute(args)
    except (OSError, ValueError, sqlite3.Error, LookupError, TypeError, AttributeError, ArithmeticError,
            RecursionError) as exc:
        message = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(json.dumps({"status": "invalid_or_conflicting_evidence", "error": message}, sort_keys=True))
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0
