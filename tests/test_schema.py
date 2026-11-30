"""DB schema versioning (PRAGMA user_version) and the v2 columns: docs/db-schema.md."""

import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from orch import store as store_mod
from orch.checks import CheckResult
from orch.cli import main
from orch.store import SCHEMA_VERSION, SchemaTooNew, Store

DOC = Path(__file__).parent.parent / "docs" / "db-schema.md"

V4_COLUMNS = {"runs": {"registry_snapshot_id"}, "attempts": {"routing_decision_id"}}

V3_COLUMNS = {
    "runs": {"execution_started_at", "execution_finished_at"},
    "tasks": {"execution_span_ms"},
    "attempts": {"execution_started_at", "execution_finished_at", "execution_span_ms"},
    "run_metrics": {"execution_makespan_ms", "execution_parallelism", "execution_utilization"},
}

V2_COLUMNS = {
    "tasks": {"size", "tags_source"},
    "attempts": {"pred_success", "pred_quality_se", "pred_n", "pred_w", "queue_wait_ms",
                 "lines_added", "lines_removed", "files_changed_n"},
    "run_metrics": {"queue_wait_mean_ms", "queue_wait_max_ms"},
    "runs": {"human_score", "human_note", "human_rated_at"},
    "benches": {"cohort"},
}


def cols(s: Store, table: str) -> set[str]:
    return {r["name"] for r in s.conn.execute(f"PRAGMA table_info({table})")}


def version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def unversioned_db(path: Path) -> None:
    """A database as an orch before versioning left it, with one solo and one fanout run."""
    s = Store(path)
    s.close()
    conn = sqlite3.connect(path)
    for name in ("task_outcomes", "task_rows"):
        conn.execute(f"DROP VIEW {name}")
    conn.execute("DROP INDEX idx_tasks_size")
    conn.execute("DROP INDEX idx_attempts_routing")
    conn.execute("DROP TABLE evidence_acceptance")
    conn.execute("DROP TABLE evidence_observations")
    conn.execute("DROP TABLE routing_decisions")
    conn.execute("DROP TABLE model_registry_snapshots")
    for table, names in {**V3_COLUMNS, **{t: V3_COLUMNS.get(t, set()) | names
                                        for t, names in V4_COLUMNS.items()}}.items():
        for name in names:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
    for table, names in V2_COLUMNS.items():
        for name in names:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
    conn.execute("PRAGMA user_version = 0")
    conn.executescript("""
        INSERT INTO runs (id, prompt, status, created_at, topology) VALUES
            (1, 'g', 'done', 0, 'solo'), (2, 'g', 'done', 0, 'fanout');
        INSERT INTO tasks (id, run_id, key, title, prompt, status, type, difficulty) VALUES
            (1, 1, 't1', 'a', 'p', 'done', 'code', 'easy'),
            (2, 2, 't1', 'a', 'p', 'done', 'fix', 'hard'),
            (3, 2, 't2', 'b', 'p', 'done', NULL, NULL);
        INSERT INTO attempts (id, run_id, task_id, role, agent, backend, status, started_at,
                              ready_at, files_changed) VALUES
            (1, 2, 2, 'worker', 'agent-1', 'codex', 'ok', 12.5, 10.0, '["a.py", "b.py"]'),
            (2, 2, 3, 'worker', 'agent-2', 'codex', 'ok', 20.0, 20.0, NULL),
            (3, 2, NULL, 'planner', 'agent-1', 'codex', 'ok', 1.0, 0.5, NULL);
        INSERT INTO run_metrics (run_id) VALUES (2);
        INSERT INTO benches (suite, created_at) VALUES ('orch', 0);
    """)
    conn.commit()
    conn.close()


def test_fresh_database_is_current(tmp_path):
    db = tmp_path / "new.db"
    s = Store(db)
    assert s.schema_version() == SCHEMA_VERSION == 5
    for table, names in V2_COLUMNS.items():
        assert names <= cols(s, table)
    views = {r[0] for r in s.conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'")}
    assert views == {"task_outcomes", "task_rows"}
    s.close()
    assert not list(tmp_path.glob("*.bak-*"))  # nothing to back up


def test_unversioned_database_migrates_to_v2_with_backfills(tmp_path):
    db = tmp_path / "orch.db"
    unversioned_db(db)
    s = Store(db)
    assert s.schema_version() == SCHEMA_VERSION
    q = lambda sql: [tuple(r) for r in s.conn.execute(sql)]
    assert q("SELECT tags_source FROM tasks ORDER BY id") == [("tagger",), ("planner",), (None,)]
    assert q("SELECT queue_wait_ms, files_changed_n FROM attempts ORDER BY id") \
        == [(2500, 2), (0, None), (None, None)]  # planner attempts have no queue wait
    assert q("SELECT queue_wait_mean_ms, queue_wait_max_ms FROM run_metrics") == [(1250, 2500)]
    assert q("SELECT cohort FROM benches") == [("through-round-d",)]
    assert q("SELECT size, lines_added, pred_success FROM tasks JOIN attempts "
             "ON attempts.task_id = tasks.id WHERE tasks.id = 2") == [(None, None, None)]
    s.close()
    assert version(tmp_path / "orch.db.bak-v0") == 0


def test_reopening_is_a_no_op_and_keeps_the_first_backup(tmp_path):
    db = tmp_path / "orch.db"
    unversioned_db(db)
    Store(db).close()
    backup = tmp_path / "orch.db.bak-v0"
    before = backup.stat().st_mtime_ns
    s = Store(db)
    assert s.schema_version() == SCHEMA_VERSION
    s.close()
    assert backup.stat().st_mtime_ns == before
    assert [p.name for p in tmp_path.glob("*.bak-*")] == ["orch.db.bak-v0"]


def test_v1_database_migrates_and_is_backed_up(tmp_path, monkeypatch):
    db = tmp_path / "orch.db"
    monkeypatch.setattr(store_mod, "MIGRATIONS", ())
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", 1)
    monkeypatch.setattr(store_mod, "VIEWS", {"task_outcomes": store_mod.TASK_OUTCOMES_VIEW})
    s = Store(db)
    assert s.schema_version() == 1 and "size" not in cols(s, "tasks")
    s.close()
    monkeypatch.undo()
    s = Store(db)
    assert s.schema_version() == SCHEMA_VERSION and "size" in cols(s, "tasks")
    s.close()
    assert version(tmp_path / "orch.db.bak-v1") == 1


def test_failed_migration_rolls_back(tmp_path, monkeypatch):
    db = tmp_path / "orch.db"
    monkeypatch.setattr(store_mod, "MIGRATIONS", ())
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", 1)
    monkeypatch.setattr(store_mod, "VIEWS", {})
    Store(db).close()
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(store_mod, "MIGRATIONS",
                        ((2, ("ALTER TABLE tasks ADD COLUMN size TEXT", "NOT SQL")),))
    with pytest.raises(sqlite3.OperationalError):
        Store(db)
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert "size" not in {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    conn.close()


def test_newer_database_is_read_only(tmp_path, capsys):
    db = tmp_path / "orch.db"
    s = Store(db)
    s.create_run("g", str(tmp_path), {})
    s.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    s.conn.commit()
    s.close()
    with pytest.raises(SchemaTooNew):
        Store(db)
    s = Store(db, read_only_if_newer=True)
    assert s.read_only and len(s.runs()) == 1
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        s.update_run(1, status="failed")
    s.close()
    assert main(["--db", str(db), "runs"]) == 0
    assert main(["--db", str(db), "rate", "1", "0.5"]) == 2
    assert f"schema version {SCHEMA_VERSION + 1}" in capsys.readouterr().err
    assert version(db) == SCHEMA_VERSION + 1


def test_concurrent_v3_upgrade_preserves_first_backup(tmp_path, monkeypatch):
    db = tmp_path / "v3.db"
    with monkeypatch.context() as patch:
        patch.setattr(store_mod, "SCHEMA_VERSION", 3)
        patch.setattr(store_mod, "MIGRATIONS", tuple(entry for entry in store_mod.MIGRATIONS if entry[0] <= 3))
        old = Store(db)
        run_id = old.create_run("g", "/", {})
        old.close()

    def open_db(_):
        store = Store(db)
        try:
            return store.schema_version(), store.run(run_id)["registry_snapshot_id"]
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(open_db, range(4))) == [(SCHEMA_VERSION, None)] * 4
    backup = tmp_path / "v3.db.bak-v3"
    assert version(backup) == 3
    assert list(tmp_path.glob("*.bak-v3*")) == [backup]


def test_task_rows_keeps_first_dispatch_and_every_attempt(store):
    run = store.create_run("g", "/w", {})
    task = store.create_task(run, "t1", "a", "p", [], None, type="code", difficulty="easy",
                             size="s", status="done")
    first = store.start_attempt(run, task, "worker", "agent-1", "codex", attempt_no=1,
                                pred_ms=1000, pred_success=0.9, pred_source="bundled")
    store.finish_attempt(first, status="failed", wall_ms=500, cost_usd=0.1)
    second = store.start_attempt(run, task, "worker", "agent-1", "codex", attempt_no=2,
                                 pred_ms=2000, pred_source="local")
    store.finish_attempt(second, status="ok", wall_ms=700, cost_usd=0.2, lines_added=10,
                         lines_removed=3, files_changed_n=1)
    store.update_task(task, accepted_attempt_id=second)
    row = store.conn.execute("SELECT * FROM task_rows").fetchone()
    assert (row["first_pred_ms"], row["first_pred_success"], row["first_pred_source"]) \
        == (1000, 0.9, "bundled")
    assert (row["attempts"], row["retries"], row["busy_ms"], row["size"]) == (2, 1, 1200, "s")
    assert round(row["cost"], 2) == 0.3
    assert (row["lines_added"], row["lines_removed"], row["files_changed_n"]) == (10, 3, 1)
    # the retry's own prediction is still on its attempt
    assert store.conn.execute("SELECT pred_ms FROM attempts WHERE id = ?",
                              (second,)).fetchone()[0] == 2000


def test_schema_doc_lists_every_column():
    """docs/db-schema.md is the contract: every table and column of a fresh database."""
    text = DOC.read_text()
    assert f"`user_version` = {SCHEMA_VERSION}" in text
    s = Store(":memory:")
    objects = s.conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                             "AND name NOT LIKE 'sqlite_%'").fetchall()
    for (name,) in objects:
        m = re.search(rf"^### `{name}`\n(.*?)(?=^### |\Z)", text, re.S | re.M)
        assert m, f"{name} has no section in docs/db-schema.md"
        missing = {c for c in cols(s, name) if f"`{c}`" not in m.group(1)}
        assert not missing, f"{name}: {sorted(missing)} not documented"
    s.close()


@pytest.mark.parametrize("fail_migration", [False, True])
@pytest.mark.parametrize("old_version", [2, 3])
def test_migration_preserves_populated_database(tmp_path, monkeypatch, fail_migration, old_version):
    db = tmp_path / "old.db"
    monkeypatch.setattr(store_mod, "MIGRATIONS", tuple(
        (target, step) for target, step in store_mod.MIGRATIONS if target <= old_version))
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", old_version)
    s = Store(db)
    run = s.create_run("x", "/", {})
    task = s.create_task(run, "t1", "title", "prompt", [], None, size="s", tags_source="planner")
    attempt = s.start_attempt(run, task, "worker", "agent-1", "codex", attempt_no=1,
                              ready_at=10, started_at=11, pred_success=0.9, pred_n=2, pred_w=0.5)
    s.finish_attempt(attempt, status="ok", wall_ms=1000, cost_usd=0.1,
                     lines_added=12, lines_removed=3, files_changed_n=1)
    s.update_task(task, status="done", accepted_attempt_id=attempt)
    s.set_reviewer_score(attempt, 0.8, None)
    s.set_human_score(attempt, 0.7, "attempt note")
    s.set_run_human_score(run, 0.6, "run note")
    s.add_skills(attempt, [("test-skill", 12)])
    s.add_check(run, attempt, CheckResult("pytest -q", "test", 0, True, 100, "passed"))
    bench = s.create_bench(suite="test", cohort="post-round-d")
    s.add_bench_result(bench_id=bench, suite="test", case_id="case", config="solo:codex",
                       repeat_no=1, run_id=run, score=0.8)
    s.save_run_metrics(run, {"makespan_ms": 1234, "schedule_overhead_ms": 234})
    if old_version == 3:
        s.update_run(run, execution_started_at=11, execution_finished_at=13)
        s.update_task(task, execution_span_ms=2000)
        s.update_attempt(attempt, execution_span_ms=1900)
    tables = [r[0] for r in s.conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    before = {table: [dict(r) for r in s.conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
              for table in tables}
    s.close()
    monkeypatch.undo()
    if fail_migration:
        with monkeypatch.context() as patch:
            target, step = next(entry for entry in store_mod.MIGRATIONS if entry[0] > old_version)
            patch.setattr(store_mod, "MIGRATIONS", ((target, (*step, "NOT SQL")),))
            with pytest.raises(sqlite3.OperationalError):
                Store(db)
        with sqlite3.connect(db) as conn:
            conn.row_factory = sqlite3.Row
            assert conn.execute("PRAGMA user_version").fetchone()[0] == old_version
            for table, names in (V3_COLUMNS if old_version == 2 else V4_COLUMNS).items():
                assert not names & {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for table, rows in before.items():
                assert [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] == rows
    s = Store(db)
    assert s.schema_version() == SCHEMA_VERSION
    assert version(tmp_path / f"old.db.bak-v{old_version}") == old_version
    assert s.conn.execute("SELECT COUNT(*) FROM routing_decisions").fetchone()[0] == 0
    assert s.conn.execute("SELECT COUNT(*) FROM model_registry_snapshots").fetchone()[0] == 0
    assert s.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    for table, rows in before.items():
        after = [dict(r) for r in s.conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        assert [{key: row[key] for key in old} for old, row in zip(rows, after)] == rows
        assert len(after) == len(rows)
        new_cols = V4_COLUMNS.get(table, set())
        if old_version == 2:
            new_cols = new_cols | V3_COLUMNS.get(table, set())
        assert all(row[name] is None for row in after for name in new_cols)
    m = s.run_metrics(run)
    assert (m["makespan_ms"], m["schedule_overhead_ms"]) == (1234, 234)
    assert m["execution_makespan_ms"] is None
    assert s.run(run)["execution_started_at"] == (11 if old_version == 3 else None)
    s.close()
    Store(db).close()  # additive migration is applied once
