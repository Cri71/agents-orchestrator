"""--max-cost as a hard budget: steer to cheaper slots, then stop dispatch."""

import json
import time

import pytest

from orch import prices
from orch.cli import EXIT_BUDGET, main
from orch.modes import MODES
from orch.profiles import AgentProfile
from orch.scheduler import Predictor, Scheduler, SlotView, TaskView
from orch.supervisor import Supervisor

# the fake claude reports $0.01 per call; attempts with nothing known are assumed $0.02


@pytest.fixture(autouse=True)
def cheap_fallback(tmp_path, monkeypatch):
    p = tmp_path / "prices.toml"
    p.write_text("[budget_fallback]\ndefault = 0.02\nlow = 0.01\nhigh = 0.05\n")
    monkeypatch.setenv("ORCH_PRICES", str(p))
    prices.load_prices.cache_clear()
    yield
    prices.load_prices.cache_clear()


def plan(*tasks):
    return json.dumps({"tasks": [{"id": k, "title": k, "prompt": f"do {k}", "depends_on": d}
                                 for k, d in tasks]})


async def test_no_history_run_stops_at_the_budget(cfg, store):
    # planner $0.01. t1 and t2 are ready together, but 0.01 + 0.02 + 0.02 > 0.045, so t2
    # waits for t1 (it may cost less than predicted, and does: $0.01). Then t2 fits
    # (0.02 + 0.02); t3 would need 0.03 + 0.02 with nothing running: dispatch stops.
    cfg.max_cost = 0.045
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    status = {t["key"]: t["status"] for t in store.tasks(run_id)}
    assert status == {"t1": "done", "t2": "done", "t3": "skipped_budget"}
    assert [a["role"] for a in store.attempts(run_id)] == ["planner", "worker", "worker"]
    assert any("t2 waits for running attempts" in line for line in sup.logs)
    assert sup.spent == pytest.approx(0.03) and sup.phase == "partial"
    report = store.run(run_id)["budget_stop"]
    assert "Budget $0.04 stopped the run: t3 on agent-1 would cost about $0.02 (fallback) " \
        "with $0.03 spent or committed of $0.04" in report  # $0.045 rounds to $0.04
    assert "Not run (budget): t3." in report and "review was skipped" in report
    assert "## Budget" in sup.final_output


def test_budget_exit_code_and_message(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    code = main(["--db", str(tmp_path / "b.db"), "run", "x", "--no-tui", "-C", str(tmp_path),
                 "--max-cost", "0.045"])
    assert code == EXIT_BUDGET == 3
    assert "Not run (budget): t3." in capsys.readouterr().out


async def test_retries_count_against_the_budget(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", plan(("t1", [])))
    monkeypatch.setenv("FAKE_FAIL_ALWAYS", "t1")
    cfg.max_cost = 0.045  # planner 0.01, two failed attempts 0.02: a third would need 0.05
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert len(workers) == 2 < cfg.attempts_limit()
    assert store.tasks(run_id)[0]["status"] == "skipped_budget"
    assert "t1 on agent-3 would cost about $0.02" in sup.budget_stop


@pytest.mark.parametrize("model, unknown", [("gpt-5-codex", 0), ("unpriced-model", 3)])
async def test_codex_costs_count(cfg, store, model, unknown):
    cfg.profiles = [AgentProfile("codex", model)]
    cfg.max_cost = 10.0
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    rows = store.attempts(run_id)
    workers = [a for a in rows if a["role"] == "worker"]
    assert len(workers) == 3 and sup.unknown_cost_attempts == unknown
    claude = sum(a["cost_usd"] for a in rows if a["role"] != "worker")
    if unknown:  # not in the price table: counted at the predicted cost, never as $0
        assert all(a["cost_usd"] is None for a in workers)
        assert sup.spent == pytest.approx(claude + 3 * 0.02)
    else:  # (200 - 20 cached) * 1.25 + 30 * 10 + 20 * 0.125 per million, per attempt
        assert all(a["cost_source"] == "estimated" for a in workers)
        assert sup.spent == pytest.approx(claude + 3 * 0.0005275)


async def test_no_budget_no_gate(cfg, store):
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    assert sup.budget_stop is None and store.run(run_id)["budget_stop"] is None
    assert sup.phase == "done"


def test_conservative_cost_is_never_zero(store):
    from test_scheduler import add_history

    pred = Predictor(store)
    assert pred.budget_cost(AgentProfile("claude", "x", "high"), "code", "easy") == \
        (0.05, "fallback")
    assert pred.budget_cost(AgentProfile("claude"), None, None) == (0.02, "fallback")
    p = AgentProfile("claude", "hist")
    add_history(store, p, "code", "easy", 8, 1000, 0.1)
    add_history(store, p, "code", "easy", 2, 1000, 0.9)  # the p90 of ten attempts
    assert Predictor(store).budget_cost(p, "code", "easy") == (0.9, "local p90")
    assert Predictor(store).budget_cost(p, "docs", "hard") == (0.9, "local p90")  # any task


def test_steers_to_cheaper_slots_before_the_hard_stop(store):
    """No history: costs come from the per-effort fallback (high $0.05, low $0.01)."""
    high, low = AgentProfile("claude", None, "high"), AgentProfile("claude", None, "low")
    sched = Scheduler(Predictor(store), MODES["medium"], [high, low])
    tasks = {"a": TaskView("a", [], None, None, "pending"),
             "b": TaskView("b", ["a"], None, None, "pending"),
             "side": TaskView("side", [], None, None, "pending")}
    slots = [SlotView("s0", high, True), SlotView("s1", low, True)]
    now = time.time()
    assert sched.choose(tasks["side"], slots, set(), tasks, now).slot == "s0"  # slack: a tie
    # side on s0 (0.05) + the cheapest attempt of a and b (0.01 each) = 0.07 > 0.06
    c = sched.choose(tasks["side"], slots, set(), tasks, now, spent=0.0, max_cost=0.06)
    assert c.slot == "s1" and c.reason.startswith("budget: predicted total $0.07")
