import json
import time
from dataclasses import asdict, replace

import pytest
from test_model_evidence import facts, make_task
from test_shadow_router import catalog

from orch import __version__, live_routing, registry, supervisor
from orch.adaptive import load_frozen, run_policy
from orch.adaptive_evaluation import evaluate, inspect
from orch.admission import BudgetState, CostEvidence, RequiredReserves
from orch.calibration import digest
from orch.calibration_artifact import build, save
from orch.cli import main
from orch.config import Config
from orch.eligibility import (
    Environment,
    LocalEvidence,
    LocalScope,
    ProfilePin,
    Requirement,
    TaskRequirements,
)
from orch.evidence import EvidenceFilters
from orch.execution_facts import encode as encode_facts
from orch.profiles import AgentProfile
from orch.prompt_files import prompts_hash
from orch.router import ShadowRouter, encode, recommend
from orch.store import Store

A = AgentProfile("claude", "claude-fixture-a-20260101", "high")
B = AgentProfile("claude", "claude-fixture-b-20260101", "high")
CUTOFF = int(time.time()) - 30_000
END = CUTOFF + 9000
CLI = "9.8.7"


def model_registry():
    data = catalog().as_dict()
    for entry, profile in zip([m for m in data["models"] if m["model_id"].startswith("candidate-")], (A, B)):
        entry.update(model_id=profile.model, reasoning_efforts=["high"])
    return registry.parse(data)


def routing_config(snapshot_path=None, **options):
    return Config(profiles=[A, B], agents=2, max_cost=10, review=False, workspace="shared",
                  planner=A, reviewer=A, profiles_explicit=True, explore=0,
                  router="shadow", registry_path=snapshot_path, stall_timeout=5,
                  **options)


def append_benchmark(store, snapshot, cfg, bench, start, phase, case, profile, passed, *, decision=None):
    config = asdict(cfg)
    config["router"] = "rules"
    config["resolved"] = cfg.resolved()
    run = store.create_run(
        "synthetic", "", config, created_at=start, finished_at=start + 8, status="done",
        workspace="shared", topology="fanout", permission_profile="edit-sandbox",
        mode=cfg.mode, orch_version=__version__, orch_commit="fixture-revision", prompts_hash=prompts_hash(),
        cli_versions=json.dumps({"claude": CLI}), bench_id=bench,
        execution_started_at=start + 1, execution_finished_at=start + 5,
    )
    store.pin_registry(run, snapshot)
    task = make_task(store, run)
    store.update_task(task, size="s")
    cost = ".2" if profile == A else ".7"
    attempt = store.start_attempt(
        run, task, "worker", "agent", "claude", profile.model, profile.effort,
        started_at=start + 2, decision_json=encode(decision) if decision is not None else None, attempt_no=1)
    store.finish_attempt(attempt, finished_at=start + 3, status="ok", exit_code=0,
                         result_json=encode_facts(facts(model=profile.model, effort="high",
                                                       cli_version=CLI, cost=cost)))
    if decision is not None:
        # Store timestamps decisions at insertion. This fixture represents a past recording.
        store.conn.execute("UPDATE routing_decisions SET created_at=? WHERE run_id=?", (start + 2, run))
        store.conn.commit()
    store.update_task(task, status="done", accepted_attempt_id=attempt)
    case_id = f"{phase}-{case}"
    store.add_bench_result(
        bench_id=bench, suite="synthetic", case_id=case_id, config=profile.spec, repeat_no=0,
        case_hash=f"hash-{case_id}", hidden_hash=f"hidden-{case_id}",
        run_id=run, passed=int(passed), score=int(passed), created_at=start + 9,
    )
    return run


def write_artifact(directory, *, count=64, name="calibration.json"):
    snapshot = model_registry()
    catalog_path = directory / "registry.json"
    catalog_path.write_text(snapshot.payload)
    cfg = routing_config(catalog_path)
    source = directory / "source.db"
    store = Store(source)
    try:
        bench = store.create_bench(suite="synthetic", orch_commit="fixture-revision",
                                   created_at=CUTOFF - 10_000, prompts_hash="fixture-rubric")
        for phase, time_start in (("train", CUTOFF - 8000), ("holdout", CUTOFF + 5)):
            for case in range(count):
                for offset, profile in enumerate((A, B)):
                    proportion = 5 if profile == A else 7
                    append_benchmark(store, snapshot, cfg, bench, time_start + case * 40 + offset * 15,
                                     phase, case, profile, case % 8 < proportion)
        artifact = build(store, EvidenceFilters(role="worker"), cutoff=CUTOFF, until=END,
                         benchmark_pool=True, data_kind="synthetic")
    finally:
        store.close()
    path = directory / name
    save(path, artifact)
    protocol, = {cohort["dimensions"]["verification_protocol"]
                 for cohort in artifact["analysis"]["cohorts"].values()}
    return snapshot, catalog_path, source, path, protocol


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    return write_artifact(tmp_path_factory.mktemp("adaptive"))


def environment(snapshot, now, expires=None):
    scope = LocalScope("claude", "fixture-account", CLI, "edit-sandbox", "shared")
    return {p: Environment(now, scope, CLI, "edit-sandbox", "shared", evidence=(
        LocalEvidence(("anthropic", p.model, None), scope, expires or now + 300,
                      f"witness:{p.model}", available=True,
                      capabilities=(("text_input", True), ("text_output", True)), efforts=("high",)),))
        for p in (A, B)}


def context(cfg, now=END + 100):
    return {
        "subrole": "worker", "topology": "fanout", "workspace": "shared", "permission_profile": "edit-sandbox",
        "read_only": False, "cli_versions": {"claude": CLI}, "evaluated_at": now,
        "task": {"type": "code", "difficulty": "easy", "size": "s"},
        "adaptive_scope": {
            "invocation_kind": "rules_verified_claude", "router": "rules", "orch_version": __version__,
            "execution_protocol": prompts_hash(), "stall_timeout_seconds": cfg.stall_timeout, "mode": cfg.mode,
            "run_policy": run_policy(cfg, cfg.agents),
        },
    }


def observe(package, name="balanced", *, fixed=None, cap=10, spend=0, review=False,
            stale=False, fallback="abstain", changed_context=None, artifact_override=None, router=None):
    snapshot, catalog_path, _, artifact, protocol = package
    cfg = routing_config(catalog_path, ranking_policy=None,
                         calibration_path=artifact_override or artifact,
                         adaptive_protocol=protocol, adaptive_fallback=fallback, adaptive_policy=name)
    router = router or ShadowRouter(snapshot, cfg)
    ctx = context(cfg)
    if changed_context:
        changed_context(ctx)
    quotes = {p: CostEvidence(1, "estimate", "operator_verified_profile_quote",
                             "operator-estimate-usd", "single-invocation") for p in (A, B)}
    req = TaskRequirements(
        role=Requirement("worker", "task_metadata"),
        capabilities=(Requirement("text_input", "inferred"), Requirement("text_output", "inferred")),
        pin=Requirement(ProfilePin(model=fixed.model), "explicit") if fixed else None,
    )
    return router.observe(
        (A, B), None, None, ctx, requirements=req,
        environments=environment(snapshot, ctx["evaluated_at"], ctx["evaluated_at"] if stale else None),
        estimates=quotes, budget=BudgetState(cap, spend, 0),
        reserves=RequiredReserves("required", (quotes[A],)) if review else RequiredReserves(),
    )


def test_supported_verified_evidence_and_cost_preference(package):
    balanced = observe(package)
    assert balanced["router_version"] == 4
    assert balanced["adaptive_ranking"]["status"] == "adaptive_supported"
    assert balanced["recommendation"] == asdict(B)
    assert observe(package, "performance")["recommendation"] == asdict(B)
    assert observe(package, "cost")["recommendation"] == asdict(A)
    assert observe(package, "latency")["recommendation"] == asdict(B)
    serialized = json.loads(encode(balanced))
    assert recommend(serialized["candidates"], serialized["policy"]) == (
        balanced["recommendation"], balanced["reason"])


@pytest.mark.parametrize(("options", "expected"), [
    ({"fixed": A}, A),
    ({"spend": 9, "review": True}, None),
    ({"stale": True}, None),
    ({"changed_context": lambda c: c["task"].update(size="large")}, None),
    ({"changed_context": lambda c: c.update(evaluated_at=CUTOFF + 31 * 86400)}, None),
])
def test_pins_budget_review_and_scope(package, options, expected):
    got = observe(package, **options)
    assert got["recommendation"] == (asdict(expected) if expected else None)
    if options.get("review"):
        assert all(c["budget_admission"]["status"] == "rejected" for c in got["candidates"])


def test_explicit_fallback_retains_hard_gates(package, tmp_path):
    missing = tmp_path / "invalid.json"
    missing.write_text("{}")
    stop = observe(package, artifact_override=missing)
    assert stop["adaptive_ranking"]["status"] == "artifact_invalid"
    assert stop["recommendation"] is None
    fallback = observe(package, artifact_override=missing, fallback="rules")
    assert fallback["adaptive_ranking"]["fallback"] == "rules"
    assert fallback["recommendation"] == asdict(A)
    blocked = observe(package, artifact_override=missing, fallback="rules", spend=9.5, review=True)
    assert blocked["recommendation"] is None
    assert blocked["adaptive_ranking"]["fallback"] is None


def test_historical_source_validation_and_manipulated_readiness(package, tmp_path):
    snapshot, _, source_path, path, _ = package
    prior = Store(source_path, read_only=True)
    try:
        examined = inspect(path, snapshot, source=prior)
        assert examined["historical_source"]["verified"]
        assert examined["status"] == "adaptive_supported" and not examined["live_enabled"]
        assert len(examined["supported_cohort_ids"]) == 2
    finally:
        prior.close()
    artifact = json.loads(path.read_text())
    one = next(iter(artifact["analysis"]["cohorts"].values()))
    one["training"]["independent_success"]["interval"] = [.98, 1]
    artifact["analysis_sha256"] = digest({k: v for k, v in artifact.items()
                                         if k not in ("created_at", "analysis_sha256")})
    tampered = tmp_path / "manipulated.json"
    save(tampered, artifact)
    assert load_frozen(tampered, snapshot).status == "insufficient_evidence"
    artifact["analysis_sha256"] = "0" * 64
    tampered.write_text(json.dumps(artifact))
    assert load_frozen(tampered, snapshot).status == "artifact_invalid"
    assert load_frozen(path, catalog()).status == "insufficient_evidence"


def test_observational_evaluation_does_not_assign_unselected_outcomes(package, tmp_path):
    snapshot, catalog_path, source_path, path, protocol = package
    cfg = routing_config(catalog_path)
    store = Store(tmp_path / "eval.db")
    source = Store(source_path, read_only=True)
    try:
        bench = store.create_bench(suite="synthetic", orch_commit="fixture-revision",
                                   created_at=END, prompts_hash="fixture-rubric")
        for index in range(2):
            decision = observe(package, changed_context=lambda c, i=index: c.update(evaluated_at=END + 102 + 20 * i))
            append_benchmark(store, snapshot, cfg, bench, END + 100 + 20 * index, "new",
                             index, A if index == 0 else B, index == 1, decision=decision)
        append_benchmark(store, snapshot, cfg, bench, END + 150, "train", 0, B, False,
                         decision=observe(package, changed_context=lambda c: c.update(evaluated_at=END + 152)))
        requested_a = store.routing_decision(1)
        assert requested_a["recommendation"]["model"] == B.model
        assert requested_a["actual"]["model"] == requested_a["actual"]["observed_model"] == A.model
        assert requested_a["actual"]["observed_effort"] == "high"
        saved = evaluate(store, path, snapshot, protocol=protocol, until=END + 1000,
                         fixed=A, data_kind="synthetic", source=source)
        policies, = saved["strata"].values()
        assert policies["fixed"]["observed_agreement"]["verified_success"]["estimate"] == 0
        adaptive = policies["adaptive:balanced"]
        assert adaptive["observed_agreement"]["runs"] == 1
        assert adaptive["observed_agreement"]["verified_success"]["estimate"] == 1
        assert adaptive["runs_without_attributable_label"] == 1
        assert adaptive["worst_case_label_sensitivity"] == [.5, 1.0]
        assert adaptive["observed_agreement"]["run_cost"]["actual_billed"]["missing_or_partial_runs"] == 1
        assert saved["exclusions"]["previously_seen_benchmark_family"] == 1
        assert saved["stratum_definitions"].keys() == saved["strata"].keys()
        assert saved["causal_effect_estimate"] is None and not saved["live_enabled"]
    finally:
        source.close()
        store.close()


def test_adaptive_analysis_cli_preserves_archived_database(package, tmp_path, capsys):
    _, catalog_path, source_path, path, protocol = package
    before = source_path.read_bytes()
    options = ["--calibration", str(path), "--registry", str(catalog_path), "--source-db", str(source_path)]
    assert main(["routing", "validate", *options]) == 0
    inspected = json.loads(capsys.readouterr().out)
    assert inspected["supported_protocols"] == [protocol]
    assert inspected["historical_source"]["verified"]
    output = tmp_path / "policy.json"
    assert main(["routing", "evaluate", *options, "--db", str(source_path), "--until", "2090-01-01",
                 "--fixed", A.spec, "--adaptive-protocol", protocol, "--output", str(output)]) == 0
    assert json.loads(capsys.readouterr().out)["strata"] == 0
    record = json.loads(output.read_text())
    fingerprint = record.pop("evaluation_sha256")
    assert digest(record) == fingerprint
    assert record["evidence_kind"] == "synthetic"
    assert main(["routing", "promotion-status"]) == 0
    assert not json.loads(capsys.readouterr().out)["promotion_supported"]
    assert source_path.read_bytes() == before


async def test_shadow_uses_frozen_artifact_and_actual_worker_is_unchanged(package, cfg, store, monkeypatch, tmp_path):
    _, catalog_path, _, path, protocol = package
    replaceable = tmp_path / "replaceable.json"
    replaceable.write_bytes(path.read_bytes())
    adaptive = replace(cfg, agents=2, profiles=[A, B], profiles_explicit=True,
                       review=False, max_cost=10, workspace="shared", router="shadow", planner=A,
                       reviewer=A, explore=0, registry_path=catalog_path,
                       calibration_path=replaceable, adaptive_protocol=protocol)
    initial = json.loads(path.read_text())["analysis_sha256"]
    monkeypatch.setattr(live_routing, "invocation",
                        lambda cfg: live_routing.Invocation(cfg.claude_bin, {}, CLI, "synthetic"))
    monkeypatch.setattr(live_routing, "evidence", lambda snap, p, scope, now: (
        environment(snap, now)[p],
        CostEvidence(1, "estimate", "operator_verified_profile_quote",
                     "operator-estimate-usd", "single-invocation")))
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [{
        "id": "one", "title": "first", "prompt": "worker fixture",
        "type": "code", "difficulty": "easy", "size": "s",
    }]}))
    original = supervisor.run_agent

    async def swapping(*args, **kwargs):
        replaceable.write_text("{}")
        return await original(*args, **kwargs)

    monkeypatch.setattr(supervisor, "run_agent", swapping)
    run = await supervisor.Supervisor(adaptive, store, log=lambda _: None).run("synthetic")
    worker, = (a for a in store.attempts(run) if a["role"] == "worker")
    assert worker["model"] == A.model
    decision = store.routing_decision(worker["routing_decision_id"])
    assert decision["recommendation"] == asdict(B)
    assert decision["actual"]["model"] == A.model
    assert decision["policy"]["adaptive"]["artifact"]["analysis_sha256"] == initial


def test_live_adaptive_rejects_before_opening_a_database(tmp_path, capsys):
    database = tmp_path / "never.db"
    assert main(["--db", str(database), "run", "--router", "adaptive", "fixture"]) == 2
    assert json.loads(capsys.readouterr().err)["reason"] == "adaptive_live_unavailable"
    assert not database.exists()
    with pytest.raises(ValueError, match="adaptive_live_unavailable"):
        Config(router="adaptive")
    assert main(["routing", "promotion-status"]) == 0
    assert json.loads(capsys.readouterr().out)["promotion_supported"] is False
