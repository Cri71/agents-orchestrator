"""Read-only replay of the cold-start observer."""

from __future__ import annotations

from pathlib import Path


def add_arguments(parser):
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--decision", type=Path, help="exported routing decision JSON")
    source.add_argument("--decision-id", type=int, help="read a decision from an explicit --db")
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--policy", metavar="default|FILE", help="override the recorded policy or built-in default")
    parser.add_argument("--hints", type=Path, help="explicit task facts in a JSON object")
    parser.add_argument("--evidence", type=Path, help="validated Phase 7B evidence artifact")
    parser.add_argument("--cutoff", help="training cutoff in ISO 8601 with timezone")
    parser.add_argument("--until", help="holdout end in ISO 8601 with timezone")
    parser.add_argument("--scope", type=Path, help="recorded calibration scope bindings as JSON")
    parser.add_argument("--reviewed-report-sha256", help="reviewed digest of the recomputed Phase 7B report")


def run(args):
    import json
    import sqlite3
    import sys
    from contextlib import closing

    from . import registry
    from . import requested_evidence as evidence
    from .cold_start import (
        ColdStartPolicy,
        TaskHints,
        advise,
        load_policy,
        replay_features,
        task_features,
    )
    from .router import VERSION, _digest
    from .store import Store

    try:
        if args.decision_id is not None:
            evidence.require(args.db is not None, "--decision-id requires an explicit --db")
            with closing(Store(args.db, read_only=True)) as store:
                record = store.routing_decision(args.decision_id)
        else:
            record = evidence.read(args.decision)
        snapshot = registry.load(args.registry)
        evidence.require(record is not None and record["router_version"] == VERSION
                         and record["registry_hash"] == snapshot.content_hash
                         and record["policy"]["ranking_registry_hash"] == snapshot.content_hash
                         and _digest(record["policy"]) == record["policy_hash"]
                         and record["context"].get("subrole") == "worker",
                         "replay needs a compatible worker routing decision and its original Registry")
        saved = record.get("cold_start", {})
        if "policy" in saved:
            evidence.require(_digest(saved["policy"]) == saved.get("policy_sha256"),
                             "cold-start policy digest mismatch")
        policy = (ColdStartPolicy(tuple(tuple(item) for item in saved["policy"]["preferences"]),
                                  saved["policy"]["version"])
                  if args.policy is None and "policy" in saved else load_policy(args.policy or "default"))
        if not args.hints and "features" in saved:
            features = replay_features(saved["features"])
        else:
            features = task_features(record["context"], hints=TaskHints(**evidence.read(args.hints))
                                     if args.hints else TaskHints())
        lookup = None
        options = (args.evidence, args.cutoff, args.until, args.scope, args.reviewed_report_sha256)
        if any(x is not None for x in options):
            from .cold_start_evidence import ReviewedArtifact
            from .requested_cli import timestamp

            evidence.require(all(x is not None for x in options), "all historical evidence options are required")
            lookup = ReviewedArtifact(evidence.load(args.evidence), timestamp(args.cutoff), timestamp(args.until),
                                      evidence.read(args.scope), args.reviewed_report_sha256)
        result = advise(record, snapshot, policy, features, lookup=lookup)
        result["recorded"] = {"recommendation": record["recommendation"], "reason": record["reason"]}
        print(json.dumps(result, indent=2, allow_nan=False, sort_keys=True))
    except (OSError, sqlite3.Error, ValueError, LookupError, TypeError, ArithmeticError, RecursionError):
        print("orch routing cold-start: invalid decision, scope, Registry, policy or evidence", file=sys.stderr)
        return 2
    return 0
