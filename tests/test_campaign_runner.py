"""Exercise campaign control and sealed closeout with an in-process fake adapter."""

from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from orch import batch_runner, benchmark_campaign, benchmark_catalog, benchmark_manifest as manifest
from orch import campaign_runner as runner
from orch import evidence_collection as collection, evidence_ingestion, evidence_scope, registry, routine, routing_usage
from orch.calibration import digest
from orch.evidence_archive import Archive, sealed, verify
from orch.execution_facts import KEY, ExecutionFacts
from orch.store import Store
from test_benchmark_campaign import profile, synthetic_registry


def test_heartbeat_stays_out_of_child_json_capture(monkeypatch, capsys):
    redirected = threading.Event()
    announced = threading.Event()
    stopped = threading.Event()

    class Tick:
        ticked = False

        def wait(self, timeout):
            if not self.ticked:
                assert redirected.wait(5)
                self.ticked = True
                return stopped.is_set()
            announced.set()
            return stopped.wait(5)

        def set(self):
            stopped.set()

    monkeypatch.setattr(runner, "threading", SimpleNamespace(Event=Tick, Thread=threading.Thread))
    output, diagnostics = StringIO(), StringIO()
    with runner.heartbeat("assignment-id"):
        with redirect_stdout(output), redirect_stderr(diagnostics):
            redirected.set()
            assert announced.wait(5)
            print('{"account_binding":"available"}')

    assert json.loads(output.getvalue()) == {"account_binding": "available"}
    assert diagnostics.getvalue() == ""
    assert "Campaign heartbeat · assignment-i active" in capsys.readouterr().out


def forbid(*args, **kwargs):
    pytest.fail("test attempted a real subprocess or network call")


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr(socket, "socket", forbid)
    monkeypatch.setattr(runner, "heartbeat", lambda _: closing(SimpleNamespace(close=lambda: None)))
    now = int(time.time())
    release, record, account = "a" * 40, "b" * 64, "c" * 64
    raw = synthetic_registry().as_dict()
    raw["models"] = raw["models"][:2]
    for model in raw["models"]:
        price = model["pricing"][0]
        price.update(input="0.25", cache_read="0.1", cache_write="0.25", output="2")
    snapshot = registry.parse(raw)
    monkeypatch.setattr(routine, "REGISTRY", snapshot.content_hash)
    monkeypatch.setattr(routine.gitutil, "orch_commit", lambda: release)
    monkeypatch.setattr(routine, "installed_record", lambda: record)
    monkeypatch.setattr(routine, "validate_benchmark_profiles", lambda _: None)
    root = tmp_path / "campaigns"
    assets = tmp_path / "assets"
    catalog_dir = tmp_path / "catalog"
    family = tmp_path / "family"
    for path in (root, assets, catalog_dir, family):
        path.mkdir(mode=0o700)
    runner.publish(assets / "registry.json", snapshot.as_dict())
    (assets / "observer").write_bytes(b"synthetic observer")
    descriptor = {"id": "t1", "title": "Fixture", "prompt": "Implement a synthetic fixture.",
                  "files": ["solution.py"], "depends_on": []}
    validator = {"class": "maintenance", "source": "solution.py", "test": "test_solution.py",
                 "baseline_sha256": digest("baseline"), "baseline_failure": True, "test_sha256": digest("public"),
                 "bundle_sha256": digest("bundle"), "checkout_max_bytes": None}
    task = {"family": digest("campaign fixture family"), "name": descriptor["title"], "parent": None,
            "category": "maintenance", "difficulty": "easy", "seed_commit": "d" * 40,
            "goal": digest(descriptor["prompt"]), "fixture": manifest.fixture(validator),
            "evaluator": digest("oracle"), "descriptor": digest(descriptor), "validator": validator,
            "oracle": {"scheme": "routine-evaluator-v1", "digest": digest("oracle")}}
    suite = sealed({"kind": benchmark_catalog.KIND, "name": "fixture", "version": "1.0.0", "window": "training",
                    "protocol": manifest.UNATTENDED, "families": [task]})
    benchmark_catalog.publish(catalog_dir, suite)
    catalog = benchmark_catalog.load(catalog_dir)
    runner.publish(family / "request-template.json", {**validator, "goal": descriptor["prompt"]})
    sources = tmp_path / "families.json"
    runner.publish(sources, {task["family"]: str(family)})
    spec = {"schema": 1, "registry_sha256": snapshot.content_hash, "classification": "training",
            "suite": {k: suite[k] for k in ("name", "version", "sha256")},
            "candidates": [profile("example-candidate", "medium")],
            "controls": [profile("example-control", "low")],
            "planner": profile("example-control", "high"), "reviewer": profile("example-control", "high"),
            "repetitions": 1, "seed": None, "as_of": datetime.fromtimestamp(now, timezone.utc).date().isoformat(),
            "token_budgets": {role: {"input": 100000, "output": 20000, "cache_read": 0, "cache_write": 0}
                              for role in benchmark_campaign.LAUNCH_ROLES}}
    request = tmp_path / "plan.json"
    plan = benchmark_campaign.compile_plan(spec, snapshot, catalog)
    runner.publish(request, plan)
    policy = tmp_path / "policy.json"
    runner.publish(policy, {"version": 1, "runtime_contract": batch_runner.RUNTIME_CONTRACT,
                            "broker_sha256": "a" * 64, "tls_ca_bundle_sha256": "b" * 64,
                            "reviewed_at": now - 5, "expires_at": now - 5 + routine.POLICY_SECONDS,
                            "destinations": [{"authority": "chatgpt.com", "port": 443, "address": "8.8.8.8",
                                              "provenance": "synthetic only"}]})
    prep = {"plan": str(request), "assets": str(assets), "families": str(sources), "policies": str(policy),
            "catalog": str(catalog_dir), "not_before": now - 1, "expires_at": now + routine.POLICY_SECONDS,
            "account_binding": account}

    def prepare_cases(archive_path, batch, _assets, _families, policy_path, output):
        output.mkdir(mode=0o700)
        with Archive(archive_path) as ar:
            cell, = manifest._load(ar, batch)["cells"]
        canonical_policy = runner.provider_policy._parse(batch_runner.private_bytes(policy_path)).canonical
        cases = {}
        for purpose in ("preflight", "execution"):
            case = output / f"{cell['id']}-{purpose}"
            case.mkdir(mode=0o700)
            (case / "home").mkdir(mode=0o700)
            (case / "workspace").mkdir(mode=0o700)
            (case / "policy.review.json").write_bytes(canonical_policy)
            (case / "policy.review.json").chmod(0o600)
            p = routine.digest(canonical_policy)
            body = {"workspace": str(case / "workspace"), "policy_sha256": p, "runtime_contract": batch_runner.RUNTIME_CONTRACT,
                    "assignment": {"archive": str(archive_path), "batch": batch, "cell": cell["id"]}}
            q = runner.publish(case / "request.review.json", body)
            cases[purpose] = {"directory": str(case), "request": q, "policy": p}
        return {"cases": {cell["id"]: cases}}

    monkeypatch.setattr(batch_runner, "prepare_cases", prepare_cases)
    return SimpleNamespace(root=root, prep=prep, spec=spec, snapshot=snapshot, catalog=catalog, plan=plan, now=now)


def packaged(fake):
    path, authority = runner.prepare(fake.root, fake.prep)
    return runner.Package(path), authority["sha256"]


def suite_revision(suite, name, version, parent):
    task, = suite["families"]
    return sealed({**{key: value for key, value in suite.items() if key != "sha256"},
                   "name": name, "version": version,
                   "families": [{**task, "parent": parent}]})


@pytest.fixture
def catalog_lineage(fake):
    directory = Path(fake.prep["catalog"])
    root = fake.catalog.versions["fixture", "1.0.0"]
    parent = suite_revision(root, "fixture", "2.0.0", digest(root["families"][0]))
    child = suite_revision(root, "fixture", "10.0.0", digest(parent["families"][0]))
    leaf = suite_revision(root, "z-extension", "1.0.0", digest(child["families"][0]))
    for suite in (parent, child, leaf):
        runner.publish(directory / f"{suite['name']}-{suite['version']}.suite.json", suite)
    fake.catalog = benchmark_catalog.load(directory)
    spec = {**fake.spec, "suite": {key: child[key] for key in ("name", "version", "sha256")}}
    fake.plan = benchmark_campaign.compile_plan(spec, fake.snapshot, fake.catalog)
    runner.publish(Path(fake.prep["plan"]), fake.plan, replace=True)
    return parent, child, leaf


def test_prepare_copies_complete_catalog_with_multi_level_ancestry(fake, catalog_lineage):
    first, _ = packaged(fake)
    other_root = fake.root.parent / "other-campaigns"
    other_root.mkdir(mode=0o700)
    other_approval, _ = runner.prepare(other_root, fake.prep)
    second = runner.Package(other_approval)

    assert first.plan == second.plan == fake.plan
    assert first.doc["children"]
    assert [(row["assignment"], row["batch"]) for row in first.doc["children"]] == [
        (row["assignment"], row["batch"]) for row in second.doc["children"]]
    calibration = benchmark_catalog.load().versions["calibration", "1.0.0"]
    for package in (first, second):
        assert package.catalog.versions == fake.catalog.versions
        assert package.catalog.digests == fake.catalog.digests
        assert package.catalog.versions["calibration", "1.0.0"] == calibration
    first_catalog = first.folder / "catalog"
    second_catalog = second.folder / "catalog"
    assert {p.name: p.read_bytes() for p in first_catalog.glob("*.suite.json")} == {
        p.name: p.read_bytes() for p in second_catalog.glob("*.suite.json")}


@pytest.mark.parametrize(("defect", "message"), [
    ("missing", "unknown or unrelated family parent"),
    ("unrelated", "unknown or unrelated family parent"),
    ("conflict", "suite version is immutable"),
])
def test_prepare_rejects_invalid_catalog_ancestry_and_identity(fake, catalog_lineage, defect, message):
    parent, child, _ = catalog_lineage
    source = Path(fake.prep["catalog"])
    if defect == "missing":
        (source / "fixture-2.0.0.suite.json").unlink()
    else:
        unrelated = benchmark_catalog.load().versions["calibration", "1.0.0"]["families"][0]
        if defect == "unrelated":
            runner.publish(source / "fixture-10.0.0.suite.json",
                           suite_revision(child, "fixture", "10.0.0", digest(unrelated)), replace=True)
        else:
            runner.publish(source / "duplicate.suite.json",
                           suite_revision(parent, "fixture", "2.0.0", digest(unrelated)))
    with pytest.raises(ValueError, match=message):
        runner.prepare(fake.root, fake.prep)
    assert not (fake.root / fake.plan["sha256"]).exists()


@pytest.mark.parametrize(("defect", "message"), [
    ("omitted", "campaign catalog copy differs"),
    ("tampered", "digest"),
])
def test_invalid_destination_catalog_never_grants_authority(fake, catalog_lineage, monkeypatch, defect, message):
    publish = runner.publish

    def corrupt_copy(path, doc, **kwargs):
        if path.name == "z-extension-1.0.0.suite.json":
            if defect == "omitted":
                return None
            doc = {**doc, "window": "holdout"}
        return publish(path, doc, **kwargs)

    monkeypatch.setattr(runner, "publish", corrupt_copy)
    monkeypatch.setattr(batch_runner, "prepare_cases", forbid)
    with pytest.raises(ValueError, match=message):
        runner.prepare(fake.root, fake.prep)
    folder = fake.root / fake.plan["sha256"]
    approval = folder / "approval.json"
    assert not approval.exists()
    assert not list(folder.rglob("authority.json"))
    assert not list((fake.root / "claims").iterdir())
    with pytest.raises(FileNotFoundError):
        runner.Package(approval)


def fake_stage(monkeypatch, *, interruption=None, fail_first=False, invalid_first=False):
    seen = []

    def stage(guard, case, request, policy, *, confirm):
        if not confirm:
            return 0
        data = guard.document
        ident = guard.campaign_assignment
        assert "running" in guard.package.ledger(ident)
        seen.append(ident)
        body = routine.read_json(request)
        batch = data["batch"]
        cell_id = body["assignment"]["cell"]
        with Archive(guard.archive) as ar:
            child = manifest._load(ar, batch)
            cell, = child["cells"]
            assert manifest.claim(ar, batch, cell_id)
        root = case / "run"
        root.mkdir(mode=0o700)
        if interruption == "before_admission":
            raise KeyboardInterrupt
        run = SimpleNamespace(root=root, request=body, assignment=body["assignment"], expires=data["expires_at"],
                              batch_account=None, admissions=[], logs={})
        invocation = SimpleNamespace(
            account=SimpleNamespace(mode="subscription", binding=data["account_binding"], stamp="fixture",
                                    source="fixture", launcher="fixture"),
            parent=SimpleNamespace(transport=SimpleNamespace(destinations=[("chatgpt.com", "8.8.8.8")]),
                                   runtime=data["runtime_contract"], release=data["release"], provider_sha256=body["policy_sha256"]),
        )
        verification, receipts = {}, {}
        for profile_id in dict.fromkeys(cell["config"][role] for role in compiler_roles()):
            guard.reserve(run, "verification", invocation, profile_id)
            if interruption == "after_admission":
                raise KeyboardInterrupt
            receipts[profile_id] = digest(profile_id)
            routine.save(root / f"receipt-{len(receipts)}.json", {"profile": profile_id, "attestation": receipts[profile_id]})
            verification[profile_id] = {"process_started": True, "cli_exit_code": 0, "launcher_termination": "exit",
                                        "result": "verified", "wall_ms": 1, "api_equivalent_usd": 0.001,
                                        "observations": {"usage_status": "complete", "token_counts": {
                                            "input_tokens": 12, "cached_input_tokens": 0, "output_tokens": 2}}}
        binding = {"batch": batch, "cell": cell_id, "family": cell["family"], "window": cell["window"]}
        with (Archive(root / "archive", initialize=routine.PROVENANCE, benchmark=binding) as ar,
              closing(Store(root / "execution.db")) as store):
            run_id = store.create_run("synthetic fixture", ".", {"_evidence_collection": collection.marker(ar)}, created_at=1)
            for role in compiler_roles():
                profile_id = cell["config"][role]
                guard.reserve(run, role, invocation, profile_id)
                backend, model, effort = profile_id.split(":")
                aid = store.start_attempt(run_id, None, role, role, backend, model, effort, started_at=1)
                facts = ExecutionFacts(process_started=True, process_status="ok")
                store.finish_attempt(aid, exit_code=0, wall_ms=10, finished_at=2, status="done",
                                     result_json=json.dumps({KEY: facts.record(backend, read_only=False,
                                                                               cli_version="fixture", custom_config=False)}))
                if interruption == "after_start":
                    raise KeyboardInterrupt
            store.update_run(run_id, status="done", finished_at=2, execution_started_at=1, execution_finished_at=2)
            _, oid = collection.capture(store, run_id, ar, now=3)
            observation = collection.observation(ar, oid)
            usage = routing_usage.report(store, run_id)
            planner = sealed({"synthetic": "plan"})
            final = sealed({"admissions": [x["sha256"] for x in run.admissions]})
            routine.save(root / "plan-decision.json", planner)
            routine.save(root / "final-decision.json", final)
            approval = {"method": manifest.DETERMINISTIC, "contract": manifest.UNATTENDED_CONTRACT,
                        "authority": guard.approved, "batch": batch, "cell": cell_id, "planner": planner["sha256"],
                        "final": final["sha256"]}
            failed = fail_first and len(seen) == 1
            artifact = digest("synthetic artifact")
            if invalid_first and len(seen) == 1:
                evidence_scope.initialize(root / "evidence.db", evidence_scope.case_scope(ar))
                assert evidence_ingestion.ingest(ar, oid, root / "evidence.db")["status"] == "imported"
                stop = routine.save(root / "stop.json", sealed({"synthetic": "invalid"}))
                with Archive(guard.archive) as assignment_archive:
                    manifest.finish(assignment_archive, batch, cell_id, "invalid", cell["expected"], artifact,
                                    measurement={"stage": "reconciliation", "functional": None, "failure": "evidence_integrity",
                                                 "usage": usage, "verifications": verification,
                                                 "evidence": {"packet": None, "receipts": receipts,
                                                              "stop": stop, "approval": None}})
                return 1
            label = collection.prepare_label(observation, "functional_failure" if failed else "functional_pass",
                                             artifact, cell["evaluator"], digest("fake proof"), 3, 3, approval=approval)
            ar.publish(f"label-{oid}.json", label)
            evidence_scope.initialize(root / "evidence.db", evidence_scope.case_scope(ar))
            assert evidence_ingestion.ingest(ar, oid, root / "evidence.db")["status"] == "imported"
            packet = routine.save(root / "review.json", sealed({"observation": observation["sha256"],
                                                               "label": label["sha256"]}))
        with Archive(guard.archive) as ar:
            manifest.finish(ar, batch, cell_id, "failed" if failed else "passed", cell["expected"], artifact,
                            measurement={"stage": "completed", "functional": "fail" if failed else "pass", "failure": None,
                                         "usage": usage, "verifications": verification, "evidence": {
                                             "packet": packet, "receipts": receipts, "stop": None,
                                             "approval": {**approval, "label": label["sha256"]}}})
        return 0

    monkeypatch.setattr(batch_runner, "stage", stage)
    return seen


def compiler_roles():
    return benchmark_campaign.ROLES


def test_multi_model_campaign_failure_isolation_and_export(fake, monkeypatch):
    package, approval = packaged(fake)
    seen = fake_stage(monkeypatch, fail_first=True)
    assert package.doc["limits"] == {"starts": 10, "verifications": 4, "admission_mills": 650,
                                     "reviewer_reserve_mills": 130}
    with pytest.raises(ValueError, match="approval digest"):
        runner.run(package, "0" * 64)
    assert not seen and not list(package.claims.iterdir())
    runner.run(package, approval)
    assert seen == [row["id"] for row in fake.plan["assignments"]]
    report = runner.load(package.folder / "report.json")
    assert report == runner.report(package)
    verify(report)
    assert report["progress"] == {"functional_failure": 1, "passed": 1}
    assert report["telemetry"]["confirmed_starts"] == 10
    assert report["remaining"]["admission_mills"] == 0
    exported = runner.export(package, report)
    assert len(exported["records"]) == 2
    assert all(value not in str(exported) for value in (str(fake.root), "8.8.8.8", "policy.review.json", "runner.py"))
    runner.run(package, approval, resume=True)
    assert len(seen) == 2
    with pytest.raises(ValueError, match="explicit resume"):
        runner.run(package, approval)
    reordered = benchmark_campaign.compile_plan({**fake.spec, "seed": 42}, fake.snapshot, fake.catalog)
    new_plan = fake.root.parent / "reordered.json"
    runner.publish(new_plan, reordered)
    with pytest.raises(ValueError, match="previously claimed"):
        runner.prepare(fake.root, {**fake.prep, "plan": str(new_plan)})


@pytest.mark.parametrize(("boundary", "state", "known", "unknown"), [
    ("claim", "claimed", 0, 0),
    ("before_admission", "unknown_execution_state", 0, 0),
    ("after_admission", "unknown_execution_state", 0, 1),
    ("after_start", "unknown_execution_state", 1, 2),
])
def test_consumed_interruption_is_not_retried(fake, monkeypatch, boundary, state, known, unknown):
    package, approval = packaged(fake)
    seen = fake_stage(monkeypatch, interruption=boundary)
    if boundary == "claim":
        record = package.record

        def interrupt(*args, **kwargs):
            record(*args, **kwargs)
            raise KeyboardInterrupt

        monkeypatch.setattr(package, "record", interrupt)
    with pytest.raises(KeyboardInterrupt):
        runner.run(package, approval)
    report = runner.load(package.folder / "report.json")
    assert report["progress"] == {state: 1, "blocked": 1}
    assert report["assignments"][0]["confirmed_starts"] == known
    assert report["assignments"][0]["unknown_start_records"] == unknown
    assert report["remaining"]["admission_mills"] == 325
    assert not report["resume_eligible"]
    with pytest.raises(ValueError, match="consumed assignment requires review"):
        runner.run(package, approval, resume=True)
    assert len(seen) == (0 if boundary == "claim" else 1)


def test_resume_skips_verified_child_after_parent_interrupt(fake, monkeypatch):
    package, approval = packaged(fake)
    seen = fake_stage(monkeypatch)
    original = package.record
    with monkeypatch.context() as patch:
        def interrupt(ident, kind, **extra):
            if kind == "terminal":
                raise KeyboardInterrupt
            return original(ident, kind, **extra)

        patch.setattr(package, "record", interrupt)
        with pytest.raises(KeyboardInterrupt):
            runner.run(package, approval)
    assert runner.load(package.folder / "report.json")["resume_eligible"]
    runner.run(package, approval, resume=True)
    assert seen == [row["id"] for row in fake.plan["assignments"]]


def test_caps_expiry_concurrency_and_child_scope(fake, monkeypatch):
    package, approval = packaged(fake)
    ident, = list(package.items)[:1]
    child, folder, _ = package.items[ident]
    seen = fake_stage(monkeypatch)
    with batch_runner.batch_lock(fake.root, "campaign"), pytest.raises(BlockingIOError):
        runner.run(package, approval)
    with Archive(folder / "archive") as ar:
        plan = manifest._load(ar, child["batch"])
    standalone = batch_runner.Authority(folder / "authority.json", child["authority_sha256"], unattended=True)
    with pytest.raises(ValueError, match="bound campaign runner"):
        standalone.bind(plan, plan["cells"], 0)
    with monkeypatch.context() as patch:
        active = package.active

        def shrink(*args):
            active(*args)
            package.doc["limits"]["admission_mills"] = 389

        patch.setattr(package, "active", shrink)
        patch.setattr(package, "check", lambda: None)
        with pytest.raises(ValueError, match="budget or Reviewer reserve"):
            runner.run(package, approval)
    package.doc = runner.load(package.path)
    with monkeypatch.context() as patch:
        patch.setattr(runner.time, "time", lambda: package.doc["validity"]["expires_at"])
        with pytest.raises(ValueError, match="outside validity"):
            runner.run(package, approval)
    path = folder / "archive" / f"batch-{child['batch']}.json"
    path.write_bytes(path.read_bytes().replace(b'"seed":0', b'"seed":2'))
    with pytest.raises(ValueError, match="digest"):
        runner.Package(package.path)
    assert not seen


def test_unknown_price_rejected_before_preparing_cases(fake):
    spec = dict(fake.spec, token_budgets={})
    plan = benchmark_campaign.compile_plan(spec, fake.snapshot, fake.catalog)
    path = fake.root.parent / "unknown.json"
    runner.publish(path, plan)
    with pytest.raises(ValueError, match="unknown qualification or admission|token envelope"):
        runner.prepare(fake.root, {**fake.prep, "plan": str(path)})
    assert not (fake.root / plan["sha256"]).exists()


def test_interrupt_before_claim_resumes_without_replaying(fake, monkeypatch):
    package, approval = packaged(fake)
    seen = fake_stage(monkeypatch)
    with monkeypatch.context() as patch:
        def cancel(*args, **kwargs):
            raise KeyboardInterrupt

        patch.setattr(package, "record", cancel)
        with pytest.raises(KeyboardInterrupt):
            runner.run(package, approval)
    assert not list(package.claims.iterdir())
    report = runner.load(package.folder / "report.json")
    assert report["progress"] == {"pending": 2} and report["resume_eligible"]
    runner.run(package, approval, resume=True)
    assert seen == [row["id"] for row in fake.plan["assignments"]]


def test_child_cannot_spend_role_capacity_on_extra_verification(fake, monkeypatch):
    package, approval = packaged(fake)
    real_reserve = runner.ChildGuard.reserve

    def replace_planner(guard, run, role, invocation, profile):
        if role == "planner":
            return real_reserve(guard, run, "verification", invocation, profile)
        return real_reserve(guard, run, role, invocation, profile)

    fake_stage(monkeypatch)
    monkeypatch.setattr(runner.ChildGuard, "reserve", replace_planner)
    with pytest.raises(ValueError, match="role and verification sequence"):
        runner.run(package, approval)
    row = runner.load(package.folder / "report.json")["assignments"][0]
    assert len(row["admissions"]) == 2
    assert row["state"] == "unknown_execution_state"


@pytest.mark.parametrize(("input_rate", "dated", "reason"), [
    ("0.241", False, "exact native admission quote"),
    ("0.25", True, "unknown qualification or admission"),
])
def test_runtime_rejects_rounded_or_unknown_quotes(fake, monkeypatch, input_rate, dated, reason):
    data = fake.snapshot.as_dict()
    rates = data["models"][1]["pricing"]
    if dated:
        rates.append({**rates[0], "effective_from": fake.spec["as_of"]})
    else:
        rates[0].update(input=input_rate, cache_write=input_rate)
    snapshot = registry.parse(data)
    monkeypatch.setattr(routine, "REGISTRY", snapshot.content_hash)
    revised = benchmark_campaign.compile_plan({**fake.spec, "registry_sha256": snapshot.content_hash},
                                              snapshot, fake.catalog)
    registry_path = Path(fake.prep["assets"]) / "registry.json"
    runner.publish(registry_path, snapshot.as_dict(), replace=True)
    request = fake.root.parent / "changed-plan.json"
    runner.publish(request, revised)
    with pytest.raises(ValueError, match=reason):
        runner.prepare(fake.root, {**fake.prep, "plan": str(request)})
    assert not (fake.root / revised["sha256"]).exists()


def test_resume_status_checks_provider_verification_margin(fake, monkeypatch):
    package, approval = packaged(fake)
    policy_deadline = fake.now - 5 + routine.POLICY_SECONDS
    monkeypatch.setattr(runner.time, "time", lambda: policy_deadline - routine.MIN_VERIFICATION + 1)
    report = runner.report(package)
    assert report["block_reason"] == "pending_case_unavailable"
    assert not report["resume_eligible"] and report["progress"] == {"blocked": 2}
    with pytest.raises(ValueError, match="provider scope or validity"):
        runner.run(package, approval, resume=True)
    assert not list(package.claims.iterdir())
