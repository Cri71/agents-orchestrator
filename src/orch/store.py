"""SQLite persistence for runs, tasks and agent attempts (the metrics)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from .evidence_schema import SCOPED_EVIDENCE_VERSION, V5

if TYPE_CHECKING:
    from .registry import Registry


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

# one row per task: the first dispatch's prediction next to what the task actually took.
# Every attempt's own prediction stays on attempts (pred_*), retries included.
TASK_ROWS_VIEW = f"""
CREATE VIEW task_rows AS
SELECT t.id AS task_id, t.run_id, t.type, t.difficulty, t.size, t.tags_source, t.depth,
       t.on_critical_path, t.execution_span_ms,
       acc.backend, COALESCE(acc.model_resolved, acc.model) AS model, acc.effort,
       first.pred_ms AS first_pred_ms, first.pred_tokens AS first_pred_tokens,
       first.pred_cost AS first_pred_cost, first.pred_success AS first_pred_success,
       first.pred_source AS first_pred_source,
       first.queue_wait_ms,
       (SELECT SUM(a.wall_ms) FROM attempts a
        WHERE a.task_id = t.id AND a.role = 'worker') AS busy_ms,
       (SELECT SUM({tokens_sql('a')}) FROM attempts a
        WHERE a.task_id = t.id AND a.role = 'worker') AS tokens,
       (SELECT SUM(a.cost_usd) FROM attempts a
        WHERE a.task_id = t.id AND a.role = 'worker') AS cost,
       (SELECT SUM(a.cost_usd IS NULL) FROM attempts a
        WHERE a.task_id = t.id AND a.role = 'worker') AS cost_unknown_attempts,
       CASE WHEN t.status = 'done' THEN CAST(ROUND((acc.finished_at - first.started_at) * 1000)
                                             AS INTEGER) END AS span_ms,
       (SELECT COUNT(*) FROM attempts a WHERE a.task_id = t.id AND a.role = 'worker') AS attempts,
       MAX((SELECT COUNT(*) FROM attempts a
            WHERE a.task_id = t.id AND a.role = 'worker') - 1, 0) AS retries,
       acc.rework, t.status = 'done' AS done, acc.excluded_reason IS NOT NULL AS excluded,
       acc.lines_added, acc.lines_removed, acc.files_changed_n,
       (SELECT COUNT(*) FROM checks c WHERE c.attempt_id = acc.id) AS checks_run,
       (SELECT MIN(c.passed) FROM checks c WHERE c.attempt_id = acc.id) AS checks_passed,
       acc.reviewer_score, acc.human_score
FROM tasks t
LEFT JOIN attempts first ON first.id = (
    SELECT id FROM attempts WHERE task_id = t.id AND role = 'worker' ORDER BY id LIMIT 1)
LEFT JOIN attempts acc ON acc.id = COALESCE(
    t.accepted_attempt_id,
    (SELECT id FROM attempts WHERE task_id = t.id AND role = 'worker' ORDER BY id DESC LIMIT 1))
"""

VIEWS = {"task_outcomes": TASK_OUTCOMES_VIEW, "task_rows": TASK_ROWS_VIEW}

# The DB schema version (PRAGMA user_version), a contract: docs/db-schema.md. v1 is the
# schema before versioning (Store._migrate). Each later step only adds tables, columns,
# indexes or backfills, runs once in one transaction, and is listed in docs/db-schema.md.
EXECUTION_SCHEMA_VERSIONS = (4, 5)
SCHEMA_VERSION = 5

_V2 = (
    # planner-assigned size of the change, and who assigned type/difficulty/size
    "ALTER TABLE tasks ADD COLUMN size TEXT",
    "ALTER TABLE tasks ADD COLUMN tags_source TEXT",
    # the rest of each attempt's dispatch-time prediction
    "ALTER TABLE attempts ADD COLUMN pred_success REAL",
    "ALTER TABLE attempts ADD COLUMN pred_quality_se REAL",
    "ALTER TABLE attempts ADD COLUMN pred_n INTEGER",
    "ALTER TABLE attempts ADD COLUMN pred_w REAL",
    # ready (dependencies done, or the previous try failed) to started
    "ALTER TABLE attempts ADD COLUMN queue_wait_ms INTEGER",
    # actual size of the attempt's diff
    "ALTER TABLE attempts ADD COLUMN lines_added INTEGER",
    "ALTER TABLE attempts ADD COLUMN lines_removed INTEGER",
    "ALTER TABLE attempts ADD COLUMN files_changed_n INTEGER",
    "ALTER TABLE run_metrics ADD COLUMN queue_wait_mean_ms INTEGER",
    "ALTER TABLE run_metrics ADD COLUMN queue_wait_max_ms INTEGER",
    # your rating of the whole run's result (`orch rate` rates attempts)
    "ALTER TABLE runs ADD COLUMN human_score REAL",
    "ALTER TABLE runs ADD COLUMN human_note TEXT",
    "ALTER TABLE runs ADD COLUMN human_rated_at REAL",
    # which comparable group of benches this one belongs to
    "ALTER TABLE benches ADD COLUMN cohort TEXT",
    "CREATE INDEX IF NOT EXISTS idx_tasks_size ON tasks(type, size)",
    # backfills from what v1 recorded
    """UPDATE tasks SET tags_source = (
           SELECT CASE r.topology WHEN 'solo' THEN 'tagger' WHEN 'fanout' THEN 'planner' END
           FROM runs r WHERE r.id = tasks.run_id)
       WHERE type IS NOT NULL OR difficulty IS NOT NULL""",
    """UPDATE attempts SET queue_wait_ms = MAX(CAST(ROUND((started_at - ready_at) * 1000)
                                                    AS INTEGER), 0)
       WHERE role = 'worker' AND ready_at IS NOT NULL""",
    """UPDATE attempts SET files_changed_n = json_array_length(files_changed)
       WHERE json_valid(files_changed) AND json_type(files_changed) = 'array'""",
    """UPDATE run_metrics SET
           queue_wait_mean_ms = (SELECT CAST(ROUND(AVG(a.queue_wait_ms)) AS INTEGER)
                                 FROM attempts a WHERE a.run_id = run_metrics.run_id
                                 AND a.role = 'worker'),
           queue_wait_max_ms = (SELECT MAX(a.queue_wait_ms) FROM attempts a
                                WHERE a.run_id = run_metrics.run_id AND a.role = 'worker')""",
    "UPDATE benches SET cohort = 'through-round-d'",
)

# Execution boundaries were not stored previously. No guessed historical backfill.
_V3 = (
    "ALTER TABLE runs ADD COLUMN execution_started_at REAL",
    "ALTER TABLE runs ADD COLUMN execution_finished_at REAL",
    "ALTER TABLE tasks ADD COLUMN execution_span_ms INTEGER",
    "ALTER TABLE attempts ADD COLUMN execution_started_at REAL",
    "ALTER TABLE attempts ADD COLUMN execution_finished_at REAL",
    "ALTER TABLE attempts ADD COLUMN execution_span_ms INTEGER",
    "ALTER TABLE run_metrics ADD COLUMN execution_makespan_ms INTEGER",
    "ALTER TABLE run_metrics ADD COLUMN execution_parallelism REAL",
    "ALTER TABLE run_metrics ADD COLUMN execution_utilization REAL",
)

_V4 = (
    """CREATE TABLE model_registry_snapshots (
        id INTEGER PRIMARY KEY,
        content_hash TEXT NOT NULL UNIQUE,
        payload_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE routing_decisions (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        task_id INTEGER REFERENCES tasks(id),
        role TEXT NOT NULL,
        sequence_no INTEGER NOT NULL,
        created_at REAL NOT NULL,
        decision_json TEXT NOT NULL,
        UNIQUE(run_id, sequence_no)
    )""",
    "ALTER TABLE runs ADD COLUMN registry_snapshot_id INTEGER REFERENCES model_registry_snapshots(id)",
    "ALTER TABLE attempts ADD COLUMN routing_decision_id INTEGER REFERENCES routing_decisions(id)",
    "CREATE UNIQUE INDEX idx_attempts_routing ON attempts(routing_decision_id)",
)

MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = ((2, _V2), (3, _V3), (4, _V4), (5, V5))


def exploration_run(config: dict, registry_hash: str | None, task_id: int | None) -> dict:
    binding = config.get("_exploration_shadow_run", config.get("exploration_shadow_run", {}))
    evidence = config.get("_evidence_collection", {})
    return {**{key: binding[key] for key in ("execution_uid", "policy_sha256", "allow_profiles") if key in binding},
            "task_binding": binding.get("task_bindings", {}).get(str(task_id)),
            "source": evidence.get("source"), "registry_hash": registry_hash,
            **({"execution_uid": evidence["uid"]} if evidence.get("uid") else {})}


def _check_score(score: float) -> None:
    if not 0 <= score <= 1:
        raise ValueError("score must be between 0 and 1")


class SchemaTooNew(RuntimeError):
    """The database was written by a newer orch than this one."""


def file_identity(path: Path) -> tuple[int, int]:
    try:
        info = path.lstat()
    except OSError as exc:
        raise sqlite3.OperationalError("unable to open database file") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Store path must be a regular, unaliased file")
    return info.st_dev, info.st_ino


class StorePathChanged(sqlite3.OperationalError):
    """A multi-step operation lost the Store it opened."""


def require_store_identity(path: Path, expected: tuple[int, int]) -> None:
    if file_identity(path) != expected:
        raise StorePathChanged("destination changed during ingestion")


def connect_existing(path: Path, *, read_only: bool, timeout: float = 5.0) -> sqlite3.Connection:
    identity = file_identity(path)
    mode = "ro" if read_only else "rw"
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=timeout)
    try:
        if file_identity(path) != identity:
            raise ValueError("Store path changed during open")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn
    except BaseException:
        conn.close()
        raise


def validate_database(conn: sqlite3.Connection) -> None:
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise ValueError("SQLite integrity check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign-key check failed")


def validate_evidence_schema(conn: sqlite3.Connection) -> None:
    expected = {sql.split()[2]: " ".join(sql.split()) for sql in V5}
    actual = {name: " ".join(sql.split()) for name, sql in conn.execute(
        """SELECT name, sql FROM sqlite_schema
           WHERE name IN (?, ?, ?, ?)""", tuple(expected))}
    if actual != expected:
        raise ValueError("Schema v5 evidence definitions do not match the migration")


def inspect_database(conn: sqlite3.Connection) -> dict:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if not 0 <= version <= SCOPED_EVIDENCE_VERSION:
        raise ValueError(f"unsupported Store schema version {version}")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = set() if version == 0 else {
        "runs", "tasks", "attempts", "attempt_skills", "benches", "bench_results", "checks", "run_metrics",
    }
    if version >= 4:
        required.update(("model_registry_snapshots", "routing_decisions"))
    if version >= 5:
        validate_evidence_schema(conn)
        from .evidence_scope import store_scope
        store_scope(conn)
    if version == 0 and not tables.intersection(("runs", "attempts")):
        raise ValueError("database is not an unversioned Orch Store")
    if required - tables:
        raise ValueError("Store schema is missing required tables")
    if version >= 4:
        for sql in (
            "SELECT registry_snapshot_id, execution_started_at, human_score FROM runs LIMIT 0",
            "SELECT routing_decision_id, execution_span_ms, pred_success FROM attempts LIMIT 0",
            "SELECT run_id, sequence_no FROM routing_decisions LIMIT 0",
            "SELECT content_hash, payload_json FROM model_registry_snapshots LIMIT 0",
            "SELECT type, size, execution_span_ms FROM tasks LIMIT 0",
            "SELECT execution_makespan_ms, queue_wait_mean_ms FROM run_metrics LIMIT 0",
        ):
            conn.execute(sql)
    if version < 5 and tables & {"evidence_observations", "evidence_acceptance"}:
        raise ValueError("Store has evidence tables without their schema version")
    validate_database(conn)
    return {"schema_version": version, "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
            "integrity": "ok", "migration": "current" if version == SCHEMA_VERSION else "ready"}


def backup_database(source: sqlite3.Connection, dest: Path) -> None:
    """Validate a consistent snapshot, then publish without replacing an existing file."""
    if dest.parent.absolute() != dest.parent.resolve():
        raise ValueError("backup destination directory must be a canonical, link-free path")
    if os.path.lexists(dest):
        raise FileExistsError(dest)
    with NamedTemporaryFile(dir=dest.parent, prefix=".orch-backup-", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with closing(sqlite3.connect(temporary)) as out:
            source.backup(out)
            out.execute("PRAGMA journal_mode=DELETE")
            validate_database(out)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.link(temporary, dest)
        fd = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink()


class Store:
    def __init__(self, path: Path | str, read_only_if_newer: bool = False, *,
                 read_only: bool = False, migrate_evidence: bool = True,
                 existing_only: bool = False):
        """Open and initialize a Store. The runtime defers v5 for existing databases.

        Read-only opens never create or migrate. An explicit migration uses
        existing_only to forbid accidentally creating a new database.
        """
        path = Path(path)
        identity = file_identity(path) if existing_only else None
        if existing_only:
            path = path.resolve()
        if read_only:
            self._open_read_only(path)
            return
        memory = str(path) == ":memory:"
        if not memory and not existing_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = (connect_existing(path, read_only=False) if existing_only
                     else sqlite3.connect(str(path)))
        self.conn.row_factory = sqlite3.Row
        self.read_only = False
        self.migration_backup: Path | None = None
        try:
            self._initialize(path, memory, migrate_evidence, existing_only, identity)
            if self.schema_version() >= 5:
                self.conn.execute("PRAGMA foreign_keys=ON")
        except SchemaTooNew:
            self.close()
            if not read_only_if_newer:
                raise
            self._open_read_only(path)
        except BaseException:
            self.close()
            raise

    def _initialize(self, path, memory, migrate_evidence, existing_only, identity):
        self._check_version()
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            version = self._check_version()
            if identity is not None and file_identity(path) != identity:
                raise ValueError("Store path changed before migration")
            objects = {row[0] for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
            existing = "runs" in objects or version == 0 and "attempts" in objects
            if not existing and (objects or version != 0 or existing_only):
                raise ValueError("database is not an Orch Store")
            target_version = min(SCHEMA_VERSION, 4) if existing and not migrate_evidence else SCHEMA_VERSION
            if existing and version < target_version and not memory:
                inspect_database(self.conn)
                self.migration_backup = self._backup(path, version)
                if identity is not None and file_identity(path) != identity:
                    raise ValueError("Store path changed during migration backup")
            if existing_only and version >= target_version:
                inspect_database(self.conn)
                return
            # Execute individually so the initial DDL and all version steps roll back together.
            for sql in SCHEMA.split(";"):
                if sql.strip():
                    self.conn.execute(sql)
            if version < 1:
                self._migrate()
            for target, statements in MIGRATIONS:
                if version < target <= target_version:
                    for sql in statements:
                        self.conn.execute(sql)
            for name, sql in VIEWS.items():
                self.conn.execute(f"DROP VIEW IF EXISTS {name}")
                self.conn.execute(sql)
            if version < target_version:
                if target_version >= 5:
                    validate_evidence_schema(self.conn)
                if existing:
                    validate_database(self.conn)
                self.conn.execute(f"PRAGMA user_version = {target_version}")
        # Explicit on-disk upgrades preserve the source's journal configuration.
        if not existing_only:
            self.conn.execute("PRAGMA journal_mode=WAL")

    def _check_version(self) -> int:
        version = self.schema_version()
        if version == SCOPED_EVIDENCE_VERSION:
            from .evidence_scope import TABLE

            if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (TABLE,)).fetchone():
                raise SchemaTooNew(f"scoped evidence Store schema version {version} requires the evidence ingestion API for writes")
        if version > SCHEMA_VERSION:
            raise SchemaTooNew(f"database has schema version {version}; this orch knows up to "
                               f"{SCHEMA_VERSION}. Upgrade orch to write to it.")
        if version < 0:
            raise ValueError("invalid negative Store schema version")
        return version

    def schema_version(self) -> int:
        return self.conn.execute("PRAGMA user_version").fetchone()[0]

    def _open_read_only(self, path: Path) -> None:
        self.conn = connect_existing(path, read_only=True)
        self.read_only = True

    def _backup(self, path: Path, version: int) -> Path:
        """Publish a fresh committed snapshot while holding the migration writer lock."""
        base = path.with_name(f"{path.name}.bak-v{version}")
        identity = file_identity(path)
        with closing(connect_existing(path, read_only=True)) as source, source:
            source.execute("BEGIN")
            if source.execute("PRAGMA user_version").fetchone()[0] != version or file_identity(path) != identity:
                raise ValueError("backup source does not match the migration database")
            dest = base
            suffix = 0
            while True:
                try:
                    backup_database(source, dest)
                    return dest
                except FileExistsError:
                    # Never accept a pre-existing file as the recovery point for this attempt.
                    suffix += 1
                    dest = base.with_name(f"{base.name}.{suffix}")

    # columns added before schema versioning (v1), so unversioned databases get them too.
    # Frozen: a later change is a new step in MIGRATIONS.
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
        """Unversioned → v1: the column additions and backfills made before versioning."""
        added_now: set[str] = set()
        for table, added in self._ADDED_COLUMNS.items():
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in added.items():
                if name not in cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    added_now.add(f"{table}.{name}")
        if "attempts.reviewer_score" in added_now:
            # scores used to share one column; a human score overwrote the reviewer's,
            # so those rows can only become human-only
            self.conn.execute("UPDATE attempts SET reviewer_score = score WHERE score_source = 'reviewer'")
            self.conn.execute("UPDATE attempts SET human_score = score WHERE score_source = 'human'")
        run_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(runs)")}
        if "runs.permission_profile" in added_now and "config_json" in run_cols:
            # `edit` used to give Claude no shell while Codex had a sandboxed one
            self.conn.execute("""UPDATE runs SET permission_profile = CASE
                              json_extract(config_json, '$.permissions')
                              WHEN 'edit' THEN 'edit-asymmetric' WHEN 'commands' THEN 'commands' END""")
        # indexes on added columns go here, after the ALTERs (see the roadmap's schema notes)
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_attempts_profile "
                   "ON attempts(backend, model_resolved, effort)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_type ON tasks(type, difficulty)")
        # bench hidden checks used to live only in bench_results: copy them into checks
        # (kind 'hidden', run level) once per run, so they are the run's outcome label
        self.conn.execute("""INSERT INTO checks (run_id, attempt_id, kind, command, exit_code, passed,
                                          wall_ms, concurrent_attempts, output_tail, created_at)
                      SELECT br.run_id, NULL, 'hidden', json_extract(j.value, '$.command'),
                             json_extract(j.value, '$.exit_code'),
                             COALESCE(json_extract(j.value, '$.passed'), 0),
                             json_extract(j.value, '$.wall_ms'), 0,
                             json_extract(j.value, '$.output_tail'), br.created_at
                      FROM bench_results br, json_each(br.checks_json) j
                      WHERE br.run_id IS NOT NULL AND NOT EXISTS (
                          SELECT 1 FROM checks c WHERE c.run_id = br.run_id AND c.kind = 'hidden')""")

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

    def update_run(self, run_id: int, *, config_updates: dict[str, Any] | None = None, **fields: Any) -> None:
        if not config_updates:
            self._update("runs", run_id, fields)
            return
        columns = [f"{key} = ?" for key in fields]
        arguments = ", ".join("?, json(?)" for _ in config_updates)
        columns.append(f"config_json = json_set(config_json, {arguments})")
        patch = tuple(value for key, entry in config_updates.items()
                      for value in (f"$.{key}", json.dumps(entry, default=str)))
        self._exec(f"UPDATE runs SET {', '.join(columns)} WHERE id = ?",
                   (*fields.values(), *patch, run_id))

    def commit_live_review(self, run_id: int, pending: dict, approved: dict) -> None:
        """Publish the entire interactive binding once, before any task-specific Worker claim."""
        with self.conn:
            result = self.conn.execute(
                """UPDATE runs SET config_json=json_set(config_json, '$._exploration_live', json(?))
                   WHERE id=? AND finished_at IS NULL
                   AND json_extract(config_json, '$._exploration_live.interactive')=1
                   AND json_type(config_json, '$._exploration_live.plan_sha256')='null'
                   AND json_extract(config_json, '$._exploration_live')=json(?)
                   AND NOT EXISTS (SELECT 1 FROM routing_decisions
                                   WHERE run_id=runs.id AND role='worker' AND task_id IS NOT NULL)""",
                (json.dumps(approved), run_id, json.dumps(pending)),
            )
            if result.rowcount != 1:
                raise sqlite3.OperationalError("interactive approval was not persisted")

    def pin_registry(self, run_id: int, snapshot: Registry) -> int:
        """Reuse identical validated bytes and pin a run once, in one transaction."""
        digest = snapshot.content_hash
        with self.conn:
            self.conn.execute(
                """INSERT INTO model_registry_snapshots(content_hash, payload_json, created_at)
                   VALUES (?, ?, ?) ON CONFLICT(content_hash) DO NOTHING""",
                (digest, snapshot.payload, time.time()))
            row = self.conn.execute(
                "SELECT id, payload_json FROM model_registry_snapshots WHERE content_hash = ?",
                (digest,)).fetchone()
            if row["payload_json"] != snapshot.payload:
                raise ValueError("stored registry bytes do not match their canonical hash")
            updated = self.conn.execute(
                """UPDATE runs SET registry_snapshot_id = ?
                   WHERE id = ? AND (registry_snapshot_id IS NULL OR registry_snapshot_id = ?)""",
                (row["id"], run_id, row["id"]))
            if updated.rowcount != 1:
                raise ValueError("run missing or already pinned to another registry")
            return row["id"]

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
                      label: str | None = None, *, decision_json: str | None = None,
                      decision_observer=None, decision_id: int | None = None, **extra: Any) -> int:
        """`extra` sets further columns, e.g. attempt_no or ready_at."""
        started = extra.pop("started_at", time.time())
        ready = extra.get("ready_at")
        extra["queue_wait_ms"] = (max(int((started - ready) * 1000 + 0.5), 0)
                                  if role == "worker" and ready is not None else None)
        fields = {
            "run_id": run_id, "task_id": task_id, "role": role, "agent": agent,
            "backend": backend, "model": model, "effort": effort, "label": label,
            "status": "running", "started_at": started, **extra}
        if decision_id is not None:
            with self.conn:
                row = self.conn.execute(
                    """SELECT run_id,task_id,role,
                              json_extract(decision_json,'$.selection.slot'),
                              json_extract(decision_json,'$.selection.profile.backend'),
                              json_extract(decision_json,'$.selection.profile.model'),
                              json_extract(decision_json,'$.selection.profile.effort')
                       FROM routing_decisions WHERE id=?
                       AND json_type(decision_json,'$.exploration_live')='object'""", (decision_id,)
                ).fetchone()
                if row is None or tuple(row) != (run_id, task_id, role, agent, backend, model, effort):
                    raise ValueError("invalid live exploration claim")
                fields["routing_decision_id"] = decision_id
                return self._insert("attempts", fields, transaction_open=True)
        if decision_json is None:
            return self._insert("attempts", fields)
        with self.conn:
            fields["routing_decision_id"] = self._insert_routing_decision(
                run_id, task_id, role, decision_json, started)
            attempt_id = self._insert("attempts", fields, transaction_open=True)
            if decision_observer is not None:
                self._observe_routing_decision(fields["routing_decision_id"], attempt_id,
                                               decision_json, decision_observer)
            return attempt_id

    def record_live_claim(self, run_id, task_id, build):
        """Allocate the draw identity and commit the complete claim before the caller may dispatch."""
        with self.conn:
            decision_id = self._insert_routing_decision(run_id, task_id, "worker", "{}", time.time())
            row = self.conn.execute(
                """SELECT id,run_id,task_id,role,sequence_no,created_at
                   FROM routing_decisions WHERE id=?""", (decision_id,)
            ).fetchone()
            payload = build(dict(row))
            self._check_live_run_binding(run_id, payload)
            updated = self.conn.execute("UPDATE routing_decisions SET decision_json=? WHERE id=?",
                                        (payload, decision_id))
            if updated.rowcount != 1:
                raise sqlite3.OperationalError("live exploration claim was not persisted")
        return decision_id

    def _check_live_run_binding(self, run_id, payload):
        from .exploration_live import check_run_binding

        saved = json.loads(payload)["exploration_live"]
        config = self.conn.execute(
            "SELECT json_extract(config_json, '$._exploration_live') FROM runs WHERE id=?", (run_id,)
        ).fetchone()[0]
        check_run_binding(json.loads(config) if config is not None else {}, saved)

    def live_claim_uses_standard_writes(self):
        return self.conn.execute(
            """SELECT 1 FROM (SELECT type,tbl_name FROM sqlite_master
                               UNION ALL SELECT type,tbl_name FROM sqlite_temp_master)
               WHERE type='trigger' AND tbl_name IN ('routing_decisions','attempts','tasks') LIMIT 1"""
        ).fetchone() is None

    def authorise_live_claim(self, decision_id, attempt_id, assignment_digest, status, reason, changes):
        from .router import _digest, encode

        journal = {"attempt_id": attempt_id, "assignment_sha256": assignment_digest,
                   "status": status, "reason": reason, "context_changes": changes}
        with self.conn:
            result = self.conn.execute(
                """UPDATE routing_decisions SET decision_json=json_set(decision_json,
                       '$.exploration_authorization',json(?),'$.exploration_authorization_sha256',?)
                   WHERE id=? AND json_type(decision_json,'$.exploration_authorization') IS NULL
                   AND json_extract(decision_json,'$.exploration_live_sha256')=?
                   AND EXISTS (SELECT 1 FROM attempts WHERE id=? AND routing_decision_id=routing_decisions.id)""",
                (encode(journal), _digest(journal), decision_id, assignment_digest, attempt_id),
            )
            if result.rowcount != 1:
                raise sqlite3.OperationalError("live exploration authorisation was not persisted")
            row = self.conn.execute("SELECT run_id,decision_json FROM routing_decisions WHERE id=?",
                                    (decision_id,)).fetchone()
            self._check_live_run_binding(row["run_id"], row["decision_json"])

    def _observe_routing_decision(self, decision_id, attempt_id, payload, observer):
        row = self.conn.execute(
            """SELECT id, run_id, task_id, role, sequence_no, created_at
               FROM routing_decisions WHERE id = ?""", (decision_id,)).fetchone()
        observation = observer(json.loads(payload), dict(row), attempt_id)
        if observation is not None:
            advice, checksum = observation
            # Preserve the database's baseline even if the observer mutates its detached input.
            self.conn.execute(
                """UPDATE routing_decisions SET decision_json=json_set(
                   decision_json, '$.exploration_shadow', json(?), '$.exploration_shadow_sha256', ?)
                   WHERE id=?""", (json.dumps(advice, allow_nan=False), checksum, decision_id))

    def _insert_routing_decision(self, run_id: int, task_id: int | None, role: str,
                                 payload: str, created_at: float) -> int:
        return self.conn.execute(
            """INSERT INTO routing_decisions
               (run_id, task_id, role, sequence_no, created_at, decision_json)
               SELECT ?, ?, ?, COALESCE(MAX(sequence_no), 0) + 1, ?, ?
               FROM routing_decisions WHERE run_id = ?""",
            (run_id, task_id, role, created_at, payload, run_id)).lastrowid

    def record_abstention(self, run_id: int, task_id: int | None, role: str, payload: str, *,
                          decision_observer=None) -> int:
        with self.conn:
            decision_id = self._insert_routing_decision(run_id, task_id, role, payload, time.time())
            if decision_observer is not None:
                self._observe_routing_decision(decision_id, None, payload, decision_observer)
            return decision_id

    def routing_abstentions(self, run_id: int) -> list[int]:
        if self.schema_version() < 4:
            return []
        return [row[0] for row in self.conn.execute(
            """SELECT d.id FROM routing_decisions d
               LEFT JOIN attempts a ON a.routing_decision_id = d.id
               WHERE d.run_id = ? AND a.id IS NULL
                 AND json_type(d.decision_json, '$.exploration_live') IS NULL ORDER BY d.sequence_no""", (run_id,))]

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

    def set_run_human_score(self, run_id: int, score: float, note: str | None = None) -> bool:
        """Whole-deliverable rating, independent of attempt/reviewer scores."""
        _check_score(score)
        cur = self._exec("UPDATE runs SET human_score = ?, human_note = ?, human_rated_at = ? "
                         "WHERE id = ?", (score, note, time.time(), run_id))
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

    def set_attempt_handoff(self, attempt_id: int, handoff: dict) -> None:
        """Keep structured worker output beside the reserved invocation facts."""
        from .execution_facts import KEY

        fields = {key: value for key, value in handoff.items() if key != KEY}
        self._exec("""UPDATE attempts SET result_json = json_patch(COALESCE(result_json, '{}'), ?)
                      WHERE id = ?""", (json.dumps(fields), attempt_id))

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

    def _insert(self, table: str, fields: dict[str, Any], *, transaction_open: bool = False) -> int:
        cols = ", ".join(fields)
        marks = ", ".join("?" * len(fields))
        execute = self.conn.execute if transaction_open else self._exec
        return execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                       tuple(fields.values())).lastrowid

    def _update(self, table: str, row_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE {table} SET {cols} WHERE id = ?", (*fields.values(), row_id))

    # queries
    def evidence_rows(self, filters: dict, *, calibration: bool = False,
                      include_run_ids: tuple[int, ...] = ()) -> dict:
        """Query a matched run set, including unfiltered attempts for run-level evidence."""
        from .execution_facts import KEY, VERSION

        facts = (f"CASE WHEN json_valid(a.result_json) THEN "
                 f"CASE WHEN json_extract(a.result_json, '$.{KEY}.version') = {VERSION} THEN "
                 f"json_extract(a.result_json, '$.{KEY}') END END")
        cli_versions = "CASE WHEN json_valid(r.cli_versions) THEN r.cli_versions END"
        config = "CASE WHEN json_valid(r.config_json) THEN r.config_json END"
        event_version = f"json_extract(({facts}), '$.identity.cli_version')"
        probe_version = f"json_extract(({facts}), '$.context.cli_version_probe')"
        observed_model = f"json_extract(({facts}), '$.identity.model')"
        observed_version = f"json_extract(({facts}), '$.identity.version')"
        columns = {
            "backend": "a.backend", "requested_model": "a.model",
            "model": observed_model,
            "model_version": f"CASE WHEN {observed_model} IS NOT NULL "
                             f"THEN NULLIF({observed_version}, {observed_model}) END",
            "requested_effort": "a.effort",
            "observed_effort": f"CASE WHEN {observed_model} IS NOT NULL "
                               f"THEN json_extract(({facts}), '$.identity.effort') END",
            "cli_version": f"CASE WHEN NOT COALESCE(json_extract(({facts}), "
                           f"'$.identity.cli_version_conflict'), 0) AND "
                           f"NOT COALESCE({event_version} <> {probe_version}, 0) "
                           f"THEN COALESCE({event_version}, {probe_version}, "
                           f"json_extract(({cli_versions}), '$.' || a.backend)) END",
            "role": "a.role", "run_id": "a.run_id", "task_type": "t.type",
            "difficulty": "t.difficulty", "size": "t.size",
            "permission_profile": "r.permission_profile", "workspace": "r.workspace",
        }
        conditions = [f"{columns[key]} = :{key}" for key in filters if key in columns]
        if "since" in filters:
            conditions.append("a.started_at >= :since")
        if "until" in filters:
            conditions.append("a.started_at < :until")
        if "selected_runs" in filters:
            conditions.append("a.run_id IN (SELECT value FROM json_each(:selected_runs))")
        predicate = " AND ".join(conditions) or "1"
        joins = """FROM attempts a LEFT JOIN tasks t ON a.task_id = t.id
                   JOIN runs r ON r.id = a.run_id"""
        select_runs = (f"SELECT DISTINCT a.run_id {joins} WHERE {predicate}" if conditions
                       else "SELECT DISTINCT run_id FROM attempts")
        run_ids = dict.fromkeys(row[0] for row in self.conn.execute(select_runs, filters))
        run_ids.update(dict.fromkeys(include_run_ids))
        scoped = "(SELECT value FROM json_each(:matched_runs))"
        if not run_ids:
            keys = ("runs", "checks", "bench", "snapshots", "attempts")
            return dict.fromkeys((*keys, "case_links") if calibration else keys, ())
        params = {**filters, "matched_runs": json.dumps(list(run_ids))}
        run_calibration = f""",
            json_extract(({config}), '$.agents') AS configured_agents,
            json_extract(({config}), '$.resolved.max_attempts') AS retry_limit,
            json_extract(({config}), '$.scheduler') AS scheduler_mode,
            json_extract(({config}), '$.resolved.explore') AS explore_rate,
            json_extract(({config}), '$.max_tasks') AS task_limit,
            json_extract(({config}), '$.ranking_policy') AS ranking_policy,
            json_extract(({config}), '$.max_cost') AS budget_limit,
            json_type(({config}), '$.max_cost') IS NOT NULL AS budget_recorded,
            json_extract(({config}), '$.reset_on_retry') AS reset_on_retry,
            json_extract(({config}), '$.planner') AS planner_profile,
            json_extract(({config}), '$.reviewer') AS reviewer_profile,
            r.orch_commit, r.predictions""" if calibration else ""
        attempt_calibration = """,
            a.pred_ms, a.pred_cost, a.pred_success, a.pred_quality, a.pred_source, a.pred_n,
            a.pred_w""" if calibration else ""
        statements = {
            "runs": f"""SELECT r.id, r.status, r.created_at, r.finished_at,
                            r.execution_started_at, r.execution_finished_at, r.cli_versions,
                            r.registry_snapshot_id, r.workspace, r.permission_profile,
                            r.topology, r.mode, r.prompts_hash, r.orch_version, r.human_score, r.base_commit, r.bench_id,
                            json_extract(({config}), '$.router') AS router,
                            json_extract(({config}), '$.review') AS review_enabled,
                            json_extract(({config}), '$._review_started_at') AS review_started_at,
                            json_extract(({config}), '$._review_finished_at') AS review_finished_at,
                            json_extract(({config}), '$._execution_boundary_complete') AS execution_complete,
                            json_extract(({config}), '$.checks') AS expected_checks,
                            COALESCE(json_extract(({config}), '$.require_checks'),
                                     json_extract(({config}), '$.resolved.require_checks')) AS require_checks,
                            json_extract(({config}), '$.task_timeout') AS timeout,
                            json_extract(({config}), '$.stall_timeout') AS stall_timeout
                            {run_calibration}
                         FROM runs r WHERE r.id IN {scoped}""",
            "checks": f"""SELECT id, run_id, attempt_id, kind, command, passed, wall_ms,
                               concurrent_attempts, exit_code
                               {", created_at" if calibration else ""}
                          FROM checks WHERE run_id IN {scoped} ORDER BY id""",
            "bench": f"""SELECT b.id, b.run_id, b.suite, b.case_id, b.case_hash, b.hidden_hash,
                              b.passed, b.score, e.grader_profile, e.prompts_hash
                              {", b.created_at, e.orch_commit" if calibration else ""}
                         FROM bench_results b JOIN benches e ON b.bench_id = e.id
                         WHERE b.run_id IN {scoped} ORDER BY b.id""",
            "snapshots": f"""SELECT id, content_hash, payload_json FROM model_registry_snapshots
                              WHERE id IN (SELECT registry_snapshot_id FROM runs
                                           WHERE id IN {scoped})""",
        }
        if calibration:
            # Family linkage is global within the historical window. A model or
            # role filter must not hide a rename witnessed by another run.
            case_window = "WHERE b.created_at < :until AND r.created_at < :until" if "until" in filters else ""
            if "selected_runs" not in filters:
                statements["case_links"] = f"""
                    SELECT b.suite, b.case_id, b.case_hash, b.created_at, r.created_at AS run_created_at
                    FROM bench_results b JOIN runs r ON r.id = b.run_id
                    {case_window} ORDER BY b.id"""
        statements["attempts"] = f"""
                SELECT a.id, a.run_id, a.task_id, a.backend, a.model, a.model_resolved, a.effort,
                       a.role, a.status, a.exit_code, a.attempt_no, a.started_at, a.finished_at,
                       a.wall_ms, a.queue_wait_ms, a.execution_span_ms, a.execution_finished_at,
                       a.input_tokens, a.output_tokens, a.cache_read_tokens, a.cache_write_tokens,
                       a.retry_reason, a.cost_usd, a.cost_source, a.reviewer_score,
                       a.reviewer_attempt_id, a.human_score, a.rework_source,
                       a.routing_decision_id, a.excluded_reason IS NOT NULL AS excluded,
                       t.type AS task_type, t.difficulty, t.size, t.status AS task_status,
                       t.accepted_attempt_id, t.execution_span_ms AS task_span_ms,
                       {facts} AS facts, CASE WHEN {predicate} THEN 1 ELSE 0 END AS matched
                       {attempt_calibration}
                {joins} WHERE a.run_id IN {scoped} ORDER BY a.run_id, a.id"""
        return {key: self.conn.execute(sql, params).fetchall() for key, sql in statements.items()}

    def adaptive_evaluation_rows(self, since: float, until: float) -> list[sqlite3.Row]:
        """Read worker decision inputs and their actual attempt linkage."""
        return self.conn.execute(
            """SELECT d.decision_json, d.run_id, d.task_id, d.created_at,
                      a.id AS attempt_id, a.backend, a.model, a.effort
               FROM routing_decisions d LEFT JOIN attempts a ON a.routing_decision_id = d.id
               WHERE d.role = 'worker' AND d.created_at >= ? AND d.created_at < ?
               ORDER BY d.run_id, d.sequence_no""", (since, until)).fetchall()

    def routing_decision(self, decision_id: int) -> dict | None:
        if self.schema_version() < 4:
            return None
        row = self.conn.execute(
            """SELECT d.*, r.registry_snapshot_id,
                      a.id AS attempt_id, a.agent, a.backend, a.model, a.effort,
                      a.model_resolved, a.status, a.cost_usd, a.cost_source, a.retry_reason, a.attempt_no, a.wall_ms,
                      a.run_id AS attempt_run_id, a.task_id AS attempt_task_id, a.role AS attempt_role,
                      CASE WHEN json_valid(r.config_json)
                           AND (json_type(r.config_json, '$._exploration_shadow_run') = 'object'
                                OR json_extract(r.config_json, '$.exploration_shadow_enabled') = 1)
                           THEN r.config_json END AS exploration_config,
                      CASE WHEN json_valid(r.config_json)
                           THEN json_extract(r.config_json, '$._exploration_live') END AS live_config,
                      rs.content_hash AS pinned_registry_hash,
                      CASE WHEN json_extract(d.decision_json, '$.router_version') = 4
                                OR json_type(d.decision_json, '$.exploration_shadow') IS NOT NULL
                                OR json_type(d.decision_json, '$.exploration_live') IS NOT NULL
                                OR json_extract(d.decision_json, '$.context.identity_policy') = 'request_verified'
                                OR CASE WHEN json_valid(r.config_json)
                                   THEN json_type(r.config_json, '$._exploration_live')='object' END
                                OR CASE WHEN json_valid(r.config_json)
                                   THEN json_type(r.config_json, '$._exploration_shadow_run') = 'object'
                                        OR json_extract(r.config_json, '$.exploration_shadow_enabled') = 1 END
                           THEN a.result_json END AS execution_facts
               FROM routing_decisions d JOIN runs r ON r.id = d.run_id
               LEFT JOIN model_registry_snapshots rs ON rs.id = r.registry_snapshot_id
               LEFT JOIN attempts a ON a.routing_decision_id = d.id
               WHERE d.id = ?""", (decision_id,)).fetchone()
        if row is None:
            return None
        result = json.loads(row["decision_json"])
        result.update({key: row[key] for key in
                       ("id", "run_id", "task_id", "role", "sequence_no", "created_at",
                        "registry_snapshot_id")})
        actual = {key: row[key] for key in
                  ("attempt_id", "agent", "backend", "model", "effort", "model_resolved", "status")}
        request_verified = result.get("context", {}).get("identity_policy") == "request_verified"
        request = {}
        adaptive = result.get("router_version") == 4
        live = row["live_config"] is not None or "exploration_live" in result
        exploration = row["exploration_config"] is not None or "exploration_shadow" in result or live
        if row["live_config"] is not None:
            result["exploration_live_run"] = json.loads(row["live_config"])
        if row["exploration_config"] is not None:
            result["exploration_run"] = exploration_run(json.loads(row["exploration_config"]),
                                                       row["pinned_registry_hash"], row["task_id"])
        if exploration and row["attempt_id"] is not None and (
            row["attempt_run_id"], row["attempt_task_id"], row["attempt_role"]
        ) != (row["run_id"], row["task_id"], row["role"]):
            raise ValueError("invalid exploration attempt row linkage")
        if (adaptive or request_verified or exploration) and row["attempt_id"] is not None:
            from .execution_facts import KEY, VERSION, identifier, mapping

            try:
                facts = mapping(mapping(json.loads(row["execution_facts"] or "{}")).get(KEY))
            except (ValueError, TypeError):
                facts = {}
            if request_verified:
                request = mapping(facts.get("codex_request"))
                actual["codex_request"] = request
            identity = mapping(facts.get("identity")) if facts.get("version") == VERSION else {}
            model = identifier(identity.get("model")) if not identity.get("model_conflict") else None
            version = identifier(identity.get("version")) if model and not identity.get("version_conflict") else None
            effort = identifier(identity.get("effort")) if model and not identity.get("effort_conflict") else None
            if adaptive or request_verified:
                actual.update(observed_model=None if request_verified else model,
                              observed_version=version if not request_verified and version != model else None,
                              observed_effort=None if request_verified else effort)
            if live:
                usage = mapping(facts.get("usage"))
                actual.update(exploration_usage={"input_tokens": usage.get("input_tokens"),
                                                  "output_tokens": usage.get("output_tokens"),
                                                  "cache_read_input_tokens": usage.get("cache_read_tokens")},
                              exploration_wall_ms=row["wall_ms"],
                              exploration_outcome=facts.get("exploration_live"))
            if exploration:
                local = mapping(request.get("locally_confirmed"))
                started = mapping(facts.get("process")).get("started")
                actual.update(attempt_no=row["attempt_no"], locally_confirmed=local or None,
                              stream_reported={"model": model, "effort": effort} if model else None,
                              process_started=started if type(started) is bool else None)
        result["actual"] = actual if row["attempt_id"] is not None else None
        recommended = result["recommendation"]
        result["matches_requested_profile"] = (None if recommended is None or row["attempt_id"] is None else
                                               all(actual[k] == v for k, v in recommended.items()))
        if result.get("reservation") is not None:
            reserve = result["reservation"]
            equivalent = request.get("api_equivalent_usd")
            if row["status"] != "running":
                state = "reconciled" if row["cost_usd"] is not None or equivalent is not None else (
                    "released" if row["retry_reason"] == "live_context_changed"
                    or live and (actual or {}).get("process_started") is False else "released_cost_unknown")
            else:
                state = "active_or_interrupted"
            reserve.update(id=row["attempt_id"], state=state, cost_usd=row["cost_usd"],
                           cost_source=row["cost_source"])
            if request_verified:
                reserve.update(accounting_basis="api_equivalent_estimate", api_equivalent_usd=equivalent)
            reason = row["retry_reason"]
            if reason in ("live_context_changed", "observed_model_unknown", "observed_model_mismatch") or (
                request_verified and reason and reason.startswith("codex_")
            ):
                result["dispatch_failure"] = reason
        return result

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
