"""Hidden check for orch-excluded-everywhere. Copied into the result tree only for grading.

`orch exclude`d attempts say nothing about their profile: the stats that judge profiles
must leave them out, while run metrics keep counting everything the run spent."""
import pytest

from orch.cli import main
from orch.store import Store


@pytest.fixture
def db(tmp_path):
    """One run: t1 has an excluded failed attempt (#1) and an accepted one (#2); t2 has only
    an excluded attempt (#3); t3 has one ordinary accepted attempt (#4)."""
    path = tmp_path / "x.db"
    s = Store(path)
    run = s.create_run("goal", str(tmp_path), {})

    def worker(task_id, status, ms, cost, pred_ms=None, score=None):
        a = s.start_attempt(run, task_id, "worker", "agent-1", "claude", effort="medium",
                            label="Claude Medium")
        s.finish_attempt(a, status=status, wall_ms=ms, cost_usd=cost, input_tokens=100,
                         output_tokens=10, pred_ms=pred_ms)
        if score is not None:
            s.set_reviewer_score(a, score, None)
        return a

    t1 = s.create_task(run, "t1", "one", "p", [], None, type="code", difficulty="easy")
    t2 = s.create_task(run, "t2", "two", "p", [], None, type="code", difficulty="easy")
    t3 = s.create_task(run, "t3", "three", "p", [], None, type="code", difficulty="easy")
    a1 = worker(t1, "failed", 2000, 0.5, pred_ms=1000)
    a2 = worker(t1, "ok", 60000, 1.0, pred_ms=1000, score=0.8)
    a3 = worker(t2, "failed", 2000, 0.25, pred_ms=1000)
    a4 = worker(t3, "ok", 30000, 2.0, pred_ms=1000, score=0.6)
    s.update_task(t1, status="done", attempts=2, accepted_attempt_id=a2)
    s.update_task(t2, status="failed", attempts=1)
    s.update_task(t3, status="done", attempts=1, accepted_attempt_id=a4)
    for a in (a1, a3):
        s.set_excluded(a, "usage limit")
    s.close()
    return path, run, (a1, a2, a3, a4)


def test_task_outcomes_flags_tasks_with_excluded_attempts(db):
    path, run, _ = db
    s = Store(path)
    rows = {r["task_id"]: r for r in s.conn.execute(
        "SELECT t.key, o.* FROM task_outcomes o JOIN tasks t ON t.id = o.task_id")}
    keys = {s.conn.execute("SELECT key FROM tasks WHERE id = ?", (i,)).fetchone()[0]: r
            for i, r in rows.items()}
    assert set(keys) == {"t1", "t2", "t3"}  # the view still has every task
    assert (keys["t1"]["excluded"], keys["t2"]["excluded"], keys["t3"]["excluded"]) == (1, 1, 0)


def test_outcome_stats_skip_tasks_with_excluded_attempts(db):
    s = Store(db[0])
    (row,) = s.outcome_stats()
    assert row["n"] == 1 and row["done_rate"] == 1.0 and row["avg_attempts"] == 1.0
    assert row["cost"] == pytest.approx(2.0)


def test_profile_stats_skip_excluded_attempts(db):
    s = Store(db[0])
    (row,) = [r for r in s.profile_stats() if r["role"] == "worker"]
    assert row["n"] == 2 and row["ok"] == 2
    assert row["cost"] == pytest.approx(3.0) and row["avg_ms"] == pytest.approx(45000)
    (per_run,) = [r for r in s.profile_stats(db[1]) if r["role"] == "worker"]
    assert per_run["n"] == 2


def test_prediction_rows_skip_excluded_attempts(db):
    s = Store(db[0])
    assert sorted(r["wall_ms"] for r in s.prediction_rows()) == [30000, 60000]


def test_run_metrics_still_count_everything(db):
    from orch.metrics import compute_run_metrics

    s = Store(db[0])
    m = compute_run_metrics(s, db[1], slots=1)
    assert m["total_cost"] == pytest.approx(3.75)
    assert m["retries"] == 1  # t1's excluded attempt still happened


def test_stats_and_show_say_what_was_excluded(db, capsys, monkeypatch):
    from rich.console import Console

    import orch.cli
    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    path, run, (a1, a2, a3, a4) = db
    capsys.readouterr()
    assert main(["--db", str(path), "stats"]) == 0
    out = capsys.readouterr().out
    assert "2 excluded attempt(s) not counted" in out
    assert main(["--db", str(path), "show", str(run)]) == 0
    out = capsys.readouterr().out
    assert out.count("(excluded)") == 2
    assert "failed (excluded)" in out
