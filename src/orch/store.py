"""SQLite persistence for runs, tasks and agent attempts (the metrics)."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


def in_tokens_sql(alias: str = "") -> str:
    """Input tokens counted once: Codex reports cached reads and cache writes inside
    input_tokens, Claude reports them beside it."""
    p = f"{alias}." if alias else ""
    return (f"({p}input_tokens + CASE WHEN {p}backend = 'codex' THEN 0 "
            f"ELSE {p}cache_read_tokens + {p}cache_write_tokens END)")


def tokens_sql(alias: str = "") -> str:
    p = f"{alias}." if alias else ""
    return f"({in_tokens_sql(alias)} + {p}output_tokens)"


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt        TEXT NOT NULL,
    status        TEXT NOT NULL,
    workdir       TEXT,
    config_json   TEXT,
    final_output  TEXT,
    created_at    REAL NOT NULL,
    finished_at   REAL
);
CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES runs(id),
    key           TEXT NOT NULL,
    title         TEXT NOT NULL,
    prompt        TEXT NOT NULL,
    depends_on    TEXT NOT NULL DEFAULT '[]',
    preferred     TEXT,
    status        TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    output        TEXT,
    started_at    REAL,
    finished_at   REAL,
    UNIQUE (run_id, key)
);
CREATE TABLE IF NOT EXISTS attempts (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             INTEGER NOT NULL REFERENCES runs(id),
    task_id            INTEGER REFERENCES tasks(id),
    role               TEXT NOT NULL,          -- planner | worker | reviewer
    agent              TEXT NOT NULL,          -- slot name, e.g. agent-3
    backend            TEXT NOT NULL,          -- claude | codex
    model              TEXT,                   -- model requested (NULL = CLI default)
    model_resolved     TEXT,                   -- model the CLI reported using
    effort             TEXT,                   -- reasoning effort (NULL = CLI default)
    label              TEXT,                   -- display name, e.g. "Claude Opus 5.5 Low"
    status             TEXT NOT NULL,          -- running | ok | failed | timeout | stalled | cancelled
    started_at         REAL NOT NULL,
    finished_at        REAL,
    wall_ms            INTEGER,
    input_tokens       INTEGER DEFAULT 0,
    output_tokens      INTEGER DEFAULT 0,
    cache_read_tokens  INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    cost_usd           REAL,
    exit_code          INTEGER,
    session_id         TEXT,
    error              TEXT,
    permission_denials INTEGER DEFAULT 0,    -- tool calls refused for lack of approval
    num_turns          INTEGER,                -- agent turns, when the CLI reports them
    score              REAL,                   -- legacy, no longer written: see reviewer_score, human_score
    score_source       TEXT                    -- legacy, no longer written
);
CREATE INDEX IF NOT EXISTS idx_tasks_run ON tasks(run_id);
CREATE INDEX IF NOT EXISTS idx_attempts_run ON attempts(run_id);
CREATE TABLE IF NOT EXISTS attempt_skills (
    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    skill      TEXT NOT NULL,
    at         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempt_skills ON attempt_skills(attempt_id);
CREATE TABLE IF NOT EXISTS benches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    suite          TEXT NOT NULL,
    orch_commit    TEXT,           -- orch's own git commit
    prompts_hash   TEXT,           -- hash of src/orch/prompts/*
    grader_profile TEXT,
    configs_json   TEXT,           -- the configs compared
    repeats        INTEGER,
    created_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bench_results (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bench_id    INTEGER NOT NULL REFERENCES benches(id),
    suite       TEXT NOT NULL,
    case_id     TEXT NOT NULL,
    config      TEXT NOT NULL,
    repeat_no   INTEGER NOT NULL,
    run_id      INTEGER REFERENCES runs(id),
    checks_json TEXT,      -- per hidden check: command, passed, exit code
    rubric_json TEXT,      -- per line: pass, reason
    rules_json  TEXT,      -- per must_not rule: pass, reason
    score       REAL,      -- NULL when the grader failed
    passed      INTEGER,
    wall_ms     INTEGER,
    cost_usd    REAL,
    created_at  REAL NOT NULL,
    case_hash   TEXT,      -- sha256 prefix of the case file the run was graded on
    hidden_hash TEXT       -- sha256 prefix of its hidden files
);
CREATE TABLE IF NOT EXISTS checks (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              INTEGER NOT NULL REFERENCES runs(id),
    attempt_id          INTEGER REFERENCES attempts(id),  -- NULL for the run-level check
    kind                TEXT NOT NULL,                     -- test | build | lint | custom
    command             TEXT NOT NULL,
    exit_code           INTEGER,
    passed              INTEGER NOT NULL,
    wall_ms             INTEGER,
    concurrent_attempts INTEGER NOT NULL DEFAULT 0,        -- other workers running at the time
    output_tail         TEXT,
    created_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checks_attempt ON checks(attempt_id);
CREATE TABLE IF NOT EXISTS run_metrics (
    run_id                INTEGER PRIMARY KEY REFERENCES runs(id),
    slots                 INTEGER,
    wall_ms               INTEGER,
    plan_ms               INTEGER,
    review_ms             INTEGER,
    check_ms              INTEGER,
    makespan_ms           INTEGER,
    critical_path_ms      INTEGER,
    pred_critical_path_ms INTEGER,
    schedule_overhead_ms  INTEGER,
    retry_ms              INTEGER,
    critical_chain        TEXT,      -- JSON list of task keys
    bottleneck_task_id    INTEGER REFERENCES tasks(id),
    utilization           REAL,
    parallelism           REAL,
    max_parallelism       REAL,
    tasks                 INTEGER,
    tasks_done            INTEGER,
    retries               INTEGER,
    reworks               INTEGER,
    total_cost            REAL,
    total_tokens          INTEGER,
    cost_estimated        INTEGER,
    avg_quality           REAL,
    unscored              INTEGER,
    final_check_passed    INTEGER
);
"""

# one definition of "how good is this profile at this kind of task", read by `orch stats`
# and later by the scheduler. Recreated on every start (see _migrate).
TASK_OUTCOMES_VIEW = f"""
CREATE VIEW task_outcomes AS
SELECT t.id AS task_id, t.run_id, r.mode, r.topology, t.type, t.difficulty, t.depth,
       acc.backend, COALESCE(acc.model_resolved, acc.model) AS model, acc.effort,
       t.status = 'done' AS done,
       COUNT(a.id) AS attempts,
       SUM(a.wall_ms) AS busy_ms,
       SUM({tokens_sql('a')}) AS tokens,
       SUM(a.cost_usd) AS cost,
       SUM(a.cost_usd IS NULL) AS cost_unknown_attempts,
       CASE WHEN t.status = 'done'
            THEN COALESCE(acc.human_score, acc.reviewer_score)
            ELSE 0 END AS quality,
       t.status != 'done' OR COALESCE(acc.human_score, acc.reviewer_score) IS NOT NULL AS scored,
       acc.rework
FROM tasks t
JOIN runs r ON r.id = t.run_id
LEFT JOIN attempts a ON a.task_id = t.id AND a.role = 'worker'
LEFT JOIN attempts acc ON acc.id = COALESCE(
    t.accepted_attempt_id,
    (SELECT id FROM attempts WHERE task_id = t.id AND role = 'worker' ORDER BY id DESC LIMIT 1))
GROUP BY t.id
"""


def _check_score(score: float) -> None:
    if not 0 <= score <= 1:
        raise ValueError("score must be between 0 and 1")


class Store:
    def __init__(self, path: Path | str):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()

    # columns added after the first release, so older databases get them too
    _ADDED_COLUMNS = {
        "bench_results": {"case_hash": "TEXT", "hidden_hash": "TEXT"},
        "attempts": {
            "permission_denials": "INTEGER DEFAULT 0",
            "model": "TEXT", "model_resolved": "TEXT", "effort": "TEXT", "label": "TEXT",
            "num_turns": "INTEGER", "score": "REAL", "score_source": "TEXT",
            "attempt_no": "INTEGER", "retry_reason": "TEXT", "ready_at": "REAL",
            "cost_source": "TEXT",
            "reviewer_score": "REAL", "reviewer_attempt_id": "INTEGER",
            "human_score": "REAL", "human_note": "TEXT", "human_rated_at": "REAL",
            "rework": "INTEGER DEFAULT 0", "rework_source": "TEXT", "rework_note": "TEXT",
            "worktree": "TEXT", "result_json": "TEXT", "files_changed": "TEXT",
            "merge_status": "TEXT",
            "pred_ms": "INTEGER", "pred_tokens": "INTEGER", "pred_cost": "REAL",
            "pred_quality": "REAL", "rank_ms": "INTEGER", "slack_ms": "INTEGER",
            "sched_json": "TEXT", "pred_source": "TEXT",
            # set by `orch exclude`: the attempt says nothing about its profile (e.g. an
            # orch bug made it fail), so local history and orch_trainer skip it
            "excluded_reason": "TEXT",
        },
        "runs": {
            "orch_commit": "TEXT", "topology": "TEXT", "base_commit": "TEXT",
            "bench_id": "INTEGER", "workspace": "TEXT", "result_branch": "TEXT",
            "topology_reason": "TEXT", "mode": "TEXT",
            "orch_version": "TEXT", "cli_versions": "TEXT", "prompts_hash": "TEXT",
            "predictions": "TEXT",  # JSON: which predictions file was the prior
            "budget_stop": "TEXT",  # --max-cost stopped dispatch: what was skipped and why
            # what --permissions meant for this run (config.PERMISSION_PROFILES)
            "permission_profile": "TEXT",
            # JSON: a solo run's agent picked by the mode (bench `route`): the choice and
            # every candidate's predictions
            "solo_pick": "TEXT",
        },
        "tasks": {
            "type": "TEXT", "difficulty": "TEXT", "accepted_attempt_id": "INTEGER",
            "files": "TEXT DEFAULT '[]'", "interface": "TEXT", "depth": "INTEGER",
            "on_critical_path": "INTEGER", "merged_from": "TEXT",
        },
    }

    def _migrate(self) -> None:
        added_now: set[str] = set()
        for table, added in self._ADDED_COLUMNS.items():
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in added.items():
                if name not in cols:
                    self._exec(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    added_now.add(f"{table}.{name}")
        if "attempts.reviewer_score" in added_now:
            # scores used to share one column; a human score overwrote the reviewer's,
            # so those rows can only become human-only
            self._exec("UPDATE attempts SET reviewer_score = score WHERE score_source = 'reviewer'")
            self._exec("UPDATE attempts SET human_score = score WHERE score_source = 'human'")
        run_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(runs)")}
        if "runs.permission_profile" in added_now and "config_json" in run_cols:
            # `edit` used to give Claude no shell while Codex had a sandboxed one
            self._exec("""UPDATE runs SET permission_profile = CASE
                              json_extract(config_json, '$.permissions')
                              WHEN 'edit' THEN 'edit-asymmetric' WHEN 'commands' THEN 'commands' END""")
        # indexes on added columns go here, after the ALTERs (see the roadmap's schema notes)
        self._exec("CREATE INDEX IF NOT EXISTS idx_attempts_profile "
                   "ON attempts(backend, model_resolved, effort)")
        self._exec("CREATE INDEX IF NOT EXISTS idx_tasks_type ON tasks(type, difficulty)")
        # bench hidden checks used to live only in bench_results: copy them into checks
        # (kind 'hidden', run level) once per run, so they are the run's outcome label
        self._exec("""INSERT INTO checks (run_id, attempt_id, kind, command, exit_code, passed,
                                          wall_ms, concurrent_attempts, output_tail, created_at)
                      SELECT br.run_id, NULL, 'hidden', json_extract(j.value, '$.command'),
                             json_extract(j.value, '$.exit_code'),
                             COALESCE(json_extract(j.value, '$.passed'), 0),
                             json_extract(j.value, '$.wall_ms'), 0,
                             json_extract(j.value, '$.output_tail'), br.created_at
                      FROM bench_results br, json_each(br.checks_json) j
                      WHERE br.run_id IS NOT NULL AND NOT EXISTS (
                          SELECT 1 FROM checks c WHERE c.run_id = br.run_id AND c.kind = 'hidden')""")
        with self.conn:
            self.conn.execute("DROP VIEW IF EXISTS task_outcomes")
            self.conn.execute(TASK_OUTCOMES_VIEW)

    def close(self) -> None:
        self.conn.close()

    def _exec(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.conn:
            return self.conn.execute(sql, params)

    # runs
    def create_run(self, prompt: str, workdir: str, config: dict[str, Any], **extra: Any) -> int:
        """`extra` sets further run columns, e.g. topology or base_commit."""
        fields = {"prompt": prompt, "status": "planning", "workdir": workdir,
                  "config_json": json.dumps(config, default=str), "created_at": time.time(),
                  **extra}
        return self._insert("runs", fields)

    def update_run(self, run_id: int, **fields: Any) -> None:
        self._update("runs", run_id, fields)

    # tasks
    def create_task(self, run_id: int, key: str, title: str, prompt: str,
                    depends_on: list[str], preferred: str | None, **extra: Any) -> int:
        return self._insert("tasks", {"run_id": run_id, "key": key, "title": title,
                                      "prompt": prompt, "depends_on": json.dumps(depends_on),
                                      "preferred": preferred, "status": "pending", **extra})

    def update_task(self, task_id: int, **fields: Any) -> None:
        self._update("tasks", task_id, fields)

    # attempts
    def start_attempt(self, run_id: int, task_id: int | None, role: str, agent: str,
                      backend: str, model: str | None = None, effort: str | None = None,
                      label: str | None = None, **extra: Any) -> int:
        """`extra` sets further columns, e.g. attempt_no or ready_at."""
        return self._insert("attempts", {
            "run_id": run_id, "task_id": task_id, "role": role, "agent": agent,
            "backend": backend, "model": model, "effort": effort, "label": label,
            "status": "running", "started_at": time.time(), **extra})

    def set_reviewer_score(self, attempt_id: int, score: float,
                           reviewer_attempt_id: int | None) -> bool:
        _check_score(score)
        cur = self._exec("UPDATE attempts SET reviewer_score = ?, reviewer_attempt_id = ? "
                         "WHERE id = ?", (score, reviewer_attempt_id, attempt_id))
        return cur.rowcount == 1

    def set_human_score(self, attempt_id: int, score: float, note: str | None = None) -> bool:
        """Your own 0..1 score; the reviewer's score is kept. False if no such attempt."""
        _check_score(score)
        cur = self._exec("UPDATE attempts SET human_score = ?, human_note = ?, human_rated_at = ?"
                         " WHERE id = ?", (score, note, time.time(), attempt_id))
        return cur.rowcount == 1

    def set_rework(self, attempt_id: int, source: str, note: str | None = None) -> bool:
        cur = self._exec("UPDATE attempts SET rework = 1, rework_source = ?, rework_note = ? "
                         "WHERE id = ?", (source, note, attempt_id))
        return cur.rowcount == 1

    def set_excluded(self, attempt_id: int, reason: str | None) -> bool:
        """Exclude an attempt from local history (reason None includes it again)."""
        cur = self._exec("UPDATE attempts SET excluded_reason = ? WHERE id = ?",
                         (reason, attempt_id))
        return cur.rowcount == 1

    def add_check(self, run_id: int, attempt_id: int | None, result, concurrent: int = 0) -> int:
        return self._insert("checks", {
            "run_id": run_id, "attempt_id": attempt_id, "kind": result.kind,
            "command": result.command, "exit_code": result.exit_code,
            "passed": int(result.passed), "wall_ms": result.wall_ms,
            "concurrent_attempts": concurrent, "output_tail": result.output_tail,
            "created_at": time.time()})

    def checks(self, run_id: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM checks WHERE run_id = ? ORDER BY id",
                                 (run_id,)).fetchall()

    def save_run_metrics(self, run_id: int, metrics: dict[str, Any]) -> None:
        fields = {"run_id": run_id, **metrics}
        cols = ", ".join(fields)
        marks = ", ".join("?" * len(fields))
        self._exec(f"INSERT OR REPLACE INTO run_metrics ({cols}) VALUES ({marks})",
                   tuple(fields.values()))

    def run_metrics(self, run_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM run_metrics WHERE run_id = ?",
                                 (run_id,)).fetchone()

    def prediction_rows(self) -> list[sqlite3.Row]:
        """Worker attempts that stored a prediction, for predicted-vs-actual reports."""
        return self.conn.execute(
            f"""SELECT a.backend, COALESCE(a.model_resolved, a.model) AS model, a.effort,
                      t.type, a.wall_ms, a.pred_ms,
                      {tokens_sql('a')} AS tokens, a.pred_tokens,
                      json_extract(a.sched_json, '$.choice') AS would_pick, a.agent,
                      a.pred_source
               FROM attempts a JOIN tasks t ON t.id = a.task_id
               WHERE a.role = 'worker' AND a.pred_ms IS NOT NULL
                 AND a.status NOT IN ('running', 'cancelled')""").fetchall()

    def mode_rows(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT r.mode, m.* FROM run_metrics m JOIN runs r ON r.id = m.run_id
               ORDER BY r.mode""").fetchall()

    def outcome_stats(self) -> list[sqlite3.Row]:
        """Per task type, difficulty and profile, from the task_outcomes view."""
        return self.conn.execute(
            """SELECT type, difficulty, backend, model, effort, COUNT(*) AS n,
                      AVG(done) AS done_rate, AVG(attempts) AS avg_attempts,
                      AVG(busy_ms) AS avg_busy_ms, SUM(cost) AS cost,
                      SUM(cost_unknown_attempts) AS cost_unknown,
                      AVG(CASE WHEN scored THEN quality END) AS avg_quality,
                      SUM(scored) AS n_scored,
                      SUM(CASE WHEN scored THEN quality END) AS sum_quality,
                      SUM(CASE WHEN scored AND cost_unknown_attempts = 0 THEN cost END) AS scored_cost,
                      SUM(CASE WHEN scored AND cost_unknown_attempts = 0 THEN quality END)
                          AS costed_quality,
                      SUM(CASE WHEN scored THEN busy_ms END) AS scored_ms
               FROM task_outcomes
               GROUP BY type, difficulty, backend, model, effort
               ORDER BY type, difficulty, avg_quality DESC""").fetchall()

    def finish_attempt(self, attempt_id: int, **fields: Any) -> None:
        fields.setdefault("finished_at", time.time())
        self._update("attempts", attempt_id, fields)

    def update_attempt(self, attempt_id: int, **fields: Any) -> None:
        self._update("attempts", attempt_id, fields)

    def add_skills(self, attempt_id: int, skills: list[tuple[str, float]]) -> None:
        if skills:
            with self.conn:
                self.conn.executemany(
                    "INSERT INTO attempt_skills (attempt_id, skill, at) VALUES (?,?,?)",
                    [(attempt_id, name, at) for name, at in skills])

    def skills(self, run_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT s.* FROM attempt_skills s JOIN attempts a ON a.id = s.attempt_id
               WHERE a.run_id = ? ORDER BY s.at""", (run_id,)).fetchall()

    # benches
    def create_bench(self, **fields: Any) -> int:
        return self._insert("benches", {"created_at": time.time(), **fields})

    def add_bench_result(self, **fields: Any) -> int:
        return self._insert("bench_results", {"created_at": time.time(), **fields})

    def bench(self, suite: str, bench_id: int | None = None) -> sqlite3.Row | None:
        if bench_id is not None:
            return self.conn.execute("SELECT * FROM benches WHERE id = ? AND suite = ?",
                                     (bench_id, suite)).fetchone()
        return self.conn.execute("SELECT * FROM benches WHERE suite = ? ORDER BY id DESC LIMIT 1",
                                 (suite,)).fetchone()

    def bench_results(self, bench_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM bench_results WHERE bench_id = ? ORDER BY case_id, config, repeat_no",
            (bench_id,)).fetchall()

    def run_cost(self, run_id: int, exclude_roles: tuple[str, ...] = ()) -> float | None:
        marks = ",".join("?" * len(exclude_roles)) or "''"
        return self.conn.execute(
            f"SELECT SUM(cost_usd) FROM attempts WHERE run_id = ? AND role NOT IN ({marks})",
            (run_id, *exclude_roles)).fetchone()[0]

    def _insert(self, table: str, fields: dict[str, Any]) -> int:
        cols = ", ".join(fields)
        marks = ", ".join("?" * len(fields))
        return self._exec(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                          tuple(fields.values())).lastrowid

    def _update(self, table: str, row_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE {table} SET {cols} WHERE id = ?", (*fields.values(), row_id))

    # queries
    def runs(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            f"""SELECT r.*, COUNT(a.id) AS n_attempts,
                      COALESCE(SUM({in_tokens_sql('a')}), 0) AS in_tok,
                      COALESCE(SUM(a.output_tokens), 0) AS out_tok,
                      SUM(a.cost_usd) AS cost
               FROM runs r LEFT JOIN attempts a ON a.run_id = r.id
               GROUP BY r.id ORDER BY r.id DESC LIMIT ?""",
            (limit,),
        ).fetchall()

    def run(self, run_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

    def tasks(self, run_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tasks WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()

    def attempts(self, run_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT a.*, t.key AS task_key FROM attempts a
               LEFT JOIN tasks t ON t.id = a.task_id
               WHERE a.run_id = ? ORDER BY a.id""",
            (run_id,),
        ).fetchall()

    def profile_stats(self, run_id: int | None = None) -> list[sqlite3.Row]:
        """Per backend, model, effort and role: the numbers for choosing models."""
        where, params = ("WHERE run_id = ?", (run_id,)) if run_id else ("", ())
        return self.conn.execute(
            f"""SELECT backend, COALESCE(model_resolved, model) AS model, effort, role,
                       MAX(label) AS label, COUNT(*) AS n,
                       SUM(status = 'ok') AS ok,
                       AVG(wall_ms) AS avg_ms,
                       SUM({in_tokens_sql()}) AS in_tok,
                       SUM(output_tokens) AS out_tok,
                       SUM(cost_usd) AS cost,
                       AVG(COALESCE(human_score, reviewer_score)) AS avg_score,
                       COUNT(COALESCE(human_score, reviewer_score)) AS n_scored
                FROM attempts {where}
                GROUP BY backend, COALESCE(model_resolved, model), effort, role
                ORDER BY role DESC, backend, model, effort""",
            params,
        ).fetchall()

    def agent_stats(self, run_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            f"""SELECT agent, MAX(label) AS label, COUNT(*) AS n, SUM(status = 'ok') AS ok,
                      SUM(wall_ms) AS busy_ms,
                      SUM({in_tokens_sql()}) AS in_tok,
                      SUM(output_tokens) AS out_tok, SUM(cost_usd) AS cost,
                      AVG(COALESCE(human_score, reviewer_score)) AS avg_score
               FROM attempts WHERE run_id = ? GROUP BY agent ORDER BY agent""",
            (run_id,),
        ).fetchall()
