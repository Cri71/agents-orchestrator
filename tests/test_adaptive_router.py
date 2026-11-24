import json
import time
from contextlib import closing
from dataclasses import asdict, replace

import pytest
from test_live_routing import fake_agents
from test_model_evidence import facts, make_task
from test_shadow_router import catalog

from orch import __version__, adaptive, live_routing, registry, supervisor
from orch.adaptive import load_frozen, run_policy
from orch.adaptive_evaluation import evaluate, inspect
from orch.admission import BudgetState, CostEvidence, RequiredReserves
from orch.agents import AgentResult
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


def write_artifact(directory, *, count=64, case_offset=0, name="calibration.json"):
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
                                     phase, case + offset * case_offset, profile, case % 8 < proportion)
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
            stale=False, reserved=0, fallback="abstain", changed_context=None, artifact_override=None, router=None):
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
        estimates=quotes, budget=BudgetState(cap, spend, reserved),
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
    reserved = observe(package, artifact_override=missing, fallback="rules", spend=7.5, reserved=1, review=True)
    assert reserved["recommendation"] is None
    assert all(c["budget_admission"]["status"] == "rejected" for c in reserved["candidates"])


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


def rehashed(path, destination, edit):
    artifact = json.loads(path.read_text())
    edit(artifact)
    artifact["analysis_sha256"] = digest({key: value for key, value in artifact.items()
                                          if key not in ("created_at", "analysis_sha256")})
    save(destination, artifact)


def test_malformed_profile_inside_valid_artifact_abstains(package, tmp_path):
    def edit(artifact):
        cohorts = artifact["analysis"]["cohorts"]
        _, item = cohorts.popitem()
        item["dimensions"]["run_policy"]["reviewer_profile"] = []
        cohorts[digest(item["dimensions"])] = item

    invalid = tmp_path / "malformed.json"
    rehashed(package[3], invalid, edit)
    decision = observe(package, artifact_override=invalid)
    assert decision["recommendation"] is None
    assert decision["adaptive_ranking"]["fallback"] is None


def test_partially_overlapping_cohorts_cannot_rank_whole_cohort_scores(tmp_path):
    package = write_artifact(tmp_path, count=96, case_offset=8)
    artifact = json.loads(package[3].read_text())
    pair, = artifact["analysis"]["comparisons"]
    assert pair["comparison_eligible"] and pair["evaluation"]["eligible_overlap"]
    assert pair["training"]["case_overlap"] < 1
    assert all(c["readiness"] == "calibration_validated" for c in artifact["analysis"]["cohorts"].values())
    assert observe(package)["recommendation"] is None


def test_family_disjoint_holdout_and_changed_alias_cannot_be_made_ready(package, tmp_path):
    def edit(artifact):
        pair, = artifact["analysis"]["comparisons"]
        pair["evaluation"]["labeled_matched_cases"] = 0
        assert all(c["readiness"] == "calibration_validated" for c in artifact["analysis"]["cohorts"].values())

    invalid = tmp_path / "disjoint.json"
    rehashed(package[3], invalid, edit)
    assert observe(package, artifact_override=invalid)["recommendation"] is None

    snapshot, _, _, path, _ = package
    changed = snapshot.as_dict()
    model = next(model for model in changed["models"] if model["model_id"] == A.model)
    model["model_id"] = "claude-fixture-a-20260201"
    assert load_frozen(path, registry.parse(changed)).status == "insufficient_evidence"


def test_moving_alias_cannot_use_a_previously_reported_version(package, tmp_path):
    snapshot, _, _, original, _ = package
    data = snapshot.as_dict()
    changed = next(model for model in data["models"] if model["model_id"] == A.model)
    alias, version = "claude-fixture-latest", "fixed-build"
    changed.update(model_id=alias, version=version)
    changed["evidence"]["/version"] = changed["evidence"]["/model_id"]
    registry_with_alias = registry.parse(data)

    def edit(artifact):
        cohorts = artifact["analysis"]["cohorts"]
        for key, item in list(cohorts.items()):
            for phase in ("training", "evaluation"):
                summary = item[phase]
                summary["registry_snapshot_attempt_counts"] = {registry_with_alias.content_hash: summary["attempts"]}
            if item["dimensions"]["requested_model"] != A.model:
                continue
            item["dimensions"].update(requested_model=alias, observed_model=alias,
                                      observed_version=version, version_basis="reported_version")
            new_key = digest(item["dimensions"])
            cohorts[new_key] = cohorts.pop(key)
            pair, = artifact["analysis"]["comparisons"]
            for side in ("left_cohort", "right_cohort"):
                if pair[side] == key:
                    pair[side] = new_key

    changed_artifact = tmp_path / "moving-alias.json"
    rehashed(original, changed_artifact, edit)
    assert load_frozen(changed_artifact, registry_with_alias).status == "insufficient_evidence"


def test_offline_replay_matches_legacy_rules_decision_without_adaptive_scope(package, tmp_path):
    snapshot, catalog_path, _, path, protocol = package
    cfg = routing_config(catalog_path)
    rules = ShadowRouter(snapshot, replace(cfg, router="rules"))
    decision = observe(package, router=rules, changed_context=lambda c: c.pop("adaptive_scope"))
    assert decision["router_version"] == 3 and decision["router_mode"] == "rules"
    store = Store(tmp_path / "rules-replay.db")
    try:
        bench = store.create_bench(suite="synthetic", orch_commit="fixture-revision",
                                   created_at=END, prompts_hash="fixture-rubric")
        append_benchmark(store, snapshot, cfg, bench, END + 100, "new", 0, B, True, decision=decision)
        result = evaluate(store, path, snapshot, protocol=protocol, until=END + 1000, fixed=A,
                          data_kind="synthetic")
        policies, = result["strata"].values()
        assert policies["adaptive:balanced"]["observed_agreement"]["runs"] == 1
    finally:
        store.close()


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
        wrong_source = inspect(path, snapshot, source=store)
        assert wrong_source["status"] == "artifact_invalid"
        assert not wrong_source["supported_cohort_ids"]
        mismatch = evaluate(store, path, snapshot, protocol=protocol, until=END + 1000,
                            fixed=A, data_kind="synthetic", source=store)
        assert mismatch["calibration_status"]["reason"] == "historical_source_mismatch"
        policies, = mismatch["strata"].values()
        assert policies["adaptive:balanced"]["abstention_rate"] == 1
    finally:
        source.close()
        store.close()


@pytest.fixture
def later_evidence(package, tmp_path):
    snapshot, catalog_path, _, _, _ = package
    with closing(Store(tmp_path / "later.db")) as store:
        bench = store.create_bench(suite="synthetic", orch_commit="fixture-revision",
                                   created_at=END, prompts_hash="fixture-rubric")
        yield store, snapshot, routing_config(catalog_path), bench


def routing_fixture_run(store, snapshot, cfg, start, *, finish=None):
    config = {**asdict(cfg), "resolved": cfg.resolved()}
    run = store.create_run("synthetic", "", config, created_at=start, finished_at=finish or start + 10,
                           status="failed", workspace="shared", topology="fanout",
                           permission_profile="edit-sandbox", orch_version=__version__, mode=cfg.mode,
                           orch_commit="fixture-revision", prompts_hash=prompts_hash())
    store.pin_registry(run, snapshot)
    return run


def append_unlinked_decision(store, run, task, record, *, when, role="worker"):
    decision_id = store.record_abstention(run, task, role, encode(record))
    with store.conn:
        store.conn.execute("UPDATE routing_decisions SET created_at=? WHERE id=?", (when, decision_id))


def fixture_abstention(package, when, *, rules=None):
    result = observe(package, router=rules, spend=10,
                     changed_context=lambda context: context.update(evaluated_at=when))
    assert result["abstained"]
    return {**result, "selection": None, "reservation": None}


def later_report(package, store, *, source=None):
    snapshot, _, _, path, protocol = package
    return evaluate(store, path, snapshot, protocol=protocol, until=END + 1000, fixed=A,
                    data_kind="synthetic", source=source)


@pytest.mark.parametrize("mode", ["rules", "shadow"])
def test_only_attemptless_abstention_is_evaluated(package, later_evidence, mode):
    store, snapshot, cfg, bench = later_evidence
    router = ShadowRouter(snapshot, replace(cfg, router="rules")) if mode == "rules" else None
    run = routing_fixture_run(store, snapshot, replace(cfg, router=mode), END + 10)
    # A real rules startup failure can be recorded before the planner, with no context or task.
    decision = (router.unavailable({}) if router else fixture_abstention(package, END + 12))
    append_unlinked_decision(store, run, None, decision, when=END + 12)
    if mode == "rules":
        # A harness can record the run's failure even though it never tested worker output.
        store.add_bench_result(bench_id=bench, suite="synthetic", case_id="not-dispatched",
                               config=B.spec, repeat_no=0, case_hash="hash-not-dispatched",
                               hidden_hash="hidden-not-dispatched", run_id=run, passed=0,
                               score=0, created_at=END + 22)

    result = later_report(package, store)
    routing = result["observed_routing"]
    assert routing["decisions"] == routing["abstained"] == routing["abstained_without_dispatch"] == 1
    assert routing["recommended"] == routing["selected"] == routing["dispatched"] == 0
    assert routing["executed"] == routing["completed"] == 0
    assert routing["requests"] == routing["runs"] == {"eligible": 1, "dispatched": 0, "coverage": 0}
    assert routing["abstention_reasons"] == {decision["reason"]: 1}
    observed = result["observed_outcomes"]
    assert observed["runs"] == observed["verified_success"]["missing"] == observed["retry"]["missing"] == 1
    assert observed["verified_success"]["estimate"] is None
    assert observed["duration_ms"]["n"] == observed["run_cost"]["cli_reported"]["complete_runs"] == 0
    assert observed["duration_ms"]["coverage"] == {"not_dispatched": 1}
    stratum, = result["strata"].values()
    assert stratum["adaptive:balanced"]["decisions"] == 1
    assert stratum["adaptive:balanced"]["abstention_rate"] == 1
    assert stratum["adaptive:balanced"]["observed_agreement"]["runs"] == 0
    assert stratum["adaptive:balanced"]["worst_case_label_sensitivity"] == [0, 1]


@pytest.mark.parametrize("partial_cost", [False, True])
def test_mixed_population_preserves_observed_metrics_and_planner_cost(package, later_evidence, partial_cost):
    store, snapshot, cfg, bench = later_evidence
    chosen = observe(package)
    append_benchmark(store, snapshot, cfg, bench, END + 100, "new", 0, B, True, decision=chosen)
    original = later_report(package, store)["observed_outcomes"]

    run = routing_fixture_run(store, snapshot, cfg, END + 110)
    task = make_task(store, run)
    other = store.create_task(run, "other", "other", "", [], None)
    if partial_cost:
        unknown = store.start_attempt(run, None, "planner", "planner", "claude", A.model, A.effort,
                                      started_at=END + 110)
        store.finish_attempt(unknown, status="failed", finished_at=END + 111, exit_code=1)
    planner = store.start_attempt(run, None, "planner", "planner", "claude", A.model, A.effort,
                                  started_at=END + 111)
    store.finish_attempt(planner, status="ok", finished_at=END + 112, exit_code=0,
                         result_json=encode_facts(facts(model=A.model, cost=".25", cli_version=CLI)))
    rejected = fixture_abstention(package, END + 113)
    append_unlinked_decision(store, run, task, rejected, when=END + 113)
    append_unlinked_decision(store, run, task, rejected, when=END + 114)
    append_unlinked_decision(store, run, other, chosen, when=END + 115)

    report = later_report(package, store)
    routing = report["observed_routing"]
    assert routing["decisions"] == 4 and routing["recommended"] == 2
    assert routing["dispatched"] == routing["executed"] == routing["completed"] == 1
    assert routing["abstained_without_dispatch"] == 2 and routing["abstention_rate"] == .5
    assert routing["abstention_candidate_reasons"]["budget_insufficient"] == 2
    assert routing["requests"] == {"eligible": 3, "dispatched": 1, "coverage": 1 / 3}
    assert routing["runs"] == {"eligible": 2, "dispatched": 1, "coverage": .5}
    observed = report["observed_outcomes"]
    assert observed["verified_success"]["labeled"] == original["verified_success"]["labeled"] == 1
    assert observed["verified_success"]["estimate"] == original["verified_success"]["estimate"] == 1
    assert observed["verified_success"]["missing"] == 1
    assert observed["duration_ms"]["p50"] == original["duration_ms"]["p50"]
    cost = observed["run_cost"]["cli_reported"]
    assert cost["currencies"]["USD"]["subtotal"] == ("0.7" if partial_cost else "0.95")
    assert cost["known_subtotals_in_partial_runs"] == ({"USD": "0.25"} if partial_cost else {})


def test_retry_concurrent_worker_and_later_abstention_are_distinct(package, later_evidence):
    store, snapshot, cfg, bench = later_evidence
    chosen = observe(package)
    run = append_benchmark(store, snapshot, cfg, bench, END + 100, "new", 0, B, True, decision=chosen)
    task, = store.tasks(run)
    first, = store.attempts(run)
    store.finish_attempt(first["id"], status="failed", finished_at=END + 104, exit_code=1,
                         result_json=encode_facts(facts(model=B.model, status="failed")))
    other = store.create_task(run, "other", "other", "", [], None)
    for task_id, seq, start in ((other, 1, END + 103), (task["id"], 2, END + 105)):
        attempt = store.start_attempt(run, task_id, "worker", "agent", "claude", B.model, B.effort,
                                      started_at=start, decision_json=encode(chosen), attempt_no=seq)
        store.finish_attempt(attempt, status="ok", finished_at=start + 1, exit_code=0,
                             result_json=encode_facts(facts(model=B.model, cli_version=CLI)))
    append_unlinked_decision(store, run, task["id"], fixture_abstention(package, END + 107), when=END + 107)

    report = later_report(package, store)
    routing = report["observed_routing"]
    assert routing["decisions"] == 4 and routing["dispatched"] == 3 and routing["abstained"] == 1
    assert routing["requests"] == {"eligible": 2, "dispatched": 2, "coverage": 1}
    assert report["observed_outcomes"]["retry"]["positive"] == 1
    policies, = report["strata"].values()
    assert policies["adaptive:balanced"]["decisions"] == 4
    assert policies["adaptive:balanced"]["observed_agreement"]["runs"] == 0


def test_attemptless_population_preserves_cutoff_and_case_families(package, later_evidence):
    store, snapshot, cfg, bench = later_evidence
    decision = fixture_abstention(package, END + 20)
    before = routing_fixture_run(store, snapshot, cfg, END - 2)
    early = routing_fixture_run(store, snapshot, cfg, END + 10)
    late = routing_fixture_run(store, snapshot, cfg, END + 10, finish=END + 2000)
    prior_case = routing_fixture_run(store, snapshot, cfg, END + 10)
    planner_only = routing_fixture_run(store, snapshot, cfg, END + 10)
    unrelated = append_benchmark(store, snapshot, cfg, bench, END + 30, "off", 0, B, True)
    config = json.loads(store.run(unrelated)["config_json"])
    store.update_run(unrelated, config_json=json.dumps({**config, "router": "off"}, default=str))
    append_unlinked_decision(store, before, None, decision, when=END + 1)
    stale = {**decision, "context": {**decision["context"], "evaluated_at": END - 1}}
    append_unlinked_decision(store, early, None, stale, when=END + 20)
    append_unlinked_decision(store, late, None, decision, when=END + 20)
    append_unlinked_decision(store, prior_case, None, decision, when=END + 20)
    append_unlinked_decision(store, planner_only, None, decision, when=END + 20, role="planner")
    store.add_bench_result(bench_id=bench, suite="synthetic", case_id="train-0", config=B.spec,
                           repeat_no=0, case_hash="hash-train-0", hidden_hash="hidden-train-0",
                           run_id=prior_case, passed=0, score=0, created_at=END + 30)
    with closing(Store(package[2], read_only=True)) as source:
        report = later_report(package, store, source=source)
    assert report["exclusions"] == {"outside_observation_window": 2,
                                    "decision_precedes_frozen_evidence": 1,
                                    "previously_seen_benchmark_family": 1}
    assert report["observed_routing"]["decisions"] == report["observed_outcomes"]["runs"] == 0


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
    shadow = replace(cfg, agents=2, profiles=[A, B], profiles_explicit=True,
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
    read_artifact = adaptive.load
    reads = []

    def counted(path, **options):
        reads.append(path)
        return read_artifact(path, **options)

    async def swapping(*args, **kwargs):
        replaceable.write_text("{}")
        return await original(*args, **kwargs)

    monkeypatch.setattr(supervisor, "run_agent", swapping)
    monkeypatch.setattr(adaptive, "load", counted)
    run = await supervisor.Supervisor(shadow, store, log=lambda _: None).run("synthetic")
    worker, = (a for a in store.attempts(run) if a["role"] == "worker")
    assert worker["model"] == A.model
    decision = store.routing_decision(worker["routing_decision_id"])
    assert decision["recommendation"] == asdict(B)
    assert decision["actual"]["model"] == A.model
    assert decision["policy"]["adaptive"]["artifact"]["analysis_sha256"] == initial
    assert recommend(decision["candidates"], decision["policy"]) == (decision["recommendation"], decision["reason"])
    assert reads == [replaceable]


@pytest.mark.parametrize("mode", ["off", "shadow", "adaptive_shadow"])
async def test_shadow_retry_dispatch_is_invariant(cfg, store, monkeypatch, mode):
    cfg = replace(cfg, profiles=[A, B], agents=2, router="off" if mode == "off" else "shadow",
                  adaptive_policy="balanced" if mode == "adaptive_shadow" else None,
                  profiles_explicit=True, review=False, explore=0, workspace="shared")
    calls = []

    async def worker(profile, prompt):
        calls.append(profile)
        return AgentResult(status="failed" if len(calls) == 1 else "ok",
                           model_resolved=profile.model, cost_usd=.25)

    fake_agents(monkeypatch, worker=worker)
    run = await supervisor.Supervisor(cfg, store).run("fixture")
    workers = [row for row in store.attempts(run) if row["role"] == "worker"]
    assert calls == [A, B]
    assert [row["status"] for row in workers] == ["failed", "ok"]
    if mode == "adaptive_shadow":
        for attempt in workers:
            decision = store.routing_decision(attempt["routing_decision_id"])
            assert decision["reason"] == "no_calibration_artifact"
            assert decision["actual"]["attempt_id"] == attempt["id"]
            assert decision["adaptive_ranking"]["fallback"] is None


@pytest.mark.parametrize("with_artifact", [False, True])
def test_live_adaptive_rejects_before_opening_a_database(tmp_path, capsys, package, with_artifact):
    database = tmp_path / "never.db"
    flags = ["--calibration", str(package[3])] if with_artifact else []
    assert main(["--db", str(database), "run", "--router", "adaptive", *flags, "fixture"]) == 2
    assert json.loads(capsys.readouterr().err)["reason"] == "adaptive_live_unavailable"
    assert not database.exists()
    with pytest.raises(ValueError, match="adaptive_live_unavailable"):
        Config(router="adaptive")
    assert main(["routing", "promotion-status"]) == 0
    assert json.loads(capsys.readouterr().out)["promotion_supported"] is False


async def test_mutated_live_mode_cannot_reach_run_creation(cfg, store):
    engine = supervisor.Supervisor(cfg, store)
    cfg.router = "adaptive"
    with pytest.raises(ValueError, match="adaptive_live_unavailable"):
        await engine.run("fixture")
    assert not store.runs()
