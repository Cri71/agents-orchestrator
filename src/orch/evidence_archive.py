"""Private, append-only local publication for versioned evidence documents."""

from __future__ import annotations

import json
import os
import re
import stat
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
    def __init__(self, path: Path, *, initialize: str | None = None):
        path = Path(path).absolute()
        require(path == path.resolve(), "archive requires a canonical, link-free path")
        if initialize is not None:
            require(initialize in ("observational", "synthetic"), "unsupported archive mode")
            path.mkdir(mode=0o700, exist_ok=True)
        self.fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(self.fd)
            require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "archive must be private")
            if initialize is not None:
                self.publish("archive.json", sealed({"kind": MANIFEST, "source": digest(uuid4().hex),
                                                     "mode": initialize}), existing=True)
                parent = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
            self.manifest = self.read("archive.json")
            fields(self.manifest, "kind source mode sha256", "invalid archive manifest")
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

    def read(self, name):
        require(bool(NAME.fullmatch(name)), "invalid archive object name")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077 and 0 < info.st_size <= MAX_BYTES,
                    "unsafe archive object")
            payload = stream.read(MAX_BYTES + 1)
        require(len(payload) <= MAX_BYTES, "oversize archive object")
        doc = json.loads(payload, object_pairs_hook=registry._object, parse_constant=registry._constant)
        verify(doc)
        return doc

    def publish(self, name, document, *, equivalent=None, existing=False):
        """Publish a complete inode without replacing an existing object."""
        require(bool(NAME.fullmatch(name)), "invalid archive object name")
        verify(document)

        def duplicate(old):
            require(existing or (equivalent(old, document) if equivalent else old == document),
                    "conflicting immutable evidence")
            return False

        try:
            return duplicate(self.read(name))
        except FileNotFoundError:
            pass
        encoded = canonical(document) + b"\n"
        require(len(encoded) <= MAX_BYTES, "oversize archive object")
        temporary = ".stage-" + uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            except FileExistsError:
                return duplicate(self.read(name))
            return True
        finally:
            os.unlink(temporary, dir_fd=self.fd)
            os.fsync(self.fd)

    def names(self):
        return sorted(name for name in os.listdir(self.fd) if NAME.fullmatch(name))
