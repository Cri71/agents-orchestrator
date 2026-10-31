"""The shipped priors (src/orch/data/predictions.json): profiles without history are
neither rejected nor preferred, the critical path gets the fastest expected profile, and
untried profiles get explored on tasks with slack."""

import json
import random
import time

import pytest

from orch import predictions
from orch.modes import MODES
from orch.profiles import AgentProfile
from orch.scheduler import Predictor, Scheduler, SlotView, TaskView
from orch.supervisor import Supervisor
from test_scheduler import add_history

SHIPPED = predictions.parse(json.loads(predictions.SHIPPED.read_text()))
EFFORTS = [None, "low", "medium", "high", "xhigh", "max"]  # claude's
KNOWN, NEW = AgentProfile("claude", "known"), AgentProfile("claude", "new")


@pytest.mark.parametrize("effort", EFFORTS)
@pytest.mark.parametrize("difficulty", [None, "easy", "medium", "hard"])
def test_no_history_meets_every_mode_target(store, effort, difficulty):
    p = Predictor(store, bundle=SHIPPED).predict(AgentProfile("claude", "x", effort), "code",
                                                  difficulty)
    assert p.source == "bundled" and p.quality_se == 0.2
    assert all(p.meets(m["quality_target"]) for m in MODES.values())


def test_hardcoded_priors_are_unchanged(store):
    """Without the file (or with --predictions off) everything is as in #11: 0.75 with no
    uncertainty, which meets only the low target."""
    p = Predictor(store).predict(AgentProfile("claude"), "code", "medium")
    assert (p.quality, p.quality_se, p.success) == (0.75, 0.0, 0.85)
    assert [p.meets(m["quality_target"]) for m in MODES.values()] == [True, False, False]


def test_medium_effort_is_fastest_to_an_accepted_result(store):
    pred = Predictor(store, bundle=SHIPPED)
    exp = {e: pred.predict(AgentProfile("claude", "x", e), "code", "medium").exp_ms
           for e in EFFORTS}
    assert min(exp, key=exp.get) in (None, "medium") and exp[None] == exp["medium"]
    assert exp["low"] > exp["medium"]


def test_history_narrows_the_uncertainty(store):
    add_history(store, KNOWN, "code", "medium", 4, 60_000, 0.1, quality=0.7)
    add_history(store, KNOWN, "code", "medium", 4, 60_000, 0.1, quality=0.8)
    p = Predictor(store, bundle=SHIPPED).predict(KNOWN, "code", "medium")
    # 8 scores, sd 0.053: se 0.019, so 0.75 is now confidently below medium's 0.8
    assert p.source == "local" and p.quality == pytest.approx(0.75)
    assert p.quality_se == pytest.approx(0.0189, abs=1e-3)
    assert p.meets(MODES["low"]["quality_target"]) and not p.meets(MODES["medium"]["quality_target"])


def chain_and_side():
    return {"a": TaskView("a", [], "code", "medium", "pending"),
            "b": TaskView("b", ["a"], "code", "medium", "pending"),
            "side": TaskView("side", [], "code", "medium", "pending")}


@pytest.mark.parametrize("mode", list(MODES))
def test_critical_path_gets_fastest_expected_and_slack_gets_low_effort(store, mode):
    low, medium, high = (AgentProfile("claude", None, e) for e in ("low", "medium", "high"))
    sched = Scheduler(Predictor(store, bundle=SHIPPED), dict(MODES[mode], explore=0),
                      [low, medium, high])
    slots = [SlotView("s-low", low, True), SlotView("s-medium", medium, True),
             SlotView("s-high", high, True)]
    tasks, now = chain_and_side(), time.time()
    a = sched.choose(tasks["a"], slots, set(), tasks, now)
    assert a.slot == "s-medium" and "critical path" in a.reason and "meets target" in a.reason
    side = sched.choose(tasks["side"], slots, set(), tasks, now)
    assert side.slot == "s-low"  # equal scores in the slack: the cheaper effort


def test_before_the_low_effort_profile_took_the_critical_path(store):
    """The #11 priors (hardcoded): in low mode, low effort is predicted fastest with the
    same success, so it takes the critical path; in medium mode no slot meets the target
    and the first slot wins, which is first fit."""
    low, medium = AgentProfile("claude", None, "low"), AgentProfile("claude", None, "medium")
    slots = [SlotView("s-medium", medium, True), SlotView("s-low", low, True)]
    tasks = chain_and_side()
    for mode, slot, reason in [("low", "s-low", "meets target"),
                               ("medium", "s-medium", "no slot meets the quality target")]:
        sched = Scheduler(Predictor(store), dict(MODES[mode], explore=0), [low, medium])
        a = sched.choose(tasks["a"], slots, set(), tasks, time.time())
        assert a.slot == slot and reason in a.reason


def long_chain():
    """c1 -> ... -> c10, one minute each on the known profile, and a side task with nine
    minutes of slack: room for the new profile's 6.7 expected minutes."""
    tasks = {f"c{i}": TaskView(f"c{i}", [f"c{i - 1}"] if i > 1 else [], "code", "medium",
                               "pending") for i in range(1, 11)}
    tasks["side"] = TaskView("side", [], "code", "medium", "pending")
    tasks["a"] = tasks["c1"]
    return tasks


@pytest.fixture
def known_and_new(store):
    add_history(store, KNOWN, "code", "medium", 5, 60_000, 0.1, quality=0.9)
    return Predictor(store, bundle=SHIPPED)


def explorer(pred, eps, seed=0):
    return Scheduler(pred, dict(MODES["medium"], explore=eps), [KNOWN, NEW],
                     rng=random.Random(seed))


def test_new_profile_is_not_preferred_without_exploration(known_and_new):
    slots = [SlotView("s-new", NEW, True), SlotView("s-known", KNOWN, True)]
    tasks, now = long_chain(), time.time()
    for key in ("a", "side"):
        c = explorer(known_and_new, 0).choose(tasks[key], slots, set(), tasks, now)
        assert c.slot == "s-known" and not c.explored
        assert {x["slot"]: x["meets"] for x in c.candidates} == {"s-new": True, "s-known": True}


def test_exploration_tries_an_untried_profile_on_slack_only(known_and_new):
    slots = [SlotView("s-known", KNOWN, True), SlotView("s-new", NEW, True)]
    tasks, now = long_chain(), time.time()
    side = explorer(known_and_new, 1.0).choose(tasks["side"], slots, set(), tasks, now)
    assert side.slot == "s-new" and side.explored and side.reason.startswith("exploring")
    assert side.sched_json()["explored"] is True
    crit = explorer(known_and_new, 1.0).choose(tasks["a"], slots, set(), tasks, now)
    assert crit.slot == "s-known" and not crit.explored  # never on the critical path
    picks = [explorer(known_and_new, 0.1, seed).choose(tasks["side"], slots, set(), tasks,
                                                      now).explored for seed in range(200)]
    assert 5 <= sum(picks) <= 40  # about 10%


def test_no_exploration_when_the_budget_is_tight(known_and_new):
    slots = [SlotView("s-known", KNOWN, True), SlotView("s-new", NEW, True)]
    tasks, now = long_chain(), time.time()
    # known: local p90 $0.10, new: the $1 fallback. Without exploring: 0.10 + 10 x 0.10
    # = $1.10 fits $1.50; exploring: 1.00 + 1.00 = $2.00 does not
    c = explorer(known_and_new, 1.0).choose(tasks["side"], slots, set(), tasks, now,
                                            spent=0.0, max_cost=1.5)
    assert c.slot == "s-known" and not c.explored
    c = explorer(known_and_new, 1.0).choose(tasks["side"], slots, set(), tasks, now,
                                            spent=0.0, max_cost=5.0)
    assert c.slot == "s-new" and c.explored


async def test_exploration_is_recorded_in_the_run(cfg, store, monkeypatch):
    # known takes 10 min, so the a -> b chain leaves side 10 min of slack: room for new
    add_history(store, KNOWN, None, None, 5, 600_000, 0.01, quality=0.9)
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [
        {"id": "a", "title": "a", "prompt": "a"},
        {"id": "b", "title": "b", "prompt": "b", "depends_on": ["a"]},
        {"id": "side", "title": "s", "prompt": "s"}]}))
    # shadow dispatch gives a to agent-1; side then chooses between agent-2 (known) and
    # agent-3 (new)
    cfg.profiles, cfg.agents, cfg.explore = [KNOWN, KNOWN, NEW], 3, 1.0
    run_id = await Supervisor(cfg, store).run("x")
    sched = {a["task_key"]: json.loads(a["sched_json"]) for a in store.attempts(run_id)
             if a["role"] == "worker"}
    assert sched["side"]["explored"] is True and sched["a"]["explored"] is False
    assert json.loads(store.run(run_id)["config_json"])["resolved"]["explore"] == 1.0
    from orch.export import rows

    ids = {a["task_key"]: a["id"] for a in store.attempts(run_id) if a["role"] == "worker"}
    exported = {r["attempt_id"]: r["explored"] for r in rows(store)}
    # shadow: first fit ran side on agent-2, not the explored agent-3
    assert sched["side"]["dispatched"] != sched["side"]["choice"]
    assert exported[ids["side"]] is False and exported[ids["a"]] is False
    # had dispatch followed the choice (live mode), the attempt is an exploration
    store.update_attempt(ids["side"], sched_json=json.dumps(
        dict(sched["side"], dispatched=sched["side"]["choice"])))
    assert {r["attempt_id"]: r["explored"] for r in rows(store)}[ids["side"]] is True
