import json

import pytest

from orch.agents import ClaudeBackend, CodexBackend, run_agent
from orch.config import Config
from orch.planner import parse_plan
from orch.profiles import AgentProfile
from orch.store import Store
from orch.supervisor import Supervisor

from conftest import CLAUDE, CODEX


def test_parse_plan_fenced_and_deps():
    text = 'Sure:\n```json\n{"tasks":[{"id":"a","prompt":"x","depends_on":["zz"]},' \
           '{"id":"b","prompt":"y","depends_on":["a"],"agent":"codex"}]}\n```'
    tasks = parse_plan(text, 10)
    assert [t.key for t in tasks] == ["a", "b"]
    assert tasks[0].depends_on == []  # unknown dependency dropped
    assert tasks[1].agent == "codex"


def test_parse_plan_appends_clarifications_to_every_task():
    text = json.dumps({"clarifications": ["--dry-run reports the same lists", " "],
                       "tasks": [{"id": "a", "prompt": "x"}, {"id": "b", "prompt": "y"}]})
    tasks = parse_plan(text, 10)
    for t, p in zip(tasks, "xy"):
        assert t.prompt == p + "\n\nClarifications of the goal (for every task):\n" \
                               "- --dry-run reports the same lists"
    plain = parse_plan(json.dumps({"clarifications": [], "tasks": [{"prompt": "x"}]}), 10)
    assert plain[0].prompt == "x"


def test_parse_plan_rejects_cycles():
    text = json.dumps({"tasks": [{"id": "a", "prompt": "x", "depends_on": ["b"]},
                                 {"id": "b", "prompt": "y", "depends_on": ["a"]}]})
    with pytest.raises(ValueError, match="cycle"):
        parse_plan(text, 10)


async def test_claude_adapter_metrics(cfg):
    res = await run_agent(ClaudeBackend(cfg), CLAUDE, "Your task (t9: x)", cfg.cwd, 10, 5)
    assert res.ok and res.text == "done t9"
    assert (res.input_tokens, res.output_tokens, res.cache_read_tokens) == (100, 50, 10)
    assert res.cost_usd == 0.01 and res.session_id == "sess-1"


async def test_codex_adapter_metrics(cfg):
    res = await run_agent(CodexBackend(cfg), CODEX, "Your task (t4: x)", cfg.cwd, 10, 5)
    assert res.ok and res.text == "codex did t4"
    assert (res.input_tokens, res.cache_read_tokens, res.output_tokens) == (200, 20, 30)
    assert res.total_tokens == 230  # the 20 cached tokens are inside the 200


def test_codex_cache_writes_are_recorded_and_counted_once(cfg, tmp_path):
    from orch.agents import AgentResult, _ParseState
    from orch.metrics import compute_run_metrics

    res = AgentResult()
    CodexBackend(cfg).handle({"type": "turn.completed", "usage": {
        "input_tokens": 1000, "cached_input_tokens": 600, "cache_write_input_tokens": 300,
        "output_tokens": 50, "reasoning_output_tokens": 20}}, _ParseState(), res)
    assert (res.input_tokens, res.cache_read_tokens, res.cache_write_tokens) == (1000, 600, 300)
    assert res.total_tokens == 1050
    s = Store(tmp_path / "t.db")
    run = s.create_run("g", str(tmp_path), {})
    for backend, tok in (("codex", (1000, 50, 600, 300)), ("claude", (100, 50, 600, 300))):
        a = s.start_attempt(run, None, "worker", backend, backend)
        s.finish_attempt(a, status="ok", input_tokens=tok[0], output_tokens=tok[1],
                         cache_read_tokens=tok[2], cache_write_tokens=tok[3])
    stats = {r["backend"]: r for r in s.profile_stats(run)}
    assert stats["codex"]["in_tok"] == 1000 and stats["claude"]["in_tok"] == 1000
    assert compute_run_metrics(s, run, slots=1)["total_tokens"] == 2100


async def test_missing_binary(cfg):
    cfg.claude_bin = "/nonexistent/claude"
    res = await run_agent(ClaudeBackend(cfg), CLAUDE, "x", cfg.cwd, 10, 5)
    assert res.status == "failed" and "could not start" in res.error


async def test_stall_is_detected(cfg, monkeypatch):
    monkeypatch.setenv("FAKE_HANG", "t1")
    res = await run_agent(ClaudeBackend(cfg), CLAUDE, "Your task (t1: x)", cfg.cwd, 10, 0.5)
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
    stats = {r["role"]: r for r in store.profile_stats(run_id)}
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
    # agent-1 is Claude and agent-2 Codex; a retry moves to the other agent and its CLI
    cfg.profiles, cfg.agents = [CLAUDE, CODEX], 2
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
    claude = ClaudeBackend(cfg).command("p", CLAUDE)
    assert claude[claude.index("--permission-mode") + 1] == "acceptEdits"
    assert not any("allowedTools" in a for a in claude)
    codex = CodexBackend(cfg).command("p", CODEX)
    assert codex[codex.index("--sandbox") + 1] == "workspace-write"
    assert "--full-auto" not in codex  # rejected by codex-cli 0.162+
    assert not any("network_access" in a for a in codex)
    assert not any("dangerously" in a for a in claude + codex)


def _claude_settings(args: list[str]) -> dict | None:
    found = [json.loads(a.split("=", 1)[1]) for a in args if a.startswith("--settings=")]
    return found[0] if found else None


def test_edit_mode_gives_claude_codex_like_sandbox():
    """Claude's Bash runs sandboxed like Codex's workspace-write: no network, no
    unsandboxed retry, and no start at all when the sandbox is unavailable."""
    sandbox = _claude_settings(ClaudeBackend(Config()).command("p", CLAUDE))["sandbox"]
    assert sandbox["enabled"] and sandbox["autoAllowBashIfSandboxed"]
    assert sandbox["allowUnsandboxedCommands"] is False and sandbox["failIfUnavailable"] is True
    assert sandbox["network"] == {"allowedDomains": [], "strictAllowlist": True}
    assert "filesystem" not in sandbox  # writes: the working directory and temp only
    # the reviewer and grader stay read-only; commands mode keeps unsandboxed Bash
    assert _claude_settings(ClaudeBackend(Config()).command("p", CLAUDE, read_only=True)) is None
    assert _claude_settings(ClaudeBackend(Config(permissions="commands")).command("p", CLAUDE)) is None


def test_permission_flags_commands_mode():
    cfg = Config(permissions="commands", claude_args=[], codex_args=[])
    assert "--allowedTools=Bash" in ClaudeBackend(cfg).command("p", CLAUDE)
    codex = CodexBackend(cfg).command("p", CODEX)
    assert "sandbox_workspace_write.network_access=true" in codex and codex[-1] == "p"
    narrowed = Config(permissions="commands", allowed_tools=["Bash(npm test:*)", "Bash(node:*)"])
    assert "--allowedTools=Bash(npm test:*),Bash(node:*)" in ClaudeBackend(narrowed).command("p", CLAUDE)
    with pytest.raises(ValueError):
        Config(permissions="everything")


async def test_denied_tools_are_recorded_and_explained(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_DENY", "1")
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    assert all(a["permission_denials"] == 1 for a in store.attempts(run_id))
    assert any("--permissions commands" in line for line in sup.logs)


def test_worker_prompt_says_whether_commands_are_sandboxed():
    from orch.planner import PlannedTask, worker_prompt

    t = PlannedTask(key="t1", title="x", prompt="do x")
    edit = worker_prompt("g", t, "agent-1", {}, None)
    assert "test and check your own work" in edit and "no network access" in edit
    assert "cannot run shell commands" not in edit
    assert "no network access" not in worker_prompt("g", t, "agent-1", {}, None, sandboxed=False)


async def test_every_cli_gets_the_same_worker_prompt_in_edit_mode(cfg, store, monkeypatch):
    """Both CLIs run commands sandboxed in edit mode, so both are told so (bench #2: Codex
    told "cannot run shell commands" refused to start; Claude used to have no shell)."""
    from orch import supervisor

    seen = []
    real = supervisor.worker_prompt
    monkeypatch.setattr(supervisor, "worker_prompt",
                        lambda *a, **kw: seen.append(kw["sandboxed"]) or real(*a, **kw))
    cfg.profiles = [AgentProfile("codex"), AgentProfile("claude")]
    assert cfg.permissions == "edit"
    run_id = await Supervisor(cfg, store).run("x")
    assert seen and all(seen)
    assert store.run(run_id)["permission_profile"] == "edit-sandbox"


def test_old_database_is_migrated(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE attempts (id INTEGER PRIMARY KEY, run_id INTEGER, task_id INTEGER,"
                 " role TEXT, agent TEXT, backend TEXT, status TEXT, started_at REAL)")
    conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, prompt TEXT NOT NULL, status TEXT"
                 " NOT NULL, workdir TEXT, config_json TEXT, final_output TEXT,"
                 " created_at REAL NOT NULL, finished_at REAL)")
    for perms in ("edit", "commands", None):
        conn.execute("INSERT INTO runs (prompt, status, config_json, created_at) VALUES"
                     " ('g', 'done', ?, 0)", (json.dumps({"permissions": perms}),))
    conn.commit()
    conn.close()
    s = Store(db)
    cols = {r["name"] for r in s.conn.execute("PRAGMA table_info(attempts)")}
    assert "permission_denials" in cols
    # earlier edit runs gave only Codex a shell
    assert [r[0] for r in s.conn.execute("SELECT permission_profile FROM runs ORDER BY id")] \
        == ["edit-asymmetric", "commands", None]
    s.close()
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


@pytest.mark.parametrize("model, name", [
    ("claude-opus-5-5", "Opus 5.5"),
    ("claude-opus-5-5[1m]", "Opus 5.5"),
    ("claude-sonnet-4-5-20250929", "Sonnet 4.5"),
    ("claude-haiku-5", "Haiku 5"),
    ("opus", "Opus"),
    ("gpt-5-codex", "GPT-5 Codex"),
    ("gpt-5.1", "GPT-5.1"),
    (None, "default"),
])
def test_model_display_name(model, name):
    from orch.profiles import model_display_name

    assert model_display_name(model) == name


def test_parse_spec_and_labels():
    from orch.profiles import parse_spec

    (p,) = parse_spec("claude:claude-opus-5-5:low")
    assert (p.backend, p.model, p.effort) == ("claude", "claude-opus-5-5", "low")
    assert p.label() == "Claude Opus 5.5 Low"
    assert p.label("claude-sonnet-5-5") == "Claude Sonnet 5.5 Low"  # reported model wins
    assert parse_spec("codex:gpt-5-codex:high*3") == [AgentProfile("codex", "gpt-5-codex", "high")] * 3
    assert parse_spec("claude::max") == [AgentProfile("claude", None, "max")]
    assert AgentProfile("claude").label() == "Claude default"
    for bad in ("gemini", "claude:opus:turbo", "codex:x:max", "a:b:c:d", "claude*0"):
        with pytest.raises(ValueError):
            parse_spec(bad)


def test_model_and_effort_flags():
    cfg = Config(claude_args=[], codex_args=[])
    claude = ClaudeBackend(cfg).command("p", AgentProfile("claude", "opus", "low"))
    assert claude[claude.index("--model") + 1] == "opus"
    assert claude[claude.index("--effort") + 1] == "low"
    codex = CodexBackend(cfg).command("p", AgentProfile("codex", "gpt-5-codex", "high"))
    assert codex[codex.index("--model") + 1] == "gpt-5-codex"
    assert "model_reasoning_effort=high" in codex and codex[-1] == "p"
    assert "--effort" not in ClaudeBackend(cfg).command("p", CLAUDE)


def test_slots_cycle_through_profiles():
    a, b = AgentProfile("claude", "opus", "low"), AgentProfile("codex")
    assert Config(agents=3, profiles=[a, b]).slot_profiles() == [a, b, a]
    assert Config(backends=["claude", "codex"], model="m", effort="high").profiles == [
        AgentProfile("claude", "m", "high"), AgentProfile("codex", "m", "high")]


async def test_attempts_record_profile_columns(cfg, store):
    cfg.profiles = [AgentProfile("claude", "claude-opus-5-5", "low"),
                    AgentProfile("claude", "claude-sonnet-5-5", "high")]
    cfg.planner = AgentProfile("claude", "claude-haiku-5", None)
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    rows = store.attempts(run_id)
    planner = rows[0]
    assert (planner["role"], planner["model"], planner["effort"]) == ("planner", "claude-haiku-5", None)
    labels = {(r["agent"], r["label"], r["model_resolved"], r["effort"])
              for r in rows if r["role"] == "worker"}
    assert ("agent-1", "Claude Opus 5.5 Low", "claude-opus-5-5", "low") in labels
    assert ("agent-2", "Claude Sonnet 5.5 High", "claude-sonnet-5-5", "high") in labels
    assert sup.slots[2].label == "Claude Opus 5.5 Low"
    stats = store.profile_stats(run_id)
    worker_models = {r["model"] for r in stats if r["role"] == "worker"}
    assert {"claude-opus-5-5", "claude-sonnet-5-5"} <= worker_models


async def test_reviewer_scores_are_stored(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_REVIEW", 'All done.\nSCORES: {"t1": 0.8, "t2": 1, "t3": 1.7, "zz": 0.1}')
    sup = Supervisor(cfg, store)
    run_id = await sup.run("build it")
    assert sup.final_output == "All done."
    reviewer_id = [r for r in store.attempts(run_id) if r["role"] == "reviewer"][0]["id"]
    scores = {r["task_key"]: (r["reviewer_score"], r["reviewer_attempt_id"], r["human_score"])
              for r in store.attempts(run_id) if r["role"] == "worker"}
    assert scores == {"t1": (0.8, reviewer_id, None), "t2": (1.0, reviewer_id, None),
                      "t3": (1.0, reviewer_id, None)}
    assert [r["avg_score"] for r in store.profile_stats(run_id) if r["role"] == "worker"] == \
        [pytest.approx((0.8 + 1 + 1) / 3)]


def test_split_scores_ignores_bad_lines():
    from orch.planner import split_scores

    assert split_scores("answer") == ("answer", {})
    assert split_scores("answer\nSCORES: not json") == ("answer\nSCORES: not json", {})
    assert split_scores('x\n```\nSCORES: {"t1": "high", "t2": 0.5}\n```') == ("x", {"t2": 0.5})
    # the answer's own closing fence survives an unfenced SCORES line
    assert split_scores('see:\n```py\nf()\n```\nSCORES: {"t1": 1}') == ("see:\n```py\nf()\n```", {"t1": 1.0})
    # a SCORES line fenced as json loses its whole fence, opener included
    assert split_scores('done\n```json\nSCORES: {"t1": 0.5}\n```') == ("done", {"t1": 0.5})


def test_cli_agent_specs_and_rate(cfg, tmp_path, monkeypatch, capsys):
    from rich.console import Console

    import orch.cli
    from orch.cli import main

    monkeypatch.setattr(orch.cli, "console", Console(width=300))

    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    db = str(tmp_path / "cli.db")
    assert main(["--db", db, "run", "build it", "--no-tui", "-C", str(tmp_path), "--no-review",
                 "-a", "claude:claude-opus-5-5:low", "-a", "claude:claude-sonnet-5-5:high*2",
                 "--planner", "claude:claude-haiku-5"]) == 0
    s = Store(db)
    workers = [r for r in s.attempts(1) if r["role"] == "worker"]
    assert {r["agent"] for r in workers} <= {"agent-1", "agent-2", "agent-3"}
    first = workers[0]["id"]
    s.close()
    assert main(["--db", db, "rate", str(first), "0.25"]) == 0
    assert main(["--db", db, "rate", "999", "0.5"]) == 1
    assert main(["--db", db, "rate", str(first), "2"]) == 2
    assert main(["--db", db, "stats"]) == 0
    out = capsys.readouterr().out
    assert "Opus 5.5 Low" in out and "0.25" in out and "Haiku 5" in out


def test_cli_shorthand_model_applies_to_planner(cfg, tmp_path, monkeypatch):
    from orch.cli import main

    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    db = str(tmp_path / "s.db")
    assert main(["--db", db, "run", "x", "--no-tui", "-C", str(tmp_path), "-n", "1",
                 "--model", "claude-opus-5-5", "--effort", "high"]) == 0
    s = Store(db)
    rows = {r["role"]: (r["model"], r["effort"]) for r in s.attempts(1)}
    s.close()
    assert rows["planner"] == rows["worker"] == rows["reviewer"] == ("claude-opus-5-5", "high")
