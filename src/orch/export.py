"""`orch export --anonymized`: one JSON line per attempt with features and outcomes only,
for orch_trainer (docs/trainer-contract.md). Goals, prompts, titles, file paths, diffs,
repo names, errors, notes and reviewer text are never read into a row."""

from __future__ import annotations

import json
from typing import Any, Iterator

from .store import Store

EXPORT_FORMAT_VERSION = 6  # 2: `explored`; 3: `checks_source`, bench labels; 4: no_changes;
#                             5: `excluded`; 6: `permission_profile`

FIELDS = (
    "export_format_version", "orch_version", "cli_version", "prompts_hash",
    "run_id", "task_id", "attempt_id",
    "role", "cli", "model", "model_resolved", "effort", "task_type", "difficulty",
    "topology", "mode", "permission_profile",
    "prompt_chars_bucket", "planned_files_bucket", "depends_on_bucket", "files_changed_bucket",
    "status", "attempt_no", "retries", "retry_reason", "accepted",
    "duration_ms", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "cost_usd", "cost_source", "checks_run", "checks_passed", "checks_source",
    "reviewer_score", "human_score", "rework", "explored", "excluded",
)

PROMPT_CHAR_EDGES = (500, 2000, 8000)
COUNT_EDGES = (1, 2, 4, 8, 16)


def size_bucket(n: int | None, edges: tuple[int, ...]) -> str | None:
    """A coarse label for a size: below the first edge "<500", between edges "500-1999",
    from the last edge "8000+". With edges starting at 1, 0 is "0"."""
    if n is None:
        return None
    if n < edges[0]:
        return "0" if edges[0] == 1 else f"<{edges[0]}"
    for lo, hi in zip(edges, edges[1:]):
        if n < hi:
            return str(lo) if hi - lo == 1 else f"{lo}-{hi - 1}"
    return f"{edges[-1]}+"


def _count(text: str | None) -> int | None:
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return len(value) if isinstance(value, list) else None


def rows(store: Store) -> Iterator[dict[str, Any]]:
    # free-text columns are never selected; the prompt and file lists only as sizes
    cur = store.conn.execute(
        """SELECT a.id AS attempt_id, a.run_id, a.task_id, a.role, a.backend, a.model,
                  a.model_resolved, a.effort, a.status, a.attempt_no, a.retry_reason,
                  a.wall_ms, a.input_tokens, a.output_tokens, a.cache_read_tokens,
                  a.cache_write_tokens, a.cost_usd, a.cost_source, a.reviewer_score,
                  a.human_score, a.rework, a.files_changed,
                  a.excluded_reason IS NOT NULL AS excluded,
                  json_extract(a.sched_json, '$.explored') AS explored,
                  json_extract(a.sched_json, '$.choice') = json_extract(a.sched_json, '$.dispatched')
                      AS followed,
                  t.type, t.difficulty, LENGTH(t.prompt) AS prompt_chars, t.files AS t_files,
                  t.depends_on, t.attempts AS task_attempts,
                  a.id = t.accepted_attempt_id AS accepted,
                  r.orch_version, r.cli_versions, r.prompts_hash, r.topology, r.mode, r.permission_profile,
                  (SELECT COUNT(*) FROM checks c WHERE c.attempt_id = a.id) AS checks_run,
                  (SELECT MIN(c.passed) FROM checks c WHERE c.attempt_id = a.id) AS checks_ok,
                  (SELECT COUNT(*) FROM checks c
                   WHERE c.run_id = a.run_id AND c.kind = 'hidden') AS hidden_run,
                  (SELECT MIN(c.passed) FROM checks c
                   WHERE c.run_id = a.run_id AND c.kind = 'hidden') AS hidden_ok
           FROM attempts a
           LEFT JOIN tasks t ON t.id = a.task_id
           JOIN runs r ON r.id = a.run_id
           WHERE a.status NOT IN ('running', 'cancelled')
           ORDER BY a.id""")
    for r in cur:
        # the attempt's own --check results; else, for an accepted worker attempt of a bench
        # run, the bench's hidden checks on the run's final result
        if r["checks_run"]:
            checks = (r["checks_run"], bool(r["checks_ok"]), "orch")
        elif r["role"] == "worker" and r["accepted"] and r["hidden_run"]:
            checks = (r["hidden_run"], bool(r["hidden_ok"]), "bench_hidden")
        else:
            checks = (0, None, None)
        versions = json.loads(r["cli_versions"]) if r["cli_versions"] else {}
        yield {
            "export_format_version": EXPORT_FORMAT_VERSION,
            "orch_version": r["orch_version"],
            "cli_version": versions.get(r["backend"]),
            "prompts_hash": r["prompts_hash"],
            "run_id": r["run_id"], "task_id": r["task_id"], "attempt_id": r["attempt_id"],
            "role": r["role"], "cli": r["backend"], "model": r["model"],
            "model_resolved": r["model_resolved"], "effort": r["effort"],
            "task_type": r["type"], "difficulty": r["difficulty"],
            "topology": r["topology"], "mode": r["mode"],
            "permission_profile": r["permission_profile"],
            "prompt_chars_bucket": size_bucket(r["prompt_chars"], PROMPT_CHAR_EDGES),
            "planned_files_bucket": size_bucket(_count(r["t_files"]), COUNT_EDGES),
            "depends_on_bucket": size_bucket(_count(r["depends_on"]), COUNT_EDGES),
            "files_changed_bucket": size_bucket(_count(r["files_changed"]), COUNT_EDGES),
            "status": r["status"], "attempt_no": r["attempt_no"],
            "retries": max(r["task_attempts"] - 1, 0) if r["task_attempts"] else None,
            "retry_reason": r["retry_reason"],
            "accepted": None if r["task_id"] is None else bool(r["accepted"]),
            "duration_ms": r["wall_ms"], "input_tokens": r["input_tokens"],
            "output_tokens": r["output_tokens"], "cache_read_tokens": r["cache_read_tokens"],
            "cache_write_tokens": r["cache_write_tokens"], "cost_usd": r["cost_usd"],
            "cost_source": r["cost_source"], "checks_run": checks[0],
            "checks_passed": checks[1], "checks_source": checks[2],
            "reviewer_score": r["reviewer_score"], "human_score": r["human_score"],
            "rework": bool(r["rework"]),
            # the attempt ran on a profile picked to explore it (in shadow mode only when
            # first fit happened to dispatch the scheduler's choice)
            "explored": None if r["explored"] is None else bool(r["explored"] and r["followed"]),
            # `orch exclude`d: not evidence about the profile; the reason is free text
            "excluded": bool(r["excluded"]),
        }
