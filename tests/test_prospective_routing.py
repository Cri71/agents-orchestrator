import json
import sqlite3
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import asdict, replace

import pytest
from test_adaptive_router import CLI, END, A, B, observe, routing_config, write_artifact

from orch.calibration import digest
from orch.prospective import (
    evaluate,
    freeze,
    open_archive,
    read_json,
    seal,
    validate_evaluation,
    validate_protocol,
)
from orch.router import ShadowRouter


@pytest.fixture(scope="module")
def evidence_package(tmp_path_factory):
    return write_artifact(tmp_path_factory.mktemp("prospective"))


def spec_for(package, cases=64):
    snapshot, _, _, path, protocol = package
    dataset = [{"family_sha256": digest(["fresh", i]), "case_sha256": digest(["case", i])} for i in range(cases)]
    return {
        "evaluation_id": "synthetic-comparison", "registry_sha256": snapshot.content_hash,
        "calibration_sha256": json.loads(path.read_text())["analysis_sha256"],
        "policy": "balanced", "baseline": "balanced", "profiles": [asdict(A), asdict(B)],
        "runtime": {"backend": "claude", "cli_version": CLI, "topology": "fanout", "workspace": "shared",
                    "permission_profile": "edit-sandbox", "scheduler": "shadow", "slots": 2, "retry_limit": 3,
                    "review": False, "run_budget_usd": 10, "environment_sha256": digest("fixture"),
                    "cache_policy_sha256": digest("isolated-fake-caches")},
        "verification_protocol_sha256": protocol, "evaluator_sha256": digest("fake-checker"),
        "rubric_sha256": digest("fake-rubric"), "dataset_sha256": digest(dataset), "cases": dataset,
        "seed": digest("fixture-seed"), "cost_basis": "cli_reported", "estimated_budget_usd": cases * 4,
        "cost_bound_usd": 1, "wall_bound_ms": 4000,
        "thresholds": {
            "min_families": cases, "confidence": .95, "max_normalized_width": .9,
            "coverage": {"labels": 1, "execution": .7, "max_abstention": .3},
            "margins": {"success_loss": .75, "severe_increase": .75, "cost_usd": .75,
                        "cost_per_success_usd": .9, "wall_ms": 2500},
        },
    }


def freeze_trial(package, spec=None):
    registry, _, db, calibration, _ = package
    with open_archive(db) as source:
        return freeze(spec if spec is not None else spec_for(package), calibration=calibration,
                      registry=registry, source=source, now=END + 30)


def run_trial(package, protocol, observations, *, now=END + 1000):
    registry, _, db, calibration, _ = package
    with open_archive(db) as source:
        return evaluate(protocol, observations, calibration=calibration, registry=registry, source=source, now=now)


def observations_for(package, protocol):
    registry, path, _, _, _ = package
    rules = ShadowRouter(registry, replace(routing_config(path), router="rules"))
    spec = protocol["spec"]
    rows = []
    for i, case in enumerate(protocol["schedule"]):
        for j, arm in enumerate(case["order"]):
            start = END + 50 + (i * 2 + j) * 3
            record = observe(package, router=rules if arm == "rules" else None,
                             changed_context=lambda ctx, now=start: ctx.update(evaluated_at=now + .5))
            chosen = record["recommendation"]
            assert chosen is not None
            record["selection"] = {"profile": chosen}
            rows.append({
                "family_sha256": case["family_sha256"], "case_sha256": case["case_sha256"], "arm": arm,
                "started_at": start, "finished_at": start + 1, "state": "completed",
                "runtime_sha256": digest(spec["runtime"]), "evaluator_sha256": spec["evaluator_sha256"],
                "rubric_sha256": spec["rubric_sha256"], "verified_success": True, "severe_failure": False,
                "deterministic_checks": True, "deliverable_intact": True, "quality": .9, "review_completed": None,
                "cost": {"basis": spec["cost_basis"], "currency": "USD", "complete": True, "amount": ".3"},
                "estimated_spend_usd": 1.0,
                "timing": {"worker_makespan_ms": 610, "queue_wait_ms": 0, "review_delay_ms": None},
                "worker_dispatches": [{"decision": record, "requested": chosen, "observed": {**chosen, "version": None}}],
                "abstentions": 0, "retries": 0,
            })
    return {"protocol_sha256": protocol["protocol_sha256"], "evidence_kind": "synthetic", "runs": rows}


@pytest.fixture(scope="module")
def trial(evidence_package):
    protocol = freeze_trial(evidence_package)
    return protocol, observations_for(evidence_package, protocol)


def test_preregistered_trial_is_balanced_reproducible_and_synthetic(evidence_package, trial):
    protocol, observations = trial
    assert freeze_trial(evidence_package) == protocol
    assert sum(case["order"][0] == "adaptive" for case in protocol["schedule"]) == 32
    assert {receipt["requested"]["model"] for row in observations["runs"] for receipt in row["worker_dispatches"]} == {
        A.model, B.model}
    result = run_trial(evidence_package, protocol, observations)
    assert result["independent_case_families"] == 64
    assert result["gates"]["status"] == "eligible_for_operator_review", result["gates"]
    assert not result["gates"]["deployment_eligible"]
    assert result == run_trial(evidence_package, protocol, {**observations, "runs": observations["runs"][::-1]})


def test_reject_tampered_protocol_context_prior_family_and_repeat(evidence_package, trial):
    protocol, observations = trial
    altered = deepcopy(protocol)
    altered["spec"]["thresholds"]["margins"]["cost_usd"] = 0
    with pytest.raises(ValueError, match="protocol_integrity"):
        validate_protocol(altered)
    spec = spec_for(evidence_package)
    spec["cases"][0]["family_sha256"] = digest(["synthetic", "train-0"])
    spec["dataset_sha256"] = digest(spec["cases"])
    with pytest.raises(ValueError, match="previously_seen"):
        freeze_trial(evidence_package, spec)
    row = observations["runs"][0]
    for changes, reason in (
        ({"rubric_sha256": digest("new-rubric")}, "rubric_mismatch"),
        ({"started_at": END + 29}, "outside_registered"),
        ({"finished_at": END + 2000}, "future_observation"),
    ):
        with pytest.raises(ValueError, match=reason):
            run_trial(evidence_package, protocol, {**observations, "runs": [{**row, **changes}]})
    with pytest.raises(ValueError, match="duplicate"):
        run_trial(evidence_package, protocol, {**observations, "runs": [row, row]})
    with pytest.raises(ValueError, match="untrusted_evidence"):
        run_trial(evidence_package, protocol, {**observations, "evidence_kind": "historical"})


def test_missing_labels_censored_time_and_partial_cost_are_not_imputed(evidence_package, trial):
    protocol, observations = trial
    sample = deepcopy(observations["runs"][:2])
    sample[0].update(state="abstained", worker_dispatches=[], abstentions=1,
                     verified_success=None, severe_failure=None, quality=None)
    sample[0]["timing"]["worker_makespan_ms"] = None
    sample[0]["cost"].update(amount=".12", complete=False)
    sample[1].update(state="timeout", verified_success=None, severe_failure=None)
    result = run_trial(evidence_package, protocol, {**observations, "runs": sample})
    assert result["gates"]["status"] == "insufficient_evidence"
    abstained = result["results"][sample[0]["arm"]]
    assert abstained["verified_success"]["labeled"] == abstained["worker_dispatched"] == abstained["wall_ms"]["n"] == 0
    assert abstained["cost"]["known_usd_by_basis"] == {"cli_reported": "0.12"}
    censored = result["results"][sample[1]["arm"]]
    assert censored["wall_missing_or_censored"] == 1
    assert censored["timing"]["worker_makespan_ms"]["n"] == 0
    assert censored["timing_missing_or_censored"]["worker_makespan_ms"] == 1


def test_dispatch_receipt_rejects_identity_budget_and_unauthorized_fallback(evidence_package, trial):
    protocol, observations = trial
    data = deepcopy(observations["runs"][:2])
    adaptive = next(row for row in data if row["arm"] == "adaptive")
    dispatch, = adaptive["worker_dispatches"]
    dispatch["observed"]["effort"] = "low"
    dispatch["decision"]["context"]["budget_state"]["accounted_spend"] = 100
    dispatch["decision"]["policy"]["adaptive"]["fallback"] = "rules"
    result = run_trial(evidence_package, protocol, {**observations, "runs": data})
    assert result["gates"]["status"] == "rejected"
    assert set(result["gates"]["rejected"]) >= {
        "observed_identity_mismatch", "budget_admission_mismatch", "unauthorized_fallback"}


def test_receipts_cannot_substitute_shadow_for_rules_or_understate_quotes(evidence_package, trial):
    protocol, observations = trial
    data = deepcopy(observations["runs"][:2])
    rule = next(row for row in data if row["arm"] == "rules")
    receipt, = rule["worker_dispatches"]
    receipt["decision"]["router_mode"] = "shadow"
    rule["estimated_spend_usd"] = 0
    result = run_trial(evidence_package, protocol, {**observations, "runs": data})
    assert set(result["gates"]["rejected"]) >= {"recorded_selection_mismatch", "estimated_spend_below_worker_quotes"}

    rule["worker_dispatches"].append(receipt)
    rule["retries"] = 1
    with pytest.raises(ValueError, match="repeated_dispatch_receipt"):
        run_trial(evidence_package, protocol, {**observations, "runs": data})


def test_json_and_rehashed_artifacts_cannot_claim_conflicting_evidence(evidence_package, trial, tmp_path):
    ambiguity = tmp_path / "duplicate.json"
    ambiguity.write_text('{"gates":{"status":"rejected","status":"eligible_for_operator_review"}}')
    with pytest.raises(ValueError, match="duplicate_json_key"):
        read_json(ambiguity)
    result = run_trial(evidence_package, *trial)
    result.pop("evaluation_sha256")
    result["gates"].update(status="production_approved", deployment_reason="real")
    with pytest.raises(ValueError, match="evaluation_integrity_failed"):
        validate_evaluation(seal(result))


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("workspace", "worktree", "unsupported_runtime_scope"),
    ("backend", "codex", "unsupported_runtime_scope"),
    ("permission_profile", "unrestricted", "unsupported_runtime_scope"),
    ("cli_version", "9.8.8", "unmatched_calibration_profiles"),
    ("review", True, "unmatched_calibration_profiles"),
])
def test_protocol_cannot_expand_registered_runtime(evidence_package, field, value, reason):
    spec = spec_for(evidence_package)
    spec["runtime"][field] = value
    with pytest.raises(ValueError, match=reason):
        freeze_trial(evidence_package, spec)


def test_statistically_supported_regression_is_rejected(evidence_package):
    spec = spec_for(evidence_package)
    spec["thresholds"]["margins"].update(success_loss=.2, severe_increase=.2)
    protocol = freeze_trial(evidence_package, spec)
    observations = observations_for(evidence_package, protocol)
    for row in observations["runs"]:
        if row["arm"] == "adaptive":
            row.update(state="failed", verified_success=False, severe_failure=True,
                       deterministic_checks=False, deliverable_intact=False)
    result = run_trial(evidence_package, protocol, observations)
    assert set(result["gates"]["rejected"]) >= {"success_loss_regression", "severe_increase_regression"}
    assert result["gates"]["status"] == "rejected"


@pytest.fixture
def operator(tmp_path):
    import os

    from orch.promotion import _Ledger

    directory = tmp_path / "operator-ledger"
    directory.mkdir(mode=0o700)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield _Ledger(fd, os.getuid()), directory
    finally:
        os.close(fd)


def permit_for(records, protocol, *, now=END + 31):
    from orch.promotion import authorize

    return authorize(records, protocol, confirmed_protocol=protocol["protocol_sha256"],
                     budget=protocol["spec"]["estimated_budget_usd"], valid_seconds=4000, now=now)


def promote_trial(records, package, protocol, evaluation, observations, authorization):
    from orch.promotion import promote

    registry, _, db, calibration, _ = package
    with open_archive(db) as source:
        return promote(records, protocol, evaluation, observations, calibration=calibration,
                       registry=registry, source=source, confirmed_evaluation=evaluation["evaluation_sha256"],
                       authorization=authorization, valid_seconds=90, now=END + 1100)


def test_approval_expiration_and_revocation_never_authorize_deployment(evidence_package, trial, operator):
    protocol, observations = trial
    records, _ = operator
    permit = permit_for(records, protocol)
    result = run_trial(evidence_package, protocol, observations)
    approved = promote_trial(records, evidence_package, protocol, result, observations, permit["promotion_id"])
    identity = approved["promotion_id"]
    assert approved["profiles"] == protocol["spec"]["profiles"]
    assert approved["runtime"] == protocol["spec"]["runtime"]
    assert approved["evaluation_sha256"] == result["evaluation_sha256"]
    assert approved["fallback"] == "abstain"
    active = records.status(identity, now=END + 1102)
    assert active["state"] == "rehearsal_approved" and not active["deployment_authorized"]
    assert records.status(identity, now=END + 1190)["state"] == "expired"
    assert records.status("0" * 64)["state"] == "missing"
    records.revoke(identity, "operator_stop", now=END + 1103)
    revoked = records.status(identity, now=END + 1110)
    assert revoked["state"] == "revoked" and revoked["approval"] == active["approval"]
    assert revoked["revocation"]["reason"] == "operator_stop"
    with pytest.raises(ValueError, match="already_exists"):
        promote_trial(records, evidence_package, protocol, result, observations, permit["promotion_id"])


def test_forged_aggregate_and_late_authorization_cannot_be_approved(evidence_package, trial, operator):
    from orch.prospective import seal

    protocol, observations = trial
    records, _ = operator
    permit = permit_for(records, protocol)
    real = run_trial(evidence_package, protocol, observations)
    forged = {key: value for key, value in deepcopy(real).items() if key != "evaluation_sha256"}
    forged["results"]["rules"]["retries"] += 1
    with pytest.raises(ValueError, match="reproduction_mismatch"):
        promote_trial(records, evidence_package, protocol, seal(forged), observations, permit["promotion_id"])
    with pytest.raises(ValueError, match="out_of_scope"):
        promote_trial(records, evidence_package, protocol, real, observations, "0" * 64)
    records.revoke(permit["promotion_id"], "invalidated", now=END + 1001)
    with pytest.raises(ValueError, match="out_of_scope"):
        promote_trial(records, evidence_package, protocol, real, observations, permit["promotion_id"])


def test_revocation_between_reproduction_and_publication(evidence_package, trial, operator, monkeypatch):
    from orch import promotion

    protocol, observations = trial
    records, directory = operator
    permit = permit_for(records, protocol)["promotion_id"]
    result = run_trial(evidence_package, protocol, observations)
    original = promotion.evaluate

    def stop(*args, **kwargs):
        report = original(*args, **kwargs)
        records.revoke(permit, "operator_stop", now=END + 1010)
        return report

    monkeypatch.setattr(promotion, "evaluate", stop)
    with pytest.raises(ValueError, match="no_longer_valid"):
        promote_trial(records, evidence_package, protocol, result, observations, permit)
    assert len(list(directory.glob("*.approval.json"))) == 1


def test_authorization_expiry_is_checked_after_waiting_for_lock(evidence_package, trial, operator, monkeypatch):
    from types import SimpleNamespace

    from orch import promotion

    protocol, observations = trial
    records, directory = operator
    permit = permit_for(records, protocol)
    report = run_trial(evidence_package, protocol, observations)
    clock = SimpleNamespace(value=END + 1050)
    monkeypatch.setattr(promotion, "time", SimpleNamespace(time=lambda: clock.value))
    lock = records._lock

    @contextmanager
    def queued():
        clock.value = permit["expires_at"]
        with lock():
            yield

    monkeypatch.setattr(records, "_lock", queued)
    registry, _, db, calibration, _ = evidence_package
    with open_archive(db) as source, pytest.raises(ValueError, match="no_longer_valid"):
        promotion.promote(records, protocol, report, observations, calibration=calibration,
                          registry=registry, source=source, confirmed_evaluation=report["evaluation_sha256"],
                          authorization=permit["promotion_id"], valid_seconds=90)
    assert len(list(directory.glob("*.approval.json"))) == 1


def test_revoke_still_stops_after_wall_clock_rollback(trial, operator):
    protocol, _ = trial
    records, _ = operator
    permit = permit_for(records, protocol)
    now = permit["approved_at"] - 5
    records.revoke(permit["promotion_id"], "clock_rolled_back", now=now)
    assert records.status(permit["promotion_id"], now=now)["state"] == "revoked"


def test_operator_ledger_rejects_links_and_writable_paths(trial, operator):
    import os

    from orch.promotion import _Ledger

    protocol, _ = trial
    records, directory = operator
    permit = permit_for(records, protocol)["promotion_id"]
    filename = directory / (permit + ".approval.json")
    alias = directory / "duplicate"
    os.link(filename, alias)
    with pytest.raises(ValueError, match="storage_untrusted"):
        records.status(permit)
    alias.unlink()
    alias = filename.rename(directory / "original")
    filename.symlink_to(alias)
    with pytest.raises(OSError):
        records.status(permit)
    directory.chmod(0o777)
    with pytest.raises(ValueError, match="storage_untrusted"):
        _Ledger(records.fd, os.getuid())


def test_non_operator_cannot_open_writer(monkeypatch):
    from orch import promotion

    monkeypatch.setattr(promotion.os, "geteuid", lambda: 1000)
    with pytest.raises(ValueError, match="operator_root_required"), promotion.ledger(write=True):
        pytest.fail("writer unexpectedly opened")


def test_concurrent_revocations_have_one_immutable_record(trial, operator):
    from concurrent.futures import ThreadPoolExecutor

    protocol, _ = trial
    records, _ = operator
    identity = permit_for(records, protocol)["promotion_id"]

    def stop(reason):
        try:
            return records.revoke(identity, reason, now=END + 50)
        except ValueError as error:
            assert str(error) == "promotion_record_already_exists"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        recorded, = [result for result in pool.map(stop, ("stop_one", "stop_two")) if result]
    assert records.status(identity, now=END + 55)["revocation"] == recorded


def test_prospective_cli_freezes_and_reproduces_using_read_only_archive(evidence_package, tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    from orch import prospective
    from orch.cli import main

    _, registry, source, calibration, _ = evidence_package
    before = source.read_bytes()
    files_before = sorted(source.parent.iterdir())
    raw, protocol, results, inputs = [tmp_path / name for name in ("spec", "protocol", "evaluation", "inputs")]
    raw.write_text(json.dumps(spec_for(evidence_package, cases=2)))
    flags = ["--calibration", str(calibration), "--registry", str(registry), "--source-db", str(source)]
    monkeypatch.setattr(prospective, "time", SimpleNamespace(time=lambda: END + 30))
    assert main(["routing", "prospective", "freeze", "--spec", str(raw), "--output", str(protocol), *flags]) == 0
    capsys.readouterr()
    frozen = json.loads(protocol.read_text())
    inputs.write_text(json.dumps(observations_for(evidence_package, frozen)))
    monkeypatch.setattr(prospective, "time", SimpleNamespace(time=lambda: END + 500))
    assert main(["routing", "prospective", "evaluate", "--protocol", str(protocol), "--observations",
                 str(inputs), "--output", str(results), *flags]) == 0
    assert json.loads(capsys.readouterr().out)["gates"]["status"] == "insufficient_evidence"
    assert source.read_bytes() == before
    assert sorted(source.parent.iterdir()) == files_before
    assert main(["routing", "promote", "--protocol", str(protocol), "--evaluation", str(results),
                 "--observations", str(inputs), "--authorization", "0" * 64,
                 "--confirm-evaluation", "0" * 64, "--valid-seconds", "300", *flags]) == 2
    assert json.loads(capsys.readouterr().err)["reason"] == "production_evidence_unavailable"


def test_active_wal_is_refused_without_touching_source(tmp_path):
    source = tmp_path / "archive.db"
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE fixture (id INTEGER)")
        writer.commit()
        snapshot = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
        assert "archive.db-wal" in snapshot
        with pytest.raises(ValueError, match="standalone_calibration_archive_required"), open_archive(source):
            pytest.fail("live archive unexpectedly opened")
        assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == snapshot


def test_archive_mutation_during_copy_is_detected(evidence_package, tmp_path, monkeypatch):
    from orch import prospective

    path = tmp_path / "archive.db"
    path.write_bytes(evidence_package[2].read_bytes())
    copy = prospective.shutil.copyfileobj

    def racing_copy(reader, destination):
        copy(reader, destination)
        with path.open("ab") as changed:
            changed.write(b"fixture mutation")

    monkeypatch.setattr(prospective.shutil, "copyfileobj", racing_copy)
    with pytest.raises(ValueError, match="calibration_archive_changed_during_copy"), open_archive(path):
        pytest.fail("changed archive unexpectedly opened")


def test_cli_rehearsal_and_revoked_record_cannot_open_live_run(evidence_package, trial, operator,
                                                          tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from orch import promotion
    from orch.cli import main
    from orch.prospective import save

    protocol, observations = trial
    records, _ = operator
    permit = permit_for(records, protocol)
    evaluation = run_trial(evidence_package, protocol, observations)
    approved = promote_trial(records, evidence_package, protocol, evaluation, observations, permit["promotion_id"])
    identity = approved["promotion_id"]
    path = tmp_path / "evaluation.json"
    save(path, evaluation, evaluation=True)
    assert main(["routing", "prospective", "show", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["evidence_kind"] == "synthetic"
    monkeypatch.setattr(promotion, "ledger", lambda **_: nullcontext(records))
    database = tmp_path / "must-not-exist.db"
    args = ["--db", str(database), "run", "--router", "adaptive", "--promotion", identity, "fixture"]
    for state, timestamp in (("rehearsal_approved", END + 1101), ("expired", END + 1200), ("revoked", END + 1201)):
        monkeypatch.setattr(promotion, "time", SimpleNamespace(time=lambda now=timestamp: now))
        if state == "revoked":
            records.revoke(identity, "operator_stop")
        assert main(args) == 2
        refusal = json.loads(capsys.readouterr().err)
        assert refusal["reason"] == "adaptive_live_unavailable"
        assert refusal["promotion_state"] == state
        assert not database.exists()
