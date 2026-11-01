"""Hidden check for skills-path-config: the CLI defaults follow the resolver, with an
explicit argument winning over the environment."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import workflow_runner  # noqa: E402


def test_workflow_runner_defaults_follow_the_environment(tmp_path, monkeypatch):
    for name in ("ROOT", "SKILLS", "PROMPTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RUNS", str(tmp_path / "r"))
    monkeypatch.setenv("DATA", str(tmp_path / "d"))
    monkeypatch.setenv("CONFIGS", str(tmp_path / "c"))
    monkeypatch.setattr(sys, "argv", ["workflow_runner.py"])
    args = workflow_runner.parse_args()
    assert Path(args.runs_dir).resolve() == (tmp_path / "r").resolve()
    assert Path(args.model_config).resolve() == (tmp_path / "c" / "models.yaml").resolve()
    assert Path(args.task).resolve() == (tmp_path / "d" / "frontend" / "frontend_task_001.md").resolve()


def test_explicit_argument_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNS", str(tmp_path / "from-env"))
    monkeypatch.setattr(sys, "argv", ["workflow_runner.py", "--runs-dir", str(tmp_path / "flag")])
    assert Path(workflow_runner.parse_args().runs_dir).resolve() == (tmp_path / "flag").resolve()
