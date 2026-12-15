"""Exercise the native runner with the actual hardened comparative lifecycle."""
import json
from pathlib import Path
import shutil
import time

import pytest
from test_routine import (  # noqa: F401
    candidate_policy, case_files, codex_setup, fake_operator, fixture_code_mode_host,
    observer, prepare_fake, public_test_bundle, rules, saved_login,
)

from orch import batch_runner, benchmark_manifest as bm, codex_account, codex_rules, live_routing, routine
from orch.calibration import digest
from orch.evidence_archive import Archive


@pytest.fixture
def batch(case_files, monkeypatch, request, capsys):
    mode = getattr(request, "param", "none")
    # The individual routine fixture deliberately uses a single attestation root.
    # Batch execution must exercise the production per-HOME receipt lookup.
    monkeypatch.setattr(live_routing, "_directory", lambda: Path.home() / ".orch/routing-attestations")
    binary, request_path, _ = case_files
    prepare_fake(binary, "owner" if mode == "scope" else "none", monkeypatch, "0.177.4")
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
    with Archive(archive_path, initialize="synthetic") as archive:
        plan = bm.register(archive, {**scope, "families": [family]})
    family_root = source.with_name("family")
    family_root.mkdir(mode=0o700)
    shutil.copytree(project, family_root / "seed")
    for name in ("runner.py", "inputs", "expected"):
        shutil.copyfile(source / name, family_root / name).chmod(0o600)
    template = family_root / "request-template.json"
    routine.save(template, request)
    template.chmod(0o600)
    families = source.with_name("families.json")
    routine.save(families, {family["family"]: str(family_root)})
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
    authority_path = source.with_name("authority.json")
    authority_path.touch(mode=0o600)

    def write_approval(directory, name, packet, *, check):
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
@pytest.mark.parametrize(("change", "value"), [
    ("expires_at", 0), ("max_starts", 8), ("max_admission_mills", 584),
    ("account_binding", "f" * 64), ("runtime_contract", "codex-0.174.0-linux-musl-v1"),
])
def test_batch_refuses_before_any_claim(batch, change, value):
    path, authority, _ = batch
    assert invoke(path, {**authority, change: value}) == 1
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
def test_stop_at_verifier_spawn_blocks_process_start(batch, monkeypatch):
    path, authority, plan = batch
    witness = codex_rules.witness

    async def stopping_witness(cfg, invocation, profile, *, diagnostics, before_spawn):
        def stop_before_spawn():
            path.parent.joinpath("STOP").touch()
            before_spawn()

        return await witness(cfg, invocation, profile, diagnostics=diagnostics, before_spawn=stop_before_spawn)

    monkeypatch.setattr(codex_rules, "witness", stopping_witness)
    assert invoke(path, authority) == 1
    stopped, = read_results(authority)
    assert stopped["outcome"] == "interrupted" and stopped["measurement"]["stage"] == "verification"
    assert stopped["measurement"]["verifications"] == {}
    directory = Path(authority["cases"][plan["cells"][0]["id"]]["execution"]["directory"])
    assert not list((directory / "run").glob("batch-admission-*.json"))
    assert not (directory / "run" / "plan.json").exists()
