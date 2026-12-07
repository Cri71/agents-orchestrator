"""Exercise the committed closed parent via existing Codex receipt and Rules paths."""

import asyncio
import subprocess
import time
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from test_codex_rules import A, codex_setup, enroll, rules, saved_login  # noqa: F401

from orch import (
    attestations,
    cli,
    codex_account,
    codex_capability,
    codex_hardened,
    codex_rules,
    evidence_collection,
    provider_transport,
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


def test_hardened_runtime_gate_precedes_account_access():
    contract = codex_capability.CONTRACTS["0.174.0"]
    capability = codex_capability.Capability(installed=True, contract=contract, path=Path("/reviewed/codex"),
                                             binary_sha256=contract.binary_sha256)
    with pytest.raises(RoutingUnavailable, match="codex_hardened_transport_unqualified"):
        codex_hardened.qualify(capability)
    with pytest.raises(RoutingUnavailable, match="codex_hardened_runtime_unsupported"):
        codex_hardened.qualify(replace(capability, contract=None))


def test_hardened_runtime_rechecks_digest_and_policy_deadline(monkeypatch):
    contract = codex_capability.CONTRACTS["0.174.0"]
    capability = codex_capability.Capability(installed=True, contract=contract, path=Path("/reviewed/codex"),
                                             binary_sha256=contract.binary_sha256)
    expired = provider_transport.Policy((("fixture.invalid", "1.1.1.1"),), expires_at=time.time() - 1)
    monkeypatch.setitem(codex_hardened.REVIEWED_TRANSPORT, contract.identifier, expired)
    with pytest.raises(RoutingUnavailable, match="codex_hardened_transport_policy_expired_or_undated"):
        codex_hardened.qualify(capability)
    fresh = replace(expired, expires_at=time.time() + 60)
    monkeypatch.setitem(codex_hardened.REVIEWED_TRANSPORT, contract.identifier, fresh)

    class ReplacedExecutable:
        executable_identity = ((), "changed")

    monkeypatch.setattr(codex_hardened.ClosedParent, "inspect", lambda *args, **kwargs: ReplacedExecutable())
    with pytest.raises(RoutingUnavailable, match="codex_hardened_executable_changed"):
        codex_hardened.qualify(capability)


def no_network(address):
    raise AssertionError(f"unexpected externally dialled fixture address {address}")


async def test_closed_parent_rules_with_scoped_receipt(rules, saved_login, tmp_path, monkeypatch, capsys):  # noqa: F811
    cfg, snapshot, binary = rules
    workspace = cfg.cwd
    workspace.chmod(0o700)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
           "GIT_AUTHOR_EMAIL": "fixture@invalid", "GIT_COMMITTER_EMAIL": "fixture@invalid"}
    (workspace / "candidate.py").write_text("value = 1\n")
    for cmd in (("init", "-q"), ("add", "candidate.py"), ("commit", "-qm", "fixture baseline")):
        await asyncio.to_thread(subprocess.run, ["/usr/bin/git", *cmd], env=env, cwd=workspace, check=True)

    cfg = replace(cfg, codex_auth="subscription", codex_request_profiles=(A,), profiles=[A], agents=1,
                  codex_execution="hardened")
    ordinary_cfg = replace(cfg, codex_execution=None)
    ordinary_receipt, = await enroll(ordinary_cfg, snapshot, A)
    saved_login.write_text("synthetic hardened login")
    helper = binary.parents[1] / "codex-resources/bwrap"
    helper.parent.mkdir(exist_ok=True)
    helper.write_text("#!/bin/sh\nexit 1\n")
    helper.chmod(0o700)
    policy = provider_transport.Policy((("fixture.invalid", "1.1.1.1"),))
    parent = codex_hardened.ClosedParent.inspect(binary, transport=policy)
    monkeypatch.setattr(provider_transport, "_dial", no_network)
    monkeypatch.setattr(codex_hardened, "qualify", lambda cap: parent)

    def no_fallback(*args):
        pytest.fail("hardened invocation selected the ordinary launcher")

    monkeypatch.setattr(codex_account.Account, "launch", no_fallback)
    capability = codex_capability.inspect(cfg)
    invocation = codex_rules.Invocation.resolve(cfg, capability, "subscription")
    assert attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())["status"] == "attestation_missing"
    receipt, = await enroll(cfg, snapshot, A)
    assert receipt["scope"] == "hardened_shared_edit"
    assert receipt["attestation"] != ordinary_receipt["attestation"]
    assert attestations.shared_compatibility(cfg, snapshot, A, invocation, time.time())["status"] == "attestation_request_verified"
    for changed in (replace(parent, mounts=(*parent.mounts, "/changed-fixture-policy")),
                    replace(parent, transport=provider_transport.Policy((("fixture.invalid", "1.0.0.1"),))),
                    replace(parent, ca_sha256="changed-fixture-ca")):
        mismatch = attestations.shared_compatibility(cfg, snapshot, A, replace(invocation, parent=changed), time.time())
        assert mismatch["status"] == "attestation_invocation_changed"
        assert mismatch["context_changes"] == ["hardened_policy"]

    filesystem = codex_rules._filesystem

    def changed_reader(*args, read_only=False):
        result = filesystem(*args, read_only=read_only)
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
        "--agent", A.spec, "--planner", A.spec, "--allow-codex-request", A.spec, "--agents", "1",
        "--max-tasks", "1", "--max-attempts", "1", "--max-cost", "1", "--no-tui",
        "--registry", str(trusted_registry), "-C", str(workspace),
        "--evidence-db", str(evidence), "--evidence-archive", str(archive), "fixture plan request",
    ]
    before = workspace_manifest(workspace)
    assert await asyncio.to_thread(cli.main, command) == 0, capsys.readouterr()
    assert (workspace / "candidate.py").read_text() == "value = 2\n"
    after = workspace_manifest(workspace)
    assert {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)} == {"candidate.py"}
    with closing(Store(execution, read_only=True)) as store:
        assert store.run(1)["status"] == "done"
        attempts = store.attempts(1)
        assert [row["role"] for row in attempts] == ["planner", "worker", "reviewer"]
    with closing(Store(evidence, read_only=True)) as store:
        (record, labels), = validated_records(store.conn)
        assert record["provenance"] == "synthetic" and labels == []
    checker = (b"from pathlib import Path\n"
               b"assert Path('candidate.py').read_bytes() == b'value = 2\\n'\n"
               b"print('verified')\n")
    artifact = (workspace / "candidate.py").read_bytes()
    with OfflineIsolation.create(checker) as evaluator:
        (evaluator.workspace / "candidate.py").write_bytes(artifact)
        with evaluator.command(("/usr/bin/python3", "-BI", "/fixture.py"), evaluator.workspace,
                               read_only=True) as (argv, fds):
            result = await asyncio.to_thread(subprocess.run, argv, env={}, pass_fds=fds,
                                             capture_output=True, check=True, timeout=5)
    assert result.stdout == b"verified\n"
    now = time.time()
    with Archive(archive) as destination:
        label = evidence_collection.attach(destination, record["id"], "functional_pass", sha256(artifact).hexdigest(),
                                           sha256(checker).hexdigest(), sha256(result.stdout).hexdigest(),
                                           now, now, integrity_confirmed=True)
        assert ingest(destination, record["id"], evidence)["status"] == "imported"
    with closing(Store(evidence, read_only=True)) as store:
        assert list(validated_records(store.conn)) == [(record, [label])]
    assert saved_login.read_text() == "synthetic hardened login"


async def test_cancel_reaps_parent_and_transport(tmp_path, monkeypatch):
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
    policy = provider_transport.Policy((("fixture.invalid", "1.1.1.1"),))
    parent = codex_hardened.ClosedParent.inspect(exe, transport=policy)
    account = codex_account.Account("subscription", "fixture", source=login, stamp=_executable_identity(login.stat()))
    monkeypatch.setattr(provider_transport, "_dial", no_network)

    class FixtureBackend(ClaudeBackend):
        bounded_cleanup = True

        def command(self, prompt, profile, read_only=False):
            return [str(exe)]

        def launcher(self, command, cwd, *, read_only):
            return parent.command(command, cwd, runtime, account, read_only=read_only)

    started = asyncio.Event()
    task = asyncio.create_task(run_agent(
        FixtureBackend(Config()), AgentProfile("claude", "fixture", "high"), "synthetic", workspace,
        20, 10, on_event=lambda _: started.set(),
    ))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert (runtime / "p.sock").is_socket()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    assert not (runtime / "p.sock").exists()
