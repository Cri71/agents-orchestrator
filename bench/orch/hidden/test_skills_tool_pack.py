"""Hidden check for skills-tool-pack. Copied into the result tree only for grading.

Ten new offline tools in tools/: run_stats, diff_runs, prune_runs, validate_skill, find_runs,
eval_summary, task_report, check_hashes, flaky_tasks, merge_runs. Each has
`main(argv) -> int`, `--json` (exactly one JSON object with `ok`, true exactly on exit 0),
and exits 0 / 1 (negative result) / 2 (bad input) with no traceback."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


def cli(tool: str, *args: str, json_flag: bool = True) -> tuple[int, dict | None, str]:
    r = subprocess.run([sys.executable, str(TOOLS / f"{tool}.py"), *args,
                        *(["--json"] if json_flag else [])],
                       cwd=ROOT, capture_output=True, text=True, timeout=60)
    obj = None
    if json_flag and r.stdout.strip():  # one JSON object; pretty-printed is fine
        obj = json.loads(r.stdout)
        assert isinstance(obj, dict), r.stdout
    if obj is not None:
        assert obj["ok"] is (r.returncode == 0), (r.returncode, obj)
    assert "Traceback" not in r.stderr, r.stderr
    return r.returncode, obj, r.stderr


def in_process(tool: str, *args: str) -> int:
    code = (f"import sys; sys.path.insert(0, {str(TOOLS)!r}); import {tool}; "
            f"r = {tool}.main({list(args)!r}); "
            f"sys.exit(100 + r if isinstance(r, int) and not isinstance(r, bool) else 99)")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode != 99, f"{tool}.main(argv) must return an int"
    return r.returncode - 100


def record(runs: Path, run_id: str, **over) -> Path:
    rec = {"run_id": run_id, "task_id": "t1", "task_path": "t1.md", "task_hash": "th",
           "skill_id": "s", "skill_path": "s/SKILL.md", "skill_hash": "sh", "model": "m1",
           "prompt_hash": "ph", "started_at": "2026-01-01T00:00:00.000Z",
           "finished_at": "2026-01-01T00:00:01.000Z", "latency_ms": 1000.0,
           "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
           "estimated_cost_usd": 0.01, "status": "success", "prompt_path": None,
           "output_path": None, "error_type": None, "error_message": None, **over}
    (runs / run_id).mkdir(parents=True, exist_ok=True)
    (runs / run_id / "run.json").write_text(json.dumps(rec))
    return runs / run_id


# run_stats

@pytest.fixture
def runs(tmp_path):
    r = tmp_path / "runs"
    record(r, "r1", model="m1", latency_ms=100.0, total_tokens=10, estimated_cost_usd=0.5)
    record(r, "r2", model="m1", latency_ms=300.0, total_tokens=None, estimated_cost_usd=None,
           status="failed")
    record(r, "r3", model="m2", latency_ms=200.0, total_tokens=30, estimated_cost_usd=0.25)
    (r / "broken").mkdir()
    (r / "broken" / "run.json").write_text("{not json")
    (r / "empty").mkdir()  # no run.json at all: not a run, not counted
    return r


def test_run_stats_summary(runs):
    code, obj, err = cli("run_stats", "--runs-dir", str(runs))
    assert code == 0, err
    assert obj["runs"] == 3 and obj["skipped"] == 1 and obj["groups"] == {}
    s = obj["summary"]
    assert s["runs"] == 3 and s["by_status"] == {"success": 2, "failed": 1}
    assert s["success_rate"] == pytest.approx(2 / 3)
    assert s["latency_ms"]["mean"] == pytest.approx(200.0)
    assert s["latency_ms"]["median"] == pytest.approx(200.0)
    assert s["latency_ms"]["p90"] == pytest.approx(300.0)
    assert s["tokens"] == 40 and s["cost_usd"] == pytest.approx(0.75)
    assert in_process("run_stats", "--runs-dir", str(runs)) == 0


def test_run_stats_groups_and_unknown_totals(runs):
    code, obj, _ = cli("run_stats", "--runs-dir", str(runs), "--group-by", "model")
    assert code == 0 and set(obj["groups"]) == {"m1", "m2"}
    m1 = obj["groups"]["m1"]
    assert m1["runs"] == 2 and m1["by_status"] == {"success": 1, "failed": 1}
    assert m1["tokens"] == 10 and m1["cost_usd"] == pytest.approx(0.5)
    assert obj["groups"]["m2"]["latency_ms"]["p90"] == pytest.approx(200.0)
    only_unknown = runs.parent / "u"
    record(only_unknown, "x", total_tokens=None, estimated_cost_usd=None)
    _, obj, _ = cli("run_stats", "--runs-dir", str(only_unknown))
    assert obj["summary"]["tokens"] is None and obj["summary"]["cost_usd"] is None


def test_run_stats_p90_is_nearest_rank(tmp_path):
    r = tmp_path / "runs"
    for i in range(1, 11):
        record(r, f"r{i:02d}", latency_ms=float(i * 10))
    _, obj, _ = cli("run_stats", "--runs-dir", str(r))
    assert obj["summary"]["latency_ms"]["p90"] == pytest.approx(90.0)
    record(r, "r11", latency_ms=110.0)
    _, obj, _ = cli("run_stats", "--runs-dir", str(r))
    assert obj["summary"]["latency_ms"]["p90"] == pytest.approx(100.0)


def test_run_stats_empty_and_missing(tmp_path):
    (tmp_path / "none").mkdir()
    code, obj, _ = cli("run_stats", "--runs-dir", str(tmp_path / "none"))
    assert code == 1 and obj["runs"] == 0
    code, obj, _ = cli("run_stats", "--runs-dir", str(tmp_path / "nope"))
    assert code == 2 and obj["ok"] is False
    code, _, _ = cli("run_stats", "--runs-dir", str(tmp_path / "none"), "--group-by", "colour")
    assert code == 2


def test_run_stats_human_output(runs):
    r = subprocess.run([sys.executable, str(TOOLS / "run_stats.py"), "--runs-dir", str(runs)],
                       cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.splitlines()[0] == "runs: 3 (1 skipped)"


# diff_runs

def test_diff_runs_identical(tmp_path):
    r = tmp_path / "runs"
    out = tmp_path / "o.md"
    out.write_text("a\nb\n")
    record(r, "a", output_path=str(out))
    record(r, "b", output_path=str(out), latency_ms=1500.0, total_tokens=20)
    code, obj, err = cli("diff_runs", "--runs-dir", str(r), "--a", "a", "--b", "b")
    assert code == 0, err
    assert obj["changed"] == [] and obj["output_changed"] is False and obj["output_diff"] == []
    assert obj["latency_delta_ms"] == pytest.approx(500.0) and obj["tokens_delta"] == 5
    assert obj["cost_delta"] == pytest.approx(0.0)
    assert in_process("diff_runs", "--runs-dir", str(r), "--a", "a", "--b", "b") == 0


def test_diff_runs_changed_fields_and_output(tmp_path):
    r = tmp_path / "runs"
    oa, ob = tmp_path / "a.md", tmp_path / "b.md"
    oa.write_text("same\nold\n")
    ob.write_text("same\nnew\n")
    record(r, "a", output_path=str(oa))
    record(r, "b", output_path=str(ob), model="m2", status="failed", estimated_cost_usd=None)
    code, obj, _ = cli("diff_runs", "--runs-dir", str(r), "--a", "a", "--b", "b")
    assert code == 1
    assert obj["changed"] == ["model", "status"] and obj["cost_delta"] is None
    assert obj["output_changed"] is True
    assert obj["output_diff"][:2] == ["--- a", "+++ b"]
    assert "-old" in obj["output_diff"] and "+new" in obj["output_diff"]


def test_diff_runs_output_unknown_and_missing_run(tmp_path):
    r = tmp_path / "runs"
    record(r, "a", output_path=str(tmp_path / "gone.md"))
    record(r, "b")
    code, obj, _ = cli("diff_runs", "--runs-dir", str(r), "--a", "a", "--b", "b")
    assert code == 0 and obj["output_changed"] is None and obj["output_diff"] is None
    code, obj, _ = cli("diff_runs", "--runs-dir", str(r), "--a", "a", "--b", "zzz")
    assert code == 2 and obj["ok"] is False


# prune_runs

@pytest.fixture
def prunable(tmp_path):
    r = tmp_path / "runs"
    for i, status in enumerate(["success", "failed", "failed", "success", "failed"], 1):
        record(r, f"r{i}", status=status, started_at=f"2026-01-0{i}T00:00:00.000Z")
    (r / "r2" / "evaluations").mkdir()
    (r / "r2" / "evaluations" / "e1.json").write_text("{}")
    (r / "junk").mkdir()
    bench = tmp_path / "bench"
    bench.mkdir()
    (bench / "b1.json").write_text(json.dumps({"benchmark_id": "b1", "run_ids": ["r1"]}))
    return r, bench


def test_prune_keep_last(prunable):
    r, bench = prunable
    code, obj, err = cli("prune_runs", "--runs-dir", str(r), "--keep-last", "2",
                         "--benchmarks", str(bench))
    assert code == 0, err
    assert obj["deleted"] == ["r3"] and obj["protected"] == ["r1", "r2"]
    assert obj["kept"] == ["r1", "r2", "r4", "r5"] and obj["skipped"] == ["junk"]
    assert obj["dry_run"] is False
    assert sorted(p.name for p in r.iterdir()) == ["junk", "r1", "r2", "r4", "r5"]


def test_prune_status_dry_run_touches_nothing(prunable):
    r, _ = prunable
    code, obj, _ = cli("prune_runs", "--runs-dir", str(r), "--status", "failed", "--dry-run")
    assert code == 0 and obj["dry_run"] is True
    assert obj["deleted"] == ["r3", "r5"] and obj["protected"] == ["r2"]
    assert len(list(r.iterdir())) == 6
    assert in_process("prune_runs", "--runs-dir", str(r), "--status", "failed") == 0
    assert sorted(p.name for p in r.iterdir()) == ["junk", "r1", "r2", "r4"]


def test_prune_bad_input_deletes_nothing(prunable):
    r, bench = prunable
    (bench / "bad.json").write_text("{nope")
    code, obj, _ = cli("prune_runs", "--runs-dir", str(r), "--keep-last", "0",
                       "--benchmarks", str(bench))
    assert code == 2 and obj["ok"] is False and len(list(r.iterdir())) == 6
    for args in (["--keep-last", "-1"], ["--keep-last", "1", "--status", "failed"], []):
        assert cli("prune_runs", "--runs-dir", str(r), *args)[0] == 2
    assert cli("prune_runs", "--runs-dir", str(r.parent / "nope"), "--keep-last", "1")[0] == 2
    assert len(list(r.iterdir())) == 6


# validate_skill

GOOD = """# Demo Skill

## Purpose

Helps with demos. See [the checklist](checklists/demo.md#top) and [docs](https://example.com).

## Steps

### One

Do it.
"""


@pytest.fixture
def skill(tmp_path):
    d = tmp_path / "demo"
    (d / "checklists").mkdir(parents=True)
    (d / "checklists" / "demo.md").write_text("x\n")
    (d / "SKILL.md").write_text(GOOD)
    return d


def test_validate_skill_good(skill):
    code, obj, err = cli("validate_skill", "--skill", str(skill))
    assert code == 0, err
    assert obj["problems"] == [] and Path(obj["skill"]).name == "SKILL.md"
    assert cli("validate_skill", "--skill", str(skill / "SKILL.md"))[0] == 0
    assert in_process("validate_skill", "--skill", str(skill)) == 0


def test_validate_skill_problems(skill):
    (skill / "SKILL.md").write_text("""Intro text first.

# Demo

## Purpose

## Steps

See [missing](nope.md) and [anchor](#steps).

```
## Not a heading
[not a link](also-missing.md)
```

## Steps

Again.
""")
    code, obj, _ = cli("validate_skill", "--skill", str(skill))
    assert code == 1
    got = [(p["code"], p["line"]) for p in obj["problems"]]
    assert got == [("title", 1), ("purpose", 5), ("broken-link", 9),
                   ("duplicate-heading", 16)]
    assert all(p["message"] for p in obj["problems"])


def test_validate_skill_missing_sections(skill):
    (skill / "SKILL.md").write_text("# Demo\n\n## Usage\n\n## Notes\n\nSome notes.\n")
    code, obj, _ = cli("validate_skill", "--skill", str(skill))
    assert code == 1
    assert [(p["code"], p["line"]) for p in obj["problems"]] == [("purpose", 1),
                                                                  ("empty-section", 3)]
    code, obj, _ = cli("validate_skill", "--skill", str(skill.parent / "nope"))
    assert code == 2 and obj["ok"] is False


def evaluation(run_dir: Path, eval_id: str, **over) -> None:
    rec = {"evaluation_id": eval_id, "run_id": run_dir.name, "evaluator_type": "objective",
           "evaluator_name": "rules", "evaluator_version": "1", "started_at": "x",
           "finished_at": "x", "latency_ms": 1.0, "status": "success", "passed": True,
           "score": 1.0, "score_min": 0.0, "score_max": 1.0, "metrics": {}, "reference_id": None,
           "rubric_id": None, "notes": None, "error_type": None, "error_message": None, **over}
    (run_dir / "evaluations").mkdir(exist_ok=True)
    (run_dir / "evaluations" / f"{eval_id}.json").write_text(json.dumps(rec))


# find_runs

@pytest.fixture
def findable(tmp_path):
    r = tmp_path / "runs"
    record(r, "r3", model="m1", status="success", started_at="2026-01-03T00:00:00.000Z")
    record(r, "r1", model="m1", status="failed", started_at="2026-01-01T00:00:00.000Z")
    record(r, "r2", model="m2", status="success", started_at="2026-01-02T00:00:00.000Z",
           skill_id="other")
    record(r, "r4", model="m1", started_at="not a time")
    (r / "broken").mkdir()
    (r / "broken" / "run.json").write_text("[1, 2]")
    return r


def test_find_runs_filters(findable):
    code, obj, err = cli("find_runs", "--runs-dir", str(findable), "--model", "m1")
    assert code == 0, err
    assert obj["runs"] == ["r1", "r3", "r4"] and obj["count"] == 3 and obj["skipped"] == 1
    _, obj, _ = cli("find_runs", "--runs-dir", str(findable), "--model", "m1", "--status", "success")
    assert obj["runs"] == ["r3", "r4"]
    _, obj, _ = cli("find_runs", "--runs-dir", str(findable), "--skill-id", "other")
    assert obj["runs"] == ["r2"]
    _, obj, _ = cli("find_runs", "--runs-dir", str(findable), "--task-id", "t1")
    assert obj["count"] == 4
    assert in_process("find_runs", "--runs-dir", str(findable), "--model", "m2") == 0


def test_find_runs_time_window(findable):
    _, obj, _ = cli("find_runs", "--runs-dir", str(findable), "--since", "2026-01-02T00:00:00Z")
    assert obj["runs"] == ["r2", "r3"]  # inclusive; an unparseable started_at never matches
    _, obj, _ = cli("find_runs", "--runs-dir", str(findable), "--since", "2026-01-01T12:00:00",
                    "--until", "2026-01-02T00:00:00+00:00")
    assert obj["runs"] == ["r2"]  # no zone means UTC
    _, obj, _ = cli("find_runs", "--runs-dir", str(findable), "--since", "2026-01-02T08:00:00+08:00")
    assert obj["runs"] == ["r2", "r3"]


def test_find_runs_no_match_and_bad_input(findable):
    code, obj, _ = cli("find_runs", "--runs-dir", str(findable), "--model", "zzz")
    assert code == 1 and obj["runs"] == [] and obj["count"] == 0
    code, obj, _ = cli("find_runs", "--runs-dir", str(findable), "--since", "yesterday")
    assert code == 2 and obj["ok"] is False
    assert cli("find_runs", "--runs-dir", str(findable.parent / "nope"))[0] == 2
    r = subprocess.run([sys.executable, str(TOOLS / "find_runs.py"), "--runs-dir", str(findable),
                        "--model", "m1"], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.split() == ["r1", "r3", "r4"]


# eval_summary

def test_eval_summary(tmp_path):
    r = tmp_path / "runs"
    a, b = record(r, "a"), record(r, "b")
    evaluation(a, "e1", passed=True, score=0.8)
    evaluation(a, "e2", passed=False, score=0.2, evaluator_name="judge")
    evaluation(b, "e3", passed=None, score=None)
    evaluation(b, "e4", status="failed", passed=True, score=5.0)
    (b / "evaluations" / "bad.json").write_text("nope")
    code, obj, err = cli("eval_summary", "--runs-dir", str(r))
    assert code == 0, err
    assert obj["evaluations"] == 4 and obj["skipped"] == 1
    assert obj["by_status"] == {"success": 3, "failed": 1}
    assert obj["passed"] == 1 and obj["failed"] == 1 and obj["pass_rate"] == pytest.approx(0.5)
    assert obj["mean_score"] == pytest.approx(0.5)
    assert obj["evaluators"] == ["judge", "rules"]
    _, obj, _ = cli("eval_summary", "--runs-dir", str(r), "--evaluator", "judge")
    assert obj["evaluations"] == 1 and obj["pass_rate"] == pytest.approx(0.0)
    assert in_process("eval_summary", "--runs-dir", str(r)) == 0


def test_eval_summary_empty_and_missing(tmp_path):
    r = tmp_path / "runs"
    evaluation(record(r, "a"), "e1", status="failed", passed=None, score=None)
    code, obj, _ = cli("eval_summary", "--runs-dir", str(r))
    assert code == 0 and obj["pass_rate"] is None and obj["mean_score"] is None
    code, obj, _ = cli("eval_summary", "--runs-dir", str(r), "--evaluator", "zzz")
    assert code == 1 and obj["evaluations"] == 0
    assert cli("eval_summary", "--runs-dir", str(tmp_path / "nope"))[0] == 2


# task_report

def test_task_report(tmp_path):
    r = tmp_path / "runs"
    evaluation(record(r, "a1", task_id="A", status="failed", started_at="2026-01-01T00:00:00Z"),
               "e1", score=0.9, status="failed")
    evaluation(record(r, "a2", task_id="A", started_at="2026-01-02T00:00:00Z"), "e2", score=0.4)
    evaluation(r / "a2", "e3", score=0.7)
    record(r, "b1", task_id="B", started_at="2026-01-02T00:00:00Z")
    record(r, "b2", task_id="B", status="failed", started_at="2026-01-02T00:00:00Z")
    code, obj, err = cli("task_report", "--runs-dir", str(r))
    assert code == 1, err  # B's latest run (tie on started_at -> greatest run_id) failed
    assert obj["tasks"]["A"] == {"runs": 2, "successes": 1, "latest_status": "success",
                                 "best_score": pytest.approx(0.7)}
    assert obj["tasks"]["B"] == {"runs": 2, "successes": 1, "latest_status": "failed",
                                 "best_score": None}
    assert obj["skipped"] == 0
    (r / "b2").rename(r / "b0")
    (r / "b0" / "run.json").write_text((r / "b0" / "run.json").read_text().replace('"b2"', '"b0"'))
    assert cli("task_report", "--runs-dir", str(r))[0] == 0
    assert in_process("task_report", "--runs-dir", str(r)) == 0


def test_task_report_empty_and_missing(tmp_path):
    (tmp_path / "none").mkdir()
    code, obj, _ = cli("task_report", "--runs-dir", str(tmp_path / "none"))
    assert code == 1 and obj["tasks"] == {}
    assert cli("task_report", "--runs-dir", str(tmp_path / "nope"))[0] == 2


# check_hashes

def test_check_hashes(tmp_path):
    import hashlib
    root = tmp_path / "repo"
    (root / "skills").mkdir(parents=True)
    skill, task = root / "skills" / "SKILL.md", root / "task.md"
    skill.write_text("skill v1\n")
    task.write_text("task\n")
    h = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    r = tmp_path / "runs"
    record(r, "ok", skill_path="skills/SKILL.md", skill_hash=h(skill), task_path="task.md",
           task_hash=h(task))
    record(r, "abs", skill_path=str(skill), skill_hash=h(skill), task_path=str(task),
           task_hash=h(task))
    record(r, "stale", skill_path="skills/SKILL.md", skill_hash="0" * 64, task_path="task.md",
           task_hash=h(task))
    record(r, "gone", skill_path="skills/SKILL.md", skill_hash="0" * 64, task_path="nope.md",
           task_hash=h(task))
    code, obj, err = cli("check_hashes", "--runs-dir", str(r), "--root", str(root))
    assert code == 1, err
    assert obj["runs"]["ok"] == {"state": "ok", "skill": "ok", "task": "ok"}
    assert obj["runs"]["abs"]["state"] == "ok"
    assert obj["runs"]["stale"] == {"state": "stale", "skill": "stale", "task": "ok"}
    assert obj["runs"]["gone"] == {"state": "missing", "skill": "stale", "task": "missing"}
    assert obj["counts"] == {"ok": 2, "stale": 1, "missing": 1}
    for name in ("stale", "gone"):
        __import__("shutil").rmtree(r / name)
    assert in_process("check_hashes", "--runs-dir", str(r), "--root", str(root)) == 0
    rr = subprocess.run([sys.executable, str(TOOLS / "check_hashes.py"), "--runs-dir", str(r),
                         "--json"], cwd=root, capture_output=True, text=True, timeout=60)
    assert rr.returncode == 0, rr.stdout  # --root defaults to the current directory
    assert cli("check_hashes", "--runs-dir", str(r), "--root", str(tmp_path / "nope"))[0] == 2


# flaky_tasks

def test_flaky_tasks(tmp_path):
    r = tmp_path / "runs"
    record(r, "a1", task_id="A", status="success")
    record(r, "a2", task_id="A", status="failed")
    record(r, "a3", task_id="A", status="failed", skill_hash="other")
    record(r, "b1", task_id="B", status="success")
    record(r, "b2", task_id="B", status="success")
    record(r, "c1", task_id="C", status="failed", model="m2")
    record(r, "c2", task_id="C", status="success", model="m3")
    code, obj, err = cli("flaky_tasks", "--runs-dir", str(r))
    assert code == 1, err
    assert obj["flaky"] == [{"task_id": "A", "skill_hash": "sh", "model": "m1", "runs": 2,
                             "successes": 1, "run_ids": ["a1", "a2"]}]
    assert obj["groups"] == 2
    record(r, "a4", task_id="A", status="success")
    code, obj, _ = cli("flaky_tasks", "--runs-dir", str(r), "--min-runs", "4")
    assert code == 0 and obj["flaky"] == [] and obj["groups"] == 0
    assert in_process("flaky_tasks", "--runs-dir", str(r), "--min-runs", "3") == 1


def test_flaky_tasks_bad_input(tmp_path):
    assert cli("flaky_tasks", "--runs-dir", str(tmp_path), "--min-runs", "1")[0] == 2
    assert cli("flaky_tasks", "--runs-dir", str(tmp_path / "nope"))[0] == 2
    code, obj, _ = cli("flaky_tasks", "--runs-dir", str(tmp_path))
    assert code == 0 and obj["flaky"] == [] and obj["groups"] == 0


# merge_runs

@pytest.fixture
def two_dirs(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    evaluation(record(src, "new"), "e1")
    record(src, "same")
    record(src, "clash", model="m2")
    (src / "junk").mkdir()
    record(dst, "same")
    record(dst, "clash")
    return src, dst


def test_merge_runs(two_dirs):
    src, dst = two_dirs
    code, obj, err = cli("merge_runs", "--from", str(src), "--into", str(dst))
    assert code == 1, err
    assert obj["copied"] == ["new"] and obj["duplicates"] == ["same"]
    assert obj["conflicts"] == ["clash"] and obj["invalid"] == ["junk"] and obj["dry_run"] is False
    assert (dst / "new" / "evaluations" / "e1.json").is_file()
    assert json.loads((dst / "clash" / "run.json").read_text())["model"] == "m1"
    assert not (dst / "junk").exists()


def test_merge_runs_dry_run_and_new_target(two_dirs, tmp_path):
    src, dst = two_dirs
    code, obj, _ = cli("merge_runs", "--from", str(src), "--into", str(dst), "--dry-run")
    assert code == 1 and obj["copied"] == ["new"] and obj["dry_run"] is True
    assert not (dst / "new").exists()
    fresh = tmp_path / "fresh" / "runs"
    assert in_process("merge_runs", "--from", str(src), "--into", str(fresh)) == 0
    assert sorted(p.name for p in fresh.iterdir()) == ["clash", "new", "same"]


def test_merge_runs_bad_input(two_dirs, tmp_path):
    src, dst = two_dirs
    code, obj, _ = cli("merge_runs", "--from", str(tmp_path / "nope"), "--into", str(dst))
    assert code == 2 and obj["ok"] is False
    assert cli("merge_runs", "--from", str(src), "--into", str(src))[0] == 2
    assert cli("merge_runs", "--from", str(src))[0] == 2
    assert sorted(p.name for p in dst.iterdir()) == ["clash", "same"]


def test_tools_have_tests():
    for tool in ("run_stats", "diff_runs", "prune_runs", "validate_skill", "find_runs",
                 "eval_summary", "task_report", "check_hashes", "flaky_tasks", "merge_runs"):
        assert (ROOT / "tests" / f"test_{tool}.py").is_file(), tool
