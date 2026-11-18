"""Offline model facts. This module does not configure or select execution profiles."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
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

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.payload.encode("utf-8")).hexdigest()

    def as_dict(self) -> dict:
        return json.loads(self.payload)

    def find(self, identity: str, version: str | None = None) -> dict:
        provider, sep, model_id = identity.partition("/")
        if not sep:
            raise Invalid("identity must be PROVIDER/MODEL_ID")
        matches = [m for m in self.as_dict()["models"]
                   if (m["provider"], m["model_id"]) == (provider, model_id)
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


def load(path: Path | str | None = None) -> Registry:
    path = Path(path).expanduser() if path is not None else SHIPPED
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object,
                          parse_constant=_constant)
    except (OSError, UnicodeError, ValueError) as exc:
        raise Invalid(f"{path}: {exc}") from None
    return parse(data)


def import_snapshot(source: Path, destination: Path) -> Registry:
    """Validate and atomically create a new file; never overwrite or activate it."""
    snapshot = load(source)
    destination = destination.expanduser()
    # Publish by exclusive hard link: readers see complete bytes, and concurrent
    # imports cannot replace an existing snapshot (or a policy file/symlink).
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as f:
            temporary = Path(f.name)
            f.write((snapshot.payload + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink()
    return snapshot
