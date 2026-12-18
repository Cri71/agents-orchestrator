"""Private, append-only local publication for versioned evidence documents."""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from . import registry
from .calibration import canonical, digest
from .requested_evidence import fields, is_hash, require

MANIFEST = "orch_evidence_archive_v1"
MAX_BYTES = 32 * 1024 * 1024
NAME = re.compile(r"(?:archive|(?:run|label|controlled|checkpoint|batch|claim|result)-[a-f0-9-]+)\.json")


def sealed(document):
    return {**document, "sha256": digest(document)}


def verify(document):
    require(isinstance(document, dict) and is_hash(document.get("sha256"))
            and document["sha256"] == digest({k: v for k, v in document.items() if k != "sha256"}),
            "invalid evidence digest")


class Archive:
    def __init__(self, path: Path, *, initialize: str | None = None, benchmark=None):
        require(hasattr(os, "O_DIRECTORY") and hasattr(os, "getuid"), "archive requires a POSIX filesystem")
        path = Path(path).absolute()
        require(path == path.resolve(), "archive requires a canonical, link-free path")
        self.path = path
        if initialize is not None:
            require(initialize in ("observational", "synthetic"), "unsupported archive mode")
        require(benchmark is None or initialize is not None, "benchmark requires initialization")
        directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open("/", directory)
        try:
            for part in path.parts[1:-1]:
                child = os.open(part, directory, dir_fd=parent)
                os.close(parent)
                parent = child
            if initialize is not None:
                try:
                    os.mkdir(path.name, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            self.fd = os.open(path.name, directory, dir_fd=parent)
            try:
                info = os.fstat(self.fd)
                require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "archive must be private")
                if initialize is not None:
                    self.publish("archive.json", sealed({"kind": MANIFEST, "source": digest(uuid4().hex),
                                                         "mode": initialize, **({"benchmark": benchmark}
                                                          if benchmark is not None else {})}), existing=True)
                    os.fsync(parent)
            except BaseException:
                os.close(self.fd)
                raise
        finally:
            os.close(parent)
        try:
            self.manifest = self.read("archive.json")
            fields(self.manifest, "kind source mode sha256" + (" benchmark" if "benchmark" in self.manifest else ""),
                   "invalid archive manifest")
            if "benchmark" in self.manifest:
                from .evidence_scope import benchmark_binding
                benchmark_binding(self.manifest["benchmark"])
            if initialize is not None:
                require(self.manifest.get("benchmark") == benchmark, "archive benchmark binding mismatch")
            require(self.manifest["kind"] == MANIFEST and is_hash(self.manifest["source"])
                    and self.manifest["mode"] in ("observational", "synthetic")
                    and (initialize is None or initialize == self.manifest["mode"]), "archive mode or version mismatch")
        except BaseException:
            os.close(self.fd)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        os.close(self.fd)

    @contextmanager
    def import_lock(self):
        """Serialize controlled import preflight and publication across processes."""
        import fcntl

        fd = self._open_object("archive.json")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _open_object(self, name):
        require(bool(NAME.fullmatch(name)), "invalid archive object name")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                    and not info.st_mode & 0o077 and 0 < info.st_size <= MAX_BYTES, "unsafe archive object")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def read(self, name):
        with os.fdopen(self._open_object(name), "rb") as stream:
            payload = stream.read(MAX_BYTES + 1)
        require(len(payload) <= MAX_BYTES, "oversize archive object")
        doc = json.loads(payload, object_pairs_hook=registry._object, parse_constant=registry._constant)
        verify(doc)
        return doc

    def publish(self, name, document, *, equivalent=None, existing=False):
        """Publish a complete inode without replacing an existing object."""
        import fcntl

        require(bool(NAME.fullmatch(name)), "invalid archive object name")
        verify(document)

        # A new open description gives each exporter its own lock, even when
        # threads share an Archive. Other accounts cannot write this directory.
        lock = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=self.fd)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                old = self.read(name)
            except FileNotFoundError:
                pass
            else:
                require(existing or (equivalent(old, document) if equivalent else old == document),
                        "conflicting immutable evidence")
                # Recover the durability boundary if a publisher died after rename.
                os.fsync(self.fd)
                return False
            encoded = canonical(document) + b"\n"
            require(len(encoded) <= MAX_BYTES, "oversize archive object")
            temporary = ".stage-" + uuid4().hex
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.rename(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            except BaseException:
                os.unlink(temporary, dir_fd=self.fd)
                raise
            os.fsync(self.fd)
            return True
        finally:
            os.close(lock)

    def sync_publication(self):
        """Make visible, staged-and-renamed objects durable after publisher interruption."""
        os.fsync(self.fd)

    def names(self):
        return sorted(name for name in os.listdir(self.fd) if NAME.fullmatch(name))
