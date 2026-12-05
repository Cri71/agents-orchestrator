"""Exercise controlled assignment with disposable Codex Rules subprocess fixtures."""

import json
import time
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_codex_rules import A, B, calls, codex_setup, enroll, rules, scenario  # noqa: F401 - fixtures
from test_exploration import SAFETY

from orch import (
    evidence_collection,
    exploration,
    exploration_live,
    exploration_shadow,
    registry,
    supervisor,
)
from orch.calibration import digest
from orch.evidence_archive import Archive
from orch.evidence_db import validated_records
from orch.planner import parse_plan
from orch.store import Store

GOAL = "fixture plan request"
TASK = {"id": "t1", "title": "Task 1", "prompt": "Synthetic", "type": "code", "difficulty": "easy", "size": "small"}


def selection(cfg, tasks, draw_seed, *, epsilon=.20, budget=.25, limit=1, safety=SAFETY):
    plan = parse_plan(json.dumps({"tasks": tasks}), 20)
    review = exploration_shadow.Selection(
        exploration.Config(enabled=True, epsilon=epsilon, seed=draw_seed, allow_profiles=(A.spec,)),
        {exploration_shadow.task_binding(GOAL, task, cfg.cwd): safety for task in plan})
    return exploration_live.Selection(review, exploration_live.plan_binding(GOAL, plan, cfg.cwd),
                                      time.time() + 300, limit, budget)


@pytest.fixture
def qualifying(rules):  # noqa: F811
    cfg, snapshot, binary = rules
    data = snapshot.as_dict()
    high = next(m for m in data["models"] if m["model_id"] == B.model)
    high["pricing"][0].update(input="0.5", output="1")
    snapshot = registry.parse(data)
    cfg.registry_path.write_text(snapshot.payload)
    return cfg, snapshot, binary


def seed(uid, select_alternative):
    identity = {"execution_uid": uid, "run_id": 1, "sequence_no": 2, "id": 2}
    pool = {"baseline_candidate": B.spec, "eligible_alternatives": [A.spec]}
    return next(n for n in range(1000) if (
        exploration._sample(pool, {"effective_epsilon": "1/5"}, exploration._random_input(identity, n))[1]
        == A.spec) == select_alternative)


@pytest.mark.parametrize("case", ["alternative", "baseline", "zero", "high_risk", "resource", "count",
                                  "unknown_risk", "pin", "plan_changed", "rejected", "persistence",
                                  "concurrent_resource", "retry", "cancel", "interactive",
                                  "independent_pass", "independent_failure", "independent_unknown"])
async def test_live_worker_assignment(qualifying, store, tmp_path, monkeypatch, case):
    cfg, snapshot, binary = qualifying
    await enroll(cfg, snapshot, A, B)
    total = 2 if case in ("count", "concurrent_resource") else 1
    if total == 2:
        cfg = replace(cfg, agents=4)
    tasks = [{**TASK, "id": f"t{i}", "title": f"Task {i}"} for i in range(1, total + 1)]
    scenario(binary, tasks=total)
    archive = tmp_path / "live-archive"
    evidence = tmp_path / "live-evidence.db"
    with Archive(archive, initialize="observational"):
        pass
    Store(evidence).close()
    monkeypatch.setattr(evidence_collection, "uuid4", lambda: SimpleNamespace(hex="fake-live-uid"))
    monkeypatch.setattr(supervisor.gitutil, "orch_commit", lambda: "b" * 40)
    uid = digest("fake-live-uid")
    review = selection(cfg, tasks, seed(uid, case != "baseline"), epsilon=0 if case == "zero" else .20,
                       budget=.000001 if case == "resource" else .25,
                       limit=2 if case == "concurrent_resource" else 1,
                       safety={**SAFETY, "consequence": "high"} if case == "high_risk" else
                       {} if case == "unknown_risk" else SAFETY)
    if case == "plan_changed":
        review = replace(review, plan_sha256="f" * 64)
    if case == "interactive":
        approved = review
        review = replace(review, review=exploration_shadow.Selection(review.review.policy, {}),
                         plan_sha256=None, interactive=True)

        def reviewed(selection, goal, actual_plan, cwd, base_commit):
            assert exploration_live.plan_binding(goal, actual_plan, cwd, base_commit) == approved.plan_sha256
            assert not [c for c in calls(binary) if c["role"] == "worker"]
            return approved

        monkeypatch.setattr(exploration_live, "review_plan", reviewed)
    if case == "persistence":
        store.conn.execute("""CREATE TRIGGER reject_claim BEFORE UPDATE ON routing_decisions
                           BEGIN SELECT RAISE(ABORT, 'fixture failure'); END""")
    if case == "rejected":
        original = supervisor.Supervisor._revalidate_live_claim

        def lost_receipt(self, slot, task, attempt_id):
            from orch import attestations

            with monkeypatch.context() as patch:
                verify = attestations.shared_evidence

                def changed(cfg, snapshot, profile, invocation, now):
                    env, quote = verify(cfg, snapshot, profile, invocation, now)
                    return (replace(env, evidence=()), quote) if profile == A else (env, quote)

                patch.setattr(attestations, "shared_evidence", changed)
                return original(self, slot, task, attempt_id)

        monkeypatch.setattr(supervisor.Supervisor, "_revalidate_live_claim", lost_receipt)
    if case == "retry":
        from orch.checks import CheckResult

        async def failed_check(self, task, slot, cwd, attempt_id):
            if task.attempts == 1:
                return CheckResult("true", "custom", 1, False, 1, "fixture failure")
            return None

        monkeypatch.setattr(supervisor.Supervisor, "_attempt_checks", failed_check)
    if case == "cancel":
        import asyncio

        async def cancel_before_link(self, task, slot):
            raise asyncio.CancelledError

        monkeypatch.setattr(supervisor.Supervisor, "_work", cancel_before_link)
    active = replace(cfg, exploration_live=review, evidence_archive=archive, evidence_db=evidence,
                     max_attempts=2 if case == "retry" else 1,
                     checks=["true"] if case == "retry" else [], require_checks=case == "retry",
                     effort=B.effort if case == "pin" else None)
    result = supervisor.Supervisor(active, store)
    if case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await result.run(GOAL)
        assert result.phase == "cancelled" and result._live_assignments == 1
        decision_id = store.conn.execute(
            "SELECT id FROM routing_decisions WHERE role='worker' AND task_id IS NOT NULL").fetchone()[0]
        with closing(Store(store.conn.execute("PRAGMA database_list").fetchone()["file"], read_only=True)) as reader:
            reserved = reader.routing_decision(decision_id)
            assert reserved["actual"] is None
            assert exploration_live.attribution(reserved, exploration_live.checked_assignment(reserved))[
                "actual_action_propensity"] is None
            assert not reader.routing_abstentions(result.run_id)
        assert not any(c["role"] == "worker" for c in calls(binary))
        return
    run = await result.run(GOAL)
    assert result.phase == ("failed" if case == "rejected" else "done"), list(result.logs)
    invocations = [c for c in calls(binary) if c["role"] in ("planner", "worker", "reviewer")]
    assert all(c["model"] == A.model and c["effort"] == A.effort for c in invocations if c["role"] != "worker")
    workers = [a for a in store.attempts(run) if a["role"] == "worker"]
    first = store.routing_decision(workers[0]["routing_decision_id"])
    if case == "persistence":
        assert "exploration_live" not in first
        assert first["actual"]["effort"] == B.effort
        return
    saved = exploration_live.checked_assignment(first)
    outcome = exploration_live.attribution(first, saved)
    independent = case.startswith("independent_")
    sampled_alternative = independent or case in (
        "alternative", "count", "concurrent_resource", "rejected", "retry", "interactive")
    assert saved["exploration_assignment"] is sampled_alternative
    assert first["selection"]["profile"]["effort"] == (A.effort if sampled_alternative else B.effort)
    if case == "rejected":
        assert outcome["actual_action_propensity"] is None
        assert outcome["authorization"] == "selected_context_changed"
        assert not [c for c in invocations if c["role"] == "worker"]
    else:
        assert outcome["actual_action_propensity"] == ("1/5" if sampled_alternative else
                                                       "4/5" if case == "baseline" else "1")
        assert outcome["process_started"] is True
    assert result._live_assignments == int(sampled_alternative)
    if total == 2:
        other = store.routing_decision(workers[1]["routing_decision_id"])
        reason = "assignment_limit" if case == "count" else "exploration_resource_limit"
        assert exploration_live.checked_assignment(other)["pool"]["reason"] == reason
    if case == "retry":
        assert [a["effort"] for a in workers] == [A.effort, A.effort]
        assert [a["status"] for a in workers] == ["check_failed", "ok"]
        second = store.routing_decision(workers[1]["routing_decision_id"])
        assert exploration_live.checked_assignment(second)["randomisation"]["draw"] is None
        assert second["exploration_live"]["state_at_draw"]["suppression"] == "retry_uses_rules"
    if independent:
        from orch.evidence_ingestion import ingest

        verdict = {"independent_pass": "functional_pass", "independent_failure": "functional_failure",
                   "independent_unknown": "unknown"}[case]
        with closing(Store(evidence, read_only=True)) as ingested:
            (doc, _), = validated_records(ingested.conn)
        with Archive(archive) as published:
            now = time.time()
            evidence_collection.attach(published, doc["id"], verdict, "a" * 64, "b" * 64, "c" * 64, now, now,
                                       integrity_confirmed=verdict == "functional_pass")
            assert ingest(published, doc["id"], evidence)["committed"] == {"observations": 0, "labels": 1}
    with closing(Store(evidence, read_only=True)) as ingested:
        (doc, labels), = validated_records(ingested.conn)
        assert doc["uid"] == uid and len(labels) == int(independent)
        assert next(r["exploration_live"]["explored"] for r in doc["record"]["routing"]
                    if r["role"] == "worker") is sampled_alternative
        actual = next(a for a in doc["record"]["attempts"] if a["role"] == "worker")
        assert actual["confirmed"] == (None if case == "rejected" else actual["requested"])
        if case == "alternative" or independent:
            from orch.exploration_report import live_report

            evidence_summary = live_report(store, run_id=run, evidence=ingested.conn)["overall"]
            assert evidence_summary["expected_alternatives"] == "1/5"
            assert evidence_summary["started_alternatives"] == evidence_summary["exact_propensity"] == 1
            assert evidence_summary["profiles"][A.spec]["genuine_outcomes"] == 1
            assert evidence_summary["profiles"][A.spec]["independent_acceptance"] == (
                case in ("independent_pass", "independent_failure"))
            assert evidence_summary["profiles"][A.spec]["independent_delivery_passes"] == (case == "independent_pass")
            assert evidence_summary["profiles"][B.spec]["independent_acceptance"] == 0
            assert evidence_summary["profiles"][B.spec]["starts"] == 0


@pytest.mark.parametrize("epsilon", [0, .05, .10, .20])
@pytest.mark.parametrize("size", [1, 2, 4, 10, 100])
def test_live_partition_and_exhaustion(size, epsilon):
    from collections import Counter
    from fractions import Fraction

    from test_exploration import UID, baseline, config

    raw = baseline(size)
    policy = config(raw, epsilon)
    frozen = exploration.freeze(raw, execution_uid=UID, task_safety=SAFETY)
    protocol = {"max_assignments": 1, "max_reserved_usd": 100}
    state = {"suppression": None, "assignments": 0, "reserved_usd": "0"}
    pool, dist = exploration_live.distribution(frozen, policy, protocol, state)
    eps = Fraction(str(epsilon)) if size > 1 else Fraction(0)
    assert Fraction(dist["effective_epsilon"]) == eps
    modulus = exploration._modulus(pool, dist)
    if modulus:
        counts = Counter(exploration._selection(pool, dist, {"integer": i}) for i in range(modulus))
        assert {profile: Fraction(count, modulus) for profile, count in counts.items()} == {
            profile: Fraction(probability) for profile, probability in dist["probabilities"].items()
            if probability != "0"}
    else:
        assert dist["probabilities"][pool["baseline_candidate"]] == "1"
    for limits in ({"assignments": 1}, {"reserved_usd": "100"}, {"suppression": "retry_uses_rules"}):
        limited, exact = exploration_live.distribution(frozen, policy, protocol, {**state, **limits})
        assert not limited["eligible_alternatives"]
        assert exact["effective_epsilon"] == "0"


async def test_live_evidence_protocol_accumulates_across_seeds(qualifying, store, tmp_path, monkeypatch):
    from orch import materialised

    cfg, snapshot, binary = qualifying
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    archive, evidence = tmp_path / "cohort-archive", tmp_path / "cohort-evidence.db"
    with Archive(archive, initialize="observational"):
        pass
    Store(evidence).close()
    monkeypatch.setattr(supervisor.gitutil, "orch_commit", lambda: "b" * 40)
    for review in (None, selection(cfg, [TASK], 5), selection(cfg, [TASK], 100),
                   selection(cfg, [TASK], 5, limit=2)):
        active = replace(cfg, exploration_live=review, evidence_archive=archive, evidence_db=evidence)
        runner = supervisor.Supervisor(active, store)
        await runner.run(GOAL)
        assert runner.phase == "done", list(runner.logs)
    cutoff = time.time()
    frozen = materialised.prepare(evidence, cutoff)
    docs = sorted((d for d, _ in frozen["records"]), key=lambda d: d["record"]["run_id"])
    assert len({d["uid"] for d in docs}) == 4
    protocols = [d["requested"]["scope"]["protocol"] for d in docs]
    assert protocols[1] == protocols[2] and len(set(protocols)) == 3
    snapshot = materialised.generate(frozen, implementation="b" * 40, cutoff=cutoff)
    assert len(snapshot["assignments"]) == 4 and not snapshot["live_eligible"]


def test_live_cli_validates_explicit_modes_before_opening_store(tmp_path, capsys):
    from orch.cli import main
    from orch.router import encode

    path = tmp_path / "selection.json"
    database = tmp_path / "not-opened.db"
    path.write_text(encode({"version": 1, "policy": {"version": 1, "enabled": True, "epsilon": .10,
                                                 "allow_profiles": [A.spec]},
                            "interactive": True, "plan_sha256": None, "task_safety": {},
                            "max_assignments": 1, "max_reserved_usd": 1, "expires_at": time.time() + 10}))
    args = ["--db", str(database), "run", "--exploration-live", str(path)]
    for modes in ([], ["--router", "shadow"], ["--router", "rules"],
                  ["--router", "rules", "--exploration-shadow", str(path)],
                  ["--router", "rules", "--scheduler", "live"]):
        assert main([*args, *modes, GOAL]) == 2
        assert not database.exists()
    assert "invalid --exploration-live" in capsys.readouterr().err
    plan = tmp_path / "plan.json"
    plan.write_text(encode({"tasks": [TASK]}))
    assert main(["routing", "exploration", "plan-review", str(plan), "--cwd", str(tmp_path), "--goal", GOAL]) == 0
    assert len(json.loads(capsys.readouterr().out)["plan_sha256"]) == 64


def test_live_cli_with_codex_only(qualifying, tmp_path, monkeypatch, capsys):
    import asyncio
    from dataclasses import asdict

    from orch.cli import main

    cfg, snapshot, binary = qualifying
    asyncio.run(enroll(cfg, snapshot, A, B))
    scenario(binary, tasks=1)
    monkeypatch.setenv("ORCH_CODEX_BIN", str(binary))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", str(tmp_path / "absent"))
    approved = selection(cfg, [TASK], 42, epsilon=0)
    manifest = tmp_path / "selection.json"
    manifest.write_text(json.dumps({
        "version": 1, "policy": asdict(approved.review.policy),
        "plan_sha256": approved.plan_sha256,
        "task_safety": {key: dict(facts) for key, facts in approved.review.task_safety.items()},
        "max_assignments": 1, "max_reserved_usd": .25, "expires_at": approved.expires_at,
    }))
    database = tmp_path / "cli-runs.db"
    assert main(["--db", str(database), "run", "--router", "rules", "--workspace", "shared",
                 "--topology", "fanout", "--permissions", "edit", "--scheduler", "shadow",
                 "--no-tui", "--max-cost", "1", "--codex-auth", "api-key", "--registry",
                 str(cfg.registry_path), "--agent", B.spec, "--agent", A.spec, "--planner", A.spec,
                 "--ranking-policy", "cost", "--allow-codex-request", A.spec,
                 "--allow-codex-request", B.spec, "--no-evidence-collection",
                 "--exploration-live", str(manifest), "--cwd", str(cfg.cwd), GOAL]) == 0
    assert [(c["model"], c["effort"]) for c in calls(binary) if c["role"] == "worker"] == [(B.model, B.effort)]
    capsys.readouterr()
    assert main(["--db", str(database), "routing", "exploration", "coverage", "--live", "--run-id", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["overall"]["exact_propensity"] == 1
