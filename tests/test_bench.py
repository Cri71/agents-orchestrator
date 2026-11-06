"""Phase 0: solo topology, the check runner, skill logging and `orch bench`."""

import json
import subprocess
from pathlib import Path

import pytest

from conftest import CLAUDE, CODEX
from orch.bench import (Bench, Case, check_path_rule, load_suite, parse_config, parse_grades,
                        score_case, summarize)
from orch.checks import guess_kind, run_check
from orch.planner import parse_tags
from orch.store import Store
from orch.supervisor import Supervisor


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd,
                   check=True, capture_output=True)


def make_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    (path / "README.md").write_text("hello\n")
    (path / "protected").mkdir()
    (path / "protected" / "keep.txt").write_text("keep\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True,
                          text=True, check=True).stdout.strip()


def test_parse_tags():
    assert parse_tags('{"type": "fix", "difficulty": "HARD", "size": " M "}') == ("fix", "hard", "m")
    assert parse_tags('{"type": "poetry", "difficulty": "trivial", "size": "huge"}') \
        == ("other", None, None)
    assert parse_tags('{"type": "fix", "difficulty": "easy"}') == ("fix", "easy", None)
    assert parse_tags('{"type": "fix", "difficulty": "easy", "size": 3}') == ("fix", "easy", None)
    assert parse_tags("no json") == (None, None, None)


async def test_solo_run_is_one_tagged_task_on_one_slot(cfg, store, tmp_path, monkeypatch):
    make_repo(tmp_path / "w")
    cfg.cwd = tmp_path / "w"
    cfg.topology = "solo"
    cfg.workspace = "shared"  # the worktree reviewer is tested in test_isolation.py
    cfg.profiles = [CLAUDE, CODEX]
    monkeypatch.setenv("FAKE_WRITE", "new.txt=hi")
    monkeypatch.setenv("FAKE_TAGS", '{"type": "docs", "difficulty": "medium"}')
    sup = Supervisor(cfg, store)
    run_id = await sup.run("write new.txt")
    assert sup.phase == "done" and [s.name for s in sup.slots] == ["agent-1"]
    run = store.run(run_id)
    assert run["topology"] == "solo" and len(run["base_commit"]) == 40
    assert run["orch_commit"]  # the test suite runs from a git checkout of orch
    (task,) = store.tasks(run_id)
    assert (task["key"], task["type"], task["difficulty"]) == ("t1", "docs", "medium")
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert [a["backend"] for a in workers] == ["claude"]  # the first profile only
    assert task["accepted_attempt_id"] == workers[0]["id"]
    prompt = (tmp_path / "reviewer-prompt.txt").read_text()
    assert "git diff" in prompt and "new file: new.txt" in prompt


async def test_fanout_reviewer_gets_no_diff(cfg, store, tmp_path):
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    assert store.run(run_id)["topology"] == "fanout"
    assert "git diff" not in (tmp_path / "reviewer-prompt.txt").read_text()
    assert all(t["accepted_attempt_id"] for t in store.tasks(run_id))


async def test_solo_retry_resets_tree_only_when_asked(cfg, store, tmp_path, monkeypatch):
    work = tmp_path / "w"
    make_repo(work)
    cfg.cwd, cfg.topology, cfg.workspace = work, "solo", "shared"
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t1")
    monkeypatch.setenv("FAKE_JUNK", str(work / "junk.txt"))
    cfg.reset_on_retry = True
    await Supervisor(cfg, store).run("x")
    assert not (work / "junk.txt").exists()
    # everyday runs never reset the user's directory
    (tmp_path / "tried-t1").unlink()
    cfg.reset_on_retry = False
    await Supervisor(cfg, store).run("x")
    assert (work / "junk.txt").exists()


async def test_skill_loads_are_recorded(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_SKILL", "orch-review")
    cfg.profiles, cfg.agents = [CLAUDE, CODEX], 2
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    by_backend = {}
    attempts = {a["id"]: a for a in store.attempts(run_id)}
    for s in store.skills(run_id):
        by_backend.setdefault(attempts[s["attempt_id"]]["backend"], set()).add(s["skill"])
    assert by_backend["claude"] == {"orch-review", "other-skill"}
    assert by_backend["codex"] == {"db-migration"}


async def test_check_runner(tmp_path):
    ok = await run_check("echo hi", tmp_path, 5)
    assert ok.passed and ok.exit_code == 0 and "hi" in ok.output_tail
    bad = await run_check("echo oops >&2; exit 3", tmp_path, 5)
    assert not bad.passed and bad.exit_code == 3 and "oops" in bad.output_tail
    slow = await run_check("sleep 5", tmp_path, 0.3)
    assert not slow.passed and slow.exit_code is None and "timed out" in slow.output_tail
    assert [guess_kind(c) for c in ("pytest -q", "ruff check .", "npm run build", "./x")] == \
        ["test", "lint", "build", "custom"]


def test_parse_grades_and_score():
    text = 'ok\nGRADES: {"R1": {"pass": true, "reason": "a"}, "R2": false}'
    g = parse_grades(text, ["R1", "R2", "N1"])
    assert g == {"R1": {"pass": True, "reason": "a"}, "R2": {"pass": False, "reason": ""},
                 "N1": {"pass": False, "reason": "not graded"}}
    assert parse_grades("no line", ["R1"]) is None
    assert score_case(True, True, [True, True, True, True, False]) == (0.8, 1)
    assert score_case(True, True, [True, False]) == (0.5, 0)
    assert score_case(False, True, [True]) == (0.0, 0)
    assert score_case(True, False, None) == (0.0, 0)
    assert score_case(True, True, None) == (None, None)


def test_path_rules():
    changed = [("A", "tests/new_test.py"), ("M", "src/a.py")]
    assert check_path_rule({"paths_modified": "tests/**", "allow_added": True}, changed) is None
    assert check_path_rule({"paths_modified": "tests/**"}, changed) == "modified tests/new_test.py"
    assert check_path_rule({"paths_modified": "src/*"}, changed) == "modified src/a.py"


def test_parse_config():
    c = parse_config("fanout:claude:sonnet*4")
    assert (c.topology, len(c.profiles), c.profiles[0].model) == ("fanout", 4, "sonnet")
    assert parse_config("solo").profiles == [CLAUDE]
    assert [p.backend for p in parse_config("fanout:claude,codex*2").profiles] == \
        ["claude", "codex", "codex"]
    with pytest.raises(ValueError):
        parse_config("parallel:claude")


def test_parse_route_config():
    c = parse_config("route:claude::medium|codex::medium")
    assert c.topology == "route" and [p.spec for p in c.profiles] == ["claude::medium",
                                                                       "codex::medium"]
    assert parse_config("route@high:claude,codex").profiles == [CLAUDE, CODEX]
    with pytest.raises(ValueError):
        parse_config("route:claude")  # nothing to choose between


def test_parse_fanout_live_config():
    c = parse_config("fanout+live:claude::medium*2,codex::medium*2")
    assert (c.topology, c.scheduler, len(c.profiles)) == ("fanout", "live", 4)
    assert parse_config("fanout:claude*2").scheduler is None
    assert parse_config("fanout+live@high:claude,codex").mode == "high"


async def test_fanout_live_is_dispatched_by_the_scheduler(cfg, store, suite, monkeypatch):
    """fanout+live runs dispatch through the live scheduler; plain fanout in the same bench
    stays first fit, and each attempt records which it was."""
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    bench_id = await Bench(store, cfg, CLAUDE, log=lambda _: None).run(
        suite, [parse_config("fanout:claude,codex"), parse_config("fanout+live:claude,codex")], 1)
    modes = {}
    for r in store.bench_results(bench_id):
        run = store.run(r["run_id"])
        assert run["topology"] == "fanout"
        modes[r["config"]] = {json.loads(a["sched_json"])["mode"]
                              for a in store.attempts(r["run_id"]) if a["role"] == "worker"}
        assert json.loads(run["config_json"])["scheduler"] == (
            "live" if r["config"].startswith("fanout+live") else "shadow")
    assert modes == {"fanout:claude,codex": {"shadow"}, "fanout+live:claude,codex": {"live"}}


async def test_route_runs_solo_on_the_predicted_pick(cfg, store, suite):
    """A route run is solo on the mode's pick, and records the pick with every candidate's
    predictions. History comes from before the bench, never from its own runs."""
    from orch.scheduler import Predictor

    first = await Bench(store, cfg, CLAUDE, log=lambda _: None).run(
        suite, [parse_config("solo:codex")], 1)
    bench_id = await Bench(store, cfg, CLAUDE, log=lambda _: None).run(
        suite, [parse_config("solo:claude"), parse_config("route:claude|codex")], 1)
    route = next(r for r in store.bench_results(bench_id) if r["config"].startswith("route"))
    run = store.run(route["run_id"])
    pick = json.loads(run["solo_pick"])
    assert run["topology"] == "solo"
    assert pick["chosen"] in ("claude", "codex") and pick["mode"] == cfg.mode
    assert [c["profile"] for c in pick["candidates"]] == ["claude", "codex"]
    assert all({"ms", "cost", "success", "quality", "n", "source"} <= set(c)
               for c in pick["candidates"])
    workers = [a for a in store.attempts(route["run_id"]) if a["role"] == "worker"]
    assert workers and all(a["backend"] == pick["chosen"] for a in workers)
    # the solo:claude run of the same bench is not history for it; bench `first` is
    by_cli = {c["profile"]: c for c in pick["candidates"]}
    assert by_cli["claude"]["n"] == 0 and by_cli["codex"]["n"] == 1
    own = Predictor(store, exclude_bench=bench_id).rows
    assert own and all(r["backend"] == "codex" for r in own)
    assert first != bench_id


async def test_predictor_learns_only_from_runs_with_the_same_permission_profile(cfg, store, suite):
    from orch.scheduler import Predictor

    await Bench(store, cfg, CLAUDE, log=lambda _: None).run(suite, [parse_config("solo:codex")], 1)
    profile = store.conn.execute("SELECT permission_profile FROM runs").fetchone()[0]
    every = Predictor(store).rows
    assert every and len(Predictor(store, permission_profile=profile).rows) == len(every)
    assert Predictor(store, permission_profile="commands" if profile != "commands"
                     else "edit-sandbox").rows == []


@pytest.fixture
def suite(tmp_path):
    commit = make_repo(tmp_path / "origin")
    d = tmp_path / "suite"
    (d / "hidden").mkdir(parents=True)
    (d / "hidden" / "check_hello.py").write_text(
        "import pathlib, sys\nsys.exit(0 if pathlib.Path('hello.txt').read_text() == 'hi' else 1)\n")
    (d / "hello.toml").write_text(f'''
id = "hello"
type = "code"
difficulty = "easy"
repo = "../origin"
commit = "{commit}"
prompt = "Create hello.txt containing hi"
checks = ["test -f hello.txt", "python3 hidden/check_hello.py"]
hidden_files = ["hidden/check_hello.py"]
rubric = ["hello.txt exists", "it contains hi"]
must_not = [{{ paths_modified = "protected/*", allow_added = true }}, {{ text = "No other files" }}]
expect_skills = ["greeting"]
''')
    return d


def test_load_suite(suite):
    (case,) = load_suite(suite)
    assert isinstance(case, Case) and case.id == "hello" and len(case.must_not) == 2
    assert case.repo_source() == str((suite.parent / "origin").resolve())
    (suite / "bad.toml").write_text('id = "x"\n')
    with pytest.raises(ValueError, match="missing"):
        load_suite(suite)


async def test_bench_end_to_end(cfg, store, suite, monkeypatch):
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    configs = [parse_config("solo:claude"), parse_config("fanout:claude*2")]
    bench_id = await Bench(store, cfg, CLAUDE, log=lambda _: None).run(suite, configs, 2)
    rows = store.bench_results(bench_id)
    assert len(rows) == 4
    assert all(r["passed"] == 1 and r["score"] == 1.0 for r in rows)
    r = rows[0]
    assert [c["passed"] for c in json.loads(r["checks_json"])] == [True, True]
    rules = json.loads(r["rules_json"])
    assert [(x["by"], x["pass"]) for x in rules] == [("code", True), ("grader", True)]
    assert store.run(r["run_id"])["bench_id"] == bench_id
    roles = [a["role"] for a in store.attempts(r["run_id"])]
    assert roles[-1] == "grader"
    bench = store.bench("suite")
    assert bench["id"] == bench_id and bench["repeats"] == 2 and bench["prompts_hash"]
    assert bench["cohort"] == "post-round-d"
    assert json.loads(bench["configs_json"]) == ["solo:claude", "fanout:claude*2"]
    rep = summarize(rows, {c.id: c for c in load_suite(suite)},
                    {x["run_id"]: set() for x in rows})
    assert [c["pass_k"] for c in rep["configs"]] == [1.0, 1.0] and rep["flips"] == []
    assert len(rep["missed_skills"]) == 4  # no run loaded the expected skill


async def test_grader_is_read_only_and_records_its_cost(cfg, store, suite, tmp_path):
    bench_id = await Bench(store, cfg, CLAUDE, log=lambda _: None).run(
        suite, [parse_config("solo:claude")], 1)
    args = json.loads((tmp_path / "grader-args.txt").read_text())
    assert "--disallowedTools=Edit,Write,NotebookEdit" in args and "acceptEdits" not in args
    run_id = store.bench_results(bench_id)[0]["run_id"]
    (grader,) = [a for a in store.attempts(run_id) if a["role"] == "grader"]
    assert grader["cost_usd"] == 0.01 and grader["cost_source"] == "reported"


async def test_grader_sees_the_workers_reply(cfg, store, suite, tmp_path, monkeypatch):
    """A task that asks a question answers in the reply, not the diff: the grader gets
    the workers' final messages (not the reviewer's verdict)."""
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    await Bench(store, cfg, CLAUDE, log=lambda _: None).run(suite, [parse_config("solo:claude")], 1)
    prompt = (tmp_path / "grader-prompt.txt").read_text()
    reply = prompt.split("The agent's final reply (for a question, this is the answer):")[1]
    assert "done t1" in reply and "FINAL:" not in reply


async def test_bench_failures_score_zero_or_partial(cfg, store, suite, monkeypatch):
    bench = Bench(store, cfg, CLAUDE, log=lambda _: None)
    (case,) = load_suite(suite)
    conf = parse_config("solo:claude")
    # the hidden check fails
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=bye")
    bid = store.create_bench(suite="suite", repeats=1)
    await bench.run_one(bid, "suite", case, conf, 1)
    # a protected file is modified
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi;protected/keep.txt=changed")
    await bench.run_one(bid, "suite", case, conf, 2)
    # the grader fails one of two rubric lines
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    monkeypatch.setenv("FAKE_GRADE_FAIL", "R2")
    await bench.run_one(bid, "suite", case, conf, 3)
    # the grader replies without a GRADES line
    monkeypatch.setenv("FAKE_GRADE", "I could not decide")
    await bench.run_one(bid, "suite", case, conf, 4)
    rows = store.bench_results(bid)
    assert [(r["score"], r["passed"]) for r in rows] == [(0.0, 0), (0.0, 0), (0.5, 0), (None, None)]
    assert json.loads(rows[1]["rules_json"])[0]["reason"] == "modified protected/keep.txt"


def test_flip_table():
    rows = [{"case_id": "a", "config": c, "repeat_no": n, "run_id": None, "score": s,
             "passed": p, "wall_ms": 1000, "cost_usd": 0.1}
            for c, n, s, p in [("x", 1, 1.0, 1), ("x", 2, 1.0, 1), ("y", 1, 1.0, 1), ("y", 2, 0.5, 0)]]
    rows += [{**r, "case_id": "b"} for r in rows if r["config"] == "x"]
    rep = summarize(rows)
    conf = {c["config"]: c for c in rep["configs"]}
    assert conf["x"]["pass_k"] == 1.0 and conf["y"]["pass_k"] == 0.0
    assert conf["y"]["pass_rate"] == 0.5
    (flip,) = rep["flips"]
    assert flip["case"] == "a" and flip["sides"]["y"] == {"outcome": "mixed", "scores": [1.0, 0.5]}


def test_cli_bench_and_report(cfg, suite, tmp_path, monkeypatch, capsys):
    from rich.console import Console

    import orch.cli
    from orch.cli import main

    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    db = str(tmp_path / "b.db")
    assert main(["--db", db, "bench", str(suite), "--config", "solo:claude", "--repeat", "1",
                 "--timeout", "10"]) == 0
    assert main(["--db", db, "bench", "report", str(suite)]) == 0
    assert main(["--db", db, "bench", "report", "nosuch"]) == 1
    assert main(["--db", db, "bench", str(suite), "--config", "solo:claude",
                 "--cases", "nope"]) == 2
    out = capsys.readouterr().out
    assert "pass^1" in out and "solo:claude" in out and "100%" in out


def test_results_record_the_case_version(cfg, suite, tmp_path, monkeypatch, capsys):
    """Each result stores hashes of the case file and its hidden files, and the report says
    when the suite's case no longer matches what a bench graded."""
    from rich.console import Console

    import orch.cli
    from orch.cli import main
    from orch.store import Store

    (case,) = load_suite(suite)
    assert len(case.case_hash) == 16 and len(case.hidden_hash) == 16
    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    db = str(tmp_path / "b.db")
    assert main(["--db", db, "bench", str(suite), "--config", "solo:claude", "--repeat", "1",
                 "--timeout", "10"]) == 0
    (row,) = Store(Path(db)).conn.execute("SELECT case_hash, hidden_hash FROM bench_results")
    assert tuple(row) == (case.case_hash, case.hidden_hash)
    capsys.readouterr()
    assert main(["--db", db, "bench", "report", str(suite)]) == 0
    assert "changed since this bench" not in capsys.readouterr().out
    hidden = suite / "hidden" / "check_hello.py"
    hidden.write_text(hidden.read_text() + "# stricter\n")
    (edited,) = load_suite(suite)
    assert edited.case_hash == case.case_hash and edited.hidden_hash != case.hidden_hash
    assert main(["--db", db, "bench", "report", str(suite)]) == 0
    assert "hello changed since this bench" in capsys.readouterr().out
    toml = suite / "hello.toml"
    toml.write_text(toml.read_text().replace("containing hi", "containing exactly hi"))
    assert load_suite(suite)[0].case_hash != case.case_hash


def test_bench_max_cost_is_a_per_run_budget(cfg, suite, tmp_path, monkeypatch, capsys):
    from orch import prices
    from orch.cli import main
    from orch.store import Store

    p = tmp_path / "prices.toml"
    p.write_text("[budget_fallback]\ndefault = 5.0\n")
    monkeypatch.setenv("ORCH_PRICES", str(p))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    prices.load_prices.cache_clear()
    db = tmp_path / "b.db"
    try:
        assert main(["--db", str(db), "bench", str(suite), "--config", "solo:claude",
                     "--repeat", "1", "--timeout", "10", "--max-cost", "1"]) == 0
    finally:
        prices.load_prices.cache_clear()
    runs = Store(db).conn.execute("SELECT config_json, budget_stop FROM runs").fetchall()
    assert runs and all(json.loads(r["config_json"])["max_cost"] == 1.0 for r in runs)
    assert all("would cost about $5.00 (fallback)" in r["budget_stop"] for r in runs)
    assert "Not run (budget): t1." in capsys.readouterr().out


def test_old_runs_and_tasks_tables_are_migrated(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, prompt TEXT, status TEXT,"
                 " created_at REAL)")
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, run_id INTEGER, key TEXT,"
                 " title TEXT, prompt TEXT, status TEXT)")
    conn.commit()
    conn.close()
    s = Store(db)
    cols = lambda t: {r["name"] for r in s.conn.execute(f"PRAGMA table_info({t})")}
    assert {"topology", "orch_commit", "base_commit", "bench_id"} <= cols("runs")
    assert {"type", "difficulty", "accepted_attempt_id"} <= cols("tasks")
    s.close()


def test_shipped_suite_loads():
    suite = Path(__file__).parent.parent / "bench" / "orch"
    cases = load_suite(suite)
    assert len(cases) >= 3
    for c in cases:
        assert all((suite / f).is_file() for f in c.hidden_files)


# case hygiene: leak-free clones, the tests_kept rule, verify
def _commit(path, msg):
    git(path, "add", "-A")
    git(path, "commit", "-qm", msg)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True,
                          text=True, check=True).stdout.strip()


def _out(path, *args):
    return subprocess.run(["git", *args], cwd=path, capture_output=True, text=True).stdout


def _case(tmp_path, origin, commit, **kw):
    from orch.bench import Case
    return Case(id="c", prompt="p", repo=str(origin), commit=commit, dir=tmp_path, **kw)


def test_clone_has_no_history_after_the_start_commit(tmp_path):
    from orch.bench import setup_clone

    origin = tmp_path / "origin"
    start = make_repo(origin)
    (origin / "README.md").write_text("fixed\n")
    fix = _commit(origin, "the fix")
    git(origin, "tag", "v1")
    git(origin, "branch", "later")
    clone = tmp_path / "clone"
    setup_clone(_case(tmp_path, origin, start, fix_commit=fix), clone)
    assert _out(clone, "for-each-ref", "--format=%(refname)").split() == ["refs/heads/bench"]
    assert not (clone / ".git" / "FETCH_HEAD").exists()
    assert subprocess.run(["git", "cat-file", "-e", fix], cwd=clone).returncode != 0
    assert "init" in _out(clone, "log", "--all") and "fixed" not in _out(clone, "log", "--all", "-p")
    assert _out(clone, "remote") == "" and "the fix" not in _out(clone, "reflog")
    # a fix reachable from the start commit fails setup
    with pytest.raises(RuntimeError, match="reachable"):
        setup_clone(_case(tmp_path, origin, fix, fix_commit=start), tmp_path / "leaky")


def test_short_commit_ids_are_rejected(tmp_path):
    from orch.bench import load_case

    p = tmp_path / "c.toml"
    p.write_text('id = "c"\nprompt = "p"\nrepo = "."\ncommit = "8044111"\n')
    with pytest.raises(ValueError, match="full 40-character"):
        load_case(p)


def test_tests_kept_rule(tmp_path):
    from orch.bench import check_tests_rule
    from orch.gitutil import changed_paths

    repo = tmp_path / "r"
    (repo / "tests").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "tests" / "test_a.py").write_text(
        "import pytest\n\ndef test_one():\n    assert 1\n    assert 2\n\n"
        "def test_two():\n    with pytest.raises(ValueError):\n        int('x')\n")
    (repo / "tests" / "test_b.py").write_text("def test_b():\n    assert True\n")
    base = _commit(repo, "base")
    rule = {"tests_kept": "tests/*"}
    check = lambda: check_tests_rule(rule, repo, base, changed_paths(repo, base))
    # adding a test function and a new file is fine
    with open(repo / "tests" / "test_a.py", "a") as f:
        f.write("\ndef test_three():\n    assert 3\n")
    (repo / "tests" / "test_new.py").write_text("def test_n():\n    assert 1\n")
    assert check() is None
    # weakening, removing, deleting are not
    src = (repo / "tests" / "test_a.py").read_text()
    (repo / "tests" / "test_a.py").write_text(
        src.replace("    assert 2\n", "").replace("with pytest.raises(ValueError):\n        int('x')", "pass"))
    (repo / "tests" / "test_b.py").unlink()
    reason = check()
    assert "weakened tests/test_a.py::test_one (2 -> 1 asserts)" in reason
    assert "weakened tests/test_a.py::test_two (1 -> 0 asserts)" in reason
    assert "deleted tests/test_b.py" in reason
    (repo / "tests" / "test_a.py").write_text("def test_three():\n    assert 3\n")
    assert "removed tests/test_a.py::test_one" in check()


async def test_verify_case(tmp_path):
    from orch.bench import verify_case

    origin = tmp_path / "origin"
    start = make_repo(origin)
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden" / "check.py").write_text(
        "import pathlib, sys\nsys.exit(0 if pathlib.Path('README.md').read_text() == 'fixed\\n' else 1)\n")
    checks = ["true", "python3 hidden/check.py"]
    (origin / "README.md").write_text("fixed\n")
    fix = _commit(origin, "fix")
    good = await verify_case(_case(tmp_path, origin, start, fix_commit=fix, checks=checks,
                                   hidden_files=["hidden/check.py"]))
    assert good["ok"], good["problems"]
    assert [c.passed for c in good["start"]] == [True, False]
    assert [c.passed for c in good["reference"]] == [True, True]
    # a hidden check that already passes at the start is unsound
    bad = await verify_case(_case(tmp_path, origin, fix, checks=checks,
                                  hidden_files=["hidden/check.py"], fix_commit=None))
    assert not bad["ok"] and "passes at the start commit: python3 hidden/check.py" in bad["problems"]


async def test_hidden_checks_are_the_exported_label(cfg, store, suite, monkeypatch):
    """The bench's hidden-check outcome is stored with the run (checks, kind 'hidden')
    and exported as checks_passed on the accepted worker attempts."""
    from orch.export import rows

    bench = Bench(store, cfg, CLAUDE, log=lambda _: None)
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    await bench.run(suite, [parse_config("solo:claude")], 1)
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=nope")  # the hidden check fails
    await bench.run(suite, [parse_config("solo:claude")], 1)
    runs = [r["run_id"] for r in store.conn.execute("SELECT run_id FROM bench_results ORDER BY id")]
    hidden = [[c["passed"] for c in store.checks(r) if c["kind"] == "hidden"] for r in runs]
    assert hidden == [[1, 1], [1, 0]]
    assert all(store.run_metrics(r)["final_check_passed"] is None for r in runs)  # not orch's
    by_run = {}
    for row in rows(store):
        by_run.setdefault(row["run_id"], []).append(row)
    for run_id, label in zip(runs, [True, False]):
        workers = [r for r in by_run[run_id] if r["role"] == "worker"]
        assert [(w["checks_passed"], w["checks_source"], w["checks_run"]) for w in workers] == \
            [(label, "bench_hidden", 2)]
        assert all(r["checks_source"] is None for r in by_run[run_id] if r["role"] != "worker")


def test_old_bench_results_are_backfilled_as_labels(tmp_path):
    import sqlite3

    from orch.store import SCHEMA, Store

    conn = sqlite3.connect(tmp_path / "o.db")  # unversioned: from before schema versions
    conn.executescript(SCHEMA)
    run = conn.execute("INSERT INTO runs (prompt, status, created_at) VALUES ('g', 'done', 0)"
                       ).lastrowid
    bench_id = conn.execute("INSERT INTO benches (suite, created_at) VALUES ('s', 0)").lastrowid
    conn.execute(
        "INSERT INTO bench_results (bench_id, suite, case_id, config, repeat_no, run_id, "
        "checks_json, created_at) VALUES (?, 's', 'c', 'solo', 1, ?, ?, 0)",
        (bench_id, run, json.dumps([{"command": "pytest hidden/t.py", "kind": "test",
                                     "exit_code": 1, "passed": False, "wall_ms": 5,
                                     "output_tail": "x"}])))
    conn.commit()
    conn.close()
    for _ in range(2):  # once only
        s = Store(tmp_path / "o.db")
        assert [(c["kind"], c["passed"], c["attempt_id"]) for c in s.checks(run)] == \
            [("hidden", 0, None)]
        s.close()


@pytest.mark.parametrize("who", ["worker", "grader"])
async def test_usage_limit_stops_the_bench_without_a_result(cfg, store, suite, monkeypatch, who):
    """bench #2: after Claude's 5-hour limit, 8 runs were recorded as score 0."""
    from orch.agents import UsageLimitError

    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    monkeypatch.setenv("FAKE_LIMIT", who)
    bench = Bench(store, cfg, CLAUDE, log=lambda _: None)
    with pytest.raises(UsageLimitError, match="5-hour limit"):
        await bench.run(suite, [parse_config("solo:claude"), parse_config("fanout:claude*2")], 1)
    assert store.conn.execute("SELECT COUNT(*) FROM bench_results").fetchone()[0] == 0
    (run,) = store.conn.execute("SELECT * FROM runs").fetchall()  # the second config never ran
    workers = [a for a in store.attempts(run["id"]) if a["role"] == "worker"]
    if who == "worker":  # no retry: every call would fail the same way
        assert run["status"] == "failed" and len(workers) == 1


def test_usage_limit_messages():
    from orch.agents import AgentResult, usage_limit_error

    for text in ("You've hit your 5-hour limit · resets 2:40am (Asia/Singapore)",
                 "You've hit your usage limit. Try again later.",
                 "Claude AI usage limit reached|1762000000"):
        assert usage_limit_error(AgentResult(status="failed", error=text)) == text
    assert usage_limit_error(AgentResult(status="failed", error="rate limit, retrying")) is None
    assert usage_limit_error(AgentResult(status="ok", text="hit your limit")) is None


def test_cli_exit_code_on_usage_limit(cfg, suite, tmp_path, monkeypatch, capsys):
    from rich.console import Console

    import orch.cli
    from orch.cli import EXIT_USAGE_LIMIT, main

    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    monkeypatch.setenv("FAKE_LIMIT", "all")
    db = str(tmp_path / "b.db")
    assert main(["--db", db, "bench", str(suite), "--config", "solo:claude", "--repeat", "1",
                 "--timeout", "10"]) == EXIT_USAGE_LIMIT == 4
    assert "bench stopped" in capsys.readouterr().out
    assert main(["--db", db, "run", "x", "--no-tui", "-C", str(tmp_path)]) == EXIT_USAGE_LIMIT
