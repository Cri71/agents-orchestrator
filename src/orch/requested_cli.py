"""Local commands for portable requested-profile evidence and offline calibration."""

import json
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import registry
from . import requested_calibration as calibration
from . import requested_evidence as evidence
from .store import Store


def options(parser):
    commands = parser.add_subparsers(dest="requested_cmd", required=True)
    pilot = commands.add_parser("ingest-pilot", help="validate a Phase 7A report against its frozen inputs")
    pilot.add_argument("pilot", type=Path)
    pilot.add_argument("--plan", type=Path, required=True)
    pilot.add_argument("--registry", type=Path, required=True)
    pilot.add_argument("--available-at", required=True)
    capture = commands.add_parser("capture", help="read a finalized Codex Rules run from SQLite")
    capture.add_argument("--db", type=Path, required=True)
    capture.add_argument("--run-id", type=int, required=True)
    for name in ("source", "environment", "implementation"):
        capture.add_argument(f"--{name}", required=True)
    capture.add_argument("--artifact-sha256")
    capture.add_argument("--evaluator-sha256")
    attach = commands.add_parser("attach", help="attach a reviewed independent verdict")
    attach.add_argument("artifact", type=Path)
    attach.add_argument("--observation", required=True)
    attach.add_argument("--label", type=Path, required=True)
    merge = commands.add_parser("merge", help="combine compatible observations without duplication")
    merge.add_argument("artifacts", type=Path, nargs="+")
    report = commands.add_parser("report", help="calibrate and optionally evaluate later held-out families")
    replay = commands.add_parser("replay", help="demonstrate candidate evidence with the existing offline ranker")
    for analysis in (report, replay):
        analysis.add_argument("artifact", type=Path)
        analysis.add_argument("--cutoff", required=True)
        analysis.add_argument("--until")
    replay.add_argument("--registry", type=Path, required=True)
    replay.add_argument("--model", required=True)
    replay.add_argument("--quote-usd", type=float, required=True)
    replay.add_argument("--comparison")
    replay.add_argument("--reviewed-report-sha256")
    for command in (pilot, capture, attach, merge, report, replay):
        command.add_argument("--output", type=Path, required=True)


def timestamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timestamp needs an explicit timezone")
    return dt.timestamp()


def run(args):
    try:
        command = args.requested_cmd
        if command == "ingest-pilot":
            result = evidence.ingest_pilot(evidence.read(args.pilot), evidence.read(args.plan),
                                           registry.load(args.registry), timestamp(args.available_at))
        elif command == "capture":
            with closing(Store(args.db, read_only=True)) as store:
                result = evidence.capture(store, args.run_id, args.source, args.implementation,
                                          args.environment, time.time(), deliverable=args.artifact_sha256,
                                          evaluator=args.evaluator_sha256)
        elif command == "attach":
            result = evidence.attach(evidence.load(args.artifact), args.observation, evidence.read(args.label))
        elif command == "merge":
            result = evidence.artifact(row for path in args.artifacts for row in evidence.load(path)["rows"])
        else:
            result = calibration.report(evidence.load(args.artifact), cutoff=timestamp(args.cutoff),
                                        until=timestamp(args.until) if args.until else None)
            if command == "replay":
                result = calibration.demonstrate(result, registry.load(args.registry), args.model,
                                                 args.quote_usd, args.comparison,
                                                 reviewed_report=args.reviewed_report_sha256)
        evidence.save(args.output, result)
        print(json.dumps({"kind": result["kind"], "sha256": evidence.digest(result),
                          "rows": len(result["rows"]) if "rows" in result else None}))
        return 0
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
        # Input documents and Store records may contain private material.
        print("orch requested-profile: invalid evidence, scope, time window or destination", file=sys.stderr)
        return 2
