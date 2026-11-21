"""Measure complete report construction against a new synthetic SQLite file.

Run with python tests/benchmark_evidence.py [--runs 500 5000] [--repeats 7].
"""

import argparse
import json
import sqlite3
import tempfile
from math import ceil
from pathlib import Path
from time import perf_counter

from orch.evidence import EvidenceFilters, report
from orch.execution_facts import ExecutionFacts, encode
from orch.store import Store

MODEL = "claude-synthetic-00-20261101"
ATTEMPTS_PER_RUN = 8
CONFIG = json.dumps({"checks": ["pytest"], "review": True, "task_timeout": 300})


def fixture(path, runs):
    store = Store(path)
    payloads = []
    for variant in range(40):
        model = f"claude-synthetic-{variant:02d}-20261101"
        facts = ExecutionFacts(process_started=True, process_status="ok", wall_ms=100)
        facts.claude({"type": "assistant", "message": {"model": model, "reasoning_effort": "high"}})
        facts.claude({"type": "result", "total_cost_usd": .01, "usage": {
            "input_tokens": 2000, "output_tokens": 500, "cache_read_input_tokens": 300,
            "cache_creation_input_tokens": 0,
        }})
        payloads.append(encode(facts.record("claude", read_only=False, cli_version="2.1.0",
                                            custom_config=False)))
    with store.conn as conn:
        conn.executemany(
            """INSERT INTO runs(id,prompt,status,config_json,created_at,finished_at,
                        execution_started_at,execution_finished_at,workspace,permission_profile,
                        topology,mode,prompts_hash,orch_version,base_commit)
               VALUES (?, 'synthetic','done',?,100,110,102,108,'worktree','edit-sandbox',
                       'fanout','medium','fixture-v1','0.1.0','a1b2c3')""",
            ((run, CONFIG) for run in range(1, runs + 1)),
        )
        conn.executemany(
            """INSERT INTO tasks(id,run_id,key,title,prompt,status,type,difficulty,size)
               VALUES (?,?,?,'synthetic','synthetic','done','code','medium','small')""",
            ((run * 10 + slot, run, str(slot)) for run in range(1, runs + 1)
             for slot in range(1, 5)),
        )
        conn.executemany(
            """INSERT INTO attempts(run_id,task_id,role,agent,backend,model,effort,status,
                                    started_at,finished_at,wall_ms,exit_code,result_json,
                                    queue_wait_ms,attempt_no)
               VALUES (?,?,?,'fixture','claude','sonnet','high','ok',103,104,100,0,?,0,?)""",
            ((run, run * 10 + (slot % 4) + 1 if 0 < slot < 7 else None,
              "planner" if slot == 0 else "reviewer" if slot == 7 else "worker",
              None if run % 5 == 0 else payloads[(run + slot) % len(payloads)],
              (1 if slot < 5 else 2) if 0 < slot < 7 else None)
             for run in range(1, runs + 1) for slot in range(ATTEMPTS_PER_RUN)),
        )
        conn.executemany(
            """INSERT INTO checks(run_id,kind,command,passed,wall_ms,exit_code,created_at)
               VALUES (?,'test','pytest',1,10,0,109)""",
            ((run,) for run in range(1, runs + 1)),
        )
    store.close()


def measure(path, filters, repeats):
    store = Store(path, read_only=True)
    try:
        report(store, filters)
        samples = []
        for _ in range(repeats):
            start = perf_counter()
            result = report(store, filters)
            samples.append((perf_counter() - start) * 1000)
        samples.sort()
        return {
            "matched_attempts": result["sample_count"], "matched_runs": result["run_count"],
            "p50_ms": round(samples[ceil(len(samples) * .5) - 1], 1),
            "p90_ms": round(samples[ceil(len(samples) * .9) - 1], 1),
        }
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, nargs="+", default=[500, 5000])
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()
    if min(*args.runs, args.repeats) < 1:
        parser.error("positive run and repeat counts required")
    for n in args.runs:
        with tempfile.TemporaryDirectory(prefix="orch-evidence-benchmark-") as scratch:
            path = Path(scratch) / "synthetic.db"
            fixture(path, n)
            print(json.dumps({
                "runs": n, "attempts": n * ATTEMPTS_PER_RUN, "repeats": args.repeats,
                "sqlite": sqlite3.sqlite_version,
                "full": measure(path, EvidenceFilters(), args.repeats),
                "filtered": measure(path, EvidenceFilters(backend="claude", model=MODEL), args.repeats),
            }), flush=True)
