"""Call-free qualification, reviewed projections, and execution parity."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from test_codex_attestation import setup as codex_setup
from test_cold_start import BASE, CONTEXT, HIGH, LOW, QUOTE, TASK
from test_evidence_collection import make_archive
from test_materialised import END, document, freeze, generate, synthetic_ready

from orch import (
    attestations,
    codex_capability,
    materialised,
    performance_shadow,
    supervisor,
)
from orch import store as store_module
from orch.admission import BudgetState
from orch.agents import AgentResult
from orch.cli import main
from orch.eligibility import ProfilePin, Requirement
from orch.evidence_archive import Archive
from orch.evidence_collection import observations
from orch.evidence_db import labels, pairs
from orch.performance_shadow import PerformanceShadow, Selection, checked_advice
from orch.ranking import MetricEvidence, RankingEvidence
from orch.router import ShadowRouter
from orch.store import Store

NOW = END + 10


def fixture(tmp_path, *, winner=LOW, category="fix", n=24, version="9.8.7", verdict="approve",
            authentication="subscription"):
    rows, bindings, _, snapshot = synthetic_ready(n)
    for row in rows:
        row["scope"].update(workspace="shared", auth=authentication)
        row["task"]["type"] = category
        row["attempts"][0].update(cli_version=version,
                                  wall_ms=20 if winner is None or row["attempts"][0]["requested"]["effort"] == winner.effort else 100)
    doc = generate(freeze(*(document(row) for row in rows)))
    item, = doc["readiness"]["profile_report"]["comparisons"]
    selected = materialised.review_binding(doc, item["comparison_sha256"], verdict)
    snapshot_path = tmp_path / "synthetic-snapshot.json"
    review_path = tmp_path / "synthetic-review.json"
    materialised.publish(snapshot_path, doc)
    materialised.publish(review_path, selected)
    selection = Selection(snapshot_path, doc["sha256"], review_path, selected["sha256"],
                          authentication, "balanced", bindings)
    manifest = tmp_path / "selection.json"
    materialised.publish(manifest, {"kind": performance_shadow.SELECTION, **asdict(selection),
                                    "snapshot": snapshot_path.name, "review": review_path.name})
    return snapshot, selection, manifest


def receipt(cfg, snapshot, profile, invocation, now):
    return {"status": "attestation_request_verified", "receipt": {
        "binding_digest": "synthetic-scoped-binding", "attestation": "synthetic-receipt", "expires_at": now + 200,
    }}


def invocation():
    return SimpleNamespace(version="9.8.7", account=SimpleNamespace(mode="subscription"),
                           context_changes=lambda cfg: ())


def context():
    return {**CONTEXT, "workspace": "shared", "topology": "fanout", "read_only": False,
            "cli_versions": {"codex": "9.8.7"}, "evaluated_at": NOW}


def configured(cfg, snapshot, selection, monkeypatch):
    router = ShadowRouter(snapshot, replace(cfg, router="shadow", performance_shadow=selection))
    router.performance = PerformanceShadow(selection, "synthetic-run")
    router.performance.invocation = invocation()
    monkeypatch.setattr(attestations, "shared_compatibility", receipt)
    return router


def route(router, record_context=None, *, environments=None, requirements=None, budget=None, evidence=None, task=TASK):
    requirements = requirements or replace(BASE, workspace=Requirement("shared", "verified_environment"))
    return router.observe([LOW, HIGH], task, None, record_context or context(), requirements=requirements,
                          estimates=QUOTE, environments=environments, budget=budget, ranking_evidence=evidence)


@pytest.mark.parametrize(("winner", "category"), [(LOW, "fix"), (HIGH, "docs")])
def test_shadow_compares_without_replacing_baseline(tmp_path, cfg, monkeypatch, winner, category):
    snapshot, selection, _ = fixture(tmp_path, winner=winner, category=category)
    router = configured(cfg, snapshot, selection, monkeypatch)
    env = attestations._shared_environment(snapshot, LOW, invocation(), NOW,
                                          receipt(cfg, snapshot, LOW, invocation(), NOW)["receipt"])
    env = replace(env, evidence=(replace(env.evidence[0], efforts=("low", "high")),))
    current = context()
    current["task"] = {**current["task"], "type": category}
    task = replace(TASK, type=category)
    baseline = route(ShadowRouter(snapshot, replace(cfg, router="shadow")), current,
                     environments={"codex": env}, task=task)
    record = route(router, current, environments={"codex": env}, task=task)
    advice = checked_advice(record)
    assert advice["result"]["status"] == "ready"
    assert advice["result"]["recommendation"] == asdict(winner)
    assert advice["result"]["deciding_criterion"] == "latency_ms"
    assert advice["disagrees_with_baseline"] == (baseline["recommendation"] != asdict(winner))
    assert advice["evidence"]["matched"]["matched_training"] == 24
    assert {k: v for k, v in record.items() if not k.startswith("performance_shadow")} == baseline


@pytest.mark.parametrize(("change", "expected"), [
    ({"workspace": "worktree"}, "invocation_scope_unverified"),
    ({"evaluated_at": END - 1}, "unavailable_at_decision_time"),
    ({"evaluated_at": END + 4_000_000}, "stale_training"),
    ({"cli_versions": {"codex": "different"}}, "incompatible_candidate_scope"),
    ({"read_only": True}, "invocation_scope_unverified"),
    ({"task": {**CONTEXT["task"], "type": "docs"}}, "incompatible_task_metadata"),
])
def test_fallback_status(tmp_path, cfg, monkeypatch, change, expected):
    snapshot, selection, _ = fixture(tmp_path)
    router = configured(cfg, snapshot, selection, monkeypatch)
    result = route(router, {**context(), **change})["performance_shadow"]["result"]
    assert result["status"] == expected and result["recommendation"] is None


def test_admission_and_existing_metrics_have_priority(tmp_path, cfg, monkeypatch):
    snapshot, selection, _ = fixture(tmp_path)
    router = configured(cfg, snapshot, selection, monkeypatch)
    base = replace(BASE, workspace=Requirement("shared", "verified_environment"))
    for decision in (
        route(router, requirements=replace(base, pin=Requirement(ProfilePin(effort="high"), "explicit"))),
        route(router, budget=BudgetState(.02, 0, 0)),
    ):
        advice = checked_advice(decision)
        assert advice["result"]["status"] == "incomplete_admission"
        assert advice["result"]["recommendation"] is None
    performance = {p: RankingEvidence(latency_ms=(MetricEvidence(40, "local-comparable", "fixture"),))
                   for p in (LOW, HIGH)}
    advice = checked_advice(route(router, evidence=performance))
    assert advice["result"]["status"] == "no_missing_comparable_dimension"


@pytest.mark.parametrize(("n", "verdict", "status"), [
    (2, "approve", "insufficient_comparable_evidence"), (24, "reject", "rejected"),
])
def test_ready_threshold_and_review_remain_binding(tmp_path, cfg, monkeypatch, n, verdict, status):
    snapshot, selection, _ = fixture(tmp_path, n=n, verdict=verdict)
    router = configured(cfg, snapshot, selection, monkeypatch)
    assert checked_advice(route(router))["result"]["status"] == status


def test_tampering_replacement_and_advisory_exception(tmp_path, cfg, monkeypatch):
    snapshot, selection, _ = fixture(tmp_path)
    router = configured(cfg, snapshot, selection, monkeypatch)
    assert PerformanceShadow(replace(selection, review_sha256="0" * 64), "test").status == "invalid_snapshot_or_review"
    selection.snapshot.unlink()
    selection.snapshot.symlink_to(selection.review)
    assert PerformanceShadow(selection, "test").status == "invalid_snapshot_or_review"
    # Already-loaded data are pinned independently of changes to the path.
    decision = route(router)
    assert checked_advice(decision)["result"]["status"] == "ready"
    altered = deepcopy(decision)
    altered["recommendation"] = asdict(HIGH)
    with pytest.raises(ValueError, match="decision binding"):
        checked_advice(altered)
    altered = {**decision, "performance_shadow": []}
    with pytest.raises(ValueError, match="decision binding"):
        checked_advice(altered)

    def corrupt_then_fail(cfg, snapshot, record, task, *args):
        record["candidates"].clear()
        cfg.model = "synthetic-overwrite"
        task.type = "docs"
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(router.performance, "observe", corrupt_then_fail)
    result = route(router)
    assert checked_advice(result)["result"]["status"] == "observer_error"
    assert result["candidates"] == decision["candidates"]
    assert router.performance_cfg.model is None and TASK.type == "fix"


@pytest.mark.parametrize(("failure", "winner"), [(None, LOW), (None, HIGH), ("lookup", LOW), ("write", LOW)])
async def test_fake_execution_and_ingestion_invariance(tmp_path, cfg, monkeypatch, capsys, failure, winner):
    from orch import exploration, exploration_shadow

    snapshot, selection, manifest = fixture(tmp_path, winner=winner)
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(snapshot.payload)
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(time=lambda: NOW, strftime=time.strftime))
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(supervisor.Supervisor, "_attempt_cost", lambda *args: (.01, "local p90"))
    monkeypatch.setattr(codex_capability, "inspect", lambda cfg: SimpleNamespace(reason="supported"))
    monkeypatch.setattr(attestations, "compatibility", lambda *args, **kw: {"status": "synthetic_unknown"})
    monkeypatch.setattr(attestations, "shared_compatibility", receipt)
    monkeypatch.setattr(PerformanceShadow, "bind", lambda self, *args: setattr(self, "invocation", invocation()))
    if failure == "write":
        insert = Store._insert_routing_decision

        def reject_advice(self, run_id, task_id, role, payload, created):
            if "performance_shadow" in json.loads(payload):
                raise sqlite3.OperationalError("synthetic advice persistence failure")
            return insert(self, run_id, task_id, role, payload, created)

        monkeypatch.setattr(Store, "_insert_routing_decision", reject_advice)
    if failure == "lookup":
        def fail_lookup(*args, **kwargs):
            raise RuntimeError("synthetic index failure")

        monkeypatch.setattr(materialised.MaterialisedLookup, "lookup", fail_lookup)

    async def cli_versions(self):
        return {"codex": "9.8.7", "claude": "9.8.7"}

    monkeypatch.setattr(supervisor.Supervisor, "_cli_versions", cli_versions)
    plan = json.dumps({"tasks": [
        {"id": "t1", "prompt": "first", "type": "fix", "size": "s", "difficulty": "easy"},
        {"id": "t2", "prompt": "second", "depends_on": ["t1"], "type": "fix", "size": "s", "difficulty": "easy"},
    ]})
    traces = []

    async def agent(backend, profile, prompt, cwd, timeout, stall, on_event, read_only=False):
        traces[-1].append((backend.command(prompt, profile, read_only), profile, read_only))
        await asyncio.sleep(0)
        if "You are the planner" in prompt:
            answer = plan
        elif "You are the reviewer" in prompt:
            answer = "FINAL: fixture complete"
        elif "Your task (t1:" in prompt and sum("Your task (t1:" in argv[-1] for argv, *_ in traces[-1]) == 1:
            return AgentResult(status="failed", error="synthetic retry", wall_ms=100)
        else:
            answer = "synthetic worker output"
        return AgentResult(status="ok", text=answer, wall_ms=100, input_tokens=20, output_tokens=3,
                           usage_reported=True, cost_usd=.01)

    monkeypatch.setattr(supervisor, "run_agent", agent)
    outcomes = []
    exploration_selection = exploration_shadow.Selection(
        exploration.Config(enabled=True, epsilon=.1, seed=7, allow_profiles=[LOW.spec, HIGH.spec]), {})
    for enabled, explore in ((False, False), (True, False), (False, True), (True, True)):
        root = tmp_path / f"{enabled}-{explore}"
        root.mkdir()
        cwd = root / "work"
        cwd.mkdir()
        monkeypatch.setenv("FAKE_STATE_DIR", str(root))
        archive_path = make_archive(root, "synthetic")
        target = root / "evidence.db"
        Store(target).close()
        db = root / "runs.db"
        traces.append([])
        with closing(Store(db)) as store:
            sup = supervisor.Supervisor(replace(cfg, cwd=cwd, agents=2, profiles=[HIGH, LOW],
                                                profiles_explicit=True, workspace="shared", router="shadow",
                                                explore=0, max_cost=10, registry_path=registry_path,
                                                evidence_archive=archive_path, evidence_db=target,
                                                performance_shadow=selection if enabled else None,
                                                exploration_shadow=exploration_selection if explore else None), store)
            try:
                run = await asyncio.wait_for(sup.run("fixture"), 15)
            except TimeoutError:
                pytest.fail(str(sup.logs))
            attempts = store.attempts(run)
            outcome = [tuple(a[k] for k in ("role", "agent", "backend", "model", "effort", "status", "retry_reason",
                                            "cost_usd", "cost_source")) for a in attempts]
            outcomes.append((sup.phase, sup.final_output, sup.spent, outcome,
                             [(t["key"], t["status"], t["output"], t["attempts"]) for t in store.tasks(run)]))
            decisions = [store.routing_decision(a["routing_decision_id"]) for a in attempts]
            workers = [d for d in decisions if d["role"] == "worker"]
            assert all(("performance_shadow" in d) == (enabled and d["role"] == "worker" and failure != "write") for d in decisions)
            with Archive(archive_path) as archive, closing(Store(target, read_only=True)) as evidence:
                observation, = observations(archive)
                assert list(pairs(evidence.conn)) == [(observation, None)]
                assert labels(evidence.conn, observation["id"]) == []
                assert "performance_shadow" not in json.dumps(observation)
                outcomes[-1] += (observation["record"],)
            for decision in workers:
                observed = exploration_shadow.checked_advice(decision)
                assert (observed is not None) == explore
                if observed is not None:
                    proposal = observed["proposal"]
                    assert observed["baseline_authority"] == "hypothetical_shadow_ranking"
                    assert observed["actual_action_propensity"] is None
                    assert observed["execution_uid"] == observation["uid"]
                    assert proposal["selection_mode"] == "abstention"
                    assert all(p == "0" for p in proposal["distribution"]["probabilities"].values())
                    assert proposal["pool"]["task_risk"] == "unknown_task_risk"
                    assert "exploration_shadow" not in json.dumps(observation)
            if enabled and failure == "write":
                assert any("recorded baseline decision" in line for line in sup.logs)
                assert all(d["actual"]["attempt_id"] for d in decisions)
            elif enabled and failure == "lookup":
                assert all(checked_advice(d)["result"]["recommendation"] is None for d in workers)
            elif enabled:
                advice = [checked_advice(d) for d in workers]
                assert all(a["result"]["recommendation"] == asdict(winner) for a in advice)
                assert any(d["actual"]["effort"] == winner.effort for d in workers)
                assert any(d["actual"]["effort"] == HIGH.effort for d in workers)
                assert {a["execution_uid"] for a in advice} == {observation["uid"]}
                command = ["--db", str(db), "routing", "performance", str(workers[0]["id"])]
                assert main(command) == 0
                assert json.loads(capsys.readouterr().out)["replay"] == "recorded"
                assert main([*command, "--selection", str(manifest), "--registry", str(registry_path)]) == 0
                result = json.loads(capsys.readouterr().out)
                assert result["counterfactual"]["recommendation"] == asdict(winner)
                hints = tmp_path / "conflicting-hints.json"
                hints.write_text('{"difficulty":"hard"}')
                assert main([*command, "--selection", str(manifest), "--registry", str(registry_path),
                             "--hints", str(hints)]) == 0
                conflicting = json.loads(capsys.readouterr().out)
                assert conflicting["features"]["difficulty"] == result["features"]["difficulty"]
                assert conflicting["counterfactual"]["recommendation"] is None
                drift = snapshot.as_dict()
                drift["generated_at"] = "2026-11-17T15:22:00Z"
                other_registry = tmp_path / "changed-registry.json"
                other_registry.write_text(performance_shadow.registry.parse(drift).payload)
                assert main([*command, "--selection", str(manifest), "--registry", str(other_registry)]) == 2
                capsys.readouterr()
                assert main(command) == 0
                assert json.loads(capsys.readouterr().out)["decision"] == result["decision"]
    assert all(trace == traces[0] for trace in traces)
    assert all(outcome == outcomes[0] for outcome in outcomes)


def test_explicit_selection_validation_does_not_create_store(tmp_path, capsys):
    db = tmp_path / "must-not-exist.db"
    missing = tmp_path / "missing"
    assert main(["--db", str(db), "run", "--router", "shadow", "--performance-shadow", str(missing), "goal"]) == 2
    assert not db.exists()
    assert "valid --performance-shadow selection" in capsys.readouterr().err


def test_drift_competing_profile_and_conflicting_facts(tmp_path, cfg, monkeypatch):
    snapshot, selection, _ = fixture(tmp_path)
    router = configured(cfg, snapshot, selection, monkeypatch)
    result = checked_advice(route(router, task=replace(TASK, type="docs"),
                                  record_context={**context(), "task": {**CONTEXT["task"], "type": "docs"}}))
    assert result["result"]["status"] == "incompatible_comparison_scope"
    router.performance.invocation.account.mode = "api-key"
    assert checked_advice(route(router))["result"]["status"] == "invocation_scope_unverified"
    router.performance.invocation = invocation()
    router.performance.invocation.context_changes = lambda cfg: ("executable_identity",)
    assert checked_advice(route(router))["result"]["status"] == "incompatible_invocation_context"
    router.performance.invocation = invocation()
    moving = replace(LOW, model="different-alias")
    changed = router.observe([moving, HIGH], TASK, None, context(), estimates=QUOTE)
    assert checked_advice(changed)["result"]["status"] == "incomplete_admission"
    other = snapshot.as_dict()
    other["generated_at"] = "2026-11-17T15:22:00Z"
    router.snapshot = performance_shadow.registry.parse(other)
    assert checked_advice(route(router))["result"]["status"] == "incompatible_registry"


def test_concurrent_lookups_reuse_validated_snapshot(tmp_path, cfg, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    snapshot, selection, _ = fixture(tmp_path, winner=HIGH)
    router = configured(cfg, snapshot, selection, monkeypatch)

    def unexpected(*args, **kwargs):
        pytest.fail("routing attempted to reread frozen evidence")

    monkeypatch.setattr(materialised, "read", unexpected)
    with ThreadPoolExecutor(4) as executor:
        outcomes = list(executor.map(lambda _: checked_advice(route(router))["result"]["recommendation"], range(20)))
    assert outcomes == [asdict(HIGH)] * 20


def signed_invocation(tmp_path, patch, snapshot):
    """Create scoped, signed synthetic receipts without running any verification command."""
    tmp_path.mkdir()
    cfg, _, binary, receipt_dir = codex_setup.__wrapped__(tmp_path, patch)
    capability = codex_capability.inspect(cfg)  # fake CLI --version and --help only
    assert capability.reason == "supported"
    invocation = performance_shadow.codex_rules.Invocation(
        capability, performance_shadow.codex_account.resolve(cfg, capability, "api-key"),
    )
    patch.setattr(attestations, "time", SimpleNamespace(time=lambda: NOW - 1, monotonic=time.monotonic))
    with attestations._storage(cfg, create=True) as (directory, fd, seal):
        for profile in (LOW, HIGH):
            binding = attestations._shared_binding(cfg, profile, invocation,
                                                   attestations._projection(snapshot, profile), seal)
            attestations._publish(directory, fd, seal, attestations._shared_name(profile, "api-key"), binding,
                                  snapshot, None, NOW - 1, {"fixture": "synthetic; no verification call"})
    assert not binary.with_suffix(".called").exists()
    return cfg, capability, receipt_dir


def test_signed_receipts_recheck_project_scope_and_revocation(tmp_path, monkeypatch):
    snapshot, selection, _ = fixture(tmp_path, version="0.172.0", authentication="api-key")
    cfg, capability, receipt_dir = signed_invocation(tmp_path / "signed-fixture", monkeypatch, snapshot)
    router = ShadowRouter(snapshot, replace(cfg, router="shadow", performance_shadow=selection))
    router.performance = PerformanceShadow(selection, "synthetic-signed-receipt-test")
    router.performance.bind(router.performance_cfg, capability)
    ctx = {**context(), "cli_versions": {"codex": "0.172.0"}}
    assert checked_advice(route(router, ctx))["result"]["status"] == "ready"
    config = cfg.cwd / ".codex"
    config.mkdir()
    assert checked_advice(route(router, ctx))["result"]["status"] == "codex_project_configuration_unverified"
    config.rmdir()
    (receipt_dir / "codex-v2" / attestations._shared_name(LOW, "api-key")).unlink()
    assert checked_advice(route(router, ctx))["result"]["status"] == "attestation_missing"


def test_tied_measurements_and_detached_telemetry(tmp_path, cfg, monkeypatch):
    snapshot, selection, _ = fixture(tmp_path, winner=None)
    router = configured(cfg, snapshot, selection, monkeypatch)
    record = route(router)
    advice = checked_advice(record)
    assert advice["result"]["status"] == "measured_tie"
    assert advice["result"]["ranking"]["reason"] == "canonical_identity"
    assert advice["result"]["recommendation"] is None
    advice["evidence"]["matched"]["ready_for_offline_projection"] = False
    advice["runtime_bindings"].clear()
    assert checked_advice(route(router))["result"]["status"] == "measured_tie"
    del record["performance_shadow"]
    with pytest.raises(ValueError, match="decision binding"):
        checked_advice(record)
