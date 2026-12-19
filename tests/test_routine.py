"""Installed Rules path with disposable Stores, approvals and transport."""

import asyncio
import json
import shutil
import socket
import subprocess
import time
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Timer
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from test_codex_hardened import (  # noqa: F401
    candidate_policy,
    codex_setup,
    fixture_code_mode_host,
    observer,
    public_test_bundle,
    rules,
    saved_login,
    write_policy,
)

from orch import (benchmark_manifest, cache, codex_capability, codex_rules, live_routing, provider_transport,
                  public_validation, registry, routine)
from orch.benchmark_report import report as paired_report
from orch.calibration import digest as document_digest
from orch.evidence_archive import Archive, verify
from orch.evidence_db import native_link, validated_records
from orch.execution_facts import KEY
from orch.isolation import IsolationUnavailable
from orch.store import Store


def prepare_fake(binary, mode, monkeypatch, version="0.174.0"):
    source = binary.read_text()
    if mode.startswith("unattended"):
        source = source.replace('elif "fixture plan request" in prompt and "Task 1" not in prompt:',
                                'elif "No tools or other text." in prompt:')
    start = source.index('elif role == "planner":\n')
    end = source.index('\nif mode in ("unknown-event"', start)
    source = source[:start] + '''
elif role == "planner":
    if FAULT.startswith("unattended"):
        answer = prompt.split("No tools or other text.\\n", 1)[1]
        if FAULT in ("unattended-invalid", "unattended-extra"):
            proposal = json.loads(answer)
            if FAULT == "unattended-invalid":
                proposal["tasks"][0]["prompt"] = "Change the experiment"
            else:
                proposal["tasks"][0]["files"].append("test_public.py")
            answer = json.dumps(proposal)
    else:
        name = "bad.py" if FAULT == "owner" else "candidate.py"
        answer = json.dumps({"tasks": [{"id": "t1", "title": "Task 1", "prompt": "Synthetic",
                                        "files": [name], "depends_on": []}]})
else:
    import subprocess
    import shlex

    def execute(index, command):
        item = {"id": f"item_{index}", "type": "command_execution",
                "command": "/usr/bin/bash -c " + shlex.quote(command)}
        emit("item.started", item={**item, "status": "in_progress"})
        result = subprocess.run(["/usr/bin/bash", "-c", command], capture_output=True, text=True, timeout=30,
                                env={"PATH": "/usr/bin:/bin", "GIT_OPTIONAL_LOCKS": "0"})
        output = result.stdout if FAULT != "claim" else "I observed a normal exit"
        emit("item.completed", item={**item, "status": "completed" if result.returncode == 0 else "failed",
                                    "exit_code": result.returncode, "aggregated_output": output})

    validator = "/orch-public-validation/bin/orch-validate"
    if role == "worker":
        execute(1, "/usr/bin/git show HEAD:candidate.py")
        execute(2, validator)
        if FAULT == "overlap":
            emit("item.started", item={"type":"file_change", "id":"item_3", "status":"in_progress",
                 "changes":[{"kind":"update","path":"candidate.py"}]})
            execute(9, validator)
        Path("candidate.py").write_text("value = 3" if FAULT == "failed" else "value = 2")
        emit("item.completed", item={"type":"file_change", "id":"item_3", "status":"completed",
             "changes":[{"kind":"update","path":"candidate.py"}]})
        if FAULT != "missing":
            execute(4, validator)
        if FAULT == "replaced":
            Path("other").write_text("value = 2")
            Path("other").replace("candidate.py")
        if FAULT == "unowned":
            Path("asset.bin").write_bytes(b"changed")
        answer = "Updated the constant and ran the public test.\\nRESULT: " + json.dumps({
            "summary": "Updated the constant", "interface": "candidate.value", "open_issues": [],
        })
    else:
        try:
            Path("candidate.py").write_text("forbidden")
        except OSError:
            pass
        else:
            raise AssertionError("reviewer has write access")
        execute(1, "/usr/bin/git diff --no-ext-diff --no-textconv HEAD -- candidate.py")
        execute(2, validator)
        answer = 'The diff stays within scope.\\nAPPROVE\\nSCORES: {"t1": 0.98}'
'''.replace("FAULT", repr(mode)) + source[end:]
    binary.write_text(source.replace('"0.174.0" if closed_parent', f'"{version}" if closed_parent'))
    binary.with_suffix(".scenario").write_text(json.dumps({"version": version}))
    contract = codex_capability.CONTRACTS[version]
    updates = {"binary_sha256": sha256(binary.read_bytes()).hexdigest()}
    if version == "0.177.4":
        helper = binary.parents[1] / "codex-resources/bwrap"
        host = binary.with_name("codex-code-mode-host")
        exec_server = binary.with_name("codex-exec-server")
        shutil.copy2(host, exec_server)
        updates.update(code_mode_host_sha256=sha256(host.read_bytes()).hexdigest(),
                       native_helper_sha256=sha256(helper.read_bytes()).hexdigest(),
                       exec_server_sha256=sha256(exec_server.read_bytes()).hexdigest())
    monkeypatch.setitem(codex_capability.CONTRACTS, version, replace(contract, **updates))


@pytest.fixture
def fake_operator(request, tmp_path, rules, candidate_policy, saved_login, monkeypatch):  # noqa: F811
    cfg, snapshot, binary = rules
    monkeypatch.setenv("ORCH_CACHE_DIR", str(tmp_path / "scratch"))
    project = cache.checkout()
    cfg.registry_path.unlink()
    case = tmp_path / "operator"
    case.mkdir(mode=0o700)
    (case / "home").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(case / "home"))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", str(binary))
    monkeypatch.setenv("ORCH_CODEX_BIN", str(binary))
    saved_login.write_text("synthetic hardened login")
    helper = binary.parents[1] / "codex-resources/bwrap"
    helper.parent.mkdir(exist_ok=True)
    helper.write_text("#!/bin/sh\nexit 1\n")
    helper.chmod(0o700)
    fixture_code_mode_host(binary, monkeypatch)

    def dial(address):
        assert address == "1.1.1.1"
        left, right = socket.socketpair()
        with right:
            right.sendall(b"fixture upstream")
        return left

    monkeypatch.setattr(provider_transport, "_dial", dial)
    _, policy = candidate_policy
    version = getattr(request, "param", "0.174.0")
    policy["runtime_contract"] = codex_capability.CONTRACTS[version].identifier
    policy["reviewed_at"] = int(time.time())
    policy["expires_at"] = policy["reviewed_at"] + routine.POLICY_SECONDS
    approved = write_policy(case / "policy.json", policy)
    return project, binary, snapshot, case, approved


@pytest.fixture
def case_files(fake_operator, observer, public_test_bundle, monkeypatch):  # noqa: F811
    project, binary, snapshot, case, approved = fake_operator
    shutil.copy2(observer, case / "observer")
    shutil.copy2(public_test_bundle.path, case / "bundle.zip")
    data = snapshot.as_dict()
    model = data["models"][0]
    model["pricing"][0].update(input="0.25", output="2")
    snapshot = registry.parse(data)
    monkeypatch.setattr(routine, "REGISTRY", snapshot.content_hash)
    monkeypatch.setattr(routine, "PROFILE", "codex:gpt-example-2026-11-01:high")
    (case / "registry.json").write_text(snapshot.payload)
    source = project / "candidate.py"
    source.write_text("value = 1")
    test = project / "test_public.py"
    test.write_text("import candidate\ndef test_public(): assert candidate.value == 2\n")
    git = ["/usr/bin/git", "-C", str(project)]
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=fixture", "-c", "user.email=test@invalid",
                                                "commit", "-qm", "baseline"]):
        subprocess.run([*git, *args], check=True)
    with ZipFile(case / "rollback.whl", "w") as wheel:
        wheel.writestr("orch/data/source-revision.txt", "0" * 40)
    revision = routine.gitutil.orch_commit() or "1" * 40
    if "site-packages" not in Path(routine.__file__).parts:
        monkeypatch.setattr(routine.gitutil, "orch_commit", lambda: revision)
        monkeypatch.setattr(routine, "installed_record", lambda: "a" * 64)
    monkeypatch.setattr(routine, "PROVENANCE", "synthetic")
    routine.save(case / "rollback-report.json", {"status": "passed", "revision": revision, "rollback": "0" * 40})
    (case / "runner.py").write_text("import runpy\nimport sys\n"
                                    "print(runpy.run_path('candidate.py')['value'] * int(sys.stdin.read()))\n")
    (case / "inputs").write_text("3\n")
    (case / "expected").write_text("6\n")
    resources = {name: routine.digest((case / name).read_bytes())
                 for name in ("runner.py", "inputs", "expected", "rollback.whl", "rollback-report.json")}
    request = dict(workspace=str(project), source=source.name, test=test.name, test_sha256=routine.digest(test.read_bytes()),
                   goal="fixture plan request", baseline_failure=True, baseline_sha256=routine.digest(source.read_bytes()),
                   base=routine.gitutil.head_commit(project), revision=revision, policy_sha256=approved.approval,
                   observer_sha256=routine.digest(observer.read_bytes()), bundle_sha256=public_test_bundle.sha256,
                   resources=resources, record_sha256=routine.installed_record())
    request["class"] = "defect"
    contract = json.loads((case / "policy.json").read_text())["runtime_contract"]
    if contract != codex_capability.CONTRACTS["0.174.0"].identifier:
        request["runtime_contract"] = contract
    path = case / "request.json"
    approval = routine.save(path, request)
    # The fake executable understands exec and app-server only. Native sandbox probes run separately.
    monkeypatch.setattr(public_validation, "preflight", lambda config, selection: {
        "runtime": public_validation.Runtime.inspect(selection, config.cwd).binding()})
    return binary, path, approval


@pytest.mark.parametrize(("fault", "fake_operator"), [
    *((fault, "0.174.0") for fault in ("none", "owner", "claim", "replaced", "failed", "missing", "overlap", "stop")),
    *((fault, "0.177.4") for fault in ("none", "claim", "unowned", "handoff-facts", "handoff-extra",
                                      "attempt-id", "late-record", "oracle", "benchmark", "benchmark-fixture", "benchmark-receipt",
                                      "benchmark-late-record", "benchmark-oracle", "benchmark-observer",
                                      "benchmark-marker-transient", "benchmark-marker-persistent")),
], indirect=["fake_operator"])
def test_routine_dispatch(case_files, fault, monkeypatch):
    binary, path, approved = case_files
    request = json.loads(path.read_text())
    version = request.get("runtime_contract", "").split("-")[1:2]
    if version == ["0.177.4"] and fault in ("none", "unowned"):
        project = Path(request["workspace"])
        with (project / "asset.bin").open("wb") as stream:
            stream.truncate(40 * 1024**2)
        git = ["/usr/bin/git", "-C", str(project)]
        subprocess.run([*git, "add", "asset.bin"], check=True)
        subprocess.run([*git, "-c", "user.name=fixture", "-c", "user.email=test@invalid",
                        "commit", "-qm", "Add tracked asset"], check=True)
        request.update(base=routine.gitutil.head_commit(project), checkout_max_bytes=64 * 1024**2)
    if fault in ("oracle", "benchmark-oracle"):
        expected = path.parent / "expected"
        expected.write_text("9\n")
        request["resources"]["expected"] = routine.digest(expected.read_bytes())
    if fault.startswith("benchmark"):
        archive_path = path.parent.parent / "benchmark"
        high = routine.PROFILE
        low = high.removesuffix(":high") + ":low"
        arms = [{"name": name, "strategy": "rules", "planner": high, "worker": spec, "reviewer": high,
                 "slots": 1, "tasks": 1, "worker_attempts": 1, "planner_attempts": 1}
                for name, spec in (("a_low", low), ("b_high", high))]
        with Archive(archive_path, initialize="synthetic") as archive:
            plan = benchmark_manifest.register(archive, {
                "protocol": benchmark_manifest.ROUTINE, "seed": 0, "implementation": request["revision"],
                "runtime": document_digest(request["runtime_contract"]), "registry": routine.REGISTRY,
                "record": request["record_sha256"],
                "observer": "0" * 64 if fault == "benchmark-observer" else request["observer_sha256"],
                "max_invocations": 9, "max_admission_mills": 585,
                "families": [{"family": document_digest("benchmark"), "window": "training",
                              "seed_commit": request["base"], "goal": document_digest(request["goal"]),
                              "evaluator": benchmark_manifest.evaluator(request["resources"]),
                              "fixture": benchmark_manifest.fixture(request), "arms": arms}]})
        batch, cell = plan["sha256"], plan["cells"][0]["id"]
        request["assignment"] = {"archive": str(archive_path), "batch": batch, "cell": cell}
        if fault == "benchmark-fixture":
            request["baseline_failure"] = False
    path.write_text(json.dumps(request))
    approved = routine.digest(path.read_bytes())
    prepare_fake(binary, fault, monkeypatch, version[0] if version else "0.174.0")

    root = path.parent / "run"
    save = routine.save

    def operator_save(path, value):
        token = save(path, value)
        if path.parent == root and path.name in ("plan.json", "review.json"):
            if fault in ("late-record", "benchmark-late-record") and path.name == "review.json":
                with closing(Store(root / "execution.db")) as store:
                    worker = store.attempts(1)[1]
                    store.update_attempt(worker["id"], wall_ms=worker["wall_ms"] + 1)
            (root / f"approve-{path.stem}.sha256").write_text(token)
            if fault == "stop":
                (root / "STOP").touch()
        return token

    monkeypatch.setattr(routine, "save", operator_save)
    if fault in ("handoff-facts", "handoff-extra"):
        set_handoff = Store.set_attempt_handoff

        def corrupt_handoff(store, attempt_id, handoff):
            set_handoff(store, attempt_id, handoff)
            row = next(row for row in store.attempts(1) if row["id"] == attempt_id)
            result = json.loads(row["result_json"])
            if fault == "handoff-facts":
                result[KEY]["process"]["termination"] = "signal"
            else:
                result["unapproved"] = True
            store.update_attempt(attempt_id, result_json=json.dumps(result))

        monkeypatch.setattr(Store, "set_attempt_handoff", corrupt_handoff)
    if fault == "attempt-id":
        reconcile = routine.Routine.reconcile
        attempts = Store.attempts

        def reconcile_with_substituted_id(run, provenance):
            def substitute(store, run_id):
                rows = list(map(dict, attempts(store, run_id)))
                rows[0]["id"] += 100
                return rows

            with monkeypatch.context() as patch:
                patch.setattr(Store, "attempts", substitute)
                return reconcile(run, provenance)

        monkeypatch.setattr(routine.Routine, "reconcile", reconcile_with_substituted_id)
    args = [str(path), "--approve-request", approved, "--confirm-model-call"]
    if fault in ("benchmark-fixture", "benchmark-observer"):
        binding = "release" if fault == "benchmark-observer" else "task"
        with pytest.raises(ValueError, match=f"benchmark {binding} binding mismatch"):
            routine.main(args)
        with Archive(archive_path) as archive:
            assert all(row["status"] == "unstarted" for row in benchmark_manifest.status(archive, batch))
        assert not (root / "receipt.json").exists()
        return
    if fault in ("benchmark-marker-transient", "benchmark-marker-persistent"):
        marker = path.parent.parent / ".codex"
        monkeypatch.setattr(codex_capability, "VERIFICATION_ANCESTOR_CONFIG", (marker,))
        handle = codex_rules.Backend.handle
        blockers = codex_capability._configuration_blockers

        def concurrent_marker(backend, event, state, result):
            if event.get("type") == "thread.started":
                subprocess.run(["/usr/bin/mkdir", str(marker)], check=True)
            return handle(backend, event, state, result)

        def check_marker():
            paths = blockers()
            if str(marker) in paths and fault == "benchmark-marker-transient":
                marker.rmdir()
            return paths

        monkeypatch.setattr(codex_rules.Backend, "handle", concurrent_marker)
        monkeypatch.setattr(codex_capability, "_configuration_blockers", check_marker)
        with pytest.raises(ValueError, match="verify refused"):
            routine.main(args)
        assert not (root / "plan.json").exists() and not (root / "execution.db").exists()
        assert not (root / "receipt.json").stat().st_size
        with Archive(archive_path) as archive:
            result = archive.read(f"result-{batch}-{cell}.json")
            assert result["outcome"] == "invalid" and result["measurement"]["stage"] == "verification"
            assert result["measurement"]["evidence"]["receipts"] == {}
            verification, = result["measurement"]["verifications"].values()
            assert verification["process_started"] and verification["cli_exit_code"] == 0
            assert all(verification["checks"].values())
            assert verification["context_changes"] == ["managed_configuration"]
            assert verification["configuration_context"] == {
                "observer": "orch_host", "phase": "after_process_exit", "before": [],
                "detected": [str(marker)], "after_failure": [str(marker)] if marker.exists() else [],
            }
            assert marker.exists() == (fault == "benchmark-marker-persistent")
        return
    if fault == "benchmark-receipt":
        routing = routine.Routine.routing

        def invalid_second_receipt(run, operation, output, options, profiles):
            payload = routing(run, operation, output, options, profiles)
            if operation == "verify" and profiles == (low,):
                return {**payload, "profile": high}
            return payload

        monkeypatch.setattr(routine.Routine, "routing", invalid_second_receipt)
        with pytest.raises(ValueError, match="fresh receipt required"):
            routine.main(args)
        assert not (root / "execution.db").exists()
        with Archive(archive_path) as archive:
            result = archive.read(f"result-{batch}-{cell}.json")
            assert result["outcome"] == "invalid"
            assert result["measurement"]["stage"] == "verification"
            assert set(result["measurement"]["verifications"]) == {high, low}
            comparison = paired_report(archive, batch)
            assert comparison["pairs"][0]["missing_pairs"] == 1
            assert all(item["functional"]["labeled"] == 0 for item in comparison["profiles"])
        return
    if fault == "benchmark-late-record":
        with pytest.raises(ValueError, match="reviewed records changed"):
            routine.main(args)
        with (closing(Store(root / "evidence.db", read_only=True)) as evidence,
              Archive(root / "archive") as local, Archive(archive_path) as archive):
            (observation, labels), = validated_records(evidence.conn)
            assert not labels and f"label-{observation['id']}.json" not in local.names()
            result = archive.read(f"result-{batch}-{cell}.json")
            assert result["measurement"]["failure"] == "evidence_integrity"
            assert result["measurement"]["functional"] is None
            comparison = paired_report(archive, batch)
            assert comparison["pairs"][0]["missing_pairs"] == 1
            row = next(item for item in comparison["profiles"] if item["profile"] == low)
            assert row["confirmed_native_launches"] == 5 and row["functional"]["labeled"] == 0
        return
    if fault in ("none", "benchmark", "benchmark-oracle"):
        rejected = fault == "benchmark-oracle"
        assert routine.main(args) == int(rejected)
        if fault.startswith("benchmark"):
            with Archive(archive_path) as archive:
                result = archive.read(f"result-{batch}-{cell}.json")
                assert result["outcome"] == ("failed" if rejected else "passed")
                assert result["measurement"]["functional"] == ("fail" if rejected else "pass")
                assert result["measurement"]["evidence"]["packet"] == (root / "approve-review.sha256").read_text()
                assert set(result["measurement"]["verifications"]) == {high, low}
                assert [row["requested"]["effort"] for row in result["measurement"]["usage"]["attempts"]] == [
                    "high", "low", "high"]
                assert not benchmark_manifest.claim(archive, batch, cell)
                comparison = paired_report(archive, batch)
                assert comparison["ranking"] is None and comparison["pairs"][0]["missing_pairs"] == 1
                row, = [item for item in comparison["profiles"] if item["profile"] == low]
                assert row["confirmed_native_launches"] == 5 and row["functional"]["positive"] == int(not rejected)
                assert row["verification_wall_ms"] is None
            second_case = path.parent.with_name("second-operator")
            second_case.mkdir(mode=0o700)
            (second_case / "home").mkdir(mode=0o700)
            for name in (*request["resources"], "observer", "bundle.zip", "registry.json", "policy.json"):
                shutil.copy2(path.parent / name, second_case / name)
            second_project = cache.checkout()
            subprocess.run(["/usr/bin/git", "clone", "--no-local", "-q", request["workspace"], str(second_project)],
                           check=True)
            second_project.chmod(0o700)
            second_request = {**request, "workspace": str(second_project),
                              "assignment": {**request["assignment"], "cell": plan["cells"][1]["id"]}}
            second_path = second_case / "request.json"
            second_approval = save(second_path, second_request)
            first_root = root
            root = second_case / "run"
            with monkeypatch.context() as patch:
                patch.setenv("HOME", str(second_case / "home"))
                patch.setattr(live_routing, "_directory", lambda: second_case / "attestations")
                assert routine.main([str(second_path), "--approve-request", second_approval,
                                     "--confirm-model-call"]) == int(rejected)
            with Archive(archive_path) as archive:
                comparison = paired_report(archive, batch)
                pair, = comparison["pairs"]
                assert pair["assigned_pairs"] == pair["evaluated_pairs"] == 1 and pair["missing_pairs"] == 0
                row = next(item for item in comparison["profiles"] if item["profile"] == high)
                assert row["confirmed_native_launches"] == 4 and row["functional"]["positive"] == int(not rejected)
                assert all(state["status"] == "recorded" for state in benchmark_manifest.status(archive, batch))
            root = first_root
    else:
        reason = {"attempt-id": "attempts changed", "late-record": "reviewed records changed",
                  "oracle": "independent functional failure"}.get(fault, "Supervisor stopped")
        with pytest.raises(ValueError, match=reason):
            routine.main(args)
        assert (root / "stop.json").exists()
        if fault not in ("attempt-id", "late-record", "oracle"):
            assert not (root / "reviewer.log").exists()
        if fault == "attempt-id":
            assert not (root / "evaluation.json").exists()
    if fault in ("none", "late-record", "oracle", "benchmark", "benchmark-oracle"):
        packet = json.loads((root / "review.json").read_bytes())
        evaluation = json.loads((root / "evaluation.json").read_bytes())
        verify(packet)
        verify(evaluation)
        assert evaluation["passed"] == (fault not in ("oracle", "benchmark-oracle"))
        with closing(Store(root / "evidence.db", read_only=True)) as evidence, Archive(root / "archive") as archive:
            (observation, [label]), = validated_records(evidence.conn)
            assert archive.read(f"run-{observation['id']}.json") == observation
            assert archive.read(f"label-{observation['id']}.json") == label
            assert packet["label"] == label["sha256"]
            assert label["result"]["verdict"] == ("functional_failure" if fault in ("oracle", "benchmark-oracle") else "functional_pass")
        if fault == "oracle":
            assert json.loads((root / "stopped-usage.json").read_bytes())["independent_acceptance"]["functional"] == "fail"
    if fault == "none":
        scope = json.loads((root / "scope.json").read_bytes())
        verify(scope)
        assert scope["checkout_max_bytes"] == request.get("checkout_max_bytes", 256 * 1024**2)
        assert scope["approval"] == approved
        if version == ["0.177.4"]:
            assert "asset.bin" in scope["tree"]
    with closing(Store(root / "execution.db", read_only=True)) as store:
        attempts = store.attempts(1)
        roles = ["planner"] if fault in ("owner", "stop") else ["planner", "worker"]
        finished_roles = fault in ("none", "attempt-id", "late-record", "oracle", "benchmark", "benchmark-oracle")
        assert [row["role"] for row in attempts] == (list(routine.ROLES) if finished_roles else roles)
        reservation = store.routing_decision(attempts[0]["routing_decision_id"])["selection"]["admission"]
        assert reservation["review_reservation_usd"] == routine.QUOTE
        if fault in ("none", "oracle", "benchmark", "benchmark-oracle"):
            worker = attempts[1]
            handoff = json.loads(worker["result_json"])
            assert handoff["summary"] == "Updated the constant"
            assert handoff["interface"] == "candidate.value" and handoff["open_issues"] == []
            assert worker["execution_finished_at"] >= worker["finished_at"] and worker["reviewer_score"] == 0.98
            assert packet["attempts"] == [routine.raw_attempt(row) for row in attempts]
            assert native_link(store, observation) == 1

        if fault == "failed":
            record = json.loads(attempts[-1]["result_json"])["_execution_facts"]["public_validation"]
            assert record["commands"][-1]["termination"] == "exit"
            assert record["commands"][-1]["exit_code"] == 1
        if fault == "claim":
            record = json.loads(attempts[-1]["result_json"])["_execution_facts"]["public_validation"]
            assert all(command["termination"] == "unknown" for command in record["commands"])


@pytest.mark.parametrize(("changes", "error", "message"), [
    ({"checkout_max_bytes": True}, IsolationUnavailable, "isolation_manifest_capacity_invalid"),
    ({"checkout_max_bytes": 1024**3 + 1}, IsolationUnavailable, "isolation_manifest_capacity_invalid"),
    ({"checkout_max_bytes": 1}, IsolationUnavailable, "isolation_manifest_checkout_too_large"),
    ({"checkout_max_byte": 1024**3}, ValueError, "invalid request fields"),
])
def test_capacity_overrides_fail_closed(case_files, changes, error, message):
    _, path, approved = case_files
    request = json.loads(path.read_text()) | changes
    path.write_text(json.dumps(request))
    with pytest.raises(ValueError, match="request approval mismatch"):
        routine.Routine(path, approved)
    with pytest.raises(error, match=message):
        routine.Routine(path, routine.digest(path.read_bytes()))
    assert not (path.parent / "run").exists()


@pytest.mark.parametrize("replacement", [None, "directory", "symlink"])
def test_routine_requires_complete_head_tree(case_files, replacement):
    _, path, _ = case_files
    request = json.loads(path.read_text())
    project = Path(request["workspace"])
    git = ["/usr/bin/git", "-C", str(project)]
    (project / "extra.txt").write_text("tracked")
    subprocess.run([*git, "add", "extra.txt"], check=True)
    subprocess.run([*git, "-c", "user.name=fixture", "-c", "user.email=test@invalid",
                    "commit", "-qm", "Add tracked file"], check=True)
    subprocess.run([*git, "update-index", "--skip-worktree", "extra.txt"], check=True)
    tracked = project / "extra.txt"
    tracked.unlink()
    if replacement == "directory":
        tracked.mkdir()
    elif replacement == "symlink":
        tracked.symlink_to(request["source"])
    assert not routine.gitutil.git(project, "--no-optional-locks", "status", "--porcelain",
                                  "--ignored", "--untracked-files=all")
    request["base"] = routine.gitutil.head_commit(project)
    path.write_text(json.dumps(request))
    with pytest.raises(ValueError, match="baseline mismatch"):
        routine.Routine(path, routine.digest(path.read_bytes()))
    assert not (path.parent / "run").exists()


def test_protected_reserve(case_files, monkeypatch):
    binary, path, approved = case_files
    prepare_fake(binary, "none", monkeypatch)
    monkeypatch.setattr(routine, "CAP", routine.QUOTE * 2)
    with pytest.raises(ValueError, match="insufficient budget"):
        routine.main([str(path), "--approve-request", approved, "--confirm-model-call"])
    assert not (path.parent / "run" / "receipt.json").exists()


def test_stale_approval(tmp_path):
    (tmp_path / "approve-plan.sha256").touch()
    with pytest.raises(ValueError, match="stale operator approval"):
        routine.approval(tmp_path, "plan", {})



def test_planner_approval_cancellation_releases_executor(tmp_path):
    run = object.__new__(routine.Routine)
    run.root = tmp_path
    run.batch_guard = None

    async def cancel():
        task = asyncio.create_task(run.approve_plan({"tasks": []}))
        while not (tmp_path / "plan.json").is_file():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # Bound the test even when approval is stuck in an uncancellable worker thread.
    rescue = Timer(5, lambda: (tmp_path / "STOP").touch())
    rescue.start()
    try:
        asyncio.run(cancel())
        assert not (tmp_path / "STOP").exists()
        assert not (tmp_path / "approve-plan.sha256").exists()
    finally:
        rescue.cancel()
        rescue.join()


def test_late_approval_cannot_pass_the_deadline(tmp_path, monkeypatch):
    clock = [0]

    def sleep(_):
        clock[0] = 600
        packet = tmp_path / "plan.json"
        (tmp_path / "approve-plan.sha256").write_text(routine.digest(packet.read_bytes()))

    monkeypatch.setattr(routine, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    with pytest.raises(ValueError, match="approval stopped"):
        routine.approval(tmp_path, "plan", {"tasks": []})
