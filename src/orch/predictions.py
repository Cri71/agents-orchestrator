"""Bundled predictions: per-bucket priors trained outside orch (see docs/trainer-contract.md).

A predictions file holds buckets keyed by some of (cli, model, effort, task_type,
difficulty) plus a global default. Lookup picks the matching bucket with the most keys;
a key that is absent or "*" matches anything, so a new model name or an untagged task
falls through to a coarser bucket and finally to the default."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import __version__

FORMAT_VERSION = 1
DATA = Path(__file__).parent / "data"
SHIPPED = DATA / "predictions.json"
# the schema lives in docs/; wheels carry a copy in orch/data/ (see pyproject.toml)
SCHEMA_PATHS = (DATA / "predictions.schema.json",
                Path(__file__).resolve().parents[2] / "docs" / "predictions.schema.json")
WILDCARD = "*"


@dataclass(frozen=True)
class Bucket:
    key: dict[str, str | None]
    stats: dict[str, Any]

    def matches(self, query: dict[str, str | None]) -> bool:
        return all(v == WILDCARD or query.get(f) == v for f, v in self.key.items())

    @property
    def specificity(self) -> int:
        return sum(v != WILDCARD for v in self.key.values())


@dataclass(frozen=True)
class Bundle:
    path: str
    generated_at: str
    trainer_commit: str
    k: float  # history weight n / (n + k); a bucket may set its own
    buckets: tuple[Bucket, ...]
    default: dict[str, Any]

    def lookup(self, query: dict[str, str | None]) -> tuple[dict[str, Any], dict | None]:
        """(stats, matched key), or (default stats, None) when no bucket matches."""
        hits = [b for b in self.buckets if b.matches(query)]
        if not hits:
            return self.default, None
        best = max(hits, key=lambda b: (b.specificity, b.stats.get("n", 0)))  # first on ties
        return best.stats, best.key

    def describe(self) -> dict[str, str]:
        return {"source": "bundled", "path": self.path, "generated_at": self.generated_at,
                "trainer_commit": self.trainer_commit, "k": self.k}


class Invalid(ValueError):
    pass


def _version(s: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in s.split("."))
    except ValueError:
        raise Invalid(f"unreadable version {s!r}") from None


def _check(value: Any, schema: dict, root: dict, where: str) -> None:
    """The subset of JSON Schema that predictions.schema.json uses."""
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[1]]
    for sub in schema.get("allOf", []):
        _check(value, sub, root, where)
    types = schema.get("type")
    if types:
        names = types if isinstance(types, list) else [types]
        py = {"object": dict, "array": list, "string": str, "null": type(None),
              "integer": int, "number": (int, float), "boolean": bool}
        ok = any(isinstance(value, py[t]) and not (t in ("integer", "number")
                                                   and isinstance(value, bool)) for t in names)
        if not ok:
            raise Invalid(f"{where}: expected {'/'.join(names)}")
    if "enum" in schema and value not in schema["enum"]:
        raise Invalid(f"{where}: {value!r} is not one of {schema['enum']}")
    if "const" in schema and value != schema["const"]:
        raise Invalid(f"{where}: must be {schema['const']!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise Invalid(f"{where}: below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise Invalid(f"{where}: above {schema['maximum']}")
    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                raise Invalid(f"{where}: missing {name!r}")
        props = schema.get("properties", {})
        for name, v in value.items():
            if name in props:
                _check(v, props[name], root, f"{where}.{name}")
            elif schema.get("additionalProperties") is False:
                raise Invalid(f"{where}: unknown field {name!r}")
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            _check(v, schema["items"], root, f"{where}[{i}]")


def _schema() -> dict:
    for p in SCHEMA_PATHS:
        if p.is_file():
            return json.loads(p.read_text())
    raise Invalid("predictions.schema.json not found")


def parse(data: Any, path: str = "<data>") -> Bundle:
    """Validate a loaded predictions file; raises Invalid with the reason."""
    if not isinstance(data, dict):
        raise Invalid("not a JSON object")
    if data.get("format_version") != FORMAT_VERSION:
        raise Invalid(f"unsupported format_version {data.get('format_version')!r} "
                      f"(this orch reads {FORMAT_VERSION})")
    schema = _schema()
    _check(data, schema, schema, "$")
    if _version(data["min_orch_version"]) > _version(__version__):
        raise Invalid(f"needs orch {data['min_orch_version']}, this is {__version__}")
    buckets = [*data["buckets"], *data["fallbacks"].get("buckets", [])]
    return Bundle(path, data["generated_at"], data["trainer_commit"], data["k"],
                  tuple(Bucket(b["key"], b) for b in buckets), data["fallbacks"]["default"])


_warned: set[str] = set()


@lru_cache(maxsize=None)
def _load(path: str) -> tuple[Bundle | None, str | None]:
    try:
        data = json.loads(Path(path).read_text())
        return parse(data, path), None
    except FileNotFoundError:
        reason = "file not found"
    except (OSError, json.JSONDecodeError) as exc:
        reason = f"unreadable: {exc}"
    except Invalid as exc:
        reason = str(exc)
    return None, f"predictions {path} not used ({reason}); using the hardcoded priors"


def load(setting: str | None) -> tuple[Bundle | None, str | None]:
    """(bundle or None, warning). `setting` is None for the shipped file, "off", or a path.
    Each file is read once per process and its warning is returned only the first time."""
    if setting == "off":
        return None, None
    path = str(Path(setting).expanduser()) if setting else str(SHIPPED)
    bundle, warning = _load(path)
    if warning and path not in _warned:
        _warned.add(path)
        return None, warning
    return bundle, None
