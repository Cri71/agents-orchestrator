"""SQLite persistence for runs, tasks and agent attempts (the metrics)."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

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
    score              REAL,                   -- quality 0..1, see set_score()
    score_source       TEXT                    -- reviewer | human | ...
);
CREATE INDEX IF NOT EXISTS idx_tasks_run ON tasks(run_id);
CREATE INDEX IF NOT EXISTS idx_attempts_run ON attempts(run_id);
"""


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
        "permission_denials": "INTEGER DEFAULT 0",
        "model": "TEXT", "model_resolved": "TEXT", "effort": "TEXT", "label": "TEXT",
        "num_turns": "INTEGER", "score": "REAL", "score_source": "TEXT",
    }

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(attempts)")}
        for name, decl in self._ADDED_COLUMNS.items():
            if name not in cols:
                self._exec(f"ALTER TABLE attempts ADD COLUMN {name} {decl}")
        self._exec("CREATE INDEX IF NOT EXISTS idx_attempts_profile "
                   "ON attempts(backend, model_resolved, effort)")

    def close(self) -> None:
        self.conn.close()

    def _exec(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.conn:
            return self.conn.execute(sql, params)

    # runs
    def create_run(self, prompt: str, workdir: str, config: dict[str, Any]) -> int:
        cur = self._exec(
            "INSERT INTO runs (prompt, status, workdir, config_json, created_at) VALUES (?,?,?,?,?)",
            (prompt, "planning", workdir, json.dumps(config, default=str), time.time()),
        )
        return cur.lastrowid

    def update_run(self, run_id: int, **fields: Any) -> None:
        self._update("runs", run_id, fields)

    # tasks
    def create_task(self, run_id: int, key: str, title: str, prompt: str,
                    depends_on: list[str], preferred: str | None) -> int:
        cur = self._exec(
            "INSERT INTO tasks (run_id, key, title, prompt, depends_on, preferred, status) "
            "VALUES (?,?,?,?,?,?,?)",
            (run_id, key, title, prompt, json.dumps(depends_on), preferred, "pending"),
        )
        return cur.lastrowid

    def update_task(self, task_id: int, **fields: Any) -> None:
        self._update("tasks", task_id, fields)

    # attempts
    def start_attempt(self, run_id: int, task_id: int | None, role: str, agent: str,
                      backend: str, model: str | None = None, effort: str | None = None,
                      label: str | None = None) -> int:
        cur = self._exec(
            "INSERT INTO attempts (run_id, task_id, role, agent, backend, model, effort, label,"
            " status, started_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (run_id, task_id, role, agent, backend, model, effort, label, "running", time.time()),
        )
        return cur.lastrowid

    def set_score(self, attempt_id: int, score: float, source: str) -> bool:
        """Record a 0..1 quality score for an attempt. Returns False if no such attempt."""
        if not 0 <= score <= 1:
            raise ValueError("score must be between 0 and 1")
        cur = self._exec("UPDATE attempts SET score = ?, score_source = ? WHERE id = ?",
                         (score, source, attempt_id))
        return cur.rowcount == 1

    def finish_attempt(self, attempt_id: int, **fields: Any) -> None:
        fields.setdefault("finished_at", time.time())
        self._update("attempts", attempt_id, fields)

    def _update(self, table: str, row_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE {table} SET {cols} WHERE id = ?", (*fields.values(), row_id))

    # queries
    def runs(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT r.*, COUNT(a.id) AS n_attempts,
                      COALESCE(SUM(a.input_tokens + a.cache_read_tokens + a.cache_write_tokens), 0) AS in_tok,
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
                       SUM(input_tokens + cache_read_tokens + cache_write_tokens) AS in_tok,
                       SUM(output_tokens) AS out_tok,
                       SUM(cost_usd) AS cost,
                       AVG(score) AS avg_score, COUNT(score) AS n_scored
                FROM attempts {where}
                GROUP BY backend, COALESCE(model_resolved, model), effort, role
                ORDER BY role DESC, backend, model, effort""",
            params,
        ).fetchall()

    def agent_stats(self, run_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT agent, MAX(label) AS label, COUNT(*) AS n, SUM(status = 'ok') AS ok,
                      SUM(wall_ms) AS busy_ms,
                      SUM(input_tokens + cache_read_tokens + cache_write_tokens) AS in_tok,
                      SUM(output_tokens) AS out_tok, SUM(cost_usd) AS cost,
                      AVG(score) AS avg_score
               FROM attempts WHERE run_id = ? GROUP BY agent ORDER BY agent""",
            (run_id,),
        ).fetchall()
