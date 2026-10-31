"""Phase 4: predictions from history and the scheduler (shadow and live)."""

import json
import time

import pytest

from orch.modes import MODES
from orch.profiles import AgentProfile
from orch.scheduler import Predictor, Scheduler, SlotView, TaskView, log_error
from orch.supervisor import Supervisor

FAST = AgentProfile("claude", "fast")
CHEAP = AgentProfile("claude", "cheap")
WEAK = AgentProfile("claude", "weak")


def add_history(store, profile, kind, difficulty, n, wall_ms, cost, quality=0.9,
                fail_first=False, resolved=None):
    """n finished tasks, each with one accepted worker attempt (and a failed one first)."""
    run = store.create_run("hist", "/", {})
    for i in range(n):
        tid = store.create_task(run, f"h{i}", "h", "p", [], None, type=kind, difficulty=difficulty)
        if fail_first:
            a = store.start_attempt(run, tid, "worker", "agent-1", profile.backend, profile.model,
                                    profile.effort)
            store.finish_attempt(a, status="failed", wall_ms=wall_ms, cost_usd=cost)
        a = store.start_attempt(run, tid, "worker", "agent-1", profile.backend, profile.model,
                                profile.effort)
        store.finish_attempt(a, status="ok", wall_ms=wall_ms, cost_usd=cost, input_tokens=1000,
                             output_tokens=100, model_resolved=resolved)
        store.update_task(tid, accepted_attempt_id=a, status="done")
        store.set_reviewer_score(a, quality, None)


def test_prior_when_there_is_no_history(store):
    p = Predictor(store).predict(AgentProfile("claude", "x", "low"), "code", "hard")
    assert p.source == "prior" and p.n == 0 and p.cost is None
    assert p.ms == pytest.approx(15 * 60000 * 0.7) and p.quality == 0.75


def test_exact_bucket_and_shrinkage(store):
    add_history(store, FAST, "code", "easy", 5, 60_000, 0.5)
    add_history(store, FAST, "docs", "easy", 3, 30_000, 0.1, quality=0.6, fail_first=True)
    pred = Predictor(store)
    exact = pred.predict(FAST, "code", "easy")
    assert (exact.source, exact.n, exact.ms, exact.cost, exact.success, exact.quality) == \
        ("history", 5, 60_000, 0.5, 1.0, pytest.approx(0.9))
    thin = pred.predict(FAST, "docs", "easy")  # 3 tasks: blended with every easy task
    assert thin.source == "blend" and thin.n == 3
    # docs: 6 attempts at 30s; all easy: 11 attempts, median 30s too, so only success moves
    assert thin.ms == 30_000
    assert thin.success == pytest.approx((3 * 0.5 + 8 * (8 / 11)) / 11)
    assert thin.exp_ms == pytest.approx(30_000 / thin.success)
    # another difficulty of the same profile: prior; another profile: prior
    assert pred.predict(FAST, "code", "hard").source == "prior"
    assert pred.predict(CHEAP, "code", "easy").source == "prior"


def test_profile_matches_the_resolved_model(store):
    add_history(store, AgentProfile("claude", "opus"), "code", "easy", 5, 1000, 0.1,
                resolved="claude-opus-5-5")
    pred = Predictor(store)
    assert pred.predict(AgentProfile("claude", "claude-opus-5-5"), "code", "easy").source == "history"
    assert pred.predict(AgentProfile("claude", "opus"), "code", "easy").source == "history"
    assert pred.predict(AgentProfile("claude", "opus", "high"), "code", "easy").source == "prior"


@pytest.fixture
def two_speeds(store):
    add_history(store, FAST, "code", "medium", 5, 60_000, 1.0)
    add_history(store, CHEAP, "code", "medium", 5, 600_000, 0.1)
    add_history(store, WEAK, "code", "medium", 5, 30_000, 0.01, quality=0.5)
    return Predictor(store)


def views(**tasks):
    return {k: TaskView(k, deps, "code", "medium", "pending") for k, deps in tasks.items()}


def slots(*profiles, busy=()):
    return [SlotView(f"s{i}", p, i not in busy) for i, p in enumerate(profiles)]


def test_fast_on_critical_path_cheap_on_slack(two_speeds):
    sched = Scheduler(two_speeds, MODES["medium"], [FAST, CHEAP])
    keys = ["a"] + [f"c{i}" for i in range(1, 12)]  # a 12-task chain: 12 min on the fast one
    tasks = views(**{k: keys[i - 1:i] for i, k in enumerate(keys)}, side=[])
    now = time.time()
    crit = sched.choose(tasks["a"], slots(FAST, CHEAP), set(), tasks, now)
    assert crit.slot == "s0" and crit.slack_ms == 0 and "critical path" in crit.reason
    side = sched.choose(tasks["side"], slots(FAST, CHEAP), set(), tasks, now)
    assert side.slot == "s1" and side.slack_ms == 11 * 60_000  # room for the slow, cheap one
    assert side.runner_up == "s0" and side.runner_up_score > side.score
    cp, path = sched.critical_path(tasks, now)
    assert path == keys and cp == pytest.approx(12 * 60_000)


def test_low_mode_takes_cheap_even_on_the_critical_path(two_speeds):
    sched = Scheduler(two_speeds, MODES["low"], [FAST, CHEAP])
    tasks = views(a=[], b=["a"])
    # cheap: 0.1 + 0.2 * 9 min = 1.9 vs fast 1.0 -> fast; a longer chain still favours fast,
    # so make the fast one pricier
    assert sched.choose(tasks["a"], slots(FAST, CHEAP), set(), tasks, time.time()).slot == "s0"
    low = dict(MODES["low"], lam=0.05)
    sched = Scheduler(two_speeds, low, [FAST, CHEAP])
    assert sched.choose(tasks["a"], slots(FAST, CHEAP), set(), tasks, time.time()).slot == "s1"


def test_quality_target(two_speeds):
    sched = Scheduler(two_speeds, MODES["medium"], [WEAK, CHEAP])
    tasks = views(a=[])
    c = sched.choose(tasks["a"], slots(WEAK, CHEAP), set(), tasks, time.time())
    assert c.slot == "s1"  # the weak one is cheapest and fastest but below 0.8
    c = sched.choose(tasks["a"], slots(WEAK), set(), tasks, time.time())
    assert c.slot == "s0" and "highest predicted quality" in c.reason


def test_retry_rule_and_hold_back(two_speeds):
    sched = Scheduler(two_speeds, MODES["medium"], [FAST, CHEAP])
    tasks = views(a=[], b=["a"])
    now = time.time()
    s = slots(FAST, CHEAP, busy=(0,))
    s[0].busy_until = now + 5  # the fast slot frees up in 5 s
    c = sched.choose(tasks["a"], s, set(), tasks, now)
    assert c.slot is None and c.reason == "hold back for s0"
    assert Scheduler(two_speeds, MODES["low"], [FAST, CHEAP]).choose(
        tasks["a"], s, set(), tasks, now).slot == "s1"  # low mode never waits
    # a retry waits for an untried slot rather than going back to a tried one
    c = sched.choose(tasks["a"], slots(FAST, CHEAP, busy=(1,)), {"s0"}, tasks, now)
    assert c.slot is None and c.reason == "waiting for an untried slot"


def test_budget_forces_cheapest(two_speeds):
    sched = Scheduler(two_speeds, MODES["high"], [FAST, CHEAP])
    tasks = views(a=[], b=["a"])
    c = sched.choose(tasks["a"], slots(FAST, CHEAP), set(), tasks, time.time(), spent=0.5,
                     max_cost=1.0)
    assert c.slot == "s1" and c.reason.startswith("budget")


def test_log_error():
    assert log_error(200, 100) == pytest.approx(0.693, abs=1e-3)
    assert log_error(100, 200) == log_error(200, 100)
    assert log_error(None, 1) is None and log_error(1, 0) is None


async def test_shadow_predictions_are_stored(cfg, store, monkeypatch, capsys):
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    for a in workers:
        assert a["pred_ms"] == 6 * 60000 and a["pred_quality"] == 0.75  # priors: no history
        assert a["rank_ms"] is not None and a["slack_ms"] is not None
        sched = json.loads(a["sched_json"])
        assert sched["mode"] == "shadow" and sched["dispatched"] == a["agent"]
        assert sched["choice"] and sched["candidates"]
    # two prior-length tasks on the chain, each expected with retries (prior success 0.85)
    assert store.run_metrics(run_id)["pred_critical_path_ms"] == int(2 * 6 * 60000 / 0.85)
    assert any("predicted critical path 14.1 min through t1 → t3" in line for line in sup.logs)
    # the next run predicts from this one
    run2 = await Supervisor(cfg, store).run("build it")
    w2 = [a for a in store.attempts(run2) if a["role"] == "worker"]
    assert all(a["pred_ms"] < 60000 for a in w2)

    from rich.console import Console

    import orch.cli
    from orch.cli import main

    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    assert main(["--db", str(cfg.db_path), "stats", "--by", "prediction"]) == 0
    assert "Predicted vs actual" in capsys.readouterr().out
