"""Explicit local collection, recovery, acceptance attribution and reporting."""

import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from . import evidence_collection as collection
from . import evidence_ingestion as ingestion
from . import requested_calibration as calibration
from . import requested_evidence as requested
from .evidence_archive import Archive
from .requested_cli import timestamp
from .store import EXECUTION_SCHEMA_VERSIONS, Store


def options(parser):
    parser.add_argument("--archive", type=Path, default=os.environ.get("ORCH_EVIDENCE_ARCHIVE") or None)
    commands = parser.add_subparsers(dest="archive_cmd", required=True)
    init = commands.add_parser("init", help="initialize a private archive")
    init.add_argument("--mode", choices=("observational", "synthetic"), default="observational")
    reconcile = commands.add_parser("reconcile", help="recover registered runs from an existing read-only Store")
    reconcile.add_argument("--db", type=Path, required=True)
    reconcile.add_argument("--after-run", type=int, default=0)
    reconcile.add_argument("--limit", type=int, default=100)
    reconcile.add_argument("--run-id", type=int)
    reconcile.add_argument("--checkpoints", action="store_true", help="save provisional, uncounted unfinished states")
    importing = commands.add_parser("import-controlled", help="import validated Phase 7B controlled observations")
    importing.add_argument("artifact", type=Path)
    show = commands.add_parser("show", help="display one sanitized finalized observation and its label")
    show.add_argument("observation")
    attach = commands.add_parser("attach", help="bind independently obtained acceptance to one observation")
    attach.add_argument("observation")
    attach.add_argument("--verdict", required=True, choices=sorted(collection.FORMAL | collection.MANUAL))
    for key in ("artifact", "evaluator", "proof", "observed-at"):
        attach.add_argument(f"--{key}", required=True)
    attach.add_argument("--independent", action="store_true", help="attest an external evaluator and matching artifact")
    ingestion.enabled_options(attach)
    attach.add_argument("--integrity-confirmed", action="store_true",
                        help="attest deliverable integrity separately from functional tests")
    for name, help_text in (("ingestion-status", "inspect effective settings and a page of durable receipts"),
                            ("ingest", "reconcile a bounded page of archive observations into an existing v5 Store")):
        command = commands.add_parser(name, help=help_text)
        ingestion.enabled_options(command)
        selection = command.add_mutually_exclusive_group()
        selection.add_argument("--after")
        selection.add_argument("--observation")
        command.add_argument("--limit", type=int, default=100)
    quality = commands.add_parser("quality", help="inspect coverage and exclusions")
    quality.add_argument("--as-of")
    quality.add_argument("--json", action="store_true")
    commands.add_parser("verify", help="validate all committed observations and acceptance bindings")
    batch = commands.add_parser("freeze-batch", help="seal a counterbalanced assignment manifest without launching")
    batch.add_argument("manifest", type=Path)
    for name in ("batch-status", "claim-cell", "record-cell"):
        ledger = commands.add_parser(name, help="inspect or advance the offline benchmark ledger")
        ledger.add_argument("batch")
        if name != "batch-status":
            ledger.add_argument("cell")
        if name == "record-cell":
            ledger.add_argument("result", type=Path, help="object with outcome, launches and artifact")
    preparing = commands.add_parser("prepare", help="write a compatible requested-profile artifact")
    preparing.add_argument("--output", type=Path, required=True)
    readiness = commands.add_parser("readiness", help="apply existing requested-profile gates and report count gaps")
    readiness.add_argument("--cutoff", required=True)
    readiness.add_argument("--until")
    readiness.add_argument("--output", type=Path)


def reconcile(archive, args):
    requested.require(0 <= args.after_run and 1 <= args.limit <= 10_000
                      and (args.run_id is None or args.run_id > 0), "invalid reconciliation range")
    results = []
    with closing(Store(args.db, read_only=True)) as store:
        requested.require(store.schema_version() in EXECUTION_SCHEMA_VERSIONS, "unsupported Store schema")
        if args.run_id is None:
            rows = store.conn.execute("SELECT id,config_json FROM runs WHERE id>? ORDER BY id LIMIT ?",
                                      (args.after_run, args.limit)).fetchall()
        else:
            rows = store.conn.execute("SELECT id,config_json FROM runs WHERE id=?", (args.run_id,)).fetchall()
            requested.require(rows, "unknown run")
        for row in rows:
            try:
                config = json.loads(row["config_json"] or "{}")
                registered = config.get("_evidence_collection")
                if registered is None or isinstance(registered, dict) and registered.get("source") != archive.manifest["source"]:
                    status, id_ = "unregistered_or_other_archive", None
                else:
                    status, id_ = collection.capture(store, row["id"], archive, checkpoints=args.checkpoints)
            except (ValueError, OSError, sqlite3.Error, LookupError, TypeError, AttributeError, OverflowError, RecursionError):
                status, id_ = "export_failed", None
            results.append({"run_id": row["id"], "status": status, "observation": id_})
    return {"runs": results, "next_after_run": rows[-1]["id"] if rows else args.after_run,
            "may_have_more": args.run_id is None and len(rows) == args.limit,
            "retry_run_ids": [r["run_id"] for r in results if r["status"] in ("export_failed", "pending", "checkpoint", "checkpoint_duplicate")]}


def readiness_report(data, cutoff, until):
    report = calibration.report(data, cutoff=cutoff, until=until)
    minimum = report["policy"]["min_units"]
    gaps = []
    for item in report["comparisons"]:
        training, holdout = item["matched_training"], item["matched_holdout"]
        training_gap, holdout_gap = max(0, minimum - training), max(0, minimum - holdout)
        gaps.append({
            "comparison_sha256": item["comparison_sha256"],
            "matched_training": training, "matched_holdout": holdout,
            "training_overlap": training / item["training_union"] if item["training_union"] else None,
            "holdout_overlap": holdout / item["holdout_union"] if item["holdout_union"] else None,
            "minimum_additional_training_families": training_gap,
            "minimum_additional_holdout_families": holdout_gap,
            "additional_arm_observations_if_starting_new_pairs": 2 * (training_gap + holdout_gap),
            "reasons": item["reasons"],
        })
    freshness = report["freshness_seconds"]
    ending = until if until is not None else cutoff
    return {"kind": "orch_evidence_readiness_v1", "profile_report_sha256": requested.digest(report),
            "profile_report": report, "count_gaps": gaps, "freshness_as_of": ending,
            "training_ending_within_7_days": sum(
                r["available_at"] < cutoff and r["finished_at"] is not None
                and ending <= r["finished_at"] + freshness <= ending + 7 * 86400 for r in data["rows"]),
            "count_is_sufficient": False}


def _ingestion_command(args):
    result = {"collection_enabled": args.archive is not None, "ingestion_enabled": args.evidence_db is not None}
    try:
        if args.archive is not None and args.evidence_db is not None:
            with Archive(args.archive) as archive:
                result.update(ingestion.reconcile(archive, args.evidence_db, limit=args.limit, after=args.after,
                                                  identity=args.observation, apply=args.archive_cmd == "ingest"))
        elif args.archive_cmd == "ingestion-status" and args.evidence_db is None:
            result.update(status="complete", scope="configuration")
        else:
            result.update(status="invalid_configuration", reason="configure both an archive and a v5 Store")
    except (OSError, sqlite3.Error):
        result.update(status="deferred", reason="archive or Store unavailable")
    except ingestion.INVALID + (RuntimeError,):
        result.update(status="invalid_configuration", reason="invalid archive, schema or selection")
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return ingestion.EXIT_CODES[result["status"]]


def run(args):
    if args.archive_cmd in ("ingestion-status", "ingest"):
        return _ingestion_command(args)
    attachment_ingestion = None
    try:
        requested.require(args.archive is not None, "archive path required")
        cmd = args.archive_cmd
        with Archive(args.archive, initialize=args.mode if cmd == "init" else None) as archive:
            if cmd == "init":
                result = archive.manifest
            elif cmd == "reconcile":
                result = reconcile(archive, args)
            elif cmd == "import-controlled":
                source = requested.load(args.artifact)
                collection.controlled(archive, source)
                result = {"controlled_rows": len(source["rows"]), "source_artifact_sha256": source["sha256"]}
            elif cmd == "show":
                doc = collection.observation(archive, args.observation)
                result = {"observation": doc, "acceptance": collection.accepted_label(archive, doc)}
            elif cmd == "attach":
                requested.require(args.independent == (args.verdict in collection.FORMAL),
                                  "independent verdicts require operator attestation")
                result = collection.attach(archive, args.observation, args.verdict, args.artifact,
                                           args.evaluator, args.proof, timestamp(args.observed_at), time.time(),
                                           integrity_confirmed=args.integrity_confirmed)
                if args.evidence_db is not None:
                    attachment_ingestion = ingestion.ingest(archive, args.observation, args.evidence_db)
            elif cmd == "verify":
                labels = {f"label-{d['id']}.json" for d in collection.observations(archive)
                          if not d["checkpoint"] and collection.accepted_label(archive, d)}
                requested.require(labels == {n for n in archive.names() if n.startswith("label-")}, "orphan labels")
                result = {"valid": True, "labels": len(labels)}
            elif cmd in ("freeze-batch", "batch-status", "claim-cell", "record-cell"):
                from . import benchmark_manifest as benchmark

                if cmd == "freeze-batch":
                    result = benchmark.register(archive, requested.read(args.manifest))
                elif cmd == "batch-status":
                    result = {"cells": benchmark.status(archive, args.batch)}
                elif cmd == "claim-cell":
                    result = {"claimed": benchmark.claim(archive, args.batch, args.cell)}
                else:
                    supplied = requested.read(args.result)
                    requested.fields(supplied, "outcome launches artifact", "invalid cell result fields")
                    result = benchmark.finish(archive, args.batch, args.cell, **supplied)
            elif cmd == "quality":
                result = collection.quality(archive, timestamp(args.as_of) if args.as_of else time.time())
                if not args.json:
                    print(f"{result['observations']} observations, "
                          f"{result['distinct_declared_families']} declared case families")
                    for key, entry in result["coverage"].items():
                        print(f"{key}: {entry['known']}/{entry['denominator']}")
                    for key, states in result["resource_coverage"].items():
                        print(f"{key}: {states['partial']} partial, {states['missing']} missing")
                    for key, count in sorted(result["totals"].items()):
                        print(f"{key}: {count}")
                    return 0
            else:
                data = collection.prepared(archive)
                if cmd == "prepare":
                    requested.save(args.output, data)
                    result = {"requested_rows": len(data["rows"]), "sha256": data["sha256"]}
                else:
                    result = readiness_report(data, timestamp(args.cutoff), timestamp(args.until) if args.until else None)
                    if args.output:
                        requested.save(args.output, result)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        if attachment_ingestion is not None:
            print(json.dumps({"ingestion": attachment_ingestion}, sort_keys=True), file=sys.stderr)
            return {"imported": 0, "identical": 0, "unsupported": 2, "conflicting": 5,
                    "rejected": 5}.get(attachment_ingestion["status"], 4)
        return 2 if cmd == "reconcile" and any(r["status"] == "export_failed" for r in result["runs"]) else 0
    except (OSError, sqlite3.Error, ValueError, LookupError, TypeError, AttributeError, OverflowError, RecursionError):
        print("orch evidence: invalid archive, observation, scope or destination", file=sys.stderr)
        return 2
