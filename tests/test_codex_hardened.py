"""Exercise the committed closed parent via existing Codex receipt and Rules paths."""

import asyncio
import json
import os
import socket
import subprocess
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from test_codex_rules import A, codex_setup, reviewed_runtime, rules, saved_login  # noqa: F401
from test_public_validation import observer, public_test_bundle  # noqa: F401

from orch import (
    attestations,
    cli,
    codex_account,
    codex_capability,
    codex_hardened,
    codex_rules,
    evidence_collection,
    provider_policy,
    provider_transport,
    public_validation,
    routing_usage,
)
from orch.agents import ClaudeBackend, run_agent
from orch.config import Config
from orch.evidence_archive import Archive
from orch.evidence_db import validated_records
from orch.evidence_ingestion import ingest
from orch.isolation import OfflineIsolation, workspace_manifest
from orch.live_routing import RoutingUnavailable, _executable_identity
from orch.profiles import AgentProfile
from orch.store import Store


@pytest.fixture
def candidate_policy(tmp_path, monkeypatch):
    monkeypatch.setattr(provider_policy, "SANDBOX_TEMP_ROOTS", ())
    path = tmp_path / "provider-policy.json"
    document = {"version": 1, **codex_hardened.policy_context(), "reviewed_at": int(time.time()) - 60,
                "expires_at": int(time.time()) + 3600, "destinations": [
                    {"authority": "chatgpt.com", "port": 443, "address": "1.1.1.1",
                     "provenance": "disposable transport fixture"}]}
    return path, document


def write_policy(path, document):
    replacement = path.with_suffix(".pending")
    replacement.touch(mode=0o600)
    replacement.write_text(json.dumps(document))
    replacement.replace(path)
    return provider_policy.Selection(path, provider_policy._parse(path.read_bytes()).sha256)


def test_hardened_runtime_gate_precedes_account_access(tmp_path):
    contract = codex_capability.CONTRACTS["0.174.0"]
    capability = codex_capability.Capability(installed=True, contract=contract, path=Path("/reviewed/codex"),
                                             binary_sha256=contract.binary_sha256, reason="supported")
    with pytest.raises(RoutingUnavailable, match="codex_hardened_provider_policy_missing"):
        codex_hardened.qualify(capability, None, tmp_path)
    with pytest.raises(RoutingUnavailable, match="codex_scope_configuration_unverified"):
        codex_hardened.qualify(replace(capability, reason="codex_scope_configuration_unverified"), None, tmp_path)
    with pytest.raises(RoutingUnavailable, match="codex_hardened_runtime_unsupported"):
        codex_hardened.qualify(replace(capability, contract=None), None, tmp_path)


@pytest.mark.parametrize(("field", "value", "status"), [
    ("runtime_contract", "codex-0.172.0-v1", "runtime_mismatch"),
    ("broker_sha256", "0" * 64, "broker_mismatch"),
    ("tls_ca_bundle_sha256", "0" * 64, "tls_mismatch"),
    ("expires_at", 0, "policy_invalid"),
    ("destinations", [], "policy_invalid"),
])
def test_provider_policy_rejects_incompatible_fields(candidate_policy, tmp_path, field, value, status):
    path, document = candidate_policy
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    document[field] = value
    path.touch(mode=0o600)
    path.write_text(json.dumps(document))
    selection = provider_policy.Selection(path, None)
    if status == "policy_invalid":
        with pytest.raises(RoutingUnavailable, match=status):
            codex_hardened.inspect_policy(selection, workspace)
    else:
        assert codex_hardened.inspect_policy(selection, workspace)[1].endswith(status)


@pytest.mark.parametrize(("field", "value"), [
    ("address", "127.0.0.1"), ("address", "::1"), ("address", "2606:4700::1%zone"),
    ("address", "10.0.0.1"), ("authority", "chatgpt.com:443"), ("authority", "example.com"),
    ("port", 80), ("provenance", "control\ncharacters"),
])
def test_provider_policy_rejects_unsafe_destinations(candidate_policy, field, value):
    _, document = candidate_policy
    document["destinations"][0][field] = value
    with pytest.raises(ValueError):
        provider_policy._parse(json.dumps(document).encode())


def test_new_runtime_cannot_resolve_account_outside_hardened_boundary(tmp_path):
    capability = codex_capability.Capability(True, contract=codex_capability.CONTRACTS["0.177.4"])
    with pytest.raises(RoutingUnavailable, match="hardened_execution_required"):
        codex_account.resolve(Config(cwd=tmp_path), capability, "subscription")


def test_provider_policy_is_bound_to_selected_runtime(candidate_policy, tmp_path):
    path, document = candidate_policy
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    newer = codex_capability.CONTRACTS["0.177.4"].identifier
    old = write_policy(path, document)
    assert codex_hardened.inspect_policy(old, workspace, runtime=newer)[1].endswith("runtime_mismatch")
    document["runtime_contract"] = newer
    new = write_policy(path, document)
    assert codex_hardened.inspect_policy(new, workspace)[1].endswith("runtime_mismatch")
    assert codex_hardened.inspect_policy(new, workspace, runtime=newer)[1] == "approved"


def test_provider_policy_origin_approval_expiry_and_atomic_replacement(candidate_policy, tmp_path, capsys):
    path, document = candidate_policy
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    command = ["routing", "provider-policy", str(path), "-C", str(workspace)]
    assert cli.main(command) == 2
    assert json.loads(capsys.readouterr().out)["status"].endswith("missing")
    approval = write_policy(path, document)
    assert cli.main(command) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["status"].endswith("approval_missing") and observed["sha256"] == approval.approval
    assert cli.main([*command, "--approve-provider-policy", approval.approval]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "approved"
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    with pytest.raises(RoutingUnavailable, match="origin_untrusted"):
        provider_policy.load(replace(approval, path=alias), workspace)
    alias.unlink()
    alias.hardlink_to(path)
    with pytest.raises(RoutingUnavailable, match="origin_untrusted"):
        provider_policy.load(approval, workspace)
    alias.unlink()
    path.chmod(0o644)
    with pytest.raises(RoutingUnavailable, match="origin_untrusted"):
        provider_policy.load(approval, workspace)
    path.chmod(0o600)
    parent_alias = tmp_path / "parent-alias"
    parent_alias.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RoutingUnavailable, match="origin_untrusted"):
        provider_policy.load(replace(approval, path=parent_alias / path.name), workspace)
    with pytest.raises(RoutingUnavailable, match="origin_untrusted"):
        provider_policy.load(replace(approval, path=Path("~other-user/policy.json")), workspace)
    inside = write_policy(workspace / "candidate-policy.json", document)
    with pytest.raises(RoutingUnavailable, match="origin_untrusted"):
        provider_policy.load(inside, workspace)
    pending = path.with_suffix(".pending")
    pending.write_text("{")
    pending.chmod(0o600)
    assert codex_hardened.inspect_policy(approval, workspace)[1] == "approved"
    pending.replace(path)
    with pytest.raises(RoutingUnavailable, match="policy_invalid"):
        codex_hardened.inspect_policy(approval, workspace)
    expired = write_policy(path, dict(document, expires_at=int(time.time()) - 1))
    assert codex_hardened.inspect_policy(expired, workspace)[1].endswith("policy_expired")


def test_policy_open_rejects_ancestor_replaced_with_symlink(candidate_policy, tmp_path, monkeypatch):
    _, document = candidate_policy
    workspace, ancestor, replacement = (tmp_path / name for name in ("workspace", "trusted", "replacement"))
    workspace.mkdir()
    for directory in (ancestor, replacement):
        (directory / "private").mkdir(parents=True)
        write_policy(directory / "private/policy.json", document)
    selection = write_policy(ancestor / "private/policy.json", document)
    real_open = os.open

    def replace_ancestor(name, *args, **kwargs):
        if name in ("trusted", ancestor / "private"):
            ancestor.rename(tmp_path / "old-trusted")
            ancestor.symlink_to(replacement, target_is_directory=True)
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace_ancestor)
    with pytest.raises(RoutingUnavailable, match="origin_untrusted"):
        provider_policy.load(selection, workspace)


def no_network(address):
    raise AssertionError(f"unexpected externally dialled fixture address {address}")


def fixture_code_mode_host(executable, monkeypatch):
    host = executable.with_name("codex-code-mode-host")
    host.write_text("#!/bin/sh\nexit 0\n")
    host.chmod(0o700)
    digest = sha256(host.read_bytes()).hexdigest()
    monkeypatch.setattr(codex_hardened, "CODE_MODE_HOST_SHA256", digest)
    monkeypatch.setitem(codex_capability.CONTRACTS, "0.174.0",
                        replace(codex_capability.CONTRACTS["0.174.0"], code_mode_host_sha256=digest))
    return host


@pytest.mark.parametrize("present", [False, True])
def test_closed_parent_requires_pinned_code_mode_host(tmp_path, present):
    bin_dir = tmp_path / "bin"
    helpers = tmp_path / "codex-resources"
    for directory in (bin_dir, helpers):
        directory.mkdir()
    executable = bin_dir / "codex"
    for path in (executable, helpers / "bwrap"):
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
    if present:
        host = bin_dir / "codex-code-mode-host"
        host.write_text("#!/bin/sh\nexit 0\n")
        host.chmod(0o700)
    with pytest.raises(RoutingUnavailable, match="codex_hardened_code_mode_host_unverified"):
        codex_hardened.ClosedParent.inspect(executable)


def instrument_validator(validation_mode, request, monkeypatch, tmp_path):
    if validation_mode not in ("off", "claim"):
        binary_observer = request.getfixturevalue("observer")
        original = codex_rules.Backend.launcher

        @contextmanager
        def instrument(self, args, cwd, *, read_only):
            with original(self, args, cwd, read_only=read_only) as (argv, fds):
                if self.validation_events is None:
                    yield argv, fds
                    return
                with self.validation_events.observed_launch(
                        argv, cwd, observer=binary_observer, artifact=cwd / "candidate.py",
                        log=tmp_path / f"observer-{read_only}.log") as traced:
                    yield traced, fds

        monkeypatch.setattr(codex_rules.Backend, "launcher", instrument)


@pytest.mark.parametrize("validation_mode", ["off", "pass", "fail", "claim", "exit137", "signal"])
async def test_closed_parent_rules_with_scoped_receipt(
    rules, saved_login, reviewed_runtime, candidate_policy, tmp_path, monkeypatch, capsys,  # noqa: F811
    validation_mode, request,
):
    cfg, snapshot, binary = rules
    workspace = cfg.cwd
    workspace.chmod(0o700)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
           "GIT_AUTHOR_EMAIL": "fixture@invalid", "GIT_COMMITTER_EMAIL": "fixture@invalid"}
    (workspace / "candidate.py").write_text("value = 1\n")
    for cmd in (("init", "-q"), ("add", "candidate.py"), ("commit", "-qm", "fixture baseline")):
        await asyncio.to_thread(subprocess.run, ["/usr/bin/git", *cmd], env=env, cwd=workspace, check=True)

    path, document = candidate_policy
    approval = write_policy(path, document)
    cfg = replace(cfg, codex_auth="subscription", codex_request_profiles=(A,), profiles=[A], agents=1,
                  codex_execution="hardened", provider_policy=approval)
    ordinary_cfg = replace(cfg, codex_execution=None, provider_policy=None)
    validation_flags = []
    if validation_mode != "off":
        selected = request.getfixturevalue("public_test_bundle")
        (workspace / "test_public.py").write_text(
            "# claim only\n" if validation_mode == "claim" else
            "import subprocess, sys\ndef test_public(tmp_path):\n"
            "    got = subprocess.check_output([sys.executable, '-c', "
            "'from candidate import value; print(value)'], cwd=tmp_path, text=True)\n"
            f"    assert got.strip() == {str(2 if validation_mode == 'pass' else 3)!r}\n")
        if validation_mode in ("exit137", "signal"):
            action = "os._exit(137)" if validation_mode == "exit137" else "os.kill(os.getpid(), 9)"
            (workspace / "test_public.py").write_text(
                f"import os\nprint('orch:timeout', flush=True)\n{action}\n")
        cfg = replace(cfg, public_validation=selected)
        validation_flags = ["--validation-bundle", str(selected.path),
                            "--approve-validation-bundle", selected.sha256, "--validation-test", "test_public.py"]
    ordinary_receipt = await attestations.verify_shared(ordinary_cfg, snapshot, A, .01, confirm=True,
                                                        authentication="subscription",
                                                        qualify_runtime=reviewed_runtime.identifier)
    saved_login.write_text("synthetic hardened login")
    helper = binary.parents[1] / "codex-resources/bwrap"
    helper.parent.mkdir(exist_ok=True)
    helper.write_text("#!/bin/sh\nexit 1\n")
    helper.chmod(0o700)
    fixture_code_mode_host(binary, monkeypatch)
    dials = []

    def fixture_dial(address):
        dials.append(address)
        left, right = socket.socketpair()
        with right:
            right.sendall(b"fixture upstream")
        return left

    monkeypatch.setattr(provider_transport, "_dial", fixture_dial)

    def no_fallback(*args):
        pytest.fail("hardened invocation selected the ordinary launcher")

    monkeypatch.setattr(codex_account.Account, "launch", no_fallback)
    hardened_quote = codex_rules.quote(snapshot, cfg, A).usd
    with pytest.raises(RoutingUnavailable, match="codex_hardened_verification_estimate_below_quote"):
        await attestations.verify_shared(cfg, snapshot, A, hardened_quote / 2, confirm=True,
                                         authentication="subscription", qualify_runtime=reviewed_runtime.identifier)
    assert not dials
    capability = codex_capability.inspect(cfg)
    invocation = codex_rules.Invocation.resolve(cfg, capability, "subscription")
    assert attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())["status"] == "attestation_missing"
    parent = invocation.parent
    receipt = await attestations.verify_shared(cfg, snapshot, A, hardened_quote, confirm=True,
                                                authentication="subscription",
                                                qualify_runtime=reviewed_runtime.identifier)
    assert receipt["scope"] == "hardened_shared_edit"
    assert receipt["attestation"] != ordinary_receipt["attestation"]
    assert attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())["status"] == "attestation_request_verified"
    newer = codex_capability.CONTRACTS["0.177.4"]
    other_parent = replace(parent, runtime=newer.identifier)
    old_ref = attestations._shared_name(A, "subscription", parent)
    new_ref = attestations._shared_name(A, "subscription", other_parent)
    assert old_ref != new_ref
    # Even a correctly signed old receipt at the other runtime's reference
    # must fail applicability when all other inputs are held constant.
    with attestations._storage(cfg) as (_, fd, seal):
        ref = attestations._read(fd, old_ref, 64).decode("ascii")
        data = attestations._receipt(fd, seal, ref)
        binding = json.loads(json.dumps(data["binding"]))
        binding["invocation"]["runtime_contract"] = newer.identifier
        assert attestations._applicable(data, binding, time.time(), attestations._boot_clock()) == (
            "attestation_invocation_changed"
        )
    for changed in (replace(parent, mounts=(*parent.mounts, "/changed-fixture-policy")),
                    replace(parent, code_mode_host_identity=(None, "changed-fixture-code-mode-host")),
                    replace(parent, ca_sha256="changed-fixture-ca")):
        mismatch = attestations.shared_compatibility(cfg, snapshot, A, replace(invocation, parent=changed), time.time())
        assert mismatch["status"] == "attestation_invocation_changed"
        assert mismatch["context_changes"] == ["hardened_policy"]

    filesystem = codex_rules._filesystem

    def changed_reader(*args, read_only=False, **kwargs):
        result = filesystem(*args, read_only=read_only, **kwargs)
        return result + "changed-read-policy" if read_only else result

    with monkeypatch.context() as patch:
        patch.setattr(codex_rules, "_filesystem", changed_reader)
        mismatch = attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())
        assert mismatch["status"] == "attestation_invocation_changed"
        assert mismatch["context_changes"] == ["permission_scope"]

    trusted_registry = tmp_path / "trusted-registry.json"
    cfg.registry_path.rename(trusted_registry)
    archive, evidence, execution = (tmp_path / name for name in ("archive", "evidence.db", "execution.db"))
    with Archive(archive, initialize="synthetic"):
        pass
    Store(evidence).close()
    monkeypatch.setenv("ORCH_CODEX_BIN", str(binary))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", str(binary))
    command = [
        "--db", str(execution), "run", "--workspace", "shared", "--topology", "fanout",
        "--router", "rules", "--backend", "codex", "--codex-execution", "hardened", "--codex-auth", "subscription",
        "--provider-policy", str(path), "--approve-provider-policy", approval.approval, *validation_flags,
        "--agent", A.spec, "--planner", A.spec, "--allow-codex-request", A.spec, "--agents", "1",
        "--max-tasks", "1", "--max-attempts", "1", "--max-cost", "1", "--no-tui",
        "--registry", str(trusted_registry), "-C", str(workspace),
        "--evidence-db", str(evidence), "--evidence-archive", str(archive), "fixture plan request",
    ]
    instrument_validator(validation_mode, request, monkeypatch, tmp_path)
    before = workspace_manifest(workspace)
    assert await asyncio.to_thread(cli.main, command) == 0, capsys.readouterr()
    assert (workspace / "candidate.py").read_text() == "value = 2\n"
    after = workspace_manifest(workspace)
    assert {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)} == {"candidate.py"}
    with closing(Store(execution, read_only=True)) as store:
        assert store.run(1)["status"] == "done"
        attempts = store.attempts(1)
        assert [row["role"] for row in attempts] == ["planner", "worker", "reviewer"]
        for row in attempts:
            facts = json.loads(row["result_json"])["_execution_facts"]
            if row["role"] == "planner" or validation_mode == "off":
                assert "public_validation" not in facts
                continue
            report = facts["public_validation"]
            assert report["role"] == row["role"] and report["attempt_id"] == row["id"]
            assert report["root_session_id"] == row["session_id"]
            assert report["runtime"]["bundle_sha256"] == selected.sha256
            assert report["runtime"]["bash_sha256"] == public_validation._bash_digest()
            assert report["workspace"] == str(workspace)
            assert report["workspace_identity"] == list(codex_hardened.workspace_identity(workspace))
            if validation_mode == "claim":
                assert report["state"] == "missing" and not report["commands"]
                assert report["diagnostics"] == ["no_relevant_command_event_observed"]
            else:
                item, = report["commands"]
                assert report["state"] == "observed" and item["process_started"] is True
                assert report["diagnostics"] == ["matched_command_pair"]
                assert item["exit_code"] == {"pass": 0, "fail": 1, "exit137": 137, "signal": 137}[validation_mode]
                if validation_mode in ("pass", "fail"):
                    assert item["output_present"] is True
                assert item["termination"] == ("signal" if validation_mode == "signal" else "exit"), report
                assert item["artifact_sha256"] == sha256(b"value = 2\n").hexdigest()
                assert facts["process"]["termination"] == "exit"
                assert routing_usage._attempt(row)["launcher_termination"] == "exit"
    with closing(Store(evidence, read_only=True)) as store:
        (record, labels), = validated_records(store.conn)
        assert record["provenance"] == "synthetic" and labels == []
    expected_artifact = b"value = 3\n" if validation_mode == "fail" else b"value = 2\n"
    checker = ("from pathlib import Path\n"
               f"assert Path('candidate.py').read_bytes() == {expected_artifact!r}\n"
               "print('verified')\n").encode()
    artifact = (workspace / "candidate.py").read_bytes()
    with OfflineIsolation.create(checker) as evaluator:
        (evaluator.workspace / "candidate.py").write_bytes(artifact)
        with evaluator.command(("/usr/bin/python3", "-BI", "/fixture.py"), evaluator.workspace,
                               read_only=True) as (argv, fds):
            result = await asyncio.to_thread(subprocess.run, argv, env={}, pass_fds=fds,
                                             capture_output=True, timeout=5, check=False)
    if validation_mode == "fail":
        assert result.returncode == 1 and b"AssertionError" in result.stderr
        verdict = "functional_failure"
    else:
        assert result.returncode == 0 and result.stdout == b"verified\n"
        verdict = "functional_pass"
    now = time.time()
    with Archive(archive) as destination:
        label = evidence_collection.attach(destination, record["id"], verdict, sha256(artifact).hexdigest(),
                                           sha256(checker).hexdigest(), sha256(result.stdout).hexdigest(),
                                           now, now, integrity_confirmed=verdict == "functional_pass")
        assert ingest(destination, record["id"], evidence)["status"] == "imported"
    with closing(Store(evidence, read_only=True)) as store:
        assert list(validated_records(store.conn)) == [(record, [label])]
    assert saved_login.read_text() == "synthetic hardened login"
    assert dials and set(dials) == {"1.1.1.1"}

    if validation_mode != "off":
        binding = public_validation.Runtime.binding
        with monkeypatch.context() as patch:
            def previous_binding(runtime):
                result = binding(runtime)
                result.pop("bash_sha256")
                return result

            patch.setattr(public_validation.Runtime, "binding", previous_binding)
            assert attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())["status"] == (
                "attestation_invocation_changed")

        previous = replace(cfg, public_validation=None)
        not_enabled = codex_rules.Invocation.resolve(previous, capability, "subscription")
        assert attestations.shared_compatibility(previous, snapshot, A, not_enabled, time.time())["status"] == (
            "attestation_invocation_changed")
        alternate = selected.path.with_name("different-reviewed.zip")
        alternate.write_bytes(selected.path.read_bytes() + b"alternate archive comment")
        alternate.chmod(0o600)
        other_cfg = replace(cfg, public_validation=replace(
            selected, path=alternate, sha256=sha256(alternate.read_bytes()).hexdigest()))
        other = codex_rules.Invocation.resolve(other_cfg, capability, "subscription")
        assert attestations.shared_compatibility(other_cfg, snapshot, A, other, time.time())["status"] == (
            "attestation_invocation_changed")
        return

    document["destinations"][0]["address"] = "1.0.0.1"
    replacement = write_policy(path, document)
    with pytest.raises(RoutingUnavailable, match="provider_policy_mismatch"):
        invocation.require_current(cfg)
    with pytest.raises(RoutingUnavailable, match="provider_policy_mismatch"):
        codex_rules.Invocation.resolve(cfg, capability, "subscription")
    changed_cfg = replace(cfg, provider_policy=replacement)
    changed = codex_rules.Invocation.resolve(changed_cfg, capability, "subscription")
    assert attestations.shared_compatibility(changed_cfg, snapshot, A, changed, time.time())["status"] == (
        "attestation_invocation_changed")
    flags = ["--auth", "subscription", "--codex-execution", "hardened", "--provider-policy", str(path),
             "--approve-provider-policy", replacement.approval, "--registry", str(trusted_registry),
             "-C", str(workspace), "--agent", A.spec]
    capabilities = ["routing", "capabilities", *flags, "--json"]
    capsys.readouterr()
    assert await asyncio.to_thread(cli.main, capabilities) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["account_binding"] == "account_binding_available"
    assert report["provider_policy_sha256"] == replacement.approval
    assert report["profiles"][0]["status"] == "attestation_invocation_changed"
    assert await asyncio.to_thread(cli.main, ["routing", "verify", *flags, "--scope", "shared-edit",
                                              "--qualify-runtime", reviewed_runtime.identifier,
                                              "--estimate-usd", str(hardened_quote), "--confirm-model-call"]) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "hardened_shared_edit"
    assert attestations.shared_compatibility(changed_cfg, snapshot, A, changed, time.time())["status"] == (
        "attestation_request_verified")
    assert set(dials) == {"1.1.1.1", "1.0.0.1"}

    document["destinations"].append({**document["destinations"][0], "authority": "us.chatgpt.com"})
    document["destinations"].pop(0)
    # The fixture origin is the default authority. Exercise the account binding
    # independently of fixture traffic by returning a validated no-refresh reply.
    regional = write_policy(path, document)
    with monkeypatch.context() as patch:
        def local_account(*args, **kwargs):
            assert args[2][-1]["params"] == {"refreshToken": False}
            return {"account": {"type": "chatgpt"}, "userId": "fixture-user", "workspaceRouting": {
                "chatgptAccountId": "fixture-account", "backendOrigin": "https://chatgpt.com",
                "accountRoutingOverride": "NO_CONSTRAINT"}}

        patch.setattr(codex_capability, "rpc_account", local_account)
        with pytest.raises(RoutingUnavailable, match="provider_account_context_mismatch"):
            codex_rules.Invocation.resolve(replace(cfg, provider_policy=regional), capability, "subscription")


def test_closed_parent_mounts_the_validated_ca_snapshot(tmp_path, monkeypatch):
    binary_dir, helpers, workspace, runtime = (
        tmp_path / name for name in ("bin", "codex-resources", "workspace", "runtime"))
    for directory in (binary_dir, helpers, workspace, runtime):
        directory.mkdir(mode=0o700)
    executable, helper, login = binary_dir / "codex", helpers / "bwrap", tmp_path / "login"
    for path in (executable, helper):
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
    host = fixture_code_mode_host(executable, monkeypatch)
    login.touch(mode=0o600)
    ca = tmp_path / "ca"
    ca.write_bytes(b"approved CA")
    monkeypatch.setattr(codex_hardened, "_ca_contents", ca.read_bytes)
    approved_host = host.read_bytes()

    @contextmanager
    def replace_ca(root, policy):
        ca.write_bytes(b"replacement CA")
        replacement = host.with_suffix(".replacement")
        replacement.write_text("#!/bin/sh\nexit 1\n")
        replacement.chmod(0o700)
        replacement.replace(host)
        yield root / "p.sock"

    monkeypatch.setattr(provider_transport, "broker", replace_ca)
    policy = provider_transport.Policy((("fixture.invalid", "1.1.1.1"),))
    parent = codex_hardened.ClosedParent.inspect(executable, transport=policy)
    account = codex_account.Account("subscription", "fixture", source=login, stamp=_executable_identity(login.stat()))
    with parent.command([str(executable)], workspace, runtime, account, read_only=True) as (argv, fds):
        index = argv.index(str(host))
        assert argv[index - 4:index - 1] == ["--perms", "0555", "--ro-bind-data"]
        host_fd = int(argv[index - 1])
        assert host_fd in fds
        assert os.pread(host_fd, 1024, 0) == approved_host != host.read_bytes()
        with pytest.raises(PermissionError):
            os.pwrite(host_fd, b"x", 0)
        for size in (0, len(approved_host) + 1):
            with pytest.raises(PermissionError):
                os.ftruncate(host_fd, size)
        assert parent.binding()["code_mode_host"] == codex_hardened.CODE_MODE_HOST_SHA256
        index = argv.index(str(codex_hardened.CA_BUNDLE))
        descriptor = int(argv[index - 1])
        assert descriptor in fds and argv[index - 2] == "--ro-bind-data"
        assert os.pread(descriptor, 64, 0) == b"approved CA"
        assert ca.read_bytes() == b"replacement CA"
    with pytest.raises(RoutingUnavailable, match="codex_hardened_executable_changed"):
        with parent.command([str(executable)], workspace, runtime, account, read_only=True):
            pytest.fail("replaced code-mode host was admitted")


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_cancel_reaps_parent_and_transport(tmp_path, monkeypatch, public_test_bundle, stop):  # noqa: F811
    bin_dir, resources, workspace, runtime = (
        tmp_path / name for name in ("bin", "codex-resources", "workspace", "runtime"))
    for directory in (bin_dir, resources, workspace, runtime):
        directory.mkdir(mode=0o700)
    (runtime / "codex").mkdir()
    exe, helper, login = bin_dir / "codex", resources / "bwrap", tmp_path / "simulated-login"
    exe.write_text("""#!/usr/bin/python3
import os, socket, time
from urllib.parse import urlsplit
port = urlsplit(os.environ["HTTPS_PROXY"]).port
with socket.create_connection(("127.0.0.1", port), timeout=3) as connection:
    connection.sendall(b"CONNECT")
    print('{"type":"assistant","message":{}}', flush=True)
    time.sleep(30)
""")
    helper.write_text("#!/bin/sh\nexit 1\n")
    login.write_text("simulated")
    for path in (exe, helper):
        path.chmod(0o700)
    login.chmod(0o600)
    fixture_code_mode_host(exe, monkeypatch)
    policy = provider_transport.Policy((("fixture.invalid", "1.1.1.1"),))
    parent = codex_hardened.ClosedParent.inspect(exe, transport=policy)
    account = codex_account.Account("subscription", "fixture", source=login, stamp=_executable_identity(login.stat()))
    monkeypatch.setattr(provider_transport, "_dial", no_network)
    (workspace / "test_public.py").touch()
    validation = public_validation.Runtime.inspect(public_test_bundle, workspace)
    parent = replace(parent, validation=validation)
    snapshots = []

    class FixtureBackend(ClaudeBackend):
        bounded_cleanup = True

        def command(self, prompt, profile, read_only=False):
            return [str(exe)]

        @contextmanager
        def launcher(self, command, cwd, *, read_only):
            with parent.command(command, cwd, runtime, account, read_only=read_only, validation=True) as (argv, fds):
                index = argv.index(str(public_validation.RUNTIME))
                snapshots.append(Path(argv[index - 1]))
                assert snapshots[-1].is_dir()
                yield argv, fds

    started = asyncio.Event()
    task = asyncio.create_task(run_agent(
        FixtureBackend(Config()), AgentProfile("claude", "fixture", "high"), "synthetic", workspace,
        20 if stop == "cancel" else 2, 10, on_event=lambda _: started.set(),
    ))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert (runtime / "p.sock").is_socket()
        if stop == "timeout":
            assert (await asyncio.wait_for(task, 5)).status == "timeout"
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
    assert not (runtime / "p.sock").exists()
    assert snapshots and all(not path.exists() for path in snapshots)
