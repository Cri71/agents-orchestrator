"""Hidden check for skills-tool-pack. Copied into the result tree only for grading.

Four new offline tools in tools/: run_stats, diff_runs, prune_runs, validate_skill. Each has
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


def test_tools_have_tests():
    for tool in ("run_stats", "diff_runs", "prune_runs", "validate_skill"):
        assert (ROOT / "tests" / f"test_{tool}.py").is_file(), tool
