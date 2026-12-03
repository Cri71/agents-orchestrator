"""Call-free materialisation and offline lookup against disposable evidence."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy

import pytest
from test_cold_start import HIGH, LOW, fixture_decision
from test_evidence_collection import make_archive, registered
from test_requested_profile import invocation, observation

from orch import evidence_collection as collection
from orch import evidence_db, materialised
from orch.calibration import canonical, digest
from orch.cli import main
from orch.cold_start import task_features
from orch.cold_start_evidence import project
from orch.evidence_archive import Archive, sealed
from orch.requested_calibration import FRESHNESS_SECONDS
from orch.requested_evidence import artifact
from orch.router import replay_ranking
from orch.store import Store

IMPLEMENTATION = "1" * 40
CUTOFF, END = 2000, 3000


def document(row):
    doc = collection.controlled_document(row)
    result = {k: v for k, v in row["label"].items() if k != "observation"} if row["label"] else None
    return [doc, [collection.label_document(doc, result)] if result else []]


def freeze(*groups, as_of=END):
    return sealed({"kind": materialised.INPUT, "as_of": as_of,
                   "records": sorted(groups, key=lambda group: group[0]["id"])})


def generate(frozen, *, until=END):
    return materialised.generate(frozen, implementation=IMPLEMENTATION, cutoff=CUTOFF, until=until)


def synthetic_ready(n=24):
    registry, record = fixture_decision(candidates=(LOW, HIGH))
    rows = []
    for start in (1000, 2300):
        for index in range(n):
            family = f"{start}-{index}"
            for profile in (LOW, HIGH):
                row = observation(f"{family}-{profile.effort}", family=family, case=family,
                                  effort=profile.effort, start=start + index)
                row["scope"].update(registry=registry.content_hash, workspace="worktree", permission="edit-sandbox")
                request = {"model": profile.model, "effort": profile.effort}
                row["attempts"][0].update(requested=request, confirmed=request, wall_ms=50 + index)
                rows.append(row)
    record["context"].update(identity_policy="request_verified", authentication="subscription",
                             cli_versions={"codex": "0.172.0"}, topology="fanout", evaluated_at=END + 1)
    bindings = {key: rows[0]["scope"][key] for key in ("implementation", "protocol", "environment")}
    bindings["evaluator"] = rows[0]["evaluator"]
    return rows, bindings, record, registry


def comparison(doc):
    item, = doc["readiness"]["profile_report"]["comparisons"]
    return item


def lookup(adapter, record):
    return adapter.lookup(record, task_features(record["context"]), replay_ranking(record["candidates"], record["policy"]))


def test_database_freeze_empty_and_strict_cutoffs(tmp_path):
    db = tmp_path / "evidence.db"
    Store(db).close()
    doc = generate(materialised.prepare(db, END))
    assert doc["counts"] == {} and doc["estimates"] == {}
    row = observation()
    row["label"]["available_at"] = END
    portable = tmp_path / "portable.json"
    portable.write_bytes(canonical(artifact([row])))
    assert evidence_db.import_evidence(db, portable)["status"] == "committed"
    frozen = materialised.prepare(db, END)
    assert frozen["records"][0][1] == []
    assert materialised.prepare(db, row["available_at"])["records"] == []
    assert generate(frozen)["counts"]["controlled"]["independent_labels"] == 0
    assert generate(materialised.prepare(db, END + 1))["counts"]["controlled"]["independent_labels"] == 1

    with pytest.raises(ValueError, match="cutoff"):
        generate(materialised.prepare(db, END - 1))


def test_ready_reviewed_projection_is_bounded_and_fails_closed(tmp_path, monkeypatch):
    rows, bindings, record, registry = synthetic_ready()
    doc = generate(freeze(*(document(r) for r in rows)))
    assert comparison(doc)["ready_for_offline_projection"]
    assert doc["strict_exact_model"]["status"] == "unavailable"
    assert doc["topology"]["status"] == "insufficient_evidence"
    assert doc["live_eligible"] is False
    path = tmp_path / "snapshot.json"
    materialised.publish(path, doc)
    unreviewed = materialised.MaterialisedLookup(path, doc["sha256"], bindings)
    assert lookup(unreviewed, record).status == "review_required"
    baseline = replay_ranking(record["candidates"], record["policy"])
    features = task_features(record["context"])
    assert project(unreviewed, doc["report_sha256"], bindings, record, features, baseline).status == (
        "invalid_or_unreviewed_snapshot")
    ref = comparison(doc)["comparison_sha256"]
    review = materialised.review_binding(doc, ref, "approve")
    for incorrect in (None, "0" * 64):
        with pytest.raises(ValueError, match="trusted digest"):
            materialised.MaterialisedLookup(path, doc["sha256"], bindings, review=review, trusted_review=incorrect)
    other = sealed({**{k: v for k, v in review.items() if k != "sha256"}, "policy": "0" * 64})
    with pytest.raises(ValueError, match="review binding"):
        materialised.MaterialisedLookup(path, doc["sha256"], bindings, review=other, trusted_review=other["sha256"])

    adapter = materialised.MaterialisedLookup(path, doc["sha256"], bindings, review=review,
                                              trusted_review=review["sha256"])
    rejected = materialised.review_binding(doc, ref, "reject")
    denied = materialised.MaterialisedLookup(path, doc["sha256"], bindings, review=rejected,
                                             trusted_review=rejected["sha256"])
    assert lookup(denied, record).status == "rejected"
    assert lookup(adapter, {**record, "abstained": True}).status == "decision_abstained"
    alternate = materialised.generate(doc["input"], implementation="2" * 40, cutoff=CUTOFF, until=END)
    assert alternate["report_sha256"] == doc["report_sha256"]
    alternate_path = tmp_path / "alternate"
    materialised.publish(alternate_path, alternate)
    with pytest.raises(ValueError, match="review binding"):
        materialised.MaterialisedLookup(alternate_path, alternate["sha256"], bindings, review=review,
                                        trusted_review=review["sha256"])
    decision_path, registry_path, scope_path, review_path = (tmp_path / n for n in ("decision", "reg", "scope", "review"))
    registry_path.write_text(registry.payload)
    for output, data in ((decision_path, record), (scope_path, bindings), (review_path, review)):
        output.write_bytes(canonical(data))
    assert main(["models", "performance", "replay", str(path), "--sha256", doc["sha256"],
                 "--decision", str(decision_path), "--registry", str(registry_path), "--scope", str(scope_path),
                 "--review", str(review_path), "--trusted-review-sha256", review["sha256"]]) == 0

    def unexpected(*args, **kwargs):
        pytest.fail("lookup scanned or recalibrated historical evidence")

    monkeypatch.setattr(materialised, "read", unexpected)
    monkeypatch.setattr(materialised.calibration, "report", unexpected)
    for _ in range(20):
        hit = lookup(adapter, record)
        assert hit.status == "ready" and len(hit.evidence) == 2
    assert project(adapter, review["sha256"], bindings, record, features, baseline).status == "ready"
    for scope in (None, {**bindings, "environment": digest("changed environment")}):
        assert project(adapter, review["sha256"], scope, record, features, baseline).status == (
            "incompatible_runtime_bindings")
    assert project(adapter, doc["report_sha256"], bindings, record, features, baseline).status == (
        "invalid_or_unreviewed_snapshot")
    for changes, status in (
        ({"evaluated_at": END - 1}, "unavailable_at_decision_time"),
        ({"evaluated_at": FRESHNESS_SECONDS + 1500}, "stale_training"),
        ({"identity_policy": "provider_confirmed"}, "incompatible_identity_scope"),
        ({"cli_versions": {"codex": "moving"}}, "incompatible_candidate_scope"),
        ({"authentication": "api-key"}, "incompatible_comparison_scope"),
        ({"context_changes": ["invocation_configuration"]}, "incompatible_invocation_context"),
    ):
        assert lookup(adapter, {**record, "context": {**record["context"], **changes}}).status == status


def test_insufficient_review_leakage_and_overlap(tmp_path):
    rows, bindings, record, _ = synthetic_ready(2)
    rows = rows[:-1]
    rows[-1]["case"] = rows[0]["case"]
    rows[2]["attempts"][0].update(confirmed=None, cost_usd=None)
    doc = generate(freeze(*(document(r) for r in rows)))
    assert {a["assignment"] for a in doc["assignments"].values()} == {"training", "holdout", "excluded_holdout"}
    failed = comparison(doc)
    assert {"insufficient_holdout_families", "insufficient_training_families",
            "insufficient_matched_overlap", "success_interval_too_wide",
            "insufficient_latency_coverage_or_precision"} <= set(failed["reasons"])
    path = tmp_path / "snapshot"
    materialised.publish(path, doc)
    review = materialised.review_binding(doc, failed["comparison_sha256"], "approve")
    adapter = materialised.MaterialisedLookup(path, doc["sha256"], bindings, review=review,
                                              trusted_review=review["sha256"])
    result = lookup(adapter, record)
    assert result.status == "insufficient_comparable_evidence" and not result.evidence
    assert set(result.gate_reasons) == set(failed["reasons"])


@pytest.mark.parametrize("tamper", ["estimates", "readiness", "policy_sha256"])
def test_resealed_snapshot_forgery_and_wrong_selection(tmp_path, tamper):
    doc = generate(freeze(document(observation())))
    path = tmp_path / "snapshot"
    changed = {k: v for k, v in doc.items() if k != "sha256"}
    changed[tamper] = {}
    forged = sealed(changed)
    path.write_bytes(canonical(forged))
    with pytest.raises(ValueError, match="selected snapshot"):
        materialised.load(path, doc["sha256"])
    with pytest.raises(ValueError, match="differ from sealed evidence"):
        materialised.load(path, forged["sha256"])


def test_sealed_conflicts_and_temporal_violations():
    row = observation()
    doc, labels = document(row)
    result = {**labels[0]["result"], "verdict": "functional_failure"}
    contradictory = collection.label_document(doc, result)
    evaluations = sorted([*labels, contradictory], key=lambda label: label["sha256"])
    with pytest.raises(ValueError, match="conflicting acceptance"):
        generate(freeze([doc, evaluations]))
    for field in ("artifact", "protocol"):
        bad = deepcopy(labels[0])
        bad["result"][field] = digest("wrong")
        bad = sealed({k: v for k, v in bad.items() if k != "sha256"})
        with pytest.raises(ValueError, match="scope mismatch"):
            generate(freeze([doc, [bad]]))
    with pytest.raises(ValueError, match="duplicate"):
        generate(freeze([doc, labels], [doc, labels]))
    with pytest.raises(ValueError, match="future observation"):
        generate(freeze([doc, labels], as_of=doc["available_at"]))


def test_resource_coverage_preserves_failure_and_censoring():
    failed = observation("failed", verdict="functional_failure")
    failed.update(execution="task_failure")
    recovered = observation("recovered")
    recovered.update(retries=1, attempts=[{**invocation(), "status": "failed", "id": "first"}, invocation()])
    abstained = observation("abstained", verdict=None, effort="high")
    abstained.update(execution="admission_abstention", abstentions=1, attempts=[], timing="censored", wall_ms=None)
    doc = generate(freeze(*(document(r) for r in (failed, recovered, abstained))))
    assigned = {c["key"]["strategy"]: c for c in doc["estimates"].values()
                if c["key"]["group"] == "assigned_strategy"}
    assert assigned["A"]["cost_per_verified_success"]["estimate"] == "0.12"
    assert assigned["A"]["tokens_per_verified_success"]["estimate"] == "330"
    assert assigned["A"]["operational_success"]["positive"] == 1
    assert assigned["A"]["retries"]["positive"] == 1
    assert assigned["B"]["abstentions"]["positive"] == 1
    assert assigned["B"]["functional_success"]["missing"] == 1
    assert assigned["B"]["wall_ms"]["availability"] == "censored"
    assert assigned["B"]["cost_per_verified_success"]["availability"] == "unavailable"


def test_determinism_and_concurrent_interrupted_publication(tmp_path):
    first, second = document(observation()), document(observation("two"))
    doc = generate(freeze(first, second))
    assert generate(freeze(second, first)) == doc
    path = tmp_path / "estimate"
    script = """
import os
import sys
from pathlib import Path
from orch.materialised import publish
os.link = lambda *_, **__: os._exit(71)
publish(Path(sys.argv[1]), {"fixture": True})
"""
    assert subprocess.run([sys.executable, "-c", script, str(path)], check=False, env=dict(os.environ)).returncode == 71
    assert not path.exists()
    with ThreadPoolExecutor(4) as executor:
        list(executor.map(lambda _: materialised.publish(path, doc), range(8)))
    assert materialised.load(path, doc["sha256"]) == doc
    with pytest.raises(FileExistsError):
        materialised.publish(path, {"different": True})


def test_cli_never_creates_missing_store_and_writes_json(tmp_path, capsys):
    db = tmp_path / "evidence.db"
    frozen = tmp_path / "frozen"
    command = ["models", "performance"]
    prepare = [*command, "prepare", "--db", str(db), "--as-of", "1970-01-01T00:50:00Z", "--output", str(frozen)]
    assert main(prepare) == 2
    assert not db.exists() and not frozen.exists()
    capsys.readouterr()
    Store(db).close()
    assert main(prepare) == 0
    ref = json.loads(capsys.readouterr().out)["sha256"]
    assert main([*command, "generate", str(frozen), "--input-sha256", ref, "--implementation", IMPLEMENTATION,
                 "--cutoff", "1970-01-01T00:50:00Z", "--directory", str(tmp_path)]) == 0
    candidate = json.loads(capsys.readouterr().out)
    assert main([*command, "validate", candidate["snapshot"], "--sha256", candidate["sha256"]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "validated"


@pytest.mark.parametrize("mode", ["observational", "synthetic"])
def test_native_records_never_add_controlled_families(tmp_path, mode):
    as_of = time.time() + 100
    path = make_archive(tmp_path, mode)
    with Archive(path) as archive, closing(Store(tmp_path / "runs.db")) as store:
        run = registered(store, archive)
        _, id_ = collection.capture(store, run, archive)
        native = collection.observation(archive, id_)
    assert native["provenance"] == mode and native["requested"] is None
    frozen = freeze(document(observation()), [native, []], as_of=as_of)
    doc = generate(frozen)
    assert comparison(doc)["training_union"] == 1
    assert doc["counts"][mode]["observations"] == 1
    assert (native["id"] in doc["topology"]["observations"]) == (mode == "observational")
    assert all(c["key"]["provenance"] == "controlled" for c in doc["estimates"].values())


def test_manual_label_does_not_inflate_readiness():
    rows, _, _, _ = synthetic_ready()
    groups = [document(r) for r in rows]
    for doc, labels in groups:
        original, = labels
        labels[:] = [collection.label_document(doc, {**original["result"], "verdict": "manual_pass",
                                                      "functional_tests": False, "integrity": None})]
    doc = generate(freeze(*groups))
    assert comparison(doc)["matched_training"] == comparison(doc)["matched_holdout"] == 0
    assert doc["counts"]["controlled"]["manual_labels"] == 96


def test_file_aliases_cannot_select_or_replace_artifacts(tmp_path):
    directory = tmp_path / "objects"
    directory.mkdir()
    artifact_path = directory / "snapshot"
    materialised.publish(artifact_path, {"fixture": True})
    link = directory / "hardlink"
    link.hardlink_to(artifact_path)
    with pytest.raises(ValueError, match="invalid materialisation file"):
        materialised.read(artifact_path)
    with pytest.raises(FileExistsError):
        materialised.publish(link, {"fixture": True})
    link.unlink()
    link.symlink_to(artifact_path)
    with pytest.raises(OSError):
        materialised.read(link)
    with pytest.raises(FileExistsError):
        materialised.publish(link, {"fixture": True})
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    with pytest.raises(OSError):
        materialised.read(alias / artifact_path.name)
    with pytest.raises(OSError):
        materialised.publish(alias / "new", {"fixture": True})
    assert materialised.read(artifact_path) == {"fixture": True}


def test_interruption_after_link_recovers_on_retry(tmp_path):
    path = tmp_path / "snapshot"
    script = """
import os
import sys
from pathlib import Path
from orch.materialised import publish
link = os.link
def interrupt(*args, **kwargs):
    link(*args, **kwargs)
    os._exit(71)
os.link = interrupt
publish(Path(sys.argv[1]), {"fixture": True})
"""
    assert subprocess.run([sys.executable, "-c", script, str(path)], check=False).returncode == 71
    assert path.stat().st_nlink == 2
    materialised.publish(path, {"fixture": True})
    assert materialised.read(path) == {"fixture": True}
    assert path.stat().st_nlink == 1


def test_file_size_bound_and_unsupported_snapshot_version(tmp_path):
    doc = generate(freeze(document(observation())))
    unsupported = sealed({**{k: v for k, v in doc.items() if k != "sha256"},
                          "kind": "orch_performance_estimates_v100"})
    path = tmp_path / "snapshot"
    materialised.publish(path, unsupported)
    with pytest.raises(ValueError, match="invalid materialisation file"):
        materialised.read(path, limit=64)
    with pytest.raises(ValueError, match="unsupported snapshot format"):
        materialised.load(path, unsupported["sha256"])


def test_frozen_file_cannot_include_provisional_controlled_run():
    row = observation(verdict=None)
    row.update(finished_at=None, timing="unknown")
    with pytest.raises(ValueError, match="provisional"):
        generate(freeze(document(row)))


def test_zero_verified_deliveries_keeps_cost_and_efficiency_undefined():
    failed = observation(verdict="functional_failure")
    failed.update(execution="task_failure")
    doc = generate(freeze(document(failed)))
    estimate = next(c for c in doc["estimates"].values() if c["key"]["group"] == "assigned_strategy")
    ratio = estimate["cost_per_verified_success"]
    assert ratio["numerator_known_subtotal"] == "0.04"
    assert ratio["successes"] == 0 and ratio["estimate"] is None
    assert ratio["interval"] is None and ratio["availability"] == "undefined"


def timed_attempt(role, timing, *, id_="1"):
    attempt = {**invocation(), "id": id_, "role": role}
    if timing in ("censored", "never_started"):
        attempt.update(timing="censored", started=timing != "never_started",
                       process_status="timeout", invocation_status="failed",
                       confirmed=None, usage=None, cost_usd=None, accepted=False)
    elif timing == "unknown":
        attempt.update(timing="unknown", wall_ms=None)
    elif timing == "failed":
        attempt.update(status="failed", accepted=False)
    return attempt


@pytest.mark.parametrize(("runs", "availability", "measured", "censored"), [
    ([([("worker", "censored")], {})], "censored", 0, 1),
    ([([("planner", "censored")], {})], "unavailable", 0, 0),
    ([([("reviewer", "censored")], {})], "unavailable", 0, 0),
    ([([("planner", "censored"), ("worker", "censored"), ("reviewer", "censored")], {})], "censored", 0, 1),
    ([([("worker", "measured")], {}), ([("worker", "censored")], {})], "measured", 1, 1),
    ([([("worker", "measured")], {})], "measured", 1, 0),
    ([([("worker", "unknown")], {})], "unavailable", 0, 0),
    ([([], {"execution": "admission_abstention", "abstentions": 1})], "unavailable", 0, 0),
    ([([("worker", "failed")], {"execution": "task_failure"})], "measured", 1, 0),
    ([([("worker", "censored"), ("worker", "measured")], {"retries": 1})], "censored", 0, 1),
    ([([("worker", "measured"), ("worker", "unknown")], {})], "unavailable", 0, 0),
    ([([("worker", "never_started")], {})], "unavailable", 0, 0),
    ([([("planner", "censored"), ("worker", "measured"), ("reviewer", "censored")], {})], "measured", 1, 0),
], ids=[
    "worker-only", "planner-only", "reviewer-only", "mixed-roles", "mixed-cohort", "complete",
    "missing", "abstention", "timed-failure", "recovered-retry", "multiple-workers", "not-started",
    "worker-measured-other-roles-censored",
])
def test_worker_execution_censoring(runs, availability, measured, censored):
    rows = []
    for index, (attempts, fields) in enumerate(runs):
        row = observation(f"run-{index}")
        row.update(fields, attempts=[timed_attempt(role, timing, id_=str(i))
                                     for i, (role, timing) in enumerate(attempts)])
        rows.append(row)
    doc = generate(freeze(*(document(row) for row in rows)))
    assigned = next(c for c in doc["estimates"].values() if c["key"]["group"] == "assigned_strategy")
    worker = assigned["resources"]["worker_execution_ms"]
    assert worker["availability"] == availability
    assert worker.get("censored", 0) == censored
    assert worker["n"] == measured
    assert worker["missing"] == len(runs) - measured
    assert worker["coverage"] == measured / len(runs)
    assert worker["p50"]["estimate"] == (50 if measured else None)


@pytest.mark.parametrize(("censored_families", "status"), [
    (1, "ready"), (6, "insufficient_comparable_evidence"),
])
def test_worker_censoring_round_trip_and_projection(tmp_path, censored_families, status):
    rows, bindings, record, _ = synthetic_ready()
    for i in range(censored_families):
        # Retain verified profile attribution to exercise latency coverage specifically.
        rows[2 * i]["attempts"][0].update(timing="censored", wall_ms=None)
    doc = generate(freeze(*(document(row) for row in rows)))
    path = tmp_path / "snapshot.json"
    materialised.publish(path, doc)
    restored = materialised.load(path, doc["sha256"])
    assert restored == doc
    assigned = next(c for c in restored["estimates"].values()
                    if c["key"]["group"] == "assigned_strategy" and c["key"]["strategy"] == "A")
    worker = assigned["resources"]["worker_execution_ms"]
    assert worker["availability"] == "measured"
    assert worker["censored"] == censored_families
    assert worker["missing"] == censored_families
    item = comparison(restored)
    latency = item["metrics"][0]["worker_latency_ms"]
    assert item["matched_training"] == 24
    assert latency["coverage"] == (24 - censored_families) / 24
    assert latency["missing"] == censored_families
    review = materialised.review_binding(restored, item["comparison_sha256"], "approve")
    adapter = materialised.MaterialisedLookup(path, doc["sha256"], bindings, review=review,
                                              trusted_review=review["sha256"])
    projection = lookup(adapter, record)
    assert projection.status == status
    if status == "ready":
        assert dict(projection.evidence)[LOW].latency_ms[0].value == latency["p50"]["estimate"] > 0
    else:
        assert not projection.evidence
        assert "insufficient_latency_coverage_or_precision" in projection.gate_reasons
