"""Offline reconciliation against sealed fixture evidence and disposable stores."""

from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess

import pytest
from test_batch_runner import (  # noqa: F401
    batch, candidate_policy, case_files, codex_setup, fake_operator, fixture_code_mode_host,
    invoke, observer, public_test_bundle, rules, saved_login,
)
from test_benchmark_manifest import specification

from orch import benchmark_catalog, benchmark_closeout as closeout, benchmark_manifest as manifest
from orch import evidence_ingestion, evidence_scope
from orch.calibration import digest
from orch.evidence_archive import Archive, sealed, verify
from orch.execution_facts import KEY, ExecutionFacts
from orch.store import Store


def register(root, name, spec=None):
    with Archive(root / name, initialize="synthetic") as archive:
        plan = manifest.register(archive, spec or specification())
    return {"batch": plan["sha256"], "archive": name}, plan


def forbid(*args, **kwargs):
    pytest.fail("offline closeout attempted a process, network call or import")


def test_multiple_batches_incomplete_invalid_and_conflicting(tmp_path, monkeypatch):
    left, plan = register(tmp_path, "left")
    spec = specification()
    spec["seed"] += 1
    right, other = register(tmp_path, "right", spec)
    first, second = plan["cells"][:2]
    with Archive(tmp_path / "left") as archive:
        for cell in (first, second):
            manifest.claim(archive, left["batch"], cell["id"])
        manifest.finish(archive, left["batch"], first["id"], "invalid", None, None)

    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr(socket, "socket", forbid)
    monkeypatch.setattr(evidence_ingestion, "_apply", forbid)
    inventory = {"schema": 1, "batches": [left, right]}
    report = closeout.reconcile(tmp_path, inventory)
    verify(report)
    verify(report["ingestion"])
    assert report == closeout.reconcile(tmp_path, {**inventory, "batches": [right, left]})
    assert report["summary"]["assignments"] == len(plan["cells"]) + len(other["cells"])
    assert report["summary"]["claims"] == 2
    assert report["summary"]["outcomes"]["invalid"] == 1
    assert report["summary"]["outcomes"]["claimed_do_not_rerun"] == 1
    assert report["summary"]["resources"]["wall_ms"]["subtotal"] is None
    assert len(report["ingestion"]["quarantined"]) == 2

    with Archive(tmp_path / "copy", initialize="synthetic") as archive:
        manifest.register(archive, specification())
        manifest.claim(archive, left["batch"], first["id"])
        manifest.finish(archive, left["batch"], first["id"], "interrupted", None, None)
    inventory["batches"].append({**left, "archive": "copy"})
    assert any(x["finding"] == "conflicting copies of batch"
               for x in closeout.reconcile(tmp_path, inventory)["ingestion"]["findings"])
    filename = tmp_path / "left" / f"batch-{left['batch']}.json"
    filename.write_bytes(filename.read_bytes().replace(b'"seed":1', b'"seed":9'))
    assert closeout.reconcile(tmp_path, inventory)["ingestion"]["findings"][0]["finding"].startswith("unverifiable")


def test_interrupted_closeout_reconciles_admissions_with_wal_readback(tmp_path, monkeypatch):
    item, plan = register(tmp_path, "batch")
    cell = next(cell for cell in plan["cells"] if cell["config"]["strategy"] == "rules")
    cell_id = cell["id"]
    with Archive(tmp_path / "batch") as archive:
        manifest.claim(archive, item["batch"], cell_id)

    case = tmp_path / "case"
    case.mkdir()
    for sequence, role in enumerate(("verification", "planner", "worker", "reviewer"), 1):
        profile = cell["config"]["planner" if role == "verification" else role]
        journal = sealed({"batch": item["batch"], "cell": cell_id, "role": role,
                          "profile": profile, "sequence": sequence, "admission_mills": 65})
        (case / f"batch-admission-{role}.json").write_text(json.dumps(journal))

    # Keep the WAL open so the incomplete execution is visible only via the DB and its sidecars.
    with closing(Store(case / "execution.db")) as store:
        assert store.conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        store.conn.execute("PRAGMA wal_autocheckpoint=0")
        run = store.create_run("fixture", ".", {})
        attempts = {}
        for role in ("planner", "worker"):
            backend, model, effort = cell["config"][role].split(":")
            attempts[role] = store.start_attempt(run, None, role, role, backend, model, effort)
        facts = ExecutionFacts(process_started=True, process_status="ok")
        store.update_attempt(attempts["planner"], result_json=json.dumps({
            KEY: facts.record("codex", read_only=False, cli_version="fixture", custom_config=False),
        }))

        monkeypatch.setattr(subprocess, "Popen", forbid)
        monkeypatch.setattr(socket, "socket", forbid)
        monkeypatch.setattr(evidence_ingestion, "_apply", forbid)
        inventory = {"schema": 1, "batches": [{**item, "cases": {cell_id: "case"}}]}
        before = {p.name: p.read_bytes() for p in case.iterdir()}
        assert before["execution.db-wal"]
        report = closeout.reconcile(tmp_path, inventory)
        assert report == closeout.reconcile(tmp_path, inventory)
        assert before == {p.name: p.read_bytes() for p in case.iterdir()}

    row = next(row for row in report["assignments"] if row["cell"] == cell_id)
    assert row["outcome"] == "claimed_do_not_rerun"
    assert row["result_sha256"] is None
    assert row["usage_basis"] == "partial_native_readback"
    assert [journal["sequence"] for journal in row["admissions"]] == [1, 2, 3, 4]
    assert sorted((entry["admission_sequence"], entry["role"], entry.get("attempt_id"), entry["process_started"])
                  for entry in row["usage"]) == [
        (1, "verification", None, None),
        (2, "planner", attempts["planner"], True),
        (3, "worker", attempts["worker"], None),
        (4, "reviewer", None, None),
    ]
    assert report["summary"]["admission_mills"] == 260
    assert report["summary"]["confirmed_starts"] == 1
    assert report["summary"]["unknown_start_records"] == 3
    for metric in ("wall_ms", "input_tokens", "api_equivalent_usd"):
        assert report["summary"]["resources"][metric]["subtotal"] is None
        assert report["summary"]["resources"][metric]["missing"] == 1


def test_split_overlap_and_snapshot_path_alias(tmp_path):
    left, _ = register(tmp_path, "left")
    spec = specification()
    spec["families"][0]["window"] = "holdout"
    right, _ = register(tmp_path, "right", spec)
    inventory = {"schema": 1, "batches": [left, right]}
    result = closeout.reconcile(tmp_path, inventory)
    assert sum("training and holdout family overlap" in row["findings"] for row in result["assignments"]) == 6
    inventory["destinations"] = {key: {"id": key, "snapshot": "same.db"} for key in closeout.SPLITS}
    with pytest.raises(ValueError, match="distinct"):
        closeout.reconcile(tmp_path, inventory)


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["unattended"], indirect=True)
def test_closeout_native_evidence_exports_and_destinations(batch, tmp_path, monkeypatch, capsys):
    authority_path, authority, plan = batch
    assert invoke(authority_path, authority, "--unattended") == 0
    root = authority_path.parent
    capsys.readouterr()
    original = next(root.glob("results-*"))
    duplicate = root / "duplicate-export"
    shutil.copytree(original, duplicate)
    def relative(path):
        return str(path.relative_to(root))

    cases = {key: relative(Path(entry["execution"]["directory"]) / "run")
             for key, entry in authority["cases"].items()}
    item = {"batch": plan["sha256"], "archive": relative(Path(authority["archive"])),
            "exports": [relative(original), relative(duplicate)], "cases": cases, "suite": "suite-1"}
    catalog_dir = root / "catalog"
    catalog_dir.mkdir()
    item["suites"] = {}
    for split in closeout.SPLITS:
        cell = next(c for c in plan["cells"] if c["window"] == split)
        request = closeout.read_json((root / cases[cell["id"]]).parent / "request.review.json")
        definition = {key: cell[key] for key in benchmark_catalog.IDENTITY_FIELDS}
        definition.update(name="Fixture", parent=None, category="maintenance", difficulty="easy",
                          descriptor=digest(cell["planner_descriptor"]),
                          validator={key: request.get(key) for key in (
                              "class", "source", "baseline_sha256", "baseline_failure", "test",
                              "test_sha256", "bundle_sha256", "checkout_max_bytes")},
                          oracle={"scheme": "routine-evaluator-v1", "digest": cell["evaluator"]})
        suite = sealed({"kind": benchmark_catalog.KIND, "name": "fixture-" + split,
                        "version": "1.0.0", "window": split, "protocol": manifest.UNATTENDED,
                        "families": [definition]})
        benchmark_catalog.publish(catalog_dir, suite)
        item["suites"][split] = suite["sha256"]
    inventory = {"schema": 1, "batches": [item], "catalog": "catalog"}
    unbound = closeout.reconcile(root, inventory)
    catalog = benchmark_catalog.load(catalog_dir)
    destinations = {split: {"id": split, "snapshot": split + ".db"} for split in closeout.SPLITS}
    for split, target in destinations.items():
        scope = evidence_scope.from_closeout(unbound, split, catalog)
        evidence_scope.initialize(root / target["snapshot"], scope)
    inventory["destinations"] = destinations

    report = closeout.reconcile(root, inventory)
    assert report["ingestion"]["quarantined"] == []
    assert {profile["suite_sha256"] for profile in report["profiles"]} == set(item["suites"].values())
    assert report["summary"]["verified_functional"] == {"fail": 2, "pass": 2}
    assert report["summary"]["confirmed_starts"] == 18
    assert report["summary"]["resources"]["wall_ms"]["missing"] == 6
    assert sum(x["duplicate_results"] for x in report["exports"][item["batch"]]["records"]) == 1
    splits = report["ingestion"]["splits"]
    assert not set(splits["holdout"]["allowlist"]) & set(splits["training"]["allowlist"])
    assert splits["training"]["after"] == {"observations": 2, "labels": 2}
    oid = splits["training"]["allowlist"][0]
    entry = next(x for x in splits["training"]["records"] if x["observation"] == oid)
    target = root / "training.db"
    with Archive(root / entry["source_archive"]) as source:
        assert evidence_ingestion.ingest(source, oid, root / "holdout.db")["status"] == "rejected"
        assert evidence_ingestion.ingest(source, oid, target)["status"] == "imported"

    with monkeypatch.context() as offline:
        offline.setattr(subprocess, "Popen", forbid)
        offline.setattr(socket, "socket", forbid)
        offline.setattr(evidence_ingestion, "_apply", forbid)
        paths = [p for db_root in (root, *(root / path for path in cases.values()))
                 for p in db_root.glob("*.db*")]
        before = {p: sha256(p.read_bytes()).hexdigest() for p in paths}
        replay = closeout.reconcile(root, inventory)
        assert before == {p: sha256(p.read_bytes()).hexdigest() for p in paths}
        train = replay["ingestion"]["splits"]["training"]
        assert [x["status"] for x in train["records"]] == ["identical", "pending"]
        assert train["before"] == {"observations": 1, "labels": 1}
        assert train["after"] == {"observations": 2, "labels": 2}
        copied = deepcopy(inventory)
        copied["batches"][0]["exports"].reverse()
        assert closeout.reconcile(root, copied) == replay
        assert "Duplicate export result sets 1" in closeout.human(replay)
        path = tmp_path / "inventory.json"
        path.write_text(json.dumps(copied))
        assert closeout.main(["--root", str(root), "--inventory", str(path), "--format", "json"]) == 0
        assert json.loads(capsys.readouterr().out) == replay

    # A WAL-only update must be visible without touching the original DB, WAL or SHM.
    with closing(sqlite3.connect(target)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("UPDATE evidence_observations SET origin_sha256=?", ("f" * 64,))
        writer.commit()
        paths = list(root.glob("training.db*"))
        before = {p: p.read_bytes() for p in paths}
        train = closeout.reconcile(root, inventory)["ingestion"]["splits"]["training"]
        assert train["finding"] and not train["allowlist"]
        assert train["after"] is None
        assert before == {p: p.read_bytes() for p in paths}

    shutil.copyfile(target, root / "holdout.db")
    holdout = closeout.reconcile(root, inventory)["ingestion"]["splits"]["holdout"]
    assert holdout["allowlist"] == []
    assert holdout["finding"]
    (duplicate / "performance.csv").write_text("tampered")
    assert any(x["finding"] == "unverifiable export"
               for x in closeout.reconcile(root, inventory)["ingestion"]["findings"])
