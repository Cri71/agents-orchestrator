"""Offline evidence migration and ingestion through disposable Stores."""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import replace

import pytest
from test_evidence_collection import make_archive, registered
from test_requested_profile import observation

from orch import evidence_collection as collection
from orch import evidence_db as db
from orch import requested_evidence as requested
from orch import store as store_mod
from orch.calibration import canonical, digest
from orch.cli import main
from orch.evidence_archive import Archive, sealed
from orch.evidence_cli import readiness_report
from orch.store import Store, backup_database, connect_existing, inspect_database
from orch.supervisor import Supervisor
from orch.topology_advisor import TopologyPolicy


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "evidence.db"
    Store(path).close()
    return path


def old_store(path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(store_mod, "SCHEMA_VERSION", 4)
        return Store(path)


def save(path, data):
    path.write_bytes(canonical(data))
    return path


def bundle(path, *rows):
    return save(path, requested.artifact(rows))


def test_v4_backup_wal_migration_and_runtime(tmp_path, monkeypatch, capsys):
    path = tmp_path / "old.db"
    backup = tmp_path / "copy.db"
    with closing(old_store(path, monkeypatch)) as old:
        old.conn.execute("PRAGMA wal_autocheckpoint=0")
        run_id = old.create_run("private", "/", {}, predictions='{"prior":"frozen"}')
        old.conn.execute("INSERT INTO model_registry_snapshots VALUES (7, 'registry', '{}', 0)")
        old.conn.execute("UPDATE runs SET registry_snapshot_id=7 WHERE id=?", (run_id,))
        old.conn.execute("INSERT INTO routing_decisions VALUES (8, ?, NULL, 'worker', 1, 0, ?)",
                         (run_id, json.dumps({"recommendation": None})))
        old.conn.commit()
        task = old.create_task(run_id, "t", "title", "prompt", [], None, type="fix", size="s")
        attempt = old.start_attempt(run_id, task, "worker", "slot", "codex", routing_decision_id=8,
                                    pred_ms=200, pred_cost=.2)
        old.finish_attempt(attempt, status="ok", wall_ms=120)
        old.update_task(task, accepted_attempt_id=attempt, status="done")
        old.save_run_metrics(run_id, {"wall_ms": 200})
        before = list(old.conn.iterdump())
        assert (tmp_path / "old.db-wal").stat().st_size > 0
        assert main(["--db", str(path), "runs"]) == 0
        assert old.schema_version() == 4
        args = ["models", "evidence-db", "--db", str(path)]
        capsys.readouterr()
        assert main([*args, "inspect"]) == 0
        assert json.loads(capsys.readouterr().out)["migration"] == "ready"
        assert main([*args, "backup", str(backup)]) == 0
        assert main([*args, "backup", str(backup)]) == 2
        # An uncommitted writer's row must not leak into the SQLite snapshot.
        pending = tmp_path / "committed-only.db"
        old.conn.execute("BEGIN IMMEDIATE")
        old.conn.execute("UPDATE runs SET status='cancelled' WHERE id=?", (run_id,))
        with closing(connect_existing(path, read_only=True)) as reader:
            backup_database(reader, pending)
        old.conn.rollback()
    with closing(Store(pending, read_only=True)) as reader:
        assert reader.run(run_id)["status"] == "planning"
    with closing(Store(backup, read_only=True)) as reader:
        assert reader.schema_version() == 4
        assert list(reader.conn.iterdump()) == before
    args = ["models", "evidence-db", "--db", str(backup)]
    assert main([*args, "migrate"]) == 0
    assert main([*args, "migrate"]) == 0
    with closing(Store(backup, read_only=True)) as reader:
        assert reader.schema_version() == 5
        assert set(before) <= set(reader.conn.iterdump())
        assert reader.run(run_id)["predictions"] == '{"prior":"frozen"}'
        assert reader.routing_decision(8)["actual"]["attempt_id"] == attempt
        assert inspect_database(reader.conn)["integrity"] == "ok"
    with closing(Store(path, read_only=True)) as reader:
        assert reader.schema_version() == 4


@pytest.mark.parametrize("interrupted", [False, True])
def test_failed_v5_upgrade_rolls_back(tmp_path, monkeypatch, interrupted):
    path = tmp_path / "old.db"
    old_store(path, monkeypatch).close()
    migration = store_mod.MIGRATIONS[-1]
    if interrupted:
        script = """
import os, sys
from orch import store
store.MIGRATIONS = (*store.MIGRATIONS[:-1],
    (5, (*store.MIGRATIONS[-1][1], 'SELECT kill_process()')))
connect = store.sqlite3.connect
def interrupted(*args, **kwargs):
    conn = connect(*args, **kwargs)
    conn.create_function('kill_process', 0, lambda: os._exit(71))
    return conn
store.sqlite3.connect = interrupted
store.Store(sys.argv[1], existing_only=True)
"""
        result = subprocess.run([sys.executable, "-c", script, str(path)], check=False)
        assert result.returncode == 71
    else:
        with monkeypatch.context() as patch:
            patch.setattr(store_mod, "MIGRATIONS", (*store_mod.MIGRATIONS[:-1], (5, (*migration[1], "BAD SQL"))))
            with pytest.raises(sqlite3.OperationalError):
                Store(path, existing_only=True)
    with closing(Store(path, read_only=True)) as reader:
        assert reader.schema_version() == 4
        assert not reader.conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'evidence_%'").fetchall()
    with closing(Store(path, existing_only=True)) as migrated:
        assert migrated.schema_version() == 5


@pytest.mark.parametrize("kind", ["foreign", "future", "corrupt", "partial", "orphan"])
def test_migration_rejects_invalid_store(tmp_path, kind, monkeypatch):
    path = tmp_path / "invalid.db"
    if kind == "corrupt":
        path.write_bytes(os.urandom(8192))
    elif kind == "foreign":
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE foreign_table (id INTEGER)")
    else:
        with closing(old_store(path, monkeypatch)) as old:
            if kind == "future":
                old.conn.execute("PRAGMA user_version=99")
            elif kind == "partial":
                old.conn.execute("CREATE TABLE evidence_observations (id TEXT)")
            else:
                old.conn.execute("INSERT INTO tasks (run_id,key,title,prompt,status) VALUES (55,'a','b','c','done')")
            old.conn.commit()
    before = path.read_bytes()
    assert main(["models", "evidence-db", "--db", str(path), "migrate"]) == 2
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.bak-*"))


def test_archive_and_bundle_canonical_parity(database, tmp_path):
    archive_path = make_archive(tmp_path)
    rows = [observation("solo", verdict="functional_pass"), observation("retry", effort="high", family="solo")]
    rows[0]["strategy"] = "direct-solo"
    rows[0]["attempts"][0].update(confirmed=None, cost_usd=None, invocation_status="failed")
    rows[0]["attempts"][0]["usage"]["status"] = "partial"
    rows[0]["unresolved_invocations"] = 1
    rows[1]["retries"] = 1
    rows[1]["abstentions"] = 1
    rows[1]["attempts"].insert(0, {**deepcopy(rows[1]["attempts"][0]), "id": "2", "accepted": False})
    data = requested.artifact(rows)
    with Archive(archive_path) as archive:
        collection.controlled(archive, data)
        first = db.import_evidence(database, archive_path)
        before = database.read_bytes()
        second = db.import_evidence(database, bundle(tmp_path / "bundle.json", *rows))
        assert first["committed"] == {"observations": 2, "labels": 2}
        assert second["observations"] == second["labels"] == {"new": 0, "duplicate": 2}
        assert database.read_bytes() == before
        with closing(Store(database, read_only=True)) as store:
            assert db.parity(store.conn, archive, cutoff=1030, until=1060)["equal"]
            assert db.parity(store.conn, archive, cutoff=1020, until=1060)["equal"]
            assert db.query(store.conn, filters={"backend": "codex", "effort": "high"}, verdict="functional_pass")
            assert not store.runs()
            assert not store.conn.execute("SELECT * FROM attempts").fetchall()


def test_cancelled_checkpoint_and_late_manual_and_formal(database, tmp_path):
    path = make_archive(tmp_path)
    with Archive(path) as archive, closing(Store(database)) as store:
        run = registered(store, archive, complete=False)
        _, id_ = collection.capture(store, run, archive, checkpoints=True)
        assert db.import_evidence(database, path)["provisional"] == 1
        store.update_run(run, status="cancelled", finished_at=store.run(run)["created_at"] + 1)
        collection.capture(store, run, archive)
        assert db.import_evidence(database, path)["committed"]["observations"] == 1
        doc = collection.observation(archive, id_)
        finished = doc["record"]["finished_at"]
        manual = collection.attach(archive, id_, "manual_pass", digest("artifact"), digest("manual"), digest("report"),
                                   finished + 1, finished + 2)
        path_manual = save(tmp_path / "manual.json", manual)
        assert db.import_evidence(database, path_manual)["committed"]["labels"] == 1
        formal = collection.label_document(doc, {**manual["result"], "verdict": "functional_pass",
                                            "functional_tests": True, "integrity": True, "protocol": digest("tester"),
                                            "observed_at": finished + 3, "available_at": finished + 4})
        path_formal = save(tmp_path / "formal.json", formal)
        assert db.import_evidence(database, path_formal)["committed"]["labels"] == 1
        corroborating = collection.label_document(doc, {**formal["result"], "evidence": digest("more proof")})
        assert db.import_evidence(database, save(tmp_path / "more.json", corroborating))["committed"]["labels"] == 1
        assert list(db.pairs(store.conn, as_of=finished + 4)) == [(doc, manual)]
        assert next(db.pairs(store.conn, as_of=finished + 5))[1] in (formal, corroborating)
        assert len(db.labels(store.conn, id_)) == 3
        assert db.query(store.conn, filters={"outcome": "cancelled"})[0]["sha256"] == doc["sha256"]
        conflict = collection.label_document(doc, {**formal["result"], "verdict": "functional_failure"})
        assert db.import_evidence(database, save(tmp_path / "conflict.json", conflict))["problem"]["status"] == "conflicting"
        assert len(db.labels(store.conn, id_)) == 3


def test_native_binding_restores_and_divergent_forks(database, tmp_path):
    ns = make_archive(tmp_path, "synthetic")
    with Archive(ns) as archive, closing(Store(database)) as local:
        rid = registered(local, archive)
        _, id_ = collection.capture(local, rid, archive)
        restored = tmp_path / "restore.db"
        backup_database(local.conn, restored)
        assert db.import_evidence(restored, ns, link_native=True)["committed"]["observations"] == 1
        assert db.import_evidence(database, ns, link_native=True)["committed"]["observations"] == 1
        assert db.query(local.conn)[0]["local_run_id"] == rid
        doc = collection.observation(archive, id_)
        fork = tmp_path / "fork.db"
        backup_database(local.conn, fork)
    with closing(Store(fork)) as branch:
        branch.update_run(rid, status="cancelled")
        assert db.import_evidence(fork, ns, link_native=True)["problem"]["status"] == "conflicting"
        other = sealed({**{k: v for k, v in doc.items() if k not in ("record", "sha256")},
                        "record": {**doc["record"], "status": "cancelled"}})
        assert db.import_evidence(fork, save(tmp_path / "fork.json", other))["problem"]["status"] == "conflicting"
        assert len(collection.prepare_pairs(db.pairs(branch.conn))["rows"]) == 0
    with closing(Store(tmp_path / "independent.db")) as independent:
        assert independent.create_run("fixture", "/", {}) == rid
        assert db.import_evidence(tmp_path / "independent.db", ns, link_native=True)["committed"]["observations"] == 1
        assert db.query(independent.conn)[0]["local_run_id"] is None


def test_multiple_sources_and_independent_units(database, tmp_path):
    for name in ("a", "b"):
        folder = tmp_path / name
        folder.mkdir()
        path = make_archive(folder)
        with Archive(path) as archive, closing(Store(folder / "store.db")) as source:
            for _ in range(2):
                rid = registered(source, archive)
                collection.capture(source, rid, archive)
        assert db.import_evidence(database, path)["committed"]["observations"] == 2
    with closing(Store(database, read_only=True)) as reader:
        rows = db.query(reader.conn)
        assert len(rows) == 4 and len({row["source"] for row in rows}) == 2
        assert len({row["uid"] for row in rows}) == 4 and all(row["local_run_id"] is None for row in rows)
        assert not reader.runs()


def test_invalid_import_dry_run_and_retry(database, tmp_path):
    row = observation()
    path = bundle(tmp_path / "valid.json", row)
    pending = collection.controlled_document(row)
    label = collection.label_document(pending, {k: v for k, v in row["label"].items() if k != "observation"})
    orphan = save(tmp_path / "orphan.json", label)
    before = database.read_bytes()
    result = db.import_evidence(database, path, dry_run=True)
    assert result["observations"]["new"] == 1 and result["labels"]["new"] == 1
    assert result["committed"] == {"observations": 0, "labels": 0} and before == database.read_bytes()
    assert db.import_evidence(database, orphan)["problem"]["status"] == "missing_observation"
    assert db.import_evidence(database, save(tmp_path / "future.json", {"kind": "orch_execution_observation_v9"}))[
        "problem"]["status"] == "unsupported"
    assert db.import_evidence(database, save(tmp_path / "bad.json", {**pending, "available_at": 4}))[
        "problem"]["status"] == "rejected"
    assert db.import_evidence(database, path)["committed"] == {"observations": 1, "labels": 1}
    result = {**label["result"], "protocol": digest("wrong evaluator")}
    changed = sealed({**{k: v for k, v in label.items() if k != "sha256"}, "result": result})
    assert db.import_evidence(database, save(tmp_path / "invalid.json", changed))["problem"]["status"] == "rejected"


def test_atomic_conflicts_and_concurrent_imports(database, tmp_path):
    row = observation("shared")
    old = bundle(tmp_path / "older.json", row)
    other = bundle(tmp_path / "contradiction.json", {**row, "wall_ms": 200}, observation("different"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda source: db.import_evidence(database, source), [old, other, old, other]))
    assert sum(r["committed"]["observations"] > 0 for r in results) == 1
    assert sum(r["problem"] is not None and r["problem"]["status"] == "conflicting" for r in results) == 2
    assert sum(r["observations"]["duplicate"] > 0 and not r["problem"] for r in results) == 1
    with closing(Store(database, read_only=True)) as reader:
        existing = db.query(reader.conn)
        assert len(existing) in (1, 2)
        assert sum(row["label_count"] for row in existing) == len(existing)
        assert inspect_database(reader.conn)["integrity"] == "ok"


def test_import_interruption_rolls_back(database, tmp_path):
    path = bundle(tmp_path / "input.json", observation("first"), observation("second"))
    script = """
import os, sys
from pathlib import Path
from orch import evidence_db as db
db._insert_label = lambda *a: os._exit(72)
db.import_evidence(Path(sys.argv[1]), Path(sys.argv[2]))
"""
    assert subprocess.run([sys.executable, "-c", script, str(database), str(path)], check=False).returncode == 72
    with closing(Store(database, read_only=True)) as reader:
        assert db.query(reader.conn) == []
    assert db.import_evidence(database, path)["committed"] == {"observations": 2, "labels": 2}


def test_readiness_excludes_observational_and_future_labels(database, tmp_path):
    row = observation()
    row["label"]["available_at"] = 1040
    assert db.import_evidence(database, bundle(tmp_path / "controlled.json", row))["committed"]["labels"] == 1
    path = make_archive(tmp_path)
    with Archive(path) as archive, closing(Store(tmp_path / "other.db")) as source:
        rid = registered(source, archive)
        collection.capture(source, rid, archive)
    assert db.import_evidence(database, path)["committed"]["observations"] == 1
    with closing(Store(database, read_only=True)) as reader:
        artifact = collection.prepare_pairs(db.pairs(reader.conn))
        assert artifact == requested.artifact([row])
        assert readiness_report(artifact, 1030, 1040) == readiness_report(requested.artifact([row]), 1030, 1040)
        assert all(label is None for _, label in db.pairs(reader.conn, as_of=1040))


@pytest.mark.parametrize("router_mode", ["off", "shadow"])
async def test_fake_execution_v4_and_migrated_store_match(cfg, tmp_path, monkeypatch, router_mode):
    from orch.cold_start import DEFAULT
    from orch.export import rows

    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"test","type":"fix"}]}')
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t1")
    traces = []
    for migrated in (False, True):
        root = tmp_path / str(migrated)
        root.mkdir()
        monkeypatch.setenv("FAKE_STATE_DIR", str(root))
        path = root / "run.db"
        old_store(path, monkeypatch).close()
        if migrated:
            Store(path, existing_only=True).close()
        with closing(Store(path, migrate_evidence=False)) as store:
            assert store.schema_version() == (5 if migrated else 4)
            sup = Supervisor(replace(cfg, db_path=path, cwd=root, checks=["true"], require_checks=True,
                                     router=router_mode, topology_advice=TopologyPolicy(), max_attempts=2,
                                     cold_start=DEFAULT if router_mode == "shadow" else None), store)
            rid = await sup.run("synthetic migration comparison")
            original = store.run(rid)
            cfg_json = json.loads(original["config_json"])
            assert next(iter(rows(store)))["export_format_version"] == 6
            assert any(t["attempts"] == 2 for t in store.tasks(rid))
            trace = {
                "run": [original[k] for k in ("status", "topology", "workspace", "predictions", "budget_stop")],
                "advice": [(stage, entry["advice"]["recommendation"]) for stage, entry in
                           cfg_json["topology_advice"].items()],
                "attempts": [tuple(a[k] for k in (
                    "role", "backend", "model", "effort", "status", "retry_reason", "merge_status",
                    "pred_source", "pred_ms", "pred_success")) for a in store.attempts(rid)],
                "checks": [(c["kind"], c["passed"]) for c in store.checks(rid)],
            }
            traces.append(trace)
    assert traces[0] == traces[1]
