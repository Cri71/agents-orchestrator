import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from orch import cache, cli


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    path = tmp_path / "cache"
    monkeypatch.setenv("ORCH_CACHE_DIR", str(path))
    return path


def test_location_and_capacity(scratch, monkeypatch):
    monkeypatch.setattr(cache, "filesystem", lambda path: "tmpfs")
    with pytest.raises(ValueError, match="disk-backed"):
        cache.location(create=True)
    assert not scratch.exists()
    monkeypatch.setattr(cache, "filesystem", lambda path: "ext4")
    monkeypatch.setenv("ORCH_CACHE_MIN_FREE_BYTES", "11")
    monkeypatch.setattr(cache.shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(20, 10, 10))
    with pytest.raises(ValueError, match="insufficient"):
        cache.location(create=True, check_capacity=True)
    assert cache.inspect()["available_bytes"] == 10
    assert scratch.stat().st_mode & 0o077 == 0
    monkeypatch.delenv("ORCH_CACHE_DIR")
    monkeypatch.setenv("XDG_CACHE_HOME", str(scratch.parent / "xdg"))
    assert cache.root() == scratch.parent / "xdg/orch"


def test_subprocess_environment_and_completion(scratch, tmp_path, monkeypatch):
    inherited = tmp_path / "ambient"
    monkeypatch.setenv("TMPDIR", str(inherited))
    output = tmp_path / "child.txt"
    assert cli.main(["cache", "run", "tests", "--", sys.executable, "-c",
                     "import os,sys; from pathlib import Path; "
                     "Path(sys.argv[1]).write_text(os.environ['TMPDIR']); "
                     "assert os.environ['TMPDIR']==os.environ['TMP']==os.environ['TEMP']",
                     str(output)]) == 0
    used = Path(output.read_text())
    assert used.is_relative_to(scratch / "tests") and not used.exists()
    assert os.environ["TMPDIR"] == str(inherited)


def test_lease_and_interruption(scratch):
    with cache.temporary() as active:
        active.joinpath("scratch").write_bytes(b"temporary")
        assert cache.inspect(clean=True)["artifacts"][0]["state"] == "active"
        assert active.exists()
    assert not active.exists()
    _, work, lease = cache.allocate("tmp")
    os.close(lease)  # A killed owner releases its lease without committing disposal.
    row, = cache.inspect(clean=True)["artifacts"]
    assert row["state"] == "recoverable" and work.is_dir()


def test_retention_and_idempotent_dry_run(scratch, monkeypatch, capsys):
    with pytest.raises(RuntimeError):
        with cache.temporary("builds") as path:
            path.joinpath("build.log").write_bytes(b"build failed")
            raise RuntimeError
    assert cache.inspect(clean=True)["artifacts"][0]["state"] == "retained"
    monkeypatch.setenv("ORCH_CACHE_FAILED_RETENTION_DAYS", "0")
    assert cli.main(["cache", "clean", "--dry-run"]) == 0
    dry = json.loads(capsys.readouterr().out)
    row, = dry["artifacts"]
    assert row["path"] == str(path.parent) and row["state"] == "disposable" and row["bytes"] > 0
    assert path.exists()
    assert cache.inspect(clean=True)["removed_bytes"] == dry["reclaimable_bytes"]
    assert cache.inspect(clean=True)["removed_bytes"] == 0


def test_protected_and_unmanaged_paths(scratch, tmp_path, monkeypatch):
    external = tmp_path / "valuable"
    external.mkdir()
    (external / "original").write_bytes(b"durable")
    link = tmp_path / "redirect"
    link.symlink_to(external, target_is_directory=True)
    monkeypatch.setenv("ORCH_CACHE_DIR", str(link))
    with pytest.raises(ValueError, match="link-free"):
        cache.location(create=True)
    monkeypatch.setenv("ORCH_CACHE_DIR", str(scratch))
    with cache.temporary() as path:
        (path / "evidence.db").write_bytes(b"retain")
        (path / "link").symlink_to(external, target_is_directory=True)
    (scratch / "unmanaged").mkdir()
    (scratch / "unmanaged" / "ordinary").touch()
    retained = cache.checkout()
    assert cache.is_checkout(retained)
    assert not cache.is_checkout(path)
    result = cache.inspect(clean=True)
    assert {row["state"] for row in result["artifacts"]} == {"unmanaged", "recoverable"}
    assert (path / "evidence.db").read_bytes() == b"retain"
    assert (external / "original").read_bytes() == b"durable"
    assert (scratch / "unmanaged" / "ordinary").exists()



def test_cleanup_does_not_traverse_same_device_mount(scratch, monkeypatch):
    with cache.temporary() as workspace:
        nested = workspace / "mount"
        nested.mkdir()
        (nested / "sentinel").write_text("protected")
        current = list(cache.mounts())
        monkeypatch.setattr(cache, "mounts", lambda: [*current, (nested, "ext4")])
    row, = cache.inspect(clean=True)["artifacts"]
    assert row["state"] == "recoverable"
    assert (nested / "sentinel").read_text() == "protected"
