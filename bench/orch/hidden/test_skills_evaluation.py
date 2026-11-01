"""Hidden check for skills-evaluation-v1. Copied into the result tree only for grading.
Tests only the behaviour the case prompt states; the real change (3fb9e02) passes it."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from evaluation import (  # noqa: E402
    evaluate_existing_run,
    load_evaluation_config,
    objective_metrics,
    persist_evaluation_record,
)

CODE = "```jsx\nexport function Button({label}) { return <button>{label}</button>; }\n```"


def config(path, evaluation, task_id="task_1"):
    lines = [f"task_id: {task_id}", "evaluation:" if evaluation else "evaluation: {}"]
    lines += [f"  {k}: {json.dumps(v)}" for k, v in evaluation.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def run(tmp_path, output=CODE, status="success", task_id="task_1"):
    out = tmp_path / "output.md"
    if output is not None:
        out.write_text(output, encoding="utf-8")
    rec = tmp_path / "runs" / "run_1.json"
    rec.parent.mkdir(exist_ok=True)
    rec.write_text(json.dumps({"run_id": "run_1", "task_id": task_id, "task_path": "t.md",
                               "status": status, "output_path": str(out)}), encoding="utf-8")
    return rec


RULES = {"require_nonempty_output": True, "require_code": True, "max_code_blocks": 1,
         "required_strings": ["Button", "<button"], "forbidden_strings": ["TODO"]}


def test_config_validation(tmp_path):
    ok = load_evaluation_config(config(tmp_path / "ok.yaml", RULES))
    assert ok["evaluation"]["max_code_blocks"] == 1
    for bad in ({"magic_score": True}, {"require_code": "yes"}, {"max_code_blocks": -1},
                {"required_strings": "Button"}, {"forbidden_strings": [""]}):
        with pytest.raises(ValueError):
            load_evaluation_config(config(tmp_path / "bad.yaml", bad))
    (tmp_path / "top.yaml").write_text("evaluation: {}\nsurprise: 1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_evaluation_config(tmp_path / "top.yaml")


def test_objective_metrics_one_check_per_rule():
    metrics, checks = objective_metrics(CODE, RULES)
    assert isinstance(metrics, dict) and len(checks) == 3 + 2 + 1 and all(checks)
    assert not all(objective_metrics("", RULES)[1])
    assert not all(objective_metrics(CODE.replace("Button", "Card"), RULES)[1])
    assert not all(objective_metrics(CODE + " TODO", RULES)[1])
    assert not all(objective_metrics(CODE + "\n" + CODE, RULES)[1])  # two code blocks
    assert not all(objective_metrics("just prose, nothing else", {"require_code": True})[1])


def test_evaluates_an_existing_run_without_touching_it(tmp_path):
    rec = run(tmp_path)
    before = rec.read_bytes()
    r = evaluate_existing_run(rec, config(tmp_path / "c.yaml", RULES))
    assert (r.status, r.passed, r.score, r.run_id) == ("success", True, 1.0, "run_1")
    assert rec.read_bytes() == before
    d = r.to_dict()
    assert {"evaluation_id", "run_id", "status", "passed", "score", "metrics",
            "error_type", "error_message"} <= d.keys()


def test_partial_and_no_checks(tmp_path):
    rec = run(tmp_path, output="Button only")
    r = evaluate_existing_run(rec, config(tmp_path / "c.yaml", {"required_strings": ["Button", "Card"]}))
    assert (r.status, r.passed, r.score) == ("success", False, 0.5)
    r = evaluate_existing_run(rec, config(tmp_path / "n.yaml", {}))
    assert (r.status, r.passed, r.score) == ("success", None, None)


@pytest.mark.parametrize("kind", ["missing_output", "failed_run", "task_mismatch", "bad_config"])
def test_problems_are_failed_evaluations_not_exceptions(tmp_path, kind):
    rec = run(tmp_path, output=None if kind == "missing_output" else CODE,
              status="failed" if kind == "failed_run" else "success",
              task_id="other" if kind == "task_mismatch" else "task_1")
    cfg = config(tmp_path / "c.yaml", {"magic": 1} if kind == "bad_config" else RULES)
    before = rec.read_bytes()
    r = evaluate_existing_run(rec, cfg)
    assert r.status == "failed" and r.error_type and r.error_message
    assert r.passed is None and r.score is None
    assert rec.read_bytes() == before


def test_each_evaluation_is_its_own_file(tmp_path):
    rec = run(tmp_path)
    cfg = config(tmp_path / "c.yaml", RULES)
    paths = [persist_evaluation_record(evaluate_existing_run(rec, cfg), tmp_path / "runs")
             for _ in range(2)]
    assert len(set(paths)) == 2
    assert all(p.parent == tmp_path / "runs" / "run_1" / "evaluations" for p in paths)
    assert json.loads(paths[0].read_text())["status"] == "success"


def cli(*args, env=None):
    return subprocess.run([sys.executable, "tools/evaluate_run.py", *args], cwd=ROOT,
                          capture_output=True, text=True, env=env)


def test_cli(tmp_path):
    import os

    env = {k: v for k, v in os.environ.items() if k != "OPENAI_API_KEY"}
    rec = run(tmp_path)
    cfg = config(tmp_path / "c.yaml", RULES)
    runs = str(tmp_path / "runs")
    ok = cli("--run-id", "run_1", "--runs-dir", runs, "--config", str(cfg), env=env)
    assert ok.returncode == 0, ok.stderr
    assert "Status: success" in ok.stdout
    assert cli("--run", str(rec), "--runs-dir", runs, "--config", str(cfg), env=env).returncode == 0
    Path(json.loads(rec.read_text())["output_path"]).unlink()
    bad = cli("--run-id", "run_1", "--runs-dir", runs, "--config", str(cfg), env=env)
    assert bad.returncode == 1 and "Status: failed" in bad.stdout
    assert len(list((tmp_path / "runs" / "run_1" / "evaluations").glob("*.json"))) == 3
