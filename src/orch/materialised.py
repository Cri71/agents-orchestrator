"""Immutable offline performance estimates backed by sealed evidence."""

from __future__ import annotations

import fcntl
import json
import os
import stat
from collections import Counter
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path

from . import evidence_collection as collection
from . import evidence_db, evidence_scope, registry
from . import requested_calibration as calibration
from .calibration import Policy, canonical, digest
from .cold_start import HistoricalProjection, IndexedEvidenceLookup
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


@contextmanager
def _directory(path):
    """Pin the parent directory and reject aliases along the supplied path."""
    parent = Path(path).absolute().parent
    require(".." not in parent.parts, "materialisation requires a canonical path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(parent.anchor, flags)
    try:
        for part in parent.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_bytes(parent, name, limit):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and not before.st_mode & 0o022
                and before.st_nlink == 1 and 0 < before.st_size <= limit, "invalid materialisation file")
        data = stream.read(before.st_size + 1)
        after = os.fstat(stream.fileno())
    require(len(data) == before.st_size == after.st_size and after.st_nlink == 1
            and before.st_ctime_ns == after.st_ctime_ns, "materialisation file changed during read")
    return data


def read(path, *, limit=MAX_BYTES):
    with _directory(path) as parent:
        fcntl.flock(parent, fcntl.LOCK_SH)
        data = _read_bytes(parent, Path(path).name, limit)
    return json.loads(data, object_pairs_hook=registry._object, parse_constant=registry._constant)


def encode(document):
    payload = canonical(document) + b"\n"
    require(len(payload) <= MAX_BYTES, "materialisation file is too large")
    return payload


def publish(output, document):
    payload = encode(document)
    name = Path(output).name
    require(not name.startswith(".performance-"), "reserved materialisation output name")
    with _directory(output) as parent:
        info = os.fstat(parent)
        require(info.st_uid == os.getuid() and not info.st_mode & 0o022,
                "materialisation output directory must be operator-controlled")
        fcntl.flock(parent, fcntl.LOCK_EX)
        temporary = ".performance-" + digest(name)
        # A killed publisher may leave its stage, including a second link to the
        # committed file. The lock makes cleanup safe before this retry.
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(temporary, flags, 0o600, dir_fd=parent), "wb") as stream:
            try:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
                try:
                    os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                except FileExistsError as conflict:
                    try:
                        existing = _read_bytes(parent, name, len(payload))
                    except (OSError, ValueError) as exc:
                        raise conflict from exc
                    if existing != payload:
                        raise
            finally:
                os.unlink(temporary, dir_fd=parent)
        os.fsync(parent)


def prepare(database, as_of):
    require(number(as_of), "invalid evidence cutoff")
    with closing(connect_existing(database, read_only=True)) as conn, conn:
        conn.execute("BEGIN")
        records = [
            [doc, [label for label in labels if label["result"]["available_at"] < as_of]]
            for doc, labels in evidence_db.validated_records(conn, purpose="production") if doc["available_at"] < as_of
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
        require(evidence_scope.decision_input(doc, evaluations), "benchmark evidence cannot enter a performance input")
        require(not doc["checkpoint"] and (doc["record"] or doc["requested"])["finished_at"] is not None
                and doc["available_at"] < as_of and doc["id"] > last,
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
    return sealed(document)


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
    return {
        "kind": SNAPSHOT, "implementation": implementation, "input": frozen, "cutoff": cutoff, "until": until,
        "calibration_input_sha256": data["sha256"], "report_sha256": readiness["profile_report_sha256"],
        "policy_sha256": digest(report["policy"]), "readiness": readiness, "assignments": assignments,
        "estimates": index, "counts": counts, "quality": collection.quality_pairs(pairs, as_of),
        "strict_exact_model": {"status": "unavailable", "reason": "provider_exact_identity_not_in_sealed_contract"},
        "topology": {"status": "insufficient_evidence", "observations": topology,
                     "reason": "requires_independently_reviewed_matched_topology_cohorts"},
        "live_eligible": False,
    }, data


def _validated(document, expected):
    require(is_hash(expected) and document["sha256"] == expected, "selected snapshot digest mismatch")
    require(document["kind"] == SNAPSHOT, "unsupported snapshot format")
    verify(document)
    rebuilt, data = _build(document["input"], implementation=document["implementation"],
                       cutoff=document["cutoff"], until=document["until"])
    # The builder verified the original input and retains that exact object.
    # Compare the rest canonically so bools and numbers cannot compare equal by coercion.
    require(canonical({k: v for k, v in rebuilt.items() if k != "input"}) ==
            canonical({k: v for k, v in document.items() if k not in ("input", "sha256")}),
            "snapshot estimates, bindings or index differ from sealed evidence")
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


class MaterialisedLookup(IndexedEvidenceLookup):
    """Validate and index once. Look up only the explicitly reviewed comparison."""

    def __init__(self, path, expected, bindings, *, review=None, trusted_review=None, descriptive=False):
        review = deepcopy(review)
        doc, data = _validated(read(path), expected)
        self.reference = doc["sha256"]
        result = doc["readiness"]["profile_report"]
        self._projection = _ReviewedArtifact(data, result, doc["report_sha256"], bindings)
        self._review_digest = None
        self._status = "review_required"
        self._comparison = None
        if review is not None or trusted_review is not None:
            require(is_hash(trusted_review) and isinstance(review, dict) and review.get("sha256") == trusted_review,
                    "review requires an independently trusted digest")
            verify(review)
            binding = review_binding(doc, review["comparison"], review["verdict"])
            require(binding["sha256"] == trusted_review, "review binding mismatch")
            self._comparison = binding["comparison"]
            self._status = "reviewed" if binding["verdict"] == "approve" else "rejected"
            self._review_digest = trusted_review
            self._projection.comparisons = {self._comparison: self._projection.comparisons[self._comparison]}
            self._projection.expiration = {self._comparison: self._projection.expiration.get(self._comparison, 0)}
        self._as_of = doc["input"]["as_of"]

        self._metadata = {
            "snapshot_sha256": self.reference, "report_sha256": doc["report_sha256"],
            "statistical_policy_sha256": doc["policy_sha256"], "review_sha256": self._review_digest,
            "status": self._status, "evidence_cutoff": self._as_of, "training_cutoff": result["cutoff"],
            "holdout_end": result["holdout_end"], "comparison": self._comparison,
            "topology_performance": doc["topology"]["status"],
        }
        self._comparison_details = self._projection.comparisons.get(self._comparison)
        self._descriptive = []
        if descriptive and self._comparison_details:
            profiles = self._comparison_details["profiles"]
            for estimate in doc["estimates"].values():
                key = estimate["key"]
                if (key["provenance"] == "controlled" and key["group"] == "requested_profile"
                        and key["strategy"] in ("A", "B") and key["profile"] in profiles
                        and digest([key["scope"], key["task"], bindings["evaluator"]]) == self._comparison
                        and all(row["evaluator"] == bindings["evaluator"] for row in data["rows"]
                                if row["provenance"] == "controlled"
                                and row["scope"] == key["scope"] and row["task"] == key["task"])):
                    self._descriptive.append(estimate)

    def comparison_details(self):
        """Return detached telemetry, limited to the selected comparison."""
        details = self._comparison_details
        return deepcopy({
            **self._metadata, "matched": details,
            "expires_at": self._projection.expiration.get(self._comparison),
            "descriptive_profile_cohorts": self._descriptive,
        })

    @property
    def review_digest(self):
        return self._review_digest

    def lookup(self, record, task, baseline, *, bindings=None):
        def result(status, reasons=()):
            return HistoricalProjection(status, reference=self.reference, identity=SNAPSHOT, gate_reasons=reasons)

        if not self._projection.comparisons:
            return result("missing_evidence", ("no_controlled_comparisons",))
        if self._status != "reviewed":
            return result(self._status)
        if bindings is not None and bindings != {**self._projection.bindings, "evaluator": self._projection.evaluator}:
            return result("incompatible_runtime_bindings")
        if record.get("abstained"):
            return result("decision_abstained")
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
        return HistoricalProjection(hit.status, hit.evidence, self.reference, SNAPSHOT,
                                    hit.gate_reasons, deepcopy(hit.review))
