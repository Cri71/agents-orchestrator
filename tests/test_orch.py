import json
from pathlib import Path

import pytest

from orch.agents import ClaudeBackend, CodexBackend, run_agent
from orch.config import Config
from orch.planner import parse_plan
from orch.store import Store
from orch.supervisor import Supervisor

FAKES = Path(__file__).parent / "fakes"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STATE_DIR", str(tmp_path))
    return Config(agents=3, cwd=tmp_path, claude_bin=str(FAKES / "fake_claude"),
                  codex_bin=str(FAKES / "fake_codex"), claude_args=[], codex_args=[],
                  task_timeout=10, stall_timeout=5, db_path=tmp_path / "t.db")


@pytest.fixture
def store(cfg):
    s = Store(cfg.db_path)
    yield s
    s.close()


def test_parse_plan_fenced_and_deps():
    text = 'Sure:\n```json\n{"tasks":[{"id":"a","prompt":"x","depends_on":["zz"]},' \
           '{"id":"b","prompt":"y","depends_on":["a"],"agent":"codex"}]}\n```'
    tasks = parse_plan(text, 10)
    assert [t.key for t in tasks] == ["a", "b"]
    assert tasks[0].depends_on == []  # unknown dependency dropped
    assert tasks[1].agent == "codex"


def test_parse_plan_rejects_cycles():
    text = json.dumps({"tasks": [{"id": "a", "prompt": "x", "depends_on": ["b"]},
                                 {"id": "b", "prompt": "y", "depends_on": ["a"]}]})
    with pytest.raises(ValueError, match="cycle"):
        parse_plan(text, 10)


async def test_claude_adapter_metrics(cfg):
    res = await run_agent(ClaudeBackend(cfg), "Your task (t9: x)", cfg.cwd, 10, 5)
    assert res.ok and res.text == "done t9"
    assert (res.input_tokens, res.output_tokens, res.cache_read_tokens) == (100, 50, 10)
    assert res.cost_usd == 0.01 and res.session_id == "sess-1"


async def test_codex_adapter_metrics(cfg):
    res = await run_agent(CodexBackend(cfg), "Your task (t4: x)", cfg.cwd, 10, 5)
    assert res.ok and res.text == "codex did t4"
    assert (res.input_tokens, res.cache_read_tokens, res.output_tokens) == (200, 20, 30)


async def test_missing_binary(cfg):
    cfg.claude_bin = "/nonexistent/claude"
    res = await run_agent(ClaudeBackend(cfg), "x", cfg.cwd, 10, 5)
    assert res.status == "failed" and "could not start" in res.error


async def test_stall_is_detected(cfg, monkeypatch):
    monkeypatch.setenv("FAKE_HANG", "t1")
    res = await run_agent(ClaudeBackend(cfg), "Your task (t1: x)", cfg.cwd, 10, 0.5)
    assert res.status == "stalled"


async def test_full_run_records_metrics(cfg, store):
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    assert sup.phase == "done"
    assert sup.final_output == "FINAL: all good"
    assert {t["key"]: t["status"] for t in store.tasks(run_id)} == \
        {"t1": "done", "t2": "done", "t3": "done"}
    roles = [a["role"] for a in store.attempts(run_id)]
    assert roles[0] == "planner" and roles[-1] == "reviewer" and roles.count("worker") == 3
    stats = {r["role"]: r for r in store.backend_stats(run_id)}
    assert stats["worker"]["in_tok"] == 3 * 115 and stats["worker"]["out_tok"] == 150
    # t3 depends on t1 and t2, so it starts after both finish
    t = {r["key"]: r for r in store.tasks(run_id)}
    assert t["t3"]["started_at"] >= max(t["t1"]["finished_at"], t["t2"]["finished_at"])


async def test_failed_task_is_reassigned(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t2")
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    assert sup.phase == "done"
    t2 = [a for a in store.attempts(run_id) if a["task_key"] == "t2"]
    assert [a["status"] for a in t2] == ["failed", "ok"]
    assert t2[0]["agent"] != t2[1]["agent"]  # moved to a different agent slot


async def test_mixed_backends_switch_on_retry(cfg, store, monkeypatch):
    cfg.backends = ["claude", "codex"]
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t1")
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    t1 = [a["backend"] for a in store.attempts(run_id) if a["task_key"] == "t1"]
    assert t1 == ["claude", "codex"]


async def test_permanent_failure_skips_dependents(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL_ALWAYS", "t1")
    cfg.max_attempts = 2
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    status = {t["key"]: t["status"] for t in store.tasks(run_id)}
    assert status == {"t1": "failed", "t2": "done", "t3": "skipped"}
    assert sup.phase == "partial"


async def test_bad_plan_falls_back_to_single_task(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", "not json at all")
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    assert [t["key"] for t in store.tasks(run_id)] == ["t1"]
    assert sup.phase == "done"


async def test_respects_agent_limit(cfg, store, monkeypatch):
    cfg.agents = 1
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert {a["agent"] for a in workers} == {"agent-1"}
    for prev, nxt in zip(workers, workers[1:]):
        assert nxt["started_at"] >= prev["finished_at"]


async def test_tui_runs_prompt(cfg, store):
    from textual.widgets import DataTable

    from orch.tui import OrchApp

    app = OrchApp(cfg, store)
    async with app.run_test() as pilot:
        await pilot.click("#prompt")
        await pilot.press(*"build it", "enter")
        for _ in range(100):
            await pilot.pause(0.05)
            if app.sup and app.sup.finished:
                break
        app.refresh_tables()
        assert app.sup.phase == "done"
        assert app.query_one("#tasks", DataTable).row_count == 3


def test_cli_no_tui_and_stats(cfg, tmp_path, monkeypatch, capsys):
    from orch.cli import main

    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    monkeypatch.setenv("ORCH_CLAUDE_ARGS", "")
    db = str(tmp_path / "cli.db")
    assert main(["--db", db, "run", "build it", "--no-tui", "-n", "2", "-C", str(tmp_path)]) == 0
    assert main(["--db", db, "stats", "--run", "1"]) == 0
    assert main(["--db", db, "show", "1"]) == 0
    assert main(["--db", db, "runs"]) == 0
    out = capsys.readouterr().out
    assert "FINAL: all good" in out and "agent-1" in out and "planner" in out


async def test_retry_waits_for_untried_slot(cfg, store, monkeypatch):
    # agent-2 is busy with slow t2 when t1 fails on agent-1; the retry must
    # wait for agent-2 rather than go straight back to agent-1.
    cfg.agents = 2
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t1")
    monkeypatch.setenv("FAKE_SLOW", "t2")
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    t1 = [a["agent"] for a in store.attempts(run_id) if a["task_key"] == "t1"]
    assert t1 == ["agent-1", "agent-2"]


def test_config_rejects_zero_limits():
    with pytest.raises(ValueError):
        Config(max_tasks=0)
    with pytest.raises(ValueError):
        Config(max_attempts=0)


def test_permission_flags_default_to_edit_only():
    cfg = Config()
    assert ClaudeBackend(cfg).command("p")[-2:] == ["--permission-mode", "acceptEdits"]
    assert not any("allowedTools" in a for a in ClaudeBackend(cfg).command("p"))
    codex = CodexBackend(cfg).command("p")
    assert "--full-auto" in codex and not any("network_access" in a for a in codex)
    assert not any("dangerously" in a for a in ClaudeBackend(cfg).command("p") + codex)


def test_permission_flags_commands_mode():
    cfg = Config(permissions="commands", claude_args=[], codex_args=[])
    assert "--allowedTools=Bash" in ClaudeBackend(cfg).command("p")
    codex = CodexBackend(cfg).command("p")
    assert "sandbox_workspace_write.network_access=true" in codex and codex[-1] == "p"
    narrowed = Config(permissions="commands", allowed_tools=["Bash(npm test:*)", "Bash(node:*)"])
    assert "--allowedTools=Bash(npm test:*),Bash(node:*)" in ClaudeBackend(narrowed).command("p")
    with pytest.raises(ValueError):
        Config(permissions="everything")


async def test_denied_tools_are_recorded_and_explained(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_DENY", "1")
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    assert all(a["permission_denials"] == 1 for a in store.attempts(run_id))
    assert any("--permissions commands" in line for line in sup.logs)


def test_worker_prompt_says_whether_commands_are_allowed():
    from orch.planner import PlannedTask, worker_prompt

    t = PlannedTask(key="t1", title="x", prompt="do x")
    assert "cannot run shell commands" in worker_prompt("g", t, "agent-1", {}, None)
    assert "test and check your own work" in worker_prompt("g", t, "agent-1", {}, None,
                                                          can_run_commands=True)


def test_old_database_is_migrated(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE attempts (id INTEGER PRIMARY KEY, run_id INTEGER, task_id INTEGER,"
                 " role TEXT, agent TEXT, backend TEXT, status TEXT, started_at REAL)")
    conn.commit()
    conn.close()
    s = Store(db)
    cols = {r["name"] for r in s.conn.execute("PRAGMA table_info(attempts)")}
    assert "permission_denials" in cols
    s.close()
