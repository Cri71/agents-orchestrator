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
                                  "independent_pass", "independent_failure", "independent_unknown",
                                  "selected_baseline_lost", "unselected_baseline_lost", "unselected_alternative_lost",
                                  "launch_failure", "authorization_failure", "candidate_write_failure",
                                  "workspace_changed", "expired_review"])
async def test_live_worker_assignment(qualifying, store, tmp_path, monkeypatch, case):
    cfg, snapshot, binary = qualifying
    await enroll(cfg, snapshot, A, B)
    if case == "unselected_alternative_lost":
        cfg = replace(cfg, reviewer=B)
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
    baseline_draw = case in ("baseline", "selected_baseline_lost", "unselected_alternative_lost")
    review = selection(cfg, tasks, seed(uid, not baseline_draw), epsilon=0 if case == "zero" else .20,
                       budget=.000001 if case == "resource" else .25,
                       limit=2 if case == "concurrent_resource" else 1,
                       safety={**SAFETY, "consequence": "high"} if case == "high_risk" else
                       {} if case == "unknown_risk" else SAFETY)
    if case == "plan_changed":
        review = replace(review, plan_sha256="f" * 64)
    if case == "expired_review":
        review = replace(review, expires_at=time.time() - 1)
    if case == "interactive":
        approved = review
        review = replace(review, review=exploration_shadow.Selection(review.review.policy, {}),
                         plan_sha256=None, interactive=True)

        async def reviewed(selection, goal, actual_plan, cwd, base_commit):
            assert exploration_live.plan_binding(goal, actual_plan, cwd, base_commit) == approved.plan_sha256
            assert not [c for c in calls(binary) if c["role"] == "worker"]
            return approved

        monkeypatch.setattr(exploration_live, "review_plan", reviewed)
    if case in ("persistence", "candidate_write_failure", "authorization_failure"):
        predicate = {
            "persistence": "1",
            "candidate_write_failure": f"json_extract(NEW.decision_json, '$.selection.profile.effort')='{A.effort}'",
            "authorization_failure": "json_type(NEW.decision_json, '$.exploration_authorization') IS NOT NULL",
        }[case]
        store.conn.execute(f"""CREATE TRIGGER reject_claim BEFORE UPDATE ON routing_decisions
                            WHEN {predicate} BEGIN SELECT RAISE(ABORT, 'fixture failure'); END""")
    if case in ("rejected", "selected_baseline_lost", "unselected_baseline_lost", "unselected_alternative_lost"):
        original = supervisor.Supervisor._revalidate_live_claim
        lost = A if case in ("rejected", "unselected_alternative_lost") else B

        def lost_receipt(self, slot, task, attempt_id):
            from orch import attestations

            with monkeypatch.context() as patch:
                verify = attestations.shared_evidence

                def changed(cfg, snapshot, profile, invocation, now):
                    env, quote = verify(cfg, snapshot, profile, invocation, now)
                    return (replace(env, evidence=()), quote) if profile == lost else (env, quote)

                patch.setattr(attestations, "shared_evidence", changed)
                return original(self, slot, task, attempt_id)

        monkeypatch.setattr(supervisor.Supervisor, "_revalidate_live_claim", lost_receipt)
    if case == "launch_failure":
        from orch import agents

        spawn = agents.asyncio.create_subprocess_exec

        async def fail_worker(*argv, **kwargs):
            if "Your task (t" in argv[-1]:
                raise PermissionError("fixture spawn failure")
            return await spawn(*argv, **kwargs)

        monkeypatch.setattr(agents.asyncio, "create_subprocess_exec", fail_worker)
    if case == "workspace_changed":
        pick = supervisor.Supervisor._pick_live_rules_slot

        def edited(self, task, pool, decision, scope):
            (cfg.cwd / "unreviewed.py").write_text("fixture = True\n")
            return pick(self, task, pool, decision, scope)

        monkeypatch.setattr(supervisor.Supervisor, "_pick_live_rules_slot", edited)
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
    no_launch = case in ("rejected", "selected_baseline_lost", "launch_failure", "authorization_failure")
    assert result.phase == ("failed" if no_launch else "done"), list(result.logs)
    invocations = [c for c in calls(binary) if c["role"] in ("planner", "worker", "reviewer")]
    protected = {"planner": cfg.planner, "reviewer": cfg.reviewer}
    assert all((c["model"], c["effort"]) == (protected[c["role"]].model, protected[c["role"]].effort)
               for c in invocations if c["role"] != "worker")
    workers = [a for a in store.attempts(run) if a["role"] == "worker"]
    first = store.routing_decision(workers[0]["routing_decision_id"])
    if case in ("persistence", "candidate_write_failure"):
        assert "exploration_live" not in first
        assert first["actual"]["effort"] == B.effort
        assert store.conn.execute("SELECT count(*) FROM routing_decisions WHERE role='worker'").fetchone()[0] == 1
        from orch.exploration_report import live_report

        assert live_report(store, run_id=run)["overall"]["fallbacks"] == 1
        return
    saved = exploration_live.checked_assignment(first)
    outcome = exploration_live.attribution(first, saved)
    independent = case.startswith("independent_")
    sampled_alternative = independent or case in (
        "alternative", "count", "concurrent_resource", "rejected", "retry", "interactive",
        "unselected_baseline_lost", "launch_failure", "authorization_failure")
    assert saved["exploration_assignment"] is sampled_alternative
    assert first["selection"]["profile"]["effort"] == (A.effort if sampled_alternative else B.effort)
    if no_launch:
        assert outcome["actual_action_propensity"] is None
        assert outcome["authorization"] == (None if case == "authorization_failure" else
                                              "identity_mapping" if case == "launch_failure" else
                                              "selected_context_changed")
        assert workers[0]["retry_reason"] == ("codex_spawn_failed" if case == "launch_failure" else
                                               "live_context_changed")
        assert not [c for c in invocations if c["role"] == "worker"]
    elif case in ("unselected_baseline_lost", "unselected_alternative_lost"):
        assert outcome["authorization"] == "uncertified_action_mapping"
        assert outcome["process_started"] is True and outcome["actual_action_propensity"] is None
    else:
        assert outcome["actual_action_propensity"] == ("1/5" if sampled_alternative else
                                                       "4/5" if case == "baseline" else "1")
        assert outcome["process_started"] is True
    if case in ("expired_review", "workspace_changed"):
        assert saved["state_at_draw"]["suppression"] == ("reviewed_workspace_changed" if case == "workspace_changed"
                                                         else "plan_review_changed_or_expired")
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
        assert actual["confirmed"] == (None if no_launch else actual["requested"])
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
            assert evidence_summary["profiles"][A.spec]["cache_read_input_tokens"] == 5
            assert evidence_summary["process_starts"] == evidence_summary["completed_invocations"] == 1
    if case == "alternative":
        from copy import deepcopy

        from orch.execution_facts import KEY

        for alteration in ({"version": 2}, {"actual_action_propensity": None}):
            malformed = deepcopy(doc)
            malformed.pop("sha256")
            next(row["exploration_live"] for row in malformed["record"]["routing"]
                 if "exploration_live" in row).update(alteration)
            with pytest.raises(ValueError, match="contradictory live assignment"):
                evidence_collection.validate(evidence_collection.sealed(malformed))
        stored = json.loads(workers[0]["result_json"])
        stored[KEY]["exploration_live"]["actual_action_propensity"] = "1/2"
        store.update_attempt(workers[0]["id"], result_json=json.dumps(stored))
        with Archive(archive) as published, pytest.raises(ValueError, match="invalid live action propensity"):
            evidence_collection.capture(store, run, published)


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


@pytest.mark.parametrize("owned", [True, False])
async def test_live_approval_tracks_reviewed_dependent_edits(qualifying, store, monkeypatch, owned):
    cfg, snapshot, binary = qualifying
    await enroll(cfg, snapshot, A, B)
    tasks = [{**TASK, "files": ["source.py"]},
             {**TASK, "id": "t2", "title": "Task 2", "depends_on": ["t1"], "files": ["result.py"]}]
    (cfg.cwd / "source.py").write_text("initial = True\n")
    approved = selection(cfg, tasks, 42, limit=2, budget=.8)
    plan = supervisor.Supervisor._plan

    async def fixture_plan(self):
        await plan(self)
        return parse_plan(json.dumps({"tasks": tasks}), 20)

    monkeypatch.setattr(supervisor.Supervisor, "_plan", fixture_plan)
    run_agent = supervisor.run_agent

    async def edit_after_worker(backend, profile, prompt, cwd, *args, **kwargs):
        result = await run_agent(backend, profile, prompt, cwd, *args, **kwargs)
        if "Your task (t1:" in prompt:
            (cwd / ("source.py" if owned else "other.py")).write_text("changed = True\n")
        return result

    monkeypatch.setattr(supervisor, "run_agent", edit_after_worker)
    run = supervisor.Supervisor(replace(cfg, exploration_live=approved), store)
    run_id = await run.run(GOAL)
    assert run.phase == "done", list(run.logs)
    assert [c["task"] for c in calls(binary) if c["role"] == "worker"] == ["t1", "t2"]
    first, dependent = [exploration_live.checked_assignment(store.routing_decision(a["routing_decision_id"]))
                        for a in store.attempts(run_id) if a["role"] == "worker"]
    assert first["distribution"]["effective_epsilon"] == "1/5"
    assert dependent["distribution"]["effective_epsilon"] == ("1/5" if owned else "0")
    assert dependent["state_at_draw"]["suppression"] == (None if owned else "reviewed_workspace_changed")


async def test_terminal_plan_review_can_be_declined_and_cancelled(tmp_path, monkeypatch):
    import asyncio
    import os
    import sys

    primary, terminal = os.openpty()
    with os.fdopen(terminal) as stdin:
        try:
            monkeypatch.setattr(sys, "stdin", stdin)
            plan = parse_plan(json.dumps({"tasks": [TASK]}), 20)
            review = exploration_shadow.Selection(
                exploration.Config(enabled=True, epsilon=.1, seed=42, allow_profiles=(A.spec,)), {})
            selection = exploration_live.Selection(review, None, time.time() + 10, 1, .25, interactive=True)
            review_task = asyncio.create_task(exploration_live.review_plan(selection, GOAL, plan, tmp_path, None))
            await asyncio.sleep(0)
            assert not review_task.done()
            os.write(primary, b"\n")
            assert await asyncio.wait_for(review_task, 1) is selection
            review_task = asyncio.create_task(exploration_live.review_plan(selection, GOAL, plan, tmp_path, None))
            await asyncio.sleep(0)
            review_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await review_task
        finally:
            os.close(primary)


@pytest.fixture
def interactive_case(qualifying, store, tmp_path, monkeypatch, request):
    import os
    import sys

    cfg, snapshot, binary = qualifying
    archive = tmp_path / "interactive-archive"
    evidence = tmp_path / "interactive-evidence.db"
    with Archive(archive, initialize="observational"):
        pass
    Store(evidence).close()
    monkeypatch.setattr(evidence_collection, "uuid4", lambda: SimpleNamespace(hex="interactive-fixture"))
    monkeypatch.setattr(supervisor.gitutil, "orch_commit", lambda: "b" * 40)
    approved = selection(cfg, [TASK], seed(digest("interactive-fixture"), True))
    interactive = replace(approved, review=exploration_shadow.Selection(approved.review.policy, {}),
                          plan_sha256=None, interactive=True)
    case = getattr(request, "param", None)
    response = {"plan_sha256": approved.plan_sha256,
                "task_safety": {k: dict(v) for k, v in approved.review.task_safety.items()}}
    if case == "wrong_digest":
        response["plan_sha256"] = "f" * 64
    if case == "missing_approval":
        response["task_safety"] = {}
    if case == "risk_abstention":
        next(iter(response["task_safety"].values()))["requires_abstention"] = True
    if case == "expired":
        interactive = replace(interactive, expires_at=time.time() - 1)
    primary, terminal = os.openpty()
    with closing(os.fdopen(primary, "wb", buffering=0)) as keyboard, os.fdopen(terminal) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        keyboard.write(("\n" if case == "decline" else json.dumps(response) + "\n").encode())
        cfg = replace(cfg, exploration_live=interactive, evidence_archive=archive, evidence_db=evidence)
        yield cfg, snapshot, binary, approved


async def test_interactive_claim_is_inspectable_before_run_finishes(interactive_case, store, capsys):
    import asyncio
    import sqlite3
    from copy import deepcopy
    from pathlib import Path

    from orch.cli import main
    from orch.requested_evidence import execution_protocol

    cfg, snapshot, binary, approved = interactive_case
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1, mode="hold")
    database = Path(store.conn.execute("PRAGMA database_list").fetchone()["file"])
    runner = supervisor.Supervisor(cfg, store)
    work = asyncio.create_task(runner.run(GOAL))
    try:
        async def wait_for_worker():
            while not any(call["role"] == "worker" for call in calls(binary)):
                assert not work.done(), list(runner.logs)
                await asyncio.sleep(.01)

        await asyncio.wait_for(wait_for_worker(), 4)
        with closing(Store(database, read_only=True)) as reader:
            run = reader.run(runner.run_id)
            assert run["finished_at"] is None
            decision, = [reader.routing_decision(a["routing_decision_id"])
                         for a in reader.attempts(runner.run_id) if a["role"] == "worker"]
            saved = exploration_live.checked_assignment(decision)
            binding = json.loads(run["config_json"])["_exploration_live"]
            assert binding["interactive"] is True and saved["approval_mode"] == "interactive"
            assert binding["review_expires_at"] == saved["review_expires_at"] == approved.expires_at
            assert saved["plan_sha256"] == binding["plan_sha256"]
            assert saved["plan_sha256"] == approved.plan_sha256
            assert saved["distribution"]["effective_epsilon"] == "1/5"
            config = json.loads(run["config_json"])
            assert execution_protocol(run, config) == execution_protocol(
                run, {**config, "_exploration_live": {**binding, "plan_sha256": None}})
        with closing(Store(database)) as writer:
            writer.update_run(runner.run_id, config_updates={"_fixture_metadata": {"preserve": True}})
            with pytest.raises(sqlite3.OperationalError, match="approval was not persisted"):
                writer.commit_live_review(runner.run_id, binding, binding)
            tampered = deepcopy(binding)
            tampered["task_reviews"][saved["binding"]] = "f" * 64
            writer.update_run(runner.run_id, config_updates={"_exploration_live": tampered})
            try:
                with pytest.raises(ValueError, match="task approval binding mismatch"):
                    exploration_live.checked_assignment(writer.routing_decision(decision["id"]))
            finally:
                writer.update_run(runner.run_id, config_updates={"_exploration_live": binding})
        assert main(["--db", str(database), "routing", "show", str(decision["id"])]) == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown["exploration_outcome"]["actual_action_propensity"] is None
        assert main(["--db", str(database), "routing", "exploration", "coverage",
                     "--live", "--run-id", str(runner.run_id)]) == 0
        coverage = json.loads(capsys.readouterr().out)["overall"]
        assert coverage["claims"] == coverage["authorized_alternatives"] == 1
        assert coverage["completed_invocations"] == coverage["process_starts"] == 0
    finally:
        binary.with_suffix(".release").touch()
        await asyncio.wait_for(work, 8)
    assert runner.phase == "done"
    final = json.loads(store.run(runner.run_id)["config_json"])
    assert final["_exploration_live"] == binding
    assert final["_fixture_metadata"] == {"preserve": True}


@pytest.mark.parametrize("interactive_case", ["decline", "wrong_digest", "missing_approval", "expired",
                                              "risk_abstention", "changed_scope", "changed_dependency",
                                              "changed_revision"], indirect=True)
async def test_interactive_invalid_or_inapplicable_approval_uses_baseline(interactive_case, store, monkeypatch,
                                                                       request):
    cfg, snapshot, binary, _ = interactive_case
    await enroll(cfg, snapshot, A, B)
    case = request.node.callspec.params["interactive_case"]
    scenario(binary, tasks=2 if case == "changed_dependency" else 1)
    if case in ("changed_scope", "changed_dependency"):
        plan = supervisor.Supervisor._plan

        async def changed(self):
            actual = await plan(self)
            if case == "changed_scope":
                actual[0].prompt += " altered scope"
            else:
                actual[1].depends_on = [actual[0].key]
            return actual

        monkeypatch.setattr(supervisor.Supervisor, "_plan", changed)
    if case == "changed_revision":
        monkeypatch.setattr(supervisor.gitutil, "head_commit", lambda cwd: "f" * 40)
    runner = supervisor.Supervisor(cfg, store)
    run_id = await runner.run(GOAL)
    assert runner.phase == "done"
    worker_calls = [call for call in calls(binary) if call["role"] == "worker"]
    assert worker_calls and all(call["model"] == B.model for call in worker_calls)
    for attempt in store.attempts(run_id):
        if attempt["role"] == "worker":
            decision = store.routing_decision(attempt["routing_decision_id"])
            saved = exploration_live.checked_assignment(decision)
            if case == "risk_abstention":
                assert saved["pool"]["reason"] == "task_risk_policy_abstention"
                assert saved["distribution"]["effective_epsilon"] == "0"
            else:
                assert saved is None
    config = json.loads(store.run(run_id)["config_json"])["_exploration_live"]
    assert (config["plan_sha256"] is not None) is (case == "risk_abstention")
    assert runner._live_assignments == 0


@pytest.mark.parametrize("failure", ["rollback", "acknowledgement_lost", "cancel_after_commit"])
async def test_interactive_approval_persistence_failure(interactive_case, store, monkeypatch, failure):
    import asyncio
    import sqlite3

    cfg, snapshot, binary, approved = interactive_case
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    if failure == "rollback":
        store.conn.execute("""CREATE TRIGGER reject_review BEFORE UPDATE OF config_json ON runs
                              WHEN json_type(NEW.config_json, '$._exploration_live.task_reviews')='object'
                              BEGIN SELECT RAISE(ABORT, 'private fixture diagnostic'); END""")
    else:
        commit = store.commit_live_review

        def lost_result(*args):
            commit(*args)
            if failure == "cancel_after_commit":
                raise asyncio.CancelledError
            raise sqlite3.OperationalError("private fixture diagnostic")

        monkeypatch.setattr(store, "commit_live_review", lost_result)
    runner = supervisor.Supervisor(cfg, store)
    if failure == "cancel_after_commit":
        with pytest.raises(asyncio.CancelledError):
            await runner.run(GOAL)
    else:
        await runner.run(GOAL)
        assert runner.phase == "done"
        assert any("live task review persistence unavailable" in line for line in runner.logs)
        assert not any("private fixture diagnostic" in line for line in runner.logs)
    run_id = runner.run_id
    config = json.loads(store.run(run_id)["config_json"])["_exploration_live"]
    assert config["plan_sha256"] == (None if failure == "rollback" else approved.plan_sha256)
    assert ("task_reviews" in config) is (failure != "rollback")
    assert [(row["model"], row["effort"]) for row in calls(binary) if row["role"] == "worker"] == (
        [] if failure == "cancel_after_commit" else [(B.model, B.effort)])
    assert runner._live_assignments == 0
    assert not store.conn.execute(
        "SELECT 1 FROM routing_decisions WHERE json_type(decision_json, '$.exploration_live') IS NOT NULL"
    ).fetchall()


@pytest.mark.parametrize("boundary", ["record_live_claim", "authorise_live_claim"])
async def test_store_rejects_stale_interactive_binding(interactive_case, store, monkeypatch, boundary):
    cfg, snapshot, binary, _ = interactive_case
    await enroll(cfg, snapshot, A, B)
    scenario(binary, tasks=1)
    original = getattr(store, boundary)

    def changed(*args):
        approval = json.loads(store.run(1)["config_json"])["_exploration_live"]
        store.update_run(1, config_updates={"_exploration_live": {**approval, "plan_sha256": "f" * 64}})
        return original(*args)

    monkeypatch.setattr(store, boundary, changed)
    runner = supervisor.Supervisor(cfg, store)
    await runner.run(GOAL)
    chosen = [call["model"] for call in calls(binary) if call["role"] == "worker"]
    if boundary == "record_live_claim":
        assert chosen == [B.model]
        assert runner.phase == "done" and runner._live_assignments == 0
        assert store.conn.execute(
            "SELECT count(*) FROM routing_decisions WHERE role='worker' AND task_id IS NOT NULL"
        ).fetchone()[0] == 1
    else:
        assert not chosen
        assert runner.phase == "failed" and runner._live_assignments == 1
        worker, = [a for a in store.attempts(1) if a["role"] == "worker"]
        record = store.routing_decision(worker["routing_decision_id"])
        assert "exploration_authorization" not in record
        assert worker["retry_reason"] == "live_context_changed"


@pytest.mark.parametrize("boundary", ["before_review_write", "inside_review_write", "after_review_commit",
                                      "after_worker_claim", "after_authorization", "after_finalization"])
async def test_interactive_approval_abrupt_exit(interactive_case, store, tmp_path, monkeypatch, request, capsys,
                                                boundary):
    import asyncio
    import os
    import subprocess
    import sys
    from pathlib import Path

    from orch.cli import main
    from orch.evidence_ingestion import ingest, reconcile

    exit_code = 73
    marker = os.environ.get("ORCH_TEST_APPROVAL_CRASH")
    if marker:
        cfg, snapshot, binary, approved = interactive_case
        database = store.conn.execute("PRAGMA database_list").fetchone()["file"]
        Path(marker).write_text(json.dumps({"db": database, "binary": str(binary), "digest": approved.plan_sha256,
                                            "archive": str(cfg.evidence_archive), "evidence": str(cfg.evidence_db)}))
        await enroll(cfg, snapshot, A, B)
        scenario(binary, tasks=1)

        def stop():
            os._exit(exit_code)

        if boundary == "inside_review_write":
            store.conn.create_function("fixture_stop", 0, stop)
            store.conn.execute("""CREATE TEMP TRIGGER crash_review AFTER UPDATE OF config_json ON runs
                                  WHEN json_type(NEW.config_json, '$._exploration_live.task_reviews')='object'
                                  BEGIN SELECT fixture_stop(); END""")
        else:
            method = {"before_review_write": "commit_live_review", "after_review_commit": "commit_live_review",
                      "after_worker_claim": "record_live_claim", "after_authorization": "authorise_live_claim",
                      "after_finalization": "update_run"}[boundary]
            original = getattr(store, method)

            def interrupt(*args, **kwargs):
                if boundary == "before_review_write":
                    stop()
                outcome = original(*args, **kwargs)
                if boundary != "after_finalization" or kwargs.get("finished_at") is not None:
                    stop()
                return outcome

            monkeypatch.setattr(store, method, interrupt)
        await supervisor.Supervisor(cfg, store).run(GOAL)
        pytest.fail("crash boundary was not reached")

    location = tmp_path / "child.json"
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pytest", "-q", request.node.nodeid, "--basetemp", str(tmp_path / "child"),
        cwd=request.config.rootpath, env={**os.environ, "ORCH_TEST_APPROVAL_CRASH": str(location)},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(child.communicate(), 45)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    assert child.returncode == exit_code, output.decode(errors="replace")
    paths = json.loads(location.read_text())
    database, archive_path, evidence_path, binary = map(Path, (
        paths["db"], paths["archive"], paths["evidence"], paths["binary"]))
    committed = boundary not in ("before_review_write", "inside_review_write")
    claimed = boundary in ("after_worker_claim", "after_authorization", "after_finalization")
    finalized = boundary == "after_finalization"
    with closing(Store(database, read_only=True)) as reader, Archive(archive_path) as archive:
        run_id = 1
        run = reader.run(run_id)
        assert (run["finished_at"] is not None) is finalized
        config = json.loads(run["config_json"])["_exploration_live"]
        assert config["plan_sha256"] == (paths["digest"] if committed else None)
        assert ("task_reviews" in config) is committed
        claims = reader.conn.execute(
            "SELECT id FROM routing_decisions WHERE json_type(decision_json,'$.exploration_live')='object'").fetchall()
        assert len(claims) == int(claimed)
        if claimed:
            decision_id = claims[0]["id"]
            record = reader.routing_decision(decision_id)
            assert exploration_live.checked_assignment(record)["plan_sha256"] == paths["digest"]
            assert (record["actual"] is None) is (boundary == "after_worker_claim")
            assert main(["--db", str(database), "routing", "show", str(decision_id)]) == 0
            outcome = json.loads(capsys.readouterr().out)["exploration_outcome"]
            assert outcome["process_started"] is (True if finalized else None)
            assert outcome["actual_action_propensity"] == ("1/5" if finalized else None)
        assert main(["--db", str(database), "routing", "exploration", "coverage", "--live", "--run-id", "1"]) == 0
        coverage = json.loads(capsys.readouterr().out)["overall"]
        assert coverage["claims"] == coverage["assignments_consumed"] == int(claimed)
        assert coverage["completed_invocations"] == int(finalized)
        assert coverage["unknown_starts"] == int(boundary == "after_authorization")
        assert [call["model"] for call in calls(binary) if call["role"] == "worker"] == (
            [A.model] if finalized else [])
        assert list(archive.names()) == ["archive.json"]
        if finalized:
            status, identity = evidence_collection.capture(reader, run_id, archive)
            assert status == "published"
            assert evidence_collection.capture(reader, run_id, archive) == ("duplicate", identity)
            assert ingest(archive, identity, evidence_path)["committed"]["observations"] == 1
            assert ingest(archive, identity, evidence_path)["status"] == "identical"
            assert reconcile(archive, evidence_path, apply=False)["counts"] == {"identical": 1}
        else:
            assert evidence_collection.capture(reader, run_id, archive) == ("pending", None)
            assert list(archive.names()) == ["archive.json"]
    if claimed:
        with closing(Store(database)) as writer:
            fresh = writer.create_run("unrelated fixture", str(tmp_path), {})
            with pytest.raises(ValueError, match="invalid live exploration claim"):
                writer.start_attempt(fresh, record["task_id"], "worker", record["selection"]["slot"],
                                     **record["selection"]["profile"], decision_id=decision_id)
            assert not writer.attempts(fresh)
