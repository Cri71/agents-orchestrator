"""Exercise approved, transactional collection without model or notification calls."""

from contextlib import closing
from pathlib import Path
import json

import pytest

from orch import batch_runner, benchmark_campaign, benchmark_pipeline as pipeline, campaign_notifications as notifications, campaign_runner as runner
from orch import evidence_collection as collection, evidence_db as db, evidence_scope as scope, performance_profiles as profiles
from orch.calibration import digest
from orch.evidence_archive import Archive, sealed
from orch.store import Store, connect_existing
from test_campaign_runner import fake, fake_stage, packaged, suite_revision  # noqa: F401

NOW = 2_000_000_000


def store(fake, split="training"):
    destination = fake.root.parent / f"{split}.db"
    scope.initialize(destination, scope.accumulation(split))
    return destination, pipeline.identify(destination, split)


def source(package, split="training"):
    return pipeline.source(package.folder, package.inventory(), split, package)


def open_counts(path):
    with closing(connect_existing(path, read_only=True)) as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
                     ("evidence_observations", "evidence_acceptance", scope.ENTRIES, scope.INGESTIONS))


def apply(path, data, target):
    return pipeline.transact(path, data, target, approval=pipeline.ingestion_plan(data, target)["sha256"],
                             reference_time=NOW)


def test_campaign_cli_ingests_once_and_publishes_profiles(fake, monkeypatch):
    monkeypatch.setattr(runner.routine, "PROVENANCE", "synthetic")
    destination, target = store(fake)
    endpoint = "https://ntfy.example.invalid/synthetic-topic"
    fake.prep["collection"] = {"database": str(destination), "ntfy_url_sha256": digest(endpoint)}
    package, approval = packaged(fake)
    seen = fake_stage(monkeypatch, fail_first=True)
    sends = []
    monkeypatch.setenv("ORCH_CAMPAIGN_NTFY_URL", endpoint)
    monkeypatch.setenv("CODEX_HOME", str(fake.root))
    monkeypatch.setattr(notifications, "send", lambda url, message: sends.append((url, message)))
    assert runner.main(["run", str(package.path), "--approve-campaign", approval]) == 0
    assert len(seen) == 2
    assert package.doc["collection"]["destination"] == target
    assert open_counts(destination) == (2, 2, 2, 1)
    summary = runner.load(package.folder / "collection.json")
    replay = pipeline.collect(package, approval)
    assert replay == summary
    assert len(sends) == 3
    assert {r["kind"] for r in notifications.status(package.folder / "notifications")} == {
        "campaign_completed", "ingestion_completed", "profiles_updated"}
    assert open_counts(destination) == (2, 2, 2, 1)
    assert endpoint not in str(summary)
    profile_dir = package.folder / "profiles"
    workers = [p for p in profiles.read(profile_dir, "training") if p["identity"]["role"] == "worker"]
    assert len(workers) == 2
    assert {row["identity"]["provenance"] for row in workers} == {"synthetic"}
    assert {row["metrics"]["functional"]["pass"] for row in workers} == {0, 1}
    assert all(row["metrics"]["worker_latency"]["median"] == 10 for row in workers)
    assert all(row["metrics"]["role_resources"]["input_tokens"]["subtotal"] is None for row in workers)
    assert all(row["metrics"]["functional"]["family_all_labeled_runs_passed"]["n"] == 1 for row in workers)
    assert profiles.read(profile_dir, "holdout") == []
    with pytest.raises(ValueError, match="outside requested dataset"):
        profiles.read(profile_dir, "holdout", workers[0]["sha256"])
    now = workers[0]["reference_time"]
    assert {p["sha256"] for p in profiles.rebuild(destination, "training", profile_dir, now)} == set(summary["profiles"])
    later = profiles.rebuild(destination, "training", profile_dir, now + 1)
    assert set(summary["profiles"]).isdisjoint(p["sha256"] for p in later)
    assert len(profiles.read(profile_dir, "training")) == 2 * len(later)


def test_cli_new_replicate_preserves_consumed_campaign(fake, monkeypatch, capsys):
    monkeypatch.setattr(runner.routine, "PROVENANCE", "synthetic")
    monkeypatch.setenv("CODEX_HOME", str(fake.root))
    destination, _ = store(fake)
    fake.prep["collection"] = {"database": str(destination), "ntfy_url_sha256": None}
    parent, approval = packaged(fake)
    lineage = {"campaign": parent.doc["campaign"], "approval": approval}
    overlapping = benchmark_campaign.compile_plan(
        {**fake.spec, "repetition_start": 1, "replicate_of": lineage}, fake.snapshot, fake.catalog)
    overlapping_path = fake.root.parent / "overlapping-plan.json"
    runner.publish(overlapping_path, overlapping)
    with pytest.raises(ValueError, match="ordinals overlap"):
        runner.prepare(fake.root, {**fake.prep, "plan": str(overlapping_path)})
    assert not (fake.root / overlapping["sha256"]).exists()
    with monkeypatch.context() as patch:
        seen = fake_stage(patch, interruption="before_admission")
        assert runner.main(["run", str(parent.path), "--approve-campaign", approval]) == 130
        assert len(seen) == 1
    capsys.readouterr()
    assert open_counts(destination) == (0, 0, 0, 1)
    first = parent.plan["assignments"][0]["id"]
    export = fake.root.parent / "original-export.json"
    assert runner.main(["export", str(parent.path), str(export)]) == 0
    original = {p: p.read_bytes() for p in (parent.path, parent.folder / "report.json",
                parent.folder / "collection.json", parent.claims / f"{first}.claim.json", export)}
    stopped = runner.load(parent.folder / "report.json")
    assert not stopped["resume_eligible"] and stopped["telemetry"]["confirmed_starts"] == 0
    assert not runner.load(export)["records"]

    def prepare(name, **changes):
        plan = benchmark_campaign.compile_plan({**fake.spec, **changes}, fake.snapshot, fake.catalog)
        path = fake.root.parent / f"{name}-plan.json"
        runner.publish(path, plan)
        request = fake.root.parent / f"{name}-prepare.json"
        runner.publish(request, {**fake.prep, "plan": str(path)})
        return plan, ["prepare", str(fake.root), str(request)]

    _, duplicate = prepare("reseeded", seed=7)
    assert runner.main(duplicate) == 1
    assert "previously claimed" in capsys.readouterr().err
    _, forged = prepare("forged-parent", repetition_start=2, replicate_of={**lineage, "approval": "0" * 64})
    assert runner.main(forged) == 1
    assert "parent approval mismatch" in capsys.readouterr().err

    plan, replacement = prepare("replicate", repetition_start=2, replicate_of=lineage)
    ids = {row["id"] for row in plan["assignments"]}
    assert ids.isdisjoint(parent.assignments)
    with batch_runner.batch_lock(fake.root, "campaign"):
        assert runner.main(replacement) == 1
        assert not (fake.root / plan["sha256"]).exists()
    capsys.readouterr()
    assert runner.main(replacement) == 0
    ready = json.loads(capsys.readouterr().out)
    package = runner.Package(Path(ready["approval"]))
    assert package.doc["replicate_of"] == lineage
    seen = fake_stage(monkeypatch)
    assert runner.main(["run", str(package.path), "--approve-campaign", approval]) == 1
    assert not seen and "approval digest mismatch" in capsys.readouterr().err

    args = [str(package.path), "--approve-campaign", ready["sha256"]]
    assert runner.main(["run", *args]) == 0
    assert set(seen) == ids and len(seen) == 2
    assert open_counts(destination) == (2, 2, 2, 2)
    new_export = fake.root.parent / "replicate-export.json"
    assert runner.main(["export", str(package.path), str(new_export)]) == 0
    portable = runner.load(new_export)
    assert portable["report"]["replicate_of"] == lineage and len(portable["records"]) == 2
    assert runner.main(["resume", *args]) == 0
    assert len(seen) == 2 and open_counts(destination) == (2, 2, 2, 2)
    _, overlap = prepare("repeat-claimed-ordinal", repetition_start=2, seed=8)
    assert runner.main(overlap) == 1
    assert "previously claimed" in capsys.readouterr().err
    assert all(path.read_bytes() == data for path, data in original.items())


def test_exact_preview_atomic_rollback_and_replay(fake, monkeypatch):
    package, approved = packaged(fake)
    fake_stage(monkeypatch)
    runner.run(package, approved)
    data = source(package)
    destination, target = store(fake)
    before = destination.read_bytes()
    preview = pipeline.transact(destination, data, target)
    assert preview == pipeline.transact(destination, data, target)
    assert preview["counts"] == {key: {"new": 2, "identical": 0} for key in pipeline.COUNTS}
    assert destination.read_bytes() == before
    with pytest.raises(ValueError, match="exact ingestion plan"):
        pipeline.transact(destination, data, target, approval=approved, reference_time=NOW)
    ident, = list(data.records)[:1]
    binding, original, label = data.records[ident]
    data.records[ident] = binding, {**original, "available_at": original["available_at"] + 1}, label
    with pytest.raises(ValueError, match="invalid evidence digest"):
        apply(destination, data, target)
    assert open_counts(destination) == (0, 0, 0, 0)
    data.records[ident] = binding, original, label
    insert = db._insert_label

    def interrupt(*args, **kwargs):
        insert(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(db, "_insert_label", interrupt)
        with pytest.raises(KeyboardInterrupt):
            apply(destination, data, target)
    assert open_counts(destination) == (0, 0, 0, 0)
    first = apply(destination, data, target)
    second = apply(destination, data, target)
    assert first["receipt"] == second["receipt"]
    assert second["counts"] == {key: {"new": 0, "identical": 2} for key in pipeline.COUNTS}
    with closing(connect_existing(destination, read_only=False)) as conn, conn:
        ident = next(iter(data.records))
        conn.execute("UPDATE evidence_observations SET sha256=? WHERE id=?", ("9" * 64, ident))
    with pytest.raises(db.ImportProblem, match="different sealed content"):
        apply(destination, data, target)
    assert open_counts(destination) == (2, 2, 2, 1)


def test_split_and_destination_identity(fake, monkeypatch):
    package, approved = packaged(fake)
    fake_stage(monkeypatch)
    runner.run(package, approved)
    data = source(package)
    with pytest.raises(ValueError, match="split"):
        source(package, "production")
    destination, target = store(fake)
    held, held_target = store(fake, "holdout")
    with pytest.raises(ValueError, match="destination split"):
        apply(held, data, held_target)
    with pytest.raises(ValueError, match="for this split"):
        pipeline.identify(held, "training")
    assert open_counts(held) == (0, 0, 0, 0)
    production = fake.root.parent / "prod.db"
    with closing(Store(production)):
        pass
    with pytest.raises(ValueError, match="accumulating Store"):
        pipeline.identify(production, "training")
    destination.rename(destination.with_suffix(".old"))
    scope.initialize(destination, scope.accumulation("training"))
    with pytest.raises(pipeline.ERRORS, match="destination changed"):
        apply(destination, data, target)
    assert open_counts(destination) == (0, 0, 0, 0)
    apply(destination, data, pipeline.identify(destination, "training"))
    with closing(connect_existing(destination, read_only=True)) as conn:
        assert list(db.pairs(conn)) == []
        assert list(db.pairs(conn, purpose="holdout")) == []
        assert len(list(db.pairs(conn, purpose="training"))) == 2


def test_invalid_observation_keeps_stop_and_no_label(fake, monkeypatch):
    package, approved = packaged(fake)
    seen = fake_stage(monkeypatch, invalid_first=True)
    with pytest.raises(pipeline.ERRORS):
        runner.run(package, approved)
    assert len(seen) == 1
    data = source(package)
    destination, target = store(fake)
    result = apply(destination, data, target)
    assert open_counts(destination) == (1, 0, 1, 1)
    invalid, = [row for row in result["receipt"]["plan"]["assignments"] if row["state"] == "invalid"]
    assert invalid["observation"] and invalid["label"] is None and invalid["verdict"] is None
    assert {x["kind"] for x in invalid["diagnostics"]} == {"sealed_stop"}


def test_tampered_evidence_and_receipt_fail_closed(fake, monkeypatch):
    package, approved = packaged(fake)
    fake_stage(monkeypatch)
    runner.run(package, approved)
    data = source(package)
    destination, target = store(fake)
    result = apply(destination, data, target)
    ident = result["receipt"]["plan"]["sha256"]
    with closing(connect_existing(destination, read_only=False)) as conn, conn:
        bad = {**result["receipt"], "recorded_at": 0}
        conn.execute(f"UPDATE {scope.INGESTIONS} SET payload=? WHERE id=?", (json.dumps(bad), ident))
    with pytest.raises(ValueError, match="invalid evidence digest"):
        apply(destination, data, target)
    output = fake.root / "profiles"
    output.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="invalid evidence digest"):
        profiles.rebuild(destination, "training", output, NOW)
    rows = data.report["ingestion"]["splits"]["training"]["records"]
    label = package.folder / rows[0]["source_archive"] / f"label-{rows[0]['observation']}.json"
    doc = json.loads(label.read_bytes())
    label.write_text(json.dumps({**doc, "sha256": "b" * 64}))
    with pytest.raises(ValueError, match="unverifiable evidence|sealed child outcome"):
        source(package)


def test_notification_failure_and_unknown_delivery_are_not_replayed(fake, monkeypatch):
    directory = fake.root
    endpoint = "https://ntfy.example.invalid/topic"
    monkeypatch.setenv("ORCH_CAMPAIGN_NTFY_URL", endpoint)
    called = []

    def fail(*args):
        called.append(args)
        raise OSError("sensitive response")

    monkeypatch.setattr(notifications, "send", fail)
    args = (directory, digest(endpoint), "a" * 64, "ingestion_completed", "b" * 64)
    notifications.notify(*args)
    notifications.notify(*args)
    assert len(called) == 1
    assert notifications.status(directory)[0]["status"] == "failed_or_uncertain"

    def interrupt(*args):
        called.append(args)
        raise KeyboardInterrupt

    monkeypatch.setattr(notifications, "send", interrupt)
    other = (*args[:-2], "campaign_interrupted", "c" * 64)
    with pytest.raises(KeyboardInterrupt):
        notifications.notify(*other)
    notifications.notify(*other)
    assert len(called) == 2
    assert {row["status"] for row in notifications.status(directory)} == {"failed_or_uncertain", "delivery_uncertain"}


def test_existing_production_archive_stays_in_production_view(fake):
    root = fake.root
    actual, raw = root / "production.db", root / "raw"
    with Archive(raw, initialize="observational") as archive, closing(Store(actual)) as native:
        run_id = native.create_run("synthetic test", ".", {"_evidence_collection": collection.marker(archive)}, created_at=1)
        anchor = native.start_attempt(run_id, None, "worker", "fixture", "codex", "example-candidate", "medium", started_at=1)
        native.finish_attempt(anchor, exit_code=0, wall_ms=10, status="done", finished_at=2)
        native.update_run(run_id, status="done", finished_at=2, execution_started_at=1, execution_finished_at=2)
        collection.capture(native, run_id, archive, now=3)
    imported = db.import_evidence(actual, raw, link_native=True)
    assert imported["status"] == "committed"
    output = root / "profiles"
    output.mkdir(mode=0o700)
    profile, = profiles.rebuild(actual, "production", output, NOW)
    assert profile["identity"]["suite"] is None and profile["identity"]["version"] is None
    assert profile["identity"]["dataset"] == "production" and profile["identity"]["provenance"] == "observational"
    assert profile["metrics"]["formal_labels"] == 0
    assert profile["metrics"]["functional"]["rate"] is None
    assert profiles.read(output, "training") == []


def test_interruption_after_commit_recovers_profiles_without_duplicate_notifications(fake, monkeypatch):
    destination, _ = store(fake)
    endpoint = "https://ntfy.example.invalid/recovery"
    fake.prep["collection"] = {"database": str(destination), "ntfy_url_sha256": digest(endpoint)}
    package, approved = packaged(fake)
    seen = fake_stage(monkeypatch, interruption="after_admission")
    sends = []
    monkeypatch.setenv("ORCH_CAMPAIGN_NTFY_URL", endpoint)
    monkeypatch.setattr(notifications, "send", lambda url, message: sends.append(message))
    with pytest.raises(KeyboardInterrupt):
        runner.run(package, approved)
    original = profiles.rebuild

    def interrupt(*_args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(profiles, "rebuild", interrupt)
        with pytest.raises(KeyboardInterrupt):
            pipeline.collect(package, approved)
    assert open_counts(destination) == (0, 0, 0, 1)
    assert runner.load(package.folder / "collection.json")["status"] == "profiles_pending"
    assert len(sends) == 2
    assert profiles.rebuild is original
    result = pipeline.collect(package, approved)
    assert result["status"] == "committed"
    assert len(sends) == 3 and len(seen) == 1
    assert open_counts(destination) == (0, 0, 0, 1)
    assert {record["kind"] for record in notifications.status(package.folder / "notifications")} == {
        "campaign_interrupted", "ingestion_completed", "profiles_updated"}


def test_duplicate_consumed_assignment_is_rejected_at_ingestion(fake, monkeypatch):
    from orch import benchmark_campaign

    source_package, approved = packaged(fake)
    fake_stage(monkeypatch)
    runner.run(source_package, approved)
    destination, target = store(fake)
    apply(destination, source(source_package), target)
    second = benchmark_campaign.compile_plan({**fake.spec, "repetitions": 2}, fake.snapshot, fake.catalog)
    # A fresh test environment holds its own claims. Replanning with the same
    # executed assignment identities in that environment still cannot overwrite them.
    another = fake.root.parent / "alternate-campaigns"
    another.mkdir(mode=0o700)
    runner.publish(Path(fake.prep["plan"]), second, replace=True)
    path, doc = runner.prepare(another, fake.prep)
    package = runner.Package(path)
    runner.run(package, doc["sha256"])
    with pytest.raises(ValueError, match="conflicting consumed assignment"):
        apply(destination, source(package), target)
    assert open_counts(destination) == (2, 2, 2, 1)


def test_accumulation_keeps_incompatible_suite_versions_separate(fake, monkeypatch):
    from orch import benchmark_campaign, benchmark_catalog

    package, approved = packaged(fake)
    fake_stage(monkeypatch)
    runner.run(package, approved)
    destination, target = store(fake)
    apply(destination, source(package), target)

    original = fake.catalog.versions["fixture", "1.0.0"]
    next_suite = suite_revision(original, "fixture", "2.0.0", digest(original["families"][0]))
    catalog_path = Path(fake.prep["catalog"])
    benchmark_catalog.publish(catalog_path, next_suite)
    suite = {k: next_suite[k] for k in ("name", "version", "sha256")}
    second = benchmark_campaign.compile_plan({**fake.spec, "suite": suite}, fake.snapshot,
                                             benchmark_catalog.load(catalog_path))
    runner.publish(Path(fake.prep["plan"]), second, replace=True)
    next_package, approval = packaged(fake)
    runner.run(next_package, approval)
    apply(destination, source(next_package), target)
    assert open_counts(destination) == (4, 4, 4, 2)
    directory = fake.root / "profile-history"
    directory.mkdir(mode=0o700)
    workers = [p for p in profiles.rebuild(destination, "training", directory, NOW)
               if p["identity"]["role"] == "worker"]
    assert {p["identity"]["suite"]["version"] for p in workers} == {"1.0.0", "2.0.0"}
    assert all(p["metrics"]["assignments"] == 1 for p in workers)


@pytest.mark.parametrize("stale", [False, True])
def test_collect_recovers_exit_report_from_native_evidence(fake, monkeypatch, stale):
    destination, _ = store(fake)
    fake.prep["collection"] = {"database": str(destination), "ntfy_url_sha256": None}
    package, approved = packaged(fake)
    seen = fake_stage(monkeypatch)
    earlier = runner.report(package)
    runner.run(package, approved)
    report_path = package.folder / "report.json"
    if stale:
        runner.publish(report_path, earlier, replace=True)
    else:
        report_path.unlink()
    assert pipeline.collect(package, approved)["status"] == "committed"
    assert open_counts(destination) == (2, 2, 2, 1) and len(seen) == 2
    assert pipeline.persisted_report(package)["progress"] == {"passed": 2}


@pytest.mark.parametrize(("error", "event"), [(runner.ApprovalExpired, "approval_expired"),
                                               (runner.BudgetExhausted, "budget_exhausted")])
def test_notifications_follow_persisted_campaign_stop(fake, monkeypatch, error, event):
    destination, _ = store(fake)
    endpoint = "https://ntfy.example.invalid/stopped"
    fake.prep["collection"] = {"database": str(destination), "ntfy_url_sha256": digest(endpoint)}
    package, approved = packaged(fake)
    monkeypatch.setenv("ORCH_CAMPAIGN_NTFY_URL", endpoint)
    seen = fake_stage(monkeypatch)
    sent = []
    monkeypatch.setattr(notifications, "send", lambda url, message: sent.append(message))

    def stop(*_args):
        raise error("synthetic campaign stop")

    monkeypatch.setattr(package, "active", stop)
    with pytest.raises(error):
        runner.run(package, approved)
    pipeline.collect(package, approved)
    pipeline.collect(package, approved)
    assert not seen and sent.count(notifications.EVENTS[event]) == 1
    assert any(row["kind"] == event for row in notifications.status(package.folder / "notifications"))
