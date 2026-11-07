"""Bytecode filtering concerns orch-created commits, not diff-size exclusions."""

import py_compile

from orch.gitutil import git
from orch.workspace import Workspace
from test_bench import make_repo

ID = ("-c", "user.name=t", "-c", "user.email=t@t")


def test_new_bytecode_does_not_conflict_between_concurrent_attempts(tmp_path):
    repo = tmp_path / "repo"
    make_repo(repo)  # deliberately no .gitignore
    (repo / "tracked.pyc").write_bytes(b"old tracked bytecode")
    git(repo, "add", "tracked.pyc")
    git(repo, *ID, "commit", "-qm", "tracked fixture")
    base = git(repo, "rev-parse", "HEAD").strip()
    # User edits outside the attempt worktrees must survive untouched, including staged ones.
    (repo / "user.py").write_text("user = True\n")
    git(repo, "add", "user.py")
    user_status = git(repo, "status", "--porcelain")
    ws = Workspace(repo, 1, base)
    ws.setup()
    try:
        first, second = ws.new_attempt("a", 1), ws.new_attempt("b", 1)
        for wt, key in ((first, "a"), (second, "b")):
            # Both workers generate differing binary files at the same path.
            (wt / "module.py").write_text(f"value = {key!r}\n")
            cache = wt / "__pycache__" / "module.pyc"
            cache.parent.mkdir()
            py_compile.compile(str(wt / "module.py"), cfile=str(cache), doraise=True)
            (wt / "module.py").unlink()  # only generated artifacts share a path
            (wt / f"{key}.py").write_text(f"value = {key!r}\n")
            (wt / f"test_{key}.py").write_text(f"from {key} import value\n")
            (wt / "legacy.pyo").write_bytes(key.encode())
            if key == "a":
                (wt / "tracked.pyc").write_bytes(b"updated tracked bytecode")
                (wt / "uv.lock").write_text("legitimate lock change\n")
                git(wt, "add", "-A")  # even explicitly staged bytecode is excluded
            ws.attempt_size(wt)  # the measurement path also stages generated files
            files = ws.commit(wt, f"orch: {key}")
            assert f"{key}.py" in files and f"test_{key}.py" in files
            assert "legacy.pyo" not in files and "__pycache__/module.pyc" not in files
            assert cache.exists() and (wt / "legacy.pyo").exists()
            if key == "a":
                assert "tracked.pyc" in files and "uv.lock" in files
            assert ws.merge(key, f"merge {key}").status == "merged"
        paths = git(ws.integration, "ls-files").splitlines()
        assert {"a.py", "test_a.py", "b.py", "test_b.py", "uv.lock", "tracked.pyc"} <= set(paths)
        assert "__pycache__/module.pyc" not in paths and "legacy.pyo" not in paths
        assert (ws.integration / "tracked.pyc").read_bytes() == b"updated tracked bytecode"
        assert git(repo, "status", "--porcelain") == user_status
        assert (repo / "user.py").read_text() == "user = True\n"
    finally:
        ws.cleanup()


def test_agent_created_commits_are_preserved(tmp_path):
    repo = tmp_path / "repo"
    base = make_repo(repo)
    ws = Workspace(repo, 1, base)
    ws.setup()
    try:
        wt = ws.new_attempt("a", 1)
        (wt / "agent.pyc").write_bytes(b"agent committed bytecode")
        git(wt, "add", "agent.pyc")
        git(wt, *ID, "commit", "-qm", "agent commit")
        agent_commit = git(wt, "rev-parse", "HEAD").strip()
        (wt / "source.py").write_text("value = 1\n")
        assert ws.commit(wt, "orch edits") == ["source.py"]
        assert git(wt, "rev-parse", "HEAD^").strip() == agent_commit
        assert ws.merge("a", "merge agent work").status == "merged"
        assert (ws.integration / "agent.pyc").read_bytes() == b"agent committed bytecode"
    finally:
        ws.cleanup()


async def test_fanout_bytecode_filter_with_temporary_database(cfg, store, tmp_path, monkeypatch):
    import json

    from orch.supervisor import Supervisor

    repo = tmp_path / "repo"
    make_repo(repo)
    cfg.cwd = repo
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [
        {"id": key, "title": key, "prompt": key} for key in ("a", "b")]}))
    monkeypatch.setenv("FAKE_WRITE", "source-{key}.py=value = 1\n;test_{key}.py=assert True\n;"
                       "__pycache__/common.pyc={key}")
    run_id = await Supervisor(cfg, store).run("x")
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert len(workers) == 2
    assert all(a["status"] == "ok" and a["merge_status"] == "merged" for a in workers)
    paths = set(git(repo, "ls-tree", "-r", "--name-only", f"orch/run-{run_id}/integration").splitlines())
    assert {"source-a.py", "source-b.py", "test_a.py", "test_b.py"} <= paths
    assert "__pycache__/common.pyc" not in paths
