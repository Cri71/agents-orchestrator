"""Per-run metrics (Part 9 of docs/specs/roadmap.md), computed from the stored rows when a
run finishes, so they can be recomputed for any run later."""

from __future__ import annotations

import json
from typing import Any

from .store import Store


def compute_run_metrics(store: Store, run_id: int, slots: int,
                        pred_critical_path_ms: int | None = None) -> dict[str, Any]:
    run = store.run(run_id)
    tasks = {t["key"]: t for t in store.tasks(run_id)}
    attempts = store.attempts(run_id)
    workers = [a for a in attempts if a["role"] == "worker"]
    by_task: dict[str, list] = {}
    for a in workers:
        by_task.setdefault(a["task_key"], []).append(a)
    busy = {k: sum(a["wall_ms"] or 0 for a in by_task.get(k, [])) for k in tasks}
    deps = {k: json.loads(t["depends_on"] or "[]") for k, t in tasks.items()}

    # longest dependency chain by actual busy time (retries count)
    memo: dict[str, int] = {}

    def chain_ms(k: str) -> int:
        if k not in memo:
            memo[k] = busy[k] + max((chain_ms(d) for d in deps[k] if d in tasks), default=0)
        return memo[k]

    critical_path = max((chain_ms(k) for k in tasks), default=0)

    # The latest-finish chain walks back through the latest-finishing dependency.
    # It need not be the longest path by summed CLI busy time.
    ran = {k: t for k, t in tasks.items() if by_task.get(k) and t["finished_at"]}
    chain: list[str] = []
    if ran:
        k = max(ran, key=lambda x: ran[x]["finished_at"])
        while k:
            chain.append(k)
            prev = [d for d in deps[k] if d in ran]
            k = max(prev, key=lambda x: ran[x]["finished_at"]) if prev else None
        chain.reverse()
    bottleneck = max(chain, key=lambda x: busy[x]) if chain else None

    first_ready = [a["ready_at"] for a in workers if a["attempt_no"] == 1 and a["ready_at"]]
    last_finish = [a["finished_at"] for a in workers if a["finished_at"]]
    makespan = (int((max(last_finish) - min(first_ready)) * 1000)
                if first_ready and last_finish else None)
    worker_busy = sum(a["wall_ms"] or 0 for a in workers)
    accepted = {t["accepted_attempt_id"] for t in tasks.values() if t["accepted_attempt_id"]}

    outcomes = store.conn.execute("SELECT quality, scored FROM task_outcomes WHERE run_id = ?",
                                  (run_id,)).fetchall()
    scored = [o["quality"] for o in outcomes if o["scored"]]
    checks = [c for c in store.checks(run_id) if c["kind"] != "hidden"]  # bench grading
    final = [c for c in checks if c["attempt_id"] is None]
    role_ms = lambda role: sum(a["wall_ms"] or 0 for a in attempts if a["role"] == role)
    waits = [a["queue_wait_ms"] for a in workers if a["queue_wait_ms"] is not None]
    start, end = run["execution_started_at"], run["execution_finished_at"]
    execution = max(0, round((end - start) * 1000)) if start is not None and end is not None else None
    costs = [a["cost_usd"] for a in attempts if a["cost_usd"] is not None]
    return {
        "slots": slots,
        "queue_wait_mean_ms": int(sum(waits) / len(waits) + 0.5) if waits else None,
        "queue_wait_max_ms": max(waits) if waits else None,
        "execution_makespan_ms": execution,
        "execution_parallelism": worker_busy / execution if execution else None,
        "execution_utilization": worker_busy / (slots * execution) if execution and slots else None,
        "wall_ms": int(((run["finished_at"] or run["created_at"]) - run["created_at"]) * 1000),
        "plan_ms": role_ms("planner"),
        "review_ms": role_ms("reviewer"),
        "check_ms": sum(c["wall_ms"] or 0 for c in checks),
        "makespan_ms": makespan,
        "critical_path_ms": critical_path,
        "pred_critical_path_ms": pred_critical_path_ms,  # predicted at plan time
        "schedule_overhead_ms": makespan - critical_path if makespan is not None else None,
        "retry_ms": sum(a["wall_ms"] or 0 for a in workers if a["id"] not in accepted),
        "critical_chain": json.dumps(chain),
        "bottleneck_task_id": tasks[bottleneck]["id"] if bottleneck else None,
        "utilization": worker_busy / (slots * makespan) if makespan else None,
        "parallelism": worker_busy / makespan if makespan else None,
        "max_parallelism": sum(busy.values()) / critical_path if critical_path else None,
        "tasks": len(tasks),
        "tasks_done": sum(t["status"] == "done" for t in tasks.values()),
        "retries": len(workers) - len(by_task),
        "reworks": sum(1 for a in workers if a["id"] in accepted and a["rework"]),
        "total_cost": sum(costs) if costs else None,
        "total_tokens": sum((a["input_tokens"] or 0) + (a["output_tokens"] or 0)
                            + (0 if a["backend"] == "codex" else
                               (a["cache_read_tokens"] or 0) + (a["cache_write_tokens"] or 0))
                            for a in attempts),
        "cost_estimated": int(any(a["cost_source"] == "estimated" for a in attempts)),
        "avg_quality": sum(scored) / len(scored) if scored else None,
        "unscored": sum(1 for o in outcomes if not o["scored"]),
        "final_check_passed": int(all(c["passed"] for c in final)) if final else None,
    }


def finish_run_metrics(store: Store, run_id: int, slots: int,
                       pred_critical_path_ms: int | None = None) -> dict[str, Any]:
    """Compute, store, and mark the tasks on the critical chain."""
    m = compute_run_metrics(store, run_id, slots, pred_critical_path_ms)
    chain = set(json.loads(m["critical_chain"]))
    for t in store.tasks(run_id):
        store.update_task(t["id"], on_critical_path=int(t["key"] in chain))
    store.save_run_metrics(run_id, m)
    return m
