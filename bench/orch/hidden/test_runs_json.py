"""Hidden check for the orch-runs-json case. Copied into the result tree only for grading."""
import json

from orch.cli import main
from orch.store import Store


def test_runs_json(tmp_path, capsys):
    db = tmp_path / "x.db"
    s = Store(db)
    a = s.create_run("first goal", str(tmp_path), {})
    b = s.create_run("second goal", str(tmp_path), {})
    s.update_run(b, status="done", finished_at=1e9 + 5)
    s.close()
    capsys.readouterr()
    assert main(["--db", str(db), "runs", "--json"]) == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    rows = [json.loads(ln) for ln in lines]
    assert {r["id"] for r in rows} == {a, b}
    for r in rows:
        assert {"id", "status", "cost", "created_at"} <= r.keys()
    assert {r["id"]: r["status"] for r in rows}[b] == "done"


def test_plain_runs_unchanged(tmp_path, capsys):
    db = tmp_path / "x.db"
    Store(db).close()
    assert main(["--db", str(db), "runs"]) == 0
    assert "Runs" in capsys.readouterr().out
