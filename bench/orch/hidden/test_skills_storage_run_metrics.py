# Hidden check for skills-run-storage-refactor: tests/test_run_metrics.py as of the real change (d66cfa6).
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))

from run_metrics import (  # noqa: E402
    RunRecord,
    estimate_cost_usd,
    file_hash,
    persist_run_record,
    sha256_text,
    skill_id_from_path,
    task_id_from_path,
)


def make_record(**overrides):
    values = {
        "run_id": "run_20260825_221500_a13f82",
        "task_id": "frontend_task_001",
        "task_path": "datasets/frontend/frontend_task_001.md",
        "task_hash": "task-hash",
        "skill_id": "software-engineering-skills",
        "skill_path": "skills/software-engineering-skills/SKILL.md",
        "skill_hash": "skill-hash",
        "model": "known-model",
        "prompt_hash": "prompt-hash",
        "started_at": "2026-08-25T14:15:00.000Z",
        "finished_at": "2026-08-25T14:15:01.000Z",
        "latency_ms": 1000.0,
        "input_tokens": 100,
        "output_tokens": 25,
        "total_tokens": 125,
        "estimated_cost_usd": 0.0002,
        "status": "success",
        "prompt_path": "runs/run_20260825_221500_a13f82/prompt.md",
        "output_path": "agent_outputs/output.md",
        "error_type": None,
        "error_message": None,
    }
    values.update(overrides)
    return RunRecord(**values)


def test_metadata_ids_and_hashes_are_stable(tmp_path):
    task = tmp_path / "frontend_task_001.md"
    task.write_text("same content", encoding="utf-8")
    assert task_id_from_path(task) == "frontend_task_001"
    assert skill_id_from_path(Path("skills/frontend/SKILL.md")) == "frontend"
    assert file_hash(task) == file_hash(task)
    assert sha256_text("prompt") == sha256_text("prompt")
    assert file_hash(task) == sha256_text("same content")


def test_success_and_failure_serialization_support_null_usage():
    success = make_record().to_dict()
    failed = make_record(
        status="failed",
        input_tokens=None,
        output_tokens=None,
        total_tokens=None,
        estimated_cost_usd=None,
        output_path=None,
        error_type="RuntimeError",
        error_message="API failed",
    ).to_dict()
    assert success["status"] == "success"
    assert failed["status"] == "failed"
    assert failed["input_tokens"] is None
    assert failed["estimated_cost_usd"] is None


def test_cost_known_unknown_and_missing_usage():
    pricing = {"known-model": {"input_per_1m_tokens": 1.0, "output_per_1m_tokens": 2.0}}
    assert estimate_cost_usd("known-model", 1_000_000, 500_000, pricing) == 2.0
    assert estimate_cost_usd("unknown-model", 10, 10, pricing) is None
    assert estimate_cost_usd("known-model", None, 10, pricing) is None


def test_persist_run_record_writes_human_readable_json(tmp_path):
    path = persist_run_record(make_record(), tmp_path / "nested" / "runs")
    assert path.exists()
    assert path == tmp_path / "nested" / "runs" / "run_20260825_221500_a13f82" / "run.json"
    assert json.loads(path.read_text(encoding="utf-8"))["run_id"] == "run_20260825_221500_a13f82"
    assert "\n  \"task_id\"" in path.read_text(encoding="utf-8")
