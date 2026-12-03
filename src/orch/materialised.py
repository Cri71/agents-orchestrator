"""Immutable offline performance estimates backed by sealed evidence."""

from __future__ import annotations

import json
import os
import stat
from collections import Counter
from contextlib import closing
from copy import deepcopy

from . import evidence_collection as collection
from . import evidence_db, registry
from . import requested_calibration as calibration
from .calibration import Policy, canonical, digest
from .cold_start import CalibrationSnapshot, EvidenceLookup, HistoricalProjection
from .cold_start_evidence import _ReviewedArtifact
from .evidence_archive import sealed, verify
from .evidence_cli import readiness_report
from .requested_evidence import COMMIT, fields, is_hash, number, require
from .store import connect_existing
from .topology_advisor import describe_observation

INPUT = "orch_materialisation_input_v1"
SNAPSHOT = "orch_performance_estimates_v1"
REVIEW = "orch_performance_review_v1"
# Frozen evidence includes the sealed sources, so the portable input can exceed the per-record cap.
MAX_BYTES = 1024**3


def read(path):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_BYTES, "invalid materialisation file")
        data = stream.read(info.st_size + 1)
    require(len(data) == info.st_size, "materialisation file changed during read")
    return json.loads(data, object_pairs_hook=registry._object, parse_constant=registry._constant)


def encode(document):
    payload = canonical(document) + b"\n"
    require(len(payload) <= MAX_BYTES, "materialisation file is too large")
    return payload


def publish(output, document):
    registry.publish_bytes(encode(document), output, reuse=True)
    fd = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare(database, as_of):
    require(number(as_of), "invalid evidence cutoff")
    with closing(connect_existing(database, read_only=True)) as conn, conn:
        conn.execute("BEGIN")
        records = [
            [doc, [label for label in labels if label["result"]["available_at"] < as_of]]
            for doc, labels in evidence_db.validated_records(conn) if doc["available_at"] < as_of
        ]
        require(conn.execute("PRAGMA foreign_key_check(evidence_acceptance)").fetchone() is None,
                "orphaned acceptance evaluation")
    return sealed({"kind": INPUT, "as_of": as_of, "records": records})


def _pairs(frozen):
    fields(frozen, "kind as_of records sha256", "invalid frozen performance input")
    verify(frozen)
    as_of = frozen["as_of"]
    require(frozen["kind"] == INPUT and number(as_of) and isinstance(frozen["records"], list),
            "invalid frozen performance input")
    last = ""
    source_units = set()
    for doc, evaluations in frozen["records"]:
        collection.validate(doc)
        require(not doc["checkpoint"] and doc["available_at"] < as_of and doc["id"] > last,
                "provisional, duplicate, unordered or future observation")
        last = doc["id"]
        unit = (doc["provenance"], doc["source"], evidence_db._source_unit(doc))
        require(unit not in source_units, "duplicate execution identity")
        source_units.add(unit)
        previous_key = (-1, "")
        previous = {}
        for label in evaluations:
            collection.validate_label(doc, label)
            key = (label["result"]["available_at"], label["sha256"])
            require(previous_key < key and key[0] < as_of, "duplicate, unordered or future acceptance")
            require(all(evidence_db._compatible_label(old, label) for old in previous.values()),
                    "conflicting acceptance evaluations")
            previous.setdefault(label["provenance"], label)
            previous_key = key
        yield doc, evidence_db.preferred_label(evaluations)


def _descriptions(pairs, as_of):
    """Run-level accounting preserves failures, late labels and non-profile observations."""
    counts = {}
    topology = {}
    for doc, label in pairs:
        counter = counts.setdefault(doc["provenance"], Counter())
        counter["observations"] += 1
        counter["independent_labels"] += bool(label and label["provenance"] == "independent_attestation")
        counter["manual_labels"] += bool(label and label["provenance"] == "manual_operator")
        row = collection._row_with_label(doc, label)
        if row:
            functional, delivery, operational = calibration.labels(row, as_of)
            counter["functional_passes"] += functional is True
            counter["delivery_passes"] += delivery is True
            counter["operational_passes"] += operational is True
            counter["unknown_functional_correctness"] += functional is None
            counter["unattributed_worker"] += calibration.compatible_profile(row) is None
        else:
            counter["no_requested_projection"] += 1
        record = doc["record"]
        if record and doc["provenance"] != "synthetic":
            structure = record["post_plan"] or {}
            start, end = record["execution_started_at"], record["execution_finished_at"]
            topology[doc["id"]] = {
                "configured_topology": record["configured_topology"], "realised_topology": record["topology"],
                "worker_capacity": record["worker_limit"], "frontier_width": structure.get("frontier"),
                "ownership_overlap": structure.get("overlap"), "topology_policy": structure.get("policy"),
                "observed_worker_attempt_overlap": record["attempt_overlap"],
                "execution_started_at": start, "execution_finished_at": end,
                "execution_elapsed_ms": (end - start) * 1000 if start is not None and end is not None and end >= start
                else None,
                "integration_outcomes": dict(Counter(a["merge_status"] for a in record["attempts"]
                                                     if a["merge_status"] is not None)),
                "observed_task_retries": {str(t["id"]): t["retries"] for t in record["tasks"]},
                "retry_and_integration_attempts": [
                    {k: a[k] for k in ("id", "role", "attempt_no", "reason", "merge_status", "wall_ms", "timing",
                                       "tokens", "partial_token_subtotals", "api_equivalent_usd")}
                    for a in record["attempts"] if (a["attempt_no"] or 0) > 1 or a["merge_status"] is not None
                ],
                "requested_run_measurements": describe_observation(row, as_of) if row else None,
                "wall_ms": record["wall_ms"], "wall_timing": record["timing"],
                "execution_status": record["status"], "acceptance": label,
            }
    return counts, topology


def generate(frozen, *, implementation, cutoff, until=None):
    document, _ = _build(frozen, implementation=implementation, cutoff=cutoff, until=until)
    return document


def _build(frozen, *, implementation, cutoff, until):
    require(is_hash(implementation, COMMIT), "implementation must be a source revision")
    pairs = list(_pairs(frozen))
    as_of = frozen["as_of"]
    require(number(cutoff) and cutoff <= as_of and (until is None or number(until) and cutoff < until <= as_of),
            "calibration windows exceed the frozen evidence cutoff")
    data = collection.prepare_pairs(pairs)
    readiness = readiness_report(data, cutoff, until)
    report = readiness["profile_report"]
    freshness = report["freshness_seconds"]
    visible, _, proposed, held, families, held_families = calibration.split(data, cutoff, until, freshness)
    held_ids = {row["id"] for row in held}
    visible_ids = {row["id"] for row in visible}
    proposed_ids = {row["id"] for row in proposed}
    assignments = {}
    for row in data["rows"]:
        id_ = row["id"]
        if id_ in visible_ids:
            assignment = "training" if row["finished_at"] >= cutoff - freshness else "stale_training"
            family = families[id_]
        elif id_ in held_ids:
            assignment, family = "holdout", held_families[id_]
        elif id_ in proposed_ids:
            assignment, family = "excluded_holdout", held_families[id_]
        else:
            assignment, family = "outside_calibration_window", None
        assignments[id_] = {"assignment": assignment,
                            "independent_family": list(family) if isinstance(family, tuple) else None}

    # Descriptive estimates retain all observed rows at the freeze time. The Phase 7B
    # report above retains its narrower temporal windows and exact statistical semantics.
    rows = data["rows"]
    estimates = calibration._cohorts(rows, calibration.family_index(rows), as_of, Policy(), materialised=True)
    index = {row["sha256"]: row for row in estimates}
    counts, topology = _descriptions(pairs, as_of)
    return sealed({
        "kind": SNAPSHOT, "implementation": implementation, "input": frozen, "cutoff": cutoff, "until": until,
        "calibration_input_sha256": data["sha256"], "report_sha256": readiness["profile_report_sha256"],
        "policy_sha256": digest(report["policy"]), "readiness": readiness, "assignments": assignments,
        "estimates": index, "counts": counts, "quality": collection.quality_pairs(pairs, as_of),
        "strict_exact_model": {"status": "unavailable", "reason": "provider_exact_identity_not_in_sealed_contract"},
        "topology": {"status": "insufficient_evidence", "observations": topology,
                     "reason": "requires_independently_reviewed_matched_topology_cohorts"},
        "live_eligible": False,
    }), data


def _validated(document, expected):
    require(is_hash(expected) and document["sha256"] == expected, "selected snapshot digest mismatch")
    verify(document)
    require(document["kind"] == SNAPSHOT, "unsupported snapshot format")
    rebuilt, data = _build(document["input"], implementation=document["implementation"],
                       cutoff=document["cutoff"], until=document["until"])
    require(rebuilt["sha256"] == expected, "snapshot estimates, bindings or index differ from sealed evidence")
    return document, data


def load(path, expected):
    document, _ = _validated(read(path), expected)
    return document


def review_binding(document, comparison, verdict):
    require(verdict in ("approve", "reject"), "invalid performance review verdict")
    require(any(c["comparison_sha256"] == comparison
                for c in document["readiness"]["profile_report"]["comparisons"]),
            "review requires a comparison in the selected snapshot")
    return sealed({"kind": REVIEW, "snapshot": document["sha256"], "report": document["report_sha256"],
                   "policy": document["policy_sha256"], "comparison": comparison, "verdict": verdict})


class MaterialisedLookup(EvidenceLookup):
    """Validate and index once. Look up only the explicitly reviewed comparison."""

    def __init__(self, path, expected, bindings, *, review=None, trusted_review=None):
        doc, self._data = _validated(read(path), expected)
        self.reference = doc["sha256"]
        result = doc["readiness"]["profile_report"]
        self._projection = _ReviewedArtifact(self._data, result, doc["report_sha256"], bindings)
        self._status = "review_required"
        self._comparison = None
        if review is not None or trusted_review is not None:
            require(is_hash(trusted_review) and isinstance(review, dict) and review.get("sha256") == trusted_review,
                    "review requires an independently trusted digest")
            verify(review)
            binding = review_binding(doc, review["comparison"], review["verdict"])
            require(binding["sha256"] == trusted_review, "review binding mismatch")
            self._comparison = review["comparison"]
            self._status = "reviewed" if review["verdict"] == "approve" else "rejected"
        self._as_of = doc["input"]["as_of"]

    def snapshot(self):
        return CalibrationSnapshot(deepcopy(self._data), self._projection.review["cutoff"], self._projection.until)

    def lookup(self, record, task, baseline):
        def result(status, reasons=()):
            return HistoricalProjection(status, reference=self.reference, identity=SNAPSHOT, gate_reasons=reasons)

        if not self._projection.comparisons:
            return result("missing_evidence", ("no_controlled_comparisons",))
        if self._status != "reviewed":
            return result(self._status)
        context = record["context"]
        if context.get("context_changes") or record.get("context_changes"):
            return result("incompatible_invocation_context")
        if len(baseline.ordered) != 2:
            return result("incompatible_candidate_scope")
        at = context.get("evaluated_at")
        if not number(at) or at < self._as_of:
            return result("unavailable_at_decision_time")
        if self._projection.until is None:
            comparison = self._projection.comparisons[self._comparison]
            return result("insufficient_comparable_evidence", (*comparison["reasons"], "holdout_not_closed"))
        hit = self._projection.lookup(record, task, baseline)
        if (hit.review and "comparison" in hit.review
                and hit.review["comparison"]["comparison_sha256"] != self._comparison):
            return result("incompatible_review_scope")
        return HistoricalProjection(hit.status, hit.evidence, self.reference, SNAPSHOT,
                                    hit.gate_reasons, deepcopy(hit.review))
