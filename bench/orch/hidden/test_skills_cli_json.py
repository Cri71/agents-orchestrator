"""Hidden check for skills-cli-json. Copied into the result tree only for grading.

Each tool in tools/ that runs offline must expose `main(argv) -> int`, accept `--json`
(stdout is exactly one JSON object with an `ok` key) and exit 0 on success, 1 when the
tool ran but the result is negative, 2 on bad input, with no traceback."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


def cli(tool: str, *args: str) -> tuple[int, dict | None, str]:
    """(exit code, the one JSON object on stdout or None, stderr)."""
    r = subprocess.run([sys.executable, str(TOOLS / f"{tool}.py"), *args, "--json"], cwd=ROOT,
                       capture_output=True, text=True, timeout=60)
    lines = [line for line in r.stdout.splitlines() if line.strip()]
    obj = json.loads(lines[0]) if len(lines) == 1 else None
    return r.returncode, obj, r.stderr


def in_process(tool: str, *args: str) -> int:
    """main(argv) returns the exit code instead of exiting."""
    code = (f"import sys; sys.path.insert(0, {str(TOOLS)!r}); import {tool}; "
            f"r = {tool}.main({list(args)!r}); "
            f"sys.exit(100 + r if isinstance(r, int) and not isinstance(r, bool) else 99)")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode != 99, f"{tool}.main(argv) must return an int"
    return r.returncode - 100


@pytest.fixture
def dataset(tmp_path):
    d = tmp_path / "ds"
    d.mkdir()
    for i in range(1, 5):
        (d / f"t{i}.md").write_text(f"Task {i}: build a button.\n")
    (d / "t1.eval.yaml").write_text("task_id: t1\nevaluation:\n  require_nonempty_output: true\n"
                                    "  required_strings: [button]\n")
    (d / "dataset.yaml").write_text(
        "dataset_id: demo\ndataset_version: '2'\ntasks:\n"
        + "".join(f"  - task_id: t{i}\n    task_type: frontend\n    path: t{i}.md\n" for i in range(1, 5))
        + "split:\n  split_id: demo_v1\n  assignments:\n    train: [t1, t2]\n"
          "    validation: [t3]\n    test: [t4]\n")
    return d / "dataset.yaml"


def run_record(runs: Path, run_id: str, output: Path, status: str = "success", task_id: str = "t1"):
    rec = {"run_id": run_id, "task_id": task_id, "task_path": "t1.md", "task_hash": "h",
           "skill_id": "s", "skill_path": "s.md", "skill_hash": "h", "model": "m",
           "prompt_hash": "h", "started_at": "2026-01-01T00:00:00Z",
           "finished_at": "2026-01-01T00:00:01Z", "latency_ms": 1000.0, "input_tokens": 10,
           "output_tokens": 5, "total_tokens": 15, "estimated_cost_usd": 0.001,
           "status": status, "prompt_path": None, "output_path": str(output),
           "error_type": None, "error_message": None}
    (runs / run_id).mkdir(parents=True)
    (runs / run_id / "run.json").write_text(json.dumps(rec))


# validate_dataset

def test_validate_dataset_json(dataset):
    code, obj, err = cli("validate_dataset", "--dataset", str(dataset))
    assert code == 0, err
    assert obj["ok"] is True and obj["dataset_id"] == "demo" and obj["dataset_version"] == "2"
    assert obj["task_count"] == 4 and len(obj["dataset_hash"]) == 64
    assert in_process("validate_dataset", "--dataset", str(dataset)) == 0


def test_validate_dataset_invalid_and_missing(dataset, tmp_path):
    dataset.write_text(dataset.read_text().replace("    test: [t4]\n", "    test: []\n"))
    code, obj, err = cli("validate_dataset", "--dataset", str(dataset))
    assert code == 1 and obj["ok"] is False and "t4" in obj["error"]
    assert "Traceback" not in err
    code, obj, err = cli("validate_dataset", "--dataset", str(tmp_path / "nope.yaml"))
    assert code == 2 and obj["ok"] is False and "Traceback" not in err


# compare_benchmarks

def bench_json(path: Path, bid: str, **over):
    data = {"benchmark_id": bid, "dataset_id": "demo", "dataset_version": "2", "dataset_hash": "x",
            "split_id": "demo_v1", "split_name": "train", "evaluator_name": "e",
            "evaluator_version": "1", **over}
    path.write_text(json.dumps(data))
    return path


def test_compare_benchmarks_json(tmp_path):
    a = bench_json(tmp_path / "a.json", "A")
    b = bench_json(tmp_path / "b.json", "B")
    code, obj, err = cli("compare_benchmarks", "--baseline", str(a), "--candidate", str(b))
    assert code == 0, err
    assert obj == {"ok": True, "comparable": True, "baseline_benchmark_id": "A",
                   "candidate_benchmark_id": "B", "mismatch": []}
    assert in_process("compare_benchmarks", "--baseline", str(a), "--candidate", str(b)) == 0


def test_compare_benchmarks_mismatch_is_a_result_not_a_crash(tmp_path):
    a = bench_json(tmp_path / "a.json", "A")
    b = bench_json(tmp_path / "b.json", "B", dataset_hash="y", split_name="test")
    code, obj, err = cli("compare_benchmarks", "--baseline", str(a), "--candidate", str(b))
    assert code == 1 and "Traceback" not in err
    assert obj["ok"] is False and obj["comparable"] is False
    assert sorted(obj["mismatch"]) == ["dataset_hash", "split_name"]
    code, obj, err = cli("compare_benchmarks", "--baseline", str(tmp_path / "nope.json"),
                         "--candidate", str(b))
    assert code == 2 and obj["ok"] is False and "Traceback" not in err


# create_split

def test_create_split_json(dataset, tmp_path):
    out = tmp_path / "split.yaml"
    code, obj, err = cli("create_split", "--dataset", str(dataset), "--seed", "7",
                         "--train", "0.5", "--validation", "0.25", "--test", "0.25",
                         "--output", str(out))
    assert code == 0, err
    assert obj["ok"] is True and obj["split_id"] == "demo_split_seed_7"
    assert obj["counts"] == {"train": 2, "validation": 1, "test": 1}
    assert Path(obj["output"]).resolve() == out.resolve() and out.is_file()
    assert in_process("create_split", "--dataset", str(dataset), "--output", str(out)) == 0


def test_create_split_bad_ratios(dataset, tmp_path):
    code, obj, err = cli("create_split", "--dataset", str(dataset), "--train", "0.9",
                         "--output", str(tmp_path / "s.yaml"))
    assert code == 2 and obj["ok"] is False and "Traceback" not in err
    assert not (tmp_path / "s.yaml").exists()


# export_results

def test_export_results_json(dataset, tmp_path):
    runs = tmp_path / "runs"
    out_file = tmp_path / "o.md"
    out_file.write_text("<button>")
    run_record(runs, "r1", out_file, task_id="t1")
    run_record(runs, "r2", out_file, task_id="t2")
    b = bench_json(tmp_path / "b.json", "B", skill_id="s", skill_hash="h", model="m",
                   started_at="x", finished_at="y", task_count=2, run_ids=["r1", "r2"],
                   evaluation_ids=[], status="success")
    out = tmp_path / "out.csv"
    code, obj, err = cli("export_results", "--benchmark", str(b), "--dataset", str(dataset),
                         "--runs-dir", str(runs), "--output", str(out))
    assert code == 0, err
    assert obj["ok"] is True and obj["rows"] == 2 and obj["evaluations"] == 0
    assert Path(obj["output"]).resolve() == out.resolve()
    assert len(out.read_text().strip().splitlines()) == 3
    assert in_process("export_results", "--benchmark", str(b), "--dataset", str(dataset),
                      "--runs-dir", str(runs), "--output", str(out)) == 0


def test_export_results_missing_run(dataset, tmp_path):
    b = bench_json(tmp_path / "b.json", "B", skill_id="s", skill_hash="h", model="m",
                   started_at="x", finished_at="y", task_count=1, run_ids=["gone"],
                   evaluation_ids=[], status="success")
    code, obj, err = cli("export_results", "--benchmark", str(b), "--dataset", str(dataset),
                         "--runs-dir", str(tmp_path / "runs"), "--output", str(tmp_path / "o.csv"))
    assert code == 2 and obj["ok"] is False and "Traceback" not in err


# evaluate_run

def test_evaluate_run_json(dataset, tmp_path):
    runs = tmp_path / "runs"
    out_file = tmp_path / "o.md"
    out_file.write_text("export const B = () => <button>ok</button>;")
    run_record(runs, "r1", out_file)
    cfg = dataset.parent / "t1.eval.yaml"
    code, obj, err = cli("evaluate_run", "--run-id", "r1", "--runs-dir", str(runs),
                         "--config", str(cfg))
    assert code == 0, err
    assert obj["ok"] is True and obj["status"] == "success" and obj["passed"] is True
    assert obj["score"] == 1.0 and Path(obj["record_path"]).is_file() and obj["evaluation_id"]
    assert in_process("evaluate_run", "--run-id", "r1", "--runs-dir", str(runs),
                      "--config", str(cfg)) == 0


def test_evaluate_run_failed_evaluation(dataset, tmp_path):
    runs = tmp_path / "runs"
    run_record(runs, "r1", tmp_path / "missing-output.md")
    code, obj, err = cli("evaluate_run", "--run-id", "r1", "--runs-dir", str(runs),
                         "--config", str(dataset.parent / "t1.eval.yaml"))
    assert code == 1 and obj["ok"] is False and obj["status"] == "failed"
    assert in_process("evaluate_run", "--run-id", "r1", "--runs-dir", str(runs),
                      "--config", str(dataset.parent / "t1.eval.yaml")) == 1


# workflow_runner (dry run only: no model call)

def test_workflow_runner_dry_run_json(tmp_path):
    skill = tmp_path / "SKILL.md"
    skill.write_text("Be careful.\n")
    task = tmp_path / "task_x.md"
    task.write_text("Build a button.\n")
    prompt = tmp_path / "prompt.md"
    code, obj, err = cli("workflow_runner", "--dry-run", "--skill", str(skill), "--task", str(task),
                         "--prompt-output", str(prompt))
    assert code == 0, err
    assert obj["ok"] is True and obj["dry_run"] is True
    assert Path(obj["prompt_path"]).resolve() == prompt.resolve() and prompt.is_file()
    assert in_process("workflow_runner", "--dry-run", "--skill", str(skill), "--task", str(task),
                      "--prompt-output", str(prompt)) == 0


def test_workflow_runner_missing_skill(tmp_path):
    task = tmp_path / "task_x.md"
    task.write_text("Build a button.\n")
    code, obj, err = cli("workflow_runner", "--dry-run", "--skill", str(tmp_path / "nope.md"),
                         "--task", str(task), "--prompt-output", str(tmp_path / "p.md"))
    assert code == 2 and obj["ok"] is False and "Traceback" not in err


def test_human_output_unchanged_without_json(dataset):
    r = subprocess.run([sys.executable, str(TOOLS / "validate_dataset.py"), "--dataset", str(dataset)],
                       cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.startswith("valid: demo@2 (4 tasks)")
