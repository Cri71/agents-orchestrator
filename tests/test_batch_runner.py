"""Exercise the native runner with the actual hardened comparative lifecycle."""
from contextlib import closing
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import shutil
import time

import pytest
from test_routine import (  # noqa: F401
    candidate_policy, case_files, codex_setup, fake_operator, fixture_code_mode_host,
    observer, prepare_fake, public_test_bundle, rules, saved_login,
)

from orch import batch_runner, benchmark_export, benchmark_manifest as bm, codex_account, codex_rules, live_routing, routine
from orch.calibration import digest
from orch.evidence_archive import Archive, verify
from orch.evidence_db import validated_records
from orch.store import Store


@pytest.fixture
def batch(case_files, monkeypatch, request, capsys):
    mode = getattr(request, "param", "none")
    # The individual routine fixture deliberately uses a single attestation root.
    # Batch execution must exercise the production per-HOME receipt lookup.
    monkeypatch.setattr(live_routing, "_directory", lambda: Path.home() / ".orch/routing-attestations")
    binary, request_path, _ = case_files
    unattended = mode.startswith("unattended")
    prepare_fake(binary, mode if unattended else "owner" if mode == "scope" else "none", monkeypatch, "0.177.4")
    source = request_path.parent
    request = json.loads(request_path.read_bytes())
    if mode == "functional_fail":
        (source / "expected").write_text("9\n")
        request["resources"]["expected"] = routine.digest((source / "expected").read_bytes())
    project = Path(request["workspace"])
    archive_path = source.with_name("batch")
    high = routine.PROFILE
    low = high.removesuffix(":high") + ":low"
    scope = dict(protocol=bm.ROUTINE, seed=0, implementation=request["revision"], registry=routine.REGISTRY,
                 runtime=digest(request["runtime_contract"]), record=request["record_sha256"],
                 observer=request["observer_sha256"], max_invocations=9, max_admission_mills=585)
    family = dict(family=digest("batch fixture"), window="training", seed_commit=request["base"],
                  goal=digest(request["goal"]), fixture=bm.fixture(request),
                  evaluator=bm.evaluator(request["resources"]),
                  arms=[dict(name=name, strategy="rules", planner=high, worker=worker, reviewer=high,
                             slots=1, tasks=1, planner_attempts=1, worker_attempts=1)
                        for name, worker in (("a", high), ("b", low))])
    if unattended:
        scope.update(protocol=bm.UNATTENDED, unattended_contract=bm.UNATTENDED_CONTRACT,
                     max_invocations=18, max_admission_mills=1170)
    family_paths = {}
    definitions = []
    for index in range(2 if unattended else 1):
        definition = {**family}
        template_request = {**request, "resources": dict(request["resources"])}
        family_root = source.with_name(f"family-{index}")
        family_root.mkdir(mode=0o700)
        shutil.copytree(project, family_root / "seed")
        for name in ("runner.py", "inputs", "expected"):
            shutil.copyfile(source / name, family_root / name).chmod(0o600)
        if unattended and index == 0:
            (family_root / "expected").write_text("9\n")
            template_request["resources"]["expected"] = routine.digest((family_root / "expected").read_bytes())
            definition["evaluator"] = bm.evaluator(template_request["resources"])
        if index:
            template_request["goal"] += " for held-out fixture"
            definition.update(family=digest("held-out fixture"), goal=digest(template_request["goal"]), window="holdout")
        if unattended:
            definition["planner_descriptor"] = dict(id="t1", title="Task 1", prompt=template_request["goal"],
                                                    files=[request["source"]], depends_on=[])
        definitions.append(definition)
        family_paths[definition["family"]] = str(family_root)
        template = family_root / "request-template.json"
        routine.save(template, template_request)
        template.chmod(0o600)
    with Archive(archive_path, initialize="synthetic") as archive:
        plan = bm.register(archive, {**scope, "families": definitions})
    families = source.with_name("families.json")
    routine.save(families, family_paths)
    families.chmod(0o600)
    now = int(time.time())
    assert batch_runner.main(["prepare", str(archive_path), plan["sha256"], str(source), str(families),
                              str(source / "policy.json"), str(source.with_name("prepared"))]) == 0
    cases = json.loads(capsys.readouterr().out)["cases"]
    account = codex_account._account_scope({"account": {"type": "chatgpt"}, "userId": "private-fake-user",
                                           "workspaceRouting": {"chatgptAccountId": "private-fake-workspace",
                                                                "backendOrigin": "https://chatgpt.com",
                                                                "accountRoutingOverride": "NO_CONSTRAINT"}})
    authority = dict(kind=batch_runner.KIND, archive=str(archive_path), batch=plan["sha256"],
                     release=scope["implementation"], record=scope["record"], registry=scope["registry"],
                     runtime_contract=request["runtime_contract"], account_binding=account,
                     provider_authorities=["chatgpt.com"], not_before=now - 1,
                     expires_at=now + 2 * routine.POLICY_SECONDS, max_starts=9, max_admission_mills=585,
                     reviewer_reserve_mills=130, retries=0, fallbacks=0, exploration=0, cases=cases)
    if unattended:
        authority.update(kind=batch_runner.UNATTENDED_KIND, unattended_contract=bm.UNATTENDED_CONTRACT,
                         max_starts=18, max_admission_mills=1170, reviewer_reserve_mills=260)
    authority_path = source.with_name("authority.json")
    authority_path.touch(mode=0o600)

    def write_approval(directory, name, packet, *, check):
        assert not unattended, "unattended assignment entered an interactive approval"
        # Fixture operator approves the actual packet bytes without changing the gate.
        save = routine.save

        def operator_save(path, value):
            actual = save(path, value)
            if path == directory / f"{name}.json":
                if mode == "interrupt":
                    authority_path.parent.joinpath("STOP").touch()
                else:
                    (directory / f"approve-{name}.sha256").write_text(actual)
            return actual

        with monkeypatch.context() as patch:
            patch.setattr(routine, "save", operator_save)
            return original(directory, name, packet, check=check)

    original = routine.approval
    monkeypatch.setattr(routine, "approval", write_approval)
    yield authority_path, authority, plan
    for entry in cases.values():
        for case in entry.values():
            draft = json.loads((Path(case["directory"]) / "request.review.json").read_bytes())
            shutil.rmtree(draft["workspace"])


def invoke(path, document, *args):
    raw = json.dumps(document).encode()
    path.write_bytes(raw)
    return batch_runner.main([str(path), "--approve-authority", routine.digest(raw), *args])


def read_results(document):
    batch = document["batch"]
    with Archive(Path(document["archive"])) as archive:
        return [archive.read(f"result-{batch}-{row['cell']}.json")
                for row in bm.status(archive, batch) if row["status"] == "recorded"]


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
def test_native_batch_resume(batch, monkeypatch):
    path, authority, plan = batch
    execute = routine.execute

    def pause_after_first(run, *, confirm):
        rc = execute(run, confirm=confirm)
        if confirm and run.assignment["cell"] == plan["cells"][0]["id"]:
            (path.parent / "STOP").touch()
        return rc

    with monkeypatch.context() as patch:
        patch.setattr(routine, "execute", pause_after_first)
        assert invoke(path, authority) == 1
    first, = read_results(authority)
    assert first["measurement"]["functional"] == "pass"
    (path.parent / "STOP").unlink()
    assert invoke(path, authority) == 1  # Resume must be explicit.
    assert invoke(path, authority, "--resume") == 0
    assert invoke(path, authority, "--resume") == 0  # Completed cells never launch again.
    results = read_results(authority)
    assert results[0] == first and len(results) == 2
    assert sum(sum(r["launches"].values()) + len(r["measurement"]["verifications"]) for r in results) == 9
    for cell, record in zip(plan["cells"], results, strict=True):
        assert record["measurement"]["functional"] == "pass"
        assert record["measurement"]["evidence"]["packet"]
        directory = Path(authority["cases"][cell["id"]]["execution"]["directory"])
        assert len(list((directory / "run").glob("batch-admission-*.json"))) == 3 + bm.verification_count(cell["config"])


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["none", "unattended"], indirect=True)
@pytest.mark.parametrize(("change", "value"), [
    ("expires_at", 0), ("max_starts", 8), ("max_admission_mills", 584),
    ("account_binding", "f" * 64), ("runtime_contract", "codex-0.174.0-linux-musl-v1"),
])
def test_batch_refuses_before_any_claim(batch, change, value):
    path, authority, _ = batch
    mode = ("--unattended",) if authority["kind"] == batch_runner.UNATTENDED_KIND else ()
    assert invoke(path, {**authority, change: value}, *mode) == 1
    with Archive(Path(authority["archive"])) as archive:
        assert all(row["status"] == "unstarted" for row in bm.status(archive, authority["batch"]))


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["functional_fail", "scope", "interrupt"], indirect=True)
def test_batch_outcomes(batch, request):
    path, authority, _ = batch
    mode = request.node.callspec.params["batch"]
    assert invoke(path, authority) == (0 if mode == "functional_fail" else 1)
    results = read_results(authority)
    if mode == "functional_fail":
        assert [r["outcome"] for r in results] == ["failed", "failed"]
        assert [r["measurement"]["functional"] for r in results] == ["fail", "fail"]
        assert all(r["measurement"]["evidence"]["packet"] for r in results)
    else:
        stopped, = results
        assert stopped["outcome"] == ("interrupted" if mode == "interrupt" else "invalid")
        assert stopped["measurement"]["stage"] == "dispatch"
        assert [a["role"] for a in stopped["measurement"]["usage"]["attempts"] if a["process_started"]] == ["planner"]
        # Even after the operator clears STOP the consumed cell cannot be used again.
        (path.parent / "STOP").unlink(missing_ok=True)
        assert invoke(path, authority, "--resume") == 1
        assert read_results(authority) == results


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["none", "unattended"], indirect=True)
def test_stop_at_verifier_spawn_blocks_process_start(batch, monkeypatch):
    path, authority, plan = batch
    witness = codex_rules.witness

    async def stopping_witness(cfg, invocation, profile, *, diagnostics, before_spawn):
        def stop_before_spawn():
            path.parent.joinpath("STOP").touch()
            before_spawn()

        return await witness(cfg, invocation, profile, diagnostics=diagnostics, before_spawn=stop_before_spawn)

    monkeypatch.setattr(codex_rules, "witness", stopping_witness)
    mode = ("--unattended",) if authority["kind"] == batch_runner.UNATTENDED_KIND else ()
    assert invoke(path, authority, *mode) == 1
    stopped, = read_results(authority)
    assert stopped["outcome"] == "interrupted" and stopped["measurement"]["stage"] == "verification"
    assert stopped["measurement"]["verifications"] == {}
    directory = Path(authority["cases"][plan["cells"][0]["id"]]["execution"]["directory"])
    assert not list((directory / "run").glob("batch-admission-*.json"))
    assert not (directory / "run" / "plan.json").exists()



@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["unattended"], indirect=True)
@pytest.mark.parametrize("pause", [False, True])
def test_four_assignments_unattended(batch, monkeypatch, pause, capsys):
    path, authority, plan = batch
    assert invoke(path, authority) == 1  # Explicit opt-in required.
    assert read_results(authority) == []
    if pause:
        execute = routine.execute

        def pause_between_cells(run, *, confirm):
            rc = execute(run, confirm=confirm)
            if confirm and run.assignment["cell"] == plan["cells"][0]["id"]:
                (path.parent / "STOP").touch()
            return rc

        with monkeypatch.context() as patch:
            patch.setattr(routine, "execute", pause_between_cells)
            assert invoke(path, authority, "--unattended") == 1
        first, = read_results(authority)
        (path.parent / "STOP").unlink()
        assert invoke(path, authority, "--unattended", "--resume") == 0
        assert read_results(authority)[0] == first
    else:
        assert invoke(path, authority, "--unattended") == 0
    results = read_results(authority)
    assert [r["outcome"] for r in results] == ["failed", "failed", "passed", "passed"]
    assert sum(sum(r["launches"].values()) + len(r["measurement"]["verifications"]) for r in results) == 18
    with Archive(Path(authority["archive"])) as archive:
        paired = batch_runner.benchmark_report.report(archive, plan["sha256"])
        assert len(paired["pairs"]) == 2 and all(p["evaluated_pairs"] == 1 for p in paired["pairs"])
    for cell, result in zip(plan["cells"], results, strict=True):
        root = Path(authority["cases"][cell["id"]]["execution"]["directory"]) / "run"
        assert not any(root.glob("approve-*.sha256"))
        approval = result["measurement"]["evidence"]["approval"]
        assert approval["method"] == bm.DETERMINISTIC and approval["authority"] == routine.digest(path.read_bytes())
        assert approval["cell"] == cell["id"] and approval["batch"] == plan["sha256"]
        for filename, key in (("plan-decision.json", "planner"), ("final-decision.json", "final")):
            packet = json.loads((root / filename).read_bytes())
            verify(packet)
            assert packet["sha256"] == approval[key]
        with closing(Store(root / "evidence.db", read_only=True)) as evidence:
            (_, (label,)), = validated_records(evidence.conn)
            assert label["sha256"] == approval["label"] and label["approval"]["method"] == bm.DETERMINISTIC
            assert label["approval"]["final"] == approval["final"]
        with closing(Store(root / "execution.db", read_only=True)) as store:
            worker, = [row for row in store.attempts(1) if row["role"] == "worker"]
            assert json.loads(worker["result_json"])["summary"] == "Updated the constant"
    output = capsys.readouterr().out
    assert "Call-free admission refusal confirmed as expected" in output
    assert "Verification 2/2" in output
    for index in range(1, 5):
        assert f"assignment {index}/4] Local Run #1 · worker ok" in output
    directory = Path(output.rsplit("Batch results: ", 1)[1].splitlines()[0])
    files = {p.name: p.read_text() for p in directory.iterdir()}
    assert set(files) == {"batch-summary.json", "paired-report.json", "performance.csv", "execution.log",
                          "usage-summary.json", "verification-usage.json", "persistence-report.json", "manifest.sha256"}
    for line in files["manifest.sha256"].splitlines():
        checksum, name = line.split()
        assert sha256(files[name].encode()).hexdigest() == checksum
    rows = list(csv.DictReader(StringIO(files["performance.csv"])))
    assert len(rows) == 18
    assert sorted(int(row["admission_sequence"]) for row in rows) == list(range(1, 19))
    assert {row["run_id"] for row in rows if row["role"] == "worker"} == {"1"}
    assert len({row["execution_uid"] for row in rows}) == 4
    assert len({row["observation"] for row in rows}) == 4
    verification = json.loads(files["verification-usage.json"])["records"]
    assert len(verification) == 6 and all(v["wall_ms"] is None for v in verification)
    assert all(v["process_started"] is True and v["receipt"] for v in verification)
    links = json.loads(files["persistence-report.json"])["assignments"]
    assert all(link["local_status"] == "verified" and link["central_ingestion"] == "not_checked" for link in links)
    usage = results[0]["measurement"]["usage"]
    evidence = results[0]["measurement"]["evidence"]
    wrong = benchmark_export.case_persistence(Path(links[1]["execution_store"]).parent, usage, evidence, True)
    assert wrong["local_status"] == "mismatch" and "label" not in wrong
    assert all("synthetic hardened login" not in content and "private-fake-user" not in content
               and authority["account_binding"] not in content for content in files.values())
    assert invoke(path, authority, "--unattended", "--resume") == 0
    assert read_results(authority) == results
    resumed = Path(capsys.readouterr().out.rsplit("Batch results: ", 1)[1].splitlines()[0])
    for name in ("paired-report.json", "performance.csv", "usage-summary.json", "verification-usage.json"):
        assert (resumed / name).read_text() == files[name]
    if pause:
        subset = {**authority, "cases": {plan["cells"][-1]["id"]: authority["cases"][plan["cells"][-1]["id"]]}}
        assert invoke(path, subset, "--unattended", "--resume") == 0
        reduced = Path(capsys.readouterr().out.rsplit("Batch results: ", 1)[1].splitlines()[0])
        missing = json.loads((reduced / "persistence-report.json").read_bytes())["assignments"][0]
        assert missing["local_status"] == "unavailable" and missing["label"] == evidence["approval"]["label"]


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["unattended-invalid", "unattended-extra", "unattended-tamper",
                                   "unattended-late", "unattended-unknown", "unattended-record-drift"],
                         indirect=True)
def test_unattended_stops_without_acceptance(batch, request, monkeypatch):
    path, authority, plan = batch
    mode = request.node.callspec.params["batch"]
    reconcile, evaluate = routine.Routine.reconcile, routine.Routine.evaluate
    installed_record = routine.installed_record

    def before_reconcile(run, provenance):
        if mode == "unattended-tamper":
            (run.root / "worker.log").write_text("tampered")
        if mode == "unattended-unknown":
            next(iter(run.verification_diagnostics.values()))["process_started"] = None
        return reconcile(run, provenance)

    def late_mutation(run):
        result = evaluate(run)
        if mode == "unattended-late":
            with closing(Store(run.root / "execution.db")) as store:
                worker, = [row for row in store.attempts(1) if row["role"] == "worker"]
                store.update_attempt(worker["id"], wall_ms=worker["wall_ms"] + 1)
        if mode == "unattended-record-drift":
            monkeypatch.setattr(routine, "installed_record", lambda: "0" * 64)
        return result

    monkeypatch.setattr(routine.Routine, "reconcile", before_reconcile)
    monkeypatch.setattr(routine.Routine, "evaluate", late_mutation)
    assert invoke(path, authority, "--unattended") == 1
    stopped, = read_results(authority)
    assert stopped["outcome"] == "invalid"
    assert stopped["measurement"]["evidence"]["approval"] is None
    root = Path(authority["cases"][plan["cells"][0]["id"]]["execution"]["directory"]) / "run"
    assert not any(root.glob("approve-*.sha256"))
    with Archive(root / "archive") as archive:
        assert not any(name.startswith("label-") for name in archive.names())
    invalid_plan = mode in ("unattended-invalid", "unattended-extra")
    assert stopped["measurement"]["stage"] == ("dispatch" if invalid_plan else "reconciliation")
    if mode == "unattended-record-drift":
        assert stopped["measurement"]["failure"] == "evidence_integrity"
    if invalid_plan:
        attempts = stopped["measurement"]["usage"]["attempts"]
        assert [a["role"] for a in attempts if a["process_started"]] == ["planner"]
    if mode == "unattended-record-drift":
        monkeypatch.setattr(routine, "installed_record", installed_record)
    assert invoke(path, authority, "--unattended", "--resume") == 1
    assert read_results(authority) == [stopped]



@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["unattended"], indirect=True)
def test_unattended_expired_provider_policy_is_ineligible(batch):
    path, authority, plan = batch
    entry = authority["cases"][plan["cells"][0]["id"]]["preflight"]
    directory = Path(entry["directory"])
    policy_file = directory / "policy.review.json"
    policy = json.loads(policy_file.read_bytes())
    policy["expires_at"] = int(time.time()) - 1
    policy["reviewed_at"] = policy["expires_at"] - routine.POLICY_SECONDS
    policy = batch_runner.provider_policy._parse(json.dumps(policy).encode()).canonical
    policy_file.write_bytes(policy)
    entry["policy"] = routine.digest(policy)
    request_file = directory / "request.review.json"
    request = json.loads(request_file.read_bytes())
    request["policy_sha256"] = entry["policy"]
    raw = json.dumps(request).encode()
    request_file.write_bytes(raw)
    entry["request"] = routine.digest(raw)
    assert invoke(path, authority, "--unattended") == 1
    assert not (directory / "run").exists()
    assert read_results(authority) == []


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["unattended"], indirect=True)
def test_unattended_ctrl_c_keeps_verified_start_and_consumed_claim(batch, monkeypatch, capsys):
    path, authority, _ = batch
    dispatch = routine.Routine.dispatch

    def cancel_after_verification(run, root, provenance):
        if run.verified:
            return 130  # The existing native CLI's Ctrl-C exit status.
        return dispatch(run, root, provenance)

    monkeypatch.setattr(routine.Routine, "dispatch", cancel_after_verification)
    assert invoke(path, authority, "--unattended") == 130
    stopped, = read_results(authority)
    assert stopped["outcome"] == "interrupted" and stopped["measurement"]["stage"] == "dispatch"
    (verification,) = stopped["measurement"]["verifications"].values()
    assert verification["process_started"] is True and verification["cli_exit_code"] == 0
    output = capsys.readouterr().out
    directory = Path(output.rsplit("Batch results: ", 1)[1].splitlines()[0])
    summary = json.loads((directory / "batch-summary.json").read_bytes())
    assert summary["stop"] == "KeyboardInterrupt" and summary["confirmed_starts"] == 1
    assert [row["status"] for row in summary["assignments"]] == ["interrupted"] + ["unstarted"] * 3
    rows = list(csv.DictReader((directory / "performance.csv").read_text().splitlines()))
    assert len(rows) == 4 and rows[0]["role"] == "verification" and rows[0]["wall_ms"] == ""
    assert not any(row["label"] for row in rows)
    assert invoke(path, authority, "--unattended", "--resume") == 1
    assert read_results(authority) == [stopped]


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
@pytest.mark.parametrize("batch", ["unattended"], indirect=True)
def test_unattended_requires_protected_reviewer_reserves(batch):
    path, authority, _ = batch
    assert invoke(path, {**authority, "reviewer_reserve_mills": 259}, "--unattended") == 1
    assert read_results(authority) == []
