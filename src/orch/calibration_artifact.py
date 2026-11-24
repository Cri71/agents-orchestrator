"""Versioned offline artifacts and exclusive publication."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from jsonschema import Draft202012Validator

from . import __version__, gitutil
from .calibration import (
    FIXED,
    FORMAT,
    METHOD_VERSION,
    Policy,
    analyze,
    canonical,
    collect,
    digest,
    snapshot_fingerprint,
)

SCHEMA_NAME = "calibration.schema.json"
DEFAULT_POLICY = Policy()


def build(store, filters, *, cutoff: float, until: float | None, level: str = "exact",
          benchmark_pool: bool = False, policy: Policy = DEFAULT_POLICY, data_kind: str = "historical",
          created_at: str | None = None) -> dict:
    if data_kind not in ("synthetic", "historical"):
        raise ValueError("invalid data kind")
    policy.validate()
    data = collect(store, filters, cutoff, until, level)
    analysis = analyze(data, cutoff=cutoff, until=until, level=level,
                       benchmark_pool=benchmark_pool, policy=policy)
    return assemble(data, analysis, filters, cutoff=cutoff, until=until, level=level,
                    benchmark_pool=benchmark_pool, policy=policy, data_kind=data_kind,
                    created_at=created_at)


def assemble(data, analysis, filters, *, cutoff, until, level, benchmark_pool, policy,
             data_kind, created_at=None) -> dict:
    result = {
        "format_version": FORMAT, "method_version": METHOD_VERSION,
        "kind": "backtest" if until is not None else "calibration",
        "evidence_kind": data_kind,
        "orch": {"version": __version__, "revision": gitutil.orch_commit()},
        "evidence_source": {"schema_version": data["schema_version"],
                            "snapshot_sha256": snapshot_fingerprint(data),
                            "fingerprint_method": "canonical_filtered_and_family_evidence_v2"},
        "window": {"since": filters.since, "cutoff": cutoff, "until": until,
                   "time_basis": "UTC Unix seconds; exclusive availability deadlines"},
        "cohort_definition": {"level": level, "benchmark_suite_pooling": benchmark_pool,
                              "filters": filters.parameters()},
        "policy": {
            "thresholds": asdict(policy), "fixed_baselines": FIXED,
            "training": "run and all recorded evidence available strictly before cutoff",
            "evaluation": "runs created at or after cutoff with evidence available strictly before until",
            "unit_selection": "aligned worker run or earliest run per linked benchmark case family",
            "family_linkage": "model-independent metadata available before each boundary",
            "validation": "frozen forecast evaluated only on matched case families for readiness",
            "exclusions": "analysis-time operator veto, late or unfinished run, repeated holdout families",
            "intervals": {"binary": "Wilson score", "latency_and_cost_quantiles": "DKW",
                          "matched_difference": "paired Hoeffding",
                          "cost_per_success": "paired delta method"},
            "forecast": "empirical training prevalence and nearest-rank medians",
        },
        "analysis": analysis,
    }
    return {**result, "created_at": created_at or datetime.now(timezone.utc).isoformat(),
            "analysis_sha256": digest(result)}


def _schema() -> dict:
    for path in (Path(__file__).with_name("data") / SCHEMA_NAME,
                 Path(__file__).resolve().parents[2] / "docs" / SCHEMA_NAME):
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise ValueError("calibration artifact schema unavailable")


def validate(artifact: dict) -> None:
    """Check the versioned envelope and deterministic analysis hash."""
    validator = Draft202012Validator(_schema(), format_checker=Draft202012Validator.FORMAT_CHECKER)
    if error := next(validator.iter_errors(artifact), None):
        field = ".".join(map(str, error.absolute_path)) or "artifact"
        raise ValueError(f"invalid calibration artifact field {field}")
    created = datetime.fromisoformat(artifact["created_at"].replace("Z", "+00:00"))
    if created.tzinfo is None:
        raise ValueError("calibration timestamp requires a time zone")
    window = artifact["window"]
    if ((window["since"] is not None and not window["since"] < window["cutoff"])
            or (window["until"] is not None and not window["cutoff"] < window["until"])):
        raise ValueError("invalid calibration artifact time window")
    contents = {key: value for key, value in artifact.items()
                if key not in ("analysis_sha256", "created_at")}
    if digest(contents) != artifact["analysis_sha256"]:
        raise ValueError("calibration analysis hash mismatch")


def save(output: Path, artifact: dict) -> None:
    """Publish a complete file without overwriting an existing path."""
    validate(artifact)
    with NamedTemporaryFile(dir=output.parent, prefix=".orch-calibration-", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(canonical(artifact) + b"\n")
            file.flush()
            os.fsync(file.fileno())
            os.link(temporary, output)
        finally:
            temporary.unlink()


def load(path: Path, *, max_bytes: int | None = None) -> dict:
    if max_bytes is None:
        raw = path.read_text(encoding="utf-8")
    else:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("calibration must be a regular file")
            content = stream.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ValueError("calibration exceeds size limit")
        raw = content.decode("utf-8")
    data = json.loads(raw)
    validate(data)
    return data
