"""Read-only, coverage-aware model evidence from the execution database."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, localcontext
from itertools import pairwise
from math import ceil, isfinite
from typing import TYPE_CHECKING

from .evidence_cost import CostSummary, cost_evidence
from .execution_facts import TOKEN_KEYS, VERSION, count, identifier, mapping
from .store import EXECUTION_SCHEMA_VERSIONS

if TYPE_CHECKING:
    from .store import Store

LEVELS = {
    "exact": (),
    "task_type": ("difficulty", "size"),
    "role": ("task_type", "difficulty", "size"),
}


@dataclass(frozen=True)
class EvidenceFilters:
    backend: str | None = None
    model: str | None = None
    requested_model: str | None = None
    model_version: str | None = None
    requested_effort: str | None = None
    observed_effort: str | None = None
    cli_version: str | None = None
    role: str | None = None
    run_id: int | None = None
    task_type: str | None = None
    difficulty: str | None = None
    size: str | None = None
    permission_profile: str | None = None
    workspace: str | None = None
    since: float | None = None
    until: float | None = None

    def parameters(self) -> dict:
        if any(x is not None and not isfinite(x) for x in (self.since, self.until)):
            raise ValueError("time bounds must be finite UTC epoch seconds")
        if self.since is not None and self.until is not None and self.since >= self.until:
            raise ValueError("--since must precede --until")
        if any(value is not None and identifier(value) is None for key, value in asdict(self).items()
               if key not in ("since", "until", "run_id")):
            raise ValueError("invalid evidence filter identifier")
        return {key: value for key, value in asdict(self).items() if value is not None}


def _json(text, default):
    try:
        return json.loads(text) if text is not None else default
    except (TypeError, ValueError):
        return default


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def _dated_id(backend: str, model: str | None) -> bool:
    if not model:
        return False
    pattern = {"claude": r"claude-.+-(\d{8})", "codex": r"gpt-.+-(\d{4}-\d{2}-\d{2})"}
    match = re.fullmatch(pattern.get(backend, r"(?!)"), model)
    if not match:
        return False
    raw = match[1].replace("-", "")
    try:
        date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
    except ValueError:
        return False
    return True


def _identity(row, cli_versions: dict, facts: dict) -> dict:
    raw = mapping(facts.get("identity"))
    recorded = mapping(facts.get("context"))
    if mapping(facts.get("codex_request")).get("evidence_level") == "request_verified":
        raw = {key: value for key, value in raw.items() if key.startswith("cli_version")}
    model = identifier(raw.get("model"))
    observed_version = identifier(raw.get("version")) if model else None
    if observed_version == model:
        observed_version = None
    version_conflict = bool(raw.get("version_conflict"))
    cli_event = identifier(raw.get("cli_version"))
    probe = identifier(recorded.get("cli_version_probe"))
    historic = cli_versions.get(row["backend"])
    conflict = bool(raw.get("cli_version_conflict") or (cli_event and probe and cli_event != probe))
    version = None if conflict else cli_event or probe or historic
    return {
        "requested_backend": identifier(row["backend"]),
        "requested_model": identifier(row["model"]),
        "requested_effort": identifier(row["effort"]),
        "observed_model": model, "observed_version": observed_version,
        "observed_effort": identifier(raw.get("effort")) if model else None,
        "legacy_reported_model": identifier(row["model_resolved"]) if not facts else None,
        "model_conflict": bool(raw.get("model_conflict")),
        "version_conflict": version_conflict,
        "effort_conflict": bool(raw.get("effort_conflict")),
        "model_sources": raw.get("model_sources", []),
        "version_sources": raw.get("version_sources", []),
        "effort_sources": raw.get("effort_sources", []),
        "version_basis": ("reported_version" if observed_version else
                          "dated_model_id" if _dated_id(row["backend"], model) else
                          "unversioned" if model else None),
        "cli_version": version, "cli_version_conflict": conflict,
        "cli_version_source": (None if version is None else
                               "stream_or_rollout" if cli_event else
                               "invocation_probe" if probe else "run_probe"),
        "read_only": recorded.get("read_only"),
        "custom_config": recorded.get("custom_config"),
    }


def _span(start, end) -> int | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start) * 1000)


def _timing(value, source: str, censored: bool = False) -> dict:
    value = count(value)
    return {"ms": value, "source": source if value is not None else None,
            "status": "missing" if value is None else "censored" if censored else "measured"}


def _check_details(rows: list) -> list[dict]:
    return [{"id": row["id"], "kind": identifier(row["kind"]),
             "protocol_component": _digest([row["kind"], row["command"]]),
             "passed": bool(row["passed"]), "concurrent_attempts": row["concurrent_attempts"],
             "timing": _timing(row["wall_ms"], "check_subprocess", (row["exit_code"] is None or row["exit_code"] < 0))}
            for row in rows]


def _expected_checks(run) -> list | None:
    configured = _json(run["expected_checks"], None)
    return configured if isinstance(configured, list) else None


def _check_pass(rows: list, expected: list | None) -> bool | None:
    if any(_check_failed(row) for row in rows):
        return False
    return True if rows and all(row["passed"] for row in rows) and expected == [
        row["command"] for row in rows] else None


def _check_failed(row) -> bool:
    return not row["passed"] and row["exit_code"] is not None and row["exit_code"] > 0


@dataclass
class Observation:
    attempt_id: int
    run_id: int
    task_id: int | None
    started_at: float
    attempt_no: int | None
    requested_and_observed: dict
    provenance: dict
    dimensions: dict
    usage: dict
    costs: dict
    timing: dict
    outcome: dict
    reasons: list[str]


def _observation(row, run, checks, snapshot, *, dimensions_for_run, cli_versions,
                 expected_checks, context_only: bool) -> Observation:
    facts = mapping(_json(row["facts"], {}))
    if facts.get("version") != VERSION:
        facts = {}
    identity = _identity(row, cli_versions, facts)
    usage = {
        **dict.fromkeys(TOKEN_KEYS), "calculated_total_tokens": None, "status": "missing",
        "source": None, "cache_in_input": row["backend"] == "codex", "from_fallback": False,
        "known_partial_subtotals": {},
    }
    if facts:
        usage.update(mapping(facts.get("usage")))
    else:
        legacy_usage = {key: row[key] for key in TOKEN_KEYS[:4] if count(row[key])}
        if legacy_usage:
            usage.update(legacy_usage, status="partial", source="legacy_attempt_counters")
    costs = cost_evidence(row, facts, identity, usage, snapshot)
    process = mapping(facts.get("process"))
    identity["executed_backend"] = identity["requested_backend"] if process.get("started") else None
    cli_status = process.get("status")
    exit_code = row["exit_code"]
    status = row["status"]
    abort = (cli_status in ("timeout", "stalled", "cancelled")
             or (exit_code is not None and exit_code < 0)
             or (not facts and status in ("timeout", "stalled", "cancelled")))
    wall_ms = process.get("wall_ms") if facts else (
        row["wall_ms"] if exit_code is not None else None)
    subprocess = _timing(wall_ms, "monotonic_subprocess_boundary" if facts
                         else "legacy_agent_wall", abort or exit_code is None)
    dimensions = {
        "backend": identity["requested_backend"], "observed_model": identity["observed_model"],
        "observed_version": identity["observed_version"], "version_basis": identity["version_basis"],
        "requested_model": identity["requested_model"], "requested_effort": identity["requested_effort"],
        "observed_effort": identity["observed_effort"], "cli_version": identity["cli_version"],
        "role": identifier(row["role"]),
    }
    if context_only:
        return Observation(row["id"], row["run_id"], row["task_id"], row["started_at"],
                           row["attempt_no"], identity, {}, dimensions, usage, costs,
                           {"subprocess": subprocess},
                           {"task_marked_done": row["task_status"] == "done",
                            "attempt_status": identifier(status)}, [])
    timing = {
        "subprocess": subprocess,
        "queue_wait": _timing(row["queue_wait_ms"], "ready_to_attempt_start"),
        "worker_span": _timing(row["execution_span_ms"], "worker_execution_boundary",
                               status in ("cancelled", "running", "timeout", "stalled")),
        "task_span": _timing(row["task_span_ms"], "task_first_start_to_final_status",
                             row["task_status"] in ("cancelled", "running")),
        "checks_and_finalisation": _timing(
            count(row["execution_span_ms"] - wall_ms)
            if row["execution_span_ms"] is not None and wall_ms is not None else None,
            "worker_span_minus_subprocess_includes_setup", abort or status == "cancelled"),
    }
    attributable = row["role"] == "worker" and run["workspace"] == "worktree" and all(
        check["concurrent_attempts"] == 0 for check in checks)
    outcome = {
        "attempt_status": identifier(status), "subprocess_status": cli_status,
        "subprocess_started": process.get("started"),
        "retry_reason": identifier(row["retry_reason"]),
        "subprocess_completed": ((exit_code is not None and exit_code >= 0 and not abort)
                                 if process.get("started") is not None or exit_code is not None else None),
        "subprocess_success": (cli_status == "ok" if cli_status and cli_status != "spawn_failed"
                               else None),
        "exit_code": exit_code,
        "task_marked_done": (row["task_status"] == "done" if row["task_status"] is not None else None),
        "task_accepted_this_attempt": (
            row["id"] == row["accepted_attempt_id"]
            if row["task_id"] is not None and row["task_status"] not in ("pending", "running")
            else None),
        "attempt_checks_passed": _check_pass(checks, expected_checks) if attributable else None,
        "attempt_checks": _check_details(checks),
        "attempt_check_attribution": ("isolated_attempt" if attributable else
                                      "uncertain" if checks else None),
        "attempt_human_score": row["human_score"],
        "reviewer_score": row["reviewer_score"], "reviewer_attempt_id": row["reviewer_attempt_id"],
        "reviewer_rework_requested": True if row["rework_source"] == "reviewer" else None,
        "reviewer_accepted": False if row["rework_source"] == "reviewer" else None,
        "excluded_by_operator": bool(row["excluded"]),
    }
    dimensions.update({
        "subrole": identifier(mapping(facts.get("context")).get("subrole")),
        "task_type": identifier(row["task_type"]),
        "difficulty": identifier(row["difficulty"]), "size": identifier(row["size"]),
        "permission_profile": dimensions_for_run["permission_profile"],
        "workspace": dimensions_for_run["workspace"],
        "invocation_workspace": ("benchmark_clone" if row["role"] == "grader" else
                                 "run_directory" if row["role"] == "planner" else
                                 dimensions_for_run["workspace"]),
        "read_only": identity["read_only"], "custom_config": identity["custom_config"],
        **{key: dimensions_for_run[key] for key in ("topology", "mode", "router",
            "execution_protocol", "orch_version", "stall_timeout_seconds")},
        "eligibility": "descriptive_only",
    })
    reasons = []
    if not identity["observed_model"]:
        reasons.append("missing_observed_model")
    if not facts:
        reasons.append("legacy_provenance_incomplete")
    if process.get("started") is False:
        reasons.append("subprocess_not_started")
    if identity["model_conflict"]:
        reasons.append("conflicting_observed_models")
    if (identity["observed_model"] and identity["requested_model"]
            and identity["observed_model"] != identity["requested_model"]):
        reasons.append("requested_observed_model_difference")
    if identity["version_conflict"]:
        reasons.append("conflicting_model_versions")
    if identity["version_basis"] == "unversioned":
        reasons.extend(("unversioned_model_identity", "possible_moving_alias"))
    if not identity["observed_effort"]:
        reasons.append("unknown_observed_effort")
    if identity["effort_conflict"]:
        reasons.append("conflicting_observed_efforts")
    if identity["model_sources"] == ["codex_rollout"]:
        reasons.append("model_identity_from_rollout")
    if not identity["cli_version"] or identity["cli_version_conflict"]:
        reasons.append("unknown_or_conflicting_cli_version")
    if (any(dimensions[key] is None for key in ("workspace", "permission_profile", "read_only",
                                               "execution_protocol", "topology", "mode", "orch_version"))
            or identity["custom_config"] is not False):
        reasons.append("unverified_execution_environment")
    if all(name not in reasons for name in (
        "missing_observed_model", "conflicting_observed_models", "conflicting_model_versions",
        "unversioned_model_identity", "unknown_observed_effort", "conflicting_observed_efforts",
        "unknown_or_conflicting_cli_version", "unverified_execution_environment",
        "model_identity_from_rollout",
    )) and not outcome["excluded_by_operator"]:
        dimensions["eligibility"] = "potentially_comparable"
    if usage["status"] != "complete":
        reasons.append("tokens_" + usage["status"])
    if usage["from_fallback"]:
        reasons.append("tokens_from_fallback_logs")
    if costs["actual_billed"] is None:
        reasons.append("verified_billing_unavailable")
    if mapping(facts.get("cli_reported_cost")).get("ambiguous"):
        reasons.append("conflicting_cli_reported_cost")
    estimates = [costs[key] for key in ("token_estimate", "api_list_estimate") if costs[key]]
    if not costs["cli_reported"]:
        reasons.append("estimated_cost" if any(e["amount"] is not None for e in estimates)
                       else "unknown_cost")
    if any(not estimate["complete"] for estimate in estimates):
        reasons.append("incomplete_cost_components")
    if timing["subprocess"]["status"] != "measured":
        reasons.append("subprocess_duration_" + timing["subprocess"]["status"])
    if outcome["attempt_check_attribution"] == "uncertain":
        reasons.append("uncertain_check_attribution")
    if outcome["excluded_by_operator"]:
        reasons.append("operator_excluded_attempt")
    provenance = {
        "facts_version": facts.get("version"), "registry_snapshot_id": run["registry_snapshot_id"],
        "registry_snapshot_hash": snapshot.get("content_hash"),
        "routing_decision_id": row["routing_decision_id"], "role": dimensions["role"],
    }
    return Observation(row["id"], row["run_id"], row["task_id"], row["started_at"],
                       row["attempt_no"], identity, provenance, dimensions, usage, costs,
                       timing, outcome, reasons)


def _verification(run, checks, bench, grader, expected) -> dict:
    final = [c for c in checks if c["kind"] != "hidden"]
    final_passed = _check_pass(final, expected)
    bench_labels = [{
        "id": item["id"], "case_identity": _digest([item["suite"], item["case_id"]]),
        "case_hash": identifier(item["case_hash"]), "hidden_hash": identifier(item["hidden_hash"]),
        "grader_profile": identifier(item["grader_profile"]),
        "prompts_hash": identifier(item["prompts_hash"]),
        "passed": None if item["passed"] is None else bool(item["passed"]), "score": item["score"],
    } for item in bench]
    hidden = [c for c in checks if c["kind"] == "hidden"]
    hidden_failed = any(_check_failed(c) for c in hidden)
    hidden_interrupted = any(not c["passed"] and not _check_failed(c) for c in hidden)
    benchmark_expected = run["bench_id"] is not None or bool(bench_labels or hidden)
    bench_passed = None
    if hidden_failed:
        bench_passed = False
    elif not hidden_interrupted and bench_labels:
        if any(label["passed"] is False for label in bench_labels):
            bench_passed = False
        elif all(label["passed"] is True for label in bench_labels):
            bench_passed = True
    confirmed = bench_passed is True if benchmark_expected else final_passed is True
    verified = (False if False in (final_passed, bench_passed) else
                run["status"] == "done" if confirmed and run["finished_at"] is not None
                and run["status"] != "cancelled" else None)
    protocol = {
        "deterministic_checks": _digest(expected) if expected else None,
        "historical_final_check_protocol": (
            _digest([c["command"] for c in final]) if expected is None and final else None),
        "check_base_commit": identifier(run["base_commit"]) if final or expected else None,
        "required_attempt_checks": run["require_checks"],
        "timeout_seconds": run["timeout"],
        "cases": [
            {key: label[key] for key in ("case_identity", "case_hash", "hidden_hash",
                                         "grader_profile", "prompts_hash")} for label in bench_labels],
        "grader_execution": grader,
        **({"unlinked_hidden_checks": _digest([c["command"] for c in hidden])}
           if hidden and not bench_labels else {}),
    }
    provenance_complete = (
        verified is not None
        and (not final or protocol["check_base_commit"] is not None)
        and (not benchmark_expected or bool(bench_labels))
        and all(label["case_hash"] is not None for label in bench_labels)
        and all(all(execution[key] is not None for key in
                    ("observed_model", "version_basis", "observed_effort", "cli_version"))
                and execution["version_basis"] != "unversioned" for execution in grader)
    )
    return {
        "protocol": protocol, "protocol_id": _digest(protocol),
        "provenance_complete": provenance_complete,
        "hidden_check_failure_observed": hidden_failed if hidden else None,
        "verified_success": verified, "final_checks_passed": final_passed,
        "independent_evaluation_passed": bench_passed,
        "checks": _check_details(checks), "bench": bench_labels,
    }


def _by_run(data: list) -> dict:
    result = defaultdict(list)
    for item in data:
        result[item["run_id"]].append(item)
    return result


def _run_record(run, observations, rows, verification, expected_checks) -> dict:
    workers = [(obs, row) for obs, row in zip(observations, rows) if row["role"] == "worker"]
    reviews = [o for o in observations if o.dimensions["role"] == "reviewer"]
    required = run["router"] == "rules" and bool(run["review_enabled"])
    entered = bool(run["review_started_at"] is not None or reviews or run["status"] == "reviewing")
    cancelled = run["status"] == "cancelled"
    eligible = entered or any(o.outcome["task_marked_done"] for o, _ in workers)
    review_failed = (not any(o.outcome["attempt_status"] == "ok" for o in reviews)
                     if required and entered and run["finished_at"] is not None and not cancelled
                     else None)
    by_task: dict = defaultdict(list)
    for obs, row in workers:
        by_task[obs.task_id if obs.task_id is not None else ("attempt", obs.attempt_id)].append(row)
    delays = []
    for attempts in by_task.values():
        attempts.sort(key=lambda a: (a["started_at"], a["id"]))
        delays.extend(_timing(_span(previous["execution_finished_at"], following["started_at"]),
                              "previous_worker_finish_to_retry_dispatch")
                      for previous, following in pairwise(attempts))
    retry_count = sum(len(items) - 1 for items in by_task.values())
    check_times = [c["timing"] for c in verification["checks"] if c["kind"] != "hidden"]
    check_timing = _timing(sum(t["ms"] for t in check_times if t["ms"] is not None)
                           if any(t["ms"] is not None for t in check_times) else None,
                           "run_final_check_subprocesses",
                           any(t["status"] != "measured" for t in check_times)
                           or (bool(expected_checks) and len(check_times) != len(expected_checks)))
    return {
        "run_id": run["id"], "status": identifier(run["status"]),
        "run_human_score": run["human_score"], "verification": verification,
        "retry_count": retry_count, "retry_delays": delays,
        "review": {"required": required if run["review_enabled"] is not None else None,
                   "eligible": eligible, "entered": entered, "invocations": len(reviews),
                   "mandatory_failure": review_failed,
                   "phase_duration": _timing(_span(run["review_started_at"], run["review_finished_at"]),
                                             "run_review_phase_boundary", cancelled),
                   "subprocess_durations": [o.timing["subprocess"] for o in reviews]},
        "final_checks_duration": check_timing,
        "end_to_end": _timing(_span(run["created_at"], run["finished_at"]),
                             "run_created_to_finished", cancelled),
        "execution_makespan": _timing(_span(run["execution_started_at"], run["execution_finished_at"]),
                                      "run_execution_boundary", run["execution_complete"] == 0
                                      or (run["execution_complete"] is None
                                          and (cancelled or run["status"] == "failed"))),
        "attempt_ids": [obs.attempt_id for obs in observations],
        "worker_attempt_ids": [obs.attempt_id for obs, _ in workers],
        "worker_profile_count": len({
            tuple(obs.dimensions[key] for key in (
                "backend", "observed_model", "observed_version", "requested_model",
                "requested_effort", "observed_effort", "cli_version"))
            for obs, _ in workers}),
    }


def distribution(samples, *, decimal: bool = False) -> dict:
    values = sorted(samples)
    n = len(values)
    quantiles = {f"p{p}": values[ceil(n * p / 100) - 1] if n else None for p in (50, 90, 95)}
    if decimal and n:
        quantiles = {key: str(value) for key, value in quantiles.items()}
    return {"n": n, **quantiles}


def _duration_stats(timings) -> dict:
    timings = list(timings)
    coverage = Counter(o["status"] for o in timings)
    values = [o["ms"] for o in timings if o["status"] == "measured"]
    return {**distribution(values), "coverage": dict(coverage),
            "sources": dict(Counter(o["source"] for o in timings if o["source"]))}


def _rate(values) -> dict:
    values = list(values)
    known = sum(value is not None for value in values)
    positive = sum(value is True for value in values)
    return {"positive": positive, "known": known, "unknown": len(values) - known,
            "rate": positive / known if known else None}


def _quality(values) -> dict:
    return {**distribution(v for v in values if v is not None),
            "missing": sum(v is None for v in values)}


def _execution_cost(observations) -> tuple[CostSummary, CostSummary]:
    all_costs, without_review = CostSummary(), CostSummary()
    for obs in observations:
        role = obs.dimensions["role"]
        if role != "grader":
            all_costs.add(obs.costs)
            if role != "reviewer":
                without_review.add(obs.costs)
    return all_costs, without_review


def _run_costs(cost_by_run, runs) -> dict:
    all_costs = CostSummary()
    without_review = CostSummary()
    complete_runs = 0
    scope_closed = True
    verified_cost: dict = defaultdict(Decimal)
    labeled = complete_labeled = successes = 0
    for run in runs:
        subtotal, subtotal_no_review, totals, closed = cost_by_run[run["run_id"]]
        scope_closed &= closed
        run_cost_complete = closed and subtotal.complete
        all_costs.merge(subtotal)
        without_review.merge(subtotal_no_review)
        complete_runs += run_cost_complete
        verified = run["verification"]["verified_success"]
        if verified is not None:
            labeled += 1
            successes += verified
            if run_cost_complete:
                complete_labeled += 1
                with localcontext() as ctx:
                    ctx.prec = 50
                    for key, amount in totals.items():
                        verified_cost[key] += amount
    with localcontext() as ctx:
        ctx.prec = 50
        per_success = ({f"{basis}:{currency}": str(amount / successes)
                        for (basis, currency), amount in sorted(verified_cost.items())}
                       if successes and complete_labeled == labeled else None)
    return {
        "retry_and_review_inclusive": _run_cost_summary(all_costs, scope_closed),
        "retry_inclusive_excluding_review": _run_cost_summary(without_review, scope_closed),
        "complete_run_cost_count": complete_runs,
        "cost_per_verified_success": per_success,
        "independently_labeled_run_count": labeled,
        "complete_cost_labeled_run_count": complete_labeled,
        "verified_success_denominator": successes,
    }


def _run_cost_summary(costs: CostSummary, closed: bool) -> dict:
    summary = costs.report(distribution)
    summary["complete"] &= closed
    return summary


def _cohort(dimensions, observations, runs_by_id, cost_by_run, relaxed) -> dict:
    run_ids = {o.run_id for o in observations}
    runs = [runs_by_id[key] for key in sorted(run_ids)]
    matched = {o.attempt_id for o in observations}
    aligned_worker_runs = [run for run in runs if run["worker_profile_count"] == 1
                           and matched.issuperset(run["worker_attempt_ids"])]
    independent = [label for run in runs for label in run["verification"]["bench"]]
    case_count = len({label["case_identity"] for label in independent})
    reasons = Counter(reason for obs in observations for reason in obs.reasons)
    run_reasons = Counter()
    if len(observations) > len(run_ids):
        reasons["correlated_attempts_in_run"] = len(observations) - len(run_ids)
    mixed = sum(run["worker_profile_count"] > 1 for run in runs)
    if mixed:
        run_reasons["mixed_worker_profiles_in_run"] = mixed
    if len(independent) > case_count:
        run_reasons["repeated_benchmark_cases"] = len(independent) - case_count
    missing_labels = sum(r["verification"]["verified_success"] is None for r in runs)
    if missing_labels:
        run_reasons["missing_independent_evaluation"] = missing_labels
    if len(runs) < 2 or (independent and case_count < 2):
        run_reasons["insufficient_independent_samples"] = 1
    incomplete_timing = sum(any(run[timing]["status"] != "measured"
                                 for timing in ("end_to_end", "execution_makespan")) for run in runs)
    if incomplete_timing:
        run_reasons["incomplete_run_duration"] = incomplete_timing
    cost = CostSummary()
    token_totals = Counter()
    token_coverage = Counter()
    for obs in observations:
        cost.add(obs.costs)
        if obs.usage["status"] != "ambiguous":
            for key in (*TOKEN_KEYS, "calculated_total_tokens"):
                if (value := obs.usage[key]) is not None:
                    token_coverage[key] += 1
                    token_totals[key] += value
    return {
        "dimensions": dimensions, "relaxed_dimensions": list(relaxed),
        "sample_count": len(observations), "independent_run_count": len(run_ids),
        "first_started_at": min(o.started_at for o in observations),
        "last_started_at": max(o.started_at for o in observations),
        "independent_benchmark_case_count": case_count,
        "suitability": {
            "descriptive": True,
            "potentially_comparative": dimensions["eligibility"] == "potentially_comparable"
                and "insufficient_independent_samples" not in run_reasons
                and len(aligned_worker_runs) == len(runs)
                and not missing_labels
                and all("incomplete_evaluation_provenance" not in o.reasons for o in observations),
            "routing_calibration": "insufficient_pending_phase_4b",
        },
        "evaluation_protocols": {
            run["verification"]["protocol_id"]: run["verification"]["protocol"] for run in runs},
        "reason_counts": dict(reasons), "run_and_case_reason_counts": dict(run_reasons),
        "identity_coverage": {
            key: sum(o.requested_and_observed[key] is not None for o in observations)
            for key in ("observed_model", "observed_version", "observed_effort", "cli_version")
        },
        "usage_coverage": dict(Counter(o.usage["status"] for o in observations)),
        "usage_dimension_coverage": {key: token_coverage[key]
                                     for key in (*TOKEN_KEYS, "calculated_total_tokens")},
        "usage_known_subtotals": {key: token_totals[key] if token_coverage[key] else None
                                  for key in (*TOKEN_KEYS, "calculated_total_tokens")},
        "reliability": {
            "subprocess_completion": _rate(o.outcome["subprocess_completed"] for o in observations),
            "subprocess_success": _rate(o.outcome["subprocess_success"] for o in observations),
            "attempt_checks": _rate(o.outcome["attempt_checks_passed"] for o in observations),
            "attempt_accepted": _rate(o.outcome["task_accepted_this_attempt"] for o in observations),
            "retry_attempt": _rate(None if o.attempt_no is None else o.attempt_no > 1 for o in observations),
            "cancellation": _rate(None if o.outcome["attempt_status"] == "running" else
                                  o.outcome["attempt_status"] == "cancelled" for o in observations),
            "timeout": _rate(None if o.outcome["attempt_status"] == "running" else
                             o.outcome["subprocess_status"] in ("timeout", "stalled")
                             or o.outcome["attempt_status"] in ("timeout", "stalled") for o in observations),
            "associated_run_retried": _rate(True if run["retry_count"] > 0 else
                                            None if run["end_to_end"]["status"] == "missing" else False
                                            for run in runs),
            "associated_run_verified": _rate(run["verification"]["verified_success"] for run in runs),
            "aligned_worker_run_verified": _rate(
                run["verification"]["verified_success"] for run in aligned_worker_runs),
            "associated_run_final_checks": _rate(run["verification"]["final_checks_passed"] for run in runs),
            "associated_run_independent_evaluation": _rate(
                run["verification"]["independent_evaluation_passed"] for run in runs),
            "associated_run_review_required": _rate(run["review"]["required"] for run in runs),
            "associated_run_review_entered": _rate(run["review"]["entered"] for run in runs),
            "associated_run_mandatory_review_failure": _rate(
                run["review"]["mandatory_failure"] for run in runs
                if run["review"]["required"] and run["review"]["eligible"]),
        },
        "attempt_cost": cost.report(distribution),
        "associated_run_cost": _run_costs(cost_by_run, runs),
        "latency_ms": {
            "subprocess": _duration_stats(o.timing["subprocess"] for o in observations),
            "queue_wait": _duration_stats(o.timing["queue_wait"] for o in observations),
            "worker_span": _duration_stats(o.timing["worker_span"] for o in observations),
            "run_end_to_end": _duration_stats(r["end_to_end"] for r in runs),
            "retried_run_end_to_end": _duration_stats(r["end_to_end"] for r in runs if r["retry_count"]),
            "run_execution_makespan": _duration_stats(r["execution_makespan"] for r in runs),
            "retry_delay_including_queue": _duration_stats(t for r in runs for t in r["retry_delays"]),
            "review_subprocess": _duration_stats(
                t for r in runs for t in r["review"]["subprocess_durations"]),
            "review_phase": _duration_stats(r["review"]["phase_duration"] for r in runs),
            "final_checks": _duration_stats(r["final_checks_duration"] for r in runs),
            "worker_checks_and_finalisation": _duration_stats(
                o.timing["checks_and_finalisation"] for o in observations),
        },
        "quality": {
            "benchmark_scores": _quality([label["score"] for label in independent]),
            "attempt_reviewer_scores": _quality([o.outcome["reviewer_score"] for o in observations]),
            "attempt_human_scores": _quality([o.outcome["attempt_human_score"] for o in observations]),
            "run_human_scores": _quality([run["run_human_score"] for run in runs]),
        },
    }


def _case_link(row) -> dict:
    return {"case_identity": _digest([row["suite"], row["case_id"]]),
            "case_hash": identifier(row["case_hash"]),
            "available_at": max(row["created_at"], row["run_created_at"]),
            "run_created_at": row["run_created_at"]}


def _calibration_run(run, rows, recorded, checks, bench, run_record) -> dict:
    """Attach availability and accounting to the shared Phase 4A reduction."""
    def profile(value):
        data = mapping(_json(value, {}))
        return {key: identifier(data.get(key)) for key in ("backend", "model", "effort")}

    bundle = mapping(_json(run["predictions"], {}))
    last_event = max(
        [run["created_at"], run["finished_at"] or run["created_at"]]
        + [row["created_at"] for row in (*checks, *bench)]
        + [max(row["started_at"], row["finished_at"] or row["started_at"],
               row["execution_finished_at"] or row["started_at"]) for row in rows])
    # Review/planning charges are run-level, including retries. Graders are evaluation overhead.
    attempts = [obs for obs in recorded if obs.dimensions["role"] != "grader"]
    return {
        **run_record,
        "created_at": run["created_at"], "finished_at": run["finished_at"],
        "available_at": last_event, "benchmark_expected": run["bench_id"] is not None or bool(bench),
        "case_contexts": [
            {"suite": _digest(row["suite"]), "case_identity": _digest([row["suite"], row["case_id"]]),
             "case_hash": identifier(row["case_hash"]), "hidden_hash": identifier(row["hidden_hash"]),
             "evaluation_revision": identifier(row["orch_commit"])} for row in bench],
        "run_policy": {
            "slots": 1 if run["topology"] == "solo" else count(run["configured_agents"]),
            "retry_limit": count(run["retry_limit"]), "scheduler": identifier(run["scheduler_mode"]),
            "task_limit": count(run["task_limit"]),
            "explore_rate": (run["explore_rate"] if type(run["explore_rate"]) in (int, float)
                             and 0 <= run["explore_rate"] <= 1 else None),
            "ranking_policy": identifier(run["ranking_policy"]),
            "budget_limit": (run["budget_limit"] if type(run["budget_limit"]) in (int, float)
                             and isfinite(run["budget_limit"]) else None),
            "budget_recorded": bool(run["budget_recorded"]),
            "reset_on_retry": run["reset_on_retry"] if run["reset_on_retry"] in (0, 1) else None,
            "review": run["review_enabled"] if run["review_enabled"] in (0, 1) else None,
            "planner_profile": profile(run["planner_profile"]),
            "reviewer_profile": profile(run["reviewer_profile"]),
            "orch_commit": identifier(run["orch_commit"]),
        },
        "non_grader_attempt_costs": [obs.costs for obs in attempts],
        "non_reviewer_attempt_costs": [obs.costs for obs in attempts
                                       if obs.dimensions["role"] != "reviewer"],
        "bundle_source": identifier(bundle.get("source")),
        "bundle_trainer_commit": identifier(bundle.get("trainer_commit")),
        "bundle_generated_at": identifier(bundle.get("generated_at")),
    }


def calibration_evidence(store: Store, filters: EvidenceFilters, *, level: str,
                         include_run_ids: tuple[int, ...] = (), selected_runs: tuple[int, ...] | None = None) -> dict:
    """Project one snapshot with frozen predictions, evaluation dates and run scope."""
    return report(store, filters, level=level, _calibration=True, _include_run_ids=include_run_ids,
                  _selected_runs=selected_runs)


def report(store: Store, filters: EvidenceFilters = EvidenceFilters(), *, level: str = "exact",
           observations: bool = False, _calibration: bool = False,
           _include_run_ids: tuple[int, ...] = (), _selected_runs: tuple[int, ...] | None = None) -> dict:
    """Return descriptive cohorts and optionally per-attempt and per-run evidence."""
    if level not in LEVELS:
        raise ValueError(f"unknown cohort level {level!r}")
    params = filters.parameters()
    if _selected_runs is not None:
        params["selected_runs"] = json.dumps(_selected_runs)
    conn = store.conn
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    try:
        version = store.schema_version()
        if version not in EXECUTION_SCHEMA_VERSIONS:
            raise ValueError(f"execution evidence requires schema {EXECUTION_SCHEMA_VERSIONS[0]} or {EXECUTION_SCHEMA_VERSIONS[-1]}; found {version}")
        data = store.evidence_rows(params, calibration=_calibration, include_run_ids=_include_run_ids)
    finally:
        if own_transaction:
            conn.rollback()
    checks, bench, attempts = (_by_run(data[key]) for key in ("checks", "bench", "attempts"))
    snapshots = {row["id"]: {**_json(row["payload_json"], {}), "content_hash": row["content_hash"]}
                 for row in data["snapshots"]}
    matched = []
    runs_by_id = {}
    run_dimensions = {}
    verification_events = {}
    cost_by_run = {}
    frozen_predictions = {}
    groups = defaultdict(list)
    relaxed = LEVELS[level]
    for run in data["runs"]:
        run_id = run["id"]
        run_checks = checks[run_id]
        attempt_checks = defaultdict(list)
        final_checks = []
        for check in run_checks:
            if check["attempt_id"] is None:
                final_checks.append(check)
            else:
                attempt_checks[check["attempt_id"]].append(check)
        rows = attempts[run_id]
        snapshot = snapshots.get(run["registry_snapshot_id"], {})
        expected_checks = _expected_checks(run)
        cli_versions = {backend: identifier(version)
                        for backend, version in mapping(_json(run["cli_versions"], {})).items()}
        dimensions_for_run = {
            **{key: identifier(run[key]) for key in
               ("permission_profile", "workspace", "topology", "mode", "orch_version")},
            "router": identifier(run["router"]) or "off",
            "execution_protocol": identifier(run["prompts_hash"]),
            "stall_timeout_seconds": run["stall_timeout"],
        }
        recorded = [_observation(row, run, attempt_checks.get(row["id"], ()), snapshot,
                                 dimensions_for_run=dimensions_for_run, cli_versions=cli_versions,
                                 expected_checks=expected_checks,
                                 context_only=not row["matched"] and not observations) for row in rows]
        grader = [{key: o.requested_and_observed[key] for key in
                   ("observed_model", "observed_version", "version_basis", "observed_effort", "cli_version")}
                  for o in recorded if o.dimensions["role"] == "grader"]
        verification = _verification(run, final_checks, bench[run_id], grader, expected_checks)
        runs_by_id[run_id] = _run_record(run, recorded, rows, verification, expected_checks)
        if _calibration:
            runs_by_id[run_id] = _calibration_run(run, rows, recorded, run_checks,
                                                  bench[run_id], runs_by_id[run_id])
            if _include_run_ids:
                run_dimensions[run_id] = {**dimensions_for_run, "verification_protocol": verification["protocol_id"],
                                          **({"registry_snapshot_hash": snapshot.get("content_hash"),
                                              "cli_versions": cli_versions} if _selected_runs is not None else {})}
            if _selected_runs is not None:
                verification_events[run_id] = {
                    "checks": [{"id": row["id"], "created_at": row["created_at"]} for row in run_checks],
                    "bench": [{"id": row["id"], "created_at": row["created_at"]} for row in bench[run_id]],
                }
        else:
            totals, without_review = _execution_cost(recorded)
            closed = run["finished_at"] is not None
            cost_by_run[run_id] = (totals, without_review, totals.selected_subtotals(), closed)
            if observations:
                runs_by_id[run_id]["execution_cost"] = _run_cost_summary(totals, closed)
        for obs, row in zip(recorded, rows):
            if not row["matched"]:
                continue
            obs.dimensions["verification_protocol"] = verification["protocol_id"]
            if obs.dimensions["role"] == "worker" and any(
                    obs.dimensions[key] is None for key in ("task_type", "difficulty", "size")
                    if key not in relaxed):
                obs.reasons.append("unknown_task_context")
                obs.dimensions["eligibility"] = "descriptive_only"
            if not verification["provenance_complete"]:
                obs.reasons.append("incomplete_evaluation_provenance")
            if _calibration:
                frozen_predictions[obs.attempt_id] = {
                    **{key: (value if type(value := row[key]) in (int, float) and isfinite(value)
                             else None)
                       for key in ("pred_ms", "pred_cost", "pred_success", "pred_quality",
                                   "pred_n", "pred_w")},
                    "pred_source": identifier(row["pred_source"]),
                }
            else:
                dimensions = tuple((key, val) for key, val in obs.dimensions.items() if key not in relaxed)
                groups[dimensions].append(obs)
            matched.append(obs)
    if _calibration:
        # The calibration envelope versions the unchanged execution projection.
        return {"schema_version": EXECUTION_SCHEMA_VERSIONS[0], "runs": runs_by_id,
                "observations": matched, "predictions": frozen_predictions,
                **({"run_dimensions": run_dimensions} if _include_run_ids else {}),
                **({"verification_events": verification_events} if _selected_runs is not None else {}),
                "case_links": [_case_link(row) for row in data.get("case_links", ())]}
    environments = defaultdict(set)
    for obs in matched:
        d = obs.dimensions
        if d["observed_model"] is not None:
            environments[d["backend"], d["observed_model"], d["observed_version"], d["role"]].add(
                tuple(d[key] for key in ("workspace", "permission_profile", "cli_version",
                                         "read_only", "custom_config", "topology", "mode", "router")))
    cohorts = [_cohort(dict(dimensions), group, runs_by_id, cost_by_run, relaxed)
               for dimensions, group in sorted(groups.items(), key=lambda item: repr(item[0]))]
    result = {
        "format_version": 1, "schema_version": version, "filters": params,
        "cohort_level": level, "sample_count": len(matched), "run_count": len(runs_by_id),
        "statistics": {
            "quantile_method": "nearest_rank_no_interpolation",
            "attempt_sample_unit": "invocation_row",
            "run_sample_unit": "distinct_associated_run",
            "benchmark_case_unit": "distinct_suite_and_case_id",
            "latency_percentiles": "measured_uncensored_only",
            "run_attribution": "associated_runs_include_other_models_and_roles",
            "estimates": "decimal_original_currency_no_conversion",
            "interval_method": None,
        },
        "cohorts": cohorts,
        "report_reason_counts": {
            "non_comparable_execution_environments": sum(len(v) > 1 for v in environments.values())
        },
    }
    if observations:
        result["observations"] = [asdict(obs) for obs in matched]
        result["runs"] = [runs_by_id[key] for key in sorted(runs_by_id)]
    return result
