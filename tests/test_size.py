"""Planner size tags, tags_source, the actual diff size of each attempt, bench cohorts,
and that size does not change scheduling (docs/specs/training-dataset.md, PR 2)."""

import asyncio
import json
import subprocess

import pytest
from test_bench import make_repo
from test_scheduler import CHEAP, FAST, add_history

from orch import gitutil, supervisor
from orch.planner import combined_size, parse_plan
from orch.store import Store
from orch.supervisor import Supervisor
from orch.topology import solo_task
from orch.workspace import Workspace

ID = ("-c", "user.name=t", "-c", "user.email=t@t")


def git(cwd, *args) -> str:
    return subprocess.run(["git", *ID, *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout


def plan(*tasks):
    return json.dumps({"tasks": [dict(id=k, title=k, prompt=f"do {k}", **kw) for k, kw in tasks]})


@pytest.fixture
def repo(cfg, tmp_path):
    work = tmp_path / "repo"
    make_repo(work)
    cfg.cwd = work
    return work


# planner output
def test_plan_size_valid_invalid_and_missing():
    tasks = parse_plan(plan(("a", {"size": "XL"}), ("b", {"size": "huge"}), ("c", {}),
                            ("d", {"size": None}), ("e", {"size": 3}), ("f", {"size": " s "})), 10)
    assert [t.size for t in tasks] == ["xl", None, None, None, None, "s"]
    assert {t.tags_source for t in tasks} == {"planner"}


@pytest.mark.parametrize("sizes, size", [
    (["xs", "xs"], "s"),        # 10 + 10 lines
    (["s", "xs"], "m"),         # 50 + 10
    (["m", "m"], "l"),          # 200 + 200
    (["l", "xs"], "xl"),        # 500 + 10
    (["xl", "s"], "xl"),
    (["m"], "m"),
    (["s", None], None),        # an untagged part: not guessed
    ([], None),
    (["xl", "invalid"], None),
    (["xs"] * 5, "s"),  # bound total 50
    (["s"] * 4, "m"),   # bound total 200
    (["s"] * 10, "l"),  # bound total 500
    (["s"] * 11, "xl"),
])
def test_combined_size(sizes, size):
    assert combined_size(sizes) == size


def test_collapsed_plan_combines_sizes():
    tasks = parse_plan(plan(("a", {"size": "s"}), ("b", {"size": "s"})), 10)
    t = solo_task("goal", tasks)
    assert (t.size, t.tags_source) == ("m", "planner")


async def test_tasks_store_size_and_tags_source(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", plan(("t1", {"type": "code", "difficulty": "easy",
                                                  "size": "m"}),
                                         ("t2", {"size": "enormous"}), ("t3", {})))
    run_id = await Supervisor(cfg, store).run("x")
    rows = {t["key"]: (t["type"], t["difficulty"], t["size"], t["tags_source"])
            for t in store.tasks(run_id)}
    assert rows == {"t1": ("code", "easy", "m", "planner"),
                    "t2": (None, None, None, None),  # nothing usable: no source either
                    "t3": (None, None, None, None)}


@pytest.mark.parametrize("tags, stored", [
    ('{"type": "fix", "difficulty": "hard", "size": "l"}', ("fix", "hard", "l", "tagger")),
    ('{"type": "fix", "difficulty": "hard"}', ("fix", "hard", None, "tagger")),
    ('{"type": "fix", "difficulty": "hard", "size": "big"}', ("fix", "hard", None, "tagger")),
    ("not json", (None, None, None, None)),
])
async def test_solo_tagger_fills_size(cfg, store, monkeypatch, tags, stored):
    monkeypatch.setenv("FAKE_TAGS", tags)
    cfg.topology = "solo"
    run_id = await Supervisor(cfg, store).run("x")
    (t,) = store.tasks(run_id)
    assert (t["type"], t["difficulty"], t["size"], t["tags_source"]) == stored


# actual size
def test_diff_size_counts_lines_files_and_skips_generated_files(tmp_path):
    work = tmp_path / "r"
    make_repo(work)
    (work / "a.py").write_text("1\n2\n3\n")
    (work / "uv.lock").write_text("x\n" * 50)
    git(work, "add", "-A")
    git(work, "commit", "-qm", "base")
    base = git(work, "rev-parse", "HEAD").strip()
    (work / "a.py").write_text("1\nTWO\n3\n4\n")       # +2 -1
    (work / "README.md").unlink()                       # -1
    (work / "uv.lock").write_text("y\n" * 80)           # lockfile: ignored
    (work / "img.bin").write_bytes(b"\x00\x01\x02")     # binary: a file, no lines
    (work / "__pycache__").mkdir()
    (work / "__pycache__" / "a.cpython-314.pyc").write_bytes(b"\x00")  # generated: ignored
    git(work, "add", "-A")
    assert gitutil.diff_size(work, "--cached", base) == (2, 2, 3)


def test_attempt_size_covers_commits_and_uncommitted_work(tmp_path):
    work = tmp_path / "r"
    base = make_repo(work)
    ws = Workspace(work, 1, base)
    ws.setup()
    wt = ws.new_attempt("t1", 1)
    (wt / "x.py").write_text("a\nb\n")
    git(wt, "add", "x.py")
    git(wt, "commit", "-qm", "the agent committed")    # committed: +2
    (wt / "README.md").write_text("hello\nworld\n")     # unstaged: +1
    (wt / "new.txt").write_text("n\n")                  # untracked: +1
    (wt / "ignored.log").write_text("z\n" * 9)
    (wt / ".gitignore").write_text("*.log\n")           # +1, and ignored.log is skipped
    assert ws.attempt_size(wt) == (5, 0, 4)
    ws.release(wt)
    ws.cleanup()


async def test_attempts_record_their_diff_size(cfg, store, repo, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", plan(("t1", {}), ("t2", {})))
    # Use a generated file per worker so measuring its diff doesn't introduce
    # an unrelated Git conflict between the independent tasks.
    monkeypatch.setenv("FAKE_WRITE", "out-{key}.txt=one\ntwo\n;{key}/package-lock.json={key}")
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t2")
    monkeypatch.setenv("FAKE_JUNK", "junk.txt")
    retry_started, first_merged = asyncio.Event(), asyncio.Event()
    run_agent, merge = supervisor.run_agent, Workspace.merge

    async def ordered_run(backend, profile, prompt, cwd, *args, **kwargs):
        # Both successful attempts start from the old integration tip. Hold
        # t2's retry after its worktree is created until t1's changes merge.
        if cwd.name == "t1-1":
            await asyncio.wait_for(retry_started.wait(), 10)
        elif cwd.name == "t2-2":
            retry_started.set()
            await asyncio.wait_for(first_merged.wait(), 10)
        return await run_agent(backend, profile, prompt, cwd, *args, **kwargs)

    def ordered_merge(workspace, key, message):
        outcome = merge(workspace, key, message)
        if key == "t1":
            first_merged.set()
        return outcome

    monkeypatch.setattr(supervisor, "run_agent", ordered_run)
    monkeypatch.setattr(Workspace, "merge", ordered_merge)
    run_id = await Supervisor(cfg, store).run("x")
    rows = sorted((a["task_key"], a["attempt_no"], a["status"], a["lines_added"],
                   a["lines_removed"], a["files_changed_n"])
                  for a in store.attempts(run_id) if a["role"] == "worker")
    assert rows == [("t1", 1, "ok", 2, 0, 1),           # the lockfile is not counted
                    ("t2", 1, "failed", 0, 0, 1),       # its empty junk file
                    ("t2", 2, "ok", 2, 0, 1)]
    assert {a["task_key"]: json.loads(a["files_changed"]) for a in store.attempts(run_id)
            if a["role"] == "worker" and a["status"] == "ok"} == {
        "t1": ["out-t1.txt", "t1/package-lock.json"],
        "t2": ["out-t2.txt", "t2/package-lock.json"],
    }


async def test_shared_directory_records_no_diff_size(cfg, store):
    run_id = await Supervisor(cfg, store).run("x")  # tmp_path is not a git repo
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert workers and all(a["lines_added"] is None and a["files_changed_n"] is None
                           for a in workers)


# scheduling ignores size
async def test_size_does_not_change_scheduling(cfg, tmp_path, monkeypatch, ordered_fake_agents):
    """The live scheduler decides the same with and without size tags, from the same
    history (each run gets its own database, so the first run is not history for the
    second)."""
    cfg.scheduler = "live"
    cfg.profiles, cfg.agents = [CHEAP, FAST], 2
    chain = [("c1", [])] + [(f"c{i}", [f"c{i - 1}"]) for i in range(2, 4)]
    decisions = []
    for i, sizes in enumerate(({}, {"side": "xl", "c1": "xs", "c3": "m"})):
        ordered_fake_agents()
        store = Store(tmp_path / f"s{i}.db")
        add_history(store, FAST, "code", "easy", 5, 60_000, 1.0, quality=0.95)
        add_history(store, CHEAP, "code", "easy", 5, 600_000, 0.1, quality=0.9)
        tasks = [(k, {"depends_on": d, "type": "code", "difficulty": "easy",
                      **({"size": sizes[k]} if k in sizes else {})})
                 for k, d in [("side", []), *chain]]
        monkeypatch.setenv("FAKE_PLAN", plan(*tasks))
        run_id = await Supervisor(cfg, store).run("x")
        decisions.append({a["task_key"]: (a["model"], a["pred_ms"], a["pred_source"], a["pred_tokens"],
                                          a["pred_cost"], a["pred_quality"], a["pred_success"],
                                          a["pred_quality_se"], a["pred_n"], a["pred_w"],
                                          a["rank_ms"], json.loads(a["sched_json"])["reason"],
                                          a["slack_ms"])
                          for a in store.attempts(run_id) if a["role"] == "worker"})
        if sizes:
            assert {t["key"]: t["size"] for t in store.tasks(run_id)}["side"] == "xl"
        store.close()
    assert decisions[0] == decisions[1]
    assert decisions[0]["c1"][0] == "fast" and decisions[0]["side"][0] == "cheap"


@pytest.mark.parametrize("sizes, expected", [
    (["s", "s", "s"], "m"), (["s", None, "s"], None),
    (["s", "invalid", "s"], None), (["s", "xl", "s"], "xl"),
    (["xl", None, "s"], None), (["xs", "xs", "s"], "m"),
])
def test_repeated_merges_preserve_original_sizes(sizes, expected):
    from itertools import permutations

    from orch.planner import PlannedTask
    from orch.topology import _merge_pair, decide, merge_coupled

    originals = [PlannedTask(k, k, k, size=size, files=["x.py"], depends_on=deps)
                 for k, size, deps in zip("abc", sizes, ([], ["a"], ["b"]))]
    a, b, c = originals
    assert _merge_pair(_merge_pair(a, b), c).size == expected
    assert _merge_pair(a, _merge_pair(b, c)).size == expected
    for order in permutations(originals):
        merged, notes = merge_coupled(list(order))
        assert len(notes) == 2 and len(merged) == 1
        assert merged[0].size == expected
        assert solo_task("g", merged).size == expected
        assert decide("g", list(order))[2][0].size == expected
    side = [PlannedTask(k, k, k, size="s") for k in ("d", "e", "f")]
    topology, _, tasks = decide("g", originals + side)
    assert topology == "fanout"
    assert next(t for t in tasks if t.key == "a").size == expected
