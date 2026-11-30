"""Lifecycle, integrity and privacy tests over disposable Stores and fake agents."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_requested_profile import observation

from orch import evidence_collection as evidence
from orch import requested_evidence as requested
from orch.cli import main
from orch.evidence_archive import Archive, sealed
from orch.evidence_cli import readiness_report, reconcile
from orch.store import SCHEMA_VERSION, Store
from orch.supervisor import Supervisor
from orch.topology_advisor import TopologyPolicy


def make_archive(tmp_path, mode="observational"):
    with Archive(tmp_path / "archive", initialize=mode):
        pass
    return tmp_path / "archive"


def checkout(tmp_path):
    cwd = tmp_path / "work"
    cwd.mkdir()
    return cwd


def registered(store, archive, *, complete=True):
    rid = store.create_run("PRIVATE PROMPT", "/private/workdir", {"_evidence_collection": evidence.marker(archive)})
    if complete:
        store.update_run(rid, status="failed", finished_at=time.time())
    return rid


@pytest.mark.parametrize(("failure", "outcome"), [(None, "done"), ("FAKE_FAIL_ONCE", "done"),
                                                 ("FAKE_FAIL_ALWAYS", "failed")])
async def test_automatic_final_capture(cfg, store, tmp_path, monkeypatch, failure, outcome):
    from orch.store import Store

    archive_path = make_archive(tmp_path, "synthetic")
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [{"id": "t1", "title": "private title", "prompt": "secret goal",
                                                         "type": "fix", "size": "s", "files": ["secret.py"]}]}))
    if failure:
        monkeypatch.setenv(failure, "t1")
    sup = Supervisor(replace(cfg, cwd=checkout(tmp_path), max_attempts=2, evidence_archive=archive_path,
                             topology_advice=TopologyPolicy()), store)
    run = await sup.run("PRIVATE PROMPT sk-secret-key")
    assert store.run(run)["status"] == outcome
    with Archive(archive_path) as archive:
        final, = list(evidence.observations(archive))
        assert final["record"]["status"] == outcome
        assert final["record"]["run_id"] == run and final["requested"] is None
        assert final["record"]["post_plan"]["frontier"] == 1
        assert "PRIVATE PROMPT" not in json.dumps(final) and "secret.py" not in json.dumps(final)
        assert final["record"]["tasks"][0]["retries"] == bool(failure)
        with pytest.raises(ValueError, match="synthetic"):
            evidence.prepared(archive)
    assert store.schema_version() == SCHEMA_VERSION
    with closing(Store(cfg.db_path, read_only=True)) as reader:
        assert reader.run(run)["finished_at"] is not None


@pytest.mark.parametrize(("check", "reason"), [("false", "check_failed"), ("true", None)])
async def test_checks_remain_observations_not_acceptance(cfg, store, tmp_path, monkeypatch, check, reason):
    path = make_archive(tmp_path, "synthetic")
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"test"}]}')
    run = await Supervisor(replace(cfg, cwd=checkout(tmp_path), checks=[check], require_checks=True, max_attempts=1,
                                   evidence_archive=path), store).run("fixture")
    with Archive(path) as archive:
        item, = evidence.observations(archive)
        assert item["record"]["run_id"] == run
        assert any(a["reason"] == reason for a in item["record"]["attempts"] if a["role"] == "worker")
        assert any(c["passed"] == (check == "true") for c in item["record"]["checks"])
        assert evidence.accepted_label(archive, item) is None


def test_checkpoint_recovery_and_attemptless_abstention(tmp_path, capsys):
    path = make_archive(tmp_path)
    db = tmp_path / "runs.db"
    with Archive(path) as archive, closing(Store(db)) as store:
        rid = registered(store, archive, complete=False)
        store.record_abstention(rid, None, "worker", json.dumps({"abstained": True, "reason": "no_eligible"}))
        args = SimpleNamespace(db=db, after_run=0, limit=100, run_id=None, checkpoints=True)
        first = reconcile(archive, args)
        assert first["runs"][0]["status"] == "checkpoint"
        assert reconcile(archive, args)["runs"][0]["status"] == "checkpoint_duplicate"
        assert evidence.quality(archive, time.time())["observations"] == 0
        assert first["retry_run_ids"] == [rid]
        store.update_run(rid, status="cancelled", finished_at=time.time())
        assert reconcile(archive, args)["runs"][0]["status"] == "published"
        assert reconcile(archive, args)["runs"][0]["status"] == "duplicate"
        doc = evidence.observation(archive, first["runs"][0]["observation"])
        assert doc["record"]["status"] == "cancelled"
        assert doc["record"]["attempts"] == []
        assert doc["record"]["routing"][0]["abstained"] is True
        report = evidence.quality(archive, time.time())
        assert report["observations"] == 1 and report["totals"]["checkpoints"] == 1
    before = db.read_bytes()
    assert main(["models", "archive", "--archive", str(path), "reconcile", "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["runs"][0]["status"] == "duplicate"
    assert db.read_bytes() == before


async def test_publish_failure_keeps_execution_and_reconciles(cfg, store, tmp_path, monkeypatch):
    path = make_archive(tmp_path, "synthetic")
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"test"}]}')
    real = Archive.publish

    def break_publication(self, name, *args, **kwargs):
        if name.startswith("run-"):
            raise OSError("private-path")
        return real(self, name, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Archive, "publish", break_publication)
        sup = Supervisor(replace(cfg, cwd=checkout(tmp_path), evidence_archive=path), store)
        rid = await sup.run("fixture")
    assert store.run(rid)["status"] == "done"
    assert any("evidence export failed (OSError)" in line for line in sup.logs)
    assert not any("private-path" in line for line in sup.logs)
    with Archive(path) as archive:
        assert evidence.capture(store, rid, archive)[0] == "published"


def test_uid_dedup_and_concurrent_publication(tmp_path):
    path = make_archive(tmp_path)
    runs = []
    with Archive(path) as archive:
        for n in range(2):
            db = tmp_path / f"db{n}.sqlite"
            with closing(Store(db)) as store:
                rid = registered(store, archive)
                assert rid == 1
                runs.append((db, rid))
        # A restored backup preserves the registration marker and original stable ID.
        original_db, rid = runs[0]
        backup = tmp_path / "backup.sqlite"
        with closing(Store(original_db, read_only=True)) as source, closing(Store(backup)) as dest:
            source.conn.backup(dest.conn)

    def export(item):
        db, rid = item
        with Archive(path) as archive, closing(Store(db, read_only=True)) as store:
            return evidence.capture(store, rid, archive)

    with ThreadPoolExecutor(max_workers=4) as pool:
        result = list(pool.map(export, [*runs, runs[0], (backup, rid)]))
    assert len({id_ for _, id_ in result}) == 2
    assert sorted(status for status, _ in result) == ["duplicate", "duplicate", "published", "published"]


def test_private_link_integrity_and_conflicting_content(tmp_path):
    path = make_archive(tmp_path)
    target = tmp_path / "target.json"
    target.write_text(json.dumps(sealed({"value": 1})))
    target.chmod(0o600)
    with Archive(path) as archive:
        name = "run-" + "1" * 64 + ".json"
        (path / name).symlink_to(target)
        with pytest.raises(OSError):
            archive.read(name)
        with pytest.raises(OSError):
            archive.publish(name, sealed({"value": 2}))
        assert json.loads(target.read_text())["value"] == 1
        with pytest.raises(ValueError, match="name"):
            archive.read("../target.json")
        file_name = "run-" + "2" * 64 + ".json"
        archive.publish(file_name, sealed({"value": 1}))
        with pytest.raises(ValueError, match="conflicting"):
            archive.publish(file_name, sealed({"value": 2}))
        (path / file_name).write_text('{"value":0}')
        with pytest.raises(ValueError, match="digest"):
            archive.read(file_name)
    link = tmp_path / "linked"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="link-free"):
        Archive(link)


def test_manual_acceptance_cannot_become_functional_and_label_is_immutable(tmp_path, capsys):
    path = make_archive(tmp_path)
    with Archive(path) as archive, closing(Store(tmp_path / "db.sqlite")) as store:
        run = registered(store, archive)
        _, id_ = evidence.capture(store, run, archive)
        before = evidence.observation(archive, id_)
        now = time.time()
        label = evidence.attach(archive, id_, "manual_pass", "a" * 64, "b" * 64, "c" * 64, now, now)
        assert not label["result"]["functional_tests"]
        assert label["provenance"] == "manual_operator"
        with pytest.raises(ValueError, match="conflicting"):
            evidence.attach(archive, id_, "functional_pass", "a" * 64, "b" * 64, "c" * 64, now, now)
        assert evidence.observation(archive, id_) == before
        result = evidence.quality(archive, time.time())
        assert result["coverage"]["functional_label"] == {"known": 0, "denominator": 1}
    assert main(["models", "archive", "--archive", str(path), "show", id_]) == 0
    assert json.loads(capsys.readouterr().out)["acceptance"]["result"]["verdict"] == "manual_pass"


def test_controlled_round_trip_quality_and_readiness(tmp_path):
    path = make_archive(tmp_path)
    low = observation("low", effort="low", family="matched", case="same")
    high = observation("high", effort="high", family="matched", case="same")
    pair = requested.artifact([low, high])
    with Archive(path) as archive, closing(Store(tmp_path / "ordinary.db")) as store:
        evidence.controlled(archive, pair)
        evidence.controlled(archive, pair)
        rid = registered(store, archive)
        evidence.capture(store, rid, archive)
        assert evidence.prepared(archive) == pair
        conflicting = {**low, "unit": "different"}
        conflicting["id"] = requested.identity(conflicting)
        conflicting["label"] = None
        with pytest.raises(ValueError, match="duplicate source run identity"):
            evidence.controlled(archive, requested.artifact([conflicting]))
        quality = evidence.quality(archive, time.time())
        assert quality["groups"]["provenance"] == {"controlled": 2, "observational": 1}
        assert quality["distinct_declared_families"] == 1
        result = readiness_report(evidence.prepared(archive), 3000, None)
        gap, = result["count_gaps"]
        assert gap["minimum_additional_training_families"] == 19
        assert gap["minimum_additional_holdout_families"] == 20
        assert not result["count_is_sufficient"]


def test_redaction_and_worker_overlap():
    assert evidence.symbol("sk-secret-token") is None
    assert evidence.symbol("/private/path") is None
    assert evidence.symbol("codex") == "codex"
    def worker(start, end):
        return {"role": "worker", "started": True, "timing": "measured", "started_at": start, "finished_at": end}
    assert evidence.overlap([worker(1, 2), worker(2, 3)]) == 1
    assert evidence.overlap([worker(1, 3), worker(2, 3)]) == 2
    assert evidence.overlap([worker(1, None)]) is None


async def test_archive_inside_checkout_is_never_registered(cfg, store, tmp_path, monkeypatch):
    path = make_archive(tmp_path, "synthetic")
    monkeypatch.setenv("FAKE_PLAN", '{"tasks":[{"id":"t1","prompt":"test"}]}')
    sup = Supervisor(replace(cfg, evidence_archive=path), store)
    rid = await sup.run("fixture")
    assert store.run(rid)["status"] == "done"
    assert "_evidence_collection" not in json.loads(store.run(rid)["config_json"])
    assert any("evidence export failed" in line for line in sup.logs)


def test_hard_links_special_files_and_post_rename_recovery(tmp_path, monkeypatch):
    import os
    import stat

    path = make_archive(tmp_path)
    with Archive(path) as archive, closing(Store(tmp_path / "test.db")) as store:
        rid = registered(store, archive)
        actual_fsync = os.fsync

        def interrupted_directory_sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("interrupted after rename")
            actual_fsync(fd)

        with monkeypatch.context() as scoped:
            scoped.setattr(os, "fsync", interrupted_directory_sync)
            with pytest.raises(OSError, match="after rename"):
                evidence.capture(store, rid, archive)
        final, = evidence.observations(archive)
        assert evidence.capture(store, rid, archive) == ("duplicate", final["id"])
        # A second hard link gives another path to mutate the same inode.
        committed = path / f"run-{final['id']}.json"
        outside = tmp_path / "alias.json"
        os.link(committed, outside)
        with pytest.raises(ValueError, match="unsafe archive object"):
            evidence.capture(store, rid, archive)
        outside.unlink()
        assert evidence.capture(store, rid, archive)[0] == "duplicate"
        fifo = "run-" + "f" * 64 + ".json"
        os.mkfifo(path / fifo, mode=0o600)
        with pytest.raises(ValueError, match="unsafe archive object"):
            archive.read(fifo)
        (path / fifo).unlink()
        (path / ".stage-interrupted").write_text('{"unfinished":')
        assert list(evidence.observations(archive)) == [final]


def test_divergent_database_copies_cannot_both_publish(tmp_path):
    path = make_archive(tmp_path)
    database, backup = tmp_path / "original.db", tmp_path / "fork.db"
    with Archive(path) as archive, closing(Store(database)) as original, closing(Store(backup)) as fork:
        run = registered(original, archive)
        original.conn.backup(fork.conn)
        fork.update_run(run, status="cancelled")

    def exporter(db):
        with Archive(path) as archive, closing(Store(db, read_only=True)) as store:
            return evidence.capture(store, run, archive)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(exporter, db) for db in (database, backup)]
        published = []
        for item in pending:
            try:
                published.append(item.result())
            except ValueError as exc:
                assert "conflicting immutable evidence" in str(exc)
    assert len(published) == 1 and published[0][0] == "published"
    with Archive(path) as archive:
        assert len(list(evidence.observations(archive))) == 1


def test_concurrent_controlled_aliases_enforce_source_run_uniqueness(tmp_path):
    path = make_archive(tmp_path)
    row = observation("source-run", verdict=None)
    alias = {**row, "unit": "aliased"}
    alias["id"] = requested.identity(alias)

    def import_artifact(item):
        with Archive(path) as archive:
            evidence.controlled(archive, requested.artifact([item]))

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(import_artifact, item) for item in (row, alias)]
        assert sum(p.exception() is None for p in pending) == 1
        error, = [p.exception() for p in pending if p.exception() is not None]
        assert "duplicate source run identity" in str(error)
    with Archive(path) as archive:
        assert len(evidence.prepared(archive)["rows"]) == 1


def test_controlled_missing_delivery_binding_and_secret_markers_fail_closed(tmp_path):
    path = make_archive(tmp_path)
    row = {**observation("fixture", verdict=None), "artifact": None, "evaluator": None}
    with Archive(path) as archive:
        clean = requested.artifact([row])
        for contaminated in ({**row, "scope": {**row["scope"], "workspace": "account_hidden"}},
                             {**row, "task": {**row["task"], "type": "ghp_secretsmark"}},
                             {**row, "original_id": "controlled/sk-private-token"}):
            with pytest.raises(ValueError, match="sensitive requested metadata"):
                evidence.controlled(archive, requested.artifact([row, contaminated] if row["id"] != contaminated["id"]
                                                              else [contaminated]))
            assert not list(evidence.observations(archive))
        evidence.controlled(archive, clean)
        with pytest.raises(ValueError, match="no recorded delivery binding"):
            evidence.attach(archive, row["id"], "functional_pass", "a"*64, "b"*64, "c"*64,
                            time.time(), time.time(), integrity_confirmed=True)
        assert evidence.accepted_label(archive, evidence.observation(archive, row["id"])) is None


def test_partial_resources_and_censored_timing_are_not_complete(tmp_path):
    path = make_archive(tmp_path)
    full = observation("full")
    partial = observation("partial")
    last = {**partial["attempts"][-1], "usage": None, "cost_usd": None, "timing": "censored"}
    partial = {**partial, "attempts": [*partial["attempts"], {**last, "id": "extra"}],
               "timing": "censored", "execution": "cancelled"}
    with Archive(path) as archive:
        evidence.controlled(archive, requested.artifact([full, partial]))
        report = evidence.quality(archive, time.time())
        assert report["coverage"]["tokens"] == {"known": 1, "denominator": 2}
        assert report["resource_coverage"]["tokens"] == {"complete": 1, "partial": 1, "missing": 0, "denominator": 2}
        assert report["resource_coverage"]["api_equivalent_cost"]["partial"] == 1
        assert report["totals"]["censored_wall_time"] == 1
