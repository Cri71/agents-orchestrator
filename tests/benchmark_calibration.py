"""Benchmark offline calibration with explicitly synthetic Schema v4 data."""

import argparse
import json
import tempfile
from math import ceil
from pathlib import Path
from time import perf_counter

from benchmark_evidence import fixture

from orch.calibration import Policy, analyze, collect
from orch.calibration_artifact import assemble
from orch.evidence import EvidenceFilters
from orch.store import Store

MODEL = "claude-synthetic-01-20261101"
CUTOFF = 86_400
UNTIL = 172_800
CONFIG = json.dumps({
    "checks": ["pytest"], "review": True, "agents": 4, "max_cost": None,
    "task_timeout": 300, "scheduler": "shadow", "reset_on_retry": False,
    "planner": {"backend": "claude", "model": "synthetic-planner"},
    "resolved": {"max_attempts": 2, "explore": 0}, "max_tasks": 20,
})


def populate(path: Path, runs: int) -> None:
    # Reserve the requested filename before the fixture writer opens SQLite.
    with path.open("xb"):
        pass
    fixture(path, runs)
    store = Store(path)
    try:
        with store.conn as conn:
            # Reuse a single worker identity per run while retaining legacy rows.
            conn.execute("""UPDATE attempts AS a SET result_json = (
                        SELECT result_json FROM attempts p WHERE p.run_id = a.run_id
                        AND p.role = 'planner' LIMIT 1) WHERE a.role = 'worker'""")
            # Assign balanced training and evaluation folds across the model index.
            conn.execute("""UPDATE runs SET config_json=?, orch_commit='synthetic-revision',
                          created_at=created_at + (id / 40 % 2) * 86400,
                          finished_at=finished_at + (id / 40 % 2) * 86400,
                          execution_started_at=execution_started_at + (id / 40 % 2) * 86400,
                          execution_finished_at=execution_finished_at + (id / 40 % 2) * 86400""", (CONFIG,))
            conn.execute("""UPDATE attempts SET started_at=started_at + (run_id / 40 % 2) * 86400,
                          finished_at=finished_at + (run_id / 40 % 2) * 86400,
                          pred_source='hardcoded', pred_ms=120, pred_cost=0.02, pred_success=0.5""")
            conn.execute("UPDATE checks SET created_at=created_at + (run_id / 40 % 2) * 86400")
    finally:
        store.close()


def measure(path: Path, repeats: int, filters: EvidenceFilters) -> dict:
    store = Store(path, read_only=True)
    try:
        measurements = []
        for sample in range(repeats + 1):
            start = perf_counter()
            data = collect(store, filters, CUTOFF, UNTIL, "exact")
            queried = perf_counter()
            analysis = analyze(data, cutoff=CUTOFF, until=UNTIL, level="exact",
                               benchmark_pool=False, policy=Policy())
            assemble(data, analysis, filters, cutoff=CUTOFF, until=UNTIL, level="exact",
                     benchmark_pool=False, policy=Policy(), data_kind="synthetic")
            analyzed = perf_counter()
            if sample:
                measurements.append(((queried - start) * 1000, (analyzed - queried) * 1000))
        result = {"matched_attempts": analysis["scoped_attempts"], "matched_runs": analysis["scoped_runs"]}
        for index, name in enumerate(("query_ms", "analysis_and_fingerprint_ms")):
            ordered = sorted(sample[index] for sample in measurements)
            result[name] = {f"p{p}": round(ordered[ceil(len(ordered) * p / 100) - 1], 1) for p in (50, 90)}
        return result
    finally:
        store.close()


def run(path: Path, n: int, repeats: int) -> None:
    populate(path, n)
    print(json.dumps({
        "evidence_kind": "synthetic", "database_runs": n, "database_attempts": n * 8,
        "repeats": repeats, "full_workers": measure(path, repeats, EvidenceFilters(role="worker")),
        "filtered_workers": measure(path, repeats, EvidenceFilters(role="worker", backend="claude", model=MODEL)),
    }), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, nargs="+", default=[500, 5000])
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--database", type=Path, help="keep one new synthetic fixture for CLI inspection")
    args = parser.parse_args()
    if min(*args.runs, args.repeats) < 1 or (args.database and len(args.runs) != 1):
        parser.error("use positive counts and provide just one run count with --database")
    for n in args.runs:
        if args.database:
            run(args.database, n, args.repeats)
        else:
            with tempfile.TemporaryDirectory(prefix="orch-calibration-bench-") as fixture_dir:
                run(Path(fixture_dir) / "synthetic.db", n, args.repeats)
