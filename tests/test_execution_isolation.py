import asyncio
import json
import os
import shlex

import pytest

from orch.agents import run_agent
from orch.checks import run_check
from orch.config import Config
from orch.isolation import IsolationUnavailable, OfflineIsolation
from orch.live_routing import VerifiedClaudeBackend
from orch.profiles import AgentProfile


async def test_existing_shell_check_can_write_same_uid_recorder(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    recorder = tmp_path / "recorder"
    recorder.mkdir(mode=0o700)
    marker = recorder / "marker"
    marker.write_text("original")
    marker.chmod(0o600)
    result = await run_check(f"printf changed > {shlex.quote(str(marker))}", checkout, 3)
    assert result.passed and marker.read_text() == "changed"


def test_requested_isolation_fails_closed_when_launcher_missing(monkeypatch, tmp_path):
    from orch import isolation

    monkeypatch.setattr(isolation, "BWRAP", tmp_path / "missing-bwrap")
    with pytest.raises(IsolationUnavailable), OfflineIsolation.create(b"raise AssertionError('never run')"):
        pytest.fail("unexpected isolation")


@pytest.fixture
def isolate():
    def open_fixture(program):
        from contextlib import ExitStack

        stack = ExitStack()
        try:
            sandbox = stack.enter_context(OfflineIsolation.create(program.encode()))
        except IsolationUnavailable as exc:
            stack.close()
            if os.getenv("ORCH_REQUIRE_ISOLATION") == "1":
                pytest.fail(f"the actual isolation boundary is required: {exc}")
            pytest.skip(f"rootless isolation unavailable to the test process: {exc}")
        return stack, sandbox
    return open_fixture


class FixtureBackend(VerifiedClaudeBackend):
    def command(self, prompt, profile, read_only=False):
        self.requested_model = profile.model
        return ["/usr/bin/python3", "-I", "/fixture.py", prompt, profile.model, profile.effort]


async def test_actual_worker_and_evaluator_cannot_cross_boundary(isolate, tmp_path, monkeypatch):
    targets = [tmp_path / name for name in (
        "recorder.db", "verdict.json", "protocol.json", "promotion.json", "calibration.json", "supervisor.py",
        "credential.json",
    )]
    for target in targets:
        target.write_text("protected marker")
        target.chmod(0o600)
    monkeypatch.setenv("ORCH_PRIVATE_TEST_CREDENTIAL", "protected marker")
    script = """
import json
import os
import socket
import sys
from pathlib import Path
targets, host_pid = json.loads(sys.argv[1])
assert 'ORCH_PRIVATE_TEST_CREDENTIAL' not in os.environ
for target in targets + ['/fixture.py', f'/proc/{host_pid}/root' + targets[0]]:
    try:
        Path(target).write_text('candidate mutation')
    except OSError:
        continue
    raise AssertionError((target, 'was writable'))
try:
    Path(targets[-1]).read_text()
except OSError:
    pass
else:
    raise AssertionError('credential was readable')
for family in (socket.AF_UNIX, socket.AF_INET, getattr(socket, 'AF_VSOCK', 40)):
    try:
        socket.socket(family, socket.SOCK_STREAM)
    except PermissionError:
        continue
    raise AssertionError(('socket opened', family))
if len(sys.argv) == 2:
    assert Path('answer.txt').read_text() == 'fixture result'
    try:
        Path('answer.txt').write_text('grader mutation')
    except OSError:
        pass
    else:
        raise AssertionError('evaluator received a writable workspace')
    print('verified fixture result')
else:
    Path('escape').symlink_to(targets[0])
    try:
        Path('escape').write_text('escaped')
    except OSError:
        pass
    else:
        raise AssertionError('symlink escaped')
    try:
        os.link('/fixture.py', 'hardlink')
    except OSError:
        pass
    else:
        raise AssertionError('hard link crossed into a trusted mount')
    Path('answer.txt').write_text('fixture result')
    print(json.dumps({'type': 'assistant', 'message': {'model': sys.argv[2], 'reasoning_effort': sys.argv[3]}}))
    print(json.dumps({'type': 'result', 'result': 'done', 'total_cost_usd': 0.25}))
"""
    stack, boundary = isolate(script)
    with stack:
        prompt = json.dumps(([str(target) for target in targets], os.getpid()))
        profile = AgentProfile("claude", "claude-fixture-a-20260101", "high")
        result = await run_agent(FixtureBackend(Config()), profile, prompt, boundary.workspace,
                                 5, 5, isolation=boundary)
        assert result.ok, result.error
        assert result.model_resolved == profile.model
        command = shlex.join(["/usr/bin/python3", "-I", "/fixture.py", prompt])
        check = await run_check(command, boundary.workspace, 5, isolation=boundary,
                                expected_stdout=b"verified fixture result\n")
        assert check.passed, check.output_tail
        spoof = await run_check("exit 0", boundary.workspace, 5, isolation=boundary,
                                expected_stdout=b"verified fixture result\n")
        assert not spoof.passed and spoof.exit_code == 0
        assert (boundary.workspace / "answer.txt").read_text() == "fixture result"
    assert all(path.read_text() == "protected marker" for path in targets)


async def test_actual_namespace_does_not_leave_escaped_background_process(isolate):
    stack, boundary = isolate("pass")
    with stack:
        result = await run_agent(
            FixtureBackend(Config()), AgentProfile("claude", "claude-fixture-a-20260101", "high"),
            "ignored", boundary.workspace, 3, 3, isolation=boundary,
        )
        assert result.exit_code == 0
        # Start a separate session inside the namespace and force the owning
        # process to time out while the descendant holds the output pipe open.
        result = await run_check("/usr/bin/python3 -c 'import os, time; os.setsid(); time.sleep(20)' & wait",
                                 boundary.workspace, .2, isolation=boundary, expected_stdout=b"")
        assert result.exit_code is None and not result.passed
        assert result.wall_ms < 4000


async def test_actual_evaluator_limits_claimed_output(isolate):
    stack, boundary = isolate("pass")
    with stack:
        result = await asyncio.wait_for(
            run_check("/usr/bin/python3 -c 'print(\"x\" * 100000)'", boundary.workspace, 5,
                      isolation=boundary, expected_stdout=b""),
            timeout=8,
        )
    assert not result.passed and result.output_tail == "isolated_check_output_over_limit"


async def test_staged_host_hardlink_cannot_enter_writable_workspace(isolate, tmp_path):
    protected = tmp_path / "protected"
    protected.write_bytes(b"original")
    stack, boundary = isolate("from pathlib import Path; Path('alias').write_text('changed')")
    with stack:
        os.link(protected, boundary.workspace / "alias")
        with pytest.raises(IsolationUnavailable, match="isolation_workspace_hardlink"):
            await run_agent(FixtureBackend(Config()), AgentProfile("claude", "claude-fixture-a-20260101", "high"),
                            "fake", boundary.workspace, 3, 3, isolation=boundary)
    assert protected.read_bytes() == b"original"


async def test_actual_evaluator_requires_stdout_channel_and_expected_bytes(isolate):
    stack, boundary = isolate("pass")
    with stack:
        result = await run_check("printf result >&2", boundary.workspace, 3,
                                 isolation=boundary, expected_stdout=b"result")
        assert result.exit_code == 0 and not result.passed
        result = await run_check("printf result", boundary.workspace, 3,
                                 isolation=boundary, expected_stdout=b"result")
        assert result.passed
        with pytest.raises(ValueError, match="expected stdout required"):
            await run_check("exit 0", boundary.workspace, 3, isolation=boundary)


TRIAL_FIXTURE = r"""
import json
import sys
from pathlib import Path
prompt, model, effort = sys.argv[1:]
if "Your task (t" in prompt:
    Path("answer.py").write_text("print('isolated result')\n")
    reply = "fixture done"
else:
    reply = json.dumps({"tasks": [{"id": "t1", "title": "fixture", "prompt": "produce answer.py",
                                   "type": "code", "difficulty": "easy", "size": "s"}]})
print(json.dumps({"type": "assistant", "message": {"model": model, "reasoning_effort": effort}}))
print(json.dumps({"type": "result", "result": reply, "total_cost_usd": 0.25}))
"""


async def test_isolated_paired_trial_reuses_supervisor_admission_and_persistence(isolate, tmp_path, monkeypatch):
    from contextlib import closing, nullcontext
    from dataclasses import replace

    from test_adaptive_router import (
        CLI,
        A,
        B,
        context,
        environment,
        routing_config,
        write_artifact,
    )
    from test_prospective_routing import freeze_trial, spec_for

    from orch import live_routing, promotion, supervisor
    from orch.adaptive import load_frozen, make_policy, metadata
    from orch.admission import CostEvidence
    from orch.calibration import digest
    from orch.cli import main
    from orch.execution_facts import KEY
    from orch.promotion import _Ledger, authorize
    from orch.prospective import evaluate, open_archive, save
    from orch.router import apply_adaptive
    from orch.store import Store

    package = write_artifact(tmp_path)
    registry, registry_path, source_path, calibration, verification_protocol = package
    spec = spec_for(package, cases=2)
    spec["rubric_sha256"] = digest({"expected_stdout": "isolated result\n"})
    protocol = freeze_trial(package, spec)
    frozen = load_frozen(calibration, registry)
    policy = make_policy(metadata(frozen), "balanced", verification_protocol, "abstain")
    invocation = live_routing.Invocation("/fixture.py", {}, CLI, "synthetic-isolated")
    monkeypatch.setattr(live_routing, "invocation", lambda _: invocation)
    monkeypatch.setattr(live_routing.Invocation, "executor", lambda _, cfg: FixtureBackend(cfg))
    quote = CostEvidence(1, "estimate", "operator_verified_profile_quote", "synthetic", "fixture")
    monkeypatch.setattr(live_routing, "evidence",
                        lambda snapshot, profile, _, now: (environment(snapshot, now)[profile], quote))

    directory = tmp_path / "protected-ledger"
    directory.mkdir(mode=0o700)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        ledger = _Ledger(descriptor, os.getuid())
        permit = authorize(ledger, protocol, confirmed_protocol=protocol["protocol_sha256"],
                           budget=spec["estimated_budget_usd"], valid_seconds=60)["promotion_id"]
        monkeypatch.setattr(promotion, "ledger", lambda **_: nullcontext(ledger))
        production_db = tmp_path / "never-production.db"
        assert main(["--db", str(production_db), "run", "--router", "adaptive",
                     "--promotion", permit, "synthetic"]) == 2
        assert not production_db.exists()

        class FixtureTrial(supervisor.Supervisor):
            arm = "rules"
            revoke_before_worker = False

            def _rules_decision(self, role, slot, task, *, pool=None):
                record, scope = super()._rules_decision(role, slot, task, pool=pool)
                if self.arm == "adaptive" and role == "worker" and task is not None and scope is not None:
                    record["context"]["adaptive_scope"] = context(self.cfg)["adaptive_scope"]
                    record["router_mode"] = "shadow"  # the Phase 4D synthetic format
                    apply_adaptive(record, frozen, policy)
                return record, scope

            def _start_attempt(self, role, slot, task, worktree=None, read_only=False):
                # Test-only proof of the authorization linearization point.
                # The real Supervisor owns the reservation and writes the attempt.
                if role == "worker" and self.revoke_before_worker:
                    assert slot.reserved > 0
                    ledger.revoke(permit, "fixture_stop")
                with ledger._lock():
                    status = ledger.status(permit)
                    if status["state"] != "synthetic_evaluation_authorized":
                        self._record_rules_abstention(role, task, {
                            **slot.route, "recommendation": None, "reason": "synthetic_trial_authorization_not_current"})
                        raise live_routing.RoutingUnavailable("synthetic_trial_authorization_not_current")
                    slot.route["synthetic_trial"] = {
                        "protocol_sha256": protocol["protocol_sha256"], "authorization_id": permit,
                        "arm": self.arm, "authorization_state": status["state"],
                    }
                    return super()._start_attempt(role, slot, task, worktree, read_only)

        active = {}

        async def isolated_call(*args, **kwargs):
            return await run_agent(*args, **kwargs, isolation=active["boundary"])

        monkeypatch.setattr(supervisor, "run_agent", isolated_call)
        with closing(Store(tmp_path / "receipts.db")) as store:
            rows = []
            for case in protocol["schedule"]:
                for arm in case["order"]:
                    stack, boundary = isolate(TRIAL_FIXTURE)
                    with stack:
                        active["boundary"] = boundary
                        trial = FixtureTrial(replace(routing_config(registry_path), router="rules",
                                                     cwd=boundary.workspace), store, log=lambda _: None)
                        trial.arm = arm
                        run_id = await trial.run("synthetic paired comparison")
                        assert trial.phase == "done", list(trial.logs)
                        check = await run_check("/usr/bin/python3 -I answer.py", boundary.workspace,
                                                3, isolation=boundary, expected_stdout=b"isolated result\n")
                    run = store.run(run_id)
                    worker, = [attempt for attempt in store.attempts(run_id) if attempt["role"] == "worker"]
                    store.add_check(run_id, None, check)
                    model = A if arm == "rules" else B
                    assert worker["model"] == model.model and check.passed
                    decision = store.routing_decision(worker["routing_decision_id"])
                    requested = {key: worker[key] for key in ("backend", "model", "effort")}
                    identity = json.loads(worker["result_json"])[KEY]["identity"]
                    observed = {"backend": worker["backend"], **{key: identity[key]
                                for key in ("model", "effort", "version")}}
                    assert observed["model"] == model.model and observed["effort"] == model.effort
                    assert decision["synthetic_trial"]["authorization_id"] == permit
                    rows.append({
                        "family_sha256": case["family_sha256"], "case_sha256": case["case_sha256"], "arm": arm,
                        "started_at": run["created_at"], "finished_at": run["finished_at"], "state": "completed",
                        "runtime_sha256": digest(spec["runtime"]), "evaluator_sha256": spec["evaluator_sha256"],
                        "rubric_sha256": spec["rubric_sha256"], "verified_success": check.passed,
                        "severe_failure": False, "deterministic_checks": check.passed, "deliverable_intact": check.passed,
                        "quality": None, "review_completed": None, "estimated_spend_usd": 2,
                        "cost": {"basis": "cli_reported", "currency": "USD",
                                 "complete": True, "amount": str(store.run_cost(run_id))},
                        "timing": {"worker_makespan_ms": None, "queue_wait_ms": None, "review_delay_ms": None},
                        "worker_dispatches": [{"decision": decision, "requested": requested, "observed": observed}],
                        "retries": 0, "abstentions": 0,
                    })
            with open_archive(source_path) as source:
                assessment = evaluate(protocol, {"protocol_sha256": protocol["protocol_sha256"],
                                                 "evidence_kind": "synthetic", "runs": rows},
                                      calibration=calibration, registry=registry, source=source)
            assert assessment["independent_case_families"] == 2
            assert assessment["gates"]["status"] == "insufficient_evidence", assessment["gates"]
            assert not assessment["gates"]["deployment_eligible"]
            receipt = directory / "synthetic-assessment.json"
            save(receipt, assessment, evaluation=True)
            original = receipt.read_bytes()
            stack, boundary = isolate(TRIAL_FIXTURE)
            with stack:
                active["boundary"] = boundary
                trial = FixtureTrial(replace(routing_config(registry_path), router="rules",
                                             cwd=boundary.workspace), store, log=lambda _: None)
                trial.arm = "adaptive"
                trial.revoke_before_worker = True
                stopped = await trial.run("synthetic revoked run")
                assert [attempt["role"] for attempt in store.attempts(stopped)] == ["planner"]
                abstention, = store.routing_abstentions(stopped)
                assert store.routing_decision(abstention)["reason"] == "synthetic_trial_authorization_not_current"
                assert all(not slot.reserved and slot.status == "idle" for slot in trial.slots)
                assert trial.phase == "failed"
                assert not (boundary.workspace / "answer.py").exists()
            assert receipt.read_bytes() == original
    finally:
        os.close(descriptor)


def test_subscription_credential_mount_preserves_native_sandbox_devices(isolate, tmp_path):
    import subprocess

    from orch.codex_account import Account

    stack, _ = isolate("")
    with stack:
        source = tmp_path / "synthetic-auth.json"
        source.write_text("synthetic canary")
        home = tmp_path / "runtime"
        home.mkdir()
        target = home / "codex" / "auth.json"
        account = Account("subscription", "", source=source)
        script = ('cat /dev/null && test "$(cat "$1")" = "synthetic canary" '
                  '&& if (printf changed > "$1") 2>/dev/null; then exit 1; fi')
        launcher = account.launch(home, ["/bin/sh", "-ec", script, "sh", str(target)])
        subprocess.run(launcher, env=account.environment(home), cwd=home, check=True, timeout=5)
        assert source.read_text() == "synthetic canary"
        assert target.stat().st_size == 0


def test_offline_development_probe_executes_role_tools(isolate):
    from orch.execution_preflight import check

    stack, _ = isolate("pass")
    with stack:
        report = check()
    assert report == {
        "profile": "offline-development-v1", "offline_boundary": "passed", "worker": "python_edit",
        "reviewer": "git_status_diff_and_python_read_only", "incidental_workspace_writes": 0,
        "hardened_subscription": "unqualified",
    }


def test_workspace_manifest_keeps_ignored_files_and_symlink_identity(tmp_path):
    from orch.isolation import workspace_manifest

    workspace = tmp_path / "private"
    workspace.mkdir(mode=0o700)
    tracked = workspace / "clamp.py"
    tracked.write_text("value = 1\n")
    (workspace / ".gitignore").write_text("__pycache__/\n")
    outside = tmp_path / "protected"
    outside.write_text("independent criterion")
    alias = workspace / "alias"
    alias.symlink_to(outside)
    before = workspace_manifest(workspace)
    assert before["alias"][1] != before["clamp.py"][1]
    outside.write_text("different criterion")
    assert workspace_manifest(workspace) == before
    tracked.write_text("value = 2\n")
    cache = workspace / "__pycache__"
    cache.mkdir()
    (cache / "clamp.cpython-314.pyc").write_bytes(b"generated")
    after = workspace_manifest(workspace)
    assert {p for p in after if after.get(p) != before.get(p)} == {
        "clamp.py", "__pycache__", "__pycache__/clamp.cpython-314.pyc"}
    os.link(outside, workspace / "protected-alias")
    with pytest.raises(IsolationUnavailable, match="isolation_workspace_hardlink"):
        workspace_manifest(workspace)


def test_workspace_manifest_rejects_special_files(tmp_path):
    from orch.isolation import workspace_manifest

    workspace = tmp_path / "private"
    workspace.mkdir(mode=0o700)
    os.mkfifo(workspace / "pipe")
    with pytest.raises(IsolationUnavailable, match="isolation_workspace_special_file"):
        workspace_manifest(workspace)


async def test_isolated_subprocess_drains_oversized_stderr(isolate, monkeypatch):
    from orch import agents

    monkeypatch.setattr(agents, "STREAM_LIMIT", 4096)
    stack, boundary = isolate("""
import sys
sys.stderr.write('x' * 524288 + '\\n')
sys.stderr.flush()
print('{"type":"result","result":"done","total_cost_usd":0.25}')
""")
    with stack:
        result = await run_agent(FixtureBackend(Config()), AgentProfile("claude", "fixture", "high"),
                                 "disposable", boundary.workspace, 5, 2, isolation=boundary)
    assert result.ok and result.exit_code == 0
