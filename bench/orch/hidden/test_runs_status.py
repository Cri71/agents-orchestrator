"""Hidden check for the orch-runs-status case. Copied into the result tree only for grading."""
from orch.cli import main
from orch.store import Store


def test_runs_status_filter(tmp_path, capsys, monkeypatch):
    from rich.console import Console

    import orch.cli
    monkeypatch.setattr(orch.cli, "console", Console(width=300))
    db = tmp_path / "x.db"
    s = Store(db)
    s.create_run("alpha goal", str(tmp_path), {})
    b = s.create_run("beta goal", str(tmp_path), {})
    s.update_run(b, status="failed")
    s.close()
    capsys.readouterr()
    assert main(["--db", str(db), "runs", "--status", "failed"]) == 0
    out = capsys.readouterr().out
    assert "beta goal" in out and "alpha goal" not in out
    assert main(["--db", str(db), "runs"]) == 0
    out = capsys.readouterr().out
    assert "beta goal" in out and "alpha goal" in out
