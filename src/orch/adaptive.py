"""Frozen Phase 4B evidence and a deterministic, advisory ranking policy."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from math import isfinite, log, sqrt
from pathlib import Path
from types import MappingProxyType

from .calibration import FIXED, METHOD_VERSION, Policy, canonical, digest
from .calibration_artifact import load
from .calibration_stats import wilson
from .evidence import _dated_id
from .execution_facts import identifier
from .profiles import AgentProfile

VERSION = 1
MAX_AGE_SECONDS = 30 * 86400
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
FINGERPRINT_METHOD = "canonical_filtered_and_family_evidence_v2"
LIVE_BLOCKERS = (
    "live_evaluation_protocol_unverified",
    "no_prospective_policy_evaluation",
    "cost_latency_regression_bounds_unverified",
    "trusted_operator_promotion_unavailable",
)
ORDERS = {
    "balanced": ("success", "cost", "latency"),
    "cost": ("cost", "success", "latency"),
    "performance": ("success", "latency", "cost"),
    "latency": ("latency", "success", "cost"),
}
CONTEXT = ("topology", "workspace", "permission_profile", "read_only", "cli_version",
           "orch_version", "execution_protocol", "stall_timeout_seconds", "mode", "router")
RUN_POLICY = ("slots", "retry_limit", "scheduler", "task_limit", "explore_rate",
              "ranking_policy", "budget_limit", "budget_recorded", "reset_on_retry",
              "review", "planner_profile", "reviewer_profile")
TASK = {"type": "task_type", "difficulty": "difficulty", "size": "size"}


def sha256(value) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def number(value, *, maximum=None) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if type(value) not in (int, float, str) or not isfinite(result) or result < 0:
        return None
    return result if maximum is None or result <= maximum else None


def _integer(value) -> bool:
    return type(value) is int and value >= 0


def _near(a, b) -> bool:
    return type(a) in (int, float) and abs(a - b) <= 1e-10


def _bounds(value, maximum=None):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    low, high = (number(v, maximum=maximum) for v in value)
    return [low, high] if low is not None and high is not None and low <= high else None


def _binary(summary, policy, *, paired=False):
    n, wins, observed = (summary[k] for k in ("labeled", "positive", "observations"))
    if (not all(map(_integer, (n, wins, observed))) or not wins <= n <= observed
            or n < policy.min_units or n / observed < policy.min_coverage
            or summary["missing"] != observed - n
            or not _near(summary["coverage"], n / observed)
            or not _near(summary["estimate"], wins / n)
            or summary["method"] != "wilson_score"
            or summary["sample_unit"] != ("matched_case_family" if paired else "first_run_per_case_family")
            or summary["confidence"] != policy.confidence):
        raise ValueError("insufficient_verified_labels")
    interval = wilson(wins, n, policy.confidence)
    recorded = _bounds(summary["interval"], 1)
    if recorded is None or not all(_near(x, y) for x, y in zip(recorded, interval)):
        raise ValueError("verification_interval_inconsistent")
    if interval[1] - interval[0] > policy.max_interval_width:
        raise ValueError("verification_interval_too_wide")
    return {"estimate": wins / n, "interval": interval, "labeled": n,
            "positive": wins, "coverage": n / observed}


def _policy(artifact) -> Policy:
    recorded = Policy(**artifact["policy"]["thresholds"])
    recorded.validate()
    defaults = Policy()
    if (recorded.min_units < defaults.min_units or recorded.min_coverage < defaults.min_coverage
            or recorded.min_overlap < defaults.min_overlap or recorded.confidence < defaults.confidence
            or recorded.max_interval_width > defaults.max_interval_width
            or recorded.max_calibration_gap > defaults.max_calibration_gap):
        raise ValueError("calibration_thresholds_below_advisory_minimum")
    return recorded


def _metric(summary, policy, name):
    try:
        n = summary["independent_benchmark_cases"]
        if name == "latency":
            timings = summary["latency_ms"]["whole_run"]["end_to_end"]
            source = timings["p50"]
            if (timings["interval_method"] != "dkw" or timings["confidence"] != policy.confidence
                    or timings["coverage"] != {"measured": n} or timings["n"] != n):
                return None
            basis = "uncensored_run_wall_ms_p50"
        else:
            # v1 does not compare across currencies or accounting bases, including API list rates.
            cost = summary["cost"]["retry_and_review_inclusive"]["complete_runs_by_basis"]["cli_reported"]["USD"]
            source = cost["cost_per_verified_success"]
            if (cost["complete_runs"] != n or cost["coverage"] != 1 or source["n"] != n
                    or source["confidence"] != policy.confidence
                    or source["method"] != "paired_run_ratio_delta"
                    or source["successes"] != summary["independent_success"]["positive"]):
                return None
            basis = "review_inclusive_cli_reported_usd_per_verified_success"
        value, interval = number(source["estimate"]), _bounds(source["interval"])
        if value is not None and interval is not None and interval[0] <= value <= interval[1]:
            return {"estimate": value, "interval": interval, "basis": basis, "n": n}
    except (KeyError, TypeError, ValueError):
        return None
    return None


def _profiles(value):
    # Only profile fields from the known contract reach run configuration or decisions.
    if not isinstance(value, dict):
        raise TypeError("invalid_cohort_profile")
    return {key: identifier(value.get(key)) for key in ("backend", "model", "effort")}


def _cohort(key, item, identities, registry_hash, policy, cutoff, end):
    d = item["dimensions"]
    if (item["readiness"] != "calibration_validated" or item["kind"] != "explicitly_broadened"
            or item["relaxed_dimensions"] != ["benchmark_case_identity_in_protocol"]
            or d["evaluation_scope"] != "benchmark_suite" or d["eligibility"] != "potentially_comparable"
            or digest(d) != key or not sha256(d["verification_protocol"])):
        raise ValueError("cohort_scope_not_validated")
    model = identifier(d["observed_model"])
    effort = identifier(d["observed_effort"])
    if (d["role"] != "worker" or d["backend"] != "claude" or not model or not effort
            or d["requested_model"] != model or d["requested_effort"] != effort
            or d["workspace"] != "shared" or d["permission_profile"] != "edit-sandbox"
            or d["invocation_workspace"] != "shared" or d["subrole"] not in (None, "worker")
            or d["router"] != "rules" or d["topology"] != "fanout"
            or d["custom_config"] is not False or d["read_only"] is not False):
        raise ValueError("cohort_context_unsupported")
    AgentProfile("claude", model, effort)
    version = identifier(d["observed_version"])
    # Local attestation witnesses the requested name. A past reported version
    # cannot bind a moving name to the same build for a new invocation.
    if not _dated_id("claude", model) or not (
        (version and d["version_basis"] == "reported_version")
        or (version is None and d["version_basis"] == "dated_model_id")
    ):
        raise ValueError("model_version_unverified")
    if identities.get(model) != [("anthropic", version)]:
        raise ValueError("registry_version_mismatch")
    metrics = {}
    summaries = {}
    for phase in ("training", "evaluation"):
        summary = item[phase]
        if (not _integer(summary["attempts"]) or summary["attempts"] == 0
                or summary["registry_snapshot_attempt_counts"] != {registry_hash: summary["attempts"]}
                or any(reason in summary["reasons"] for reason in (
                    "identity_or_environment_uncertain", "execution_context_unknown",
                    "evaluation_provenance_incomplete"))):
            raise ValueError("registry_or_execution_provenance_mismatch")
        first, last = (number(summary[field]) for field in ("first_run_started_at", "last_run_started_at"))
        if (first is None or last is None or first > last
                or (phase == "training" and last >= cutoff)
                or (phase == "evaluation" and (first < cutoff or last >= end))):
            raise ValueError("cohort_time_window_inconsistent")
        success = _binary(summary["independent_success"], policy)
        n = summary["independent_benchmark_cases"]
        if (not _integer(n) or n != success["labeled"] + summary["independent_success"]["missing"]
                or n != summary["independent_runs"] or not n <= summary["associated_runs"] <= summary["attempts"]):
            raise ValueError("inconsistent_independent_units")
        summaries[phase] = {**success, "independent_cases": n}
    if not _near(item["fit"]["verified_success"], summaries["training"]["estimate"]):
        raise ValueError("fit_does_not_match_training")
    for key_name in ("cost", "latency"):
        metrics[key_name] = _metric(item["training"], policy, key_name)
    fields = (*CONTEXT, *TASK.values(), "role", "verification_protocol", "backend")
    settings = d["run_policy"]
    revision = identifier(settings["orch_commit"])
    if revision is None:
        raise ValueError("source_run_revision_unknown")
    context = {}
    for name in fields:
        value = d[name]
        if name == "stall_timeout_seconds":
            if not number(value):
                raise ValueError("cohort_context_incomplete")
        elif name != "read_only" and identifier(value) is None:
            raise ValueError("cohort_context_incomplete")
        context[name] = value
    settings = {
        **{key: _profiles(settings[key]) for key in ("planner_profile", "reviewer_profile")},
        **{key: (number(settings[key]) if key not in ("scheduler", "ranking_policy", "review",
                                                     "reset_on_retry", "budget_recorded")
                 else identifier(settings[key]) if key in ("scheduler", "ranking_policy")
                 else settings[key] if type(settings[key]) in (bool, int) and settings[key] in (0, 1) else None)
           for key in RUN_POLICY if key not in ("planner_profile", "reviewer_profile")},
    }
    settings["ranking_policy"] = settings["ranking_policy"] or "balanced"
    if (not settings["budget_recorded"] or not settings["budget_limit"] or not settings["slots"]
            or not settings["retry_limit"] or not settings["task_limit"]
            or settings["explore_rate"] is None or settings["explore_rate"] != 0
            or not settings["scheduler"] or settings["review"] is None or settings["reset_on_retry"] is None
            or not settings["planner_profile"]["backend"]):
        raise ValueError("run_policy_incomplete_or_exploratory")
    return {
        "cohort_id": key, "identity": ["anthropic", model, version], "effort": effort,
        "context": context, "run_policy": settings, "readiness": item["readiness"],
        "source_run_revision": revision,
        "relaxed_dimensions": ["benchmark_case_identity_in_protocol", "runtime_code_revision"],
        "success": {**summaries["training"], "basis": "independent_verified_run_success"},
        "holdout": summaries["evaluation"], **metrics, "peers": [],
    }


def _pair(pair, left, right, policy) -> bool:
    if pair["comparison_eligible"] is not True or left["identity"] == right["identity"]:
        return False
    if (left["context"] != right["context"] or left["run_policy"] != right["run_policy"]
            or left["source_run_revision"] != right["source_run_revision"]
            or left["effort"] != right["effort"]):
        return False
    members = {"left": left, "right": right}
    for phase in ("training", "evaluation"):
        key = "success" if phase == "training" else "holdout"
        row = pair[phase]
        n = row["labeled_matched_cases"]
        union = row["case_union"]
        sizes = [x[key]["independent_cases"] for x in members.values()]
        # Ranking uses whole-cohort success, cost and latency summaries. These
        # estimates require the same fully labeled case families on both sides.
        if (not _integer(n) or not _integer(union) or n < policy.min_units
                or not n == union == sizes[0] == sizes[1]
                or n / union < policy.min_overlap or not _near(row["case_overlap"], n / union)
                or row["eligible_overlap"] is not True or row["precise"] is not True
                or row["method"] != "paired_difference_hoeffding" or row["confidence"] != policy.confidence):
            return False
        rates = {}
        for side, member in members.items():
            marginal = _binary(row["matched_success"][side], policy, paired=True)
            if (marginal["labeled"] != n or marginal["coverage"] != 1
                    or marginal["positive"] > member[key]["positive"]
                    or n - marginal["positive"] > member[key]["labeled"] - member[key]["positive"]):
                return False
            rates[side] = marginal["estimate"]
            if phase == "evaluation":
                p, q = member["success"]["estimate"], marginal["estimate"]
                brier = (p - q) ** 2 + q * (1 - q)
                forecast = row["matched_forecasts"][side]
                if (forecast["validated"] is not True or abs(p - q) > policy.max_calibration_gap
                        or brier > .25 + 1e-12 or not _near(forecast["calibration_gap"], abs(p - q))
                        or not _near(forecast["calibrated"]["brier"], brier)
                        or not _near(forecast["fixed_baseline"]["brier"], .25)
                        or forecast["calibrated"]["n"] != n or forecast["fixed_baseline"]["n"] != n):
                    return False
        point = rates["left"] - rates["right"]
        radius = sqrt(2 * log(2 / (1 - policy.confidence)) / n)
        interval = [max(-1.0, point - radius), min(1.0, point + radius)]
        if (interval[1] - interval[0] > 2 * policy.max_interval_width
                or not _near(row["difference_left_minus_right"], point)
                or not isinstance(row["interval"], list) or len(row["interval"]) != 2
                or not all(_near(x, y) for x, y in zip(row["interval"], interval))):
            return False
    return True


@dataclass(frozen=True)
class FrozenEvidence:
    status: str
    reason: str
    # Keep the canonical, allowlisted projection, independent of the file lifetime.
    payload: str = "{}"
    bindings: tuple[tuple[str, tuple[str, ...]], ...] = ()
    rows: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    protocol_index: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))

    @property
    def record(self) -> dict:
        return json.loads(self.payload)


def _freeze_validated(artifact: dict, registry) -> FrozenEvidence:
    """Check aggregate consistency. Historical source verification is a separate operation."""
    try:
        if registry is None:
            return FrozenEvidence("policy_incompatible", "registry_unavailable")
        if (artifact["kind"] != "backtest" or artifact["method_version"] != METHOD_VERSION
                or artifact["evidence_source"]["fingerprint_method"] != FINGERPRINT_METHOD
                or not sha256(artifact["evidence_source"]["snapshot_sha256"])
                or artifact["policy"]["fixed_baselines"] != FIXED
                or artifact["cohort_definition"]["level"] != "exact"
                or artifact["cohort_definition"]["benchmark_suite_pooling"] is not True):
            return FrozenEvidence("policy_incompatible", "calibration_contract_unsupported")
        cutoff, end = (artifact["window"][key] for key in ("cutoff", "until"))
        if number(cutoff) is None or number(end) is None or cutoff >= end:
            raise ValueError("invalid_calibration_window")
        policy = _policy(artifact)
    except (KeyError, TypeError, ValueError, OverflowError):
        return FrozenEvidence("artifact_invalid", "invalid_calibration_policy_or_window")
    registry_hash = registry.content_hash
    identities = defaultdict(list)
    for model in registry.as_dict()["models"]:
        identities[model["model_id"]].append((model["provider"], model["version"]))
    cohorts, excluded = {}, {}
    for key, item in artifact["analysis"]["cohorts"].items():
        try:
            cohorts[key] = _cohort(key, item, identities, registry_hash, policy, cutoff, end)
        except (KeyError, TypeError, ValueError, OverflowError):
            excluded[key] = "cohort_evidence_unverifiable"
    for pair in artifact["analysis"]["comparisons"]:
        try:
            left, right = (cohorts[pair[key]] for key in ("left_cohort", "right_cohort"))
            if _pair(pair, left, right, policy):
                left["peers"].append(right["cohort_id"])
                right["peers"].append(left["cohort_id"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    index: dict[str, list[str]] = defaultdict(list)
    protocol_index: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key, value in sorted(cohorts.items()):
        value["peers"] = sorted(set(value["peers"]))
        if value["peers"]:
            index[value["identity"][1]].append(key)
            protocol_index[value["identity"][1], value["context"]["verification_protocol"]].append(key)
    payload = {
        "analysis_sha256": artifact["analysis_sha256"], "cutoff": cutoff, "evidence_end": end,
        "method_version": METHOD_VERSION, "source_fingerprint": artifact["evidence_source"]["snapshot_sha256"],
        "registry_hash": registry_hash, "evidence_kind": artifact["evidence_kind"],
        "thresholds": asdict(policy), "cohorts": cohorts, "excluded_cohort_count": len(excluded),
        "source_trust": "aggregate_consistency_only",
    }
    return FrozenEvidence("adaptive_supported" if index else "insufficient_evidence",
                          "aggregate_support_checked" if index else "no_validated_registry_bound_pairs",
                          canonical(payload).decode(), tuple((k, tuple(v)) for k, v in index.items()),
                          MappingProxyType({key: canonical(value) for key, value in cohorts.items()}),
                          MappingProxyType({key: tuple(rows) for key, rows in protocol_index.items()}))


def load_frozen(path: Path | None, registry) -> FrozenEvidence:
    if path is None:
        return FrozenEvidence("insufficient_evidence", "no_calibration_artifact")
    try:
        return _freeze_validated(load(path, max_bytes=MAX_ARTIFACT_BYTES), registry)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return FrozenEvidence("artifact_invalid", "calibration_load_failed")


def metadata(frozen: FrozenEvidence) -> dict:
    return {"status": frozen.status, "reason": frozen.reason,
            **{key: value for key, value in frozen.record.items() if key != "cohorts"}}


def make_policy(frozen_meta: dict, name: str, protocol: str | None, fallback: str) -> dict:
    return {"version": VERSION, "name": name, "protocol": protocol, "fallback": fallback,
            "artifact": frozen_meta, "max_age_seconds": MAX_AGE_SECONDS}


def run_policy(cfg, slots: int) -> dict:
    return {
        "slots": slots, "retry_limit": cfg.attempts_limit(), "scheduler": cfg.scheduler,
        "task_limit": cfg.max_tasks, "explore_rate": cfg.params["explore"],
        "ranking_policy": cfg.ranking_policy or "balanced", "budget_limit": cfg.max_cost, "budget_recorded": True,
        "reset_on_retry": cfg.reset_on_retry, "review": cfg.review,
        "planner_profile": _profiles(asdict(cfg.planner) if cfg.planner else {}),
        "reviewer_profile": _profiles(asdict(cfg.reviewer) if cfg.reviewer else {}),
    }


def artifact_time(artifact: dict, now, max_age=MAX_AGE_SECONDS) -> dict | None:
    if artifact["status"] != "adaptive_supported":
        return {"status": artifact["status"], "reason": artifact["reason"]}
    now = number(now)
    if now is None or now < artifact["evidence_end"]:
        return {"status": "policy_incompatible", "reason": "calibration_not_yet_available"}
    if now - artifact["cutoff"] > max_age:
        return {"status": "artifact_stale", "reason": "calibration_cutoff_too_old"}
    return None


def match(frozen: FrozenEvidence, policy: dict, candidate: dict, context: dict) -> dict:
    """Match indexed, already screened evidence to an exact recorded invocation scope."""
    artifact = policy["artifact"]
    if issue := artifact_time(artifact, context.get("evaluated_at"), policy["max_age_seconds"]):
        return issue
    if not sha256(policy["protocol"]):
        return {"status": "policy_incompatible", "reason": "explicit_evaluation_protocol_required"}
    scope = context.get("adaptive_scope") or {}
    if (context.get("subrole") != "worker" or scope.get("invocation_kind") != "rules_verified_claude"
            or scope.get("run_policy", {}).get("explore_rate") != 0):
        return {"status": "policy_incompatible", "reason": "worker_comparison_scope_unsupported"}
    profile = candidate["profile"]
    binding = candidate["constraint_evaluation"]
    model = profile["model"]
    if not model or not profile["effort"] or binding.get("registry_hash") != artifact["registry_hash"]:
        return {"status": "non_comparable", "reason": "exact_registry_profile_required"}
    expected = {
        **{key: (scope.get(key) if key in ("orch_version", "execution_protocol", "stall_timeout_seconds", "mode",
                                          "router") else context.get(key))
           for key in CONTEXT if key != "cli_version"},
        "cli_version": context.get("cli_versions", {}).get(profile["backend"]),
        **{key: (context.get("task") or {}).get(name) for name, key in TASK.items()},
        "verification_protocol": policy["protocol"], "role": context["subrole"], "backend": profile["backend"],
    }
    if any(v is None for v in expected.values()):
        return {"status": "non_comparable", "reason": "task_or_environment_unknown"}
    compatible = []
    for key in frozen.protocol_index.get((model, policy["protocol"]), ()):
        item = json.loads(frozen.rows[key])
        if (tuple(item["identity"]) == tuple(binding.get("identity") or ())
                and item["effort"] == profile["effort"] and item["context"] == expected
                and item["run_policy"] == scope.get("run_policy")):
            compatible.append(item)
    if len(compatible) == 1:
        return {"status": "adaptive_supported", "reason": "exact_worker_scope",
                "cohort": compatible[0]}
    if len(compatible) > 1:
        return {"status": "non_comparable", "reason": "ambiguous_applicable_cohorts"}
    if any(name == model for name, _ in frozen.bindings):
        return {"status": "non_comparable", "reason": "cohort_identity_effort_or_scope_mismatch"}
    return {"status": "insufficient_evidence", "reason": "no_supported_model_cohort"}


def hard_admitted(candidate: dict, registry_hash: str | None) -> bool:
    eligibility = candidate["constraint_evaluation"]
    budget = candidate["budget_admission"]
    checks = eligibility.get("constraints", [])
    evidence = budget.get("candidate_evidence", [])
    return (
        bool(registry_hash) and eligibility.get("registry_hash") == registry_hash
        and candidate.get("eligibility") == eligibility.get("status") == "eligible"
        and bool(eligibility.get("identity"))
        and all(not check["mandatory"] or check["status"] == "supported" for check in checks)
        and any(check["name"] == "availability" and check["status"] == "supported" and check["evidence"]
                for check in checks)
        and budget["status"] == "admitted" and "budget_fits" in budget["reasons"]
        and "unknown_spend_estimated" not in budget["reasons"]
        and bool(evidence) and all(item.get("source") == "operator_verified_profile_quote"
                                   and (number(item.get("usd")) or 0) > 0 for item in evidence)
        and (budget["required_reserves"]["review"] == "disabled"
             or ((number(budget.get("review_reservation_usd")) or 0) > 0
                 and bool(budget["required_reserves"]["reviewer_options"])
                 and all(item.get("source") == "operator_verified_profile_quote"
                         for item in budget["required_reserves"]["reviewer_options"])))
    )


def rank(candidates, policy: dict, baseline) -> dict:
    """Advisory Pareto-style elimination. Unused candidates cannot supply evidence."""
    registry_hash = baseline.registry_hash
    allowed = {AgentProfile(**c["profile"]): c for c in candidates if hard_admitted(c, registry_hash)}
    admitted = [item for item in baseline.ordered if item.profile in allowed]
    name = policy["name"]
    output = {
        "version": VERSION, "policy": name, "ordered": [], "steps": [],
        "recommendation": None, "fallback": None, "reasons": [],
        "status": "insufficient_evidence", "reason": "no_hard_admitted_candidates",
        "explanation": "Recommendations are advisory and conditional on the declared benchmark protocol.",
    }

    def stop(status, reason, *, fallback=True):
        output.update(status=status, reason=reason)
        if admitted and fallback and policy["fallback"] == "rules":
            output.update(recommendation=asdict(admitted[0].profile), fallback="rules",
                          ordered=[asdict(row.profile) for row in admitted])
        return output

    if policy["version"] != VERSION or name not in ORDERS or policy["fallback"] not in ("abstain", "rules"):
        return stop("policy_incompatible", "adaptive_policy_unsupported", fallback=False)
    if not admitted:
        bad = policy["artifact"]
        return stop(bad["status"] if bad["status"] != "adaptive_supported" else "insufficient_evidence",
                    bad["reason"] if bad["status"] != "adaptive_supported" else "no_hard_admitted_candidates")
    issues = [allowed[row.profile].get("adaptive_evidence") for row in admitted]
    if any(issue is None or issue["status"] != "adaptive_supported" for issue in issues):
        failures = sorted({(issue["status"], issue["reason"]) if issue else
                           ("insufficient_evidence", "candidate_evidence_missing") for issue in issues
                           if issue is None or issue["status"] != "adaptive_supported"})
        output["reasons"] = [reason for _, reason in failures]
        status, reason = failures[0]
        return stop(status, reason)

    evidence = {row.profile: issue["cohort"] for row, issue in zip(admitted, issues)}
    if len({item["cohort_id"] for item in evidence.values()}) != len(evidence) or any(
        other["cohort_id"] not in item["peers"] for p, item in evidence.items()
        for q, other in evidence.items() if p != q
    ):
        return stop("non_comparable", "no_validated_pair_for_admitted_pool")
    primary = ORDERS[name][0]
    if any(item[primary] is None for item in evidence.values()):
        return stop("insufficient_evidence", f"{primary}_interval_unavailable")
    remaining = sorted(admitted, key=lambda row: row.canonical_key)
    eliminated = []
    for dimension in ORDERS[name]:
        metrics = [evidence[row.profile][dimension] for row in remaining]
        if any(metric is None for metric in metrics) or len({metric["basis"] for metric in metrics}) != 1:
            output["steps"].append({"dimension": dimension, "state": "missing_or_incomparable"})
            continue
        if dimension == "success":
            frontier = max(metric["interval"][0] for metric in metrics)
            dismissed = [row for row, metric in zip(remaining, metrics) if metric["interval"][1] < frontier]
        else:
            frontier = min(metric["interval"][1] for metric in metrics)
            dismissed = [row for row, metric in zip(remaining, metrics) if metric["interval"][0] > frontier]
        output["steps"].append({"dimension": dimension, "state": "interval_separation" if dismissed else
                                "uncertainty_overlap", "frontier": frontier,
                                "excluded": [asdict(row.profile) for row in dismissed]})
        remaining = [row for row in remaining if row not in dismissed]
        if dismissed:
            eliminated.append(dismissed)
    ordered = [*remaining, *(row for group in reversed(eliminated) for row in group)]
    output.update(status="adaptive_supported", reason="adaptive_interval_order",
                  recommendation=asdict(ordered[0].profile),
                  ordered=[asdict(row.profile) for row in ordered],
                  tie_break="canonical_registry_identity_and_profile",
                  surviving_count=len(remaining))
    return output
