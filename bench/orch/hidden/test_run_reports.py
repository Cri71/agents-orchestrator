"""Hidden check for orch-run-reports. Copied into the result tree only for grading.

`orch report KIND RUN [--json]` for KIND in timeline, critical-path, cost, predictions; each
report in its own module under src/orch/reports/, registered in src/orch/reports/__init__.py
(REPORTS: kind -> module with build(store, run_id) and render(data))."""
import json
import math

import pytest

from orch.cli import main
from orch.store import Store


@pytest.fixture
def db(tmp_path):
    """Run started at t=1000: planner 0-10s, two workers in parallel, one retried, a
    reviewer, and an excluded attempt; metrics with a critical path a -> b."""
    path = tmp_path / "r.db"
    s = Store(path)
    run = s.create_run("goal", str(tmp_path), {})
    s.update_run(run, created_at=1000.0, finished_at=1100.0)
    a = s.create_task(run, "a", "A", "p", [], None)
    b = s.create_task(run, "b", "B", "p", ["a"], None)
    c = s.create_task(run, "c", "C", "p", [], None)

    def att(task, role, backend, start, end, cost, status="ok", pred_ms=None, source="reported"):
        i = s.start_attempt(run, task, role, "agent-1", backend)
        s.finish_attempt(i, status=status, wall_ms=None if end is None else int((end - start) * 1000),
                         cost_usd=cost, cost_source=None if cost is None else source,
                         pred_ms=pred_ms)
        s.update_attempt(i, started_at=1000.0 + start,
                         finished_at=None if end is None else 1000.0 + end)
        return i

    ids = {
        "plan": att(None, "planner", "claude", 0, 10, 0.5),
        "a": att(a, "worker", "claude", 10, 40, 1.0, pred_ms=15_000),
        "c1": att(c, "worker", "codex", 10, 20, 0.2, status="failed", pred_ms=20_000,
                  source="estimated"),
        "c2": att(c, "worker", "codex", 20, 60, None, pred_ms=20_000),
        "b": att(b, "worker", "claude", 40, 90, 2.0, pred_ms=100_000),
        "x": att(b, "worker", "codex", 40, 41, 0.3, status="failed"),
        "rev": att(None, "reviewer", "claude", 90, 100, 0.25),
    }
    s.set_excluded(ids["x"], "usage limit")
    s.update_task(a, status="done", accepted_attempt_id=ids["a"])
    s.update_task(b, status="done", accepted_attempt_id=ids["b"])
    s.update_task(c, status="done", accepted_attempt_id=ids["c2"])
    s.save_run_metrics(run, {"slots": 2, "wall_ms": 100_000, "makespan_ms": 80_000,
                             "critical_path_ms": 80_000, "pred_critical_path_ms": 64_000,
                             "critical_chain": json.dumps(["a", "b"]), "bottleneck_task_id": b})
    empty = s.create_run("nothing yet", str(tmp_path), {})
    s.close()
    return str(path), run, empty, ids


def report(capsys, db, kind, run, *extra):
    capsys.readouterr()
    code = main(["--db", db, "report", kind, str(run), "--json", *extra])
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1, out
    obj = json.loads(out[0])
    assert obj["ok"] is (code == 0)
    return code, obj


def test_timeline(db, capsys):
    path, run, _, ids = db
    code, obj = report(capsys, path, "timeline", run)
    assert code == 0 and obj["run_id"] == run and obj["report"] == "timeline"
    rows = obj["attempts"]
    assert [r["attempt_id"] for r in rows] == [ids[k] for k in
                                               ("plan", "a", "c1", "c2", "b", "x", "rev")]
    first, a = rows[0], rows[1]
    assert (first["task"], first["role"], first["start_s"], first["end_s"]) == (None, "planner", 0, 10)
    assert (a["task"], a["backend"], a["status"], a["start_s"], a["end_s"], a["wall_s"]) == \
        ("a", "claude", "ok", 10, 40, 30)
    assert rows[2]["status"] == "failed"
    assert obj["makespan_s"] == pytest.approx(100)


def test_critical_path(db, capsys):
    path, run, empty, _ = db
    code, obj = report(capsys, path, "critical-path", run)
    assert code == 0
    assert obj["chain"] == ["a", "b"] and obj["bottleneck"] == "b"
    assert obj["critical_path_s"] == 80 and obj["makespan_s"] == 80 and obj["predicted_s"] == 64
    assert obj["prediction_ratio"] == pytest.approx(1.25)
    assert obj["tasks"] == [{"key": "a", "wall_s": 30, "on_critical_path": True},
                            {"key": "b", "wall_s": 50, "on_critical_path": True},
                            {"key": "c", "wall_s": 40, "on_critical_path": False}]
    code, obj = report(capsys, path, "critical-path", empty)
    assert code == 1 and obj["ok"] is False


def test_cost(db, capsys):
    path, run, empty, _ = db
    code, obj = report(capsys, path, "cost", run)
    assert code == 0
    assert obj["total_usd"] == pytest.approx(4.25) and obj["unknown_attempts"] == 1
    assert obj["estimated"] is True and obj["excluded_usd"] == pytest.approx(0.3)
    assert obj["by_role"] == {"planner": {"attempts": 1, "cost_usd": 0.5},
                              "reviewer": {"attempts": 1, "cost_usd": 0.25},
                              "worker": {"attempts": 5, "cost_usd": pytest.approx(3.5)}}
    assert obj["by_backend"]["codex"] == {"attempts": 3, "cost_usd": pytest.approx(0.5)}
    assert obj["by_backend"]["claude"]["attempts"] == 4
    assert report(capsys, path, "cost", empty)[0] == 1


def test_predictions(db, capsys):
    path, run, empty, ids = db
    code, obj = report(capsys, path, "predictions", run)
    assert code == 0
    rows = obj["attempts"]
    assert [r["attempt_id"] for r in rows] == [ids["a"], ids["c2"], ids["b"]]
    a = rows[0]
    assert (a["task"], a["backend"], a["pred_s"], a["actual_s"]) == ("a", "claude", 15, 30)
    assert a["ratio"] == pytest.approx(2.0) and a["log_error"] == pytest.approx(math.log(2))
    s = obj["summary"]
    errs = [math.log(2), math.log(2), math.log(0.5)]
    assert s["n"] == 3 and s["mean_abs_log_error"] == pytest.approx(math.log(2))
    assert s["median_ratio"] == pytest.approx(2.0)
    assert s["by_backend"]["claude"] == {"n": 2, "mean_abs_log_error": pytest.approx(
        sum(abs(e) for e in (errs[0], errs[2])) / 2)}
    assert s["by_backend"]["codex"]["n"] == 1
    assert report(capsys, path, "predictions", empty)[0] == 1


def test_unknown_run_and_text_output(db, capsys):
    path, run, _, _ = db
    code, obj = report(capsys, path, "timeline", 999)
    assert code == 1 and obj["ok"] is False and obj["error"]
    for kind in ("timeline", "critical-path", "cost", "predictions"):
        capsys.readouterr()
        assert main(["--db", path, "report", kind, str(run)]) == 0
        out = capsys.readouterr().out
        assert out.splitlines()[0] == f"Run #{run} · {kind}" and len(out.splitlines()) > 1


def test_reports_are_modules_in_a_registry():
    import importlib

    from orch.reports import REPORTS
    assert set(REPORTS) == {"timeline", "critical-path", "cost", "predictions"}
    for kind, module in REPORTS.items():
        name = kind.replace("-", "_")
        assert module is importlib.import_module(f"orch.reports.{name}")
        assert callable(module.build) and callable(module.render)
