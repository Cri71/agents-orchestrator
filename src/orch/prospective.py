"""Preregistered paired evaluation of synthetic routing evidence."""

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict
from decimal import Decimal
from math import log, sqrt
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory

from . import __version__
from .adaptive import (
    MAX_ARTIFACT_BYTES,
    ORDERS,
    VERSION,
    _freeze_validated,
    artifact_time,
    hard_admitted,
    make_policy,
    metadata,
    sha256,
)
from .adaptive_evaluation import save_evaluation, source_check
from .admission import (
    BudgetPolicy,
    BudgetState,
    CostEvidence,
    RequiredReserves,
    evaluate_budget_admission,
)
from .calibration import digest
from .calibration_artifact import load
from .calibration_stats import binary, cost_per_success, quantiles
from .evidence import _dated_id
from .execution_facts import identifier, money
from .profiles import AgentProfile
from .router import VERSION as RULES_VERSION
from .router import apply_adaptive, recommend
from .store import Store

FORMAT = 1
METHOD = "paired-capped-hoeffding-bonferroni-v1"
ARMS = ("rules", "adaptive")
MARGINS = ("success_loss", "severe_increase", "cost_usd", "cost_per_success_usd", "wall_ms")
COVERAGE = ("labels", "execution", "max_abstention")
PROTOCOL_FIELDS = (
    "evaluation_id", "registry_sha256", "calibration_sha256", "policy", "baseline",
    "profiles", "runtime", "verification_protocol_sha256", "evaluator_sha256", "rubric_sha256",
    "dataset_sha256", "cases", "seed", "cost_basis", "estimated_budget_usd",
    "cost_bound_usd", "wall_bound_ms", "thresholds",
)
RUNTIME_FIELDS = (
    "backend", "cli_version", "environment_sha256", "cache_policy_sha256", "topology",
    "workspace", "permission_profile", "scheduler", "slots", "retry_limit", "review", "run_budget_usd",
)
TIMINGS = ("worker_makespan_ms", "queue_wait_ms", "review_delay_ms")
STATES = ("completed", "failed", "abstained", "cancelled", "timeout")
COST_BASES = ("cli_reported", "actual_billed", "token_estimate", "api_list_estimate")
GATE_STATES = ("rejected", "insufficient_evidence", "eligible_for_operator_review")


@contextmanager
def open_archive(path: Path):
    """Use a private copy of a standalone snapshot, leaving its directory untouched."""
    temporary_root = Path("/tmp")
    info = temporary_root.lstat()
    system_owner = 0 if os.geteuid() == 0 else Path("/").stat().st_uid
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != system_owner
            or info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
        raise ValueError("temporary_archive_storage_untrusted")
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        def check_sidecars():
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    os.stat(path.name + suffix, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise ValueError("standalone_calibration_archive_required")

        check_sidecars()
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(path.name, flags, dir_fd=directory), "rb") as source, TemporaryDirectory(
            prefix="orch-prospective-archive-", dir=temporary_root
        ) as private:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("standalone_calibration_archive_required")
            snapshot = Path(private) / "snapshot.db"
            with snapshot.open("wb") as destination:
                shutil.copyfileobj(source, destination)
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns
            ):
                raise ValueError("calibration_archive_changed_during_copy")
            check_sidecars()
            with closing(Store(snapshot, read_only=True)) as store:
                yield store
    finally:
        os.close(directory)


def read_json(path: Path) -> dict:
    """Read bounded regular-file input without opening a pipeline."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARTIFACT_BYTES:
            raise ValueError("input_file_unsupported")
        raw = stream.read(MAX_ARTIFACT_BYTES + 1)
    if len(raw) > MAX_ARTIFACT_BYTES:
        raise ValueError("input_file_unsupported")
    def unique_object(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate_json_key")
        return value

    data = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(data, dict):
        raise TypeError("object_required")
    return data


def _fields(value, names, reason):
    if not isinstance(value, dict) or value.keys() != set(names):
        raise ValueError(reason)


def _number(value, *, minimum=0, maximum=10**12):
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError("numeric_bound_invalid")
    return value


def _hash(value):
    if not sha256(value):
        raise ValueError("sha256_required")
    return value


def _profile(row):
    _fields(row, ("backend", "model", "effort"), "invalid_profile_fields")
    profile = AgentProfile(**row)
    if profile.backend != "claude" or not identifier(profile.model) or not _dated_id("claude", profile.model) or not profile.effort:
        raise ValueError("exact_dated_claude_profile_required")
    return profile


def _spec(spec):
    _fields(spec, PROTOCOL_FIELDS, "invalid_protocol_fields")
    if not identifier(spec["evaluation_id"]) or spec["policy"] not in ORDERS or spec["baseline"] not in ORDERS:
        raise ValueError("invalid_policy_or_evaluation_id")
    for key in (*[name for name in spec if name.endswith("_sha256")], "seed"):
        _hash(spec[key])
    profiles = [_profile(row) for row in spec["profiles"]]
    if len(profiles) < 2 or len(set(profiles)) != len(profiles):
        raise ValueError("distinct_profile_pool_required")
    cases = spec["cases"]
    if not isinstance(cases, list) or len(cases) < 2 or not all(isinstance(case, dict) for case in cases):
        raise ValueError("independent_cases_required")
    for case in cases:
        _fields(case, ("family_sha256", "case_sha256"), "invalid_case_fields")
        for value in case.values():
            _hash(value)
    if any(len({case[key][:length] for case in cases}) != len(cases)
           for key, length in (("family_sha256", 64), ("case_sha256", 16))):
        raise ValueError("duplicate_case_or_family")
    if spec["dataset_sha256"] != digest(cases):
        raise ValueError("dataset_fingerprint_mismatch")
    runtime = spec["runtime"]
    _fields(runtime, RUNTIME_FIELDS, "invalid_runtime_fields")
    if (runtime["backend"], runtime["topology"], runtime["workspace"], runtime["permission_profile"]) != (
        "claude", "fanout", "shared", "edit-sandbox"
    ) or runtime["scheduler"] not in ("shadow", "live") or type(runtime["review"]) is not bool:
        raise ValueError("unsupported_runtime_scope")
    for key in ("slots", "retry_limit"):
        if type(runtime[key]) is not int:
            raise ValueError("invalid_runtime_cardinality")
        _number(runtime[key], minimum=1)
    if not identifier(runtime["cli_version"]):
        raise ValueError("invalid_cli_version")
    for key in ("environment_sha256", "cache_policy_sha256"):
        _hash(runtime[key])
    _number(runtime["run_budget_usd"], minimum=.000001)
    for key in ("estimated_budget_usd", "cost_bound_usd", "wall_bound_ms"):
        _number(spec[key], minimum=.000001)
    if spec["cost_basis"] not in COST_BASES:
        raise ValueError("unsupported_cost_basis")
    thresholds = spec["thresholds"]
    _fields(thresholds, ("min_families", "confidence", "max_normalized_width", "coverage", "margins"),
            "invalid_promotion_thresholds")
    if type(thresholds["min_families"]) is not int or thresholds["min_families"] < 2:
        raise ValueError("minimum_two_independent_families")
    _number(thresholds["confidence"], minimum=.9, maximum=.999)
    _number(thresholds["max_normalized_width"], minimum=.000001, maximum=1)
    _fields(thresholds["coverage"], COVERAGE, "invalid_coverage_thresholds")
    for key, value in thresholds["coverage"].items():
        _number(value, minimum=0 if key == "max_abstention" else .000001, maximum=1)
    _fields(thresholds["margins"], MARGINS, "invalid_regression_margins")
    for key, value in thresholds["margins"].items():
        _number(value, maximum=1 if key in MARGINS[:2] else 10**12)


def _schedule(spec):
    ranked = sorted(spec["cases"], key=lambda case: digest([spec["seed"], case["family_sha256"]]))
    return [{**case, "order": list(ARMS if i % 2 == 0 else reversed(ARMS))}
            for i, case in enumerate(ranked)]


def _binding(spec, artifact_path, registry, source, now):
    artifact = load(artifact_path, max_bytes=MAX_ARTIFACT_BYTES)
    if artifact["analysis_sha256"] != spec["calibration_sha256"] or registry.content_hash != spec["registry_sha256"]:
        raise ValueError("calibration_or_registry_substitution")
    frozen = _freeze_validated(artifact, registry)
    if artifact_time(metadata(frozen), now):
        raise ValueError("calibration_unavailable_at_registration")
    verified, links = source_check(artifact, source)
    if not verified["verified"]:
        raise ValueError("calibration_source_mismatch")
    prior_families = {link["case_identity"] for link in links}
    prior_hashes = {link["case_hash"] for link in links}
    if any(case["family_sha256"] in prior_families or case["case_sha256"][:16] in prior_hashes
           or case["case_sha256"] in prior_hashes for case in spec["cases"]):
        raise ValueError("previously_seen_case_family")
    supported = {AgentProfile(row["context"]["backend"], row["identity"][1], row["effort"])
                 for row in frozen.record["cohorts"].values() if row["peers"]
                 and row["context"]["verification_protocol"] == spec["verification_protocol_sha256"]
                 and row["context"]["cli_version"] == spec["runtime"]["cli_version"]
                 and all(row["run_policy"][key] == spec["runtime"][key]
                         for key in ("scheduler", "slots", "retry_limit", "review"))
                 and row["run_policy"]["budget_limit"] == spec["runtime"]["run_budget_usd"]}
    if not set(map(_profile, spec["profiles"])) <= supported:
        raise ValueError("unmatched_calibration_profiles")
    models = {entry["model_id"]: entry["version"] for entry in registry.as_dict()["models"]
              if entry["provider"] == "anthropic"}
    return verified["observed_source_fingerprint"], models, frozen


def freeze(spec, *, calibration, registry, source, now=None):
    """Validate and preregister the immutable case schedule and gate settings."""
    _spec(spec)
    now = _number(time.time() if now is None else now)
    fingerprint, _, _ = _binding(spec, calibration, registry, source, now)
    payload = {"format_version": FORMAT, "kind": "prospective_protocol", "evidence_kind": "synthetic",
               "registered_at": now, "spec": spec, "schedule": _schedule(spec),
               "source_fingerprint": fingerprint, "adaptive_version": VERSION, "rules_version": RULES_VERSION,
               "method": METHOD}
    return {**payload, "protocol_sha256": digest(payload)}


def validate_protocol(protocol):
    fields = ("format_version", "kind", "evidence_kind", "registered_at", "spec", "schedule", "source_fingerprint",
              "adaptive_version", "rules_version", "method", "protocol_sha256")
    _fields(protocol, fields, "invalid_protocol")
    _spec(protocol["spec"])
    _number(protocol["registered_at"])
    _hash(protocol["source_fingerprint"])
    if (type(protocol["format_version"]) is not int
            or (protocol["format_version"], protocol["kind"], protocol["evidence_kind"], protocol["adaptive_version"],
         protocol["rules_version"], protocol["method"]) != (
             FORMAT, "prospective_protocol", "synthetic", VERSION, RULES_VERSION, METHOD)
            or protocol["schedule"] != _schedule(protocol["spec"])
            or protocol["protocol_sha256"] != digest({k: v for k, v in protocol.items() if k != "protocol_sha256"})):
        raise ValueError("protocol_integrity_failed")
    return protocol


def _audit_dispatch(receipt, arm, spec, models, frozen, adaptive_policy, start, finish):
    record = receipt["decision"]
    profile = _profile(receipt["requested"])
    actual = receipt["observed"]
    expected = asdict(profile)
    candidates = record["candidates"]
    policy = record["policy"]
    runtime = spec["runtime"]
    context = record["context"]
    reasons = set()
    reservation = Decimal(0)
    if profile not in set(map(_profile, spec["profiles"])) or not all(
        candidate["profile"] in spec["profiles"] for candidate in candidates
    ):
        reasons.add("profile_outside_approved_pool")
    if (record["registry_hash"] != spec["registry_sha256"]
            or policy["ranking_registry_hash"] != spec["registry_sha256"]
            or record["policy_hash"] != digest(policy)
            or record["router_version"] != (4 if arm == "adaptive" else RULES_VERSION)
            or record["router_mode"] != ("shadow" if arm == "adaptive" else "rules")
            or recommend(candidates, policy)[0] != expected
            or record.get("recommendation") != expected
            or (record.get("selection") or {}).get("profile") != expected):
        reasons.add("recorded_selection_mismatch")
    if (context.get("subrole") != "worker" or context.get("topology") != runtime["topology"]
            or context.get("workspace") != runtime["workspace"]
            or context.get("permission_profile") != runtime["permission_profile"]
            or context.get("cli_versions", {}).get("claude") != runtime["cli_version"]
            or not start <= context.get("evaluated_at", -1) <= finish
            or context.get("tool_policy_hash") is not None
            or context.get("read_only") is not False
            or policy.get("scheduler") != runtime["scheduler"]
            or policy.get("max_attempts") != runtime["retry_limit"]
            or policy.get("max_cost") != runtime["run_budget_usd"]
            or policy.get("review") is not runtime["review"]):
        reasons.add("routing_context_mismatch")
    if actual != {**expected, "version": models.get(profile.model)}:
        reasons.add("observed_identity_mismatch")
    pin = (context.get("requirements", {}).get("pin") or {}).get("value", {})
    if any(pin.get(key) not in (None, value) for key, value in expected.items()):
        reasons.add("explicit_profile_pin_conflict")
    selected = next((candidate for candidate in candidates if candidate["profile"] == expected), None)
    if not selected or not hard_admitted(selected, spec["registry_sha256"]):
        reasons.add("hard_admission_unverified")
    else:
        state = dict(context["budget_state"])
        for key in ("accounted_spend", "active_reservations"):
            state[key] = money(state[key])
        recorded = selected["budget_admission"]
        reserves = recorded["required_reserves"]
        review = RequiredReserves(
            reserves["review"], tuple(CostEvidence(**quote) for quote in reserves["reviewer_options"]),
            tuple(CostEvidence(**quote) for quote in reserves["paid_verification"]))
        if runtime["review"] and review.review != "required":
            reasons.add("required_review_reserve_missing")
        quote, = recorded["candidate_evidence"]
        fresh = evaluate_budget_admission(BudgetState(**state), CostEvidence(**quote), review, BudgetPolicy())
        if (state["cap"] != runtime["run_budget_usd"] or fresh.status != "admitted"
                or fresh.candidate_reservation_usd != recorded["candidate_reservation_usd"]
                or fresh.review_reservation_usd != recorded["review_reservation_usd"]):
            reasons.add("budget_admission_mismatch")
        else:
            reservation = money(fresh.candidate_reservation_usd)
    if arm == "adaptive":
        applied = policy.get("adaptive", {})
        if (applied.get("version") != VERSION or applied.get("name") != spec["policy"]
                or applied.get("protocol") != spec["verification_protocol_sha256"]
                or applied.get("artifact", {}).get("analysis_sha256") != spec["calibration_sha256"]):
            reasons.add("adaptive_policy_binding_mismatch")
        if applied.get("fallback") != "abstain" or record.get("adaptive_ranking", {}).get("fallback") is not None:
            reasons.add("unauthorized_fallback")
        saved = {**record, "candidates": [dict(candidate) for candidate in candidates]}
        replayed = apply_adaptive(saved, frozen, adaptive_policy)
        if replayed["recommendation"] != expected:
            reasons.add("adaptive_evidence_replay_mismatch")
    elif "adaptive" in policy or policy.get("ranking_policy", {}).get("name") != spec["baseline"]:
        reasons.add("rules_policy_binding_mismatch")
    return reasons, reservation


def _observation(row, protocol, cases, models, frozen, adaptive_policy):
    _fields(row, ("family_sha256", "case_sha256", "arm", "started_at", "finished_at", "state", "runtime_sha256",
                  "evaluator_sha256", "rubric_sha256", "verified_success", "severe_failure", "deterministic_checks",
                  "review_completed", "deliverable_intact", "quality", "cost", "estimated_spend_usd", "timing",
                  "worker_dispatches", "abstentions", "retries"), "invalid_observation_fields")
    spec = protocol["spec"]
    case = cases.get(row["family_sha256"])
    if not case or row["case_sha256"] != case["case_sha256"] or row["arm"] not in ARMS:
        raise ValueError("unregistered_case_or_arm")
    start, finish = (_number(row[key]) for key in ("started_at", "finished_at"))
    if not protocol["registered_at"] < start < finish or row["state"] not in STATES:
        raise ValueError("observation_outside_registered_protocol")
    if (row["runtime_sha256"] != digest(spec["runtime"]) or row["evaluator_sha256"] != spec["evaluator_sha256"]
            or row["rubric_sha256"] != spec["rubric_sha256"]):
        raise ValueError("evaluation_environment_or_rubric_mismatch")
    for key in ("verified_success", "severe_failure", "deterministic_checks", "review_completed", "deliverable_intact"):
        if row[key] is not None and type(row[key]) is not bool:
            raise ValueError("invalid_evaluation_label")
    if row["quality"] is not None:
        _number(row["quality"], maximum=1)
    for key in ("abstentions", "retries"):
        if type(row[key]) is not int or row[key] < 0:
            raise ValueError("invalid_routing_count")
    cost = row["cost"]
    _fields(cost, ("basis", "currency", "amount", "complete"), "invalid_cost_fields")
    amount = money(cost["amount"])
    if cost["basis"] not in COST_BASES or cost["currency"] != "USD" or type(cost["complete"]) is not bool:
        raise ValueError("invalid_cost_basis_or_completeness")
    if ((cost["amount"] is not None or cost["complete"]) and amount is None
            or amount is not None and amount > 10**12):
        raise ValueError("invalid_cost_amount")
    if row["estimated_spend_usd"] is not None:
        _number(row["estimated_spend_usd"])
    _fields(row["timing"], TIMINGS, "invalid_timing_fields")
    for value in row["timing"].values():
        if value is not None:
            _number(value)
    dispatches = row["worker_dispatches"]
    if not isinstance(dispatches, list) or row["retries"] > max(0, len(dispatches) - 1):
        raise ValueError("invalid_worker_dispatches")
    reasons = set()
    decisions = set()
    reserved = Decimal(0)
    for dispatch in dispatches:
        _fields(dispatch, ("requested", "observed", "decision"), "invalid_dispatch_receipt")
        decision_hash = digest(dispatch["decision"])
        if decision_hash in decisions:
            raise ValueError("repeated_dispatch_receipt")
        decisions.add(decision_hash)
        violations, quote = _audit_dispatch(dispatch, row["arm"], spec, models, frozen, adaptive_policy, start, finish)
        reasons.update(violations)
        reserved += quote
    if (estimated := money(row["estimated_spend_usd"])) is not None and estimated < reserved:
        reasons.add("estimated_spend_below_worker_quotes")
    if row["verified_success"] is True and (
        not dispatches or row["deterministic_checks"] is not True or row["deliverable_intact"] is not True
        or row["severe_failure"] is True or row["state"] != "completed"
    ):
        reasons.add("verified_success_inconsistent")
    if row["state"] == "abstained" and (dispatches or not row["abstentions"]):
        reasons.add("abstention_inconsistent")
    if spec["runtime"]["review"] and dispatches and row["review_completed"] is not True:
        reasons.add("mandatory_review_not_preserved")
    if not dispatches and row["timing"]["worker_makespan_ms"] is not None:
        reasons.add("attemptless_worker_timing")
    return {**row, "dispatched": bool(dispatches), "wall_ms": (finish - start) * 1000
            if row["state"] in ("completed", "failed") and dispatches else None,
            "complete_cost": amount if cost["basis"] == spec["cost_basis"] and cost["complete"] else None,
            "violations": reasons}


def _stats(rows, confidence):
    dispatched = [row for row in rows if row["dispatched"]]
    timed = [row for row in dispatched if row["wall_ms"] is not None]
    labels = {key: binary([row[key] if row["dispatched"] else None for row in rows],
                          confidence, "case_family") for key in (
                              "verified_success", "severe_failure", "deterministic_checks", "deliverable_intact")}
    base = [row for row in rows if row["complete_cost"] is not None]
    paired = [(row["complete_cost"], row["verified_success"]) for row in base
              if row["dispatched"] and row["verified_success"] is not None]
    known_costs = Counter()
    for row in rows:
        if (amount := money(row["cost"]["amount"])) is not None:
            known_costs[row["cost"]["basis"]] += amount
    return {
        "runs": len(rows), "worker_dispatched": len(dispatched),
        "abstentions": sum(bool(row["abstentions"]) for row in rows), "states": dict(Counter(r["state"] for r in rows)),
        "retries": sum(row["retries"] for row in rows),
        "review_completed": sum(row["review_completed"] is True for row in dispatched),
        **labels, "quality": quantiles([r["quality"] for r in dispatched if r["quality"] is not None],
                                       confidence, independent=False),
        "cost": {"complete": len(base), "missing_or_partial": len(rows) - len(base),
                 "known_usd_by_basis": {key: str(value) for key, value in known_costs.items()},
                 "cost_per_verified_success": cost_per_success(paired, confidence, 20)
                 if len(paired) == len(rows) and paired else None},
        "wall_ms": quantiles([row["wall_ms"] for row in rows if row["wall_ms"] is not None],
                             confidence, independent=False),
        "wall_missing_or_censored": sum(row["wall_ms"] is None for row in rows),
        "timing": {key: quantiles([row["timing"][key] for row in timed if row["timing"][key] is not None],
                                  confidence, independent=False) for key in TIMINGS},
        "timing_missing_or_censored": {
            key: len(rows) - sum(row["timing"][key] is not None for row in timed) for key in TIMINGS},
    }


def _gate(pairs, observed, spec):
    thresholds = spec["thresholds"]
    n = len(spec["cases"])
    # Each bounded mean participates in a simultaneous family of at most 12 two-sided intervals.
    alpha = (1 - thresholds["confidence"]) / 12
    insufficient, rejected, comparisons = set(), set(), {}

    def interval(values, low, high, missing_bounds=False):
        if len(values) != n and not missing_bounds:
            return None
        radius = (high - low) * sqrt(log(2 / alpha) / (2 * n))
        missing = n - len(values)
        return [max(low, (sum(values) + missing * low) / n - radius),
                min(high, (sum(values) + missing * high) / n + radius)]

    def impact(name, values, low, high, margin, *, missing_bounds=False):
        bounds = interval(values, low, high, missing_bounds)
        comparisons[name] = {"pairs_observed": len(values), "estimate": fmean(values) if values else None,
                             "interval": bounds, "margin": margin}
        if bounds is None:
            insufficient.add(name + "_coverage")
        elif bounds[0] > margin:
            rejected.add(name + "_regression")
        elif bounds[1] > margin or (bounds[1] - bounds[0]) / (high - low) > thresholds["max_normalized_width"]:
            insufficient.add(name + "_precision_or_margin")

    if len(pairs) < thresholds["min_families"] or len(pairs) != n:
        insufficient.add("insufficient_complete_families")
    cost_limit, wall_limit = spec["cost_bound_usd"], spec["wall_bound_ms"]
    for row in observed:
        rejected.update(row["violations"])
        if row["complete_cost"] is not None and row["complete_cost"] > cost_limit:
            rejected.add("analysis_cost_bound_exceeded")
        if row["wall_ms"] is not None and row["wall_ms"] > wall_limit:
            rejected.add("analysis_wall_bound_exceeded")
    spend = [money(row["estimated_spend_usd"]) for row in observed]
    if any(amount is None for amount in spend):
        insufficient.add("estimated_budget_coverage")
    if sum(amount for amount in spend if amount is not None) > money(spec["estimated_budget_usd"]):
        rejected.add("estimated_evaluation_budget_exceeded")
    for arm in ARMS:
        sample = [row for row in observed if row["arm"] == arm]
        if sum(row["verified_success"] is not None and row["dispatched"] for row in sample) / n < thresholds["coverage"]["labels"]:
            insufficient.add(arm + "_independent_label_coverage")
        impact(arm + "_nonexecution", [int(not r["dispatched"]) for r in sample], 0, 1,
               1 - thresholds["coverage"]["execution"], missing_bounds=True)
        impact(arm + "_abstention", [int(bool(r["abstentions"])) for r in sample], 0, 1,
               thresholds["coverage"]["max_abstention"], missing_bounds=True)
    for key, first, second in (("success_loss", "rules", "adaptive"), ("severe_increase", "adaptive", "rules")):
        label = "verified_success" if key == "success_loss" else "severe_failure"
        values = [int(pair[first][label]) - int(pair[second][label]) for pair in pairs
                  if all(row["dispatched"] and row[label] is not None for row in pair.values())]
        if len(values) < thresholds["min_families"]:
            insufficient.add(key + "_independent_label_coverage")
        impact(key, values, -1, 1, thresholds["margins"][key], missing_bounds=True)
    for key, field, maximum in (("cost_usd", "complete_cost", cost_limit), ("wall_ms", "wall_ms", wall_limit)):
        values = [min(float(pair["adaptive"][field]), maximum) - min(float(pair["rules"][field]), maximum)
                  for pair in pairs if all(row[field] is not None for row in pair.values())]
        impact(key, values, -maximum, maximum, thresholds["margins"][key])

    ratios = {}
    for arm in ARMS:
        rows = [pair[arm] for pair in pairs]
        costs = interval([min(float(r["complete_cost"]), cost_limit) for r in rows if r["complete_cost"] is not None],
                         0, cost_limit)
        success = interval([int(r["verified_success"]) for r in rows
                            if r["dispatched"] and r["verified_success"] is not None], 0, 1)
        ratios[arm] = [costs[0] / success[1], costs[1] / success[0]] if costs and success and success[0] > 0 else None
    key = "cost_per_success_usd"
    bounds = ([ratios["adaptive"][0] - ratios["rules"][1], ratios["adaptive"][1] - ratios["rules"][0]]
              if all(ratios.values()) else None)
    margin = thresholds["margins"][key]
    comparisons[key] = {"interval": bounds, "arm_intervals": ratios, "margin": margin}
    if bounds is None:
        insufficient.add(key + "_coverage_or_precision")
    elif bounds[0] > margin:
        rejected.add(key + "_regression")
    elif bounds[1] > margin:
        insufficient.add(key + "_precision_or_margin")
    status = "rejected" if rejected else "insufficient_evidence" if insufficient else "eligible_for_operator_review"
    return {"status": status, "rejected": sorted(rejected), "insufficient": sorted(insufficient),
            "comparisons": comparisons, "familywise_confidence": thresholds["confidence"],
            "method": METHOD, "deployment_eligible": False, "deployment_reason": "synthetic_evidence"}


def evaluate(protocol, observations, *, calibration, registry, source, now=None):
    validate_protocol(protocol)
    _fields(observations, ("protocol_sha256", "evidence_kind", "runs"), "invalid_evidence_envelope")
    if observations["evidence_kind"] != "synthetic" or observations["protocol_sha256"] != protocol["protocol_sha256"]:
        raise ValueError("untrusted_evidence_origin_or_protocol")
    spec = protocol["spec"]
    fingerprint, models, frozen = _binding(spec, calibration, registry, source, protocol["registered_at"])
    if fingerprint != protocol["source_fingerprint"]:
        raise ValueError("registered_source_mismatch")
    cases = {case["family_sha256"]: case for case in protocol["schedule"]}
    grouped = {key: {} for key in cases}
    adaptive_policy = make_policy(metadata(frozen), spec["policy"], spec["verification_protocol_sha256"], "abstain")
    replayed = []
    now = _number(time.time() if now is None else now)
    if now < protocol["registered_at"]:
        raise ValueError("evaluation_precedes_registration")
    for raw in observations["runs"]:
        row = _observation(raw, protocol, cases, models, frozen, adaptive_policy)
        pair = grouped[row["family_sha256"]]
        if row["arm"] in pair or row["finished_at"] > now:
            raise ValueError("duplicate_or_future_observation")
        pair[row["arm"]] = row
        replayed.append(row)
    replayed.sort(key=lambda row: row["started_at"])
    pairs = []
    previous_finish = protocol["registered_at"]
    for family, pair in grouped.items():
        for arm in cases[family]["order"]:
            if (row := pair.get(arm)) is not None:
                if previous_finish > row["started_at"]:
                    raise ValueError("registered_pair_order_violated")
                previous_finish = row["finished_at"]
        if len(pair) == 2:
            pairs.append(pair)
    observed_digest = digest(sorted(observations["runs"], key=lambda row: (row["family_sha256"], row["arm"])))
    return validate_evaluation(seal({
        "format_version": FORMAT, "kind": "prospective_evaluation", "evidence_kind": "synthetic",
        "protocol_sha256": protocol["protocol_sha256"], "calibration_sha256": spec["calibration_sha256"],
        "registry_sha256": spec["registry_sha256"], "observations_sha256": observed_digest,
        "adaptive_policy_sha256": digest([VERSION, spec["policy"], "abstain"]),
        "rules_policy_sha256": digest([RULES_VERSION, spec["baseline"]]),
        "independent_case_families": len(pairs), "cases": protocol["schedule"],
        "results": {arm: _stats([row for row in replayed if row["arm"] == arm], spec["thresholds"]["confidence"])
                    for arm in ARMS},
        "gates": _gate(pairs, replayed, spec), "software_version": __version__, "created_at": now,
    }))


def seal(payload):
    return {**payload, "evaluation_sha256": digest(payload)}


def validate_evaluation(value):
    fields = ("format_version", "kind", "evidence_kind", "protocol_sha256", "calibration_sha256", "registry_sha256",
              "observations_sha256", "adaptive_policy_sha256", "rules_policy_sha256", "independent_case_families",
              "cases", "results", "gates", "software_version", "created_at", "evaluation_sha256")
    _fields(value, fields, "invalid_evaluation")
    gates = value["gates"]
    _fields(gates, ("status", "rejected", "insufficient", "comparisons", "familywise_confidence",
                    "method", "deployment_eligible", "deployment_reason"), "invalid_evaluation_gates")
    _fields(value["results"], ARMS, "invalid_evaluation_arms")
    if (type(value["format_version"]) is not int or (value["format_version"], value["kind"], value["evidence_kind"]) != (
         FORMAT, "prospective_evaluation", "synthetic")
            or gates["deployment_eligible"] is not False or gates["deployment_reason"] != "synthetic_evidence"
            or gates["status"] not in GATE_STATES or gates["method"] != METHOD
            or value["evaluation_sha256"] != digest({k: v for k, v in value.items() if k != "evaluation_sha256"})):
        raise ValueError("evaluation_integrity_failed")
    return value


def save(path, value, *, evaluation=False):
    if evaluation:
        record = validate_evaluation(value)
        save_evaluation(path, {key: value for key, value in record.items() if key != "evaluation_sha256"})
    else:
        record = validate_protocol(value)
        # Reuse the existing exclusive publisher with an explicit digest key.
        save_evaluation(path, {key: value for key, value in record.items() if key != "protocol_sha256"},
                        hash_field="protocol_sha256")
