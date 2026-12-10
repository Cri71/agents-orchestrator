import hashlib
import json

import pytest

from orch.routing_lifecycle import report


def sha(data):
    return hashlib.sha256(data).hexdigest()


def test_verification_only_preserves_confirmed_start_and_zero_measurement(tmp_path):
    audit = {
        "id": "audit-1", "source_sha256": "a" * 64, "process_started": True,
        "outcome": "unverified", "exit_status": 1,
        "requested_profile": {"backend": "worker", "model": "example", "effort": "low"},
        "provider_served": None, "input_tokens": 0, "cached_input_tokens": 0,
        "output_tokens": 0, "wall_ms": 0, "api_equivalent_usd": 0,
        "planning_reservation_usd": 0,
    }
    encoded = json.dumps(audit, sort_keys=True, separators=(",", ":")).encode()
    (tmp_path / "audit.json").write_bytes(encoded)
    manifest = {"version": 1, "episode_id": "verification-only", "verifications": [
        {"path": "audit.json", "sha256": sha(encoded)}]}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))

    result = report(tmp_path / "manifest.json")

    assert result["deliveries"] == []
    assert result["verifications"][0]["output_tokens"] == 0
    assert result["resources"]["verification_confirmed_launches"] == 1
    assert result["quality"]["accepted_delivery_artifact"] is None


def test_manifest_rejects_duplicate_keys_and_nonfinite_numbers(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text('{"version":1,"version":1,"episode_id":"x"}')
    with pytest.raises(ValueError):
        report(path)
    path.write_text('{"version":1,"episode_id":"x","deliveries":[],"verifications":[],"milestones":[],"reviewer_assessments":[],"unused":NaN}')
    with pytest.raises(ValueError):
        report(path)


def test_verification_bytes_are_digest_bound(tmp_path):
    data = {"version": 1, "episode_id": "x", "verifications": [
        {"path": "audit.json", "sha256": "0" * 64}]}
    (tmp_path / "audit.json").write_text("{}")
    (tmp_path / "manifest.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="digest"):
        report(tmp_path / "manifest.json")


def _audit(profile="codex:gpt-6-luna:high", started=True, exit_status=2, *, audit_id="audit"):
    return {
        "id": audit_id, "source_sha256": ("a" if audit_id == "audit" else "b") * 64,
        "process_started": started, "outcome": "failed", "exit_status": exit_status,
        "requested_profile": profile, "provider_served": None, "input_tokens": 1,
        "cached_input_tokens": 0, "output_tokens": 0, "wall_ms": 4,
        "api_equivalent_usd": "0.002", "planning_reservation_usd": "0.01",
    }


def _write_record(tmp_path, name, value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    (tmp_path / name).write_bytes(encoded)
    return {"path": name, "sha256": sha(encoded)}


def test_verification_profile_launch_and_duplicate_id_are_counted_by_lifecycle(tmp_path):
    audit = _audit()
    ref = _write_record(tmp_path, "audit.json", audit)
    manifest = {"version": 1, "episode_id": "verification", "verifications": [ref]}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    result = report(tmp_path / "manifest.json")
    assert result["verifications"][0]["requested_profile"] == "codex:gpt-6-luna:high"
    assert result["resources"]["confirmed_launches"] == 1
    assert result["resources"]["launches_by_role"] == {"verification": 1}
    assert result["resources"]["verification_api_equivalent_usd"] == "0.002"

    audit["process_started"] = False
    ref = _write_record(tmp_path, "audit.json", audit)
    (tmp_path / "manifest.json").write_text(json.dumps({"version": 1, "episode_id": "v", "verifications": [ref]}))
    assert report(tmp_path / "manifest.json")["resources"]["confirmed_launches"] == 0

    audit["process_started"] = True
    audit["id"] = "audit"
    first = _write_record(tmp_path, "audit.json", audit)
    moved_bytes = json.dumps(audit, sort_keys=True, indent=2).encode()
    (tmp_path / "audit-copy.json").write_bytes(moved_bytes)
    second = {"path": "audit-copy.json", "sha256": sha(moved_bytes)}
    (tmp_path / "manifest.json").write_text(json.dumps({"version": 1, "episode_id": "v", "verifications": [first, second]}))
    with pytest.raises(ValueError, match="duplicate"):
        report(tmp_path / "manifest.json")

    audit["id"] = "second-id"
    audit["source_sha256"] = "a" * 64
    first = _write_record(tmp_path, "source-a.json", {**audit, "id": "first-id"})
    second = _write_record(tmp_path, "source-b.json", audit)
    (tmp_path / "manifest.json").write_text(json.dumps({"version": 1, "episode_id": "v", "verifications": [first, second]}))
    with pytest.raises(ValueError, match="duplicate"):
        report(tmp_path / "manifest.json")


def test_milestone_identity_uses_explicit_artifacts_and_detects_contradictions(tmp_path):
    from orch.routing_lifecycle import _milestones

    facts = {"findings_source_sha256": "f" * 64, "correction_revision": "a" * 40,
             "publication": "https://example.invalid/pull/8", "merge_revision": "b" * 40,
             "deployment_record_sha256": "d" * 64}
    ref = _write_record(tmp_path, "milestones.json", facts)
    entries = [{"kind": "external_review", "artifact": facts["findings_source_sha256"], "record": ref},
               {"kind": "external_correction", "artifact": facts["correction_revision"], "record": ref},
               {"kind": "publication", "artifact": facts["publication"], "record": ref},
               {"kind": "merge", "artifact": facts["merge_revision"], "record": ref},
               {"kind": "deployment", "artifact": facts["merge_revision"], "record": ref}]
    result = _milestones(tmp_path, entries)
    assert [x["artifact"] for x in result] == [x["artifact"] for x in entries]
    assert result[-1]["explicitly_scoped"] is False  # shared record cannot uniquely attribute cost
    bad = [{**entries[1], "artifact": "d" * 40}]
    with pytest.raises(ValueError, match="contradictory"):
        _milestones(tmp_path, bad)
    no_deployment_revision = _write_record(tmp_path, "no-deployment.json", {"deployment_record_sha256": "d" * 64})
    with pytest.raises(ValueError, match="deployment"):
        _milestones(tmp_path, [{"kind": "deployment", "artifact": "b" * 40, "record": no_deployment_revision}])
    orchard_claim = _write_record(tmp_path, "orch-claim.json", {"correction_revision": "a" * 40, "author_claim": "orch"})
    with pytest.raises(ValueError, match="attributed to Orch"):
        _milestones(tmp_path, [{"kind": "external_correction", "artifact": "a" * 40, "record": orchard_claim}])


def test_usage_totals_include_verification_and_separate_run_wall_from_invocation_wall(tmp_path, monkeypatch):
    import orch.routing_lifecycle as lifecycle

    audit_ref = _write_record(tmp_path, "audit.json", _audit())
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"version": 1, "episode_id": "overlap", "deliveries": [{"placeholder": True}],
                                        "verifications": [audit_ref]}))
    delivery = {"execution_uid": "uid", "kind": "original", "artifact_sha256": "c" * 64,
                "observation_id": "obs", "observation_sha256": "d" * 64, "label_sha256": None,
                "independent_acceptance": {"functional": None, "integrity": None},
                "artifact_linkage": "operator_linked_unverified", "label_verdict": None, "wall_ms": None,
                "attempts": [{"attempt_id": 1, "role": "worker", "process_started": True,
                              "api_equivalent_usd": 0.010, "wall_ms": 1000, "timing": "measured",
                              "input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1},
                             {"attempt_id": 2, "role": "worker", "process_started": True,
                              "api_equivalent_usd": 0, "wall_ms": 2000, "timing": "measured",
                              "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}],
                "_run_wall_ms": 2500}
    monkeypatch.setattr(lifecycle, "_link_delivery", lambda *_: delivery)
    result = lifecycle.report(manifest_path)
    resources = result["resources"]
    assert resources["measured_api_equivalent_usd"] == "0.012"
    assert resources["verification_api_equivalent_usd"] == "0.002"
    assert resources["launches_by_role"] == {"verification": 1, "worker": 2}
    assert resources["development_invocation_wall_ms"] == 3000
    assert resources["development_run_wall_ms"] == 2500
    assert resources["episode_elapsed_ms"] is None


def test_matched_reservation_requires_selected_admitted_confirmed_attempt():
    from orch.routing_lifecycle import _matched_reservation

    profile = {"backend": "codex", "model": "m", "effort": "high"}
    attempt = {"attempt_id": 9, "process_started": True, "routing_decision_id": 5, "requested": profile}
    decision = {"id": 5, "selection": {"profile": {"backend": "codex", "model": "m", "effort": "high"}},
                "actual": {"attempt_id": 9},
                "candidates": [{"profile": {"backend": "codex", "model": "m", "effort": "high"},
                                "eligibility": "eligible",
                                "budget_admission": {"status": "admitted", "candidate_reservation_usd": "0.149"}}]}
    reservation = _matched_reservation(decision, attempt)
    assert reservation == "0.149"
    measured = "0.17796825"
    assert format(max(__import__("decimal").Decimal(0), __import__("decimal").Decimal(measured) - __import__("decimal").Decimal(reservation)), "f") == "0.02896825"
    assert _matched_reservation({**decision, "actual": {"attempt_id": 8, "process_started": True}}, attempt) is None
    assert _matched_reservation({**decision, "actual": {"attempt_id": 9, "process_started": False}}, attempt) is None
    assert _matched_reservation({**decision, "selection": {"profile": {**profile, "model": "other"}}}, attempt) is None
    assert _matched_reservation({**decision, "candidates": decision["candidates"] * 2}, attempt) is None
    for started in (False, None):
        assert _matched_reservation(decision, {**attempt, "process_started": started}) is None
    for eligibility in ("ineligible", None):
        candidate = {**decision["candidates"][0], "eligibility": eligibility}
        assert _matched_reservation({**decision, "candidates": [candidate]}, attempt) is None
    assert _matched_reservation({**decision, "candidates": [{**decision["candidates"][0], "budget_admission": {"status": "denied", "candidate_reservation_usd": "0.149"}}]}, attempt) is None


def test_independent_acceptance_keeps_functional_and_integrity_separate():
    from orch.routing_lifecycle import _acceptance_result

    assert _acceptance_result({"verdict": "integrity_failure"}) == {"functional": None, "integrity": "fail"}
    assert _acceptance_result({"verdict": "functional_failure"}) == {"functional": "fail", "integrity": None}
    assert _acceptance_result({"verdict": "functional_pass", "integrity": True}) == {"functional": "pass", "integrity": "pass"}


def test_reviewer_duplicate_annotations_and_nonfinite_numbers_rejected(tmp_path):
    from orch.routing_lifecycle import _review

    row = {"execution_uid": "u", "defect_id": "d", "status": "unconfirmed"}
    ref = _write_record(tmp_path, "review.json", row)
    annotation = {**row, "record": ref}
    with pytest.raises(ValueError, match="duplicate"):
        _review(tmp_path, [annotation, annotation], [])

    path = tmp_path / "manifest.json"
    path.write_text('{"version":1,"episode_id":"huge","verifications":[],"unused":1e400}')
    with pytest.raises(ValueError):
        report(path)
    path.write_text('{"version":1,"episode_id":"nan","verifications":[],"unused":NaN}')
    with pytest.raises(ValueError):
        report(path)


def test_reviewer_conflicting_status_and_unknown_denominators(tmp_path):
    from orch.routing_lifecycle import _review

    first = {"execution_uid": "u", "defect_id": "d", "status": "unconfirmed"}
    second = {**first, "status": "out_of_scope"}
    a = {**first, "record": _write_record(tmp_path, "a.json", first)}
    b = {**second, "record": _write_record(tmp_path, "b.json", second)}
    with pytest.raises(ValueError, match="conflicting"):
        _review(tmp_path, [a, b], [])
    result = _review(tmp_path, [a], [])
    assert result["coverage"]["denominator"] is None
    assert result["precision"] is result["recall"] is result["accuracy"] is None


def test_public_cli_json_for_original_repair_verification_and_milestones(tmp_path, monkeypatch, capsys):
    import orch.routing_lifecycle as lifecycle
    from orch.cli import main

    audit_ref = _write_record(tmp_path, "verify.json", _audit(audit_id="verification"))
    correction = {"correction_revision": "a" * 40}
    correction_ref = _write_record(tmp_path, "correction.json", correction)
    milestone = {"kind": "external_correction", "artifact": "a" * 40, "record": correction_ref}
    manifest = {"version": 1, "episode_id": "representative", "deliveries": [
        {"fixture": "original"}, {"fixture": "repair"}], "verifications": [audit_ref], "milestones": [milestone]}
    manifest_path = tmp_path / "episode.json"
    manifest_path.write_text(json.dumps(manifest))

    def linked(_base, item):
        repair = item["fixture"] == "repair"
        return {"execution_uid": item["fixture"], "kind": "repair" if repair else "original",
                "artifact_sha256": ("b" if repair else "a") * 64, "observation_id": item["fixture"],
                "observation_sha256": ("c" if repair else "d") * 64, "label_sha256": None,
                "independent_acceptance": {"functional": None, "integrity": None},
                "artifact_linkage": "operator_linked_unverified", "label_verdict": None, "wall_ms": None,
                "attempts": [{"attempt_id": 1 if repair else 2, "role": "worker", "process_started": True,
                              "api_equivalent_usd": "0.01", "wall_ms": 10, "timing": "measured",
                              "input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1}],
                "_run_wall_ms": 12}
    monkeypatch.setattr(lifecycle, "_link_delivery", linked)
    assert main(["routing", "lifecycle", "--manifest", str(manifest_path), "--json"]) == 0
    output = capsys.readouterr().out
    data = json.loads(output, parse_constant=lambda _: pytest.fail("nonfinite JSON output"))
    assert data["episode_id"] == "representative"
    assert [d["kind"] for d in data["deliveries"]] == ["original", "repair"]
    assert data["milestones"][0]["artifact"] == "a" * 40
    assert data["resources"]["confirmed_launches"] == 3
    assert data["resources"]["measured_api_equivalent_usd"] == "0.022"


def test_confirmed_reviewer_claim_needs_matching_independent_evidence(tmp_path):
    from orch.routing_lifecycle import _review

    evidence = {"execution_uid": "u", "defect_id": "d", "status": "confirmed_detected",
                "provenance": "independent_attestation"}
    evidence_ref = _write_record(tmp_path, "independent.json", evidence)
    row = {"execution_uid": "u", "defect_id": "d", "status": "confirmed_detected",
           "independent_evidence": evidence_ref}
    record_ref = _write_record(tmp_path, "review.json", row)
    annotation = {"execution_uid": "u", "defect_id": "d", "status": "confirmed_detected", "record": record_ref}
    delivery = {"execution_uid": "u"}
    assert _review(tmp_path, [annotation], [delivery])["counts"]["confirmed_detected"] == 1
    wrong = {**evidence, "status": "confirmed_missed"}
    wrong_ref = _write_record(tmp_path, "wrong.json", wrong)
    wrong_row = {**row, "independent_evidence": wrong_ref}
    wrong_record = _write_record(tmp_path, "wrong-review.json", wrong_row)
    with pytest.raises(ValueError, match="independently bind"):
        _review(tmp_path, [{**annotation, "record": wrong_record}], [delivery])


def test_run_wall_uses_store_run_boundaries_and_leaves_episode_elapsed_unknown():
    from orch.routing_lifecycle import _run_wall_ms

    assert _run_wall_ms({"created_at": 10.0, "finished_at": 12.5}) == 2500
    assert _run_wall_ms({"created_at": 10.0, "finished_at": None}) is None


def _sealed_delivery(directory, evidence_path, *, repair, started=True, status="ok", eligibility="eligible"):
    from contextlib import closing

    from orch import evidence_collection, evidence_db
    from orch.evidence_archive import Archive
    from orch.store import Store

    directory.mkdir()
    execution_path = directory / "execution.db"
    with Archive(directory / "archive", initialize="observational") as archive, closing(Store(execution_path)) as store:
        marker = evidence_collection.marker(archive)
        run = store.create_run("fixture", ".", {"_evidence_collection": marker, "codex_auth": "subscription"},
                               created_at=10)
        task = store.create_task(run, "t1", "fixture", "fixture", [], None)
        profile = {"backend": "codex", "model": "fixture-model", "effort": "high"}
        decision = {"recommendation": profile, "selection": {"profile": profile},
                    "candidates": [{"profile": profile, "eligibility": eligibility,
                                    "budget_admission": {"status": "admitted", "candidate_reservation_usd": "0.15"}}]}
        attempt = store.start_attempt(run, task, "worker", "agent-1", **profile,
                                      decision_json=json.dumps(decision), started_at=10)
        requested = {"model": profile["model"], "effort": profile["effort"]}
        facts = {"_execution_facts": {
            "version": 1, "process": {"started": started, "status": status},
            "context": {"cli_version_probe": "1.2.3"},
            "codex_request": {"authentication": "subscription", "status": "ok",
                              "evidence_level": "request_verified", "requested": requested,
                              "locally_confirmed": requested, "api_equivalent_usd": 0.25},
            "usage": ({"status": "complete", "input_tokens": 12, "cache_read_tokens": 0, "output_tokens": 4}
                      if status == "ok" else {"status": "missing"}),
        }}
        store.finish_attempt(attempt, status=status, finished_at=12, wall_ms=2000, result_json=json.dumps(facts))
        store.update_run(run, status="done", finished_at=13)
        doc = evidence_collection.project_run(store, run, marker["source"], marker["mode"], 13)
        artifact = ("b" if repair else "a") * 64
        label = evidence_collection.label_document(doc, {
            "verdict": "functional_pass" if repair else "functional_failure",
            "artifact": artifact, "protocol": "c" * 64, "evidence": "d" * 64, "observed_at": 14,
            "available_at": 14, "functional_tests": True, "integrity": True if repair else None,
        })
    imported = evidence_db.import_records(evidence_path, directory, lambda: [(doc, "e" * 64), (label, "e" * 64)])
    assert imported["status"] == "committed", imported
    return {"kind": "repair" if repair else "original", "execution_db": str(execution_path),
            "evidence_db": str(evidence_path), "run_id": run, "execution_uid": marker["uid"],
            "observation_id": doc["id"], "observation_sha256": doc["sha256"],
            "label_sha256": label["sha256"], "artifact_sha256": artifact}


def _lifecycle_cli(tmp_path, manifest):
    import subprocess
    import sys

    path = tmp_path / "episode.json"
    path.write_text(json.dumps(manifest))
    return subprocess.run([sys.executable, "-B", "-m", "orch.cli", "routing", "lifecycle",
                           "--manifest", str(path), "--json"], cwd=tmp_path, check=False,
                          stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=20)


def test_installed_cli_reconciles_sealed_multidelivery_episode(tmp_path):
    from orch.store import Store

    evidence = tmp_path / "evidence.db"
    Store(evidence).close()
    first = _sealed_delivery(tmp_path / "original", evidence, repair=False)
    repair = _sealed_delivery(tmp_path / "repair", evidence, repair=True, status="cancelled")
    revision = "a1" * 20
    correction = _write_record(tmp_path, "correction.json", {"correction_revision": revision})
    verification = _write_record(tmp_path, "verify.json", _audit())
    finding = {"execution_uid": first["execution_uid"], "defect_id": "d1", "status": "unconfirmed"}
    annotation = {**finding, "record": _write_record(tmp_path, "finding.json", finding)}
    manifest = {"version": 1, "episode_id": "sealed-episode", "deliveries": [first, repair],
                "verifications": [verification],
                "milestones": [{"kind": "external_correction", "artifact": revision, "record": correction}],
                "reviewer_assessments": [annotation]}
    before = {p: sha(p.read_bytes()) for p in tmp_path.rglob("*.db")}
    result = _lifecycle_cli(tmp_path, manifest)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    original, repaired = data["deliveries"]
    assert original["independent_acceptance"] == {"functional": "fail", "integrity": None}
    assert repaired["independent_acceptance"] == {"functional": "pass", "integrity": "pass"}
    a, = original["attempts"]
    b, = repaired["attempts"]
    assert a["planning_reservation_usd"] == "0.15"
    assert a["api_equivalent_usd"] == "0.25" and a["reservation_overrun_usd"] == "0.10"
    assert b["planning_reservation_usd"] == "0.15"
    assert b["api_equivalent_usd"] is None and b["reservation_overrun_usd"] is None
    assert data["quality"]["accepted_delivery_artifact"] == repair["artifact_sha256"]
    assert data["quality"]["final_artifact"] is None
    assert data["milestones"][0]["artifact"] == revision
    assert data["resources"]["launches_by_role"] == {"verification": 1, "worker": 2}
    assert data["resources"]["measured_api_equivalent_usd"] == "0.252"
    assert data["resources"]["development_run_wall_ms"] == 6000
    assert data["resources"]["episode_elapsed_ms"] is None
    assert data["resources"]["complete_episode_cost"] is False
    assert data["reviewer"]["counts"]["unconfirmed"] == 1
    assert _lifecycle_cli(tmp_path, {**manifest, "reviewer_assessments": [annotation, annotation]}).returncode == 2
    assert _lifecycle_cli(tmp_path, {**manifest, "deliveries": [first, repair, repair]}).returncode == 2
    other_artifact = "f" * 64
    conflict = _write_record(tmp_path, "evaluation.json",
                             {"execution_uid": first["execution_uid"], "artifact_sha256": other_artifact})
    wrong_evaluation = {"kind": "independent_evaluation", "artifact": other_artifact, "record": conflict}
    assert _lifecycle_cli(tmp_path, {**manifest, "milestones": [wrong_evaluation]}).returncode == 2
    assert {p: sha(p.read_bytes()) for p in tmp_path.rglob("*.db")} == before


@pytest.mark.parametrize("conflict", [{"kind": "merge"}, {"artifact_sha256": "b" * 64},
                                      {"execution_uid": "c" * 64}, {"audit_sha256": "f" * 64}])
def test_installed_cli_rejects_contradictory_milestone_claims(tmp_path, conflict):
    revision = "a" * 40
    ref = _write_record(tmp_path, "correction.json", {"correction_revision": revision, **conflict})
    result = _lifecycle_cli(tmp_path, {"version": 1, "episode_id": "conflict", "milestones": [
        {"kind": "external_correction", "artifact": revision, "record": ref}]})
    assert result.returncode == 2
    assert "Traceback" not in result.stderr


def test_installed_cli_rejects_oversized_digest_bound_record(tmp_path):
    record = tmp_path / "audit.json"
    with record.open("wb") as stream:
        stream.write(json.dumps(_audit()).encode())
        for _ in range(33):
            stream.write(b" " * (1024 * 1024))
    ref = {"path": record.name, "sha256": sha(record.read_bytes())}
    result = _lifecycle_cli(tmp_path, {"version": 1, "episode_id": "oversized", "verifications": [ref]})
    assert result.returncode == 2
    assert "too large" in result.stderr or "oversize" in result.stderr


def test_numeric_currency_keeps_input_decimal_precision(tmp_path):
    raw = json.dumps(_audit()).replace('"0.002"', "0.00200000000000000001")
    (tmp_path / "audit.json").write_text(raw)
    ref = {"path": "audit.json", "sha256": sha(raw.encode())}
    r = _lifecycle_cli(tmp_path, {"version": 1, "episode_id": "exact", "verifications": [ref]})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["resources"]["measured_api_equivalent_usd"] == "0.00200000000000000001"


def test_verified_record_is_not_reopened_to_parse(tmp_path, monkeypatch):
    from pathlib import Path

    from orch.routing_lifecycle import _record

    ref = _write_record(tmp_path, "audit.json", {"id": "a1"})
    read_text = Path.read_text

    def reject_second_open(path, *args, **kwargs):
        if path == tmp_path / "audit.json":
            pytest.fail("verified record reopened for parsing")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reject_second_open)
    assert _record(tmp_path, ref, "audit") == {"id": "a1"}


def test_zero_with_large_exponent_has_bounded_representation(tmp_path):
    raw = json.dumps(_audit()).replace('"0.002"', "0e-10000")
    (tmp_path / "audit.json").write_text(raw)
    ref = {"path": "audit.json", "sha256": sha(raw.encode())}
    r = _lifecycle_cli(tmp_path, {"version": 1, "episode_id": "zero", "verifications": [ref]})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["resources"]["measured_api_equivalent_usd"] == "0"


@pytest.mark.parametrize(("measurements", "alias_path", "cost", "wall"), [
    ({"api_equivalent_usd": "0.5", "wall_ms": 100}, True, "0.5", 100),
    ({"api_equivalent_usd": 0, "wall_ms": 0}, False, "0", 0),
    ({}, True, None, None),
])
def test_shared_milestone_record_cannot_double_count_cost(tmp_path, measurements, alias_path, cost, wall):
    digest = "a" * 64
    record = {"artifact_sha256": digest, **measurements}
    ref = _write_record(tmp_path, "shared.json", record)
    alias = _write_record(tmp_path, "shared-copy.json", record) if alias_path else ref
    manifest = {"version": 1, "episode_id": "shared-milestones", "milestones": [
        {"kind": "independent_evaluation", "artifact": digest, "record": ref},
        {"kind": "external_review", "artifact": digest, "record": alias}]}

    result = _lifecycle_cli(tmp_path, manifest)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert [m["identity_confirmed"] for m in data["milestones"]] == [True, True]
    assert [m["api_equivalent_usd"] for m in data["milestones"]] == [None, None]
    assert [m["wall_ms"] for m in data["milestones"]] == [None, None]
    assert data["resources"]["external_cost_coverage"]["measured"] == 0
    assert data["resources"]["measured_api_equivalent_usd"] is None
    assert data["resources"]["complete_episode_cost"] is False
    assert data["resources"]["episode_elapsed_ms"] is None

    del manifest["milestones"][1]
    result = _lifecycle_cli(tmp_path, manifest)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["milestones"][0]["api_equivalent_usd"] == cost
    assert data["milestones"][0]["wall_ms"] == wall
    assert data["milestones"][0]["explicitly_scoped"] is True
    assert data["resources"]["measured_api_equivalent_usd"] == cost


def test_distinct_milestone_records_keep_equal_measurements(tmp_path):
    digest = "b" * 64
    kinds = ("independent_evaluation", "external_review")
    milestones = []
    for kind in kinds:
        ref = _write_record(tmp_path, f"{kind}.json", {
            "kind": kind, "artifact_sha256": digest, "api_equivalent_usd": "0.5", "wall_ms": 100})
        milestones.append({"kind": kind, "artifact": digest, "record": ref})
    manifest = {"version": 1, "episode_id": "distinct-milestones", "milestones": milestones}

    result = _lifecycle_cli(tmp_path, manifest)

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert {m["record_sha256"] for m in data["milestones"]} == {
        milestone["record"]["sha256"] for milestone in milestones}
    assert all(m["explicitly_scoped"] for m in data["milestones"])
    assert [(m["api_equivalent_usd"], m["wall_ms"]) for m in data["milestones"]] == [("0.5", 100)] * 2
    assert data["resources"]["measured_api_equivalent_usd"] == "1.0"
    assert data["resources"]["complete_episode_cost"] is False
    assert data["resources"]["episode_elapsed_ms"] is None

    (tmp_path / "external_review.json").write_text("{}")
    invalid = _lifecycle_cli(tmp_path, manifest)
    assert invalid.returncode == 2
    assert "digest mismatch" in invalid.stderr
