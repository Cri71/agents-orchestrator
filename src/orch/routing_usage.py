"""Read-only, run-scoped model usage and routing diagnostics."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

from .execution_facts import KEY, identifier, mapping
from .requested_evidence import context_failure
from .store import file_identity


def _profile(backend=None, model=None, effort=None):
    if backend is None and model is None and effort is None:
        return None
    return {"backend": backend, "model": model, "effort": effort}


def _json(value):
    try:
        return json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}


def _valid_count(value):
    return value if type(value) is int and value >= 0 else None


def _attempt(row):
    result = _json(row["result_json"])
    facts = mapping(result.get(KEY))
    process = mapping(facts.get("process"))
    request = mapping(facts.get("codex_request"))
    usage = mapping(facts.get("usage"))
    identity = mapping(facts.get("identity"))
    requested = _profile(row["backend"], row["model"], row["effort"])
    confirmed_raw = mapping(request.get("locally_confirmed"))
    asked_raw = mapping(request.get("requested"))
    cli_version = mapping(facts.get("context")).get("cli_version_probe")
    invalidated = context_failure(row["retry_reason"])
    confirmed = (not invalidated and row["backend"] == "codex"
                 and request.get("authentication") in ("subscription", "api-key")
                 and request.get("status") == "ok" and request.get("evidence_level") == "request_verified"
                 and isinstance(cli_version, str) and bool(cli_version) and process.get("started") is True
                 and process.get("status") == "ok" and not request.get("context_changes")
                 and asked_raw == confirmed_raw == {"model": row["model"], "effort": row["effort"]}
                 and identifier(confirmed_raw.get("model")) and identifier(confirmed_raw.get("effort")))
    locally_confirmed = _profile(row["backend"], confirmed_raw.get("model"), confirmed_raw.get("effort")) if confirmed else None
    started = process.get("started")
    # Stream/runtime identity is direct evidence only when singular and conflict-free.
    sources = set(identity.get("model_sources") or ())
    direct_sources = {"claude_assistant", "claude_result_model_usage", "codex_turn_completed", "codex_rollout"}
    direct_model = (identity.get("model") if started is not False and facts.get("version") == 1
                    and not identity.get("model_conflict") and sources & direct_sources
                    and identifier(identity.get("model")) else None)
    direct_effort = (identity.get("effort") if direct_model and not identity.get("effort_conflict")
                     and identifier(identity.get("effort")) else None)
    provider_served = _profile(row["backend"], direct_model, direct_effort) if direct_model else None
    actual_profile = provider_served
    status = process.get("status") or row["status"]
    timing = ("missing" if started is False else "censored" if row["finished_at"] is None or status in
              ("timeout", "stalled", "cancelled", "interrupted") else
              "measured" if row["wall_ms"] is not None else "missing")
    input_tokens = _valid_count(usage.get("input_tokens")) if started is not False else None
    cached_tokens = _valid_count(usage.get("cache_read_tokens")) if started is not False else None
    output_tokens = _valid_count(usage.get("output_tokens")) if started is not False else None
    # Historical counters remain useful when no portable fact is available.
    if started is not False and input_tokens is None and row["input_tokens"] is not None:
        input_tokens = _valid_count(row["input_tokens"])
    if started is not False and cached_tokens is None and row["cache_read_tokens"] is not None:
        cached_tokens = _valid_count(row["cache_read_tokens"])
    if started is not False and output_tokens is None and row["output_tokens"] is not None:
        output_tokens = _valid_count(row["output_tokens"])
    cost = request.get("api_equivalent_usd") if (not invalidated and locally_confirmed is not None
             and usage.get("status") == "complete") else None
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
        cost = None
    return {
        "attempt_id": row["id"], "task_id": row["task_id"], "task_key": row["task_key"],
        "role": row["role"], "attempt_no": row["attempt_no"], "requested": requested,
        "locally_confirmed": locally_confirmed, "provider_served": provider_served,
        "runtime_contract": (facts.get("runtime_contract") or request.get("runtime_contract")
                             or mapping(facts.get("context")).get("runtime_contract")),
        "actual_profile": actual_profile, "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens, "output_tokens": output_tokens,
        "wall_ms": None if started is False else row["wall_ms"], "timing": timing, "api_equivalent_usd": cost,
        "retry_reason": row["retry_reason"], "exit_code": row["exit_code"],
        "operational_outcome": status, "routing_decision_id": row["routing_decision_id"],
        "_started": started,
    }


def _decision(store, decision_id):
    raw = store.routing_decision(decision_id)
    if raw is None:
        return None
    baseline = mapping(raw.get("recommendation"))
    baseline = _profile(baseline.get("backend"), baseline.get("model"), baseline.get("effort")) if baseline else None
    actual = (raw.get("actual") or {})
    actual_profile = _profile(actual.get("backend"), actual.get("model"), actual.get("effort")) if actual else None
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
            "baseline_profile": baseline, "actual_profile": actual_profile,
            "alternatives": alternatives, "selection_reason": raw.get("reason"),
            "exploration_mode": ("controlled_live" if live else "shadow" if shadow else raw.get("router_mode")),
            "proposal_propensity": (live.get("proposal_propensity") if live else
                                    shadow_proposal.get("proposal_propensity")),
            "actual_action_propensity": (outcome.get("actual_action_propensity") if live else
                                         shadow.get("actual_action_propensity")),
            "_attempt_id": (actual or {}).get("attempt_id")}


def _acceptance(store, evidence_store, run_id, marker):
    unknown = {"functional": None, "integrity": None}
    if evidence_store is None or not isinstance(marker, dict):
        return unknown
    source, uid, mode = marker.get("source"), marker.get("uid"), marker.get("mode")
    if not source or not uid or mode not in ("observational", "controlled", "synthetic"):
        return unknown
    from . import evidence_collection as collection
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
        if attempt.get("_started") is False:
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
        summary = {"invocations": len(rows), "resources": resources}
        if key == "by_profile":
            result.append({"profile": json.loads(group), **summary})
        else:
            result[group] = summary
    return result


def report(store, run_id, *, evidence_store=None, store_path: Path | None = None):
    run = store.run(run_id)
    if run is None:
        raise ValueError(f"run {run_id} not found")
    marker = mapping(_json(run["config_json"]).get("_evidence_collection"))
    attempts = [_attempt(row) for row in store.attempts(run_id)]
    decision_ids = [r[0] for r in store.conn.execute(
        "SELECT id FROM routing_decisions WHERE run_id=? ORDER BY sequence_no", (run_id,))] if store.schema_version() >= 4 else []
    decisions = [item for item in (_decision(store, ident) for ident in decision_ids) if item]
    # A proposal without an invocation remains a decision only; it never enters usage totals.
    for item in decisions:
        item.pop("_attempt_id", None)
    identity = file_identity(store_path) if store_path is not None else None
    return {"run_id": run_id, "execution_uid": marker.get("uid"),
            "store_identity": {"device": identity[0], "inode": identity[1]} if identity else None,
            "attempts": [{k: v for k, v in item.items() if not k.startswith("_")} for item in attempts],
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
        lines.append(f"{role}: {summary['invocations']} invocation(s)")
        for name, value in summary["resources"].items():
            lines.append(f"  {name}: {value['total'] if value['total'] is not None else 'unknown'} "
                         f"({value['coverage']['measured']}/{summary['invocations']} measured)")
    acceptance = report["independent_acceptance"]
    lines.append(f"Independent acceptance: functional={acceptance['functional'] or 'unknown'}, "
                 f"integrity={acceptance['integrity'] or 'unknown'}")
    return "\n".join(lines)
