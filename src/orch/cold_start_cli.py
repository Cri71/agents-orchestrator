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
    from dataclasses import replace

    from . import registry
    from . import requested_evidence as evidence
    from .cold_start import VERSION as ADVICE_VERSION
    from .cold_start import (
        CalibrationSnapshot,
        ColdStartPolicy,
        TaskHints,
        advise,
        apply_hints,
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
        features = None
        if saved:
            evidence.require(saved["version"] in (1, ADVICE_VERSION), "unsupported advisory version")
            if saved["version"] == ADVICE_VERSION or "cold_start_sha256" in record:
                evidence.require(_digest(saved) == record.get("cold_start_sha256"), "advisory digest mismatch")
            if "features" in saved:
                features = replay_features(saved["features"])
        if "policy" in saved:
            evidence.require(_digest(saved["policy"]) == saved.get("policy_sha256"),
                             "cold-start policy digest mismatch")
        policy = (ColdStartPolicy(tuple(tuple(item) for item in saved["policy"]["preferences"]),
                                  saved["policy"]["version"])
                  if args.policy is None and "policy" in saved else load_policy(args.policy or "default"))
        options = (args.evidence, args.cutoff, args.until, args.scope, args.reviewed_report_sha256)
        override = args.policy or args.hints or any(x is not None for x in options)
        if saved and not override:
            result = {**saved, "replay": "recorded", "cold_start_sha256": record.get("cold_start_sha256")}
        else:
            features = (replace(features, version=ADVICE_VERSION) if features is not None
                        else task_features(record["context"]))
            hints = evidence.read(args.hints) if args.hints else None
            if hints is not None:
                features = apply_hints(features, TaskHints(**hints))
            lookup = bindings = None
            if any(x is not None for x in options):
                from .requested_cli import timestamp

                evidence.require(all(x is not None for x in options), "all historical evidence options are required")
                frozen = CalibrationSnapshot(evidence.read(args.evidence), timestamp(args.cutoff), timestamp(args.until))
                bindings = evidence.read(args.scope)

                class FileLookup:
                    def snapshot(self):
                        return frozen

                lookup = FileLookup()
            result = advise(record, snapshot, policy, features, lookup=lookup,
                            reviewed_digest=args.reviewed_report_sha256, scope_bindings=bindings)
            evidence.require(result["history"]["status"] not in ("invalid_or_unreviewed_snapshot", "review_required"),
                             "invalid or unreviewed historical snapshot")
            if hints is not None:
                result["hints"] = hints
            result["cold_start_sha256"] = _digest(result)
            result["replay"] = "counterfactual"
            if saved:
                result["recorded_advice"] = saved
                result["recorded_advice_sha256"] = record.get("cold_start_sha256")
        result["recorded"] = {"recommendation": record["recommendation"], "reason": record["reason"]}
        print(json.dumps(result, indent=2, allow_nan=False, sort_keys=True))
    except (OSError, sqlite3.Error, ValueError, LookupError, TypeError, ArithmeticError, RecursionError):
        print("orch routing cold-start: invalid decision, scope, Registry, policy or evidence", file=sys.stderr)
        return 2
    return 0
