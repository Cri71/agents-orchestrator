"""Observe decisions without affecting actual task dispatch or invocation."""

import asyncio
import json
import random
import sqlite3
import time
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from orch import registry, supervisor
from orch.admission import BudgetState, CostEvidence, RequiredReserves
from orch.cli import main
from orch.eligibility import Environment, LocalEvidence, LocalScope, Requirement, TaskRequirements
from orch.profiles import AgentProfile
from orch.ranking import MetricEvidence, RankingEvidence
from orch.router import ShadowRouter, recommend, replay_ranking
from orch.scheduler import Prediction
from orch.store import Store

A = AgentProfile("claude", "candidate-a")
B = AgentProfile("claude", "candidate-b", "medium")


def catalog(status="active"):
    data = registry.load().as_dict()
    template = registry.load()
    for profile in (A, B):
        model = template.find("anthropic/claude-opus-5-5")
        model.update(model_id=profile.model, backends={"claude": True})
        model["lifecycle"]["status"] = status
        model["reasoning_efforts"] = ["medium"]
        model["evidence"].update({"/backends": ["fake-local"],
                                  "/lifecycle/status": ["anthropic-overview"],
                                  "/reasoning_efforts": ["anthropic-overview"]})
        data["models"].append(model)
    data["sources"].append({
        "id": "fake-local", "kind": "local", "reference": "synthetic test",
        "scope": "fixture", "verified_at": data["generated_at"], "summary": "fake support",
    })
    return registry.parse(data)


def verified_environment():
    scope = LocalScope("claude", "fixture", "9.8.7", "edit-sandbox", "shared")
    evidence = tuple(LocalEvidence(
        ("anthropic", profile.model, None), scope, 100, f"local:{profile.model}",
        available=True, capabilities=(("text_input", True), ("text_output", True)),
        efforts=("medium",),
    ) for profile in (A, B))
    return {"claude": Environment(10, scope, "9.8.7", "edit-sandbox", "shared", evidence=evidence)}


def test_candidates_preserve_unknowns_and_distinguish_evidence(cfg):
    profiles = [AgentProfile("claude"), AgentProfile("claude", "missing"),
                AgentProfile("codex", A.model), A]
    record = ShadowRouter(catalog(), cfg).observe(profiles, None, None, {})
    default, missing, other_backend, known = record["candidates"]
    assert "cli_default_identity_unknown" in default["reasons"]
    assert "model_not_in_registry" in missing["reasons"]
    assert other_backend["eligibility"] == "ineligible"
    assert known["binding"]["api_list_pricing_known"] is None
    assert known["binding"]["version"] is None
    assert known["binding"]["provider_capabilities"]["image_input"] is True
    assert "availability" in known["constraint_evaluation"]["unknown_evidence"]
    assert record["abstained"]
    verified = ShadowRouter(catalog(), cfg).observe([A], None, None, {},
                                                   environments=verified_environment())
    assert verified["recommendation"]["model"] == A.model


@pytest.mark.parametrize("context", [
    {"cli_versions": {"claude": "different"}},
    {"permission_profile": "commands"},
    {"workspace": "worktree"},
    {"read_only": True},
    {"evaluated_at": 100},
])
def test_supplied_evidence_cannot_override_invocation_scope(cfg, context):
    decision = ShadowRouter(catalog(), cfg).observe([A], None, None, context,
                                                   environments=verified_environment())
    assert decision["abstained"]
    assert "availability" in decision["candidates"][0]["constraint_evaluation"]["unknown_evidence"]


def test_supplied_evidence_cannot_override_passthrough(cfg):
    cfg.claude_args = ["--fixture"]
    decision = ShadowRouter(catalog(), cfg).observe([A], None, None, {},
                                                   environments=verified_environment())
    assert decision["abstained"]
    assert "cli_passthrough_unverified" in decision["candidates"][0]["reasons"]


def test_shadow_honors_explicit_strict_billing_basis(cfg):
    router = ShadowRouter(catalog(), cfg)
    requirements = TaskRequirements(
        role=Requirement("worker", "task_metadata"),
        budget_basis=Requirement("strict_billing", "explicit"),
    )
    decision = router.observe(
        [A], None, None, {}, requirements=requirements, environments=verified_environment(),
        budget=BudgetState(10, 0, 0), estimates={A: CostEvidence(1, "estimate", "fixture")},
    )
    assert decision["abstained"] and decision["reason"] == "budget_blocks_candidates"
    assert "billing_bound_unsupported" in decision["candidates"][0]["budget_admission"]["reasons"]
    assert decision["policy"]["budget_admission"]["basis"] == "strict_billing"
    assert decision["policy_hash"] != router.policy_hash


@pytest.mark.parametrize("mode", ["low", "medium", "high"])
def test_prediction_rank_replays_and_cold_start_is_canonical(cfg, mode):
    cfg.mode = mode

    def predict(profile, *_):
        return Prediction(ms=100 if profile == B else 500, tokens=None,
                          cost=.02 if profile == B else .06, success=.9,
                          quality=.9 if profile == B else .8, n=6, source="local", quality_se=.03)

    router = ShadowRouter(catalog(), cfg)
    model = SimpleNamespace(bundle=None, predict=predict)
    evidence = {p: RankingEvidence(latency_ms=(
        MetricEvidence(predict(p).ms, "verified-fixture-cohort", "fixture-duration"),
    )) for p in (A, B)}
    decision = router.observe([A, B], None, model, {}, environments=verified_environment(),
                              ranking_evidence=evidence)
    assert decision["recommendation"]["model"] == B.model
    assert [c["rank"] for c in decision["candidates"]] == [2, 1]
    assert recommend(json.loads(json.dumps(decision))["candidates"], decision["policy"]) == (
        decision["recommendation"], "latency_ms")
    legacy_policy = {k: v for k, v in decision["policy"].items() if k != "ranking_policy"}
    assert recommend(decision["candidates"], legacy_policy) == (
        decision["recommendation"], "mode_prediction_rank")
    model.predict = lambda profile, *args: replace(predict(profile, *args), n=0, source="bundled")
    cold = router.observe([B, A], None, model, {}, environments=verified_environment())
    assert cold["recommendation"]["model"] == A.model and cold["reason"] == "canonical_identity"
    assert cold["ranking"]["confidence"] == "reduced"
    assert recommend(cold["candidates"], legacy_policy)[0]["model"] == B.model


def test_cost_ranking_uses_admitted_quotes_and_replays_all_evidence(cfg):
    cfg.ranking_policy = "cost"
    snapshot = catalog()
    state = BudgetState(10, 0, 0)
    estimates = {
        profile: CostEvidence(amount, "estimate", "fixture", "shared-pricing", "shared-cohort")
        for profile, amount in ((A, 2), (B, 1))
    }
    router = ShadowRouter(snapshot, cfg)
    decision = router.observe([A, B], None, None, {}, environments=verified_environment(),
                              budget=state, estimates=estimates)
    saved = json.loads(json.dumps(decision))
    replayed = replay_ranking(saved["candidates"], saved["policy"])
    assert json.loads(json.dumps(asdict(replayed))) == saved["ranking"]
    assert saved["ranking"]["registry_hash"] == snapshot.content_hash
    assert saved["reason"] == "cost_usd"
    assert saved["recommendation"]["model"] == B.model
    assert set(saved["ranking"]["ordered"][0]["admission_evidence_refs"]) >= {
        f"local:{B.model}", "shared-cohort", "shared-pricing",
    }
    estimates[B] = replace(estimates[B], price_reference=None)
    incomplete = router.observe([B, A], None, None, {}, environments=verified_environment(),
                                budget=state, estimates=estimates)
    assert ("cost_usd", "missing") in incomplete["ranking"]["omitted_dimensions"]
    assert incomplete["recommendation"]["model"] == A.model


def test_prediction_exception_abstains(cfg):
    def broken(*args):
        raise RuntimeError("fixture")
    record = ShadowRouter(catalog(), cfg).observe([A], None,
                                                  SimpleNamespace(bundle=None, predict=broken), {})
    assert record["reason"] == "prediction_error"
    assert record["candidates"][0]["prediction"] is None


@pytest.mark.parametrize("scheduler", ["shadow", "live"])
@pytest.mark.parametrize("scoped", [False, True])
async def test_off_and_shadow_execute_identically(cfg, tmp_path, monkeypatch, scheduler, scoped):
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t1")
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [
        {"id": "t1", "prompt": "one", "type": "code", "difficulty": "easy", "size": "s"},
        {"id": "t2", "prompt": "two"},
        {"id": "t3", "prompt": "three", "depends_on": ["t1", "t2"]},
    ]}))
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(time=lambda: 10, strftime=time.strftime))
    scheduler_class = supervisor.Scheduler
    monkeypatch.setattr(supervisor, "Scheduler",
                        lambda *args: scheduler_class(*args, rng=random.Random(7)))
    started = []
    true_agent = supervisor.run_agent
    second_settled = asyncio.Event()
    settle = supervisor.Supervisor._settle

    def settled(self, task, slot, result):
        settle(self, task, slot, result)
        if task.key == "t2":
            second_settled.set()

    async def agent(backend, profile, prompt, cwd, timeout, stall, on_event, read_only=False):
        started.append(backend.command(prompt, profile, read_only))
        if "Your task (t1:" in prompt:
            await second_settled.wait()
        result = await true_agent(backend, profile, prompt, cwd, timeout, stall, on_event, read_only)
        result.wall_ms = 100
        return result

    monkeypatch.setattr(supervisor, "run_agent", agent)
    monkeypatch.setattr(supervisor.Supervisor, "_settle", settled)
    if scoped:
        observe = ShadowRouter.observe

        def observe_with_fixture(router, *args, **kwargs):
            return observe(router, *args, environments=verified_environment(), **kwargs)

        monkeypatch.setattr(ShadowRouter, "observe", observe_with_fixture)
        monkeypatch.setattr(supervisor.Supervisor, "_attempt_cost",
                            lambda *args: (.1, "local p90"))
    cfg.profiles, cfg.agents = [A, B], 2
    cfg.planner = cfg.reviewer = A
    cfg.scheduler, cfg.explore, cfg.max_cost = scheduler, 0, 20
    registry_path = tmp_path / "catalog.json"
    snapshot = catalog()
    registry_path.write_text(snapshot.payload)
    from orch.cold_start import DEFAULT

    outcomes = []
    for mode in ("off", "shadow", "cold-start"):
        started.clear()
        second_settled.clear()
        root = tmp_path / mode
        root.mkdir()
        monkeypatch.setenv("FAKE_STATE_DIR", str(root))
        db = Store(root / "db.sqlite")
        sup = supervisor.Supervisor(replace(cfg, cwd=root, router="off" if mode == "off" else "shadow",
                                            cold_start=DEFAULT if mode == "cold-start" else None,
                                            registry_path=registry_path if mode != "off" else None),
                                    db)
        try:
            run = await asyncio.wait_for(sup.run("synthetic"), 10)
            attempts = db.attempts(run)
            assert sup.phase == "done"
            outcomes.append((
                started.copy(), sup.final_output,
                [{k: a[k] for k in ("task_key", "role", "agent", "backend", "model", "effort",
                                    "status", "retry_reason", "model_resolved")} for a in attempts],
                [(t["key"], t["status"], t["output"]) for t in db.tasks(run)],
                (sup.spent, sup.unknown_cost_attempts, sup.budget_stop),
            ))
            assert any(a["retry_reason"] == "failed" for a in attempts)
            assert any("--effort" in argv and "medium" in argv for argv in started)
            assert (db.run(run)["registry_snapshot_id"] is None) == (mode == "off")
            if mode == "off":
                assert all(a["routing_decision_id"] is None for a in attempts)
                continue
            decisions = [db.routing_decision(a["routing_decision_id"]) for a in attempts]
            assert {d["role"] for d in decisions} == {"planner", "worker", "reviewer"}
            assert [d["sequence_no"] for d in decisions] == list(range(1, len(attempts) + 1))
            if scoped:
                assert any(d["matches_requested_profile"] is False for d in decisions)
            else:
                assert all(d["abstained"] and d["matches_requested_profile"] is None for d in decisions)
            for a, d in zip(attempts, decisions):
                assert (d["task_id"], d["actual"]["attempt_id"]) == (a["task_id"], a["id"])
                assert d["actual"]["model_resolved"] == a["model_resolved"]
                assert d["registry_hash"] == snapshot.content_hash
                assert d["context"]["budget"]["max_cost"] == 20
                assert d["candidates"][0]["budget_admission"]["status"] == (
                    "admitted" if scoped else "insufficient_evidence")
                assert d["router_version"] == 3
                assert ("cold_start" in d) == (mode == "cold-start" and d["role"] == "worker")
                if "cold_start" in d:
                    assert d["cold_start"]["dispatch_changed"] is False
                assert d["ranking"]["registry_hash"] == snapshot.content_hash
                assert all(c["budget_admission"]["status"] == "admitted"
                           and c["eligibility"] == "eligible"
                           for c in d["candidates"] if c["rank"] is not None)
                assert "synthetic" not in json.dumps(d)
                assert recommend(d["candidates"], d["policy"]) == (d["recommendation"], d["reason"])
        finally:
            db.close()
    assert outcomes[0] == outcomes[1] == outcomes[2]


async def test_retirement_changes_only_new_recommendations(cfg, store):
    cfg.router, cfg.registry_path = "shadow", cfg.cwd / "catalog.json"
    cfg.profiles, cfg.planner, cfg.reviewer = [A], A, A
    old = catalog()
    cfg.registry_path.write_text(old.payload)
    first = await supervisor.Supervisor(cfg, store).run("g")
    decision_id = store.attempts(first)[0]["routing_decision_id"]
    before = store.routing_decision(decision_id)
    cfg.registry_path.write_text(catalog("retired").payload)
    second = await supervisor.Supervisor(cfg, store).run("g")
    after = store.routing_decision(store.attempts(second)[0]["routing_decision_id"])
    assert before["abstained"] and "model_retired" not in before["candidates"][0]["reasons"]
    assert "model_retired" in after["candidates"][0]["reasons"]
    assert after["abstained"] and after["actual"]["model"] == A.model
    assert before["registry_hash"] != after["registry_hash"]
    assert store.routing_decision(decision_id) == before


async def test_invalid_registry_and_planner_fallback_create_observations(cfg, store, monkeypatch):
    cfg.router, cfg.registry_path = "shadow", cfg.cwd / "bad.json"
    cfg.registry_path.write_text("invalid")
    monkeypatch.setenv("FAKE_PLAN", "not JSON")
    sup = supervisor.Supervisor(cfg, store)
    run = await sup.run("g")
    assert sup.phase == "done"
    assert store.run(run)["registry_snapshot_id"] is None
    attempts = store.attempts(run)
    assert [a["role"] for a in attempts] == ["planner", "planner", "worker", "reviewer"]
    for a in attempts:
        d = store.routing_decision(a["routing_decision_id"])
        assert d["abstained"] and d["registry_hash"] is None
        assert "registry_unavailable" in d["candidates"][0]["reasons"]
    assert attempts[0]["task_id"] is attempts[1]["task_id"] is None


async def test_shadow_preserves_budget_stop_and_skipped_review(cfg, monkeypatch):
    cfg.max_cost = 0.025
    cfg.agents = 1
    monkeypatch.setattr(supervisor.Supervisor, "_attempt_cost",
                        lambda *args: (0.01, "fixture"))
    outcomes = []
    for mode in ("off", "shadow"):
        with_store = Store(":memory:")
        try:
            sup = supervisor.Supervisor(replace(cfg, router=mode), with_store)
            run = await sup.run("g")
            outcomes.append((sup.phase, sup.budget_stop, sup.review_skipped_for_budget,
                             [(a["role"], a["model"], a["status"])
                              for a in with_store.attempts(run)],
                             [t["status"] for t in with_store.tasks(run)]))
        finally:
            with_store.close()
    assert outcomes[0] == outcomes[1]
    assert outcomes[0][0] == "partial"
    assert outcomes[0][2] is True
    assert [a[0] for a in outcomes[0][3]] == ["planner", "worker"]


async def test_decision_transaction_failure_keeps_attempt(cfg, store):
    cfg.router = "shadow"
    # Force the second write to fail only when a decision is linked.
    store.conn.executescript("""CREATE TRIGGER fail_link BEFORE INSERT ON attempts
        WHEN NEW.routing_decision_id IS NOT NULL BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
    sup = supervisor.Supervisor(cfg, store)
    run = await sup.run("g")
    assert sup.phase == "done"
    assert store.conn.execute("SELECT COUNT(*) FROM routing_decisions").fetchone()[0] == 0
    assert all(a["routing_decision_id"] is None for a in store.attempts(run))
    assert any("shadow decision write failed" in line for line in sup.logs)


@pytest.mark.parametrize("adaptive", [False, True])
async def test_cancellation_during_check_keeps_decision_with_its_attempt(cfg, store, monkeypatch, adaptive):
    cfg.router, cfg.checks = "shadow", ["fixture"]
    if adaptive:
        cfg.adaptive_policy = "balanced"
    both_entered = asyncio.Event()
    checks_started = 0

    async def check(*args):
        nonlocal checks_started
        checks_started += 1
        if checks_started == 2:
            both_entered.set()
        await asyncio.wait_for(asyncio.Future(), timeout=5)

    monkeypatch.setattr(supervisor, "run_check", check)
    sup = supervisor.Supervisor(cfg, store)
    running = asyncio.create_task(sup.run("g"))
    # The fake planner starts two workers. Cancel while both are in checks,
    # rather than racing the other worker's asyncio subprocess read on 3.10.
    await asyncio.wait_for(both_entered.wait(), 5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    workers = [a for a in store.attempts(sup.run_id) if a["role"] == "worker"]
    assert len(workers) == 2
    assert len({a["routing_decision_id"] for a in workers}) == len(workers)
    for a in workers:
        d = store.routing_decision(a["routing_decision_id"])
        assert (d["task_id"], d["actual"]["attempt_id"], d["actual"]["status"]) == (
            a["task_id"], a["id"], "cancelled")
        if adaptive:
            assert d["reason"] == "no_calibration_artifact"
            assert d["adaptive_ranking"]["fallback"] is None


def test_cli_inspection_is_read_only(cfg, monkeypatch, capsys):
    missing = cfg.cwd / "absent.db"
    assert main(["--db", str(missing), "routing", "show", "1"]) == 2
    assert not missing.exists()
    config_db = str(cfg.db_path)
    with sqlite3.connect(config_db) as conn:
        conn.execute("PRAGMA user_version = 3")
    assert main(["--db", config_db, "routing", "show", "1"]) == 1
    with sqlite3.connect(config_db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    args = ["--db", str(cfg.cwd / "cli.db")]
    assert main([*args, "run", "g", "-C", str(cfg.cwd), "--no-tui", "--router", "shadow",
                 "--ranking-policy", "cost", "--topology", "solo",
                 "--agent", "claude:explicit:low"]) == 0
    capsys.readouterr()
    assert main([*args, "routing", "show", "1", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["context"]["subrole"] == "tagger"
    assert result["ranking"]["policy"]["name"] == "cost"
    assert result["router_mode"] == "shadow" and result["role"] == "planner"
    assert main([*args, "routing", "show", "2", "--json"]) == 0
    worker = json.loads(capsys.readouterr().out)
    assert worker["context"]["requirements"]["pin"] == {
        "value": {"backend": "claude", "model": "explicit", "effort": "low"},
        "source": "explicit", "mandatory": True,
    }
    assert worker["abstained"] and worker["actual"]["model"] == "explicit"
    assert main([*args, "show", "1"]) == 0
    assert "Shadow routing decisions" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["low", "high"])
@pytest.mark.parametrize("fast_ms", [1, 10_000_000])
def test_expensive_side_task_cannot_consume_review_reserve(cfg, mode, fast_ms):
    cfg.mode = mode
    cfg.max_cost = 1.10

    def prediction(profile, *_):
        return Prediction(ms=fast_ms if profile == B else 1000, tokens=None, cost=.1,
                          success=.99, quality=.99 if profile == B else .9,
                          n=9, source="local", quality_se=.01)

    def quote(amount):
        return CostEvidence(amount, "estimate", "fixture")

    report = ShadowRouter(catalog(), cfg).observe(
        [B, A], None, SimpleNamespace(bundle=None, predict=prediction), {},
        environments=verified_environment(), budget=BudgetState(1.10, 0, 0),
        reserves=RequiredReserves("required", (quote(.20),)),
        estimates={A: quote(.10), B: quote(1)},
    )
    assert report["recommendation"]["model"] == A.model
    costly, cheap = report["candidates"]
    assert costly["budget_admission"]["status"] == "rejected"
    assert costly["rank"] is None and cheap["rank"] == 1
    assert costly["budget_admission"]["review_reservation_usd"] == .20
    assert report["policy"]["mode"] == mode


def test_v1_decision_is_still_readable_and_replayable(store):
    run_id = store.create_run("fixture", "/", {})
    candidate = {"profile": {"backend": A.backend, "model": A.model, "effort": A.effort},
                 "eligibility": "eligible", "reasons": [], "prediction": None}
    decision = {"router_version": 1, "candidates": [candidate], "policy": {"mode": "medium"},
                "recommendation": candidate["profile"], "reason": "configured_order"}
    attempt = store.start_attempt(run_id, None, "planner", "planner", A.backend, A.model,
                                  decision_json=json.dumps(decision))
    row = store.routing_decision(store.attempts(run_id)[0]["routing_decision_id"])
    assert row["actual"]["attempt_id"] == attempt and row["router_version"] == 1
    assert recommend(row["candidates"], row["policy"]) == (row["recommendation"], row["reason"])


async def test_ranker_failure_keeps_orchestration_and_abstains(cfg, store, monkeypatch):
    from orch import router

    def broken(*args):
        raise RuntimeError("fixture ranker failed")

    monkeypatch.setattr(router, "rank_candidates", broken)
    cfg.router = "shadow"
    sup = supervisor.Supervisor(cfg, store)
    run = await sup.run("g")
    assert sup.phase == "done"
    results = [store.routing_decision(a["routing_decision_id"]) for a in store.attempts(run)]
    assert results
    assert all(row["abstained"] and row["reason"] == "observer_error" for row in results)
    assert all(row["actual"]["status"] == "ok" for row in results)
