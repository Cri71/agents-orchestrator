import json
from contextlib import closing
from dataclasses import replace

import pytest
from test_adaptive_router import (
    CLI,
    END,
    A,
    append_benchmark,
    append_unlinked_decision,
    facts,
    observe,
    routing_config,
    routing_fixture_run,
    write_artifact,
)
from test_prospective_routing import freeze_trial, spec_for

from orch import prospective_capture
from orch.calibration import digest
from orch.cli import main
from orch.execution_facts import encode as encode_facts
from orch.prospective import save, validate_evaluation
from orch.router import ShadowRouter
from orch.store import Store


@pytest.fixture(scope="module")
def capture_package(tmp_path_factory):
    package = write_artifact(tmp_path_factory.mktemp("capture-calibration"))
    spec = spec_for(package, cases=4)
    spec["cases"][0]["family_sha256"] = digest(["synthetic", "prospective-0"])
    spec["dataset_sha256"] = digest(spec["cases"])
    return package, freeze_trial(package, spec)


def _assign(protocol, entries):
    return {"protocol_sha256": protocol["protocol_sha256"], "assignments": [
        {"family_sha256": family, "arm": arm, "run_id": run_id} for family, arm, run_id in entries]}


@pytest.fixture
def capture_snapshot(capture_package, tmp_path):
    package, protocol = capture_package
    snapshot, catalog, _, _, _ = package
    cfg = replace(routing_config(catalog), router="rules")
    archive = tmp_path / "sandbox-evidence.db"
    with closing(Store(archive)) as store:
        bench = store.create_bench(suite="synthetic", orch_commit="fixture-revision",
                                   created_at=END + 40, prompts_hash="fixture-rubric")
        router = ShadowRouter(snapshot, cfg)
        decision = observe(package, router=router)
        recorded = append_benchmark(store, snapshot, cfg, bench, END + 110, "prospective", 0, A, True,
                                    decision=decision)
        case = protocol["spec"]["cases"][0]
        with store.conn:
            store.conn.execute("UPDATE bench_results SET case_hash=? WHERE run_id=?",
                               (case["case_sha256"][:16], recorded))
        store.update_run(recorded, cli_versions=json.dumps({"claude": CLI}))

        abstained = routing_fixture_run(store, snapshot, cfg, END + 120)
        planner = store.start_attempt(abstained, None, "planner", "planner", "claude", A.model, A.effort,
                                      started_at=END + 121)
        store.finish_attempt(planner, status="ok", finished_at=END + 122, exit_code=0,
                             result_json=encode_facts(facts(model=A.model, cost=".25", cli_version=CLI)))
        append_unlinked_decision(store, abstained, None, router.unavailable({}), when=END + 123)

        interrupted = routing_fixture_run(store, snapshot, cfg, END + 140)
        store.update_run(interrupted, status="executing", finished_at=None)
        store.start_attempt(interrupted, None, "worker", "worker", "claude", A.model, A.effort,
                            started_at=END + 141)

        cancelled = routing_fixture_run(store, snapshot, cfg, END + 160)
        store.update_run(cancelled, status="cancelled")
        worker = store.start_attempt(cancelled, None, "worker", "worker", "claude", A.model, A.effort,
                                     started_at=END + 161)
        store.finish_attempt(worker, status="cancelled", finished_at=END + 164,
                             result_json=encode_facts(facts(model=A.model, status="timeout", effort=None,
                                                           cost=None, cli_version=CLI)))
        families = [case["family_sha256"] for case in protocol["spec"]["cases"]]
        manifest = _assign(protocol, [
            (families[0], "rules", recorded), (families[0], "adaptive", abstained),
            (families[1], "rules", interrupted), (families[1], "adaptive", cancelled),
            (families[2], "rules", 99999),
        ])
    return protocol, manifest, archive


def test_capture_preserves_failures_abstentions_and_unscheduled_evidence(capture_snapshot):
    from orch.prospective import open_archive

    protocol, manifest, archive = capture_snapshot
    with open_archive(archive) as store:
        artifact = prospective_capture.capture(store, protocol, manifest)
        assert artifact == prospective_capture.capture(store, protocol, manifest)
    assert artifact["coverage"] == {
        "unassigned": 3, "missing_run": 1, "recorded": 2, "interrupted": 1, "attemptless_abstention": 1,
    }
    cells = {cell["run_id"]: cell for cell in artifact["cells"] if cell["run_id"] is not None}
    recorded, abstained, interrupted, cancelled = [cells[row["run_id"]] for row in manifest["assignments"][:4]]
    assert recorded["routing_decisions"][0]["attempt_id"] == recorded["attempts"][0]["id"]
    assert recorded["recorded_verification"]["verified_success"] is True
    assert recorded["recorded_verification"]["events"]["bench"]
    assert recorded["recorded_verification"]["authentication"] == "unverified_database_claim"
    assert recorded["runtime"]["registry_snapshot_hash"] == protocol["spec"]["registry_sha256"]
    assert "case_binding_unverified" not in recorded["issues"]
    assert abstained["recorded_verification"]["verified_success"] is None
    assert abstained["routing_decisions"][0]["abstained"]
    assert abstained["routing_decisions"][0]["attempt_id"] is None
    assert abstained["run_cost"]["known_cost_subtotal"] == {"USD": "0.25"}
    assert interrupted["finished_at"] is None
    assert cancelled["run_status"] == "cancelled"
    assert cancelled["attempts"][0]["outcome"]["subprocess_status"] == "timeout"
    assert cancelled["attempts"][0]["identity"]["observed_effort"] is None
    assert cancelled["run_cost"]["missing_cost_count"] == 1
    assert "observed_worker_identity_unknown" in cancelled["issues"]
    assert not artifact["deployment_eligible"]
    with pytest.raises(ValueError, match="invalid_evaluation"):
        validate_evaluation(artifact)


def test_duplicate_or_misassigned_run_cannot_complete_schedule(capture_snapshot):
    from orch.prospective import open_archive

    protocol, manifest, archive = capture_snapshot
    duplicated = {**manifest, "assignments": [
        *manifest["assignments"][:1], {**manifest["assignments"][1], "run_id": manifest["assignments"][0]["run_id"]}]}
    outside = {**manifest, "assignments": [{**manifest["assignments"][0], "family_sha256": "0" * 64}]}
    with open_archive(archive) as store:
        with pytest.raises(ValueError, match="duplicate_assignment_or_run"):
            prospective_capture.capture(store, protocol, duplicated)
        with pytest.raises(ValueError, match="assignment_not_in_schedule"):
            prospective_capture.capture(store, protocol, outside)
        with pytest.raises(ValueError, match="assignment_manifest_mismatch"):
            prospective_capture.capture(store, protocol, {**manifest, "protocol_sha256": "9" * 64})


def test_capture_flags_multiple_case_results_and_wrong_rules_policy(capture_snapshot):
    from orch.prospective import open_archive

    protocol, manifest, archive = capture_snapshot
    run_id = manifest["assignments"][0]["run_id"]
    with closing(Store(archive)) as writer:
        run = writer.run(run_id)
        configured = json.loads(run["config_json"])
        configured["ranking_policy"] = "latency"
        writer.update_run(run_id, config_json=json.dumps(configured))
        writer.add_bench_result(bench_id=run["bench_id"], suite="synthetic", case_id="other-case", config=A.spec,
                                repeat_no=0, case_hash="hash-other", hidden_hash="hidden-other",
                                run_id=run_id, passed=1, score=1, created_at=END + 119)
    with open_archive(archive) as store:
        result = prospective_capture.capture(store, protocol, manifest)
    cell, = [row for row in result["cells"] if row["run_id"] == run_id]
    assert {"case_binding_unverified", "rules_policy_mismatch"} <= set(cell["issues"])
    assert len(cell["recorded_verification"]["bench"]) == 2
    assert not result["deployment_eligible"]


def test_capture_cli_is_read_only_and_reports_non_authority(capture_snapshot, tmp_path, capsys):
    protocol, manifest, archive = capture_snapshot
    protocol_path, assignments, output, never = (tmp_path / name for name in (
        "protocol.json", "assignments.json", "capture.json", "never.db"))
    save(protocol_path, protocol)
    assignments.write_text(json.dumps(manifest))
    before = archive.read_bytes()
    files = sorted(archive.parent.iterdir())
    assert main(["routing", "prospective", "capture", "--protocol", str(protocol_path), "--assignments",
                 str(assignments), "--source-db", str(archive), "--output", str(output)]) == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["evidence_kind"] == "unverified_local_capture"
    assert archive.read_bytes() == before
    assert sorted(path for path in archive.parent.iterdir() if path != output) == [
        path for path in files if path != output]
    assert main(["routing", "prospective", "show", str(output)]) == 0
    assert json.loads(capsys.readouterr().out)["deployment_eligible"] is False
    forged = json.loads(output.read_text())
    forged.update(evidence_kind="real", deployment_eligible=True)
    forged["capture_sha256"] = digest({key: value for key, value in forged.items() if key != "capture_sha256"})
    with pytest.raises(ValueError, match="capture_integrity_failed"):
        prospective_capture.validate(forged)
    assert main(["--db", str(never), "run", "--router", "adaptive",
                 "--promotion", captured["capture_sha256"], "fake"]) == 2
    assert json.loads(capsys.readouterr().err)["reason"] == "adaptive_live_unavailable"
    assert not never.exists()


def test_worker_writable_benchmark_verdict_cannot_grant_authority(capture_snapshot):
    from orch.promotion import promote
    from orch.prospective import open_archive

    protocol, manifest, archive = capture_snapshot
    run_id = manifest["assignments"][0]["run_id"]
    with closing(Store(archive)) as writer, writer.conn:
        writer.conn.execute("UPDATE bench_results SET passed=0, score=0 WHERE run_id=?", (run_id,))
    with open_archive(archive) as reader:
        negative = prospective_capture.capture(reader, protocol, manifest)
    with closing(Store(archive)) as writer, writer.conn:
        writer.conn.execute("UPDATE bench_results SET passed=1, score=1 WHERE run_id=?", (run_id,))
    with open_archive(archive) as reader:
        changed = prospective_capture.capture(reader, protocol, manifest)
        matching = [row for row in changed["cells"] if row["run_id"] == run_id]
        assert matching[0]["recorded_verification"]["verified_success"] is True
        assert matching[0]["recorded_verification"]["authentication"] == "unverified_database_claim"
        assert negative["capture_sha256"] != changed["capture_sha256"]
        # Promotion must reject this format before consulting an approval ledger.
        with pytest.raises(ValueError, match="invalid_evaluation"):
            promote(None, protocol, changed, {}, calibration=None, registry=None, source=reader,
                    confirmed_evaluation=changed["capture_sha256"], authorization="a" * 64, valid_seconds=100)


def test_readiness_reports_budget_limits_and_no_execution(capture_package, tmp_path, capsys):
    _, protocol = capture_package
    path = tmp_path / "protocol.json"
    save(path, protocol)
    assert main(["routing", "prospective", "readiness", "--protocol", str(path)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["scheduled_runs"] == 8
    assert status["profiles"] == protocol["spec"]["profiles"]
    assert not status["estimate_is_billing_cap"]
    assert not status["real_evaluation_enabled"] and not status["live_enabled"]
    assert not status["production_promotion_enabled"]
    assert status["maximum_model_invocations"] is None
