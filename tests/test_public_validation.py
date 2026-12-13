"""Public validation refuses ambiguous evidence and unreviewed launch material."""

import io
import json
import zipfile
from hashlib import sha256
from importlib.metadata import distribution
from pathlib import Path
from types import SimpleNamespace

import pytest

from orch import cli
from orch import public_validation as validation
from orch.live_routing import RoutingUnavailable


def test_missing_bash_is_an_untrusted_system_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(validation, "BASH", tmp_path / "missing-bash")
    with pytest.raises(RoutingUnavailable) as error:
        validation._bash_digest()
    assert str(error.value) == "public_validation_system_tool_untrusted"


def bundle(python, entries, *, wheels=None):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("bundle.json", json.dumps({
            "version": 1, "python_sha256": python, "wheels": wheels or {"synthetic-1-py3-none-any.whl": "a" * 64},
        }))
        for name, value in entries.items():
            archive.writestr(name, value)
    return out.getvalue()


@pytest.fixture
def public_test_bundle(tmp_path, monkeypatch):
    # Exercise the real CLI, launcher and pytest with a synthetic bundle rebuilt
    # from these test dependencies. It is separate from the operator wheel lock.
    monkeypatch.setattr(validation, "SANDBOX_TEMP_ROOTS", ())
    entries = {}
    for name in ("pytest", "pytest-asyncio", "iniconfig", "packaging", "pluggy", "pygments"):
        package = distribution(name)
        for relative in package.files:
            path = package.locate_file(relative)
            if (".." not in relative.parts and "__pycache__" not in relative.parts
                    and relative.suffix not in (".pyc", ".pth") and path.is_file()):
                entries[f"site/{relative}"] = path.read_bytes()
    raw = bundle(validation._system_digest(validation.PYTHON), entries)
    path = tmp_path / "public-test.zip"
    path.write_bytes(raw)
    path.chmod(0o600)
    return validation.Selection(path, sha256(raw).hexdigest(), ("test_public.py",))


def test_bundle_origin_digest_and_test_symlink(tmp_path, public_test_bundle):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    test = workspace / "test_public.py"
    test.write_text("def test_public(): pass\n")
    selected = public_test_bundle
    runtime = validation.Runtime.inspect(selected, workspace)
    with runtime.mounts(workspace) as args:
        assert args[0] == "--ro-bind" and args[-2:] == ["--tmpfs", str(validation.SCRATCH)]
        snapshot = Path(args[1])
        assert (snapshot / "bin/python").resolve() == validation.PYTHON.resolve()
    assert not snapshot.exists()
    test.unlink()
    outside = tmp_path / "private.py"
    outside.write_text("private evaluator")
    test.symlink_to(outside)
    with pytest.raises(RoutingUnavailable, match="test_unavailable"):
        validation.Runtime.inspect(selected, workspace)
    selected.path.chmod(0o644)
    test.unlink()
    test.write_text("def test_public(): pass\n")
    with pytest.raises(RoutingUnavailable, match="bundle_untrusted"), runtime.mounts(workspace):
        pytest.fail("public bundle with broad access was mounted")
    selected.path.chmod(0o600)
    selected.path.write_bytes(b"changed")
    with pytest.raises(RoutingUnavailable, match="bundle_digest_mismatch"), runtime.mounts(workspace):
        pytest.fail("changed runtime was mounted")


def test_runtime_snapshot_cleanup_on_interrupted_launch(tmp_path, public_test_bundle):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    (workspace / "test_public.py").touch()
    runtime = validation.Runtime.inspect(public_test_bundle, workspace)
    with pytest.raises(KeyboardInterrupt), runtime.mounts(workspace) as argv:
        mounted = Path(argv[1])
        assert mounted.exists()
        raise KeyboardInterrupt
    assert not mounted.exists()


@pytest.mark.parametrize("path", ["../escape", "/escape", "site/../escape", "site/project.pth", "site/sitecustomize.py"])
def test_runtime_archive_rejects_traversal_and_implicit_imports(path):
    raw = bundle("a" * 64, {
        "site/pytest/__init__.py": "", "site/pytest_asyncio/plugin.py": "", path: "",
    })
    with pytest.raises(ValueError):
        validation._open(raw, "a" * 64)


def test_public_validation_requires_explicit_opt_in(capsys, tmp_path):
    assert cli.main(["routing", "capabilities", "--validation-test", "test_public.py", "-C", str(tmp_path)]) == 2
    assert "requires hardened execution" in capsys.readouterr().err


def item(status, **details):
    return {"type": "command_execution", "id": "item_1", "command": validation.COMMAND,
            "status": status, **details}


@pytest.mark.parametrize("form", ["{}", "/bin/bash -lc {}", "/usr/bin/bash -lc {}", "/usr/bin/bash -c {}"])
@pytest.mark.parametrize("code", [0, 1, 125])
def test_root_command_evidence_preserves_bounded_exit_outcome(code, form, tmp_path):
    events = validation.CommandEvents()
    start = {**item("in_progress"), "command": form.format(validation.COMMAND)}
    events.observe("item.started", start)
    events.observe("item.completed", {**start, "status": "completed" if code == 0 else "failed",
                                      "exit_code": code, "aggregated_output": "sensitive candidate output"})
    runtime = validation.Runtime(validation.Selection(Path("/reviewed.zip"), "b" * 64, ("test_public.py",)),
                                 tmp_path, "c" * 64, "d" * 64, "e" * 64, "f" * 64)
    record = events.record(runtime, tmp_path, role="reviewer", run_id=1, attempt_id=2,
                           terminal="completed", valid=True)
    command, = record["commands"]
    assert command["exit_code"] == code and command["process_started"] is True
    assert command["output_present"] is True and "sensitive" not in json.dumps(record)
    assert record["state"] == "observed"


@pytest.mark.parametrize(("scenario", "state"), [("claim", "missing"), ("partial", "observed"),
                                                    ("duplicate", "unverifiable"), ("wrong_command", "unverifiable")])
def test_stream_never_promotes_claims_or_mismatched_commands(scenario, state, tmp_path):
    events = validation.CommandEvents()
    events.observe("item.completed", {"type": "agent_message", "text": "all tests passed"})
    if scenario != "claim":
        events.observe("item.started", item("in_progress"))
    if scenario == "duplicate":
        events.observe("item.started", item("in_progress"))
    if scenario == "wrong_command":
        events.observe("item.completed", {**item("completed", exit_code=0),
                                          "command": validation.COMMAND + " || true"})
    runtime = validation.Runtime(validation.Selection(Path("/reviewed.zip"), "b" * 64, ("test_public.py",)),
                                 tmp_path, "c" * 64, "d" * 64, "e" * 64, "f" * 64)
    record = events.record(runtime, tmp_path, role="worker", run_id=1, attempt_id=2,
                           terminal="cancelled", valid=True)
    assert record["state"] == state
    if scenario == "partial":
        command, = record["commands"]
        assert command["status"] == "interrupted" and command["exit_code"] is None
        assert command["process_started"] is None
    else:
        assert record["commands"] == []


def test_reject_duplicate_distribution_names():
    raw = bundle("a" * 64, {
        "site/pytest/__init__.py": "", "site/pytest_asyncio/plugin.py": "",
    }, wheels={"pytest-8-py3-none-any.whl": "a" * 64, "PyTest-9-py3-none-any.whl": "b" * 64})
    with pytest.raises(ValueError):
        validation._open(raw, "a" * 64)


def test_runtime_cannot_mount_a_different_workspace(tmp_path, public_test_bundle):
    reviewed, other = tmp_path / "reviewed", tmp_path / "other"
    for workspace in (reviewed, other):
        workspace.mkdir()
        (workspace / "test_public.py").touch()
    runtime = validation.Runtime.inspect(public_test_bundle, reviewed)
    with pytest.raises(RoutingUnavailable, match="workspace_changed"), runtime.mounts(other):
        pytest.fail("runtime mounted a workspace outside its scope")


def test_scratch_mount_has_a_size_bound(tmp_path, public_test_bundle):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    (workspace / "test_public.py").touch()
    runtime = validation.Runtime.inspect(public_test_bundle, workspace)
    with runtime.mounts(workspace) as argv:
        assert "--size" in argv


@pytest.mark.parametrize(("kind", "update"), [
    ("item.completed", {"status": "failed", "exit_code": 0}),
    ("item.completed", {"status": "completed", "exit_code": 1}),
    ("item.completed", {"status": "completed", "exit_code": 0, "turn_id": "unexpected-turn"}),
    ("item.completed", {"status": "completed", "exit_code": 0, "type": "agent_message"}),
])
def test_reject_inconsistent_command_items(kind, update):
    events = validation.CommandEvents()
    events.observe("item.started", item("in_progress"))
    events.observe(kind, item(**update))
    assert events.invalid


async def test_validation_reviewer_avoids_host_diff(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from orch import gitutil
    from orch.supervisor import Supervisor

    class ReviewWouldDispatch(Exception):
        pass

    def host_diff(*args):
        pytest.fail("validation reviewer must inspect candidate paths inside the sandbox")

    def select_reviewer():
        raise ReviewWouldDispatch

    supervisor = SimpleNamespace(
        ws=None, tasks={}, topology="solo", base_commit="baseline",
        cfg=SimpleNamespace(cwd=tmp_path, codex_execution="hardened", public_validation=True), final_checks=[],
        special=SimpleNamespace(name=None), _reviewer_profile=select_reviewer,
    )
    monkeypatch.setattr(gitutil, "diff_text", host_diff)
    with pytest.raises(ReviewWouldDispatch):
        await Supervisor._review(supervisor)



def test_interrupted_invocation_cannot_confirm_terminal_exit(tmp_path):
    events = validation.CommandEvents()
    events.observe("item.started", item("in_progress"))
    events.observe("item.completed", item("completed", exit_code=0))
    runtime = validation.Runtime(validation.Selection(Path("/reviewed.zip"), "b" * 64, ("test_public.py",)),
                                 tmp_path, "c" * 64, "d" * 64, "e" * 64, "f" * 64)
    result = events.record(runtime, tmp_path, role="worker", run_id=3, attempt_id=2,
                           terminal="timeout", valid=True)
    command, = result["commands"]
    assert command["status"] == "interrupted"
    assert command["process_started"] is None and command["exit_code"] is None


@pytest.mark.parametrize(("status", "started"), [("declined", False), ("failed", None)])
def test_native_unavailable_exit_sentinel_is_not_a_process_exit(status, started, tmp_path):
    events = validation.CommandEvents()
    events.observe("item.started", item("in_progress"))
    events.observe("item.completed", item(status, exit_code=-1))
    runtime = validation.Runtime(validation.Selection(Path("/reviewed.zip"), "b" * 64, ("test_public.py",)),
                                 tmp_path, "c" * 64, "d" * 64, "e" * 64, "f" * 64)
    result = events.record(runtime, tmp_path, role="worker", run_id=3, attempt_id=2, terminal="ok", valid=True)
    command, = result["commands"]
    assert command["status"] == status
    assert command["process_started"] is started
    assert command["exit_code"] is None and command["observed_interval_ms"] is None


@pytest.mark.parametrize("form", [
    "/tmp/bash -lc {}", "/bin/bash -c {}", "/usr/bin/sh -c {}", "bash -lc {}",
    "/usr/bin/bash -ic {}", "/usr/bin/bash -lc {} extra", "{} --help",
    "{}; true", "{} && true", "{} | true", "echo $({})", "echo `{}`",
    "{}${{UNSET}}", "{} > /tmp/log", "{} &", "{} || true",
    "/usr/bin/bash -lc '{} || true'", """/usr/bin/bash -lc '"{}"'""",
    "/usr/bin/bash -lc '{}'", "echo {}", "prefix{}", "{}\n", "/usr/bin/bash  -lc {}",
])
def test_near_match_never_records_success(form, tmp_path):
    events = validation.CommandEvents()
    command = form.format(validation.COMMAND)
    events.observe("item.started", {**item("in_progress"), "command": command})
    events.observe("item.completed", {**item("completed", exit_code=0), "command": command})
    record = events.record(runtime_binding(), tmp_path, role="worker", run_id=1, attempt_id=2,
                           terminal="ok", valid=True)
    assert record["state"] == "missing" and record["commands"] == []
    assert record["diagnostics"] == ["unsupported_command_representation"]
    assert command not in json.dumps(record)


def runtime_binding():
    return SimpleNamespace(binding=lambda: {})


@pytest.mark.parametrize(("start", "end", "reason"), [
    (None, item("completed", exit_code=0), "missing_start"),
    (item("in_progress"), None, "missing_completion"),
    (item("in_progress"), item("completed"), "missing_exit_status"),
    (item("in_progress"), item("completed", exit_code=1), "invalid_exit_status"),
    (item("in_progress", attempt_id=91), None, "attempt_attribution_mismatch"),
    (item("in_progress", turn_id=91), None, "root_attribution_mismatch"),
    (item("in_progress"), {**item("completed", exit_code=0),
                           "command": f"/usr/bin/bash -lc {validation.COMMAND}"}, "command_identity_mismatch"),
])
def test_validation_reports_bounded_rejection(start, end, reason, tmp_path):
    events = validation.CommandEvents()
    if start:
        events.observe("item.started", start)
    if end:
        events.observe("item.completed", end)
    record = events.record(runtime_binding(), tmp_path, role="worker", run_id=1, attempt_id=2,
                           terminal="ok", valid=True)
    assert reason in record["diagnostics"]
    assert all(command["exit_code"] is None for command in record["commands"])


def test_supplementary_uses_the_same_exact_shell_protocol():
    command = "git diff --no-ext-diff HEAD -- candidate.py"
    assert validation.matches_command(f"/usr/bin/bash -c '{command}'", command)
    assert not validation.matches_command(f"/usr/bin/bash -c '{command}; true'", command)
