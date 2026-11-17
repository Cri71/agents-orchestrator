"""Durable dispatch snapshots and distinct CLI/execution/run timing boundaries."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from orch import store as store_module
from orch import supervisor as supervisor_module
from orch.checks import CheckResult
from orch.cli import main
from orch.metrics import compute_run_metrics
from orch.supervisor import Supervisor
from orch.workspace import Workspace
from test_bench import make_repo
from test_scheduler import FAST, add_history


@pytest.fixture
def clock(monkeypatch):
    import time

    value = SimpleNamespace(now=1000.0)
    fake = SimpleNamespace(time=lambda: value.now, strftime=time.strftime)
    monkeypatch.setattr(supervisor_module, "time", fake)
    monkeypatch.setattr(store_module, "time", fake)
    return value


@pytest.mark.parametrize("topology", ["solo", "fanout"])
async def test_dispatch_snapshot_retries_and_queue_wait(cfg, store, monkeypatch, clock, topology):
    cfg.topology, cfg.agents, cfg.profiles = topology, 1, [FAST]
    cfg.profiles_explicit, cfg.prior_k = True, 10
    monkeypatch.setenv("FAKE_TAGS", '{"type":"code","difficulty":"easy"}')
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"x","type":"code","difficulty":"easy"}]}')
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t1")
    add_history(store, FAST, "code", "easy", 5, 60000, 1, pred_ms=30000)
    sup = Supervisor(cfg, store)
    original = supervisor_module.run_agent
    snapshots = []
    pick = sup._pick_slot

    def delayed_pick(task):
        clock.now += 0.25  # deterministic ready-to-dispatch wait, including retry
        return pick(task)

    async def agent(*args, **kwargs):
        if "Your task (" not in args[2]:
            return await original(*args, **kwargs)
        row = store.attempts(sup.run_id)[-1]
        p = sup.sched.pred.predict(FAST, "code", "easy")
        assert row["pred_ms"] == int(p.ms)
        assert row["pred_success"] == p.success
        assert row["pred_quality_se"] == p.quality_se
        assert row["pred_n"] == p.n == 5
        assert row["pred_w"] == p.w == pytest.approx(1 / 3)
        assert row["pred_source"] == "blended"
        assert row["pred_tokens"] == int(p.tokens)
        assert row["pred_cost"] == p.cost
        assert row["pred_quality"] == p.quality
        assert row["rank_ms"] is not None and row["slack_ms"] is not None
        assert json.loads(row["sched_json"])["speed"] != 1  # raw pred_ms is uncorrected
        snapshots.append(dict(row))
        result = await original(*args, **kwargs)
        clock.now += 2
        return result

    monkeypatch.setattr(sup, "_pick_slot", delayed_pick)
    monkeypatch.setattr(supervisor_module, "run_agent", agent)
    run = await sup.run("x")
    workers = [a for a in store.attempts(run) if a["role"] == "worker"]
    assert [(a["status"], a["retry_reason"]) for a in workers] == [("failed", "failed"), ("ok", None)], "\n".join(sup.logs)
    for a, snapshot in zip(workers, snapshots):
        assert all(a[k] == snapshot[k] for k in snapshot if k.startswith("pred_"))
        assert a["queue_wait_ms"] == 250
        assert a["ready_at"] <= a["started_at"] <= a["finished_at"]
        assert a["execution_started_at"] <= a["started_at"]
        assert a["execution_finished_at"] >= a["finished_at"]
        assert (a["backend"], a["model"], a["effort"]) == ("claude", "fast", None)
        assert a["model_resolved"] == "fast" and a["cost_source"] == "reported"
    assert workers[1]["ready_at"] >= workers[0]["execution_finished_at"]
    m = store.run_metrics(run)
    assert m["queue_wait_mean_ms"] == m["queue_wait_max_ms"] == 250
    # New history cannot retroactively change the stored dispatch snapshots.
    add_history(store, FAST, "code", "easy", 10, 900000, 9)
    assert [a["pred_ms"] for a in store.attempts(run) if a["role"] == "worker"] == [a["pred_ms"] for a in snapshots]


async def test_execution_includes_checks_and_integration_but_excludes_final_phases(cfg, store, tmp_path, monkeypatch, clock):
    repo = tmp_path / "repo"
    make_repo(repo)
    cfg.cwd, cfg.agents, cfg.checks = repo, 1, ["acceptance"]
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"x"}]}')
    monkeypatch.setenv("FAKE_WRITE", "source.py=value = 1\n")
    versions = Supervisor._cli_versions

    async def measured_versions(self):
        result = await versions(self)
        clock.now += 4
        return result

    monkeypatch.setattr(Supervisor, "_cli_versions", measured_versions)
    original = supervisor_module.run_agent
    commit = Workspace.commit
    calls = 0

    async def agent(*args, **kwargs):
        result = await original(*args, **kwargs)
        seconds = 2 if "Your task (" in args[2] else (11 if "You are the reviewer" in args[2] else 1)
        clock.now += seconds
        result.wall_ms = seconds * 1000
        return result

    async def check(command, cwd, timeout):
        nonlocal calls
        calls += 1
        seconds = 3 if calls == 1 else 7
        clock.now += seconds
        return CheckResult(command, "custom", 0, True, seconds * 1000, "ok")

    def integration(self, wt, message):
        files = commit(self, wt, message)
        clock.now += 5
        return files

    monkeypatch.setattr(supervisor_module, "run_agent", agent)
    monkeypatch.setattr(supervisor_module, "run_check", check)
    monkeypatch.setattr(Workspace, "commit", integration)
    run = await Supervisor(cfg, store).run("x")
    m = store.run_metrics(run)
    worker = next(a for a in store.attempts(run) if a["role"] == "worker")
    assert worker["wall_ms"] == 2000
    assert worker["execution_span_ms"] == 10000  # CLI 2 + attempt check 3 + integration 5
    assert store.tasks(run)[0]["execution_span_ms"] == 10000
    assert m["makespan_ms"] == 2000  # legacy definition deliberately preserved
    assert m["execution_makespan_ms"] == 10000
    assert m["wall_ms"] == 33000  # CLI versions 4 + plan 1 + execution 10 + final 7 + review 11
    assert m["execution_parallelism"] == m["execution_utilization"] == 0.2
    assert compute_run_metrics(store, run, 1)["execution_makespan_ms"] == 10000
    assert worker["files_changed_n"] == 1 and worker["merge_status"] == "merged"


@pytest.mark.parametrize("partial", [False, True])
async def test_cancelled_worker_records_partial_telemetry_and_execution(cfg, store, tmp_path, monkeypatch, clock, partial):
    cfg.cwd = tmp_path / "repo"
    make_repo(cfg.cwd)
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"x"}]}')
    started = asyncio.Event()
    original = supervisor_module.run_agent

    async def agent(*args, **kwargs):
        if "Your task (" not in args[2]:
            return await original(*args, **kwargs)
        (args[3] / "partial.py").write_text("partial = True\n")
        result = supervisor_module.AgentResult(status="running", model_resolved="resolved-test")
        if partial:
            result.input_tokens, result.output_tokens, result.cost_usd = 10, 2, 0.3
        args[6](result)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            clock.now += 4
            result.wall_ms = 4000
            args[6](result)

    monkeypatch.setattr(supervisor_module, "run_agent", agent)
    sup = Supervisor(cfg, store)
    future = asyncio.create_task(sup.run("x"))
    await asyncio.wait_for(started.wait(), 5)
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    a = next(a for a in store.attempts(sup.run_id) if a["role"] == "worker")
    assert (a["status"], a["retry_reason"], a["wall_ms"]) == ("cancelled", "cancelled", 4000)
    assert a["input_tokens"] == (10 if partial else None)
    assert a["cost_usd"] == (0.3 if partial else None)
    assert a["pred_success"] is not None and a["queue_wait_ms"] == 0
    assert a["execution_span_ms"] == 4000
    assert (a["lines_added"], a["lines_removed"], a["files_changed_n"]) == (1, 0, 1)
    assert a["merge_status"] is None and not (cfg.cwd / "partial.py").exists()
    assert store.tasks(sup.run_id)[0]["status"] == "cancelled"
    assert store.run(sup.run_id)["status"] == "cancelled"
    assert store.run_metrics(sup.run_id)["execution_makespan_ms"] == 4000


@pytest.mark.parametrize("failure", ["planning", "worker", "budget"])
async def test_unsuccessful_and_no_worker_runs(cfg, store, monkeypatch, clock, failure):
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"x"}]}')
    sup = Supervisor(cfg, store)
    if failure == "planning":
        async def broken():
            raise RuntimeError("planning crash")
        monkeypatch.setattr(sup, "_plan", broken)
    elif failure == "worker":
        monkeypatch.setenv("FAKE_FAIL_ALWAYS", "t1")
    else:
        cfg.max_cost = 0
    run = await sup.run("x")
    m = store.run_metrics(run)
    assert m is not None and m["tasks_done"] == 0
    assert store.run(run)["status"] == "failed"
    if failure == "planning":
        assert m["execution_makespan_ms"] is None
    else:
        assert m["execution_makespan_ms"] == 0  # controlled clock; phase ran
    if failure != "worker":
        assert m["queue_wait_mean_ms"] is None and m["queue_wait_max_ms"] is None
        assert not [a for a in store.attempts(run) if a["role"] == "worker"]


def test_queue_wait_missing_and_zero_are_distinct(store):
    run = store.create_run("x", "/", {})
    for role, ready, expected in (("worker", None, None), ("worker", 0, 1000), ("worker", 2, 0), ("planner", 0, None)):
        a = store.start_attempt(run, None, role, "a", "codex", ready_at=ready, started_at=1)
        assert store.conn.execute("SELECT queue_wait_ms FROM attempts WHERE id=?", (a,)).fetchone()[0] == expected



def test_queue_aggregate_rounding_matches_migration(store):
    run = store.create_run("x", "/", {})
    for wait in (0, 1):
        store.start_attempt(run, None, "worker", "s", "codex", ready_at=0, started_at=wait / 1000)
    m = compute_run_metrics(store, run, 1)
    assert m["queue_wait_mean_ms"] == 1  # SQLite ROUND(AVG(0, 1)) is 1, not bankers' zero
    assert m["queue_wait_max_ms"] == 1


def test_whole_run_rating_is_independent(cfg, store):
    run = store.create_run("x", "/", {})
    a = store.start_attempt(run, None, "worker", "a", "codex")
    store.set_reviewer_score(a, 0.9, None)
    store.set_human_score(a, 0.8)
    argv = ["--db", str(cfg.db_path), "rate"]
    assert main([*argv, "--run", str(run), "0.4", "--note", "deliverable incomplete"]) == 0
    row = store.run(run)
    assert (row["human_score"], row["human_note"]) == (0.4, "deliverable incomplete")
    assert row["human_rated_at"] is not None
    assert store.attempts(run)[0]["human_score"] == 0.8
    assert store.attempts(run)[0]["reviewer_score"] == 0.9
    assert main([*argv, "--run", str(run), "nan"]) == 2
    assert main([*argv, "--run", "999", "0.5"]) == 1


async def test_cancel_during_checks_keeps_cli_time_and_marks_attempt_interrupted(cfg, store, monkeypatch, clock):
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"x"}]}')
    cfg.checks = ["controlled"]
    entered = asyncio.Event()

    async def check(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(supervisor_module, "run_check", check)
    sup = Supervisor(cfg, store)
    future = asyncio.create_task(sup.run("x"))
    await asyncio.wait_for(entered.wait(), 5)
    before = next(a for a in store.attempts(sup.run_id) if a["role"] == "worker")
    clock.now += 6
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    a = next(a for a in store.attempts(sup.run_id) if a["role"] == "worker")
    assert a["status"] == "cancelled"
    assert a["wall_ms"] == before["wall_ms"]
    assert a["finished_at"] == before["finished_at"]
    assert a["execution_span_ms"] == 6000
    assert a["merge_status"] is None
    assert store.tasks(sup.run_id)[0]["accepted_attempt_id"] is None


@pytest.mark.parametrize("outcome", ["ok", "failed", "cancelled"])
@pytest.mark.parametrize("early_release", [False, True])
async def test_overlapping_checks_keep_worker_attempt_ownership(cfg, store, tmp_path, monkeypatch,
                                                               clock, outcome, early_release):
    cfg.cwd, cfg.agents, cfg.checks = tmp_path / "repo", 2, ["controlled"]
    make_repo(cfg.cwd)
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [
        {"id": key, "prompt": key} for key in ("t1", "t2", "t3")]}))
    sup = Supervisor(cfg, store)
    first_check, second_check = asyncio.Event(), asyncio.Event()
    first_checked, third_started, first_finished = (asyncio.Event() for _ in range(3))
    original_agent = supervisor_module.run_agent
    original_checks, original_work = sup._attempt_checks, sup._work
    owners, snapshot = {}, {}

    async def agent(*args, **kwargs):
        if "Your task (" not in args[2]:
            return await original_agent(*args, **kwargs)
        key = args[2].split("Your task (", 1)[1].split(":", 1)[0]
        (args[3] / f"{key}.py").write_text("value = 1\n" * int(key[-1]))
        if key == "t2":
            await first_check.wait()
        if key == "t3":
            clock.now = 1005
            third_started.set()
            await first_finished.wait()
            clock.now = 1007
        else:
            clock.now = 1000 + int(key[-1])
        return supervisor_module.AgentResult(status="ok", text="done", wall_ms=100,
                                             input_tokens=10, output_tokens=2)

    async def check(command, cwd, timeout):
        if cwd.name == "t1-1":
            first_check.set()
            await second_check.wait()
            clock.now = 1003
        elif cwd.name == "t2-1":
            second_check.set()
            await first_checked.wait()
            clock.now = 1004
        return CheckResult(command, "custom", 0, True, 0, "ok")

    async def delayed_checks(task, slot, cwd, *args):
        result = await original_checks(task, slot, cwd, *args)
        if task.key == "t1":
            # Pause at the former check/worker release boundary. t2's completion
            # wakes the dispatcher while t1 still has telemetry to finalize.
            if early_release:
                # Also exercise stable IDs independently of the reservation fix.
                slot.status = "idle"
            first_checked.set()
            await third_started.wait()
            clock.now = 1006
            if outcome == "failed":
                raise RuntimeError("earlier worker failed")
            if outcome == "cancelled":
                raise asyncio.CancelledError
        return result

    async def work(task, slot):
        owners[task.key] = slot.name
        try:
            return await original_work(task, slot)
        finally:
            if task.key == "t1":
                third = next(a for a in store.attempts(sup.run_id) if a["task_key"] == "t3")
                snapshot.update(dict(third))
                third_slot = next(s for s in sup.slots if s.name == owners["t3"])
                snapshot["slot_status"], snapshot["slot_task"] = third_slot.status, third_slot.task_key
                first_finished.set()

    monkeypatch.setattr(supervisor_module, "run_agent", agent)
    monkeypatch.setattr(supervisor_module, "run_check", check)
    monkeypatch.setattr(sup, "_attempt_checks", delayed_checks)
    monkeypatch.setattr(sup, "_work", work)
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sup.run("x"), 5)
    else:
        await asyncio.wait_for(sup.run("x"), 5)
    rows = {a["task_key"]: a for a in store.attempts(sup.run_id) if a["role"] == "worker"}
    assert snapshot["status"] == "running"
    assert snapshot["execution_finished_at"] is None and snapshot["lines_added"] is None
    assert (snapshot["slot_status"], snapshot["slot_task"]) == ("busy", "t3")
    assert (owners["t1"] == owners["t3"]) == early_release
    assert (owners["t2"] == owners["t3"]) != early_release
    assert rows["t1"]["status"] == outcome
    assert rows["t2"]["status"] == "ok"
    for key, row in rows.items():
        assert (row["lines_added"], row["lines_removed"], row["files_changed_n"]) == (int(key[-1]), 0, 1)
        assert row["execution_started_at"] <= row["started_at"] <= row["finished_at"]
        assert row["execution_finished_at"] >= row["finished_at"]
        assert row["execution_span_ms"] == round(
            (row["execution_finished_at"] - row["execution_started_at"]) * 1000)
    assert rows["t1"]["execution_finished_at"] == 1006
    assert rows["t2"]["execution_finished_at"] == 1004
    assert rows["t3"]["execution_started_at"] >= rows["t2"]["execution_finished_at"]
    assert {c["attempt_id"] for c in store.checks(sup.run_id) if c["attempt_id"]} >= {
        rows["t1"]["id"], rows["t2"]["id"]}


async def test_real_adapter_delivers_partial_metrics_on_cancellation(cfg, tmp_path, monkeypatch):
    import sys

    from orch import agents
    from orch.profiles import AgentProfile

    script = tmp_path / "fake_stream"
    script.write_text(f"#!{sys.executable}\nimport json, signal\n"
                      "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':12,'output_tokens':3}}),flush=True)\n"
                      "signal.pause()\n")
    script.chmod(0o755)
    cfg.codex_bin = str(script)
    now = SimpleNamespace(value=100.0)
    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: now.value))
    received = []
    ready = asyncio.Event()

    def event(result):
        received.append(result)
        ready.set()

    future = asyncio.create_task(agents.run_agent(agents.CodexBackend(cfg), AgentProfile("codex"),
                                                  "x", tmp_path, 10, 5, event))
    await asyncio.wait_for(ready.wait(), 5)
    now.value = 104
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    assert received[-1].status == "cancelled"
    assert received[-1].wall_ms == 4000
    assert received[-1].input_tokens == 12 and received[-1].output_tokens == 3


async def test_cancelling_a_real_check_reaps_its_process(tmp_path, monkeypatch):
    import sys

    from orch import checks

    spawned = asyncio.Event()
    original = asyncio.create_subprocess_shell
    processes = []

    async def capture(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        spawned.set()
        return process

    monkeypatch.setattr(checks.asyncio, "create_subprocess_shell", capture)
    future = asyncio.create_task(checks.run_check(
        f"{sys.executable} -c 'import signal; signal.pause()'", tmp_path, 10))
    await asyncio.wait_for(spawned.wait(), 5)
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    assert processes[0].returncode is not None


async def test_prediction_weight_uses_effective_history_not_exact_sample_count(cfg, store, monkeypatch):
    cfg.profiles, cfg.agents, cfg.prior_k = [FAST], 1, 10
    add_history(store, FAST, "docs", "easy", 5, 60000, 1)
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"x","type":"code","difficulty":"easy"}]}')
    run = await Supervisor(cfg, store).run("x")
    a = next(a for a in store.attempts(run) if a["role"] == "worker")
    assert a["pred_n"] == 0
    assert a["pred_w"] == pytest.approx(1 / 3)


def test_latest_finish_chain_is_distinct_from_longest_busy_time_path(store):
    run = store.create_run("x", "/", {})
    for key, deps, busy, end in (("a", [], 10000, 20), ("c", ["a"], 1000, 30),
                                 ("b", [], 1000, 40), ("d", ["b"], 1000, 50)):
        task = store.create_task(run, key, key, key, deps, None, status="done", finished_at=end)
        a = store.start_attempt(run, task, "worker", "s", "codex", attempt_no=1,
                                ready_at=1, started_at=1)
        store.finish_attempt(a, status="ok", wall_ms=busy, finished_at=end)
        store.update_task(task, accepted_attempt_id=a)
    m = compute_run_metrics(store, run, 2)
    assert m["critical_path_ms"] == 11000
    assert json.loads(m["critical_chain"]) == ["b", "d"]
    assert m["max_parallelism"] == pytest.approx(13000 / 11000)
    assert m["execution_makespan_ms"] is None  # no invented boundaries


async def test_codex_only_run_records_profiles_without_claude(cfg, store):
    from orch.profiles import AgentProfile

    cfg.topology = "solo"
    profile = AgentProfile("codex", "gpt-test", "low")
    cfg.planner = cfg.reviewer = profile
    cfg.profiles, cfg.profiles_explicit = [profile], True
    cfg.claude_bin = "/unavailable/claude"
    run = await Supervisor(cfg, store).run("x")
    attempts = store.attempts(run)
    assert store.run(run)["status"] == "done"
    assert {a["backend"] for a in attempts} == {"codex"}
    worker = next(a for a in attempts if a["role"] == "worker")
    assert (worker["model"], worker["effort"]) == ("gpt-test", "low")
    assert worker["pred_success"] is not None and worker["queue_wait_ms"] is not None
    assert worker["input_tokens"] == 200 and worker["output_tokens"] == 30
    assert worker["model_resolved"] is None  # no rollout supplied; never guessed


async def test_cancel_during_version_probe_leaves_durable_no_worker_run(cfg, store, monkeypatch, clock):
    entered = asyncio.Event()

    async def versions(self):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Supervisor, "_cli_versions", versions)
    sup = Supervisor(cfg, store)
    future = asyncio.create_task(sup.run("x"))
    await asyncio.wait_for(entered.wait(), 5)
    clock.now += 2
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    assert store.run(sup.run_id)["status"] == "cancelled"
    assert store.run_metrics(sup.run_id)["wall_ms"] == 2000
    assert store.run_metrics(sup.run_id)["execution_makespan_ms"] is None
    assert not store.attempts(sup.run_id)
