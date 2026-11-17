"""Phase 4: predictions from history and the scheduler (shadow and live)."""

import json
import math
import time

import pytest

from orch.modes import MODES
from orch.profiles import AgentProfile
from orch.scheduler import Predictor, Scheduler, SlotView, TaskView, log_error
from orch.store import Store
from orch.supervisor import Supervisor

FAST = AgentProfile("claude", "fast")
CHEAP = AgentProfile("claude", "cheap")
WEAK = AgentProfile("claude", "weak")


def add_history(store, profile, kind, difficulty, n, wall_ms, cost, quality=0.9,
                fail_first=False, resolved=None, pred_ms=None):
    """n finished tasks, each with one accepted worker attempt (and a failed one first).
    Under the default permissions, since the predictor learns only from runs like it."""
    run = store.create_run("hist", "/", {}, permission_profile="edit-sandbox")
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
        if pred_ms:
            store.update_attempt(a, pred_ms=pred_ms)
        store.update_task(tid, accepted_attempt_id=a, status="done")
        store.set_reviewer_score(a, quality, None)


def test_prior_when_there_is_no_history(store):
    p = Predictor(store).predict(AgentProfile("claude", "x", "low"), "code", "hard")
    assert p.source == "hardcoded" and p.n == 0 and p.cost is None
    assert p.ms == pytest.approx(15 * 60000 * 0.7) and p.quality == 0.75


@pytest.mark.parametrize("shipped", [False, True])
def test_k0_keeps_the_behaviour_from_before_bundled_predictions(store, shipped):
    """The shipped file has k = 0 and the hardcoded priors use k = 0, so history is used
    exactly as before #15: the exact bucket from 5 tasks, a thinner one shrunk toward
    the profile's numbers at that difficulty."""
    from orch import predictions

    add_history(store, FAST, "code", "easy", 5, 60_000, 0.5)
    add_history(store, FAST, "docs", "easy", 3, 30_000, 0.1, quality=0.6, fail_first=True)
    bundle = predictions.parse(json.loads(predictions.SHIPPED.read_text())) if shipped else None
    pred = Predictor(store, bundle=bundle)
    exact = pred.predict(FAST, "code", "easy")
    assert (exact.source, exact.n, exact.ms, exact.cost, exact.success, exact.quality) == \
        ("local", 5, 60_000, 0.5, 1.0, pytest.approx(0.9))
    thin = pred.predict(FAST, "docs", "easy")  # 3 tasks: blended with every easy task
    assert thin.source == "local" and thin.n == 3
    # docs: 6 attempts at 30s; all easy: 11 attempts, median 30s too, so only success moves
    assert thin.ms == 30_000
    assert thin.success == pytest.approx((3 * 0.5 + 8 * (8 / 11)) / 11)
    assert thin.exp_ms == pytest.approx(30_000 / thin.success)
    # another difficulty of the same profile: prior; another profile: prior
    prior = "bundled" if shipped else "hardcoded"
    assert pred.predict(FAST, "code", "hard").source == prior
    assert pred.predict(CHEAP, "code", "easy").source == prior


def test_k_override_blends_history_with_the_prior(store):
    add_history(store, FAST, "code", "easy", 5, 60_000, 0.5)
    code = Predictor(store, k=10).predict(FAST, "code", "easy")  # prior: 2 min, 0.85, 0.75
    w = 5 / 15
    assert (code.source, code.n) == ("blended", 5)
    assert code.ms == pytest.approx(w * 60_000 + (1 - w) * 120_000)
    assert code.success == pytest.approx(w * 1.0 + (1 - w) * 0.85)
    assert code.quality == pytest.approx(w * 0.9 + (1 - w) * 0.75)
    assert code.cost == 0.5  # no prior cost: history only


def test_profile_matches_the_resolved_model(store):
    add_history(store, AgentProfile("claude", "opus"), "code", "easy", 5, 1000, 0.1,
                resolved="claude-opus-5-5")
    pred = Predictor(store)
    assert pred.predict(AgentProfile("claude", "claude-opus-5-5"), "code", "easy").source == "local"
    assert pred.predict(AgentProfile("claude", "opus"), "code", "easy").source == "local"
    assert pred.predict(AgentProfile("claude", "opus", "high"), "code", "easy").source == "hardcoded"


@pytest.fixture
def two_speeds(store):
    add_history(store, FAST, "code", "medium", 5, 60_000, 1.0)
    add_history(store, CHEAP, "code", "medium", 5, 600_000, 0.1)
    add_history(store, WEAK, "code", "medium", 5, 30_000, 0.01, quality=0.5)
    return Predictor(store)  # hardcoded priors, k = 0: the numbers below are the history's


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


def test_tail_task_takes_the_fastest_slot(two_speeds):
    """With slack the cheap slot wins on cost; once nothing else waits to start, the last
    task goes to the fastest predicted slot regardless of lambda."""
    sched = Scheduler(two_speeds, MODES["medium"], [FAST, CHEAP])
    now = time.time()
    tasks = views(long=[], side=[], other=[])
    tasks["long"].status, tasks["long"].running_profile = "running", CHEAP
    tasks["long"].running_since = now  # 10 min left: side has slack for the cheap slot
    c = sched.choose(tasks["side"], slots(FAST, CHEAP), set(), tasks, now)
    assert c.slot == "s1" and not c.reason.startswith("tail")
    tasks["other"].status = "running"
    c = sched.choose(tasks["side"], slots(FAST, CHEAP), set(), tasks, now)
    assert c.slot == "s0" and c.reason.startswith("tail: fastest predicted slot")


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


CODEX = AgentProfile("codex", "cx")


def test_speed_is_corrected_from_this_runs_tasks(two_speeds):
    sched = Scheduler(two_speeds, MODES["medium"], [FAST, CHEAP])
    task = views(a=[])["a"]
    assert sched.speed(FAST) == 1.0 and sched.predict(task, FAST).ms == 60_000  # no pred_ms
    sched.observe(FAST, "code", "medium", 180_000)  # 3x the predicted minute
    sched.observe(FAST, "code", "medium", 180_000)
    f = 3 ** (2 / 3)  # two run tasks against a prior of no correction worth one
    assert sched.speed(FAST) == pytest.approx(f)
    assert sched.predict(task, FAST).ms == pytest.approx(60_000 * f)
    assert sched.pred.predict(FAST, "code", "medium").ms == 60_000  # the predictor's own
    assert sched.predict(task, CHEAP).ms == 600_000  # other profiles are untouched
    sched.observe(CHEAP, "code", "medium", 1)  # a near-instant attempt is clamped
    assert sched.speed(CHEAP) == pytest.approx(4 ** -0.5)


def test_speed_prior_from_history(store):
    add_history(store, FAST, "code", "medium", 5, 120_000, 1.0, pred_ms=60_000)
    pred = Predictor(store)
    log_prior, n = pred.speed_prior(FAST)
    assert n == 5 and log_prior == pytest.approx(5 * math.log(2) / 10)  # shrunk, k = 5
    sched = Scheduler(pred, MODES["medium"], [FAST])
    assert sched.speed(FAST) == pytest.approx(2 ** 0.5)
    sched.observe(FAST, "code", "medium", 120_000)  # this run: as predicted (120 s median)
    assert sched.speed(FAST) == pytest.approx(math.exp(0.5 * math.log(2) / 2))


def test_first_wave_measures_every_cli(store):
    add_history(store, FAST, "code", "medium", 5, 60_000, 0.1)
    add_history(store, CODEX, "code", "medium", 5, 600_000, 1.0)  # slower and pricier
    sched = Scheduler(Predictor(store), MODES["medium"], [FAST, CODEX])
    tasks = views(a=[], b=[], c=[])
    now = time.time()
    first = sched.choose(tasks["a"], slots(FAST, CODEX), set(), tasks, now)
    assert first.slot == "s0"  # nothing started yet: every backend is unseen
    sched.dispatched(FAST)
    second = sched.choose(tasks["b"], slots(FAST, CODEX, busy=(0,)), set(), tasks, now)
    assert second.slot == "s1" and second.reason.startswith("first codex task")
    sched.dispatched(CODEX)
    third = sched.choose(tasks["c"], slots(FAST, CODEX), set(), tasks, now)
    assert third.slot == "s0"
    # a one-CLI lineup is never forced
    one = Scheduler(Predictor(store), MODES["medium"], [FAST])
    assert one.choose(tasks["a"], slots(FAST), set(), tasks, now).reason.startswith("meets")


def test_log_error():
    assert log_error(200, 100) == pytest.approx(0.693, abs=1e-3)
    assert log_error(100, 200) == log_error(200, 100)
    assert log_error(None, 1) is None and log_error(1, 0) is None


async def test_shadow_predictions_are_stored(cfg, store, monkeypatch, capsys):
    cfg.scheduler = "shadow"
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert json.loads(store.run(run_id)["predictions"])["source"] == "bundled"
    for a in workers:
        # the shipped priors for an untagged task at the CLI default effort; no history yet
        assert a["pred_ms"] == 6 * 60000 and a["pred_quality"] == 0.8
        assert a["pred_source"] == "bundled"
        assert a["rank_ms"] is not None and a["slack_ms"] is not None
        sched = json.loads(a["sched_json"])
        assert sched["mode"] == "shadow" and sched["dispatched"] == a["agent"]
        assert sched["choice"] and sched["candidates"]
    # two prior-length tasks on the chain, each expected with retries (prior success 0.9)
    assert store.run_metrics(run_id)["pred_critical_path_ms"] == int(2 * 6 * 60000 / 0.9)
    assert any("predicted critical path 13.3 min through t1 → t3" in line for line in sup.logs)
    # the next run predicts from this one
    run2 = await Supervisor(cfg, store).run("build it")
    w2 = [a for a in store.attempts(run2) if a["role"] == "worker"]
    assert all(a["pred_source"] == "local" and a["pred_ms"] < 60000 for a in w2)  # k = 0

    from rich.console import Console

    import orch.cli
    from orch.cli import main

    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    assert main(["--db", str(cfg.db_path), "stats", "--by", "prediction"]) == 0
    assert "Predicted vs actual" in capsys.readouterr().out


# phase 4b: modes and live scheduling
def plan(*tasks):
    return json.dumps({"tasks": [{"id": k, "title": k, "prompt": f"do {k}", "depends_on": d}
                                 for k, d in tasks]})


@pytest.fixture
def history(cfg, store):
    """Untagged tasks, as the fake planner makes them: fast is pricey, cheap is slow.
    The shipped predictions have k = 0, so the live scheduler uses them alone."""
    cfg.scheduler = "live"
    add_history(store, FAST, None, None, 5, 60_000, 1.0, quality=0.95)
    add_history(store, CHEAP, None, None, 5, 600_000, 0.1, quality=0.9)


async def test_live_scheduler_puts_fast_on_the_critical_path(cfg, store, history, monkeypatch):
    chain = [("c1", [])] + [(f"c{i}", [f"c{i - 1}"]) for i in range(2, 13)]
    monkeypatch.setenv("FAKE_PLAN", plan(("side", []), *chain))
    cfg.profiles, cfg.agents = [CHEAP, FAST], 2  # first fit would give c1 the cheap agent-1
    run_id = await Supervisor(cfg, store).run("x")
    by_task = {a["task_key"]: a for a in store.attempts(run_id) if a["role"] == "worker"}
    assert by_task["c1"]["model"] == "fast" and by_task["side"]["model"] == "cheap"
    sched = json.loads(by_task["c1"]["sched_json"])
    assert sched["mode"] == "live" and "critical path" in sched["reason"]
    assert by_task["side"]["slack_ms"] > 0 and by_task["c1"]["slack_ms"] == 0
    run = store.run(run_id)
    assert run["mode"] == "medium"
    assert json.loads(run["config_json"])["resolved"]["max_attempts"] == 3


async def test_hold_back_counts_a_reserved_slot_as_busy(cfg, store, monkeypatch):
    """A slot reserved earlier in the same dispatch pass has not started yet. Hold-back
    must count its whole predicted run, not treat it as free now (runs 110-111)."""
    cfg.scheduler = "live"
    add_history(store, FAST, None, None, 5, 60_000, 0.5, quality=0.95)
    add_history(store, CHEAP, None, None, 5, 100_000, 0.1, quality=0.95)
    monkeypatch.setenv("FAKE_PLAN", plan(("a", []), ("b", [])))
    cfg.profiles, cfg.agents = [FAST, CHEAP], 2
    run_id = await Supervisor(cfg, store).run("x")
    by_task = {a["task_key"]: a for a in store.attempts(run_id) if a["role"] == "worker"}
    # waiting 60 s for the fast slot costs more than the 40 s the cheap one loses
    assert {by_task["a"]["model"], by_task["b"]["model"]} == {"fast", "cheap"}


@pytest.mark.parametrize("mode, model", [("low", "cheap"), ("medium", "cheap"), ("high", "fast")])
async def test_mode_picks_the_solo_profile(cfg, store, history, mode, model, monkeypatch):
    monkeypatch.setenv("FAKE_TAGS", "{}")  # untagged, like the history
    cfg.topology, cfg.mode, cfg.profiles = "solo", mode, [FAST, CHEAP]
    run_id = await Supervisor(cfg, store).run("x")
    (w,) = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert w["model"] == model


async def test_explicit_lineup_is_not_overridden(cfg, store, history):
    cfg.topology, cfg.mode, cfg.profiles, cfg.profiles_explicit = "solo", "low", [FAST, CHEAP], True
    run_id = await Supervisor(cfg, store).run("x")
    assert [a["model"] for a in store.attempts(run_id) if a["role"] == "worker"] == ["fast"]


@pytest.mark.parametrize("mode, model", [("low", "cheap"), ("medium", None), ("high", "fast")])
async def test_mode_picks_the_reviewer(cfg, store, history, mode, model):
    cfg.mode, cfg.profiles, cfg.agents = mode, [FAST, CHEAP], 2
    run_id = await Supervisor(cfg, store).run("x")
    (r,) = [a for a in store.attempts(run_id) if a["role"] == "reviewer"]
    assert r["model"] == model  # medium keeps the planner profile (default model)
    cfg.reviewer = AgentProfile("claude", "picked")
    run_id = await Supervisor(cfg, store).run("x")
    assert [a["model"] for a in store.attempts(run_id) if a["role"] == "reviewer"] == ["picked"]


async def test_require_checks_fails_and_retries_the_attempt(cfg, store, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", plan(("t1", [])))
    marker = tmp_path / "second-time"
    cfg.checks = [f"test -e {marker} || (touch {marker}; echo first run fails; exit 3)"]
    cfg.require_checks = True
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    assert sup.phase == "done"
    rows = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert [(a["status"], a["retry_reason"]) for a in rows] == [("check_failed", "check_failed"),
                                                               ("ok", None)]
    assert store.tasks(run_id)[0]["accepted_attempt_id"] == rows[1]["id"]
    retry_prompt = (tmp_path / "prompt-t1.txt").read_text()
    assert "check `test -e" in retry_prompt and "first run fails" in retry_prompt


async def test_require_checks_ignores_failures_while_others_run(cfg, store, tmp_path):
    cfg.checks, cfg.require_checks = ["exit 1"], True  # shared dir, t1 and t2 run together
    run_id = await Supervisor(cfg, store).run("x")
    statuses = {a["task_key"]: a["status"] for a in store.attempts(run_id)
                if a["role"] == "worker" and a["task_key"] in ("t1", "t2")}
    concurrent = {c["attempt_id"]: c["concurrent_attempts"] for c in store.checks(run_id)}
    for a in store.attempts(run_id):
        if a["task_key"] in ("t1", "t2") and concurrent.get(a["id"]):
            assert a["status"] == "ok"
    assert "ok" in statuses.values()


async def test_low_mode_defaults(cfg, store, monkeypatch):
    cfg.mode, cfg.checks = "low", ["true"]
    monkeypatch.setenv("FAKE_FAIL_ALWAYS", "t1")
    run_id = await Supervisor(cfg, store).run("x")
    assert len([a for a in store.attempts(run_id) if a["task_key"] == "t1"]) == 2
    assert all(c["attempt_id"] is None for c in store.checks(run_id))  # final checks only
    assert Supervisor(cfg, store).cfg.resolved()["require_checks"] is False
    cfg.mode = "high"
    assert cfg.resolved()["require_checks"] is True and cfg.attempts_limit() == 3
    cfg.max_attempts = 5
    assert cfg.attempts_limit() == 5


async def test_budget_downgrade_is_logged(cfg, store, history, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", plan(("a", []), ("b", ["a"])))
    cfg.profiles, cfg.agents, cfg.mode, cfg.max_cost = [FAST, CHEAP], 2, "high", 0.5
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    assert any("budget: predicted total" in line for line in sup.logs)
    assert {a["model"] for a in store.attempts(run_id) if a["role"] == "worker"} == {"cheap"}


def test_collapse_rule_uses_predicted_minutes():
    from orch.planner import PlannedTask
    from orch.topology import decide

    tasks = [PlannedTask(k, k, k, difficulty="medium") for k in ("a", "b")]
    assert decide("g", tasks)[0] == "fanout"  # priors: 6 + 6 over 6
    lopsided = {"a": 30.0, "b": 1.0}
    topology, reason, _ = decide("g", tasks, lambda t: lopsided[t.key])
    assert topology == "solo" and "max parallelism 1.03" in reason


def test_bench_config_mode_and_stats_by_mode(cfg, tmp_path, monkeypatch, capsys):
    from rich.console import Console

    import orch.cli
    from orch.bench import parse_config
    from orch.cli import main

    c = parse_config("fanout@high:claude*2")
    assert (c.topology, c.mode, len(c.profiles)) == ("fanout", "high", 2)
    assert parse_config("solo:claude").mode is None
    with pytest.raises(ValueError, match="mode"):
        parse_config("solo@turbo:claude")
    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    db = str(tmp_path / "m.db")
    for mode in ("low", "high"):
        assert main(["--db", db, "run", "x", "--no-tui", "-C", str(tmp_path), "-n", "2",
                     "--mode", mode]) == 0
    assert main(["--db", db, "stats", "--by", "mode"]) == 0
    out = capsys.readouterr().out
    assert "By run mode" in out and "low" in out and "high" in out


def test_excluded_attempts_are_not_history(cfg, store):
    """bench #2: Codex attempts broken by an orch bug (#30) taught it Codex is fast and bad."""
    from orch.cli import main

    codex = AgentProfile("codex", "gpt-5-codex", "medium")
    add_history(store, codex, "code", "easy", 5, 600_000, 0.2, quality=0.9)
    add_history(store, codex, "code", "easy", 5, 20_000, 0.01, quality=0.0)  # the broken ones
    broken = [r["id"] for r in store.conn.execute(
        "SELECT id FROM attempts WHERE wall_ms = 20000")]
    assert Predictor(store).predict(codex, "code", "easy").quality == pytest.approx(0.45)
    db = ["--db", str(cfg.db_path)]
    assert main([*db, "exclude", *map(str, broken)]) == 2  # a reason is required
    assert main([*db, "exclude", *map(str, broken), "--reason", "orch bug #30"]) == 0
    p = Predictor(Store(cfg.db_path)).predict(codex, "code", "easy")
    assert (p.n, p.ms, p.quality) == (5, 600_000, pytest.approx(0.9))
    assert store.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 10  # kept
    assert main([*db, "exclude", str(broken[0]), "--undo"]) == 0
    assert Predictor(Store(cfg.db_path)).predict(codex, "code", "easy").n == 6
    assert main([*db, "exclude", "99999", "--reason", "x"]) == 1
