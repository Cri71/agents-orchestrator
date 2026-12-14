"""Read-only, run-scoped model usage and routing diagnostics."""

from __future__ import annotations

import json
import math
import signal
from collections import defaultdict
from pathlib import Path

from .evidence_collection import _attempt as project_attempt
from .evidence_collection import symbol
from .execution_facts import KEY, VERSION, mapping
from .store import SCHEMA_VERSION, file_identity


def _profile(backend=None, model=None, effort=None):
    if backend is None and model is None and effort is None:
        return None
    return {"backend": backend, "model": model, "effort": effort}


def _json(value):
    try:
        return mapping(json.loads(value or "{}"))
    except (ValueError, TypeError):
        return {}


def _valid_count(value):
    return value if type(value) is int and value >= 0 else None


def _launcher_termination(facts, code):
    process = mapping(facts.get("process"))
    if facts.get("version") != VERSION or process.get("source") != "monotonic_subprocess_boundary":
        return "unknown"
    cause = process.get("termination")
    status = process.get("status")
    if process.get("started") is not True:
        failed = process.get("started") is False and status == "spawn_failed" and code is None
        return cause if failed and cause in ("launch_failed", "unavailable") else "unknown"
    if status in ("timeout", "stalled", "cancelled"):
        expected = "cancelled" if status == "cancelled" else "timeout"
        return expected if cause == expected else "unknown"
    if cause == "supervisor_terminated" and status == "failed" and code == -getattr(signal, "SIGKILL", 9):
        return cause
    if (type(code) is int and status in ("ok", "failed") and (status != "ok" or code == 0)
            and ((cause == "exit" and code >= 0) or (cause == "signal" and code < 0))):
        return cause
    return "unknown"


def _attempt(row, auth=None):
    row = dict(row)
    # These columns are optional in pre-v4 and unversioned execution Stores.
    for column in ("routing_decision_id", "queue_wait_ms", "cost_source"):
        row.setdefault(column, None)
    projection = project_attempt(row, (), auth)
    facts = mapping(_json(row["result_json"]).get(KEY))
    request = mapping(facts.get("codex_request"))
    identity = mapping(facts.get("identity"))
    started = projection["started"]
    started = started if type(started) is bool else None
    requested = projection["requested"]
    locally_confirmed = projection["confirmed"]
    sources = {
        "codex": {"codex_turn_completed"},
        "claude": {"claude_assistant", "claude_result_model_usage"},
    }.get(row["backend"], set())
    direct_model = None
    direct_effort = None
    if started is True and facts.get("version") == VERSION:
        if sources.intersection(identity.get("model_sources") or ()) and not identity.get("model_conflict"):
            direct_model = symbol(identity.get("model"))
        if direct_model and sources.intersection(identity.get("effort_sources") or ()) and not identity.get("effort_conflict"):
            direct_effort = symbol(identity.get("effort"))
    provider_served = _profile(row["backend"], direct_model, direct_effort) if direct_model else None
    actual_profile = (provider_served or locally_confirmed or requested) if started is True else None
    status = projection["process_status"] or row["status"]
    timing = "missing" if started is False or projection["timing"] == "unknown" else projection["timing"]
    usage = projection["tokens"]
    usage_status = projection["usage_status"]
    counters = {key: None for key in ("input_tokens", "cache_read_tokens", "output_tokens")}
    if started is not False and usage_status not in ("ambiguous", "missing"):
        for key in counters:
            value = usage.get(key)
            if value is None and usage_status == "partial":
                value = projection["partial_token_subtotals"].get(key)
            # Unsettled rows can contain only the defaults from start_attempt.
            if value is None and usage_status is None and row["finished_at"] is not None:
                value = row[key]
            counters[key] = _valid_count(value)
    cost = projection["api_equivalent_usd"]
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
        cost = None
    return {
        "attempt_id": row["id"], "task_id": row["task_id"], "task_key": row["task_key"],
        "role": row["role"], "attempt_no": row["attempt_no"], "requested": requested,
        "locally_confirmed": locally_confirmed, "provider_served": provider_served,
        "runtime_contract": (facts.get("runtime_contract") or request.get("runtime_contract")
                             or mapping(facts.get("context")).get("runtime_contract")),
        "actual_profile": actual_profile, "process_started": started, "usage_status": usage_status,
        "input_tokens": counters["input_tokens"], "cached_input_tokens": counters["cache_read_tokens"],
        "output_tokens": counters["output_tokens"],
        "wall_ms": None if started is False else row["wall_ms"], "timing": timing, "api_equivalent_usd": cost,
        "retry_reason": row["retry_reason"], "exit_code": row["exit_code"],
        "launcher_termination": _launcher_termination(facts, row["exit_code"]),
        "operational_outcome": status, "routing_decision_id": row["routing_decision_id"],
    }


def _decision(store, decision_id, attempts):
    raw = store.routing_decision(decision_id)
    if raw is None:
        return None
    baseline = mapping(raw.get("recommendation"))
    baseline = _profile(baseline.get("backend"), baseline.get("model"), baseline.get("effort")) if baseline else None
    selected = mapping(mapping(raw.get("selection")).get("profile"))
    actual = mapping(raw.get("actual"))
    attempt = attempts.get(actual.get("attempt_id"), {})
    started = attempt.get("process_started")
    alternatives = []
    for candidate in raw.get("candidates", ()):
        profile = candidate.get("profile")
        if not isinstance(profile, dict):
            continue
        evaluation = candidate.get("constraint_evaluation")
        budget = mapping(candidate.get("budget_admission"))
        eligibility = candidate.get("eligibility")
        alternatives.append({"profile": _profile(profile.get("backend"), profile.get("model"), profile.get("effort")),
                             "admitted": eligibility == "eligible" and budget.get("status") == "admitted",
                             "eligibility": eligibility,
                             "constraint_evaluation": evaluation,
                             "admission": budget,
                             "reasons": candidate.get("reasons")})
    live = raw.get("exploration_live") or {}
    shadow = raw.get("exploration_shadow") or {}
    shadow_proposal = mapping(shadow.get("proposal"))
    outcome = mapping(actual.get("exploration_outcome"))
    return {"decision_id": raw["id"], "role": raw["role"], "task_id": raw["task_id"],
            "baseline_profile": baseline, "selected_profile": _profile(
                selected.get("backend"), selected.get("model"), selected.get("effort")),
            "actual_profile": attempt.get("actual_profile"), "process_started": started,
            "alternatives": alternatives, "selection_reason": raw.get("reason"),
            "exploration_mode": ("controlled_live" if live else "shadow" if shadow else raw.get("router_mode")),
            "proposal_propensity": (live.get("proposal_propensity") if live else
                                    shadow_proposal.get("proposal_propensity")),
            "actual_action_propensity": ((outcome if live else shadow).get("actual_action_propensity")
                                         if started is True else None)}


def _acceptance(store, evidence_store, run_id, marker):
    unknown = {"functional": None, "integrity": None}
    if evidence_store is None or not isinstance(marker, dict):
        return unknown
    source, uid, mode = marker.get("source"), marker.get("uid"), marker.get("mode")
    if not source or not uid or mode not in ("observational", "controlled", "synthetic"):
        return unknown
    from . import evidence_db

    conn = evidence_store.conn
    evidence_db.require_schema(conn)
    # The sealed envelope ID is stable across imports; local_run_id is optional
    # and numeric run IDs are local to one Store.
    from .calibration import digest
    identity = digest([mode, source, uid])
    rows = conn.execute("SELECT * FROM evidence_observations WHERE id=?", (identity,)).fetchall()
    if not rows:
        return unknown
    verdicts = []
    for row in rows:
        doc = evidence_db._load_observation(row)
        if (doc["id"] != identity or doc["source"] != source or doc["uid"] != uid
                or doc["provenance"] != mode):
            continue
        # When this observation carries a native execution projection, prove
        # that projection against the current marker and execution facts.
        if doc.get("record") is not None and evidence_db.native_link(store, doc) != run_id:
            continue
        labels = evidence_db._labels(conn, doc)
        if any(not evidence_db._compatible_label(a, b) for i, a in enumerate(labels) for b in labels[i + 1:]):
            return unknown
        for label in labels:
            if label["provenance"] != "independent_attestation":
                continue
            verdicts.append(label)
    if not verdicts:
        return unknown
    label = evidence_db.preferred_label(verdicts)
    if label is None:
        return unknown
    result = label["result"]
    verdict = result["verdict"]
    functional = ("pass" if verdict == "functional_pass" else "fail" if verdict == "functional_failure" else None)
    integrity = ("pass" if result.get("integrity") is True else "fail" if result.get("integrity") is False
                 or verdict == "integrity_failure" else None)
    return {"functional": functional, "integrity": integrity}


def _summaries(attempts, key):
    groups = defaultdict(list)
    for attempt in attempts:
        if attempt["process_started"] is False:
            continue
        if key == "by_profile":
            identity = attempt.get("actual_profile")
            group = json.dumps(identity, sort_keys=True, separators=(",", ":")) if identity is not None else "null"
        else:
            group = attempt["role"]
        groups[group].append(attempt)
    result = [] if key == "by_profile" else {}
    for group, rows in sorted(groups.items()):
        resources = {}
        for field in ("input_tokens", "cached_input_tokens", "output_tokens", "wall_ms", "api_equivalent_usd"):
            values = [r[field] for r in rows if r[field] is not None and (field != "wall_ms" or r["timing"] == "measured")]
            resources[field] = {"total": sum(values) if values else None,
                                "coverage": {"measured": len(values), "missing": len(rows) - len(values)}}
        summary = {"invocations": sum(row["process_started"] is True for row in rows),
                   "unknown_starts": sum(row["process_started"] is None for row in rows), "resources": resources}
        if key == "by_profile":
            result.append({"profile": json.loads(group), **summary})
        else:
            result[group] = summary
    return result


def report(store, run_id, *, evidence_store=None, store_path: Path | None = None):
    schema = store.schema_version()
    if not 0 <= schema <= SCHEMA_VERSION:
        raise ValueError(f"unsupported execution Store schema {schema}")
    run = store.run(run_id)
    if run is None:
        raise ValueError(f"run {run_id} not found")
    config = _json(run["config_json"])
    marker = mapping(config.get("_evidence_collection"))
    attempts = [_attempt(row, config.get("codex_auth")) for row in store.attempts(run_id)]
    by_id = {attempt["attempt_id"]: attempt for attempt in attempts}
    decision_ids = [r[0] for r in store.conn.execute(
        "SELECT id FROM routing_decisions WHERE run_id=? ORDER BY sequence_no", (run_id,))] if schema >= 4 else []
    decisions = [item for item in (_decision(store, ident, by_id) for ident in decision_ids) if item]
    identity = file_identity(store_path) if store_path is not None else None
    return {"run_id": run_id, "execution_uid": marker.get("uid"),
            "store_identity": {"device": identity[0], "inode": identity[1]} if identity else None,
            "attempts": attempts,
            "decisions": decisions, "by_role": _summaries(attempts, "role"),
            "by_profile": _summaries(attempts, "by_profile"),
            "independent_acceptance": _acceptance(store, evidence_store, run_id, marker),
            "missing_data": {"provider_served": sum(item["provider_served"] is None for item in attempts),
                             "usage": sum(any(item[k] is None for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
                                          for item in attempts),
                             "api_equivalent_usd": sum(item["api_equivalent_usd"] is None for item in attempts)}}


def human(report):
    lines = [f"Run {report['run_id']} model usage", f"Attempts: {len(report['attempts'])}; routing decisions: {len(report['decisions'])}"]
    for role, summary in report["by_role"].items():
        lines.append(f"{role}: {summary['invocations']} confirmed invocation(s), "
                     f"{summary['unknown_starts']} unknown start(s)")
        for name, value in summary["resources"].items():
            lines.append(f"  {name}: {value['total'] if value['total'] is not None else 'unknown'} "
                         f"({value['coverage']['measured']}/"
                         f"{value['coverage']['measured'] + value['coverage']['missing']} measured)")
    acceptance = report["independent_acceptance"]
    lines.append(f"Independent acceptance: functional={acceptance['functional'] or 'unknown'}, "
                 f"integrity={acceptance['integrity'] or 'unknown'}")
    return "\n".join(lines)
