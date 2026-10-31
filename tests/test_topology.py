"""Phase 3: the `auto` topology rule."""

import json

import pytest

from orch.planner import PlannedTask
from orch.supervisor import Supervisor
from orch.topology import decide, max_parallelism, merge_coupled, order_shared, width


def T(key, deps=(), files=(), kind="code", diff="medium", interface=""):
    return PlannedTask(key=key, title=key, prompt=f"do {key}", depends_on=list(deps),
                       files=list(files), type=kind, difficulty=diff, interface=interface)


def test_merge_only_dependent_pairs_sharing_a_file():
    tasks, notes = merge_coupled([
        T("a", files=["x.py", "y.py"], kind="code", diff="easy", interface="adds f()"),
        T("b", ["a"], files=["x.py"], kind="test", diff="hard", interface="tests f"),
        T("c", files=["x.py"]),            # shares x.py but independent: not merged
        T("d", ["a"], files=["README.md"]),  # ignored file: not merged
        T("e", ["b"]),                     # depended on b, now on the merge
    ])
    by = {t.key: t for t in tasks}
    assert sorted(by) == ["a", "c", "d", "e"] and notes == ["merged b into a (share x.py)"]
    m = by["a"]
    assert m.merged_from == ["a", "b"] and m.prompt == "do a\n\nThen:\ndo b"
    assert (m.type, m.difficulty, m.files) == ("code", "hard", ["x.py", "y.py"])
    assert m.interface == "adds f()\ntests f" and by["e"].depends_on == ["a"]


def test_merge_cap_and_no_cycles():
    chain = [T("a", files=["x"]), T("b", ["a"], files=["x"]), T("c", ["b"], files=["x"]),
             T("d", ["c"], files=["x"])]
    tasks, _ = merge_coupled(chain)
    assert sorted(len(t.merged_from or [t.key]) for t in tasks) == [1, 3]
    # c depends on a both directly and through b; merging a and c would make a cycle
    tasks, notes = merge_coupled([T("a", files=["x"]), T("b", ["a"], files=["y"]),
                                  T("c", ["a", "b"], files=["x"])])
    assert notes == [] and len(tasks) == 3


def test_order_independent_tasks_sharing_a_file():
    tasks, notes = order_shared([T("a", files=["x", "y"]), T("b", files=["x"]), T("c", files=["z"])])
    by = {t.key: t for t in tasks}
    assert by["a"].depends_on == ["b"] and notes == ["ordered b before a"]
    assert by["c"].depends_on == [] and by["b"].depends_on == []


def test_width_and_max_parallelism():
    assert width([T("a"), T("b"), T("c")]) == 3
    assert width([T("a"), T("b", ["a"]), T("c", ["b"])]) == 1
    assert width([T("a"), T("b", ["a"]), T("c", ["a"]), T("d", ["b", "c"])]) == 2
    assert max_parallelism([T("a"), T("b")]) == pytest.approx(2.0)
    # a hard task dominates: (15 + 2) / 15
    assert max_parallelism([T("a", diff="hard"), T("b", diff="easy")]) == pytest.approx(17 / 15)


@pytest.mark.parametrize("plan, reason", [
    ([T("a", files=["x"]), T("b", ["a"], files=["x"])], "collapsed: one task after merged b into a (share x)"),
    ([T("a"), T("b", ["a"])], "collapsed: width 1"),
    ([T("a", diff="hard"), T("b", diff="easy")], "collapsed: max parallelism 1.13 < 1.5 (width 2)"),
    ([T("a", kind="research"), T("b", kind="research")], "collapsed: every task is research"),
])
def test_decide_collapses(plan, reason):
    topology, why, tasks = decide("the goal", plan)
    assert topology == "solo" and why == reason
    (t,) = tasks
    assert t.prompt == "the goal" and t.merged_from == [p.key for p in plan]


def test_decide_fans_out():
    topology, why, tasks = decide("g", [T("a"), T("b"), T("c", ["a", "b"])])
    assert topology == "fanout" and why.startswith("fanout: 3 tasks, width 2")
    assert {t.key: t.depth for t in tasks}["c"] == 2


async def test_auto_run_collapses_to_one_slot(cfg, store, monkeypatch):
    cfg.topology = "auto"
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [
        {"id": "t1", "prompt": "a", "files": ["x.py"], "difficulty": "easy"},
        {"id": "t2", "prompt": "b", "files": ["x.py"], "depends_on": ["t1"], "difficulty": "hard"},
    ]}))
    sup = Supervisor(cfg, store)
    run_id = await sup.run("the goal")
    run = store.run(run_id)
    assert (run["topology"], run["topology_reason"]) == \
        ("solo", "collapsed: one task after merged t2 into t1 (share x.py)")
    (task,) = store.tasks(run_id)
    assert (task["prompt"], task["difficulty"], json.loads(task["merged_from"])) == \
        ("the goal", "hard", ["t1", "t2"])
    assert [s.name for s in sup.slots] == ["agent-1"]


async def test_auto_run_fans_out_and_explicit_is_logged(cfg, store):
    cfg.topology = "auto"
    run_id = await Supervisor(cfg, store).run("build it")  # default fake plan: t1, t2 -> t3
    run = store.run(run_id)
    assert run["topology"] == "fanout" and run["topology_reason"].startswith("fanout: 3 tasks")
    cfg.topology = "fanout"
    run_id = await Supervisor(cfg, store).run("build it")
    assert store.run(run_id)["topology_reason"] == "explicit"
