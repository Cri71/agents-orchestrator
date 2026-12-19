"""Verify closeout evidence and commit split-specific observations and receipts."""

from __future__ import annotations

import argparse
import json
import time
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from . import benchmark_campaign, benchmark_catalog, benchmark_closeout as closeout, campaign_runner as runner
from . import evidence_collection as collection, evidence_db as db, evidence_scope as scope
from .calibration import canonical, digest
from .evidence_archive import Archive, sealed, verify
from .requested_evidence import fields, is_hash, require
from .store import connect_existing, file_identity, require_store_identity

PLAN = "orch_benchmark_ingestion_v1"
RECEIPT = "orch_benchmark_ingestion_receipt_v1"
COUNTS = ("observations", "labels")
ERRORS = runner.ERRORS


@dataclass
class Source:
    split: str
    identity: dict
    report: dict
    samples: list
    records: dict


def destination(path, conn, split):
    require(path == path.resolve(), "destination must be canonical")
    db.require_schema(conn)
    bound = scope.store_scope(conn)
    require(bound.accumulating and bound.purpose == split, "destination must be an accumulating Store for this split")
    return {"path_sha256": digest(str(path)), "file_identity": list(file_identity(path)),
            "store_id": bound.doc["store_id"], "scope": bound.doc["sha256"], "split": split}


def identify(path, split):
    with closing(connect_existing(path, read_only=True)) as conn, conn:
        conn.execute("BEGIN")
        return destination(path, conn, split)


def profile_id(spec):
    backend, model, effort = spec.split(":", 2)
    return {"provider": benchmark_campaign.PROVIDERS.get(backend), "model_id": model, "version": None,
            "backend": backend, "effort": effort}


def verify_portable(binding, doc, label, split):
    scope.validate_entry(binding, split)
    collection.validate(doc)
    require(doc["id"] == binding["observation"] and doc["sha256"] == binding["observation_sha256"]
            and doc["uid"] == binding["execution_uid"] and doc["provenance"] == binding["provenance"]
            and (label["sha256"] if label else None) == binding["label_sha256"]
            and scope.purpose(doc, [label] if label else []) == split,
            "observation or acceptance differs from the verified split receipt")
    if label:
        collection.validate_label(doc, label)


def source(root, inventory, split, package=None):
    """Reconcile source evidence, then read only the verified split allowlist."""
    require(split in scope.SPLITS and (package is None or split == package.plan["request"]["classification"]),
            "invalid benchmark split")
    require(not inventory.get("destinations"), "source inventory must omit destinations")
    catalog = package.catalog if package else benchmark_catalog.load(
        closeout.scoped(root, inventory["catalog"]) if "catalog" in inventory else None)
    report = closeout.reconcile(root, inventory)
    verify(report)
    plan = report["ingestion"]
    verify(plan)
    require(plan["schema"] == 2 and not plan["findings"], "closeout has integrity findings or missing suite bindings")
    section = plan["splits"][split]
    records = {entry["observation"]: entry for entry in section["records"]}
    other = "holdout" if split == "training" else "training"
    require(set(records).isdisjoint(entry["observation"] for entry in plan["splits"][other]["records"]),
            "overlapping split allowlists")
    # Closeout intentionally leaves destination-free plans unchecked. Reuse
    # its portable split bindings, then verify the actual Store in transact().
    entries = {entry["observation"]: entry for entry in
               scope.from_closeout(report, split, catalog)["entries"]} if records else {}

    modes = {}
    for item in inventory["batches"]:
        with Archive(closeout.scoped(root, item["archive"])) as archive:
            mode = archive.manifest["mode"]
            require(modes.setdefault(item["batch"], mode) == mode, "conflicting batch evidence provenance")

    bindings = {(child["batch"], child["cell"]): row
                for row, child in zip(package.plan["assignments"], package.doc["children"], strict=True)} if package else {}
    profiles = {row["id"]: row["profile"] for row in package.plan["profiles"]} if package else {}
    samples, objects = [], {}
    for row in report["assignments"]:
        if row["window"] != split:
            continue
        config = report["batches"][row["batch"]]
        task = catalog.check_cell(row, row["suite_sha256"], config["protocol"])
        require(task, "assignment lacks pinned suite provenance")
        suite = catalog.digests[row["suite_sha256"]]
        ident = row.get("observation")
        entry = records.get(ident)
        assignment = bindings.get((row["batch"], row["cell"]))
        if package:
            require(assignment and package.doc["suite"]["sha256"] == suite["sha256"], "campaign assignment or suite mismatch")
            ledger = package.ledger(assignment["id"])
            if row["claim_sha256"] or entry:
                require(ledger, "child evidence is outside the durable campaign ledger")
            state, _ = runner.classify(package, assignment, row, ledger)
            child = package.items[assignment["id"]][0]
            journals = row["admissions"]
            expected = runner.expected_launches(assignment, package.doc["profiles"])
            require([(j["role"], j["profile"]) for j in journals] == expected[:len(journals)]
                    and [j["sequence"] for j in journals] == list(range(1, len(journals) + 1))
                    and all(j["authority"] == child["authority_sha256"]
                            and j["admission_mills"] == package.doc["quote_mills"] for j in journals)
                    and all(event.get("admission_sequence") in range(1, len(journals) + 1)
                            for event in row["usage"] if event["process_started"] is True),
                    "native evidence does not match approved admissions")
        else:
            state = {"failed": "functional_failure", "consumed": "interrupted",
                     "unstarted": "pending", "claimed_do_not_rerun": "interrupted"}.get(row["outcome"], row["outcome"])
        if entry:
            require(not row["findings"] and row["result_sha256"]
                    and (entry["label_sha256"] is None or row["acceptance_verified"]), "unverified source evidence")
            binding = entries[ident]
            with Archive(closeout.scoped(root, entry["source_archive"])) as archive:
                doc = collection.observation(archive, ident)
                label = collection.accepted_label(archive, doc)
                require(archive.manifest["sha256"] == binding["origin_sha256"]
                        and doc["provenance"] == modes[row["batch"]], "archive changed since reconciliation")
                verify_portable(binding, doc, label, split)
                objects[ident] = (binding, doc, label)
        elif row["findings"]:
            require(not set(row["findings"]) - {
                "missing or unfinished observation", "consumed claim without sealed result", "missing sealed telemetry",
                "missing admission evidence"}, "assignment has unverifiable evidence")

        role_profiles = ({role: profiles[key] for role, key in assignment["profiles"].items()} if assignment else
                         {role: profile_id(row["config"][role]) for role in benchmark_campaign.ROLES if row["config"].get(role)})
        if package and package.alias_qualification:
            alias = package.alias_qualification
            runtime = {**package.doc["runtime"], "identity_mode": "scoped_alias",
                       "alias_cohort": alias["sha256"], "immutable_model_revision": None,
                       "identity_limitation": alias["limitations"]}
            attempts = objects[ident][1]["record"]["attempts"] if entry else []
            identity_evidence = [{
                "role": item["role"], "requested": item["requested"],
                "locally_confirmed": item["confirmed"], "runtime_reported": item["stream_reported"],
                "provider_confirmed": item["provider_confirmed"], "level": item["identity_level"],
            } for item in attempts]
        else:
            runtime = package.doc["runtime"] if package else {
                k: config.get(k) for k in ("implementation", "record", "registry", "runtime")}
            identity_evidence = None
        samples.append({
            "assignment": assignment["id"] if assignment else digest([row["batch"], row["cell"]]),
            "replicate": assignment["replicate_id"] if assignment else None,
            "batch": row["batch"], "cell": row["cell"], "family": row["family"],
            "family_revision": digest(task), "category": task["category"], "difficulty": task["difficulty"],
            "suite": {k: suite[k] for k in ("name", "version", "sha256")}, "profiles": role_profiles,
            "runtime": runtime, **({"identity_evidence": identity_evidence} if identity_evidence is not None else {}),
            "configuration": digest(package.plan["configuration"] if package else
                                    {k: v for k, v in row["config"].items() if k not in ("worker", "arm", "name")}),
            "state": state, "claim": row["claim_sha256"], "result": row["result_sha256"],
            "observation": ident if entry else None, "label": entry["label_sha256"] if entry else None,
            "verdict": objects[ident][2]["result"]["verdict"] if entry and objects[ident][2] else None,
            "provenance": modes[row["batch"]],
            "usage": row["usage"], "workflow_ms": row["native_workflow_wall_ms"],
            "diagnostics": row["diagnostics"], "findings": row["findings"],
        })
    require(set(objects) == set(records) and len({item["assignment"] for item in samples}) == len(samples),
            "closeout records or assignments do not reconcile")
    identity = {"closeout": report["sha256"], "campaign": package.doc["campaign"] if package else None,
                "approval": package.doc["sha256"] if package else None}
    return Source(split, identity, report, sorted(samples, key=lambda row: row["assignment"]), objects)


def ingestion_plan(data, target):
    require(data.split == target["split"], "evidence does not match destination split")
    return sealed({"kind": PLAN, "source": data.identity, "destination": target, "assignments": data.samples,
                   "entries": [data.records[key][0] for key in sorted(data.records)]})


def read_receipt(row, target):
    document = json.loads(row["payload"])
    verify(document)
    plan = document["plan"]
    verify(plan)
    require(document["kind"] == RECEIPT and plan["kind"] == PLAN and row["id"] == plan["sha256"]
            and plan["destination"] == target and type(document["recorded_at"]) is int
            and document["recorded_at"] >= 0
            and all(type(document["counts"][group][key]) is int and document["counts"][group][key] >= 0
                    for group in COUNTS for key in ("new", "identical"))
            and sum(document["counts"]["observations"].values()) == len(plan["entries"])
            and sum(document["counts"]["labels"].values()) == sum(bool(e["label_sha256"]) for e in plan["entries"]),
            "invalid ingestion receipt or destination")
    return document


def check_assignments(conn, plan, apply):
    for row in plan["assignments"]:
        if not row["claim"]:
            continue
        binding = {key: row[key] for key in ("assignment", "batch", "cell", "claim", "result", "observation", "label")}
        binding["approval"] = plan["source"]["approval"]
        values = (binding["assignment"], binding["batch"], binding["cell"])
        prior = conn.execute(f"SELECT * FROM {scope.ASSIGNMENTS} WHERE id=? OR (batch=? AND cell=?)", values).fetchall()
        if prior:
            require(len(prior) == 1 and tuple(prior[0][key] for key in ("id", "batch", "cell")) == values,
                    "conflicting assignment identity")
            stored = json.loads(prior[0]["payload"])
            verify(stored)
            keys = ("assignment", "batch", "cell", "claim", "approval")
            require(all(stored[key] == binding[key] for key in keys)
                    and all(not stored[key] or not binding[key] or stored[key] == binding[key]
                            for key in ("result", "observation", "label")),
                    "conflicting consumed assignment evidence")
            # Replays of an earlier receipt can only see the same or an older
            # prefix of the durable assignment state.
            for key in ("result", "observation", "label"):
                binding[key] = stored[key] or binding[key]
        if apply:
            conn.execute(f"""INSERT INTO {scope.ASSIGNMENTS} VALUES (?, ?, ?, ?)
                         ON CONFLICT(id) DO UPDATE SET payload=excluded.payload""",
                         (*values, canonical(sealed(binding)).decode()))


def examine(conn, data, plan, *, apply=False, received_at=None):
    result = {key: {"new": 0, "identical": 0} for key in COUNTS}
    bound = scope.store_scope(conn)
    checked = {}
    for ident, (binding, doc, label) in sorted(data.records.items()):
        verify_portable(binding, doc, label, bound.purpose)
        origin = binding["origin_sha256"]
        old = bound.entry_record(ident)
        if old:
            require(old["entry"] == binding, "conflicting evidence provenance receipt")
            first = old["ingestion"]
            if first not in checked:
                row = conn.execute(f"SELECT * FROM {scope.INGESTIONS} WHERE id=?", (first,)).fetchone()
                require(row is not None, "missing original ingestion receipt")
                receipt = read_receipt(row, plan["destination"])
                checked[first] = {entry["observation"]: entry for entry in receipt["plan"]["entries"]}
            require(checked[first].get(ident) == binding, "original ingestion receipt differs")
        prior = db.existing_observation(conn, doc, canonical(doc).decode())
        require(bool(prior) == bool(old) and (prior is None or prior["origin_sha256"] == origin),
                "stored observation and provenance receipt disagree")
        collision = conn.execute("""SELECT 1 FROM evidence_observations
                                    WHERE source=? AND provenance=? AND source_unit=? AND id<>?""",
                                 (doc["source"], doc["provenance"], db._source_unit(doc), ident)).fetchone()
        require(collision is None, "conflicting observation source unit")
        previous = conn.execute("SELECT sha256, origin_sha256 FROM evidence_acceptance WHERE observation_id=?",
                                (ident,)).fetchall()
        require(not previous or (label and len(previous) == 1 and
                                 (previous[0][0], previous[0][1]) == (label["sha256"], origin)),
                "conflicting acceptance evidence")
        require(prior is None or bool(previous) == bool(label), "stored acceptance receipt no longer matches")
        if previous:
            require(db.existing_label(conn, doc, label), "stored acceptance content changed")
        result["observations"]["identical" if prior else "new"] += 1
        if label:
            result["labels"]["identical" if previous else "new"] += 1
        if apply:
            if not old:
                conn.execute(f"INSERT INTO {scope.ENTRIES} VALUES (?, ?)",
                             (ident, canonical(sealed({"entry": binding, "ingestion": plan["sha256"]})).decode()))
            bound.check(doc, origin, label, label_origin=origin)
            db._insert_observation(conn, doc, origin, received_at, None, check_native=False)
            if label:
                db._insert_label(conn, label, origin, received_at)
    return result


def transact(path, data, expected, *, approval=None, reference_time=None):
    """Preview without writes, or commit the approved plan, raw records and receipt together."""
    apply = approval is not None
    require(not apply or type(reference_time) is int and reference_time >= 0, "explicit receipt reference time required")
    identity = tuple(expected["file_identity"])
    require_store_identity(path, identity)
    with closing(connect_existing(path, read_only=not apply)) as conn, conn:
        if apply:
            conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        require(destination(path, conn, expected["split"]) == expected, "destination identity changed")
        plan = ingestion_plan(data, expected)
        require(not apply or approval == plan["sha256"], "exact ingestion plan approval mismatch")
        old = conn.execute(f"SELECT * FROM {scope.INGESTIONS} WHERE id=?", (plan["sha256"],)).fetchone()
        check_assignments(conn, plan, apply and old is None)
        counts = examine(conn, data, plan, apply=apply and old is None, received_at=reference_time)
        require_store_identity(path, identity)
        if old:
            receipt = read_receipt(old, expected)
            require(receipt["plan"] == plan and not any(counts[key]["new"] for key in COUNTS),
                    "committed receipt no longer matches stored evidence")
            return {"status": "identical", "plan": plan if not apply else None, "receipt": receipt, "counts": counts}
        if not apply:
            return {"status": "preview", "plan": plan, "counts": counts}
        receipt = sealed({"kind": RECEIPT, "plan": plan, "counts": counts, "recorded_at": reference_time})
        conn.execute(f"INSERT INTO {scope.INGESTIONS} VALUES (?, ?)", (plan["sha256"], canonical(receipt).decode()))
        return {"status": "committed", "receipt": receipt, "counts": counts}


def receipts(conn, target, *, identity=None):
    sql = f"SELECT * FROM {scope.INGESTIONS}"
    records = conn.execute(sql + " WHERE id=?", (identity,)) if identity else conn.execute(sql + " ORDER BY rowid")
    return [read_receipt(row, target) for row in records]


def bind_collection(spec, split):
    """Bind opt-in collection and a local destination before campaign approval."""
    fields(spec, "database ntfy_url_sha256", "invalid campaign collection settings")
    path = Path(spec["database"])
    require(path.is_absolute(), "collection database must be an absolute path")
    require(spec["ntfy_url_sha256"] is None or is_hash(spec["ntfy_url_sha256"]), "invalid ntfy endpoint digest")
    return {**spec, "destination": identify(path, split)}


def persisted_report(package):
    report = runner.load(package.folder / "report.json")
    verify(report)
    require(report["kind"] == "orch_campaign_report_v1" and not report["live"]
            and report["campaign"] == package.doc["campaign"] and report["approval"] == package.doc["sha256"],
            "campaign report is outside the approved package")
    return report


def collect(package, approved):
    """Finish opt-in postprocessing under the reviewed campaign scope."""
    from . import campaign_notifications as notifications, performance_profiles

    require(approved == package.doc["sha256"], "explicit campaign approval digest mismatch")
    settings = package.doc.get("collection")
    require(settings is not None, "campaign approval does not include collection")
    with runner.batch_runner.batch_lock(package.root, "campaign"), runner.private_umask():
        try:
            report = persisted_report(package)
        except FileNotFoundError:
            # SIGKILL can leave durable child ledgers without an exit report.
            # Reconcile them while holding the same campaign lock.
            report = runner.report(package)
            runner.publish(package.folder / "report.json", report)
        folder = package.folder / "notifications"
        folder.mkdir(mode=0o700, exist_ok=True)
        runner.private_dir(folder)

        def event(kind, evidence):
            try:
                notifications.notify(folder, settings["ntfy_url_sha256"], report["campaign"], kind, evidence)
            except (OSError, ValueError):
                # Notification I/O cannot change a committed benchmark or ingestion result.
                pass

        target = settings["destination"]
        path = Path(settings["database"])
        try:
            require(runner.load(package.path) == package.doc, "campaign approval changed")
            data = source(package.folder, package.inventory(), target["split"], package)
            report_refs = {(row["assignment"], row["claim"], row["result"]) for row in report["assignments"]}
            source_refs = {(row["assignment"], row["claim"], row["result"]) for row in data.samples}
            if report_refs != source_refs:
                report = runner.report(package)
                runner.publish(package.folder / "report.json", report, replace=True)
            if report["stop"] in ("ApprovalExpired", "BudgetExhausted"):
                kind = {"ApprovalExpired": "approval_expired", "BudgetExhausted": "budget_exhausted"}[report["stop"]]
                event(kind, digest([report["approval"], kind, data.samples]))
            elif report["stop"] or report["review_required"]:
                event("campaign_interrupted", digest([report["approval"], data.samples]))
            elif data.samples and all(row["state"] in runner.COMPLETE.values() for row in data.samples):
                event("campaign_completed", report["approval"])
            result = transact(path, data, target, approval=ingestion_plan(data, target)["sha256"],
                              reference_time=int(time.time()))
        except ERRORS as exc:
            # Persist an opaque conflict/deferred status before creating any notification.
            conflict = isinstance(exc, (ValueError, LookupError)) and not isinstance(exc, FileNotFoundError)
            failure = sealed({"kind": "orch_campaign_collection_v1", "campaign": report["campaign"],
                              "report": report["sha256"], "status": "conflict" if conflict else "deferred",
                              "error": type(exc).__name__})
            runner.publish(package.folder / "collection.json", failure, replace=True)
            if conflict:
                event("ingestion_conflict", failure["sha256"])
            raise
        receipt = result["receipt"]
        summary = {"kind": "orch_campaign_collection_v1", "campaign": report["campaign"],
                   "report": report["sha256"], "receipt": receipt["sha256"],
                   "ingestion": receipt["plan"]["sha256"], "counts": receipt["counts"]}
        runner.publish(package.folder / "collection.json",
                       sealed({**summary, "status": "profiles_pending"}), replace=True)
        event("ingestion_completed", digest([receipt["plan"]["entries"], receipt["plan"]["assignments"]]))
        profiles = package.folder / "profiles"
        profiles.mkdir(mode=0o700, exist_ok=True)
        revisions = performance_profiles.rebuild(path, target["split"], profiles, receipt["recorded_at"])
        summary = sealed({**summary, "status": "committed", "profiles": [revision["sha256"] for revision in revisions]})
        runner.publish(package.folder / "collection.json", summary, replace=True)
        if revisions:
            event("profiles_updated", digest([(row["profile_id"], row["evidence"]) for row in revisions]))
        return summary


def main(argv=None):
    from . import campaign_notifications, performance_profiles

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init-store")
    init.add_argument("database", type=Path)
    init.add_argument("split", choices=scope.SPLITS)
    for command in ("preview", "apply", "receipts"):
        sub = commands.add_parser(command)
        sub.add_argument("database", type=Path)
        sub.add_argument("split", choices=scope.SPLITS)
        if command == "receipts":
            sub.add_argument("--ingestion")
        else:
            provenance = sub.add_mutually_exclusive_group(required=True)
            provenance.add_argument("--inventory", type=Path, help="closeout inventory relative to its evidence root")
            provenance.add_argument("--campaign", type=Path, help="prepared campaign approval package")
            if command == "apply":
                sub.add_argument("--approve-ingestion", required=True)
    for command in ("collect", "notification-status", "report-export"):
        sub = commands.add_parser(command)
        sub.add_argument("approval", type=Path)
        if command == "collect":
            sub.add_argument("--approve-campaign", required=True)
        if command == "report-export":
            sub.add_argument("output", type=Path)
    rebuild = commands.add_parser("rebuild-profiles")
    rebuild.add_argument("database", type=Path)
    rebuild.add_argument("split", choices=(*scope.SPLITS, "production"))
    rebuild.add_argument("directory", type=Path)
    rebuild.add_argument("--as-of", required=True, type=int)
    for command in ("list-profiles", "inspect-profile"):
        sub = commands.add_parser(command)
        sub.add_argument("directory", type=Path)
        sub.add_argument("split", choices=(*scope.SPLITS, "production"))
        if command == "inspect-profile":
            sub.add_argument("revision")
    args = parser.parse_args(argv)
    try:
        command = args.command
        if command == "init-store":
            scope.initialize(args.database.absolute(), scope.accumulation(args.split))
            result = identify(args.database.absolute(), args.split)
        elif command in ("preview", "apply"):
            path = args.database.absolute()
            expected = identify(path, args.split)
            if args.campaign:
                package = runner.Package(args.campaign.absolute())
                with runner.batch_runner.batch_lock(package.root, "campaign"):
                    data = source(package.folder, package.inventory(), args.split, package)
            else:
                inventory = args.inventory.absolute()
                data = source(inventory.parent, closeout.read_json(inventory), args.split)
            result = transact(path, data, expected, approval=getattr(args, "approve_ingestion", None),
                              reference_time=int(time.time()))
        elif command == "receipts":
            path = args.database.absolute()
            with closing(connect_existing(path, read_only=True)) as conn, conn:
                conn.execute("BEGIN")
                result = receipts(conn, destination(path, conn, args.split), identity=args.ingestion)
        elif command == "collect":
            result = collect(runner.Package(args.approval.absolute()), args.approve_campaign)
        elif command in ("notification-status", "report-export"):
            package = runner.Package(args.approval.absolute())
            if command == "notification-status":
                result = campaign_notifications.status(package.folder / "notifications")
            else:
                report = persisted_report(package)
                try:
                    summary = runner.load(package.folder / "collection.json")
                except FileNotFoundError:
                    summary = None
                if summary is not None:
                    verify(summary)
                    require(summary["report"] == report["sha256"], "collection report is stale")
                result = sealed({"kind": "orch_campaign_pipeline_export_v1", "report": report, "collection": summary})
                runner.publish(args.output.absolute(), result)
        elif command == "rebuild-profiles":
            result = performance_profiles.rebuild(args.database.absolute(), args.split, args.directory.absolute(), args.as_of)
        else:
            result = performance_profiles.read(args.directory.absolute(), args.split, getattr(args, "revision", None))
            if command == "list-profiles":
                result = [{k: doc[k] for k in ("profile_id", "identity", "sha256", "last_updated_at")} for doc in result]
            else:
                result, = result
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    except ERRORS as exc:
        print(f"Benchmark pipeline stopped: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
