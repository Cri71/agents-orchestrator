"""Write allowlisted reporting artifacts from a batch's existing evidence."""

import csv
import json
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from . import benchmark_manifest as manifest, evidence_collection, evidence_db, provider_policy, routing_usage
from .evidence_archive import Archive, verify
from .store import Store

METRICS = ("wall_ms", "input_tokens", "cached_input_tokens", "output_tokens", "api_equivalent_usd")
NATIVE = ("attempt_id", "routing_decision_id", "process_started", "exit_code", "launcher_termination",
          "operational_outcome", "usage_status", *METRICS)
COLUMNS = ("batch", "assignment", "cell", "family", "window", "title", "status", "stage", "failure", "functional",
           "role", "planned_profile", "requested_profile", "run_id", "execution_uid", *NATIVE, "cache_write_input_tokens",
           "admission_sequence", "admission_mills", "receipt", "observation", "label", "execution_store",
           "evidence_store", "evidence_archive")
READ_ERRORS = (OSError, ValueError, TypeError, KeyError, sqlite3.Error)
STOP_REASONS = {"batch operator stop", "batch authority outside validity", "batch authority changed",
                "provider scope or validity mismatch", "batch launch or admission cap", "batch installation changed",
                "batch account, runtime or provider binding mismatch", "verification margin", "dispatch stopped",
                "fresh receipt required", "Supervisor stopped", "installed release changed before acceptance"}


def profile_name(profile):
    if isinstance(profile, dict) and all(profile.get(key) for key in ("backend", "model", "effort")):
        return ":".join(profile[key] for key in ("backend", "model", "effort"))
    return None


def totals(rows):
    starts = [row for row in rows if row.get("process_started") is True]
    metrics = {}
    for name in METRICS:
        values = [row[name] for row in starts if row.get(name) is not None]
        metrics[name] = {"subtotal": sum(values) if values else None, "measured": len(values),
                         "missing": len(starts) - len(values)}
    return {"confirmed_starts": len(starts),
            "unknown_start_records": sum(row.get("process_started") is None and row.get("role") is not None for row in rows),
            "metrics": metrics}


def case_persistence(root, usage, evidence, completed):
    expected_label = (evidence.get("approval") or {}).get("label") if completed else None
    if root is None or not root.is_dir():
        return {"local_status": "unavailable", "label": expected_label}
    paths = {"execution_store": root / "execution.db", "evidence_store": root / "evidence.db",
             "evidence_archive": root / "archive"}
    info = {key: str(path) for key, path in paths.items() if path.exists()}
    info["local_status"] = "unavailable"
    for key in ("execution_store", "evidence_store"):
        if key in info:
            try:
                with closing(Store(paths[key], read_only=True)) as store:
                    info[key + "_schema"] = store.schema_version()
            except READ_ERRORS:
                info[key + "_schema"] = None
    if "evidence_archive" not in info:
        return info
    try:
        with Archive(paths["evidence_archive"]) as archive:
            observations = list(evidence_collection.observations(archive))
            if not observations:
                return info
            observation, = observations
            label = evidence_collection.accepted_label(archive, observation)
        if not usage.get("execution_uid") or observation["uid"] != usage["execution_uid"]:
            info["local_status"] = "mismatch"
            return info
        info.update(observation=observation["id"], observation_sha256=observation["sha256"])
        if completed:
            packet = (root / "review.json").read_bytes()
            review = json.loads(packet)
            verify(review)
            if (sha256(packet).hexdigest() != evidence["packet"] or review["observation"] != observation["sha256"]
                    or not label or label["sha256"] != review["label"]
                    or expected_label and label["sha256"] != expected_label):
                info["local_status"] = "mismatch"
                return info
            info.update(label=label["sha256"], evidence_verdict=label["result"]["verdict"])
        elif label:
            info["unreconciled_label_sha256"] = label["sha256"]
        if "execution_store" in info:
            with closing(Store(paths["execution_store"], read_only=True)) as store:
                info["native_link_verified"] = evidence_db.native_link(store, observation) == usage.get("run_id")
        if "evidence_store" in info:
            with closing(Store(paths["evidence_store"], read_only=True)) as store:
                (stored, labels), = evidence_db.validated_records(store.conn)
                info["supplemental_label_count"] = len(labels) - int(label in labels)
                info["local_status"] = ("verified" if stored == observation and (label is None or label in labels)
                                        and info.get("native_link_verified") else "mismatch")
    except READ_ERRORS:
        info["local_status"] = "unverifiable"
    return info


def reservations(root, batch, cell, quote):
    if root is None:
        return None
    entries = {}
    try:
        for path in sorted(root.glob("batch-admission-*.json")):
            entry = json.loads(path.read_bytes())
            verify(entry)
            key = (entry["role"], entry["profile"])
            if (entry["batch"] != batch or entry["cell"] != cell or entry["admission_mills"] != quote
                    or not manifest.count(entry["sequence"]) or not entry["sequence"] or key in entries):
                raise ValueError("reservation scope mismatch")
            entries[key] = entry
    except READ_ERRORS:
        return None
    return entries


def local_usage(root):
    if root and (root / "execution.db").is_file():
        try:
            with closing(Store(root / "execution.db", read_only=True)) as store:
                return routing_usage.report(store, 1)
        except READ_ERRORS:
            return None
    return None


def measurement_rows(measurement, cell):
    usage = measurement.get("usage") or {}
    refs = measurement.get("evidence", {}).get("receipts", {})
    for profile, v in measurement.get("verifications", {}).items():
        tokens = v["observations"].get("token_counts") or {}
        yield {"role": "verification", "requested_profile": profile, "receipt": refs.get(profile),
               "process_started": v.get("process_started"), "exit_code": v.get("cli_exit_code"),
               "launcher_termination": v.get("launcher_termination"), "operational_outcome": v.get("result"),
               "usage_status": v["observations"].get("usage_status"),
               "api_equivalent_usd": v.get("api_equivalent_usd"), "wall_ms": v.get("wall_ms"),
               **{key: tokens.get(key) for key in ("input_tokens", "cached_input_tokens", "output_tokens",
                                                   "cache_write_input_tokens")}}
    for attempt in usage.get("attempts", []):
        role = attempt["role"]
        native = {key: attempt.get(key) for key in NATIVE}
        if attempt.get("timing") != "measured":
            native["wall_ms"] = None
        yield {"role": role, "planned_profile": cell["config"].get(role),
               "requested_profile": profile_name(attempt.get("requested")), **native}


def write(authority, archive, plan, summary, events):
    """Export without writing to either the case Stores or the evidence archive."""
    batch = plan["sha256"]
    output = Path(tempfile.mkdtemp(prefix=f".results-{batch[:12]}-", dir=authority.archive.parent))
    rows, assignments, persistence = [], [], []
    for index, (cell, state) in enumerate(zip(plan["cells"], summary["assignments"], strict=True), 1):
        cid, status = cell["id"], state["status"]
        result = archive.read(f"result-{batch}-{cid}.json") if status == "recorded" else {}
        measurement = result.get("measurement", {})
        case = authority.document["cases"].get(cid)
        root = None
        if status != "unstarted" and case:
            try:
                candidate = Path(case["execution"]["directory"]) / "run"
                if not candidate.is_absolute() or candidate.resolve(strict=True) != candidate:
                    raise ValueError("unsafe case readback path")
                with provider_policy._trusted_directory(candidate):
                    root = candidate
            except READ_ERRORS:
                pass
        if status == "claimed_do_not_rerun":
            measurement = {"usage": local_usage(root)}
        evidence = measurement.get("evidence", {})
        usage = measurement.get("usage") or {}
        link = case_persistence(root, usage, evidence, measurement.get("stage") == "completed")
        title = cell.get("planner_descriptor", {}).get("title")
        base = {"batch": batch, "assignment": index, "cell": cid, "family": cell["family"], "window": cell["window"],
                "title": title, "status": result.get("outcome", status), "stage": measurement.get("stage"),
                "failure": measurement.get("failure"), "functional": measurement.get("functional"),
                "run_id": usage.get("run_id"), "execution_uid": usage.get("execution_uid"),
                **{key: link.get(key) for key in ("observation", "label", "execution_store", "evidence_store", "evidence_archive")}}
        journal = reservations(root, batch, cid, authority.quote)
        measured = list(measurement_rows(measurement, cell))
        seen = set()
        for row in measured:
            key = (row["role"], row["requested_profile"])
            entry = (journal or {}).get(key)
            if entry and key not in seen:
                row.update(admission_sequence=entry["sequence"], admission_mills=entry["admission_mills"])
                seen.add(key)
        for key, entry in (journal or {}).items():
            if key not in seen:
                measured.append({"role": key[0], "requested_profile": key[1], "process_started": None,
                                 "admission_sequence": entry["sequence"], "admission_mills": entry["admission_mills"]})
        assignments.append({**base, "worker_profile": cell["config"]["worker"], "result_sha256": result.get("sha256"),
                            "packet_sha256": evidence.get("packet"), "usage": totals(measured)})
        persistence.append({"assignment": index, "cell": cid, **link,
                            "central_ingestion": "not_checked", "sealed_result": result.get("sha256")})
        rows.extend({**base, **row} for row in measured or [{}])

    files = {
        "batch-summary.json": {**{k: v for k, v in summary.items() if k not in ("paired", "assignments", "stop")},
                               "stop": authority.stop_type, "stop_reason": (summary.get("stop")
                                                                            if summary.get("stop") in STOP_REASONS else None),
                               "assignments": assignments,
                               "outcomes": dict(Counter(a["status"] for a in assignments))},
        "paired-report.json": summary["paired"],
        "usage-summary.json": {"batch": batch, "confirmed_starts_basis": "sealed_batch_results_and_partial_native_readback",
                               "total": totals(rows),
                               "roles": {role: totals([row for row in rows if row.get("role") == role])
                                         for role in ("verification", "planner", "worker", "reviewer")}},
        "verification-usage.json": {"batch": batch, "records": [row for row in rows if row.get("role") == "verification"]},
        "persistence-report.json": {"batch": batch, "batch_archive": str(authority.archive), "assignments": persistence},
    }
    for name, doc in files.items():
        (output / name).write_text(json.dumps(doc, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    with (output / "performance.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    (output / "execution.log").write_text("".join(line + "\n" for line in events), encoding="utf-8")
    with (output / "manifest.sha256").open("x", encoding="ascii") as stream:
        for path in sorted(output.iterdir()):
            if path.name != "manifest.sha256":
                stream.write(f"{sha256(path.read_bytes()).hexdigest()}  {path.name}\n")
    return output.rename(output.with_name(output.name.removeprefix(".")))
