"""Public validation refuses ambiguous evidence and unreviewed launch material."""

import io
import json
import zipfile
from hashlib import sha256
from importlib.metadata import distribution
from pathlib import Path

import pytest

from orch import cli
from orch import public_validation as validation
from orch.live_routing import RoutingUnavailable


def bundle(python, entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("bundle.json", json.dumps({
            "version": 1, "python_sha256": python, "wheels": {"synthetic-wheel.whl": "a" * 64},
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


@pytest.mark.parametrize("path", ["../escape", "/escape", "site/../escape", "site/project.pth"])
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


@pytest.mark.parametrize("code", [0, 1, 125])
def test_root_command_evidence_preserves_bounded_exit_outcome(code, tmp_path):
    events = validation.CommandEvents()
    events.observe("item.started", item("in_progress"))
    events.observe("item.completed", item("completed" if code == 0 else "failed",
                                         exit_code=code, aggregated_output="sensitive candidate output"))
    runtime = validation.Runtime(validation.Selection(Path("/reviewed.zip"), "b" * 64, ("test_public.py",)),
                                 tmp_path, "c" * 64, "d" * 64, "e" * 64)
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
                                 tmp_path, "c" * 64, "d" * 64, "e" * 64)
    record = events.record(runtime, tmp_path, role="worker", run_id=1, attempt_id=2,
                           terminal="cancelled", valid=True)
    assert record["state"] == state
    if scenario == "partial":
        command, = record["commands"]
        assert command["status"] == "interrupted" and command["exit_code"] is None
        assert command["process_started"] is None
    else:
        assert record["commands"] == []
