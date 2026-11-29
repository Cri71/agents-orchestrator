"""Exercise rules routing with a synthetic catalog, real SQLite and fake agents."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from dataclasses import replace

import pytest

from orch import live_routing, supervisor
from orch.agents import AgentResult
from orch.cli import main
from orch.profiles import AgentProfile
from orch.router import recommend

from test_shadow_router import A, B, catalog


@pytest.fixture
def live(cfg, monkeypatch):
    cfg = replace(cfg, router="rules", workspace="shared", planner=A, reviewer=A,
                  profiles=[A, B], profiles_explicit=True, agents=2, max_cost=10, explore=0)
    snapshot = catalog()
    cfg.registry_path = cfg.cwd / "catalog.json"
    cfg.registry_path.write_text(snapshot.payload)
    directory = cfg.cwd / "private-attestations"  # synthetic directory, outside the mocked executor
    monkeypatch.setattr(live_routing, "_directory", lambda: directory)
    scope = live_routing.Invocation("/fake/claude", {}, "9.8.7", "fixture-context")
    monkeypatch.setattr(live_routing, "invocation", lambda _: scope)

    async def verify_agent(backend, profile, *args, **kwargs):
        return AgentResult(status="ok", model_resolved=profile.model, cost_usd=.125)

    monkeypatch.setattr(live_routing, "run_agent", verify_agent)
    return cfg, snapshot, scope


async def enroll(live, profiles=(A, B), estimates=(.5, .25)):
    cfg, snapshot, _ = live
    return [await live_routing.verify(cfg, snapshot, p, amount)
            for p, amount in zip(profiles, estimates)]


def fake_agents(monkeypatch, *, count=1, worker=None, role_cost=.25, review_failure=None):
    calls = []

    async def run(backend, profile, prompt, *args, **kwargs):
        calls.append(backend.command(prompt, profile))
        if "Your task (t" in prompt:
            if worker:
                return await worker(profile, prompt)
            return AgentResult(status="ok", text="worker result", model_resolved=profile.model,
                               cost_usd=.25)
        if len(calls) == 1:
            plan = {"tasks": [{"id": f"t{i}", "title": f"Task {i}", "prompt": "Synthetic"}
                              for i in range(1, count + 1)]}
            return AgentResult(status="ok", text=json.dumps(plan), model_resolved=profile.model,
                               cost_usd=role_cost)
        return AgentResult(status="failed" if review_failure else "ok", text="reviewed",
                           model_resolved=profile.model, cost_usd=role_cost, error=review_failure)

    monkeypatch.setattr(supervisor, "run_agent", run)
    return calls


def decisions(store, run_id):
    return [store.routing_decision(a["routing_decision_id"]) for a in store.attempts(run_id)]


@pytest.mark.parametrize("policy", ["balanced", "cost", "performance", "latency"])
@pytest.mark.parametrize("scheduler", ["shadow", "live"])
async def test_live_selects_ranked_model_and_records_exact_invocation(live, store, monkeypatch, policy, scheduler):
    cfg, snapshot, _ = live
    refs = await enroll(live)
    cfg.ranking_policy, cfg.scheduler = policy, scheduler
    calls = fake_agents(monkeypatch)
    sup = supervisor.Supervisor(cfg, store)
    run_id = await sup.run("fixture")
    assert sup.phase == "done", list(sup.logs)
    plan, worker, review = decisions(store, run_id)
    assert [d["role"] for d in (plan, worker, review)] == ["planner", "worker", "reviewer"]
    assert worker["router_mode"] == "rules" and worker["ranking"]["policy"]["name"] == policy
    assert worker["registry_hash"] == snapshot.content_hash
    assert worker["context"]["attestations"][B.spec] == [refs[1]]
    assert worker["recommendation"]["model"] == B.model
    assert worker["selection"]["profile"] == worker["recommendation"]
    assert worker["actual"]["model"] == worker["actual"]["model_resolved"] == B.model
    assert calls[1][calls[1].index("--model") + 1] == B.model
    assert calls[1][calls[1].index("--effort") + 1] == B.effort
    assert worker["reservation"] == {"estimated_usd": .25, "review_estimate_usd": .5,
                                     "id": worker["actual"]["attempt_id"], "state": "reconciled",
                                     "cost_usd": .25, "cost_source": "reported"}
    assert recommend(worker["candidates"], worker["policy"]) == (worker["recommendation"], worker["reason"])
    assert plan["actual"]["model"] == review["actual"]["model"] == A.model
    assert all(s.reserved == 0 and s.route is None and s.status == "idle" for s in [*sup.slots, sup.special])


@pytest.mark.parametrize("missing", [True, False])
async def test_missing_or_expired_attestation_abstains_before_planning(live, store, monkeypatch, missing):
    if not missing:
        await enroll(live)
        monkeypatch.setattr(live_routing, "VALID_FOR", 0)
    calls = fake_agents(monkeypatch)
    run_id = await supervisor.Supervisor(live[0], store).run("fixture")
    assert calls == []
    decision_id, = store.routing_abstentions(run_id)
    d = store.routing_decision(decision_id)
    assert d["actual"] is d["selection"] is d["reservation"] is None
    assert d["abstained"]
    expected = "attestation_missing" if missing else "attestation_expired"
    assert {c["budget_admission"]["candidate_evidence"][0]["source"] for c in d["candidates"]} == {expected}
    if not missing:
        assert all("evidence_expired" in c["reasons"] for c in d["candidates"])


async def test_pin_and_unsupported_profile_cannot_be_replaced(live, store, monkeypatch):
    cfg, _, _ = live
    await enroll(live)
    cfg.model = A.model
    cfg.profiles += [AgentProfile("codex", A.model)]
    cfg.agents = 3
    fake_agents(monkeypatch)
    sup = supervisor.Supervisor(cfg, store)
    run_id = await sup.run("fixture")
    assert sup.phase == "done", list(sup.logs)
    worker = decisions(store, run_id)[1]
    assert worker["actual"]["model"] == A.model
    by_backend = {(c["profile"]["backend"], c["profile"]["model"]): c for c in worker["candidates"]}
    assert "user_pin_conflict" in by_backend["claude", B.model]["reasons"]
    assert "backend_unsupported" in by_backend["codex", A.model]["reasons"]


@pytest.mark.parametrize(("agents", "cap", "first_cost", "expected_workers"), [
    (1, 5, .25, 2),        # one slot must never have two owners
    (2, 2.5, .75, 2),     # the second waits until actual spend replaces the first quote
    (2, 1.75, 1, 1),      # final available amount belongs to the mandatory reviewer
])
async def test_slot_budget_and_review_are_claimed_once(live, store, monkeypatch, agents, cap, first_cost,
                                                     expected_workers):
    cfg, _, _ = live
    cfg.agents, cfg.max_cost = agents, cap
    # Fixed reviewer A needs .5. If A is also a worker, one slot limits concurrency anyway.
    await enroll(live, estimates=(.5, 1))
    if agents == 2:
        cfg.profiles = [B]
    entered, release = asyncio.Event(), asyncio.Event()
    executions = []

    async def worker(profile, prompt):
        executions.append(profile)
        if len(executions) == 1:
            entered.set()
            await release.wait()
        return AgentResult(status="ok", text="done", model_resolved=profile.model, cost_usd=first_cost)

    fake_agents(monkeypatch, count=2, worker=worker)
    sup = supervisor.Supervisor(cfg, store)
    run = asyncio.create_task(sup.run("fixture"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert len(executions) == 1
        assert sum(slot.status == "busy" for slot in sup.slots) == 1
        active = next(slot for slot in sup.slots if slot.status == "busy")
        assert active.reserved == (.5 if agents == 1 else 1)
        assert len([a for a in store.attempts(sup.run_id) if a["role"] == "worker"]) == 1
    finally:
        release.set()
        run_id = await asyncio.wait_for(run, 5)
    assert len(executions) == expected_workers
    rows = decisions(store, run_id)
    assert sum(d["role"] == "reviewer" for d in rows) == 1
    assert all(slot.reserved == 0 for slot in sup.slots)
    if expected_workers == 1:
        decision_id, = store.routing_abstentions(run_id)
        d = store.routing_decision(decision_id)
        assert d["reason"] == "budget_blocks_candidates"
        assert d["candidates"][0]["budget_admission"]["review_reservation_usd"] == .5


async def test_retry_uses_new_attempt_and_reservation(live, store, monkeypatch):
    cfg, _, _ = live
    await enroll(live)
    attempts = []

    async def worker(profile, prompt):
        attempts.append(profile)
        return AgentResult(status="ok" if len(attempts) == 2 else "failed",
                           model_resolved=profile.model, cost_usd=.25)

    fake_agents(monkeypatch, worker=worker)
    sup = supervisor.Supervisor(cfg, store)
    run_id = await sup.run("fixture")
    assert sup.phase == "done", list(sup.logs)
    one, two = [d for d in decisions(store, run_id) if d["role"] == "worker"]
    assert attempts == [B, A]
    assert one["actual"]["status"] == "failed" and two["actual"]["status"] == "ok"
    assert one["reservation"]["id"] != two["reservation"]["id"]
    assert one["selection"]["slot"] != two["selection"]["slot"]


async def test_account_change_after_claim_prevents_invocation(live, store, monkeypatch):
    cfg, _, scope = live
    cfg.max_attempts = 1
    await enroll(live)
    calls = fake_agents(monkeypatch)
    original = supervisor.Supervisor._start_attempt

    def change_after_record(self, role, *args, **kwargs):
        attempt = original(self, role, *args, **kwargs)
        if role == "worker":
            monkeypatch.setattr(live_routing, "invocation",
                                lambda _: replace(scope, fingerprint="different-account"))
        return attempt

    monkeypatch.setattr(supervisor.Supervisor, "_start_attempt", change_after_record)
    sup = supervisor.Supervisor(cfg, store)
    run_id = await sup.run("fixture")
    assert len(calls) == 1
    d = decisions(store, run_id)[1]
    assert d["actual"]["status"] == "failed" and d["actual"]["model_resolved"] is None
    assert d["reservation"]["state"] == "released"
    assert sup.spent == .25 and all(s.reserved == 0 for s in sup.slots)


@pytest.mark.parametrize("failure", ["cancel", "executor_error", "decision_write"])
async def test_failed_or_cancelled_dispatch_releases_reservation(live, store, monkeypatch, failure):
    cfg, _, _ = live
    await enroll(live)
    entered = asyncio.Event()

    async def worker(profile, prompt):
        entered.set()
        if failure == "executor_error":
            raise OSError("synthetic process failure")
        await asyncio.Future()

    calls = fake_agents(monkeypatch, worker=worker)
    if failure == "decision_write":
        start = store.start_attempt

        def fail_worker(run_id, task_id, role, *args, **kwargs):
            if role == "worker":
                raise sqlite3.OperationalError("synthetic persistence failure")
            return start(run_id, task_id, role, *args, **kwargs)

        monkeypatch.setattr(store, "start_attempt", fail_worker)
    sup = supervisor.Supervisor(cfg, store)
    task = asyncio.create_task(sup.run("fixture"))
    if failure == "cancel":
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await asyncio.wait_for(task, 5)
    assert all(s.reserved == 0 and s.route is None and s.status == "idle" for s in sup.slots)
    if failure == "decision_write":
        assert len(calls) == 1
    else:
        d = decisions(store, sup.run_id)[-1]
        assert d["actual"]["status"] == ("cancelled" if failure == "cancel" else "failed")
        assert d["reservation"]["state"] == "released_cost_unknown"


async def test_unknown_cost_blocks_further_paid_dispatch(live, store, monkeypatch):
    cfg, _, _ = live
    cfg.agents = 1
    await enroll(live)

    async def worker(profile, prompt):
        return AgentResult(status="ok", text="done", model_resolved=profile.model)

    calls = fake_agents(monkeypatch, count=2, worker=worker)
    sup = supervisor.Supervisor(cfg, store)
    run_id = await sup.run("fixture")
    assert len(calls) == 2  # planner and one worker
    assert sup.phase == "failed" and sup.unknown_cost_attempts == 1
    blocked = [store.routing_decision(i) for i in store.routing_abstentions(run_id)]
    assert {d["role"] for d in blocked} == {"worker", "reviewer"}
    assert all("unknown_spend" in d["candidates"][0]["budget_admission"]["reasons"] for d in blocked)


def test_explicit_confirmation_and_strict_billing(live, monkeypatch, capsys):
    cfg, _, _ = live
    assert main(["routing", "verify", "--agent", A.spec, "--estimate-usd", "1"]) == 2
    assert "--confirm-model-call is required" in capsys.readouterr().err
    assert main(["--db", str(cfg.cwd / "strict.db"), "run", "fixture", "--strict-billing"]) == 2
    assert "billing_bound_unsupported" in capsys.readouterr().out
    assert main(["routing", "verify", "--agent", A.spec, "--estimate-usd", "1",
                 "--registry", str(cfg.registry_path), "--cwd", str(cfg.cwd),
                 "--confirm-model-call"]) == 0
    assert json.loads(capsys.readouterr().out)["profile"] == A.spec


async def test_verification_rejects_reported_model_mismatch(live, monkeypatch):
    cfg, snapshot, scope = live

    async def wrong_model(*args, **kwargs):
        return AgentResult(status="ok", model_resolved="different", cost_usd=.1)

    monkeypatch.setattr(live_routing, "run_agent", wrong_model)
    with pytest.raises(live_routing.RoutingUnavailable, match="did_not_observe_requested_model"):
        await live_routing.verify(cfg, snapshot, A, 1)
    assert live_routing.evidence(snapshot, A, scope, live_routing.time.time())[1].usd is None


@pytest.mark.parametrize("observed", [None, "different-model"])
async def test_unknown_or_mismatched_worker_model_is_never_accepted(live, store, monkeypatch, observed):
    cfg, _, _ = live
    cfg.max_attempts = 1
    await enroll(live)

    async def worker(profile, prompt):
        return AgentResult(status="ok", model_resolved=observed, cost_usd=.25)

    fake_agents(monkeypatch, worker=worker)
    sup = supervisor.Supervisor(cfg, store)
    run_id = await sup.run("fixture")
    assert sup.phase == "failed"
    _, worker = decisions(store, run_id)
    assert worker["actual"]["model"] == B.model
    assert worker["actual"]["model_resolved"] == observed
    assert worker["dispatch_failure"] == ("observed_model_unknown" if observed is None
                                           else "observed_model_mismatch")
    assert worker["reservation"]["state"] == "reconciled"


def test_local_probe_binds_executable_account_and_project_configuration(cfg, tmp_path, monkeypatch):
    ctx = live_routing.invocation
    home = tmp_path / "fixture-home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cfg.cwd = workspace
    monkeypatch.setenv("HOME", str(home))
    for name in tuple(live_routing.os.environ):
        if name.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "AWS_", "GOOGLE_")) or name in (
                "CLAUDE_CONFIG_DIR", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(live_routing, "sys", type("Linux", (), {"platform": "linux"}))
    binary = tmp_path / "claude-fixture"
    binary.write_text("fixture")
    binary.chmod(0o700)
    cfg.claude_bin = str(binary)
    reply = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
             "configDirectory": str(home / ".claude"), "email": "first@example.test", "orgId": "fixture"}
    probes = []
    original_stat = type(binary).stat
    stat_fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_size",
                   "st_mtime_ns", "st_ctime_ns")

    def observed_stat(path, *args, **kwargs):
        info = original_stat(path, *args, **kwargs)
        if path != binary:
            return info
        return SimpleNamespace(**{key: getattr(info, key) for key in stat_fields},
                               st_atime=info.st_atime + len(probes))

    monkeypatch.setattr(type(binary), "stat", observed_stat)

    def probe(argv, **kwargs):
        probes.append(argv)
        assert kwargs["cwd"] == workspace
        assert kwargs["env"]["HOME"] == str(home)
        stdout = json.dumps(reply) if argv[1] == "auth" else "9.8.7 (fixture)"
        return live_routing.subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr(live_routing.subprocess, "run", probe)
    monkeypatch.setattr(live_routing, "SANDBOX_TEMP_ROOTS", (tmp_path,))
    with pytest.raises(live_routing.RoutingUnavailable, match="executable_path_unverified"):
        ctx(cfg)
    monkeypatch.setattr(live_routing, "SANDBOX_TEMP_ROOTS", (home,))
    with pytest.raises(live_routing.RoutingUnavailable, match="attestation_storage_in_agent_write_scope"):
        ctx(cfg)
    assert not probes
    monkeypatch.setattr(live_routing, "SANDBOX_TEMP_ROOTS", ())
    first = ctx(cfg)
    assert first == ctx(cfg) and first.version == "9.8.7"
    assert [argv[1:] for argv in probes[:2]] == [["auth", "status", "--json"], ["--version"]]
    reply["email"] = "second@example.test"
    assert first != ctx(cfg)
    reply["email"] = "first@example.test"
    with monkeypatch.context() as unsafe:
        unsafe.setenv("PATH", f"{workspace}:{live_routing.os.defpath}")
        with pytest.raises(live_routing.RoutingUnavailable, match="executable_path_unverified"):
            ctx(cfg)
    binary.write_text("different executable")
    assert first != ctx(cfg)
    project = workspace / ".claude"
    project.mkdir()
    (project / "settings.local.json").write_text('{"env":{"ANTHROPIC_BASE_URL":"fixture"}}')
    with pytest.raises(live_routing.RoutingUnavailable, match="claude_settings_unverified"):
        ctx(cfg)


async def test_inflight_decision_is_inspectable_without_exposing_account(live, store, monkeypatch, capsys):
    cfg, _, _ = live
    await enroll(live)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def worker(profile, prompt):
        entered.set()
        await finish.wait()
        return AgentResult(status="ok", model_resolved=profile.model, cost_usd=.25)

    fake_agents(monkeypatch, worker=worker)
    sup = supervisor.Supervisor(cfg, store)
    task = asyncio.create_task(sup.run("fixture"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        decision = decisions(store, sup.run_id)[-1]
        assert decision["reservation"]["state"] == "active_or_interrupted"
        assert main(["--db", str(cfg.db_path), "routing", "show", str(decision["id"]), "--json"]) == 0
        serial = capsys.readouterr().out
        assert json.loads(serial)["selection"]["profile"]["model"] == B.model
        assert "fixture-context" not in serial
    finally:
        finish.set()
        await asyncio.wait_for(task, 5)
    assert store.routing_decision(decision["id"])["reservation"]["state"] == "reconciled"


@pytest.mark.parametrize("fault", [None, "open_pipe", "missing_model"])
async def test_fake_subprocess_verifies_and_dispatches_via_observed_model(
    cfg, tmp_path, monkeypatch, store, fault,
):
    home = tmp_path / "test-home"
    home.mkdir()
    workdir = tmp_path / "test-project"
    workdir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in tuple(live_routing.os.environ):
        if name.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "AWS_", "GOOGLE_")) or name in (
                "CLAUDE_CONFIG_DIR", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(live_routing, "sys", type("Linux", (), {"platform": "linux"}))
    # The synthetic CLI must run in the same sealed environment as the real one,
    # independently of how the test-runner Python finds its shared libraries.
    monkeypatch.setenv("PATH", live_routing.os.defpath)
    monkeypatch.setattr(live_routing, "SANDBOX_TEMP_ROOTS", ())
    binary = tmp_path / "fake-first-party-claude"
    binary.write_text("""#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
if args == ['--version']:
    print('9.8.7 (fixture)')
elif args == ['auth', 'status', '--json']:
    print(json.dumps(dict(loggedIn=True, authMethod='claude.ai', apiProvider='firstParty',
                         email='fixture@example.test', orgId='fixture', configDirectory=os.environ['HOME'] + '/.claude')))
else:
    model = args[args.index('--model') + 1]
    assert args[args.index('--effort') + 1] == 'medium'
    assert '--strict-mcp-config' in args and args[args.index('--setting-sources') + 1] == 'user'
    prompt = args[args.index('-p') + 1]
    if 'Your task (t' in prompt or 'ORCH_VERIFY' in prompt:
        output = 'OK'
    else:
        output = json.dumps(dict(tasks=[dict(id='t1', title='One', prompt='Synthetic')]))
    print(json.dumps(dict(type='system', model='untrusted-init')))
    print(json.dumps(dict(type='assistant', message=dict(model=model))))
    if 'Your task (t' in prompt and FAULT == 'missing_model':
        print(json.dumps(dict(type='assistant', message={})))
    if 'Your task (t' in prompt and FAULT == 'open_pipe':
        # The CLI leader exits normally but the descendant keeps stderr open.
        subprocess.Popen([sys.executable, '-c', 'import threading; threading.Event().wait(15)'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    print(json.dumps(dict(type='result', result=output, total_cost_usd=.125)))
""".replace("FAULT", repr(fault)))
    binary.chmod(0o700)
    cfg = replace(cfg, router="rules", cwd=workdir, workspace="shared", claude_bin=str(binary),
                  planner=B, profiles=[B], profiles_explicit=True, agents=1, max_cost=1,
                  review=False, max_attempts=1)
    snapshot = catalog()
    cfg.registry_path = tmp_path / "test-catalog.json"
    cfg.registry_path.write_text(snapshot.payload)
    await live_routing.verify(cfg, snapshot, B, .25)
    sup = supervisor.Supervisor(cfg, store)
    run_id = await asyncio.wait_for(sup.run("fixture"), 5)
    assert sup.phase == ("failed" if fault else "done"), list(sup.logs)
    rows = decisions(store, run_id)
    assert [d["actual"]["model_resolved"] for d in rows] == [
        B.model, None if fault == "missing_model" else B.model,
    ], list(sup.logs)
    assert sup.slots[0].status == "idle" and sup.slots[0].reserved == 0
    if fault == "open_pipe":
        assert store.attempts(run_id)[-1]["error"] == "subprocess_cleanup_timeout"


async def test_corrupt_or_wrong_snapshot_attestations_fail_closed(live, store, monkeypatch):
    cfg, snapshot, scope = live
    await enroll(live)
    path = live_routing._attestation_file(snapshot, A, scope)
    data = json.loads(path.read_bytes())
    path.write_text(json.dumps({**data, "estimate_usd": .01}))
    assert live_routing.evidence(snapshot, A, scope, live_routing.time.time())[1].source == "attestation_unverifiable"
    updated = catalog("retired")
    cfg.registry_path.write_text(updated.payload)
    calls = fake_agents(monkeypatch)
    run_id = await supervisor.Supervisor(cfg, store).run("fixture")
    assert calls == []
    decision_id, = store.routing_abstentions(run_id)
    d = store.routing_decision(decision_id)
    assert d["registry_hash"] == updated.content_hash
    assert all("model_retired" in c["reasons"] for c in d["candidates"])


async def test_two_admitted_workers_have_distinct_active_slots(live, store, monkeypatch):
    cfg, _, _ = live
    await enroll(live)
    entered, release = asyncio.Event(), asyncio.Event()
    executing = []

    async def worker(profile, prompt):
        executing.append(profile)
        if len(executing) == 2:
            entered.set()
        await release.wait()
        return AgentResult(status="ok", model_resolved=profile.model, cost_usd=.25)

    fake_agents(monkeypatch, count=2, worker=worker)
    sup = supervisor.Supervisor(cfg, store)
    task = asyncio.create_task(sup.run("fixture"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert executing == [B, A]
        assert sum(s.reserved for s in sup.slots) == .75
        _, one, two = decisions(store, sup.run_id)
        assert one["reservation"]["id"] != two["reservation"]["id"]
        assert one["selection"]["slot"] != two["selection"]["slot"]
        assert one["reservation"]["state"] == two["reservation"]["state"] == "active_or_interrupted"
    finally:
        release.set()
        await asyncio.wait_for(task, 5)
    assert sup.phase == "done"
    assert all(s.reserved == 0 and s.status == "idle" for s in sup.slots)


async def test_reported_overrun_never_silently_skips_required_review(live, store, monkeypatch):
    cfg, _, _ = live
    cfg.max_cost = 1
    await enroll(live)  # reserves .5 for review; the planner reports .25 and the worker quote is .25

    async def worker(profile, prompt):
        return AgentResult(status="ok", model_resolved=profile.model, cost_usd=.5)

    calls = fake_agents(monkeypatch, worker=worker)
    sup = supervisor.Supervisor(cfg, store)
    run_id = await sup.run("fixture")
    assert len(calls) == 2 and sup.phase == "failed"
    decision_id, = store.routing_abstentions(run_id)
    d = store.routing_decision(decision_id)
    assert d["role"] == "reviewer" and d["reason"] == "budget_blocks_candidates"
    assert d["actual"] is None and d["selection"] is None
    assert "budget_insufficient" in d["candidates"][0]["reasons"]


async def test_failed_mandatory_reviewer_cannot_yield_success(live, store, monkeypatch):
    cfg, _, _ = live
    await enroll(live)
    fake_agents(monkeypatch, review_failure="synthetic reviewer failure")
    sup = supervisor.Supervisor(cfg, store)
    run = await sup.run("fixture")
    assert sup.phase == "failed"
    assert decisions(store, run)[-1]["actual"]["status"] == "failed"
    assert any("required_review_failed" in line for line in sup.logs)


async def test_exact_decimal_limit_leaves_mandatory_review_affordable(live, store, monkeypatch):
    cfg, _, _ = live
    cfg.profiles, cfg.max_cost = [B], .4
    from decimal import Decimal

    async def verify_agent(backend, profile, *args, **kwargs):
        return AgentResult(status="ok", model_resolved=profile.model, cost_usd=.01)

    async def worker(profile, prompt):
        return AgentResult(status="ok", model_resolved=profile.model, cost_usd=.2)

    monkeypatch.setattr(live_routing, "run_agent", verify_agent)
    await enroll(live, estimates=(.1, .2))
    fake_agents(monkeypatch, worker=worker, role_cost=.1)
    sup = supervisor.Supervisor(cfg, store)
    run = await sup.run("fixture")
    assert sup.phase == "done", list(sup.logs)
    assert sup.spent == Decimal(".4")
    assert decisions(store, run)[-1]["context"]["budget_state"]["accounted_spend"] == "0.3"


@pytest.mark.parametrize("scheduler", ["shadow", "live"])
async def test_cold_start_modes_preserve_pinned_execution(live, monkeypatch, scheduler):
    from contextlib import closing

    from orch.cold_start import DEFAULT
    from orch.store import Store
    from orch.topology_advisor import TopologyPolicy

    cfg, _, _ = live
    await enroll(live, profiles=(B,), estimates=(.5,))
    cfg = replace(cfg, profiles=[B], agents=1, planner=B, reviewer=B, max_attempts=2,
                  scheduler=scheduler, max_cost=2)
    traces = []
    for mode in ("off", "shadow", "cold_start", "rules", "topology_off", "topology_rules"):
        root = cfg.cwd / mode
        root.mkdir()
        worker_count = 0
        commands = []

        async def fake(backend, profile, prompt, *args, commands=commands, **kwargs):
            nonlocal worker_count
            argv = backend.command(prompt, profile)
            commands.append((argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]))
            if "You are the planner" in prompt:
                plan = {"tasks": [{"id": "t1", "title": "First", "prompt": "One"},
                                  {"id": "t2", "title": "After first", "prompt": "Two", "depends_on": ["t1"]}]}
                return AgentResult(status="ok", text=json.dumps(plan), model_resolved=profile.model,
                                   cost_usd=.25, wall_ms=100)
            if "Your task (t" in prompt:
                worker_count += 1
                status = "failed" if worker_count == 1 else "ok"
                return AgentResult(status=status, text="worked", model_resolved=profile.model,
                                   cost_usd=.25, wall_ms=100)
            return AgentResult(status="ok", text="reviewed", model_resolved=profile.model,
                               cost_usd=.25, wall_ms=100)

        monkeypatch.setattr(supervisor, "run_agent", fake)
        with closing(Store(root / "run.db")) as store:
            router = {"cold_start": "shadow", "topology_off": "off", "topology_rules": "rules"}.get(mode, mode)
            sup = supervisor.Supervisor(replace(cfg, cwd=root, router=router,
                                                cold_start=DEFAULT if mode == "cold_start" else None,
                                                topology_advice=TopologyPolicy() if mode.startswith("topology_") else None,
                                                registry_path=cfg.registry_path if router != "off" else None), store)
            run = await sup.run("fixture")
            assert sup.phase == "done", list(sup.logs)
            attempts = store.attempts(run)
            trace = tuple(tuple(row[k] for k in ("task_key", "role", "agent", "model", "effort",
                                                 "status", "retry_reason", "cost_usd")) for row in attempts)
            traces.append((commands, trace, sup.spent, sup.final_output))
            assert [row["task_key"] for row in attempts if row["role"] == "worker"] == ["t1", "t1", "t2"]
            assert all(s.reserved == 0 for s in (*sup.slots, sup.special))
            config = json.loads(store.run(run)["config_json"])
            recorded = config.get("topology_advice")
            if mode.startswith("topology_"):
                assert recorded["pre_plan"]["advice"]["plan"] is None
                assert recorded["post_plan"]["advice"]["structure"]["depth"] == 2
                assert recorded["post_plan"]["advice"]["recommendation"] is None
            else:
                assert recorded is None
            if router == "rules" or mode == "cold_start":
                workers = [d for d in decisions(store, run) if d["role"] == "worker"]
                assert all(("cold_start" in d) == (mode == "cold_start") for d in workers)
                if router == "rules":
                    assert all(d["reservation"]["review_estimate_usd"] == .5 for d in workers)
                    assert all(d["reservation"]["state"] == "reconciled" for d in workers)
    assert all(trace == traces[0] for trace in traces)
