"""Hidden check for skills-path-config: the test added by the real change (b42a381)."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))

from path_config import find_project_root, get_project_paths, resolve_project_path  # noqa: E402


def test_find_project_root_from_nested_directory(tmp_path):
    root = tmp_path / "repo"
    nested = root / "tools" / "subdir"
    nested.mkdir(parents=True)
    (root / "README.md").write_text("repo", encoding="utf-8")
    assert find_project_root(nested) == root


def test_project_paths_default_under_root(tmp_path, monkeypatch):
    monkeypatch.delenv("ROOT", raising=False)
    monkeypatch.delenv("DATA", raising=False)
    monkeypatch.delenv("RUNS", raising=False)
    paths = get_project_paths(tmp_path)
    assert paths.root == tmp_path.resolve()
    assert paths.data == tmp_path / "datasets"
    assert paths.runs == tmp_path / "runs"
    assert paths.benchmarks == tmp_path / "benchmarks"
    assert paths.configs == tmp_path / "configs"


def test_project_paths_allow_environment_overrides(tmp_path, monkeypatch):
    custom_root = tmp_path / "custom-root"
    custom_runs = tmp_path / "custom-runs"
    monkeypatch.setenv("ROOT", str(custom_root))
    monkeypatch.setenv("RUNS", str(custom_runs))
    paths = get_project_paths(tmp_path / "ignored")
    assert paths.root == custom_root.resolve()
    assert paths.data == custom_root.resolve() / "datasets"
    assert paths.runs == custom_runs.resolve()


def test_resolve_project_path_keeps_absolute_and_roots_relative(tmp_path):
    absolute = tmp_path / "file.txt"
    assert resolve_project_path(absolute, tmp_path) == absolute.resolve()
    assert resolve_project_path("runs/example", tmp_path) == tmp_path / "runs" / "example"
