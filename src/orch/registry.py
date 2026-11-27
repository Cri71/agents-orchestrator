"""Offline model facts. This module does not configure or select execution profiles."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

FORMAT_VERSION = 1
DATA = Path(__file__).parent / "data"
SHIPPED = DATA / "model-registry.json"
SCHEMA_PATHS = (DATA / "model-registry.schema.json",
                Path(__file__).resolve().parents[2] / "docs" / "model-registry.schema.json")
FORMATS = FormatChecker()


class Invalid(ValueError):
    """An unreadable or invalid registry; no fallback or partial import is allowed."""


@FORMATS.checks("date-time", raises=ValueError)
def _timestamp(value) -> bool:
    # jsonschema's optional RFC3339 checker is not a required runtime dependency.
    if not isinstance(value, str):
        return True
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?"
                        r"(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value):
        return False
    dt.datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    return True


@dataclass(frozen=True)
class Registry:
    """Canonical JSON snapshot; callers receive copies, so its digest stays stable."""

    payload: str

    @cached_property
    def content_hash(self) -> str:
        return hashlib.sha256(self.payload.encode("utf-8")).hexdigest()

    def as_dict(self) -> dict:
        return json.loads(self.payload)

    @cached_property
    def _model_index(self) -> dict:
        index = {}
        for model in self.as_dict()["models"]:
            index.setdefault(model["model_id"], []).append(model)
        return index

    def records(self, model_id: str | None) -> list[dict]:
        return deepcopy(self._model_index.get(model_id, []))

    def find(self, identity: str, version: str | None = None) -> dict:
        provider, sep, model_id = identity.partition("/")
        if not sep:
            raise Invalid("identity must be PROVIDER/MODEL_ID")
        matches = [m for m in self.records(model_id)
                   if m["provider"] == provider
                   and (version is None or m["version"] == version)]
        if not matches:
            raise Invalid(f"model not found: {identity}")
        if len(matches) > 1:
            raise Invalid(f"multiple versions of {identity}; specify --version")
        return matches[0]


def _schema() -> dict:
    for path in SCHEMA_PATHS:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise Invalid("model-registry.schema.json not found")


def _facts(value, path: str = ""):
    """Known leaf claims and their JSON pointers (empty lists are explicit claims)."""
    if isinstance(value, dict):
        for key, child in value.items():
            escaped = key.replace("~", "~0").replace("/", "~1")
            yield from _facts(child, f"{path}/{escaped}")
    elif isinstance(value, list) and value:
        for i, child in enumerate(value):
            yield from _facts(child, f"{path}/{i}")
    elif value is not None:
        yield path


def _pointer(model: dict, pointer: str):
    value = model
    try:
        for part in pointer[1:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            value = value[int(key)] if isinstance(value, list) else value[key]
    except (KeyError, IndexError, ValueError, TypeError):
        raise Invalid(f"evidence points to missing field {pointer}") from None
    return value


def parse(data) -> Registry:
    """Validate format, facts and provenance; preserve explicit unknowns as null."""
    try:
        Draft202012Validator(_schema(), format_checker=FORMATS).validate(data)
    except ValidationError as exc:
        raise Invalid(f"{exc.json_path}: {exc.message}") from None
    sources = {}
    for source in data["sources"]:
        if source["id"] in sources:
            raise Invalid(f"duplicate source id: {source['id']}")
        if source["kind"] == "provider":
            try:
                url = urlsplit(source["reference"])
            except ValueError:
                raise Invalid("invalid provider evidence URL") from None
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise Invalid("provider evidence requires an HTTPS URL without credentials")
            if any(c.isspace() for c in source["reference"]):
                raise Invalid("provider evidence URL contains whitespace")
        elif not source["scope"]:
            raise Invalid("local evidence requires an environment/account scope")
        sources[source["id"]] = source
    identities = set()
    for model in data["models"]:
        identity = (model["provider"], model["model_id"], model["version"])
        if identity in identities:
            raise Invalid(f"duplicate model identity: {identity}")
        identities.add(identity)
        published = model.get("published", {})
        if published.get("identity") == "moving_alias" and model["version"] is not None:
            raise Invalid("moving alias cannot declare an exact version")
        if any(published.get(key) == model["model_id"]
               for key in ("api_alias_target", "claude_code_alias_target")):
            raise Invalid("alias cannot target itself")
        evidence = model["evidence"]
        for pointer, ids in evidence.items():
            if pointer.startswith("/evidence") or re.search(r"~(?![01])", pointer):
                raise Invalid(f"invalid evidence pointer: {pointer}")
            _pointer(model, pointer)
            if any(sid not in sources for sid in ids):
                raise Invalid(f"unknown evidence source at {pointer}")
        for pointer in _facts({k: v for k, v in model.items() if k != "evidence"}):
            ids = {sid for parent, refs in evidence.items()
                   if pointer == parent or pointer.startswith(parent + "/") for sid in refs}
            kind = "local" if pointer.startswith("/backends/") else "provider"
            if not any(sources[sid]["kind"] == kind for sid in ids):
                raise Invalid(f"{identity}: {pointer} requires {kind} evidence")
        life = model["lifecycle"]
        if life["deprecated_at"] and life["retired_at"]:
            if life["deprecated_at"] > life["retired_at"]:
                raise Invalid("retirement precedes deprecation")
    try:
        payload = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise Invalid(str(exc)) from None
    return Registry(payload)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Invalid(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _constant(value):
    raise Invalid(f"non-finite JSON number: {value}")


def _read_snapshot(file, path: Path) -> Registry:
    try:
        data = json.load(file, object_pairs_hook=_object, parse_constant=_constant)
    except (OSError, ValueError, RecursionError) as exc:
        raise Invalid(f"{path}: {exc}") from None
    return parse(data)


def load(path: Path | str | None = None) -> Registry:
    path = Path(path).expanduser() if path is not None else SHIPPED
    try:
        file = path.open(encoding="utf-8")
    except OSError as exc:
        raise Invalid(f"{path}: {exc}") from None
    with file:
        return _read_snapshot(file, path)


def publish_bytes(payload: bytes, destination: Path, *, reuse=False, replace=False) -> None:
    """Publish complete bytes exclusively, or replace an explicitly mutable pointer."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as f:
            temporary = Path(f.name)
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(temporary, destination)
        else:
            try:
                os.link(temporary, destination)
            except FileExistsError:
                if (not reuse or destination.is_symlink() or not destination.is_file()
                        or destination.stat().st_size != len(payload) or destination.read_bytes() != payload):
                    raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def publish_snapshot(snapshot: Registry, destination: Path, *, reuse=False) -> None:
    publish_bytes((snapshot.payload + "\n").encode("utf-8"), destination, reuse=reuse)


def import_snapshot(source: Path, destination: Path) -> Registry:
    """Validate and atomically create a new file."""
    snapshot = load(source)
    publish_snapshot(snapshot, destination.expanduser())
    return snapshot


def state_directory() -> Path:
    if raw := os.environ.get("ORCH_REGISTRY_STATE"):
        return Path(raw).expanduser()
    return Path.home() / ".orch" / "model-registry"


def _safe_state_path(directory: Path, write_roots=()) -> None:
    if not hasattr(os, "getuid"):
        raise Invalid("active registry requires POSIX filesystem support")
    try:
        resolved = directory.resolve()
    except RuntimeError as exc:
        raise Invalid("invalid active registry path") from exc
    if any((candidate / part).is_relative_to(root) for candidate in (directory, resolved)
           for part in (".", "snapshots", "active") for root in write_roots):
        raise Invalid("active registry storage is in the agent write scope")
    if resolved != Path(os.path.abspath(directory)):
        raise Invalid("active registry storage must use a path without symlinks")
    trusted = {os.getuid(), Path(resolved.anchor).stat().st_uid}
    for parent in resolved.parents:
        try:
            info = parent.stat()
        except FileNotFoundError:
            continue
        if info.st_uid not in trusted or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            raise Invalid("active registry storage has an untrusted parent directory")


@contextmanager
def _state_dir(path, *, parent=None):
    if not hasattr(os, "O_NOFOLLOW"):
        raise Invalid("active registry requires POSIX filesystem support")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise Invalid("active registry directory must be owned by the operator and protected from other users")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _state_file(name: str, directory: int):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_nlink != 1):
            raise Invalid("active registry requires an operator-owned regular file without external links")
        with os.fdopen(fd, "rb", closefd=False) as file:
            yield file
    finally:
        os.close(fd)


def selection(path: Path | str | None = None, *, write_roots=()) -> tuple[Registry, Path, str]:
    """Resolve the operator selection for future runs and interactive inspection."""
    if path is not None:
        path = Path(path).expanduser()
        return load(path), path, "explicit"
    directory = state_directory().absolute()
    try:
        directory.lstat()
    except FileNotFoundError:
        return load(), SHIPPED, "bundled"
    _safe_state_path(directory, write_roots)
    with _state_dir(directory) as state:
        try:
            with _state_file("active", state) as pointer:
                digest = pointer.read(66)
        except FileNotFoundError:
            return load(), SHIPPED, "bundled"
        if not re.fullmatch(rb"[a-f0-9]{64}\n", digest):
            raise Invalid("invalid active registry pointer")
        digest = digest.strip().decode("ascii")
        name = f"{digest}.json"
        path = directory / "snapshots" / name
        with _state_dir("snapshots", parent=state) as snapshots, _state_file(name, snapshots) as file:
            snapshot = _read_snapshot(file, path)
        if snapshot.content_hash != digest:
            raise Invalid("active registry content does not match its hash")
        return snapshot, path, "active"


def activate(path: Path) -> tuple[Registry, Path]:
    """Retain the reviewed snapshot, then switch the selection atomically."""
    path = path.expanduser()
    if not hasattr(os, "O_NOFOLLOW"):
        raise Invalid("active registry requires POSIX filesystem support")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise Invalid("candidate registry must be a regular file")
        snapshot = _read_snapshot(file, path)
    if re.fullmatch(r"[a-f0-9]{64}\.json", path.name) and path.stem != snapshot.content_hash:
        raise Invalid("candidate filename does not match its registry hash")
    directory = state_directory().absolute()
    _safe_state_path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = directory / "snapshots" / f"{snapshot.content_hash}.json"
    with _state_dir(directory) as state:
        (directory / "snapshots").mkdir(exist_ok=True, mode=0o700)
        with _state_dir("snapshots", parent=state) as snapshots:
            publish_snapshot(snapshot, destination, reuse=True)
            with _state_file(destination.name, snapshots) as file:
                if file.read() != (snapshot.payload + "\n").encode("utf-8"):
                    raise Invalid("retained registry bytes do not match the reviewed snapshot")
            os.fsync(snapshots)
        publish_bytes((snapshot.content_hash + "\n").encode("ascii"), directory / "active", replace=True)
        os.fsync(state)
    return snapshot, destination
