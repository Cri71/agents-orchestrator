"""Phase 1: planner tags, split scores, retries and readiness, checks, prices, run metrics,
prompt files."""

import json
import re
import sqlite3

import pytest

from conftest import CODEX
from orch.metrics import compute_run_metrics
from orch.planner import parse_plan, split_review
from orch.prices import estimate_cost
from orch.prompt_files import PROMPTS_DIR, body
from orch.store import Store
from orch.supervisor import Supervisor

PLAN = json.dumps({"tasks": [
    {"id": "t1", "title": "a", "prompt": "do a", "type": "code", "difficulty": "easy",
     "files": ["a.py"], "interface": "adds a()"},
    {"id": "t2", "title": "b", "prompt": "do b", "type": "weird", "difficulty": "huge"},
    {"id": "t3", "title": "c", "prompt": "do c", "depends_on": ["t1", "t2"], "type": "test"},
    {"id": "t4", "title": "d", "prompt": "do d", "depends_on": ["t3"]},
]})


def test_plan_tags_files_interface_and_depth():
    t = {x.key: x for x in parse_plan(PLAN, 10)}
    assert (t["t1"].type, t["t1"].difficulty, t["t1"].files, t["t1"].interface) == \
        ("code", "easy", ["a.py"], "adds a()")
    assert (t["t2"].type, t["t2"].difficulty) == ("other", None)
    assert t["t4"].type is None
    assert [t[k].depth for k in ("t1", "t2", "t3", "t4")] == [1, 1, 2, 3]


def test_split_review_rework_flag():
    answer, scores, rework = split_review(
        'ok\nSCORES: {"t1": 0.9, "t2": {"score": 0.4, "rework": true}, "t3": {"rework": true}}')
    assert answer == "ok" and scores == {"t1": 0.9, "t2": 0.4} and rework == {"t2", "t3"}


async def test_tasks_and_attempts_record_the_new_columns(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", PLAN)
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t2")
    monkeypatch.setenv("FAKE_REVIEW", 'done\nSCORES: {"t1": 1, "t2": {"score": 0.3, "rework": true}}')
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    tasks = {t["key"]: t for t in store.tasks(run_id)}
    assert json.loads(tasks["t1"]["files"]) == ["a.py"] and tasks["t1"]["interface"] == "adds a()"
    assert tasks["t4"]["depth"] == 3 and tasks["t1"]["type"] == "code"
    t2 = [a for a in store.attempts(run_id) if a["task_key"] == "t2"]
    assert [(a["attempt_no"], a["status"], a["retry_reason"]) for a in t2] == \
        [(1, "failed", "failed"), (2, "ok", None)]
    assert all(a["ready_at"] and a["ready_at"] <= a["started_at"] for a in t2)
    assert t2[1]["ready_at"] >= t2[0]["finished_at"]  # a retry is ready when the try failed
    t3 = [a for a in store.attempts(run_id) if a["task_key"] == "t3"][0]
    assert t3["ready_at"] >= max(tasks["t1"]["finished_at"], tasks["t2"]["finished_at"])
    assert (t2[1]["rework"], t2[1]["rework_source"], t2[1]["reviewer_score"]) == (1, "reviewer", 0.3)
    assert all(a["cost_source"] == "reported" for a in store.attempts(run_id))


async def test_checks_after_attempts_and_at_the_end(cfg, store, tmp_path):
    cfg.checks = ["test -f ok.txt || touch ok.txt", "exit 1"]
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    checks = store.checks(run_id)
    per_attempt = [c for c in checks if c["attempt_id"]]
    final = [c for c in checks if c["attempt_id"] is None]
    assert len(per_attempt) == 3 * 2 and len(final) == 2
    assert [c["passed"] for c in final] == [1, 0]
    assert sup.phase == "done"  # record only: a failed check does not fail anything
    assert any(c["concurrent_attempts"] > 0 for c in per_attempt)  # t1 and t2 ran together
    prompt = (tmp_path / "reviewer-prompt.txt").read_text()
    assert "`exit 1`: FAILED" in prompt
    assert store.run_metrics(run_id)["final_check_passed"] == 0


def test_estimate_cost():
    prices = {"m": {"input": 1.0, "output": 10.0, "cache_read": 0.1, "cache_write": 2.0}}
    # Codex counts cached tokens inside input_tokens
    assert estimate_cost("codex", "m", 1_000_000, 100_000, 400_000, 0, prices) == \
        pytest.approx(0.6 + 1.0 + 0.04)
    assert estimate_cost("claude", "m", 1_000_000, 0, 0, 1_000_000, prices) == pytest.approx(3.0)
    # ... and cache writes too
    assert estimate_cost("codex", "m", 1_000_000, 0, 400_000, 100_000, prices) == \
        pytest.approx(0.5 + 0.04 + 0.2)
    assert estimate_cost("codex", "nope", 1, 1, 0, 0, prices) is None
    assert estimate_cost("codex", None, 1, 1, 0, 0, prices) is None


async def test_codex_default_model_is_read_from_its_rollout_log(cfg, store, tmp_path):
    """`codex exec --json` doesn't name the model; the session's rollout log does, so the
    CLI-default model gets a label and a priced cost."""
    from orch import prices

    day = tmp_path / "codex-home" / "sessions" / "2026" / "11" / "02"
    day.mkdir(parents=True)
    (day / "rollout-2026-11-02T10-00-00-th-1.jsonl").write_text(
        '{"type":"session_meta","payload":{"id":"th-1","model_provider":"openai"}}\n'
        '{"type":"turn_context","payload":{"cwd":"/x","model":"gpt-6.1-sol"}}\n')
    prices.load_prices.cache_clear()
    cfg.profiles = [CODEX]
    run_id = await Supervisor(cfg, store).run("x")
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert workers and all(a["model"] is None and a["model_resolved"] == "gpt-6.1-sol"
                           for a in workers)
    # fake codex: 200 input of which 20 cached, 30 output; shipped price 2 / 0.10 / 10
    assert all(a["cost_source"] == "estimated" and a["cost_usd"] ==
               pytest.approx((180 * 2 + 20 * 0.10 + 30 * 10) / 1e6) for a in workers)


async def test_codex_cost_is_estimated_or_unknown(cfg, store, tmp_path, monkeypatch):
    from orch import prices
    from orch.profiles import AgentProfile

    user = tmp_path / "prices.toml"
    user.write_text('["gpt-test"]\ninput = 2.0\noutput = 8.0\ncache_read = 0.5\n')
    monkeypatch.setenv("ORCH_PRICES", str(user))
    prices.load_prices.cache_clear()
    cfg.profiles = [AgentProfile("codex", "gpt-test"), CODEX]
    cfg.agents = 2
    try:
        run_id = await Supervisor(cfg, store).run("x")
    finally:
        prices.load_prices.cache_clear()
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    known = [a for a in workers if a["model"] == "gpt-test"]
    unknown = [a for a in workers if a["model"] is None]
    assert known and unknown
    # fake codex: 200 input of which 20 cached, 30 output
    assert all(a["cost_source"] == "estimated" and a["cost_usd"] ==
               pytest.approx((180 * 2 + 30 * 8 + 20 * 0.5) / 1e6) for a in known)
    assert all(a["cost_source"] is None and a["cost_usd"] is None for a in unknown)
    m = store.run_metrics(run_id)
    assert m["cost_estimated"] == 1
    outcomes = store.conn.execute("SELECT * FROM task_outcomes WHERE run_id = ?", (run_id,)).fetchall()
    assert sum(o["cost_unknown_attempts"] for o in outcomes) == len(unknown)


async def test_run_metrics(cfg, store, monkeypatch):
    monkeypatch.setenv("FAKE_PLAN", PLAN)
    monkeypatch.setenv("FAKE_SLOW", "t1")
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t2")
    monkeypatch.setenv("FAKE_REVIEW", 'done\nSCORES: {"t1": 1, "t2": 0.5, "t3": 1}')
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    m = store.run_metrics(run_id)
    tasks = {t["key"]: t for t in store.tasks(run_id)}
    assert json.loads(m["critical_chain"]) == ["t1", "t3", "t4"]  # t1 is slow, so it finished last
    assert {k for k, t in tasks.items() if t["on_critical_path"]} == {"t1", "t3", "t4"}
    assert m["bottleneck_task_id"] == tasks["t1"]["id"]
    assert (m["tasks"], m["tasks_done"], m["retries"], m["slots"]) == (4, 4, 1, 3)
    assert m["critical_path_ms"] <= m["makespan_ms"] <= m["wall_ms"]
    assert m["schedule_overhead_ms"] == m["makespan_ms"] - m["critical_path_ms"]
    assert 0 < m["utilization"] <= 1 and m["parallelism"] == pytest.approx(3 * m["utilization"])
    assert m["max_parallelism"] > 1
    assert m["retry_ms"] > 0 and m["plan_ms"] > 0 and m["review_ms"] > 0
    assert m["avg_quality"] == pytest.approx((1 + 0.5 + 1) / 3) and m["unscored"] == 1
    assert m["final_check_passed"] is None
    assert compute_run_metrics(store, run_id, 3)["critical_chain"] == m["critical_chain"]


def test_old_scores_are_split_by_source(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE attempts (id INTEGER PRIMARY KEY, run_id INTEGER, task_id INTEGER,"
                 " role TEXT, agent TEXT, backend TEXT, status TEXT, started_at REAL,"
                 " score REAL, score_source TEXT)")
    conn.executemany("INSERT INTO attempts VALUES (?, 1, 1, 'worker', 'a', 'claude', 'ok', 0, ?, ?)",
                     [(1, 0.7, "reviewer"), (2, 0.2, "human"), (3, None, None)])
    conn.commit()
    conn.close()
    s = Store(db)
    rows = {r["id"]: (r["reviewer_score"], r["human_score"])
            for r in s.conn.execute("SELECT * FROM attempts")}
    assert rows == {1: (0.7, None), 2: (None, 0.2), 3: (None, None)}
    s.conn.execute("UPDATE attempts SET reviewer_score = 0.9 WHERE id = 2")
    s.conn.commit()
    s.close()
    s = Store(db)  # a second start does not re-run the split
    assert s.conn.execute("SELECT reviewer_score FROM attempts WHERE id = 2").fetchone()[0] == 0.9
    s.close()


def test_cli_rate_keeps_reviewer_score_and_rework(cfg, tmp_path, monkeypatch, capsys):
    from rich.console import Console

    import orch.cli
    from orch.cli import main

    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", cfg.claude_bin)
    monkeypatch.setenv("FAKE_REVIEW", 'done\nSCORES: {"t1": 0.8, "t2": 0.8, "t3": 0.8}')
    db = str(tmp_path / "c.db")
    assert main(["--db", db, "run", "x", "--no-tui", "-C", str(tmp_path), "-n", "2",
                 "--check", "true"]) == 0
    s = Store(db)
    first = [a for a in s.attempts(1) if a["role"] == "worker"][0]["id"]
    s.close()
    assert main(["--db", db, "rate", str(first), "0.3", "--note", "missed a case"]) == 0
    assert main(["--db", db, "rework", str(first), "--note", "redo"]) == 0
    assert main(["--db", db, "rework", "999"]) == 1
    s = Store(db)
    a = s.conn.execute("SELECT * FROM attempts WHERE id = ?", (first,)).fetchone()
    assert (a["reviewer_score"], a["human_score"], a["human_note"]) == (0.8, 0.3, "missed a case")
    assert (a["rework"], a["rework_source"], a["rework_note"]) == (1, "human", "redo")
    s.close()
    assert main(["--db", db, "show", "1"]) == 0
    assert main(["--db", db, "stats", "--by", "type"]) == 0
    out = capsys.readouterr().out
    assert "Schedule" in out and "critical chain" in out and "Checks" in out
    assert "By task type" in out and "rework" in out


# prompt files (Part 5): small, and no rule written twice
PROMPT_LINE_BUDGET = 40


def _sentences(text: str) -> set[str]:
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"\s+", " ", text)
    return {s.strip().lower() for s in re.split(r"(?<=[.!?])\s", text)
            if len(s.split()) >= 6 and "$" not in s}


def test_prompt_files_are_small():
    for p in PROMPTS_DIR.glob("*.md"):
        lines = [ln for ln in body(p.stem).splitlines() if not ln.startswith("<!-- @")]
        assert len(lines) <= PROMPT_LINE_BUDGET, f"{p.name} has {len(lines)} lines"
        assert p.read_text().lstrip().startswith("<!--"), f"{p.name} needs a why-comment"


def test_no_sentence_in_two_prompts():
    seen: dict[str, str] = {}
    for p in sorted(PROMPTS_DIR.glob("*.md")):
        for s in _sentences(body(p.stem)):
            assert s not in seen, f"{p.name} repeats a sentence from {seen[s]}: {s!r}"
            seen[s] = p.name
