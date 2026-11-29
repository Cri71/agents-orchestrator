"""Topology advice is conservative, reproducible and read-only."""

import json
from contextlib import closing
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from test_requested_profile import observation

from orch.calibration import digest
from orch.cli import main
from orch.cold_start import CalibrationSnapshot, Fact, TaskHints, task_features
from orch.requested_calibration import report
from orch.requested_evidence import artifact
from orch.router import _digest
from orch.store import Store
from orch.topology_advisor import (
    Admission,
    Node,
    TopologyLimits,
    TopologyPolicy,
    WorkflowBudget,
    dependency_structure,
    describe_observation,
    ownership,
    planned_nodes,
    recommend,
    shadow_advice,
    topology_history,
)

LIMITS = TopologyLimits("fanout", 4, "worktree")
ADMITTED = Admission(4, reviewer=True, planner=True, reference="a" * 64, topologies=("solo", "fanout"),
                     workspace="worktree", permission="edit-sandbox")
POLICY = TopologyPolicy()
UNKNOWN = task_features({})
SMALL = task_features({"requirements": {"task_type": {"value": "fix", "source": "explicit"},
                                       "size": {"value": "s", "source": "explicit"}}},
                      hints=TaskHints(difficulty="easy", file_count=1, dependency_count=0,
                                      dependency_depth=1, reversibility="reversible"))


def node(key, deps=(), files=None):
    return Node(key, deps, ownership(files if files is not None else [f"private/{key}.py"]))


WIDE = (node("a"), node("b"), node("c"))
MIXED = (node("a"), node("b"), node("c", ("a", "b")), node("d", ("c",)))
CHAIN = tuple(node(str(i), (str(i - 1),) if i else ()) for i in range(1000))


def bound(admission, nodes):
    return replace(admission, plan_sha256=_digest([asdict(n) for n in sorted(nodes, key=lambda n: n.id)]))


def advice(nodes=WIDE, *, limits=LIMITS, admission=ADMITTED, task=UNKNOWN, policy=POLICY,
           state="unknown", budget=None):
    if nodes is not None and admission.reference:
        admission = bound(admission, nodes)
    return recommend("post_plan", task, limits, policy, nodes=nodes, admission=admission,
                     shared_state=state, budget=budget)


def test_pre_plan_does_not_claim_graph_and_keeps_necessary_roles():
    result = recommend("pre_plan", SMALL, LIMITS, POLICY, admission=ADMITTED)
    assert result["recommendation"]["topology"] == "solo"
    assert result["roles"] == ["tagger", "worker", "reviewer"]
    assert result["structure"]["status"] == "unavailable"
    unverified = recommend("pre_plan", SMALL, LIMITS, POLICY, admission=replace(ADMITTED, planner=None))
    assert unverified["recommendation"] is None
    assert "planner_or_tagger_unverified" in unverified["candidates"][0]["reasons"]
    assert not result["planning_overhead_already_incurred"]
    assert result["model_requests"] is result["cli_invocations"] is None
    assert recommend("pre_plan", UNKNOWN, LIMITS, POLICY, admission=ADMITTED)["recommendation"] is None
    with pytest.raises(ValueError):
        recommend("pre_plan", SMALL, LIMITS, POLICY, nodes=WIDE)
    complex_single_file = replace(SMALL, difficulty=Fact("hard", "operator"))
    assert recommend("pre_plan", complex_single_file, LIMITS, POLICY, admission=ADMITTED)["recommendation"] is None


@pytest.mark.parametrize(("nodes", "depth", "frontier", "strategy", "workers"), [
    (WIDE, 1, 3, "parallel_fanout", 3),
    (MIXED, 3, 2, "staged_fanout", 2),
    (CHAIN, 1000, 1, "single_worker_fanout", 1),
    ((node("one"),), 1, 1, "single_worker_fanout", 1),
])
def test_structure_and_concurrency(nodes, depth, frontier, strategy, workers):
    result = advice(nodes, limits=replace(LIMITS, max_tasks=1000))
    graph = result["structure"]
    assert (graph["depth"], graph["frontier_width"]) == (depth, frontier)
    assert len(graph["critical_path"]) == depth
    index = {n.id: n.dependencies for n in nodes}
    assert all(parent in index[child] for parent, child in zip(graph["critical_path"], graph["critical_path"][1:]))
    assert result == advice(tuple(reversed(nodes)), limits=replace(LIMITS, max_tasks=1000))
    assert result["recommendation"]["strategy"] == strategy
    assert result["recommendation"]["worker_concurrency"] == workers
    assert result["planning_overhead_already_incurred"]
    assert not result["dispatch_changed"]
    assert "private/" not in json.dumps(result)


@pytest.mark.parametrize(("nodes", "status"), [
    (None, "unavailable"),
    ((node("a"), node("a")), "duplicate_tasks"),
    ((node("a", ("missing",)),), "unresolved_dependency"),
    ((node("a", ("b",)), node("b", ("a",))), "dependency_cycle"),
    ((Node("a", None, ()),), "unknown_dependencies"),
])
def test_invalid_or_unknown_graph_abstains(nodes, status):
    result = advice(nodes)
    assert result["structure"]["status"] == status
    assert result["recommendation"] is None


def test_overlap_shared_state_unknown_ownership_and_policy():
    for nodes, shared, reason in [
        ((node("a", files=["./same.py"]), node("b", files=["same.py"])), "isolated", "overlapping_file_ownership"),
        (WIDE, "shared", "shared_state_conflict_or_unknown"),
        ((Node("a", (), None), node("b")), "isolated", "file_ownership_unknown"),
    ]:
        result = advice(nodes, state=shared)
        assert result["recommendation"]["worker_concurrency"] == 1
        assert reason in result["candidates"][2]["reasons"]
    assert advice(policy=TopologyPolicy(parallel=False))["recommendation"]["worker_concurrency"] == 1
    assert advice(policy=TopologyPolicy(minimal=False, parallel=False))["recommendation"] is None
    assert advice(limits=replace(LIMITS, agents=2, agents_explicit=True))["recommendation"]["worker_concurrency"] == 2
    assert advice(limits=replace(LIMITS, agents=10), admission=replace(ADMITTED, worker_slots=1))[
        "recommendation"]["worker_concurrency"] == 1


@pytest.mark.parametrize(("limits", "admission", "reason"), [
    (replace(LIMITS, topology="solo", topology_pinned=True), ADMITTED, "topology_pinned"),
    (LIMITS, replace(ADMITTED, reviewer=None), "mandatory_reviewer_unverified"),
    (replace(LIMITS, checks_required=True), ADMITTED, "mandatory_checks_unavailable"),
    (replace(LIMITS, independent_required=True), ADMITTED, "independent_check_unverified"),
    (replace(LIMITS, capped=True), ADMITTED, "graph_wide_budget_unavailable"),
    (replace(LIMITS, capped=True), replace(ADMITTED, budget_slots=0), "budget_or_review_reserve_unavailable"),
    (LIMITS, Admission(), "worker_verification_unknown"),
    (LIMITS, replace(ADMITTED, worker_slots=0), "no_verified_workers"),
    (replace(LIMITS, router="rules", capped=True), replace(ADMITTED, budget_slots=2), "rules_requires_shared_workspace"),
    (replace(LIMITS, workspace="shared"), ADMITTED, "preflight_scope_mismatch"),
    (LIMITS, replace(ADMITTED, topologies=("solo",)), "topology_preflight_unavailable"),
    (replace(LIMITS, max_tasks=2), ADMITTED, "task_limit_exceeded"),
])
def test_eligibility_precedes_priors(limits, admission, reason):
    result = advice(limits=limits, admission=admission)
    assert result["recommendation"] is None
    assert reason in result["candidates"][1]["reasons"]


def test_existing_rules_constraints_and_budget_cap():
    limits = replace(LIMITS, router="rules", workspace="shared", capped=True, budget_cap_usd=10)
    admission = replace(ADMITTED, workspace="shared", budget_slots=2)
    budget = WorkflowBudget(0, 0, .1, .2, .2, 0, 0)
    result = recommend("pre_plan", SMALL, limits, POLICY, admission=admission, budget=budget)
    assert result["recommendation"]["topology"] == "fanout"
    assert "rules_requires_fanout" in result["candidates"][0]["reasons"]
    assert advice(limits=limits, admission=admission, state="isolated", budget=budget)["recommendation"]["worker_concurrency"] == 2


def test_history_readiness_cannot_be_asserted_by_lookup():
    frozen = artifact([observation()])
    snapshot = CalibrationSnapshot(frozen, 2000, 3000)
    ref = digest(report(frozen, cutoff=2000, until=3000))
    source = SimpleNamespace(snapshot=lambda: snapshot)
    assert topology_history(source, None, 3001)["status"] == "review_required"
    assert topology_history(source, "f" * 64, 3001)["status"] == "invalid_or_unreviewed_snapshot"
    malformed = SimpleNamespace(snapshot=lambda: {"ready": True, "estimates": [0]})
    assert topology_history(malformed, ref, 3001)["status"] == "invalid_or_unreviewed_snapshot"
    assert topology_history(source, ref, 2999)["status"] == "evidence_unavailable_at_boundary"
    assert topology_history(source, ref, 10**9)["status"] == "stale_evidence"
    history = topology_history(source, ref, 3001)
    assert history["status"] == "incompatible_profile_comparison"
    assert "estimates" not in history


def test_read_only_saved_replay_and_hints(tmp_path, capsys):
    original = advice(MIXED, state="shared")
    saved = {"advice": original, "sha256": _digest(original)}
    db = tmp_path / "runs.db"
    with closing(Store(db)) as store:
        run_id = store.create_run("private goal", ".", {"topology_advice": {"post_plan": saved}}, topology="fanout")
    before = db.read_bytes()
    argv = ["--db", str(db), "routing", "topology", "--run-id", str(run_id)]
    assert main(argv) == 0
    complete = json.loads(capsys.readouterr().out)
    assert complete["replay"] == "recorded" and complete["sha256"] == saved["sha256"]
    hints = tmp_path / "hints.json"
    hints.write_text('{"dependency_count":2,"file_count":null}')
    assert main([*argv, "--hints", str(hints)]) == 0
    changed = json.loads(capsys.readouterr().out)
    assert changed["recorded"] == json.loads(json.dumps(saved))
    new = changed["advice"]
    assert changed["replay"] == "counterfactual" and changed["sha256"] == _digest(new)
    assert new["plan"] == complete["advice"]["plan"]
    assert new["structure"] == complete["advice"]["structure"]
    assert new["shared_state"]["value"] == "shared"
    assert new["features"]["conflicts"] == ["dependency_count"]
    assert new["recommendation"]["worker_concurrency"] == 1
    assert db.read_bytes() == before


def test_legacy_without_saved_advice_does_not_reconstruct_graph(tmp_path, capsys):
    db = tmp_path / "legacy.db"
    with closing(Store(db)) as store:
        store.create_run("private goal", ".", {})
    assert main(["--db", str(db), "routing", "topology", "--run-id", "1"]) == 2
    assert "unavailable" in capsys.readouterr().err
    assert dependency_structure(None).tasks is None


def test_resource_breakdown_separates_elapsed_and_summed_workers():
    row = observation()
    worker = row["attempts"][0]
    row["attempts"] = [worker, {**worker, "id": "retry", "wall_ms": 70, "status": "failed"},
                       {**worker, "id": "plan", "role": "planner", "wall_ms": 10}]
    row["wall_ms"] = 100
    result = describe_observation(row, 2000)
    assert result["elapsed_wall_ms"] == 100
    assert result["summed_execution"]["execution_ms"] == 130
    assert result["roles"]["worker"]["execution_ms"] == 120
    assert result["summed_execution"]["total_tokens"] == 330
    assert result["summed_execution"]["cached_input_tokens"] == 90
    assert result["known_started_invocations"] == 3
    row["unresolved_invocations"] = 1
    row["timing"] = "censored"
    censored = describe_observation(row, 2000)
    assert censored["summed_execution"]["api_equivalent_usd"] is None
    assert censored["summed_execution"]["execution_ms"] is None
    assert censored["wall_timing"] == "censored"


async def test_shadow_records_plan_before_existing_auto_changes_it(cfg, tmp_path, monkeypatch):
    from orch.supervisor import Supervisor

    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [
        {"id": "a", "prompt": "first", "files": ["src.py"]},
        {"id": "b", "prompt": "second", "files": ["src.py"], "depends_on": ["a"]},
    ]}))
    traces = []
    for enabled in (False, True):
        work = tmp_path / str(enabled)
        work.mkdir()
        with closing(Store(work / "run.db")) as store:
            sup = Supervisor(replace(cfg, topology="auto", cwd=work,
                                     topology_advice=POLICY if enabled else None), store)
            run = await sup.run("same goal")
            row = store.run(run)
            assert row["status"] == "done" and row["topology"] == "solo"
            traces.append([(a["role"], a["task_key"], a["status"]) for a in store.attempts(run)])
            saved = json.loads(row["config_json"]).get("topology_advice")
            if enabled:
                assert saved["pre_plan"]["advice"]["plan"] is None
                post = saved["post_plan"]["advice"]
                assert post["structure"]["tasks"] == 2 and post["structure"]["overlapping_owners"]
                assert post["structure"]["depth"] == 2
                assert len(store.tasks(run)) == 1
                assert saved["post_plan"]["sha256"] == _digest(post)
            else:
                assert saved is None
    assert traces[0] == traces[1]


def test_graph_bounds_and_explicit_check_manifest(cfg):
    from orch.planner import PlannedTask

    source = [PlannedTask(str(i), "", "") for i in range(1001)]
    with pytest.raises(ValueError, match="graph bounds"):
        planned_nodes(source)
    nodes = CHAIN + (Node("excess", (), None),)
    rejected = advice(nodes)
    assert rejected["structure"]["status"] == "unsupported_graph_size"
    assert rejected["structure"]["tasks"] == 1001
    assert rejected["plan"] is None
    configuration = replace(cfg, require_checks=True, checks=[], topology_advice=POLICY)
    pre = shadow_advice(configuration, "shared", "pre_plan")
    assert "mandatory_checks_unavailable" in pre["candidates"][1]["reasons"]


def test_pre_plan_cannot_reuse_planner_estimates_or_graph_proofs():
    planner_facts = replace(SMALL, file_count=Fact(1, "planner"))
    with pytest.raises(ValueError, match="independent provenance"):
        recommend("pre_plan", planner_facts, LIMITS, POLICY, admission=ADMITTED)
    result = recommend("pre_plan", SMALL, LIMITS, POLICY, admission=bound(ADMITTED, WIDE))
    assert result["recommendation"] is None
    assert "preflight_graph_mismatch" in result["candidates"][0]["reasons"]


def test_graph_wide_budget_includes_all_tasks_retries_and_reserves():
    limits = replace(LIMITS, capped=True, budget_cap_usd=1.1, max_attempts=2)
    # A single Worker attempt fits. Three tasks with two attempt ceilings plus commitments do not.
    ledger = WorkflowBudget(.1, .1, .1, 0, .2, .1, 0)
    admitted = advice(limits=limits, budget=ledger)
    assert admitted["budget_admission"]["status"] == "admitted"
    assert admitted["budget_admission"]["candidate_reservation_usd"] == .6
    insufficient = advice(limits=replace(limits, budget_cap_usd=1.09), budget=ledger)
    assert insufficient["structural_worker_limit"] == 3 and insufficient["recommendation"] is None
    assert "graph_wide_budget_exceeded" in insufficient["candidates"][2]["reasons"]
    for incomplete in (None, replace(ledger, reviewer_usd=None), replace(ledger, unknown_cost_attempts=1)):
        result = advice(limits=limits, admission=replace(ADMITTED, budget_slots=3), budget=incomplete)
        assert result["recommendation"] is None
        assert result["budget_admission"]["status"] == "insufficient_evidence"


def test_capacity_cannot_be_reused_after_graph_changes():
    result = recommend("post_plan", UNKNOWN, LIMITS, POLICY, nodes=MIXED, admission=bound(ADMITTED, WIDE))
    assert result["structural_worker_limit"] == 2
    assert result["recommendation"] is None
    assert "preflight_graph_mismatch" in result["candidates"][1]["reasons"]


def test_frontier_width_is_not_maximum_antichain():
    nodes = (node("a"), node("b"), node("c", ("b",)), node("d", ("b",)))
    stats = dependency_structure(nodes)
    # a, c, d are incomparable although no topological level contains three tasks.
    assert (stats.ready_width, stats.frontier_width, stats.parallel_upper_bound) == (2, 2, 3)
    assert stats.groups == (("a",), ("b", "c", "d"))
    assert stats.dependencies == 2


@pytest.mark.parametrize("hint", ['{"file_count":1}', '{"dependency_depth":1}', '{"dependency_count":0}'])
def test_replay_reconciles_graph_when_legacy_features_are_blank(tmp_path, capsys, hint):
    original = advice(MIXED)
    # The original implementation saved the graph but left these facts blank for a multi-task plan.
    original["features"] = asdict(UNKNOWN)
    saved = {"advice": original, "sha256": _digest(original)}
    db = tmp_path / "replay.db"
    with closing(Store(db)) as store:
        rid = store.create_run("fixture", ".", {"topology_advice": {"post_plan": saved}})
    hints = tmp_path / "hints.json"
    before = db.read_bytes()
    hints.write_text(hint)
    argv = ["--db", str(db), "routing", "topology", "--run-id", str(rid)]
    assert main([*argv, "--hints", str(hints)]) == 0
    result = json.loads(capsys.readouterr().out)
    new = result["advice"]
    assert result["recorded"] == json.loads(json.dumps(saved))
    assert new["features"]["conflicts"] == list(json.loads(hint))
    assert [new["features"][key]["value"] for key in ("file_count", "dependency_depth", "dependency_count")] == [4, 3, 3]
    assert new["recommendation"]["worker_concurrency"] == 1
    assert new["plan"] == result["recorded"]["advice"]["plan"]
    for blocked in ('{"worker_concurrency":5}', '{"ownership":[]}', '{"dependencies":[]}'):
        hints.write_text(blocked)
        assert main([*argv, "--hints", str(hints)]) == 2
        assert "topology_hint_targets_frozen_structure" in capsys.readouterr().err
    assert db.read_bytes() == before


@pytest.mark.parametrize("corruption", ["checksum", "malformed_features", "pre_plan_graph"])
def test_broken_saved_advice_does_not_replay(tmp_path, capsys, corruption):
    original = advice(WIDE)
    stage = "post_plan"
    if corruption == "malformed_features":
        original["features"]["file_count"]["value"] = True
    elif corruption == "pre_plan_graph":
        stage = original["stage"] = "pre_plan"
    saved = {"advice": original, "sha256": "0" * 64 if corruption == "checksum" else _digest(original)}
    db = tmp_path / "replay.db"
    with closing(Store(db)) as store:
        rid = store.create_run("fixture", ".", {"topology_advice": {stage: saved}})
    assert main(["--db", str(db), "routing", "topology", "--run-id", str(rid), "--stage", stage]) == 2
    assert "invalid or unavailable" in capsys.readouterr().err
