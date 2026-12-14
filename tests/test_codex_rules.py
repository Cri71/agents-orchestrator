"""Run Phase 6B with real subprocesses, a fake Codex, and disposable SQLite."""

import asyncio
import json
import shutil
import time
from dataclasses import replace
from pathlib import Path

import pytest
import test_codex_attestation

from orch import (
    attestations,
    cli,
    codex_account,
    codex_capability,
    codex_rules,
    evidence,
    registry,
)
from orch.eligibility import Requirement, TaskRequirements, evaluate_eligibility
from orch.live_routing import RoutingUnavailable
from orch.supervisor import Supervisor

codex_setup = test_codex_attestation.setup
A = replace(test_codex_attestation.PROFILE, effort="low")
B = replace(test_codex_attestation.PROFILE, model="gpt-other-2026-11-01")
FAKE = Path(__file__).parent / "fakes" / "fake_codex_rules"


@pytest.fixture
def rules(codex_setup):
    cfg, snapshot, binary, _ = codex_setup
    shutil.copy2(FAKE, binary)
    data = snapshot.as_dict()
    base = data["models"][0]
    base["capabilities"].update(text_input=True, text_output=True)
    base["pricing"] = [{"scope": codex_rules.STANDARD, "kind": "api_list", "platform": "openai-api",
                        "currency": "USD", "unit_tokens": 1_000_000, "effective_from": None,
                        "input": "1", "output": "2", "cache_read": "0.1", "cache_write": None}]
    base["evidence"]["/pricing"] = base["evidence"]["/model_id"]
    clone = json.loads(json.dumps(base))
    clone["model_id"] = clone["version"] = B.model
    clone["pricing"][0].update(input="2", output="4")
    data["models"].append(clone)
    snapshot = registry.parse(data)
    path = cfg.cwd / "registry.json"
    path.write_text(snapshot.payload)
    cfg = replace(cfg, profiles=[A, B], agents=2, profiles_explicit=True, planner=A, reviewer=A,
                  router="rules", registry_path=path, max_cost=1.0, ranking_policy="cost",
                  codex_request_profiles=(A, B), codex_auth="api-key", max_attempts=1)
    return cfg, snapshot, binary


async def enroll(cfg, snapshot, *profiles):
    return [await attestations.verify_shared(cfg, snapshot, p, .01, confirm=True,
                                             authentication=cfg.codex_auth) for p in profiles]


def scenario(binary, **values):
    binary.with_suffix(".scenario").write_text(json.dumps(values))


def calls(binary):
    path = binary.with_suffix(".calls")
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("policy", ["cost", "performance", "latency", "balanced"])
async def test_real_dispatch_uses_two_profiles(rules, store, policy):
    cfg, snapshot, binary = rules
    cfg.ranking_policy = policy
    await enroll(cfg, snapshot, A, B)
    supervisor = Supervisor(cfg, store)
    run_id = await supervisor.run("fixture plan request")
    assert supervisor.phase == "done", list(supervisor.logs)
    attempts = store.attempts(run_id)
    decisions = [store.routing_decision(attempt["routing_decision_id"]) for attempt in attempts]
    workers = [d for d in decisions if d["role"] == "worker"]
    assert {(d["actual"]["model"], d["actual"]["effort"]) for d in workers} == {
        (A.model, A.effort), (B.model, B.effort)}
    assert {(c["model"], c["effort"]) for c in calls(binary) if c["role"] == "worker"} == {
        (A.model, A.effort), (B.model, B.effort)}
    assert any(d["role"] == "reviewer" for d in decisions)
    for decision in decisions:
        assert decision["matches_requested_profile"]
        assert decision["actual"]["model_resolved"] is None
        request = decision["actual"]["codex_request"]
        assert request["requested"] == request["locally_confirmed"]
        assert request["provider_observed"] == {"model": None, "version": None, "effort": None}
        assert request["billed_usd"] is None and request["subscription_quota"] is None
        assert decision["reservation"]["api_equivalent_usd"] > 0
        assert decision["reservation"]["state"] == "reconciled"
    assert all(attempt["cost_usd"] is None for attempt in attempts)
    exact = evidence.report(store, observations=True, _calibration=True)
    worker_observations = [item for item in exact["observations"] if item.dimensions["role"] == "worker"]
    assert len(worker_observations) == 2
    for observation in worker_observations:
        assert observation.dimensions["observed_model"] is None
        assert "missing_observed_model" in observation.reasons
    assert all(s.reserved == 0 and s.route is None for s in [*supervisor.slots, supervisor.special])


@pytest.mark.parametrize("pin", [{"model": A.model}, {"effort": A.effort}])
async def test_explicit_pin(rules, store, pin):
    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A, B)
    supervisor = Supervisor(replace(cfg, **pin), store)
    await supervisor.run("fixture plan request")
    assert supervisor.phase == "done", list(supervisor.logs)
    assert {c["model"] for c in calls(binary) if c["role"] == "worker"} == {A.model}


@pytest.mark.parametrize("mode", ["no-edit", "wrong-model", "wrong-effort", "permission", "broad-read"])
async def test_verification_rejects_invalid_edit_evidence(rules, mode):
    cfg, snapshot, binary = rules
    scenario(binary, mode=mode)
    with pytest.raises(RoutingUnavailable, match="codex_verification_"):
        await enroll(cfg, snapshot, A)
    assert not (cfg.cwd / "orch-verification.txt").exists()


@pytest.mark.parametrize("mode,reason", [
    ("review-failure", "required_review_failed"),
    ("missing-rollout", "codex_verification_rollout_missing"),
    ("usage-limit", "usage limit reached"),
    ("reroute", "codex_execution_evidence_missing"),
    ("unknown-usage", "unknown_spend"),
])
async def test_failed_evidence_preserves_budget_and_review(rules, store, mode, reason):
    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A, B)
    scenario(binary, mode=mode, tasks=1)
    supervisor = Supervisor(cfg, store)
    run_id = await supervisor.run("fixture plan request")
    assert supervisor.phase == "failed", list(supervisor.logs)
    if mode == "review-failure":
        failed, = capture_request(store, run_id)["rows"]
        assert failed["execution"] == "infrastructure_failure"
        store.update_run(run_id, status="done")
        stale, = capture_request(store, run_id)["rows"]
        assert stale["execution"] == "infrastructure_failure"
    logs = " ".join(supervisor.logs)
    assert reason in logs and "private-fixture-error" not in logs
    assert all(s.reserved == 0 and s.route is None for s in [*supervisor.slots, supervisor.special])


async def test_no_edit_receipt_and_missing_opt_in_fail_closed(rules, store, tmp_path):
    from test_evidence_collection import make_archive

    from orch.evidence_db import pairs

    cfg, snapshot, binary = rules
    cfg = replace(cfg, evidence_archive=make_archive(tmp_path, "synthetic"), evidence_db=tmp_path / "t.db")
    await attestations.verify_shared(cfg, snapshot, B, .01, confirm=True, authentication="api-key")
    cfg.codex_request_profiles = (A,)
    supervisor = Supervisor(cfg, store)
    run_id = await supervisor.run("fixture plan request")
    assert supervisor.phase == "failed"
    assert all(c["role"] == "verify" for c in calls(binary))
    decision_id, = store.routing_abstentions(run_id)
    candidates = store.routing_decision(decision_id)["candidates"]
    reasons = {reason for candidate in candidates for reason in candidate["reasons"]}
    assert {"attestation_missing", "codex_request_verification_not_authorized"} <= reasons
    (doc, label), = pairs(store.conn)
    assert doc["record"]["attempts"] == [] and doc["record"]["routing"][0]["abstained"]
    assert label is None


async def test_cancellation_reconciles_slot_and_claim(rules, store, tmp_path):
    from test_evidence_collection import make_archive

    from orch.evidence_db import pairs

    cfg, snapshot, binary = rules
    cfg = replace(cfg, evidence_archive=make_archive(tmp_path, "synthetic"), evidence_db=tmp_path / "t.db")
    await enroll(cfg, snapshot, A, B)
    scenario(binary, mode="hold")
    supervisor = Supervisor(cfg, store)
    execution = asyncio.create_task(supervisor.run("fixture plan request"))
    try:
        for _ in range(300):
            if any(c["role"] == "worker" for c in calls(binary)):
                break
            await asyncio.sleep(.01)
        else:
            pytest.fail("worker never started")
    finally:
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
    assert supervisor.phase == "cancelled"
    cancelled, = capture_request(store, supervisor.run_id)["rows"]
    assert cancelled["execution"] == "cancelled" and cancelled["timing"] == "censored"
    (doc, label), = pairs(store.conn)
    assert doc["record"]["status"] == "cancelled" and doc["record"]["timing"] == "censored"
    assert label is None
    assert all(s.reserved == 0 and s.route is None for s in [*supervisor.slots, supervisor.special])


@pytest.fixture
def saved_login(rules, tmp_path, monkeypatch):
    login = tmp_path / "auth"
    login.mkdir()
    source = login / "auth.json"
    source.touch(mode=0o600)
    monkeypatch.setattr(codex_account, "SANDBOX_TEMP_ROOTS", ())
    monkeypatch.setattr(codex_account, "_launcher_identity", lambda: ("fake-bwrap",))
    monkeypatch.setenv("CODEX_HOME", str(login))
    monkeypatch.delenv("CODEX_API_KEY")
    monkeypatch.delenv("OPENAI_API_KEY")

    def fake_mount(self, root, arguments):
        home = root / "codex"
        home.mkdir(exist_ok=True)
        (home / "auth.json").touch()
        return arguments

    monkeypatch.setattr(codex_account.Account, "launch", fake_mount)
    return source


async def test_subscription_resolves_account_and_dispatches(rules, store, saved_login):
    cfg, snapshot, binary = rules
    cfg.codex_auth = "subscription"
    receipts = await enroll(cfg, snapshot, A, B)
    assert "private-" not in json.dumps(receipts)
    supervisor = Supervisor(cfg, store)
    run_id = await supervisor.run("fixture plan request")
    assert supervisor.phase == "done", list(supervisor.logs)
    assert {call["auth"] for call in calls(binary)} == {"subscription"}
    assert all(attempt["cost_usd"] is None for attempt in store.attempts(run_id))
    from orch import requested_evidence

    captured = requested_evidence.capture(store, run_id, "a" * 64,
                                          store.run(run_id)["orch_commit"] or "b" * 40, "c" * 64, time.time())
    row, = captured["rows"]
    assert row["provenance"] == "observational" and row["label"] is None
    assert all(a["confirmed"] == a["requested"] for a in row["attempts"])
    assert any(a["accepted"] for a in row["attempts"] if a["role"] == "worker")
    assert "private-" not in json.dumps(captured)
    invocation = supervisor._rules_codex
    saved_login.write_text("replaced")
    check = attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())
    assert check == {"status": "codex_invocation_context_changed", "context_changes": ["credential_state"]}


@pytest.mark.parametrize("mode,workspace,user,reason", [
    ("apiKey", False, False, "authentication_unavailable"),
    ("chatgpt", False, True, "workspace_unverified"),
    ("chatgpt", True, False, "account_unverified"),
])
def test_unverified_subscription_identity(rules, saved_login, mode, workspace, user, reason):
    cfg, _, binary = rules
    response = {"account": {"type": mode}, "userId": "fixture" if user else None}
    if workspace:
        response["workspaceRouting"] = {"chatgptAccountId": "workspace", "backendOrigin": "https://chatgpt.com"}
    scenario(binary, account=response)
    cap = codex_capability.inspect(cfg)
    with pytest.raises(RoutingUnavailable, match=reason):
        codex_account.resolve(cfg, cap, "subscription")
    assert not calls(binary)


def test_subscription_rejects_api_key_override(rules, saved_login, monkeypatch):
    cfg, _, binary = rules
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-use")
    with pytest.raises(RoutingUnavailable, match="subscription_api_key_override"):
        codex_account.resolve(cfg, codex_capability.inspect(cfg), "subscription")
    assert not calls(binary)


def test_confirmation_and_strict_billing(rules, capsys):
    cfg, _, binary = rules
    assert cli.main(["routing", "verify", "--agent", A.spec, "--auth", "subscription"]) == 2
    assert "subscription_usage_possible" in capsys.readouterr().err
    assert cli.main(["--db", str(cfg.cwd / "unused.db"), "run", "example", "--strict-billing", "--no-tui"]) == 2
    assert not calls(binary)


@pytest.mark.parametrize("field", ["userId", "chatgptAccountId"])
async def test_changed_subscription_binding_invalidates_receipt(rules, saved_login, field):
    cfg, snapshot, binary = rules
    cfg.codex_auth = "subscription"
    await enroll(cfg, snapshot, A)
    response = {"account": {"type": "chatgpt"}, "userId": "private-fake-user",
                "workspaceRouting": {"chatgptAccountId": "private-fake-workspace",
                                     "backendOrigin": "https://chatgpt.com",
                                     "accountRoutingOverride": "NO_CONSTRAINT"}}
    (response if field == "userId" else response["workspaceRouting"])[field] = "new-binding"
    scenario(binary, account=response)
    capability = codex_capability.inspect(cfg)
    invocation = codex_rules.Invocation(capability, codex_account.resolve(cfg, capability, "subscription"))
    check = attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())
    assert check["status"] == "attestation_account_changed"
    assert check["context_changes"] == ["account_or_workspace_binding"]
    assert "new-binding" not in json.dumps(check)


async def test_price_only_refresh_reprices_without_reverification(rules):
    cfg, snapshot, _ = rules
    receipt, = await enroll(cfg, snapshot, A)
    data = snapshot.as_dict()
    data["models"][0]["pricing"][0]["input"] = "9"
    changed = registry.parse(data)
    cap = codex_capability.inspect(cfg)
    scope = codex_rules.Invocation(cap, codex_account.resolve(cfg, cap, "api-key"))
    refreshed = attestations.shared_compatibility(cfg, changed, A, scope, time.time())
    assert refreshed["status"] == "attestation_request_verified"
    assert refreshed["receipt"]["attestation"] == receipt["attestation"]
    assert not refreshed["strict_eligibility_evidence"]
    assert codex_rules.quote(changed, cfg, A).usd > codex_rules.quote(snapshot, cfg, A).usd
    assert attestations.shared_compatibility(cfg, changed, A, scope, receipt["expires_at"])["status"] == (
        "attestation_expired")


async def test_read_only_receipt_cannot_authorize_edits(codex_setup):
    cfg, snapshot, _, _ = codex_setup
    await attestations.verify(cfg, snapshot, A, .02, confirm=True, authentication="api-key")
    cap = codex_capability.inspect(cfg)
    scope = codex_rules.Invocation(cap, codex_account.resolve(cfg, cap, "api-key"))
    assert attestations.shared_compatibility(cfg, snapshot, A, scope, time.time())["status"] == "attestation_missing"


async def test_reservations_protect_reviewer_when_second_worker_does_not_fit(rules, store):
    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A, B)
    cfg.max_cost = .425
    cfg.codex_input_tokens = 100_000
    cfg.codex_output_tokens = 20_000
    sup = Supervisor(cfg, store)
    await sup.run("fixture plan request")
    assert sup.phase == "done", list(sup.logs)
    work = [c for c in calls(binary) if c["role"] == "worker"]
    assert len(work) == 2 and {c["model"] for c in work} == {A.model}
    assert sum(c["role"] == "reviewer" for c in calls(binary)) == 1


def test_tiered_estimates_keep_highest_applicable_proxy(rules):
    cfg, snapshot, _ = rules
    data = snapshot.as_dict()
    original = data["models"][0]["pricing"][0]
    data["models"][0]["pricing"] = [
        dict(original, scope=f"Standard text tokens; {tier} context; {duration} cache writes",
             input="2" if tier == "short" else "3", cache_write="4" if duration == "30m" else "5")
        for tier in ("short", "long") for duration in ("30m", "12h")
    ]
    quote = codex_rules.quote(registry.parse(data), cfg, A)
    assert quote.usd == .54 and quote.source == "codex_api_equivalent_maximum_standard_tier"
    data["models"][0]["pricing"].pop()
    assert codex_rules.quote(registry.parse(data), cfg, A).usd is None


@pytest.mark.parametrize("attack", ["symlink", "hardlink", "permissions", "missing"])
def test_untrusted_saved_login_fails_closed(rules, saved_login, attack):
    cfg, _, binary = rules
    if attack in ("symlink", "hardlink"):
        original = saved_login.rename(saved_login.with_name("original"))
        if attack == "symlink":
            saved_login.symlink_to(original)
        else:
            saved_login.hardlink_to(original)
    elif attack == "missing":
        saved_login.unlink()
    else:
        saved_login.chmod(0o644)
    with pytest.raises(RoutingUnavailable, match="codex_subscription_(file_login|login_path)"):
        codex_account.resolve(cfg, codex_capability.inspect(cfg), "subscription")
    assert not calls(binary)


async def test_project_configuration_blocks_calls(rules):
    cfg, snapshot, binary = rules
    (cfg.cwd / ".codex").mkdir()
    with pytest.raises(RoutingUnavailable, match="codex_project_configuration_unverified"):
        await enroll(cfg, snapshot, A)
    assert not calls(binary)


@pytest.mark.parametrize("block", ["expired", "tampered"])
async def test_unusable_receipts_block_before_model_dispatch(rules, store, monkeypatch, block):
    cfg, snapshot, binary = rules
    receipts = await enroll(cfg, snapshot, A, B)
    if block == "expired":
        monkeypatch.setattr("orch.live_routing.VALID_FOR", 0)
    else:
        storage = attestations.live_routing._directory() / "codex-v2"
        for receipt in receipts:
            (storage / f"receipt-{receipt['attestation']}.json").write_text("{}")
    supervisor = Supervisor(cfg, store)
    run_id = await supervisor.run("fixture plan request")
    assert supervisor.phase == "failed"
    assert all(call["role"] == "verify" for call in calls(binary))
    decision_id, = store.routing_abstentions(run_id)
    candidates = store.routing_decision(decision_id)["candidates"]
    reason = "attestation_expired" if block == "expired" else "attestation_unverifiable"
    assert candidates and all(reason in candidate["reasons"] for candidate in candidates)


async def test_subscription_change_after_claim_blocks_before_subprocess(rules, store, saved_login, monkeypatch):
    cfg, snapshot, binary = rules
    cfg.codex_auth = "subscription"
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    reserve = Supervisor._reserve_route

    def switched(supervisor, slot, decision, scope):
        reserve(supervisor, slot, decision, scope)
        if decision["context"]["subrole"] == "worker":
            saved_login.write_text("new credential state")

    monkeypatch.setattr(Supervisor, "_reserve_route", switched)
    supervisor = Supervisor(cfg, store)
    run_id = await supervisor.run("fixture plan request")
    assert supervisor.phase == "failed"
    assert [c["role"] for c in calls(binary)] == ["verify", "verify", "planner"]
    worker, = [row for row in store.attempts(run_id) if row["role"] == "worker"]
    decision = store.routing_decision(worker["routing_decision_id"])
    assert decision["dispatch_failure"] == "live_context_changed"
    assert decision["actual"]["codex_request"]["context_changes"] == ["credential_state"]
    assert decision["reservation"]["state"] == "released"
    assert supervisor.unknown_cost_attempts == 0
    assert all(s.reserved == 0 and s.route is None for s in [*supervisor.slots, supervisor.special])


async def test_subscription_change_during_worker_leaves_spend_uncertain(rules, store, saved_login, monkeypatch):
    cfg, snapshot, binary = rules
    cfg.codex_auth = "subscription"
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    configured = codex_rules.Backend.configured

    def switched(backend, result, profile):
        evidence = configured(backend, result, profile)
        if calls(binary)[-1]["role"] == "worker":
            saved_login.write_text("new credential state")
        return evidence

    monkeypatch.setattr(codex_rules.Backend, "configured", switched)
    supervisor = Supervisor(cfg, store)
    run_id = await supervisor.run("fixture plan request")
    assert supervisor.phase == "failed"
    worker, = [row for row in store.attempts(run_id) if row["role"] == "worker"]
    decision = store.routing_decision(worker["routing_decision_id"])
    assert decision["dispatch_failure"] == "codex_invocation_context_changed"
    assert decision["actual"]["codex_request"]["context_changes"] == ["credential_state"]
    assert decision["actual"]["codex_request"]["locally_confirmed"] is None
    assert decision["reservation"]["api_equivalent_usd"] is None
    assert decision["reservation"]["state"] == "released_cost_unknown"
    assert supervisor.unknown_cost_attempts == 1
    store.update_run(run_id, status="done")
    stale, = capture_request(store, run_id)["rows"]
    assert stale["execution"] == "infrastructure_failure"


@pytest.mark.parametrize("required", [A, B])
async def test_subscription_dispatch_matches_different_model_and_effort_requirements(
    rules, store, saved_login, required,
):
    cfg, snapshot, binary = rules
    cfg.codex_auth = "subscription"
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    supervisor = Supervisor(replace(cfg, model=required.model, effort=required.effort), store)
    run_id = await supervisor.run("fixture plan request")
    assert supervisor.phase == "done", list(supervisor.logs)
    call, = [entry for entry in calls(binary) if entry["role"] == "worker"]
    assert call == {"role": "worker", "task": "t1", "model": required.model,
                    "effort": required.effort, "auth": "subscription"}
    worker, = [row for row in store.attempts(run_id) if row["role"] == "worker"]
    decision = store.routing_decision(worker["routing_decision_id"])
    assert decision["selection"]["profile"] == decision["recommendation"]
    assert decision["actual"]["codex_request"]["locally_confirmed"] == {
        "model": required.model, "effort": required.effort}


@pytest.mark.parametrize(("mode", "check", "reason"), [
    ("failed-cli", "cli_completed", "incomplete"),
    ("wrong-root", "root_session_valid", "root_session_mismatch"),
    ("wrong-model", "model_match", "model_mismatch"),
    ("wrong-effort", "effort_match", "effort_mismatch"),
    ("broad-read", "invocation_configuration_valid", "configuration_mismatch"),
    ("no-edit", "proof_file_exists", "edit_missing"),
    ("wrong-proof", "proof_content_match", "proof_content_mismatch"),
    ("crlf-proof", "proof_content_match", "proof_content_mismatch"),
    ("wrong-reply", "reply_match", "reply_mismatch"),
    ("earlier-match", "reply_match", "reply_mismatch"),
    ("missing-reply", "final_reply_complete", "reply_incomplete"),
    ("malformed-reply", "final_reply_complete", "reply_incomplete"),
    ("unfinished-reply", "final_reply_complete", "reply_incomplete"),
    ("foreign-reply", "final_reply_attributed", "reply_attribution_mismatch"),
    ("stale-proof", "proof_content_match", "proof_content_mismatch"),
    ("failed-with-proof", "cli_completed", "incomplete"),
    ("formatted-reply", "reply_match", "reply_mismatch"),
    ("missing-usage", "usage_event_present", "usage_missing"),
    ("zero-input", "input_tokens_valid", "usage_invalid"),
    ("invalid-output", "output_tokens_valid", "usage_invalid"),
    ("incomplete-usage", "usage_complete", "usage_invalid"),
    ("invalid-cache", "usage_complete", "usage_invalid"),
])
async def test_verification_diagnostics_distinguish_failed_checks(rules, mode, check, reason):
    cfg, snapshot, binary = rules
    scenario(binary, mode=mode)
    report = codex_rules.verification_diagnostics()
    with pytest.raises(RoutingUnavailable, match="codex_verification_"):
        await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True,
                                         authentication="api-key", diagnostics=report)
    assert report["checks"][check] is False
    assert f"codex_verification_{reason}" in report["reasons"]
    assert report["result"] == "unverified"
    if mode == "failed-with-proof":
        assert report["checks"]["proof_content_match"] is None
    if mode == "crlf-proof":
        observations = report["observations"]
        assert observations["proof_bytes_read"] == observations["expected_proof_length"] + 1
    assert not Path(binary.with_suffix(".workspace").read_text()).exists()
    capability = codex_capability.inspect(cfg)
    scope = codex_rules.Invocation(capability, codex_account.resolve(cfg, capability, "api-key"))
    assert attestations.shared_compatibility(cfg, snapshot, A, scope, time.time())["status"] == "attestation_missing"


@pytest.mark.parametrize("mode", ["normal", "command-edit", "combined"])
def test_shared_edit_cli_prints_sanitised_diagnostics_after_cleanup(rules, monkeypatch, capsys, mode):
    cfg, _, binary = rules
    monkeypatch.setenv("ORCH_CODEX_BIN", str(binary))
    scenario(binary, mode=mode)
    rc = cli.main(["routing", "verify", "-C", str(cfg.cwd), "--registry", str(cfg.registry_path),
                   "--agent", A.spec, "--auth", "api-key", "--scope", "shared-edit",
                   "--estimate-usd", ".01", "--confirm-model-call"])
    output = capsys.readouterr()
    report, = [json.loads(line) for line in output.err.splitlines() if line.startswith(
        '{"kind": "codex_shared_edit_verification"')]
    assert report["cli_version"] == "0.172.0" and report["cli_exit_code"] == 0
    if mode == "combined":
        assert rc == 2 and not output.out
        assert report["result"] == "unverified"
        assert set(report["reasons"]) == {
            "codex_verification_proof_content_mismatch", "codex_verification_reply_mismatch",
            "codex_verification_usage_invalid"}
    else:
        assert rc == 0 and report["result"] == "verified" and not report["reasons"]
        assert all(report["checks"].values())
        assert json.loads(output.out)["attestation"]
        key = "file_change" if mode == "normal" else "command_execution"
        assert report["observations"]["completed_edit_events"][key] == 1
    assert not Path(binary.with_suffix(".workspace").read_text()).exists()
    for private in ("private-", "synthetic-key", "ORCH_VERIFY_", "fixture-secret", "alternate-key"):
        assert private not in output.err + output.out


def test_shared_edit_subscription_diagnostics_redact_account_identity(rules, saved_login, monkeypatch, capsys):
    cfg, _, binary = rules
    monkeypatch.setenv("ORCH_CODEX_BIN", str(binary))
    scenario(binary, mode="combined")
    rc = cli.main(["routing", "verify", "-C", str(cfg.cwd), "--registry", str(cfg.registry_path),
                   "--agent", A.spec, "--auth", "subscription", "--scope", "shared-edit",
                   "--confirm-model-call"])
    captured = capsys.readouterr()
    assert rc == 2 and not captured.out
    assert "codex_verification_reply_mismatch" in captured.err
    assert "private-" not in captured.err
    assert str(saved_login) not in captured.err
    assert [call["auth"] for call in calls(binary)] == ["subscription"]


@pytest.mark.parametrize(("mode", "tool", "status"), [
    ("progress-reply", None, None),
    ("no-edit-event", None, None),
    ("failed-edit", "file_change", "failed"),
    ("failed-command", "command_execution", "completed"),
    ("unknown-edit", "file_change", "unknown"),
])
async def test_independent_proof_with_no_qualifying_tool_events(rules, mode, tool, status):
    cfg, snapshot, binary = rules
    scenario(binary, mode=mode)
    report = codex_rules.verification_diagnostics()
    receipt = await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True,
                                                authentication="api-key", diagnostics=report)
    assert receipt["method"] == codex_rules.METHOD
    assert receipt["verified_request"]["provenance"]["edit"] == "fresh_workspace_challenge"
    assert receipt["verified_request"]["observed"] == dict.fromkeys(("model", "version", "effort"))
    assert report["checks"]["proof_absent_before"] and report["checks"]["proof_content_match"]
    assert report["checks"]["reply_match"] and not report["checks"]["completed_edit_event"]
    assert not report["reasons"]
    observed = report["observations"]
    assert observed["last_assistant_message_match"] is True
    if mode == "progress-reply":
        assert observed["completed_assistant_messages"] == 2
        assert observed["accumulated_response_match"] is False
    if tool:
        assert observed["observed_edit_events"][tool] == 1
        assert observed["terminal_tool_statuses"][tool] == {status: 1}
        assert observed["rejected_edit_events"][tool] == (0 if status == "unknown" else 1)
    else:
        assert not any(observed["observed_edit_events"].values())
    cap = codex_capability.inspect(cfg)
    invocation = codex_rules.Invocation(cap, codex_account.resolve(cfg, cap, "api-key"))
    env, _ = attestations.shared_evidence(cfg, snapshot, A, invocation, time.time())
    requirements = TaskRequirements(Requirement("worker", "explicit"),
                                    tools=(Requirement("command_execution", "explicit"),))
    decision = evaluate_eligibility(A, requirements, snapshot, env)
    assert decision.status == "ineligible"
    assert next(c.status for c in decision.constraints if c.name == "tool:command_execution") == "unknown"


@pytest.mark.parametrize(("mode", "reason"), [
    ("symlink-proof", "proof_unreadable"), ("hardlink-proof", "proof_unreadable"),
    ("special-proof", "proof_unreadable"), ("swapped-workspace", "proof_workspace_changed"),
])
async def test_unsafe_proof_is_rejected(rules, mode, reason):
    cfg, snapshot, binary = rules
    scenario(binary, mode=mode)
    with pytest.raises(RoutingUnavailable, match=f"codex_verification_{reason}"):
        await enroll(cfg, snapshot, A)


async def test_preexisting_proof_blocks_invocation(rules, monkeypatch):
    cfg, snapshot, binary = rules
    state_dir = codex_rules._state_dir

    def seeded(path):
        (path / codex_rules.PROOF_NAME).touch()
        return state_dir(path)

    monkeypatch.setattr(codex_rules, "_state_dir", seeded)
    report = codex_rules.verification_diagnostics()
    with pytest.raises(RoutingUnavailable, match="codex_verification_proof_preexisting"):
        await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True,
                                         authentication="api-key", diagnostics=report)
    assert report["checks"]["proof_absent_before"] is False
    assert report["checks"]["cli_completed"] is None
    assert not calls(binary)


async def test_legacy_shared_receipt_keeps_its_method_and_claims(rules):
    cfg, snapshot, _ = rules
    receipt, = await enroll(cfg, snapshot, A)
    capability = codex_capability.inspect(cfg)
    invocation = codex_rules.Invocation(capability, codex_account.resolve(cfg, capability, "api-key"))
    request = receipt["verified_request"]
    del request["provenance"]["edit"], request["provenance"]["reply"]
    with attestations._storage(cfg) as (directory, fd, seal):
        binding = attestations._shared_binding(cfg, A, invocation, attestations._projection(snapshot, A),
                                               seal, method=codex_rules.LEGACY_METHOD)
        legacy = attestations._publish(directory, fd, seal, attestations._shared_name(A, "api-key"),
                                       binding, snapshot, .01, time.time(), request)
    check = attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())
    assert check["status"] == "attestation_request_verified"
    assert not check["strict_eligibility_evidence"]
    assert check["receipt"] == legacy
    assert legacy["method"] == codex_rules.LEGACY_METHOD
    assert "edit" not in legacy["verified_request"]["provenance"]


def capture_request(store, run_id):
    from orch import requested_evidence

    run = store.run(run_id)
    return requested_evidence.capture(store, run_id, "a" * 64, run["orch_commit"] or "b" * 40, "c" * 64,
                                      time.time(), deliverable="d" * 64, evaluator="e" * 64)


async def test_requested_evidence_keeps_failed_check_and_its_invocation(rules, store, tmp_path):
    from orch import requested_calibration, requested_evidence

    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    cfg = replace(cfg, checks=["false"], require_checks=True)
    run_id = await Supervisor(cfg, store).run("fixture plan request")
    row, = capture_request(store, run_id)["rows"]
    worker, = [a for a in row["attempts"] if a["role"] == "worker"]
    assert row["execution"] == "task_failure"
    assert worker["status"] == worker["reason"] == "check_failed"
    assert worker["invocation_status"] == worker["process_status"] == "ok"
    assert worker["confirmed"] == worker["requested"]
    assert worker["usage"]["status"] == "complete" and worker["usage"]["input_tokens"] == 25
    assert worker["timing"] == "measured" and worker["wall_ms"] is not None
    assert worker["cost_usd"] > 0 and worker["accepted"] is False
    assert requested_calibration.labels(row, time.time()) == (None, None, False)
    artifact = requested_evidence.artifact([row, row])
    path = tmp_path / "failed-check.json"
    requested_evidence.save(path, artifact)
    assert requested_evidence.load(path)["rows"] == [row]

    for altered in (
        {**worker, "invocation_status": None}, {**worker, "invocation_status": "failed"},
        {**worker, "process_status": "failed"}, {**worker, "started": False},
        {**worker, "confirmed": {**worker["confirmed"], "model": "other"}},
        {**worker, "confirmed": {**worker["confirmed"], "effort": "xhigh"}},
    ):
        with pytest.raises(ValueError):
            requested_evidence.validate_attempt(altered)

    exact = evidence.report(store, observations=True, _calibration=True)
    observed_worker, = [a for a in exact["observations"] if a.dimensions["role"] == "worker"]
    assert observed_worker.dimensions["observed_model"] is None
    assert "missing_observed_model" in observed_worker.reasons


@pytest.mark.parametrize("retry_succeeds", [True, False])
async def test_requested_evidence_uses_terminal_worker_after_dispatch_retry(rules, store, monkeypatch, retry_succeeds):
    from orch import requested_calibration, requested_evidence

    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    original = codex_rules.Backend.command
    workers = 0

    def dispatch(backend, prompt, profile, read_only=False):
        nonlocal workers
        if "Your task (t" in prompt:
            workers += 1
            if workers == 1 or not retry_succeeds:
                # An infrastructure failure before dispatch does not incur unknown spend.
                raise RoutingUnavailable("codex_execution_failed")
        return original(backend, prompt, profile, read_only)

    monkeypatch.setattr(codex_rules.Backend, "command", dispatch)
    run_id = await Supervisor(replace(cfg, max_attempts=2), store).run("fixture plan request")
    artifact = capture_request(store, run_id)
    row, = artifact["rows"]
    failed, last = [a for a in row["attempts"] if a["role"] == "worker"]
    assert row["retries"] == 1
    assert failed["reason"] == "live_context_changed" and failed["started"] is False
    assert failed["confirmed"] is None and failed["invocation_status"] == "failed"

    if not retry_succeeds:
        assert last["reason"] == "live_context_changed"
        assert row["execution"] == "infrastructure_failure"
        assert requested_calibration.labels(row, time.time()) == (None, None, False)
        return

    assert store.run(run_id)["status"] == "done"
    assert last["accepted"] is True and last["confirmed"] == last["requested"]
    assert row["execution"] == "completed"
    assert requested_calibration.compatible_profile(row) is not None
    assert requested_calibration.labels(row, time.time()) == (None, None, None)
    now = time.time()
    label = {"observation": row["id"], "verdict": "functional_pass", "protocol": row["evaluator"],
             "artifact": row["artifact"], "evidence": "f" * 64, "observed_at": now, "available_at": now,
             "integrity": True, "functional_tests": True}
    labelled = requested_evidence.attach(artifact, row["id"], label)
    report = requested_calibration.report(labelled, cutoff=now + 1)
    cohort, = [c for c in report["cohorts"] if c["key"]["group"] == "requested_profile"]
    assert cohort["operational_success"]["positive"] == cohort["retries"]["positive"] == 1
    assert cohort["execution_failures"]["positive"] == 0

    # A stale accepted link must not hide the terminal attempt.
    task, = store.tasks(run_id)
    store.update_task(task["id"], accepted_attempt_id=int(failed["id"]))
    contradictory, = capture_request(store, run_id)["rows"]
    assert contradictory["execution"] == "infrastructure_failure"


async def test_requested_evidence_prices_both_attempts_after_check_recovery(rules, store):
    from decimal import Decimal

    from orch import requested_calibration, requested_evidence

    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    cfg = replace(cfg, max_attempts=2, checks=["test -e check-marker || { touch check-marker; exit 1; }"],
                  require_checks=True)
    run_id = await Supervisor(cfg, store).run("fixture plan request")
    artifact = capture_request(store, run_id)
    row, = artifact["rows"]
    workers = [a for a in row["attempts"] if a["role"] == "worker"]
    assert [a["status"] for a in workers] == ["check_failed", "ok"]
    assert row["execution"] == "completed" and row["retries"] == 1
    assert all(a["invocation_status"] == "ok" and a["cost_usd"] > 0 for a in workers)
    now = time.time()
    labelled = requested_evidence.attach(artifact, row["id"], {
        "observation": row["id"], "verdict": "functional_pass", "protocol": row["evaluator"],
        "artifact": row["artifact"], "evidence": "f" * 64, "observed_at": now, "available_at": now,
        "integrity": True, "functional_tests": True})
    report = requested_calibration.report(labelled, cutoff=now + 1)
    cohort, = [c for c in report["cohorts"] if c["key"]["group"] == "requested_profile"]
    spent = sum(Decimal(str(a["cost_usd"])) for a in row["attempts"])
    assert Decimal(cohort["cost_per_verified_success"]["estimate"]) == spent
    assert cohort["resources"]["input_tokens"]["p50"]["estimate"] == 100
    assert cohort["operational_success"]["positive"] == cohort["retries"]["positive"] == 1


async def test_disposable_rules_capture_has_requested_projection(rules, store, tmp_path):
    # This disposable archive exercises the observational adapter with fake subprocesses.
    # It is never merged with archived or operational evidence.
    from orch.evidence_archive import Archive
    from orch.evidence_collection import attach, observations, prepared

    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A)
    path = tmp_path / "archive"
    with Archive(path, initialize="observational"):
        pass
    scenario(binary, tasks=2)
    cfg = replace(cfg, profiles=[A], codex_request_profiles=(A,), agents=2, evidence_archive=path)
    sup = Supervisor(cfg, store)
    run_id = await sup.run("fixture plan request")
    assert sup.phase == "done", list(sup.logs)
    with Archive(path) as archive:
        original, = observations(archive)
        assert original["record"]["run_id"] == run_id
        assert original["requested"]
        assert len([a for a in original["requested"]["attempts"] if a["role"] == "worker"]) == 2
        assert len({a["agent"] for a in store.attempts(run_id) if a["role"] == "worker"}) == 2
        assert all(a["confirmed"] == a["requested"] for a in original["requested"]["attempts"])
        assert original["requested"]["label"] is None
        now = time.time()
        attach(archive, original["id"], "functional_pass", "a"*64, "b"*64, "c"*64, now, now, integrity_confirmed=True)
        projected, = prepared(archive)["rows"]
        assert projected["label"]["verdict"] == "functional_pass"
        assert projected["provenance"] == "observational"
        assert all(a["provider_confirmed"] is None for a in original["record"]["attempts"])


@pytest.mark.parametrize(("mode", "final", "projected"), [
    (None, "done", "completed"),
    ("review-failure", "failed", "infrastructure_failure"),
])
async def test_collection_equivalent_rules_dispatch_across_independent_stores(rules, tmp_path, mode, final, projected,
                                                                           monkeypatch):
    from contextlib import closing

    from orch import evidence_db
    from orch import store as store_module
    from orch.evidence_archive import Archive
    from orch.evidence_collection import observations, prepared
    from orch.store import Store

    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A)
    scenario(binary, tasks=1, mode=mode)
    path = tmp_path / "archive"
    with Archive(path, initialize="observational"):
        pass
    cfg = replace(cfg, profiles=[A], agents=1, codex_request_profiles=(A,), checks=["true"], require_checks=True)
    traces = []
    for n, archive_path in enumerate((None, path, path)):
        db = tmp_path / f"fresh-{n}.db"
        offset = len(calls(binary))
        with monkeypatch.context() as patch:
            patch.setattr(store_module, "SCHEMA_VERSION", 4)
            Store(db).close()
        if n == 2:
            Store(db, existing_only=True).close()
        with closing(Store(db, migrate_evidence=False)) as store:
            assert store.schema_version() == (5 if n == 2 else 4)
            sup = Supervisor(replace(cfg, db_path=db, evidence_archive=archive_path,
                                     evidence_db=db if n == 2 else None), store)
            rid = await sup.run("same fixture plan request")
            assert rid == 1 and sup.phase == final
            run = store.run(rid)
            if n == 2:
                row, = evidence_db.query(store.conn)
                assert row["local_run_id"] == rid
                assert row["outcome"] == projected
            decisions = [store.routing_decision(a["routing_decision_id"]) for a in store.attempts(rid)]
            traces.append({
                "calls": [(c["role"], c["model"], c["effort"]) for c in calls(binary)[offset:]],
                "run": [run[k] for k in ("status", "topology", "workspace", "budget_stop")],
                "tasks": [tuple(t[k] for k in ("key", "depends_on", "status", "attempts")) for t in store.tasks(rid)],
                "attempts": [tuple(a[k] for k in ("role", "agent", "backend", "model", "effort", "status", "retry_reason",
                                                 "merge_status")) for a in store.attempts(rid)],
                "checks": [(c["kind"], c["passed"]) for c in store.checks(rid)],
                "reservations": [d["reservation"] for d in decisions],
            })
    assert traces[0] == traces[1] == traces[2]
    with Archive(path) as archive:
        docs = list(observations(archive))
        assert len(docs) == 2 and all(d["record"]["status"] == final for d in docs)
        rows = prepared(archive)["rows"]
        assert len(rows) == 2
        assert len({r["source"] for r in rows}) == 1
        assert len({r["original_id"] for r in rows}) == 2
        assert all(r["execution"] == projected and r["label"] is None for r in rows)


async def test_exploration_observer_settings_do_not_split_requested_cohorts(rules, store, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from test_exploration import SAFETY

    from orch import (
        evidence_collection,
        exploration,
        exploration_shadow,
        materialised,
        requested_calibration,
        requested_evidence,
        supervisor,
    )
    from orch.calibration import digest
    from orch.evidence_archive import Archive
    from orch.export import rows
    from orch.planner import parse_plan
    from orch.store import Store

    cfg, snapshot, binary = rules
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    archive_path, evidence_db = tmp_path / "p2-archive", tmp_path / "p2-evidence.db"
    Store(evidence_db).close()
    with Archive(archive_path, initialize="observational"):
        pass
    cfg = replace(cfg, evidence_archive=archive_path, evidence_db=evidence_db)
    monkeypatch.setattr(supervisor.gitutil, "orch_commit", lambda: "b" * 40)
    goal = "fixture plan request"
    task, = parse_plan(json.dumps({"tasks": [{"id": "t1", "title": "Task 1", "prompt": "Synthetic",
                                            "type": "code", "difficulty": "easy", "size": "small"}]}), 20)
    binding = exploration_shadow.task_binding(goal, task, cfg.cwd)
    worker_ids, advice, traces, native = [], [], [], []
    legacy_rows = []
    for index, (epsilon, proposed) in enumerate(((None, None), (.1, A), (.1, B), (.2, B), (None, None)), 1):
        raw_uid = f"disposable-protocol-{index}"
        monkeypatch.setattr(evidence_collection, "uuid4", lambda raw_uid=raw_uid: SimpleNamespace(hex=raw_uid))
        next_decision = store.conn.execute("SELECT COALESCE(MAX(id), 0) + 2 FROM routing_decisions").fetchone()[0]
        selection = None
        if epsilon is not None:
            identity = {"execution_uid": digest(raw_uid), "run_id": index, "sequence_no": 2, "id": next_decision}
            dist = {"effective_epsilon": str(epsilon)}
            pool = {"baseline_candidate": A.spec, "eligible_alternatives": [B.spec]}
            # Use disjoint seed ranges and target both proposal outcomes.
            seed = next(seed for seed in range(index * 100, index * 100 + 100)
                        if exploration._sample(pool, dist, exploration._random_input(identity, seed))[1] == proposed.spec)
            selection = exploration_shadow.Selection(
                exploration.Config(enabled=True, epsilon=epsilon, seed=seed, allow_profiles=(B.spec,)),
                {binding: SAFETY},
            )
        before = len(calls(binary))
        sup = Supervisor(replace(cfg, exploration_shadow=selection, max_attempts=2 if index == 5 else 1), store)
        run = await sup.run(goal)
        assert run == index and sup.phase == "done", list(sup.logs)
        traces.append([(call["role"], call["model"], call["effort"]) for call in calls(binary)[before:]])
        worker, = [attempt for attempt in store.attempts(run) if attempt["role"] == "worker"]
        decision = store.routing_decision(worker["routing_decision_id"])
        worker_ids.append((decision["task_id"], decision["id"], worker["id"]))
        checked = exploration_shadow.checked_advice(decision)
        if proposed:
            assert checked["proposal"]["proposal_candidate"] == proposed.spec
            assert checked["actual_action_propensity"] is None
            assert exploration.replay(checked["proposal"]) == checked["proposal"]
            advice.append(checked)
        else:
            assert checked is None
        obs = capture_request(store, run)["rows"][0]
        native.append(obs)
        assert requested_calibration.compatible_profile(obs)["effort"] == A.effort
        assert requested_calibration.compatible_profile(obs)["model"] == A.model

        if proposed:
            # Capture the same finalized run with the previous public config keys.
            # This exercises the real projection and cohort grouping with the old
            # metadata layout, without publishing or changing a sealed observation.
            saved = json.loads(store.run(run)["config_json"])
            legacy = {k.removeprefix("_") if k.startswith("_exploration_shadow_") else k: v
                      for k, v in saved.items()}
            legacy["exploration_shadow_enabled"] = True
            store.conn.execute("SAVEPOINT legacy_configuration")
            try:
                store.conn.execute("UPDATE runs SET config_json=? WHERE id=?", (json.dumps(legacy), run))
                legacy_rows.append(capture_request(store, run)["rows"][0])
                assert exploration_shadow.checked_advice(store.routing_decision(decision["id"])) == checked
            finally:
                store.conn.execute("ROLLBACK TO legacy_configuration")
                store.conn.execute("RELEASE legacy_configuration")

    assert len({a["execution_uid"] for a in advice}) == 3
    assert all(len(set(column)) == 5 for column in zip(*worker_ids))
    assert all(trace == traces[0] for trace in traces)
    assert len({row["scope"]["protocol"] for row in native[:4]}) == 1
    assert native[4]["scope"]["protocol"] != native[0]["scope"]["protocol"]
    assert len({row["id"] for row in native}) == 5
    cutoff = time.time()

    def cohort_sizes(cohorts):
        return sorted(c["observations"] for c in cohorts if c["key"]["group"] == "requested_profile")

    old = requested_calibration.report(requested_evidence.artifact([native[0], *legacy_rows]), cutoff=cutoff)
    assert cohort_sizes(old["cohorts"]) == [1, 1, 1, 1]
    with Archive(archive_path) as archive:
        prepared = evidence_collection.prepared(archive)
        sealed = list(evidence_collection.observations(archive))
    assert len(prepared["rows"]) == len({doc["id"] for doc in sealed}) == len({doc["uid"] for doc in sealed}) == 5
    assert {doc["record"]["run_id"]: doc["requested"]["scope"]["protocol"] for doc in sealed} == {
        index: row["scope"]["protocol"] for index, row in enumerate(native, 1)
    }
    report = requested_calibration.report(prepared, cutoff=cutoff)
    assert report["training_rows"] == 5
    assert cohort_sizes(report["cohorts"]) == [1, 4]
    frozen = materialised.prepare(evidence_db, cutoff)
    assert {doc["id"] for doc, _ in frozen["records"]} == {doc["id"] for doc in sealed}
    material = materialised.generate(frozen, implementation="b" * 40, cutoff=cutoff)
    assert cohort_sizes(material["estimates"].values()) == [1, 4]
    assert not material["live_eligible"]

    exported = [row for row in rows(store) if row["role"] == "worker"]
    assert len(exported) == 5
    assert all(row["export_format_version"] == 6 and (row["model"], row["effort"]) == (A.model, A.effort)
               and "proposal_propensity" not in row for row in exported)


@pytest.fixture
def reviewed_runtime(rules, monkeypatch):
    from hashlib import sha256

    _, _, binary = rules
    contract = replace(codex_capability.CONTRACTS["0.174.0"],
                       binary_sha256=sha256(binary.read_bytes()).hexdigest())
    monkeypatch.setitem(codex_capability.CONTRACTS, "0.174.0", contract)
    scenario(binary, version="0.174.0", tasks=1)
    return contract


@pytest.mark.parametrize(("version", "reason"), [
    ("0.173.0", "codex_verification_version_unsupported"),
    ("0.175.0", "codex_verification_version_unsupported"),
    ("0.177.4", "codex_runtime_binary_unreviewed"),
    ("0.174.0", "codex_runtime_binary_unreviewed"),
])
def test_runtime_advertisement_does_not_grant_execution(rules, version, reason):
    cfg, _, binary = rules
    scenario(binary, version=version)
    cap = codex_capability.inspect(cfg)
    assert cap.flags == codex_capability.EXEC_FLAGS
    assert cap.reason == reason
    assert not cap.public()["contract_gate_passed"] and not calls(binary)


def test_managed_configuration_still_rejected(rules, reviewed_runtime, monkeypatch, tmp_path):
    cfg, _, binary = rules
    marker = tmp_path / ".codex"
    marker.write_text("private fixture content")
    monkeypatch.setattr(codex_capability, "VERIFICATION_ANCESTOR_CONFIG", (marker,))
    report = codex_capability.inspect(cfg).public()
    assert report["verification_support"] == "codex_managed_configuration_unverified"
    assert report["runtime_contract"] == reviewed_runtime.identifier
    assert report["configuration_blockers"] == [str(marker)]
    assert "private fixture" not in json.dumps(report) and not calls(binary)


def test_config_protocol_disagreement_fails_closed(rules, reviewed_runtime):
    cfg, _, binary = rules
    scenario(binary, version="0.174.0", config_override={"approval_policy": "private fixture value"})
    cap = codex_capability.inspect(cfg)
    assert cap.reason == "codex_runtime_configuration_contract_unverified"
    assert cap.public()["binary_sha256"] == reviewed_runtime.binary_sha256
    assert "private fixture" not in json.dumps(cap.public()) and not calls(binary)


async def test_new_runtime_requires_scoped_qualification(store, rules, reviewed_runtime, saved_login, monkeypatch):
    cfg, snapshot, binary = rules
    cfg = replace(cfg, profiles=[A], agents=1, codex_request_profiles=(A,), codex_auth="subscription")
    cap = codex_capability.inspect(cfg)
    assert cap.protocol_status == "reviewed_schema_and_local_configuration_checked"
    assert cap.public()["supported_scopes"] == ["shared-edit"]
    with pytest.raises(RoutingUnavailable, match="scope_unsupported"):
        codex_account.resolve(cfg, cap, "api-key")
    sup = Supervisor(cfg, store)
    await sup.run("fixture plan request")
    assert sup.phase == "failed"
    for qualifier, estimate, reason in [(None, .01, "qualification_confirmation_required"),
                                        ("wrong", .01, "qualification_confirmation_required"),
                                        (reviewed_runtime.identifier, None, "positive_attempt_estimate_required")]:
        with pytest.raises(RoutingUnavailable, match=reason):
            await attestations.verify_shared(cfg, snapshot, A, estimate, confirm=True,
                                             authentication="subscription", qualify_runtime=qualifier)
    assert not calls(binary)
    receipt = await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True,
                                               authentication="subscription",
                                               qualify_runtime=reviewed_runtime.identifier)
    sup = Supervisor(cfg, store)
    rid = await sup.run("fixture plan request")
    assert sup.phase == "done", list(sup.logs)
    assert [call["role"] for call in calls(binary)] == ["verify", "planner", "worker", "reviewer"]
    for attempt in store.attempts(rid):
        decision = store.routing_decision(attempt["routing_decision_id"])
        assert decision["actual"]["model_resolved"] is None
        assert decision["actual"]["codex_request"]["requested"] == decision["actual"]["codex_request"]["locally_confirmed"]
    changed = replace(reviewed_runtime, identifier="fixture-revised-contract")
    monkeypatch.setitem(codex_capability.CONTRACTS, "0.174.0", changed)
    cap = codex_capability.inspect(cfg)
    invocation = codex_rules.Invocation(cap, codex_account.resolve(cfg, cap, "subscription"))
    check = attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())
    assert check["status"] == "attestation_invocation_changed"
    assert check["receipt"] == receipt
    assert check["context_changes"] == ["invocation_configuration"]


@pytest.mark.parametrize(("mode", "rejection"), [("unknown-event", "unknown_event"),
                                                  ("wrong-order", "invalid_order"),
                                                  ("missing-usage", "invalid_terminal_usage")])
async def test_stream_rejection_diagnostics_are_bounded_and_sanitised(rules, mode, rejection):
    cfg, snapshot, binary = rules
    scenario(binary, mode=mode)
    report = codex_rules.verification_diagnostics()
    with pytest.raises(RoutingUnavailable, match="codex_verification_"):
        await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True,
                                         authentication="api-key", diagnostics=report)
    assert report["runtime_contract"] == "codex-0.172.0-v1"
    assert report["checks"]["structured_stream_valid"] is False
    event = report["observations"]["stream_rejection"]
    expected_type = {"unknown_event": "unknown", "invalid_order": "turn.started",
                     "invalid_terminal_usage": "turn.completed"}
    assert event == {"category": rejection, "position": event["position"], "stage": 2,
                     "event_type": expected_type[rejection], "item_type": None, "root_attributed": None}
    assert 0 < event["position"] < 20
    assert "private-" not in json.dumps(report)



async def test_new_runtime_rejects_unknown_item_with_valid_proof(rules, reviewed_runtime, saved_login):
    cfg, snapshot, binary = rules
    scenario(binary, version="0.174.0", mode="unknown-item")
    report = codex_rules.verification_diagnostics()
    with pytest.raises(RoutingUnavailable, match="codex_verification_stream_invalid"):
        await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True, authentication="subscription",
                                         diagnostics=report, qualify_runtime=reviewed_runtime.identifier)
    assert report["checks"]["proof_content_match"] and report["checks"]["reply_match"]
    assert report["observations"]["stream_rejection"]["category"] == "unknown_item_type"
    assert "private-item" not in json.dumps(report)
    assert report["observations"]["stream_rejection"]["item_type"] == "unknown"
    cap = codex_capability.inspect(cfg)
    invocation = codex_rules.Invocation(cap, codex_account.resolve(cfg, cap, "subscription"))
    assert attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())["status"] == "attestation_missing"


@pytest.mark.parametrize("change", ["missing_origin", "managed_origin", "shell_extra", "platform"])
def test_reviewed_runtime_rejects_unqualified_configuration(rules, reviewed_runtime, monkeypatch, change):
    cfg, _, binary = rules
    options = {}
    if change == "missing_origin":
        options["origin_override"] = {"model_provider": None}
    elif change == "managed_origin":
        options["origin_override"] = {"approval_policy": {"name": {"type": "systemConfig",
                                                                   "path": "private-config-path"}}}
    elif change == "shell_extra":
        options["config_override"] = {"shell_environment_policy": {"inherit": "none",
                                                                     "set": {"private-value": "hidden"}}}
    else:
        monkeypatch.setattr(codex_capability.platform, "machine", lambda: "aarch64")
    scenario(binary, version="0.174.0", **options)
    cap = codex_capability.inspect(cfg)
    expected = ("codex_runtime_platform_unsupported" if change == "platform"
                else "codex_runtime_configuration_contract_unverified")
    assert cap.reason == expected
    assert "private-" not in json.dumps(cap.public())
    assert not calls(binary)


@pytest.mark.parametrize("change", ["path", "symlink", "binary", "late_project_marker"])
def test_reviewed_runtime_rechecks_selection_and_workspace_before_spawn(rules, reviewed_runtime,
                                                                         saved_login, tmp_path, monkeypatch, change):
    cfg, _, binary = rules
    alternative_dir = tmp_path / "another-bin"
    alternative_dir.mkdir()
    alternative = alternative_dir / binary.name
    shutil.copy2(binary, alternative)
    alias = tmp_path / "selected-codex"
    alias.symlink_to(binary)
    cfg = replace(cfg, codex_bin=binary.name if change == "path" else str(alias))
    monkeypatch.setenv("PATH", f"{binary.parent}:/usr/bin:/bin")
    cap = codex_capability.inspect(cfg)
    assert cap.reason == "supported" and cap.path == binary
    invocation = codex_rules.Invocation(cap, codex_account.resolve(cfg, cap, "subscription"))
    root = tmp_path / "launch"
    root.mkdir()

    def late_change():
        (cfg.cwd / ".codex").mkdir()

    backend = codex_rules.Backend(cfg, invocation, root, cfg.cwd,
                                  before_launch=late_change if change == "late_project_marker" else None)
    if change == "path":
        monkeypatch.setenv("PATH", f"{alternative_dir}:/usr/bin:/bin")
    elif change == "symlink":
        alias.unlink()
        alias.symlink_to(alternative)
    elif change == "binary":
        binary.write_bytes(binary.read_bytes() + b"\n")
    reason = "project_configuration_unverified" if change == "late_project_marker" else "invocation_context_changed"
    with pytest.raises(RoutingUnavailable, match=reason):
        backend.command("disposable launch", A)
    assert not calls(binary) and not calls(alternative)


@pytest.mark.parametrize(("mode", "category"), [("unknown-then-malformed", "unknown_event"),
                                                ("malformed", "invalid_jsonl"),
                                                ("oversized", "structured_line_too_long"),
                                                ("foreign-tool", "item_thread_mismatch")])
async def test_diagnostics_keep_first_safe_failure(rules, reviewed_runtime, saved_login, monkeypatch, mode, category):
    from orch import agents

    cfg, snapshot, binary = rules
    monkeypatch.setattr(agents, "STREAM_LIMIT", 64 * 1024)
    scenario(binary, version="0.174.0", mode=mode)
    report = codex_rules.verification_diagnostics()
    with pytest.raises(RoutingUnavailable, match="codex_verification_"):
        await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True, authentication="subscription",
                                         diagnostics=report, qualify_runtime=reviewed_runtime.identifier)
    assert report["checks"]["structured_stream_valid"] is False
    info = report["observations"]["stream_rejection"]
    assert info["category"] == category and 2 < info["position"] < 20 and info["stage"] == 2
    if mode == "foreign-tool":
        assert info["item_type"] == "file_change" and info["root_attributed"] is False
    assert "private-" not in json.dumps(report)


@pytest.mark.parametrize(("mode", "failure"), [("pre-turn-warning", "code_mode_unavailable"),
                                               ("failed-command", "nonzero_exit")])
async def test_tool_failure_diagnostics_preserve_proof_and_rejection(rules, mode, failure):
    cfg, snapshot, binary = rules
    scenario(binary, mode=mode)
    report = codex_rules.verification_diagnostics()
    if mode == "pre-turn-warning":
        with pytest.raises(RoutingUnavailable, match="codex_verification_stream_invalid"):
            await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True,
                                             authentication="api-key", diagnostics=report)
    else:
        receipt = await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True,
                                                    authentication="api-key", diagnostics=report)
        assert receipt["verified_request"]["provenance"]["edit"] == "fresh_workspace_challenge"
    assert report["checks"]["proof_content_match"] and report["checks"]["root_session_valid"]
    observations = report["observations"]
    assert observations["edit_event_seen"] is True and observations["first_tool_failure"] == failure
    if mode == "pre-turn-warning":
        assert observations["stream_rejection"] == {
            "category": "invalid_order", "event_type": "item.completed", "item_type": "error",
            "position": 2, "stage": 1, "root_attributed": None,
        }
    assert "private-" not in json.dumps(report)


async def test_new_runtime_does_not_spend_verification_when_registry_has_no_quote(rules, reviewed_runtime, saved_login):
    cfg, snapshot, binary = rules
    unpriced = snapshot.as_dict()
    unpriced["models"][0]["pricing"] = []
    snapshot = registry.parse(unpriced)
    preflight = attestations.profile_preflight(cfg, snapshot, A, time.time())
    assert preflight["registry_status"] == "codex_requested_profile_listed"
    assert preflight["planning_quote_usd"] is None
    with pytest.raises(RoutingUnavailable, match="codex_api_equivalent_rate_unknown"):
        await attestations.verify_shared(cfg, snapshot, A, .01, confirm=True, authentication="subscription",
                                         qualify_runtime=reviewed_runtime.identifier)
    assert not calls(binary)
