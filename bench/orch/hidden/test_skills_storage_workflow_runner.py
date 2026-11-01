# Hidden check for skills-run-storage-refactor: tests/test_workflow_runner.py as of the real change (d66cfa6).
import argparse
import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))

from workflow_runner import run  # noqa: E402


class FakeCompletions:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error

    def create(self, **kwargs):
        if self.error:
            raise self.error
        return self.response


class FakeClient:
    def __init__(self, response=None, error=None):
        self.chat = SimpleNamespace(completions=FakeCompletions(response, error))


def response(content="generated", usage=True):
    value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    value.usage = SimpleNamespace(prompt_tokens=10, completion_tokens=4, total_tokens=14) if usage else None
    return value


def args_for(tmp_path, **overrides):
    skill = tmp_path / "skills" / "example" / "SKILL.md"
    task = tmp_path / "datasets" / "task_001.md"
    skill.parent.mkdir(parents=True)
    task.parent.mkdir(parents=True)
    skill.write_text("skill", encoding="utf-8")
    task.write_text("task", encoding="utf-8")
    config = tmp_path / "models.yaml"
    config.write_text(
        "openai:\n  coding_model: test-model\n  pricing:\n"
        "    test-model:\n      input_per_1m_tokens: 1.0\n      output_per_1m_tokens: 2.0\n",
        encoding="utf-8",
    )
    values = dict(
        dry_run=False,
        skill=str(skill),
        task=str(task),
        output=str(tmp_path / "outputs" / "output.md"),
        prompt_output=str(tmp_path / "prompts" / "prompt.md"),
        model_config=str(config),
        runs_dir=str(tmp_path / "runs"),
    )
    values.update(overrides)
    return argparse.Namespace(**values)


def records(args):
    paths = list(Path(args.runs_dir).glob("*/run.json"))
    assert len(paths) == 1
    return json.loads(paths[0].read_text(encoding="utf-8"))


def test_mock_success_persists_usage_output_and_cost(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    args = args_for(tmp_path)
    record = run(args, client_factory=lambda **kwargs: FakeClient(response()))
    saved = records(args)
    assert record.status == saved["status"] == "success"
    assert saved["input_tokens"] == 10
    assert saved["estimated_cost_usd"] == 0.000018
    assert Path(saved["prompt_path"]).exists()
    assert Path(saved["output_path"]).exists()


def test_mock_api_failure_is_persisted(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    args = args_for(tmp_path)
    record = run(args, client_factory=lambda **kwargs: FakeClient(error=RuntimeError("API unavailable")))
    saved = records(args)
    assert record.status == saved["status"] == "failed"
    assert saved["error_type"] == "RuntimeError"
    assert saved["output_path"] is None


def test_mock_empty_content_is_failed_and_persisted(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    args = args_for(tmp_path)
    record = run(args, client_factory=lambda **kwargs: FakeClient(response(content="")))
    saved = records(args)
    assert record.status == saved["status"] == "failed"
    assert saved["error_type"] == "ValueError"
    assert "empty response" in saved["error_message"]


def test_missing_api_key_is_failed_and_persisted(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    args = args_for(tmp_path)
    record = run(args)
    assert record.status == records(args)["status"] == "failed"


def test_missing_task_is_failed_and_persisted(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    args = args_for(tmp_path)
    Path(args.task).unlink()
    record = run(args)
    assert record.status == records(args)["status"] == "failed"
    assert record.error_type == "FileNotFoundError"


def test_dry_run_saves_prompt_without_record(tmp_path):
    prompt_path = tmp_path / "prompt.md"
    args = args_for(tmp_path, dry_run=True, prompt_output=str(prompt_path))
    assert run(args) is None
    assert prompt_path.exists()
    assert not Path(args.runs_dir).exists()
