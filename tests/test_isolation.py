"""Phase 2: per-attempt worktrees, the integration branch, merges, handoff by pointers and
the read-only reviewer."""

import json
import subprocess

import pytest

from conftest import CLAUDE, CODEX
from orch.agents import ClaudeBackend, CodexBackend
from orch.config import Config
from orch.planner import PlannedTask, handoff_text, shared_files, split_result, worker_prompt
from orch.supervisor import Supervisor
from orch.topology_advisor import TopologyPolicy
from test_bench import make_repo


def git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout


@pytest.fixture
def repo(cfg, tmp_path):
    work = tmp_path / "repo"
    make_repo(work)
    cfg.cwd = work
    return work


def plan(*tasks):
    return json.dumps({"tasks": [dict(id=k, title=k, prompt=f"do {k}", **kw) for k, kw in tasks]})


async def test_fanout_runs_in_worktrees_and_merges(cfg, store, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_WRITE", "out-{key}.txt={key}")
    monkeypatch.setenv("FAKE_RESULT", "1")
    head = git(repo, "rev-parse", "HEAD").strip()
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    assert sup.phase == "done"
    run = store.run(run_id)
    branch = f"orch/run-{run_id}/integration"
    assert (run["workspace"], run["result_branch"], run["base_commit"]) == ("worktree", branch, head)
    # the user's checkout is untouched and clean; worktrees and task branches are gone
    assert git(repo, "rev-parse", "HEAD").strip() == head
    assert not list(repo.glob("out-*.txt"))
    assert git(repo, "status", "--porcelain") == ""
    assert not (repo / ".orch" / "worktrees" / str(run_id)).exists()
    assert git(repo, "branch", "--list", "orch/*").split() == [branch]
    # one --no-ff merge per task on the integration branch
    log = git(repo, "log", "--format=%s", f"{head}..{branch}", "--merges")
    assert sorted(log.split("\n")[:-1]) == ["orch: merge t1: first", "orch: merge t2: second",
                                             "orch: merge t3: third"]
    assert git(repo, "show", f"{branch}:out-t3.txt") == "t3"
    tasks = {t["key"]: t for t in store.tasks(run_id)}
    for a in store.attempts(run_id):
        if a["role"] == "worker":
            assert a["merge_status"] == "merged" and a["worktree"]
            assert json.loads(a["files_changed"]) == [f"out-{a['task_key']}.txt"]
            assert json.loads(a["result_json"])["summary"] == f"did {a['task_key']}"
            assert tasks[a["task_key"]]["accepted_attempt_id"] == a["id"]
    # t3 started from a tree that already held its dependencies' work
    assert {"out-t1.txt", "out-t2.txt"} <= set((tmp_path / "ls-t3.txt").read_text().split())
    # and its prompt points at the code instead of pasting output
    prompt = (tmp_path / "prompt-t3.txt").read_text()
    assert "summary: did t1" in prompt and "interface: api-t1" in prompt
    assert "open issues: todo-t1" in prompt and "files changed: out-t1.txt" in prompt
    assert f"git log -p {head[:12]}..HEAD" in prompt
    assert "Do not edit files that belong to other tasks" not in prompt


async def test_reviewer_is_read_only_in_the_integration_tree(cfg, store, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_WRITE", "out-{key}.txt={key}")
    run_id = await Supervisor(cfg, store).run("build it")
    env = json.loads((tmp_path / "reviewer-env.txt").read_text())
    assert env["skill"] is True  # orch-review installed in the reviewer's checkout
    assert env["cwd"].endswith(f".orch/worktrees/{run_id}/integration")
    assert "--disallowedTools=Edit,Write,NotebookEdit" in env["args"]
    assert "acceptEdits" not in env["args"]
    prompt = (tmp_path / "reviewer-prompt.txt").read_text()
    assert "read-only checkout of the combined result" in prompt and "out-t1.txt" in prompt
    assert "done t1" in prompt  # the claims, without the full text
    assert git(repo, "status", "--porcelain") == ""  # skill dir never shows up in git


def test_read_only_flags():
    cfg = Config(claude_args=[], codex_args=[])
    claude = ClaudeBackend(cfg).command("p", CLAUDE, read_only=True)
    assert claude[-4:] == ["--permission-mode", "default", "--disallowedTools=Edit,Write,NotebookEdit",
                           "--allowedTools=Bash(git diff:*),Bash(git log:*),Bash(git show:*),"
                           "Bash(git status:*)"]
    assert "--allowedTools=Bash(git diff:*)" not in " ".join(ClaudeBackend(cfg).command("p", CLAUDE))
    codex = CodexBackend(cfg).command("p", CODEX, read_only=True)
    assert codex[-4:] == ["--sandbox", "read-only", "--skip-git-repo-check", "p"]


@pytest.mark.parametrize("observer", ["off", "on", "failure", "exploration"])
async def test_merge_conflict_is_retried_from_the_integration_tip(cfg, store, repo, monkeypatch, observer):
    if observer in ("on", "failure"):
        cfg.topology_advice = TopologyPolicy()
    if observer == "exploration":
        from orch.exploration import Config as ExplorationConfig
        from orch.exploration_shadow import Selection

        cfg.router = "shadow"
        cfg.exploration_shadow = Selection(
            ExplorationConfig(enabled=True, epsilon=.1, seed=7, allow_profiles=("claude:fixture",)), {})
    if observer == "failure":
        def broken(*args, **kwargs):
            raise ValueError("malformed advisory input")
        monkeypatch.setattr("orch.topology_advisor.shadow_advice", broken)
    monkeypatch.setenv("FAKE_PLAN", plan(("t1", {}), ("t2", {})))
    monkeypatch.setenv("FAKE_WRITE", "shared.txt={key}")
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    assert sup.phase == "done"
    rows = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    statuses = sorted((a["task_key"], a["attempt_no"], a["merge_status"], a["retry_reason"])
                      for a in rows)
    conflicted = [s for s in statuses if s[2] == "conflict"]
    assert len(conflicted) == 1 and conflicted[0][3] == "merge_conflict"
    key = conflicted[0][0]
    assert (key, 2, "merged", None) in statuses
    accepted = {t["key"]: t["accepted_attempt_id"] for t in store.tasks(run_id)}
    assert accepted[key] == [a["id"] for a in rows if a["task_key"] == key][-1]
    out = git(repo, "show", f"orch/run-{run_id}/integration:shared.txt")
    assert out == key  # the retry, written on top of the other task's merged change
    config = json.loads(store.run(run_id)["config_json"])
    assert ("topology_advice" in config) == (observer == "on")
    if observer == "exploration":
        from orch.exploration_shadow import checked_advice

        advice = [checked_advice(store.routing_decision(a["routing_decision_id"])) for a in rows]
        assert all(a["proposal"]["selection_mode"] == "abstention" for a in advice)
        assert [a["attempt_no"] for a in advice] == [a["attempt_no"] for a in rows]
    assert sum(a["role"] == "planner" for a in store.attempts(run_id)) == 1
    assert sum(a["role"] == "reviewer" for a in store.attempts(run_id)) == 1


async def test_retry_starts_from_a_clean_worktree(cfg, store, repo, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", plan(("t1", {})))
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t1")
    monkeypatch.setenv("FAKE_JUNK", "junk.txt")
    monkeypatch.setenv("FAKE_WRITE", "good.txt=1")
    run_id = await Supervisor(cfg, store).run("x")
    files = git(repo, "ls-tree", "--name-only", f"orch/run-{run_id}/integration").split()
    assert "good.txt" in files and "junk.txt" not in files


async def test_tasks_sharing_a_file_never_run_together(cfg, store, repo, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", plan(("t1", {"files": ["src/x.py", "README.md"]}),
                                         ("t2", {"files": ["./src/x.py"]}),
                                         ("t3", {"files": ["README.md"]})))
    monkeypatch.setenv("FAKE_SLOW", "t1,t2,t3")
    run_id = await Supervisor(cfg, store).run("x")
    a = {r["task_key"]: r for r in store.attempts(run_id) if r["role"] == "worker"}
    first, second = sorted((a["t1"], a["t2"]), key=lambda r: r["started_at"])
    assert second["started_at"] >= first["finished_at"]
    # README.md is on the ignore list, so t3 ran alongside t1
    assert a["t3"]["started_at"] < a["t1"]["finished_at"]


def test_shared_files_ignore_list():
    assert shared_files(["a.py", "README.md", "pkg/__init__.py"],
                        ["./a.py", "README.md", "pkg/__init__.py", "b.py"]) == {"a.py"}
    assert shared_files(["uv.lock"], ["uv.lock"]) == set()


def test_split_result_and_handoff():
    text, res = split_result('did it\n```json\nRESULT: {"summary": "s", "open_issues": "x"}\n```')
    assert text == "did it" and res == {"summary": "s", "interface": "", "open_issues": ["x"]}
    assert split_result("no block") == ("no block", None)
    assert split_result("RESULT: nope")[1] is None
    assert handoff_text(res, "", ["a.py"]) == "summary: s\nopen issues: x\nfiles changed: a.py"
    assert handoff_text(None, "long output", None) == "summary: long output"


def test_shared_mode_prompt_keeps_the_file_rule():
    t = PlannedTask(key="t1", title="x", prompt="do x")
    shared = worker_prompt("g", t, "agent-1", {"t0": "summary: s"}, None)
    assert "Do not edit files that belong to other tasks" in shared
    assert "already in the working directory" in shared and "RESULT:" in shared
    isolated = worker_prompt("g", t, "agent-1", {"t0": "summary: s"}, None, base="abc")
    assert "Do not edit files" not in isolated and "git log -p abc..HEAD" in isolated


async def test_non_git_directory_stays_shared(cfg, store):
    run_id = await Supervisor(cfg, store).run("build it")
    run = store.run(run_id)
    assert (run["workspace"], run["result_branch"]) == ("shared", None)


async def test_uncommitted_changes_are_warned_about(cfg, store, repo):
    (repo / "README.md").write_text("edited\n")
    sup = Supervisor(cfg, store)
    await sup.run("x")
    assert any("uncommitted changes" in line for line in sup.logs)


async def test_keep_worktrees(cfg, store, repo, monkeypatch):
    monkeypatch.setenv("FAKE_WRITE", "out-{key}.txt={key}")  # attempts with no edits fail
    cfg.keep_worktrees = True
    run_id = await Supervisor(cfg, store).run("x")
    kept = {p.name for p in (repo / ".orch" / "worktrees" / str(run_id)).iterdir()}
    assert {"integration", "t1-1", "t2-1", "t3-1"} <= kept
    assert git(repo, "status", "--porcelain") == ""


def test_worktree_mode_outside_git_is_an_error(cfg):
    cfg.workspace = "worktree"
    with pytest.raises(ValueError, match="git repository"):
        Supervisor.workspace_mode(cfg)


def test_cli_apply(cfg, repo, tmp_path, monkeypatch, capsys):
    from rich.console import Console

    import orch.cli
    from orch.cli import main

    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    monkeypatch.setenv("FAKE_WRITE", "out-{key}.txt={key}")
    for var in ("GIT_AUTHOR", "GIT_COMMITTER"):  # `orch apply` merges as the user
        monkeypatch.setenv(f"{var}_NAME", "t")
        monkeypatch.setenv(f"{var}_EMAIL", "t@t")
    db = str(tmp_path / "a.db")
    base = ["--db", db, "run", "x", "--no-tui", "-C", str(repo), "-n", "2"]
    assert main(base + ["--apply"]) == 2  # no checks, no --force
    assert main(base + ["--apply", "--check", "false"]) == 1  # final check fails: not applied
    assert not (repo / "out-t1.txt").exists()
    assert main(["--db", db, "show", "1"]) == 0
    assert "Result branch: orch/run-1/integration" in capsys.readouterr().out
    assert main(base + ["--apply", "--check", "test -f out-t1.txt"]) == 0
    assert (repo / "out-t3.txt").read_text() == "t3"
    assert main(["--db", db, "apply", "1"]) == 1  # failed its checks
    assert main(["--db", db, "apply", "1", "--force"]) == 0  # already merged: a no-op merge
    plain = tmp_path / "plain"
    plain.mkdir()
    assert main(["--db", db, "run", "x", "--no-tui", "-C", str(plain), "--workspace",
                 "worktree"]) == 2


async def test_bench_grades_the_result_branch(cfg, store, tmp_path, monkeypatch):
    from orch.bench import Bench, load_suite, parse_config

    commit = make_repo(tmp_path / "origin")
    d = tmp_path / "s"
    d.mkdir()
    (d / "c.toml").write_text(f'id = "c"\nrepo = "../origin"\ncommit = "{commit}"\n'
                              'prompt = "p"\nchecks = ["test -f hello.txt"]\n')
    monkeypatch.setenv("FAKE_WRITE", "hello.txt=hi")
    (case,) = load_suite(d)
    bench = Bench(store, cfg, CLAUDE, log=lambda _: None)
    bid = store.create_bench(suite="s", repeats=1)
    await bench.run_one(bid, "s", case, parse_config("fanout:claude*2"), 1)
    (row,) = store.bench_results(bid)
    assert row["passed"] == 1 and store.run(row["run_id"])["workspace"] == "worktree"


@pytest.mark.parametrize("tags, permissions, accepted", [
    ('{"type": "code", "difficulty": "easy"}', "edit", False),
    ('{"type": "research", "difficulty": "easy"}', "edit", True),  # answers, edits nothing
    ('{"type": "code", "difficulty": "easy"}', "commands", True),
])
async def test_ok_attempt_with_no_changes_fails_in_edit_mode(cfg, store, repo, tmp_path,
                                                            monkeypatch, tags, permissions,
                                                            accepted):
    """bench #2: Codex reported ok but, "blocked" from reading files, edited nothing."""
    monkeypatch.setenv("FAKE_TAGS", tags)
    cfg.topology, cfg.permissions = "solo", permissions
    sup = Supervisor(cfg, store)
    run_id = await sup.run("change something")
    (task,) = store.tasks(run_id)
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    if accepted:
        assert task["status"] == "done" and [a["status"] for a in workers] == ["ok"]
        return
    assert task["status"] == "failed" and task["accepted_attempt_id"] is None
    assert len(workers) == cfg.attempts_limit()
    assert {(a["status"], a["retry_reason"]) for a in workers} == {("no_changes", "no_changes")}
    # the retry is told why (the fake records the last prompt it got)
    assert "changed no files" in (tmp_path / "prompt-t1.txt").read_text()
