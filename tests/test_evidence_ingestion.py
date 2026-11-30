"""Archive-first integration over real SQLite, committed files, and fake agents."""

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from test_evidence_collection import checkout, make_archive, registered
from test_evidence_db import old_store
from test_requested_profile import observation

from orch import evidence_collection as collection
from orch import evidence_db as db
from orch import evidence_ingestion as ingestion
from orch import requested_evidence as requested
from orch.calibration import canonical, digest
from orch.cli import main
from orch.cold_start import DEFAULT
from orch.evidence_archive import Archive
from orch.evidence_cli import reconcile as recover_exports
from orch.store import Store, backup_database, connect_existing
from orch.supervisor import Supervisor
from orch.topology_advisor import TopologyPolicy


@pytest.mark.parametrize(("options", "outcome"), [
    ({}, "done"), ({"failure": "FAKE_FAIL_ONCE"}, "done"),
    ({"failure": "FAKE_FAIL_ALWAYS"}, "failed"), ({"checks": ["false"]}, "done"),
])
async def test_ordinary_ingestion_is_final_and_does_not_list_archive(cfg, tmp_path, monkeypatch, options, outcome):
    archive_path = make_archive(tmp_path, "synthetic")
    options = options.copy()
    failure = options.pop("failure", None)
    if failure:
        monkeypatch.setenv(failure, "t1")
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","title":"title","prompt":"secret","type":"fix"}]}')
    old_store(cfg.db_path, monkeypatch).close()
    with closing(Store(cfg.db_path, existing_only=True, read_only=True)) as source:
        backup_database(source.conn, tmp_path / "before.db")
    Store(cfg.db_path, existing_only=True).close()
    with closing(Store(cfg.db_path, migrate_evidence=False)) as store:
        sup = Supervisor(replace(cfg, cwd=checkout(tmp_path), evidence_archive=archive_path,
                                 evidence_db=cfg.db_path, max_attempts=2, **options), store)
        with monkeypatch.context() as patch:
            def forbidden(*_):
                pytest.fail("per-run ingestion enumerated the archive")
            patch.setattr(Archive, "names", forbidden)
            run = await sup.run("private prompt")
        row, = db.query(store.conn)
        assert row["local_run_id"] == run and row["outcome"] == outcome
        assert store.run(run)["status"] == outcome
        assert "evidence_db" not in store.run(run)["config_json"]
        assert row["label_count"] == 0
        with Archive(archive_path) as archive:
            original = collection.observation(archive, row["id"])
            assert original["sha256"] == row["sha256"]
            assert ingestion.ingest(archive, row["id"], cfg.db_path)["status"] == "identical"
        assert collection.prepare_pairs(db.pairs(store.conn))["rows"] == []
        if failure:
            assert original["record"]["tasks"][0]["retries"] == 1
        if options.get("checks"):
            assert any(c["attempt"] is None and c["passed"] is False for c in original["record"]["checks"])


@pytest.mark.parametrize("router", ["off", "shadow"])
async def test_collection_and_ingestion_match_execution_trace(cfg, tmp_path, monkeypatch, router):
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"test","type":"fix"}]}')
    monkeypatch.setenv("FAKE_FAIL_ONCE", "t1")
    archive_path = make_archive(tmp_path, "synthetic")
    traces = []
    for step in range(3):
        root = tmp_path / str(step)
        root.mkdir()
        path = root / "run.db"
        monkeypatch.setenv("FAKE_STATE_DIR", str(root))
        work = checkout(root)
        with closing(Store(path)) as store:
            sup = Supervisor(replace(cfg, db_path=path, cwd=work, checks=["true"], require_checks=True,
                                     router=router, topology_advice=TopologyPolicy(), max_attempts=2,
                                     cold_start=DEFAULT if router == "shadow" else None,
                                     evidence_archive=archive_path if step else None,
                                     evidence_db=path if step == 2 else None), store)
            run = await sup.run("fixture")
            original = store.run(run)
            cfg_json = json.loads(original["config_json"])
            traces.append({
                "run": [original[k] for k in ("status", "topology", "workspace", "predictions", "budget_stop")],
                "advice": [(stage, entry["advice"]["recommendation"]) for stage, entry in
                           cfg_json["topology_advice"].items()],
                "tasks": [tuple(t[k] for k in ("key", "depends_on", "status", "attempts")) for t in store.tasks(run)],
                "attempts": [tuple(a[k] for k in (
                    "role", "backend", "model", "effort", "status", "retry_reason", "merge_status",
                    "pred_source", "pred_ms", "pred_success")) for a in store.attempts(run)],
                "checks": [(c["kind"], c["passed"]) for c in store.checks(run)],
            })
            assert len(db.query(store.conn)) == int(step == 2)
    assert traces[0] == traces[1] == traces[2]


def _final(path, archive, *, outcome="done"):
    with closing(Store(path, migrate_evidence=False)) as store:
        run = registered(store, archive, complete=False)
        store.update_run(run, status=outcome, finished_at=time.time())
        _, identity = collection.capture(store, run, archive)
    return identity


def test_restore_and_relocated_archive_recheck_committed_rows(tmp_path):
    target = tmp_path / "target.db"
    restored = tmp_path / "restored.db"
    original = make_archive(tmp_path, "synthetic")
    with closing(Store(target)) as store:
        backup_database(store.conn, restored)
    with Archive(original) as archive:
        source = tmp_path / "source.db"
        id_ = _final(source, archive)
        assert ingestion.ingest(archive, id_, target)["committed"]["observations"] == 1
    relocated = tmp_path / "relocated"
    shutil.move(original, relocated)
    with Archive(relocated) as archive:
        assert ingestion.reconcile(archive, target, identity=id_)["duplicates"]["observations"] == 1
        assert ingestion.reconcile(archive, restored, identity=id_)["records"][0]["pending_observation"]
        assert ingestion.reconcile(archive, restored, apply=True)["committed"]["observations"] == 1
        assert ingestion.reconcile(archive, restored, apply=True)["committed"]["observations"] == 0


def test_checkpoint_and_attempless_abstention(tmp_path):
    path = tmp_path / "store.db"
    root = make_archive(tmp_path, "synthetic")
    with Archive(root) as archive, closing(Store(path)) as store:
        rid = registered(store, archive, complete=False)
        store.record_abstention(rid, None, "worker", '{"abstained":true,"reason":"no_eligible"}')
        _, identity = collection.capture(store, rid, archive, checkpoints=True)
        result = ingestion.reconcile(archive, path, apply=True)
        assert result["records"] == [{"id": identity, "status": "provisional"}] and not db.query(store.conn)
        store.update_run(rid, status="cancelled", finished_at=time.time())
        recovered = recover_exports(archive, SimpleNamespace(db=path, after_run=0, limit=10, run_id=rid,
                                                              checkpoints=True))
        assert recovered["runs"] == [{"run_id": rid, "status": "published", "observation": identity}]
        assert ingestion.reconcile(archive, path, apply=True)["committed"]["observations"] == 1
        row, = db.query(store.conn)
        assert row["local_run_id"] == rid and row["id"] == identity and row["outcome"] == "cancelled"
        doc, _ = next(db.pairs(store.conn))
        assert doc["record"]["attempts"] == [] and doc["record"]["routing"][0]["abstained"] is True


@pytest.mark.parametrize("point", ["before_commit", "after_commit"])
def test_process_exit_and_restart(tmp_path, point):
    target = tmp_path / "target.db"
    Store(target).close()
    path = make_archive(tmp_path, "synthetic")
    with Archive(path) as archive:
        identity = _final(tmp_path / "source.db", archive)
    script = """
import os, sys
from pathlib import Path
from orch import evidence_db as db
from orch import evidence_ingestion as ingestion
from orch.evidence_archive import Archive
phase, path, archive, identity = sys.argv[1:]
if phase == "before_commit":
    original = db._insert_observation
    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(71)
    db._insert_observation = interrupt
else:
    original = db.import_records
    def interrupt(*args, **kwargs):
        assert original(*args, **kwargs)["committed"]["observations"] == 1
        os._exit(71)
    db.import_records = interrupt
with Archive(Path(archive)) as source:
    ingestion.ingest(source, identity, Path(path))
"""
    assert subprocess.run([sys.executable, "-c", script, point, str(target), str(path), identity],
                          check=False).returncode == 71
    with Archive(path) as archive:
        result = ingestion.reconcile(archive, target, identity=identity, apply=True)
        assert result["status"] == "complete"
        assert result["committed"]["observations"] == (point == "before_commit")
        assert result["duplicates"]["observations"] == (point == "after_commit")


@pytest.mark.parametrize("failure", ["busy", "missing", "unmigrated", "permission", "full", "publication"])
async def test_failed_ingestion_does_not_change_execution(cfg, store, tmp_path, monkeypatch, failure):
    path = make_archive(tmp_path, "synthetic")
    target = tmp_path / "destination.db"
    if failure == "unmigrated":
        old_store(target, monkeypatch).close()
    elif failure != "missing":
        Store(target).close()
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"fixture"}]}')
    sup = Supervisor(replace(cfg, cwd=checkout(tmp_path), evidence_archive=path, evidence_db=target), store)
    with monkeypatch.context() as patch:
        if failure == "permission":
            def deny(*_, **__):
                raise PermissionError("private-destination")
            patch.setattr(db, "connect_existing", deny)
        elif failure == "full":
            original = db._insert_observation
            def full(*args, **kwargs):
                original(*args, **kwargs)
                raise sqlite3.OperationalError("database or disk is full")
            patch.setattr(db, "_insert_observation", full)
        elif failure == "publication":
            def publish_failure(*_, **__):
                raise OSError("private-archive")
            patch.setattr(Archive, "publish", publish_failure)
        if failure == "busy":
            with closing(connect_existing(target, read_only=False)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                run = await sup.run("fixture")
                writer.rollback()
        else:
            run = await sup.run("fixture")
    assert store.run(run)["status"] == "done"
    assert not any("private-" in log for log in sup.logs)
    expected = ("evidence export failed" if failure == "publication" else
                "ingestion unsupported" if failure == "unmigrated" else "ingestion deferred")
    assert any(expected in line for line in sup.logs)
    if failure == "busy":
        assert any("database_busy" in line for line in sup.logs)
    if failure == "missing":
        assert not target.exists()
        Store(target).close()
    if failure == "unmigrated":
        with closing(Store(target, read_only=True)) as old:
            assert old.schema_version() == 4
        Store(target, existing_only=True).close()
    with Archive(path) as archive:
        if failure == "publication":
            recovered = recover_exports(archive, SimpleNamespace(db=cfg.db_path, after_run=0, limit=10,
                                                                  run_id=run, checkpoints=False))
            assert recovered["runs"][0]["status"] == "published"
        assert ingestion.reconcile(archive, target, apply=True)["committed"]["observations"] == 1


def test_delayed_label_cli_and_out_of_order_recovery(tmp_path, capsys, monkeypatch):
    path = make_archive(tmp_path)
    target = tmp_path / "db"
    Store(target).close()
    monkeypatch.setenv("ORCH_EVIDENCE_ARCHIVE", str(path))
    monkeypatch.setenv("ORCH_EVIDENCE_DB", str(target))
    with Archive(path) as archive:
        id_ = _final(tmp_path / "exec", archive)
        assert ingestion.ingest(archive, id_, target)["status"] == "imported"
    argv = ["models", "archive", "attach", id_, "--verdict", "functional_pass", "--independent",
            "--integrity-confirmed", "--artifact", digest("result"), "--evaluator", digest("checker"),
            "--proof", digest("proof"), "--observed-at", datetime.now(timezone.utc).isoformat()]
    assert main(argv) == 0
    captured = capsys.readouterr()
    label = json.loads(captured.out)
    assert json.loads(captured.err)["ingestion"]["committed"] == {"observations": 0, "labels": 1}
    with closing(Store(target, read_only=True)) as reader:
        row, = db.query(reader.conn)
        assert label["original"] == row["sha256"]
        assert db.labels(reader.conn, id_) == [label]
    late = tmp_path / "late"
    Store(late).close()
    obs_file = path / f"run-{id_}.json"
    saved = tmp_path / obs_file.name
    obs_file.rename(saved)
    with Archive(path) as archive:
        report = ingestion.reconcile(archive, late, apply=True)
        assert report["status"] == "deferred" and report["records"][0]["status"] == "pending_observation"
    saved.rename(obs_file)
    with Archive(path) as archive:
        assert ingestion.reconcile(archive, late, apply=True)["committed"] == {"observations": 1, "labels": 1}


def test_limited_backfill_and_conflict_recovery(tmp_path):
    path = make_archive(tmp_path)
    target = tmp_path / "target"
    Store(target).close()
    with Archive(path) as archive:
        rows = [observation(f"controlled-{n}") for n in range(4)]
        by_id = {row["id"]: row for row in rows}
        ids = sorted(by_id)
        # Publish out of ID order and add an older identity during the sweep.
        collection.controlled(archive, requested.artifact(by_id[id_] for id_ in reversed(ids[1:])))
        first = ingestion.reconcile(archive, target, limit=1, apply=True)
        assert first["next_after"] == ids[1] and first["committed"] == {"observations": 1, "labels": 1}
        collection.controlled(archive, requested.artifact([by_id[ids[0]]]))
        second = ingestion.reconcile(archive, target, limit=2, after=first["next_after"], apply=True)
        assert second["committed"] == {"observations": 2, "labels": 2}
        repeated = ingestion.reconcile(archive, target, apply=True)
        assert repeated["committed"] == {"observations": 1, "labels": 1}
        assert ingestion.reconcile(archive, target)["duplicates"] == {"observations": 4, "labels": 4}
        file = path / f"controlled-{ids[0]}.json"
        changed = collection.controlled_document({**by_id[ids[0]], "wall_ms": 90})
        file.write_bytes(canonical(changed))
        # The original label prevents accepting the fork even before querying the Store.
        assert ingestion.reconcile(archive, target, identity=ids[0], apply=True)["status"] == "conflict"


def test_concurrent_managed_and_manual_import_multiple_stores(tmp_path):
    root = make_archive(tmp_path, "synthetic")
    dest = tmp_path / "aggregate"
    Store(dest).close()
    with Archive(root) as archive:
        identities = [_final(tmp_path / prefix, archive) for prefix in ("source1", "source2")]
    def ingest_group(index):
        if index % 2:
            return db.import_evidence(dest, root)["status"]
        with Archive(root) as archive:
            return ingestion.reconcile(archive, dest, identity=identities[0], apply=True)["status"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert set(pool.map(ingest_group, range(8))) == {"complete", "committed"}
    with closing(Store(dest, read_only=True)) as reader:
        rows = db.query(reader.conn)
        assert len(rows) == 2 and len({row["uid"] for row in rows}) == 2
        assert all(row["local_run_id"] is None for row in rows)
        assert not reader.runs()


def test_effective_config_and_cli_overrides(tmp_path, monkeypatch, capsys):
    path = make_archive(tmp_path, "synthetic")
    dest = tmp_path / "dest"
    Store(dest).close()
    argv = ["models", "archive", "ingestion-status"]
    monkeypatch.delenv("ORCH_EVIDENCE_ARCHIVE", raising=False)
    monkeypatch.delenv("ORCH_EVIDENCE_DB", raising=False)
    assert main(argv) == 0
    assert not json.loads(capsys.readouterr().out)["collection_enabled"]
    monkeypatch.setenv("ORCH_EVIDENCE_ARCHIVE", str(path))
    monkeypatch.setenv("ORCH_EVIDENCE_DB", str(dest))
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["schema_version"] == 5
    assert main([*argv, "--no-evidence-ingestion"]) == 0
    assert not json.loads(capsys.readouterr().out)["ingestion_enabled"]
    assert main([*argv, "--evidence-db", str(tmp_path / "missing")]) == 4
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("modification", ["unsupported", "digest"])
def test_reconciliation_reports_bad_archive_objects(tmp_path, modification):
    from orch.evidence_archive import sealed

    path = make_archive(tmp_path, "synthetic")
    target = tmp_path / "dest"
    Store(target).close()
    with Archive(path) as archive:
        identity = _final(tmp_path / "source", archive)
        doc = collection.observation(archive, identity)
        doc["kind"] = "orch_execution_observation_v99"
        if modification == "unsupported":
            doc = sealed({key: value for key, value in doc.items() if key != "sha256"})
        (path / f"run-{identity}.json").write_bytes(canonical(doc))
        result = ingestion.reconcile(archive, target, apply=True)
        assert result["status"] == "conflict"
        assert result["records"][0]["status"] == ("unsupported" if modification == "unsupported" else "rejected")


def test_packaged_revision_without_checkout(tmp_path, monkeypatch):
    from orch import gitutil

    data = tmp_path / "site-packages" / "orch" / "data"
    data.mkdir(parents=True)
    monkeypatch.setattr(gitutil, "__file__", str(data.parent / "gitutil.py"))
    stamp = data / "source-revision.txt"
    stamp.write_text("$Format:%H$\n")
    assert gitutil.orch_commit() is None
    stamp.write_text("a" * 40 + "\n")
    assert gitutil.orch_commit() == "a" * 40


@pytest.mark.parametrize("boundary", ["before_execution_commit", "after_execution_commit", "staged", "renamed"])
def test_publication_boundary_process_exit(tmp_path, boundary, monkeypatch):
    source = tmp_path / "execution"
    target = tmp_path / "destination"
    Store(target).close()
    path = make_archive(tmp_path, "synthetic")
    script = """
import os, stat, sys, time
from pathlib import Path
from orch import evidence_collection as collection
from orch.evidence_archive import Archive
from orch.store import Store
boundary, source, archive_path = sys.argv[1:]
with Archive(Path(archive_path)) as archive:
    store = Store(source)
    run = store.create_run("fixture", ".", {"_evidence_collection": collection.marker(archive)})
    if boundary == "before_execution_commit":
        store.conn.execute("UPDATE runs SET status='done', finished_at=? WHERE id=?", (time.time(), run))
        os._exit(61)
    store.update_run(run, status="done", finished_at=time.time())
    if boundary == "after_execution_commit":
        os._exit(61)
    if boundary == "staged":
        fsync = os.fsync
        def interrupt(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os._exit(61)
            fsync(fd)
        os.fsync = interrupt
    if boundary == "renamed":
        rename = os.rename
        def interrupt(*args, **kwargs):
            rename(*args, **kwargs)
            os._exit(61)
        os.rename = interrupt
    collection.capture(store, run, archive)
"""
    assert subprocess.run([sys.executable, "-c", script, boundary, str(source), str(path)],
                          check=False).returncode == 61
    with Archive(path) as archive:
        if boundary == "renamed":
            # Prove reconciliation re-establishes the skipped filesystem barrier
            # before opening a writer transaction.
            with monkeypatch.context() as patch:
                def fail_sync(_):
                    raise OSError("private filesystem failure")
                patch.setattr(Archive, "sync_publication", fail_sync)
                deferred = ingestion.reconcile(archive, target, apply=True)
                assert deferred["status"] == "deferred"
                assert deferred["committed"]["observations"] == 0
        else:
            recovered = recover_exports(archive, SimpleNamespace(db=source, after_run=0, limit=10,
                                                                  run_id=1, checkpoints=True))
            expected = "checkpoint" if boundary == "before_execution_commit" else "published"
            assert recovered["runs"][0]["status"] == expected
        count = int(boundary != "before_execution_commit")
        assert ingestion.reconcile(archive, target, apply=True)["committed"]["observations"] == count
        assert ingestion.reconcile(archive, target, apply=True)["duplicates"]["observations"] == count


def test_destination_replaced_between_inspection_and_import(tmp_path, monkeypatch):
    target = tmp_path / "target"
    parked = tmp_path / "parked"
    replacement = tmp_path / "replacement"
    Store(target).close()
    Store(replacement).close()
    path = make_archive(tmp_path, "synthetic")
    with Archive(path) as archive:
        _final(tmp_path / "source", archive)
        original = db.import_records
        def replace_target(*args, **kwargs):
            target.rename(parked)
            replacement.rename(target)
            return original(*args, **kwargs)
        monkeypatch.setattr(db, "import_records", replace_target)
        result = ingestion.reconcile(archive, target, apply=True)
        assert result["status"] == "deferred" and result["destination_changed"]
        assert result["records"][0]["reason"] == "destination_changed"
        assert result["committed"]["observations"] == 0
    for candidate in (target, parked):
        with closing(Store(candidate, read_only=True)) as store:
            assert not db.query(store.conn)


def test_complete_status_requires_existing_native_facts(tmp_path):
    target = tmp_path / "target"
    path = make_archive(tmp_path, "synthetic")
    with Archive(path) as archive:
        identity = _final(target, archive)
        assert ingestion.ingest(archive, identity, target)["committed"]["observations"] == 1
        with closing(Store(target)) as store:
            store.update_run(1, status="failed")
        report = ingestion.reconcile(archive, target, identity=identity, apply=True)
        assert report["status"] == "conflict"
        assert report["committed"]["observations"] == 0
        with closing(Store(target)) as store:
            store.update_run(1, config_json="{}")
        assert ingestion.ingest(archive, identity, target)["status"] == "conflicting"


def test_unexpected_importer_exception_preserves_partial_page(tmp_path, monkeypatch, capsys):
    target = tmp_path / "target"
    path = make_archive(tmp_path, "synthetic")
    Store(target).close()
    with Archive(path) as archive:
        for i in range(2):
            _final(tmp_path / f"source-{i}", archive)
    original = db.import_records
    requested_calls = []
    def fail_second(*args, **kwargs):
        requested_calls.append(True)
        if len(requested_calls) == 2:
            raise RuntimeError("sk-fixture-secret")
        return original(*args, **kwargs)
    monkeypatch.setattr(db, "import_records", fail_second)
    argv = ["models", "archive", "--archive", str(path), "ingest", "--evidence-db", str(target)]
    assert main(argv) == 4
    result = capsys.readouterr()
    assert "sk-fixture-secret" not in result.out + result.err
    assert json.loads(result.out)["committed"]["observations"] == 1
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["committed"]["observations"] == 1


def test_empty_environment_disabled_and_relative_paths_are_invocation_relative(tmp_path, monkeypatch, capsys):
    from orch.cli import build_parser

    for key in ("ORCH_EVIDENCE_DB", "ORCH_EVIDENCE_ARCHIVE"):
        monkeypatch.setenv(key, "")
    parsed = build_parser().parse_args(["run", "fixture"])
    assert parsed.evidence_db is None and parsed.evidence_archive is None
    path = make_archive(tmp_path, "synthetic")
    target = tmp_path / "target"
    Store(target).close()
    before = target.read_bytes()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ORCH_EVIDENCE_ARCHIVE", path.name)
    monkeypatch.setenv("ORCH_EVIDENCE_DB", target.name)
    assert main(["models", "archive", "ingestion-status"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["collection_enabled"] and report["ingestion_enabled"]
    assert report["destination"] == digest(str(target))
    assert target.read_bytes() == before


def test_editable_revision_requires_clean_packaged_source(tmp_path, monkeypatch):
    from orch import gitutil

    package = tmp_path / "src" / "orch"
    package.mkdir(parents=True)
    module = package / "gitutil.py"
    module.write_text("# clean\n")
    gitutil.git(tmp_path, "init", "-q")
    gitutil.git(tmp_path, "add", ".")
    gitutil.git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                "-c", "core.hooksPath=/dev/null", "commit", "-qm", "fixture")
    monkeypatch.setattr(gitutil, "__file__", str(module))
    assert gitutil.orch_commit() == gitutil.head_commit(tmp_path)
    module.write_text("# modified\n")
    assert gitutil.orch_commit() is None


def test_restored_observation_keeps_receipt_and_recovers_late_label(tmp_path, monkeypatch):
    target = tmp_path / "target"
    restored = tmp_path / "restored"
    path = make_archive(tmp_path)
    Store(target).close()
    with Archive(path) as archive:
        identity = _final(tmp_path / "source", archive)
        assert ingestion.ingest(archive, identity, target)["committed"]["observations"] == 1
        with closing(Store(target, read_only=True)) as store:
            original, = db.query(store.conn)
            backup_database(store.conn, restored)
        now = time.time()
        label = collection.attach(archive, identity, "manual_pass", digest("artifact"), digest("manual"),
                                  digest("report"), now, now)
        # Restored file timestamps are unrelated to visibility or availability.
        (path / f"label-{identity}.json").touch()
        monkeypatch.setattr(db.time, "time", lambda: now - 3600)
        assert ingestion.ingest(archive, identity, target)["committed"]["labels"] == 1
        result = ingestion.reconcile(archive, restored, identity=identity, apply=True)
        assert result["committed"] == {"observations": 0, "labels": 1}
    with closing(Store(restored, read_only=True)) as store:
        current, = db.query(store.conn)
        assert current["received_at"] == original["received_at"]
        assert current["sha256"] == original["sha256"]
        assert db.labels(store.conn, identity) == [label]


async def test_independent_repositories_share_explicit_evidence_store(cfg, tmp_path, monkeypatch):
    from orch import gitutil

    dest = tmp_path / "aggregate.db"
    with closing(Store(dest)) as store:
        assert store.create_run("unrelated", "/", {}) == 1
    archive_path = make_archive(tmp_path, "synthetic")
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"fixture"}]}')
    identities = []
    for n in range(2):
        root = tmp_path / f"project{n}"
        root.mkdir()
        workspace = checkout(root)
        gitutil.git(workspace, "init", "-q")
        gitutil.git(workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                    "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-qm", "fixture")
        monkeypatch.setenv("FAKE_STATE_DIR", str(root))
        if n == 1:
            monkeypatch.setenv("FAKE_WRITE", "fixture.txt=fixture")
        path = root / "execution.db"
        with closing(Store(path)) as store:
            run = await Supervisor(replace(cfg, cwd=workspace, db_path=path, evidence_archive=archive_path,
                                           evidence_db=dest), store).run("fixture")
            expected = "failed" if n == 0 else "done"
            assert run == 1 and store.run(run)["status"] == expected
            assert any(a["status"] == "no_changes" for a in store.attempts(run)) == (n == 0)
            identities.append(json.loads(store.run(run)["config_json"])["_evidence_collection"]["uid"])
            assert db.query(store.conn) == []
    with closing(Store(dest, read_only=True)) as aggregate:
        rows = db.query(aggregate.conn)
        assert len({r["id"] for r in rows}) == 2
        assert {r["uid"] for r in rows} == set(identities)
        assert all(r["local_run_id"] is None for r in rows)
        assert [run["prompt"] for run in aggregate.runs()] == ["unrelated"]
