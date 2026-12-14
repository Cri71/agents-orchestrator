"""Immutable validation uses one sealed source and excludes mutable imports."""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from orch import validation_snapshot as snapshot


@pytest.mark.parametrize("leaf", ["../candidate.py", "source/module.py", "test_a.py", "sys.py", "bad-name.py"])
def test_rejects_unapproved_module_paths(tmp_path, leaf):
    with pytest.raises(ValueError, match="unsupported"):
        snapshot.prepare(tmp_path, leaf)


@pytest.mark.parametrize("fault", ["symlink", "hardlink", "oversized", "fifo"])
def test_snapshot_requires_single_small_regular_source(tmp_path, fault):
    path = tmp_path / "candidate.py"
    other = tmp_path / "other"
    other.touch()
    if fault == "symlink":
        path.symlink_to(other)
    elif fault == "hardlink":
        os.link(other, path)
    elif fault == "oversized":
        path.write_bytes(b"x" * (snapshot.LIMIT + 1))
    else:
        os.mkfifo(path)
    with pytest.raises((OSError, ValueError)):
        snapshot.prepare(tmp_path, path.name)


def test_snapshot_rejects_identical_bytes_substituted_during_capture(tmp_path, monkeypatch):
    path = tmp_path / "candidate.py"
    path.write_text("VALUE = 1\n")
    replacement = tmp_path / "replacement.py"
    replacement.write_bytes(path.read_bytes())
    real_fstat = os.fstat

    def substitute_after_open(fd):
        original = real_fstat(fd)
        if replacement.exists():
            replacement.replace(path)
        return original

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", substitute_after_open)
        with pytest.raises(ValueError, match="changed during capture"):
            snapshot.prepare(tmp_path, path.name)


def test_unsealed_descriptor_rejected():
    fd = os.memfd_create("untrusted", os.MFD_ALLOW_SEALING)
    try:
        with pytest.raises(ValueError, match="unsealed"):
            snapshot.digest(fd)
    finally:
        os.close(fd)


@pytest.mark.parametrize("mutation", ["overwrite", "restore", "replace", "symlink"])
def test_sealed_snapshot_and_workspace_denial(tmp_path, mutation):
    project = tmp_path / "project"
    project.mkdir()
    path = project / "candidate.py"
    source = b"VALUE = 1\n"
    path.write_bytes(source)
    fd, identity = snapshot.prepare(project, path.name)
    try:
        original = path.stat()
        assert identity == [original.st_dev, original.st_ino, original.st_ctime_ns]
        if mutation in ("overwrite", "restore"):
            path.write_text("VALUE = 2\n")
            if mutation == "restore":
                path.write_bytes(source)
        else:
            other = project / "other.py"
            other.write_bytes(source)
            if mutation == "replace":
                other.replace(path)
            else:
                path.unlink()
                path.symlink_to(other)
        assert snapshot.digest(fd) == hashlib.sha256(source).hexdigest()
        with pytest.raises(PermissionError):
            os.pwrite(fd, b"x", 0)
        code = """
import os, sys, subprocess
from pathlib import Path
sys.path.insert(0, "/orch-public-validation")
import snapshot
project = Path(sys.argv[1])
snapshot.activate(project, "candidate.py", int(sys.argv[2]))
import candidate
assert candidate.VALUE == 1
source = project / "candidate.py"
for mode in ("r", "w"):
    try:
        source.open(mode)
    except PermissionError:
        pass
    else:
        raise AssertionError(mode)
result = subprocess.run(["/usr/bin/python3", "-I", "-c", "import sys; open(sys.argv[1])", str(source)],
                        capture_output=True, check=False)
assert result.returncode and b"PermissionError" in result.stderr, result
"""
        argv = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/usr", "/usr",
                "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--dev", "/dev",
                "--bind", str(project), str(project), "--chdir", "/orch-public-validation",
                "--ro-bind", str(Path(snapshot.__file__)), "/orch-public-validation/snapshot.py",
                "--tmpfs", "/orch-public-scratch", "--clearenv", "--",
                "/usr/bin/python3", "-IB", "-c", code, str(project), str(fd)]
        result = subprocess.run(argv, env={}, pass_fds=(fd,), timeout=10, capture_output=True, check=False)
        assert result.returncode == 0, result.stderr
    finally:
        os.close(fd)
