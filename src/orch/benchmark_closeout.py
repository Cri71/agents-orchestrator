"""Reconcile sealed benchmark batches and preview split-specific ingestion offline."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from decimal import Decimal
from hashlib import sha256
from itertools import combinations
from math import isfinite
from pathlib import Path
from statistics import median

from . import cache
from . import benchmark_catalog, evidence_scope
from . import benchmark_export as export, benchmark_manifest as manifest
from . import evidence_collection as collection, evidence_db, evidence_ingestion, registry, routing_usage
from .evidence_archive import Archive, sealed, verify
from .requested_evidence import is_hash, require
from .store import Store

SPLITS = ("training", "holdout")
METRICS = (*export.METRICS, "cache_write_input_tokens")
READ_ERRORS = export.READ_ERRORS


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=registry._object, parse_constant=registry._constant)


def fingerprint(path):
    hasher = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def scoped(root, relative):
    require(isinstance(relative, str), "input path must be a string")
    path = root / relative
    require(not Path(relative).is_absolute() and path == path.resolve() and path.is_relative_to(root),
            "path must be relative, canonical and inside the input root")
    return path


@contextmanager
def snapshot(source):
    """Inspect a stable, quiescent DB and WAL without letting SQLite touch source sidecars."""
    with cache.temporary() as scratch, tempfile.TemporaryDirectory(dir=scratch) as work:
        copy = Path(work) / "snapshot.db"
        wal = source.with_name(source.name + "-wal")
        require(source.is_file() and not wal.is_symlink(), "invalid database snapshot")
        require(not source.with_name(source.name + "-journal").exists(), "rollback journal present")
        files = [(source, copy)]
        if wal.exists():
            files.append((wal, copy.with_name(copy.name + "-wal")))
        hashes = [fingerprint(path) for path, _ in files]
        for path, output in files:
            shutil.copyfile(path, output)
        require(hashes == [fingerprint(output) for _, output in files]
                and hashes == [fingerprint(path) for path, _ in files]
                and wal.exists() == (len(files) == 2)
                and not source.with_name(source.name + "-journal").exists(), "database snapshot changed")
        with closing(Store(copy, read_only=True)) as store:
            yield store, {"db_sha256": hashes[0], "wal_sha256": hashes[1] if len(files) == 2 else None}


def resources(rows, metrics=METRICS, *, start_only=True):
    selected = [row for row in rows if not start_only or row.get("process_started") is True]
    result = {}
    for key in metrics:
        values = [row[key] for row in selected if row.get(key) is not None]
        subtotal = (float(sum(Decimal(str(value)) for value in values)) if key == "api_equivalent_usd"
                    else sum(values))
        result[key] = {"subtotal": subtotal if values else None, "measured": len(values),
                       "missing": len(selected) - len(values),
                       **({"median": median(values) if values else None} if key.endswith("_ms") else {})}
    return result


def check_export(path, batch, rows):
    files = {}
    index = scoped(path, "manifest.sha256")
    for line in index.read_text(encoding="ascii").splitlines():
        checksum, name = line.split(maxsplit=1)
        require(is_hash(checksum) and Path(name).name == name and name not in files
                and fingerprint(scoped(path, name)) == checksum, "bad export manifest entry")
        files[name] = checksum
    require("batch-summary.json" in files, "export missing batch summary")
    summary = read_json(path / "batch-summary.json")
    require(summary["batch"] == batch, "export batch mismatch")
    refs = {}
    for row in summary["assignments"]:
        cell = row["cell"]
        require(cell in rows and cell not in refs
                and (row["result_sha256"] is None or row["result_sha256"] == rows[cell]["result_sha256"]),
                "export assignment mismatch")
        refs[cell] = row["result_sha256"]
    require(refs.keys() == rows.keys(), "export assignment coverage mismatch")
    return {"manifest_sha256": fingerprint(index), "results": refs,
            "elapsed_seconds": summary.get("elapsed_seconds"), "stop": summary.get("stop")}


def measured_rows(measurement, cell):
    rows = list(export.measurement_rows(measurement, cell))
    for row in rows:
        require(all(type(row.get(key)) in (int, float) and isfinite(row[key]) and row[key] >= 0
                    for key in METRICS if row.get(key) is not None), "invalid usage metric")
    return rows


def read_admissions(root, row, refs):
    matches = defaultdict(list)
    journals = []
    for path in sorted(root.glob("batch-admission-*.json")):
        entry = read_json(scoped(root, path.name))
        verify(entry)
        require(entry["batch"] == row["batch"] and entry["cell"] == row["cell"]
                and manifest.count(entry["sequence"]) and entry["sequence"] > 0
                and manifest.count(entry["admission_mills"]), "invalid admission scope")
        if refs.get("approval"):
            require(entry["authority"] == refs["approval"]["authority"], "admission authority mismatch")
        journals.append(entry)
    require(len({item["sequence"] for item in journals}) == len(journals), "duplicate admission sequence")
    for entry in sorted(journals, key=lambda item: item["sequence"]):
        matches[entry["role"], entry["profile"]].append(entry)
    for usage in row["usage"]:
        key = usage["role"], usage.get("requested_profile")
        if matches[key]:
            usage["admission_sequence"] = matches[key].pop(0)["sequence"]
    row["admissions"] = sorted(journals, key=lambda item: item["sequence"])
    for remaining in matches.values():
        for entry in remaining:
            row["usage"].append({"role": entry["role"], "requested_profile": entry["profile"],
                                 "process_started": None, "admission_sequence": entry["sequence"]})
    if refs.get("approval"):
        for key, name in (("planner", "plan-decision.json"), ("final", "final-decision.json")):
            decision = read_json(scoped(root, name))
            verify(decision)
            require(decision["sha256"] == refs["approval"][key], "decision digest mismatch")
        require(Counter(decision["admissions"]) == Counter(item["sha256"] for item in journals),
                "decision admission mismatch")


def read_case(root, row, measurement, diagnostics):
    refs = measurement.get("evidence", {})
    usage = measurement.get("usage") or {}
    run_id = usage.get("run_id")
    if not measurement:
        try:
            execution = scoped(root, "execution.db")
            if execution.exists():
                with snapshot(execution) as (native, _):
                    run, = native.conn.execute("SELECT id FROM runs")
                    partial = routing_usage.report(native, run["id"])
                row["usage"] = measured_rows({"usage": partial}, row)
                row["usage_basis"] = "partial_native_readback"
        finally:
            # Preserve reservations even when partial native readback fails.
            read_admissions(root, row, refs)
        return None
    read_admissions(root, row, refs)
    if refs.get("stop"):
        stop = scoped(root, "stop.json")
        verify(read_json(stop))
        require(fingerprint(stop) == refs["stop"], "stop packet digest mismatch")
        row["diagnostics"].append({"kind": "sealed_stop", "sha256": refs["stop"]})
    for path in diagnostics:
        x = read_json(path)
        verify(x)
        require(x["batch"] == row["batch"] and x["original_result_sha256"] == row["result_sha256"]
                and x["execution_uid"] == usage.get("execution_uid")
                and x.get("delivery_sha256", row["artifact_sha256"]) == row["artifact_sha256"],
                "diagnostic binding mismatch")
        row["diagnostics"].append({"kind": x["kind"], "sha256": x["sha256"], "record": x})

    with Archive(scoped(root, "archive")) as archive:
        records = [doc for doc in collection.observations(archive) if not doc["checkpoint"]]
        if not records:
            return None
        doc, = records
        label = collection.accepted_label(archive, doc)
        binding = doc.get("benchmark")
        legacy = evidence_scope.legacy_benchmark(doc["source"], uid=doc["uid"], observation=doc["id"])
        require(not binding or all(binding[k] == row[k] for k in evidence_scope.BINDING),
                "native observation belongs to a different assignment")
        require(not legacy or all(legacy[k] == row[k] for k in ("window", "batch", "cell")),
                "legacy observation belongs to a different assignment")
        row.update(observation=doc["id"], observation_sha256=doc["sha256"], execution_uid=doc["uid"],
                   label_sha256=label["sha256"] if label else None, origin_sha256=archive.manifest["sha256"])
        require(all(item.get("record", {}).get("observation", doc["id"]) == doc["id"]
                    for item in row["diagnostics"]), "diagnostic observation mismatch")
        require(doc["uid"] == usage.get("execution_uid") and type(run_id) is int, "sealed native identity missing")
        with snapshot(scoped(root, "execution.db")) as (native, _):
            require(evidence_db.native_link(native, doc) == run_id, "native observation mismatch")
            live = routing_usage.report(native, run_id)
            require(live["attempts"] == usage["attempts"], "native attempt measurement mismatch")
            run = native.run(run_id)
            start, end = run["execution_started_at"], run["execution_finished_at"]
            if start is not None and end is not None and end >= start:
                row["native_workflow_wall_ms"] = round((end - start) * 1000)
        with snapshot(scoped(root, "evidence.db")) as (local, _):
            stored, = evidence_db.validated_records(local.conn)
            require(stored == (doc, [label] if label else []), "local evidence mismatch")
        if row["stage"] == "completed":
            packet = scoped(root, "review.json")
            review = read_json(packet)
            verify(review)
            require(fingerprint(packet) == refs["packet"] and review["observation"] == doc["sha256"]
                    and label and review["label"] == label["sha256"]
                    and label["result"]["artifact"] == row["artifact_sha256"]
                    and (not refs.get("approval") or refs["approval"]["label"] == label["sha256"])
                    and label["result"]["verdict"] == {"pass": "functional_pass", "fail": "functional_failure"}.get(row["functional"]),
                    "acceptance packet mismatch")
        else:
            require(label is None, "label on unfinished assignment")
        receipts = [read_json(scoped(root, p.name)) for p in sorted(root.glob("receipt*.json"))]
        for profile, digest in refs.get("receipts", {}).items():
            require(any(item["profile"] == profile and item["attestation"] == digest for item in receipts),
                    "verification receipt missing or mismatched")
        group = evidence_ingestion._group(archive, doc["id"])
        row["acceptance_verified"] = bool(group and row["stage"] == "completed")
        return group


def read_batch(root, item, catalog):
    batch = item["batch"]
    with Archive(scoped(root, item["archive"])) as archive:
        plan = manifest._load(archive, batch)
        states = manifest.status(archive, batch)
        cells = {}
        groups = {}
        suites = item.get("suites", {})
        require(suites.keys() <= {cell["window"] for cell in plan["cells"]}
                and all(is_hash(value) for value in suites.values()), "invalid suite bindings")
        cases = item.get("cases", {})
        diagnostics = item.get("diagnostics", {})
        require(cases.keys() | diagnostics.keys() <= {cell["id"] for cell in plan["cells"]},
                "case mapping outside batch")
        for cell, state in zip(plan["cells"], states, strict=True):
            cid = cell["id"]
            suite_digest = suites.get(cell["window"])
            catalog.check_cell(cell, suite_digest, plan["scope"].get("protocol"))
            claim = archive.read(f"claim-{batch}-{cid}.json") if state["status"] != "unstarted" else {}
            result = archive.read(f"result-{batch}-{cid}.json") if state["status"] == "recorded" else {}
            m = result.get("measurement", {})
            row = {**cell, "cell": cid, "batch": batch, "suite": item.get("suite"),
                   "suite_sha256": suite_digest,
                   "claim_sha256": claim.get("sha256"), "result_sha256": result.get("sha256"),
                   "artifact_sha256": result.get("artifact"),
                   "outcome": result.get("outcome", state["status"]), "stage": m.get("stage"),
                   "functional": m.get("functional"), "failure": m.get("failure"),
                   "sealed_launch_counts": result.get("launches"),
                   "usage": measured_rows(m, cell), "usage_basis": "sealed_result" if m else None, "admissions": [], "diagnostics": [],
                   "native_workflow_wall_ms": None, "acceptance_verified": False, "findings": []}
            cells[cid] = row
            if cid in cases and claim:
                try:
                    group = read_case(scoped(root, cases[cid]), row, m,
                                      sorted(scoped(root, name) for name in diagnostics.get(cid, [])))
                    if group:
                        row["source_archive"] = str(Path(cases[cid]) / "archive")
                        groups[cid] = group
                    else:
                        row["findings"].append("missing or unfinished observation")
                except READ_ERRORS as exc:
                    row["findings"].append("missing case evidence" if isinstance(exc, FileNotFoundError)
                                           else "unverifiable case evidence")
            elif claim:
                row["findings"].append("missing case mapping")
            if claim and not result:
                row["findings"].append("consumed claim without sealed result")
            if not row["usage"] and claim:
                row["findings"].append("missing sealed telemetry")
            if claim and not row["admissions"]:
                row["findings"].append("missing admission evidence")

    exports, findings = [], []
    for name in sorted(set(item.get("exports", []))):
        try:
            exports.append(check_export(scoped(root, name), batch, cells))
        except READ_ERRORS:
            findings.append({"batch": batch, "finding": "unverifiable export", "export": name})
    return plan["scope"], list(cells.values()), groups, exports, findings


def destination_plan(root, descriptor, entries, groups, split, *, catalog_bound):
    result = {"destination": None, "before": None, "after": None}
    if descriptor is None:
        for entry in entries:
            entry["status"] = "unchecked"
        return result

    try:
        with snapshot(scoped(root, descriptor["snapshot"])) as (store, identity):
            conn = store.conn
            result["destination"] = {"id": descriptor["id"], **identity,
                                     "schema": evidence_db.require_schema(conn)}
            scope = evidence_scope.store_scope(conn)
            result["destination"]["purpose"] = scope.purpose
            result["destination"]["scope_sha256"] = scope.doc["sha256"] if scope.doc else None
            require(scope.purpose == split or (not catalog_bound and scope.doc is None),
                    "destination is not bound to this split")
            known = {entry["observation"] for entry in entries}
            existing = {doc["id"]: (doc, labels) for doc, labels in evidence_db.validated_records(conn)}
            result["before"] = {"observations": len(existing), "labels": sum(len(x[1]) for x in existing.values())}
            require(existing.keys() <= known, "destination contains evidence outside this split inventory")
            for entry in entries:
                oid = entry["observation"]
                group = groups[oid]
                doc = group[0][0]
                try:
                    status = evidence_ingestion._inspect(store, oid, group, enforce_scope=scope.doc is not None)
                    if oid in existing:
                        obs = conn.execute("SELECT origin_sha256, local_run_id FROM evidence_observations WHERE id=?",
                                           (oid,)).fetchone()
                        require(obs["origin_sha256"] == entry["origin_sha256"] and obs["local_run_id"] is None,
                                "destination origin or native binding mismatch")
                        labels = conn.execute("SELECT sha256, origin_sha256 FROM evidence_acceptance WHERE observation_id=?",
                                              (oid,))
                        require(all(x["sha256"] == entry["label_sha256"] and x["origin_sha256"] == entry["origin_sha256"]
                                    for x in labels), "destination has different acceptance evidence")
                    else:
                        require(conn.execute("""SELECT 1 FROM evidence_observations
                            WHERE source=? AND provenance=? AND (uid=? OR source_unit=?)""",
                                             (doc["source"], doc["provenance"], doc["uid"],
                                              evidence_db._source_unit(doc))).fetchone() is None,
                                "destination source unit already exists")
                except (ValueError, evidence_db.ImportProblem):
                    status = {"status": "conflicting"}
                entry.update({key: value for key, value in status.items()
                              if key in ("status", "pending_observation", "pending_label", "duplicates")})
            if all(entry["status"] in ("pending", "identical") for entry in entries):
                result["after"] = {
                    count: result["before"][count] + sum(entry.get(flag, False) for entry in entries)
                    for count, flag in (("observations", "pending_observation"), ("labels", "pending_label"))}
    except READ_ERRORS:
        for entry in entries:
            entry["status"] = "blocked"
        result["finding"] = "destination unavailable, invalid or outside split inventory"
    return result


def summarize(rows):
    usage = [event for row in rows for event in row["usage"]]
    pairs = defaultdict(list)
    for row in rows:
        pairs[row["batch"], row["family"]].append(row)
    admission = [j for row in rows for j in row["admissions"]]
    sealed_counts = Counter()
    for row in rows:
        sealed_counts.update(row["sealed_launch_counts"] or {})
    return {
        "families": len({row["family"] for row in rows}),
        "assignments": len(rows),
        "claims": sum(bool(row["claim_sha256"]) for row in rows),
        "observations": len({row["observation"] for row in rows if row.get("observation")}),
        "labels": len({row["label_sha256"] for row in rows if row["acceptance_verified"]}),
        "outcomes": dict(Counter(row["outcome"] for row in rows)),
        "verified_functional": dict(Counter(row["functional"] for row in rows if row["acceptance_verified"])),
        "complete_matched_pairs": sum(a["acceptance_verified"] and b["acceptance_verified"]
                                      and a["config"]["worker"] != b["config"]["worker"]
                                      for group in pairs.values() for a, b in combinations(group, 2)),
        "sealed_role_launch_counts": dict(sealed_counts),
        "confirmed_starts": sum(event["process_started"] is True for event in usage),
        "unknown_start_records": sum(event["process_started"] is None for event in usage),
        "admission_mills": sum(j["admission_mills"] for j in admission) if admission else None,
        "resources": resources(usage),
        "admission_by_role_mills": {role: sum(j["admission_mills"] for j in admission if j["role"] == role)
                                    for role in sorted({j["role"] for j in admission})},
        "roles": {role: resources([event for event in usage if event["role"] == role])
                  for role in sorted({event["role"] for event in usage})},
        "workflow": resources(rows, ("native_workflow_wall_ms",), start_only=False),
    }


def without_locations(rows):
    return [{key: value for key, value in row.items() if key != "source_archive"} for row in rows]


def reconcile(root, inventory):
    """Return a deterministic report and a plan. The plan grants no write authority."""
    require(inventory["schema"] == 1, "unsupported closeout inventory schema")
    catalog = benchmark_catalog.load(scoped(root, inventory["catalog"]) if "catalog" in inventory else None)
    catalog_bound = any(item.get("suites") for item in inventory["batches"])
    dest = inventory.get("destinations", {})
    require(dest.keys() <= set(SPLITS), "production destinations are outside benchmark closeout")
    require(len({v["id"] for v in dest.values()}) == len(dest)
            and len({v["snapshot"] for v in dest.values()}) == len(dest), "destinations must be distinct")
    if len(dest) == 2:
        paths = [scoped(root, dest[split]["snapshot"]) for split in SPLITS]
        require(not all(path.exists() for path in paths) or not paths[0].samefile(paths[1]),
                "destinations refer to the same file")
    batches, groups, exports, scopes, findings = {}, {}, defaultdict(list), {}, []
    blocked = set()
    for item in sorted(inventory["batches"], key=lambda x: json.dumps(x, sort_keys=True)):
        batch = item["batch"]
        require(is_hash(batch), "invalid batch identifier")
        require(item.get("suite") is None or isinstance(item["suite"], str), "suite must be a versioned identifier")
        try:
            scope, rows, case_groups, copies, issues = read_batch(root, item, catalog)
        except READ_ERRORS:
            findings.append({"batch": batch, "finding": "unverifiable batch registration or ledger"})
            blocked.add(batch)
            continue
        if batch in batches and (without_locations(batches[batch]) != without_locations(rows)
                                 or groups[batch] != case_groups):
            findings.append({"batch": batch, "finding": "conflicting copies of batch"})
            blocked.add(batch)
        elif batch not in batches:
            batches[batch], groups[batch], scopes[batch] = rows, case_groups, scope
        exports[batch].extend(copies)
        findings.extend(issues)
    rows = [row for batch in sorted(batches) for row in batches[batch]]
    # A repeated execution across different assignments is ambiguous even if its bytes agree.
    indices = defaultdict(list)
    family_splits = defaultdict(set)
    sequences = Counter()
    for row in rows:
        family_splits["family", row["family"]].add(row["window"])
        family_splits["task", row["seed_commit"], row["goal"], row["evaluator"]].add(row["window"])
        for key in ("observation", "execution_uid"):
            if row.get(key):
                indices[key, row[key]].append(row)
        group = groups[row["batch"]].get(row["id"])
        if group:
            doc = group[0][0]
            indices["source_unit", doc["source"], doc["provenance"], evidence_db._source_unit(doc)].append(row)
        sequences.update((row["batch"], entry["sequence"]) for entry in row["admissions"])
    for matches in indices.values():
        if len(matches) > 1:
            for row in matches:
                row["findings"].append("duplicate or conflicting execution identity")

    allowlists = {split: [] for split in SPLITS}
    rejected = []
    by_id = {}
    for row in rows:
        if (len(family_splits["family", row["family"]]) > 1
                or len(family_splits["task", row["seed_commit"], row["goal"], row["evaluator"]]) > 1):
            row["findings"].append("training and holdout family overlap")
        if any(sequences[row["batch"], entry["sequence"]] > 1 for entry in row["admissions"]):
            row["findings"].append("conflicting batch admission sequence")
        if row["batch"] in blocked:
            row["findings"].append("unverifiable or conflicting batch")
        row["findings"] = sorted(set(row["findings"]))
        group = groups[row["batch"]].get(row["id"])
        if group and not row["findings"]:
            entry = {key: row.get(key) for key in ("batch", "id", "observation", "observation_sha256",
                                                  "origin_sha256", "label_sha256", "execution_uid", "window", "source_archive", "suite_sha256")}
            entry["provenance"] = group[0][0]["provenance"]
            allowlists[row["window"]].append(entry)
            by_id[entry["observation"]] = group
        elif row["claim_sha256"] or row["findings"]:
            rejected.append({"batch": row["batch"], "cell": row["id"], "observation": row.get("observation"),
                             "findings": row["findings"] or ["no importable observation"]})
    plans = {}
    for split in SPLITS:
        entries = sorted(allowlists[split], key=lambda x: x["observation"])
        state = destination_plan(root, dest.get(split), entries, by_id, split, catalog_bound=catalog_bound)
        ready = not blocked and not state.get("finding") and (
            not catalog_bound or all(x["suite_sha256"] for x in entries)) and all(
            x["status"] in ("pending", "identical") for x in entries)
        plans[split] = {**state, "records": entries, "ready": ready and state["destination"] is not None,
                        "allowlist": [x["observation"] for x in entries] if ready else []}
    ingestion = sealed({"schema": 2 if catalog_bound else 1, "mode": "read_only", "production": "excluded",
                        "idempotency": "Reverify split, destination and source digests. Insert pending records only. "
                                       "Exact identity, origin and label replay must return identical.",
                        "splits": plans, "quarantined": rejected, "findings": findings})

    profile_groups = defaultdict(list)
    for row in rows:
        profile_groups[row["suite_sha256"], row["suite"], row["window"], row["config"]["worker"]].append(row)
    export_report = {}
    for batch, copies in sorted(exports.items()):
        seen = set()
        records = []
        for report in sorted(copies, key=lambda x: x["manifest_sha256"]):
            key = tuple(sorted(report["results"].items()))
            records.append({**report, "duplicate_results": key in seen})
            seen.add(key)
        clean = {x["elapsed_seconds"] for x in copies if x["stop"] is None
                 and isinstance(x["elapsed_seconds"], (int, float))
                 and x["elapsed_seconds"] >= 0 and all(x["results"].values())}
        export_report[batch] = {"records": records,
                                "batch_elapsed_seconds": next(iter(clean)) if len(clean) == 1 else None}
    return sealed({"schema": 1, "batches": scopes, "assignments": rows, "summary": summarize(rows),
                   "splits": {split: summarize([row for row in rows if row["window"] == split]) for split in SPLITS},
                   "profiles": [{"suite_sha256": suite_digest, "suite": suite, "window": split, "profile": profile,
                                 **summarize(group)}
                                for (suite_digest, suite, split, profile), group in sorted(profile_groups.items(),
                                                                            key=lambda x: str(x[0]))],
                   "exports": export_report, "ingestion": ingestion})


def human(report):
    summary = report["summary"]
    lines = ["Benchmark closeout", f"Batches {len(report['batches'])} | Families {summary['families']} | "
             f"Assignments {summary['assignments']} | Consumed claims {summary['claims']}",
             f"Observations {summary['observations']} | Verified labels {summary['labels']} | "
             f"Complete matched pairs {summary['complete_matched_pairs']}",
             "Outcomes " + json.dumps(summary["outcomes"], sort_keys=True),
             f"Confirmed starts {summary['confirmed_starts']} | Unknown starts {summary['unknown_start_records']} | "
             f"Admission mills {summary['admission_mills']}",
             f"Duplicate export result sets {sum(x['duplicate_results'] for exports in report['exports'].values() for x in exports['records'])}"]
    for name, metrics in [("all", summary["resources"]), *summary["roles"].items(), ("workflow", summary["workflow"])]:
        lines.append(name)
        for metric, values in metrics.items():
            lines.append(f"  {metric} {values['subtotal']} ({values['measured']} measured, {values['missing']} missing)")
    elapsed = [item["batch_elapsed_seconds"] for item in report["exports"].values()
               if item["batch_elapsed_seconds"] is not None]
    lines.append(f"Batch elapsed seconds {sum(elapsed) if elapsed else None} "
                 f"({len(elapsed)} of {len(report['batches'])} batches measured)")
    for profile in report["profiles"]:
        wall = profile["roles"].get("worker", {}).get("wall_ms", {})
        suite = profile["suite_sha256"] or profile["suite"]
        scope = f" | Suite {suite}" if suite else ""
        lines.append(f"{profile['window']} {profile['profile']}{scope} | Assigned {profile['assignments']} | "
                     f"Labels {profile['labels']} | Worker median ms {wall.get('median')}")
    for split, plan in report["ingestion"]["splits"].items():
        lines.append(f"{split} ingestion " + json.dumps(dict(Counter(x["status"] for x in plan["records"])), sort_keys=True))
    lines.append(f"Quarantined assignments {len(report['ingestion']['quarantined'])}")
    for entry in report["ingestion"]["quarantined"]:
        lines.append(f"  {entry['cell']} " + ", ".join(entry["findings"]))
    for entry in report["ingestion"]["findings"]:
        lines.append(f"  {entry['batch']} {entry['finding']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="root of private, quiescent input files")
    parser.add_argument("--inventory", type=Path, required=True, help="schema 1 inventory JSON")
    parser.add_argument("--format", choices=("json", "text"), default="text")
    args = parser.parse_args(argv)
    try:
        report = reconcile(args.root.resolve(strict=True), read_json(args.inventory))
    except READ_ERRORS as exc:
        parser.exit(2, f"closeout failed ({type(exc).__name__}); check input paths and inventory\n")
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) if args.format == "json" else human(report))
    plan = report["ingestion"]
    return int(bool(plan["findings"] or plan["quarantined"]
                    or any(p.get("finding") or any(x["status"] == "conflicting" for x in p["records"])
                           for p in plan["splits"].values())))


if __name__ == "__main__":
    raise SystemExit(main())
