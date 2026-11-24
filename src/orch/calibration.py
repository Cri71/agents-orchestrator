"""Offline, chronological model evidence calibration. No dispatch integration."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal, localcontext
from itertools import combinations
from math import isfinite, log, sqrt
from statistics import fmean

from .calibration_stats import (
    binary,
    cost_per_success,
    numeric_errors,
    probability_errors,
    quantiles,
)
from .evidence import LEVELS, EvidenceFilters, Observation, calibration_evidence
from .evidence_cost import BASES
from .execution_facts import money

FORMAT = 1
METHOD_VERSION = "orch-calibration-v1.1"
FIXED = {"probability": .5, "subprocess_ms": 60_000, "cli_cost_usd": 1.0}
IDENTITY_FIELDS = {"observed_model", "observed_version", "version_basis", "requested_model"}
TIMING_FIELDS = ("subprocess", "worker_span", "queue_wait")


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


@dataclass(frozen=True)
class Policy:
    min_units: int = 20
    min_coverage: float = .8
    min_overlap: float = .8
    confidence: float = .95
    max_interval_width: float = .4
    max_calibration_gap: float = .15

    def validate(self) -> None:
        if type(self.min_units) is not int or self.min_units < 2:
            raise ValueError("minimum independent units must be at least two")
        for key, value in asdict(self).items():
            if key != "min_units" and not (0 < value <= 1 and (key != "confidence" or value < 1)):
                raise ValueError(f"invalid threshold {key}")


@dataclass
class Sample:
    run: dict
    observations: list[Observation]
    family: str | None
    aligned: bool
    case_match: tuple | None
    held_out: bool
    context_known: bool

    @property
    def first(self) -> Observation:
        return self.observations[0]

    @property
    def label(self) -> bool | None:
        return self.run["verification"]["verified_success"]

    @property
    def unit(self) -> tuple:
        return ("case", self.family) if self.family else ("run", self.run["run_id"])


def _families(runs, links, cutoff: float, until: float | None) -> tuple[dict, set]:
    """Freeze training families and use later links only to screen the holdout."""
    parent: dict[str, str] = {}

    def root(value):
        while value in parent:
            if parent[value] in parent:
                parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def node(case):
        return "id:" + case["case_identity"]

    def connect(case):
        if case["case_hash"]:
            a, b = sorted((root(node(case)), root("hash:" + case["case_hash"])))
            if a != b:
                parent[b] = a

    cases_by_run = {run_id: run["case_contexts"][0] for run_id, run in runs.items()
                    if len(run["case_contexts"]) == 1}
    training = [link for link in links if link["available_at"] < cutoff]
    for link in training:
        connect(link)
    frozen = {key: root(node(case)) for key, case in cases_by_run.items()
              if runs[key]["created_at"] < cutoff}
    if until is None:
        return frozen, set()

    visible = [link for link in links if link["available_at"] < until]
    for link in visible:
        connect(link)
    seen = {root(node(link)) for link in visible if link["run_created_at"] < cutoff}
    return {**frozen, **{key: root(node(case)) for key, case in cases_by_run.items()
                        if runs[key]["created_at"] >= cutoff}}, seen


def _cohort_dimensions(observed_dimensions, sample_run, level, benchmark_pool) -> tuple[dict, bool]:
    dimensions = {key: value for key, value in observed_dimensions.items() if key not in LEVELS[level]}
    policy = sample_run["run_policy"]
    known = (all(policy[key] is not None for key in
                 ("slots", "retry_limit", "scheduler", "review", "reset_on_retry",
                  "orch_commit", "explore_rate", "task_limit"))
             and policy["budget_recorded"] and policy["planner_profile"]["backend"] is not None)
    dimensions["run_policy"] = policy
    protocol = sample_run["verification"]["protocol"]
    cases = sample_run["case_contexts"]
    dimensions["evaluation_scope"] = "benchmark" if sample_run["benchmark_expected"] else "run_checks"
    if sample_run["benchmark_expected"]:
        dimensions["benchmark_revision"] = cases[0]["evaluation_revision"] if len(cases) == 1 else None
        known = known and dimensions["benchmark_revision"] is not None
    if benchmark_pool and len(cases) == 1:
        case, = cases
        rubric, = protocol["cases"]
        if case["evaluation_revision"] and rubric["prompts_hash"]:
            # Case identity and content remain the independent sampling and pair-matching keys.
            # Other protocol dimensions, including any configured repo checks, stay fixed.
            dimensions["verification_protocol"] = digest({
                **protocol, "cases": [{key: rubric[key] for key in ("grader_profile", "prompts_hash")}],
                "suite": case["suite"], "evaluation_revision": case["evaluation_revision"],
            })
            dimensions["evaluation_scope"] = "benchmark_suite"
    return dimensions, known


def _groups(data, cutoff, until, level, benchmark_pool):
    runs = data["runs"]
    families, pre_cutoff = _families(runs, data["case_links"], cutoff, until)
    groups: dict = {}
    excluded: Counter = Counter()
    observations: dict = defaultdict(list)
    for obs in data["observations"]:
        observations[obs.run_id].append(obs)
    for run_id, scoped in sorted(observations.items()):
        run = runs[run_id]
        held_out = run["created_at"] >= cutoff
        end = until if held_out else cutoff
        if run["finished_at"] is None or end is None or run["available_at"] >= end:
            excluded["unfinished_or_late_evidence"] += 1
            continue
        if run["created_at"] < data.get("since", float("-inf")):
            excluded["run_started_before_window"] += 1
            continue
        family = families.get(run_id)
        if held_out and family in pre_cutoff:
            excluded["case_family_seen_before_cutoff"] += 1
            continue
        by_cohort: dict = defaultdict(list)
        for obs in scoped:
            by_cohort[tuple((k, v) for k, v in obs.dimensions.items() if k not in LEVELS[level])].append(obs)
        worker_ids = set(run["worker_attempt_ids"])
        for selected in by_cohort.values():
            dimensions, known = _cohort_dimensions(selected[0].dimensions, run, level, benchmark_pool)
            key = digest(dimensions)
            groups.setdefault(key, (dimensions, known, []))
            selected.sort(key=lambda obs: (obs.started_at, obs.attempt_id))
            aligned = bool(worker_ids) and worker_ids == {obs.attempt_id for obs in selected}
            cases = run["case_contexts"]
            match = None
            if family and len(cases) == 1 and cases[0]["case_hash"]:
                tags = sorted({tuple(obs.dimensions[k] for k in ("task_type", "difficulty", "size"))
                               for obs in selected}, key=repr)
                # Unknown workload tags cannot demonstrate overlap across broadened settings.
                if all(all(value is not None for value in tag) for tag in tags):
                    match = (family, cases[0]["case_hash"], cases[0]["hidden_hash"], tuple(tags))
            groups[key][2].append(Sample(run, selected, family, aligned, match, held_out, groups[key][1]))
    return groups, dict(excluded)


def _representatives(samples: list[Sample]) -> tuple[list[Sample], dict]:
    """Choose the earliest run in each family with no knowledge of its score."""
    eligible = {}
    exclusions: Counter = Counter()
    for sample in sorted(samples, key=lambda x: (x.run["created_at"], x.run["run_id"])):
        if not sample.aligned:
            exclusions["unaligned_worker_run"] += 1
        elif any(o.outcome["excluded_by_operator"] for o in sample.observations):
            exclusions["operator_excluded_at_analysis_time"] += 1
        elif sample.run["benchmark_expected"] and not sample.family:
            exclusions["unknown_benchmark_case_family"] += 1
        elif sample.unit in eligible:
            exclusions["repeated_case_family"] += 1
        else:
            eligible[sample.unit] = sample
    return list(eligible.values()), dict(exclusions)


def _timings(timings, confidence, *, independent):
    timings = list(timings)
    measured = [t["ms"] for t in timings if t["status"] == "measured"]
    return {**quantiles(measured, confidence, independent=independent),
            "coverage": dict(Counter(t["status"] for t in timings)),
            "observations": len(timings)}


def _latency(samples, reps, confidence):
    attempts = [obs for sample in samples for obs in sample.observations]
    return {
        "attempt_distributions": {
            key: _timings((obs.timing[key] for obs in attempts), confidence, independent=False)
            for key in TIMING_FIELDS},
        "first_worker_per_unit": {
            key: _timings((s.first.timing[key] for s in reps), confidence, independent=True)
            for key in TIMING_FIELDS},
        "whole_run": {
            key: _timings((s.run[key] for s in reps), confidence, independent=True)
            for key in ("end_to_end", "execution_makespan")},
        "retried_run_end_to_end": _timings((s.run["end_to_end"] for s in reps if s.run["retry_count"]),
                                          confidence, independent=True),
        "review_phase": _timings((s.run["review"]["phase_duration"] for s in reps),
                                 confidence, independent=True),
    }


def _rate_basis_counts(entries):
    counts: Counter = Counter()
    sources: Counter = Counter()
    for _, entry in entries:
        if "rates" in entry:
            counts[digest(entry["rates"])] += 1
        else:
            sources[entry.get("source")] += 1
    for source, count in sources.items():
        counts[digest(source)] += count
    return dict(counts)


def _cost_distribution(invocations, confidence):
    result = {}
    for basis in BASES:
        per_currency = defaultdict(list)
        for costs in invocations:
            entry = costs[basis]
            if entry and (amount := money(entry["amount"])) is not None:
                per_currency[entry["currency"]].append((amount, entry))
        result[basis] = {
            currency: {
                "subtotal": str(sum((value for value, _ in entries), Decimal(0))),
                "coverage": len(entries) / len(invocations),
                "complete": sum(entry["complete"] for _, entry in entries),
                "partial": sum(not entry["complete"] for _, entry in entries),
                "missing": len(invocations) - len(entries),
                "rate_basis_counts": _rate_basis_counts(entries),
                "distribution": quantiles([value for value, _ in entries], confidence,
                                          independent=False, decimal=True),
            }
            for currency, entries in sorted(per_currency.items())
        }
    return {
        "attempts": len(invocations), "by_basis": result,
        "basis_missing": {basis: len(invocations) - sum(
            summary["complete"] + summary["partial"] for summary in result[basis].values())
            for basis in BASES},
    }


def _full_run_cost(costs, basis):
    quotes = [attempt[basis] for attempt in costs]
    if not quotes or any(not entry or not entry["complete"] for entry in quotes):
        return None
    currencies = {entry["currency"] for entry in quotes}
    values = [money(entry["amount"]) for entry in quotes]
    if len(currencies) != 1 or None in values:
        return None
    return next(iter(currencies)), sum(values, Decimal(0))


def _run_cost_estimates(reps, policy, field):
    result = {}
    labeled = sum(sample.label is not None for sample in reps)
    for basis in BASES:
        by_currency = defaultdict(list)
        for sample in reps:
            if (quote := _full_run_cost(sample.run[field], basis)) is not None:
                currency, value = quote
                by_currency[currency].append((value, sample.label))
        result[basis] = {}
        for currency, entries in sorted(by_currency.items()):
            paired = [(cost, label) for cost, label in entries if label is not None]
            result[basis][currency] = {
                "subtotal_complete_runs": str(sum((cost for cost, _ in entries), Decimal(0))),
                "complete_runs": len(entries), "missing_or_partial_runs": len(reps) - len(entries),
                "coverage": len(entries) / len(reps),
                "distribution": quantiles([cost for cost, _ in entries], policy.confidence,
                                          independent=True, decimal=True),
                "cost_per_verified_success": (
                    cost_per_success(paired, policy.confidence, policy.min_units)
                    if len(paired) == labeled and labeled else None),
                "paired_labeled_runs": len(paired),
            }
    return result


def _cost_scope(reps, policy, field):
    return {
        "recorded_attempt_costs": _cost_distribution([cost for sample in reps for cost in sample.run[field]],
                                                    policy.confidence),
        "complete_runs_by_basis": _run_cost_estimates(reps, policy, field),
    }


def _costs(samples, reps, policy):
    attempts = [obs.costs for sample in samples for obs in sample.observations]
    with localcontext() as ctx:
        ctx.prec = 50
        coverage = _cost_distribution(attempts, policy.confidence)
        return {
            "selected_attempts": coverage,
            "known_cli_cost_subtotal": {
                currency: stats["subtotal"] for currency, stats in coverage["by_basis"]["cli_reported"].items()},
            "estimated_cost_subtotal_by_basis": {
                basis: {currency: stats["subtotal"] for currency, stats in coverage["by_basis"][basis].items()}
                for basis in ("token_estimate", "api_list_estimate")},
            "retry_and_review_inclusive": _cost_scope(reps, policy, "non_grader_attempt_costs"),
            "retry_inclusive_excluding_review": _cost_scope(reps, policy, "non_reviewer_attempt_costs"),
            "actual_billed_available": any(a["actual_billed"] is not None for a in attempts),
        }


def _number(value, *, probability=False):
    return (value if type(value) in (int, float) and isfinite(value)
            and 0 <= value and (not probability or value <= 1) else None)


def _actual_dispatch(sample: Sample) -> dict:
    obs = sample.first
    timing = obs.timing["subprocess"]
    cost = obs.costs["cli_reported"]
    accepted = obs.outcome["task_accepted_this_attempt"]
    if obs.outcome["task_marked_done"] and not any(
        worker.task_id == obs.task_id and worker.outcome["task_accepted_this_attempt"] is True
        for worker in sample.observations
    ):
        accepted = None
    return {
        "subprocess_ms": timing["ms"] if timing["status"] == "measured" else None,
        "cli_cost_usd": (float(amount) if cost and cost["complete"] and cost["currency"] == "USD"
                         and (amount := money(cost["amount"])) is not None and isfinite(float(amount))
                         else None),
        "acceptance": accepted,
    }


def _dispatch_fit(reps):
    outcomes = [_actual_dispatch(sample) for sample in reps]
    duration = sorted(value for row in outcomes if (value := row["subprocess_ms"]) is not None)
    cost = sorted(value for row in outcomes if (value := row["cli_cost_usd"]) is not None)
    accepted = [row["acceptance"] for row in outcomes if row["acceptance"] is not None]
    return {
        "subprocess_ms": duration[(len(duration) - 1) // 2] if duration else None,
        "cli_cost_usd": cost[(len(cost) - 1) // 2] if cost else None,
        "acceptance": fmean(accepted) if accepted else None,
    }


def _forecast_exclusion(sample: Sample, frozen: dict) -> str | None:
    source = frozen["pred_source"]
    if source is None:
        return "missing_dispatch_source"
    if source not in ("hardcoded", "bundled", "local", "blended"):
        return "unknown_dispatch_source"
    generated = sample.run["bundle_generated_at"]
    if generated and source != "hardcoded":
        try:
            parsed = datetime.fromisoformat(generated.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return "invalid_bundle_timestamp"
            if parsed.timestamp() > sample.first.started_at:
                return "bundle_generated_after_dispatch"
        except (ValueError, OverflowError, OSError):
            return "invalid_bundle_timestamp"
    return None


def _dispatch_diagnostics(reps, predictions, fitted, confidence) -> dict:
    sources: Counter = Counter()
    bundles: Counter = Counter()
    bundle_revisions: Counter = Counter()
    exclusions: Counter = Counter()
    joined = []
    for sample in reps:
        frozen = predictions[sample.first.attempt_id]
        sources[frozen["pred_source"] or "unknown"] += 1
        bundles[sample.run["bundle_source"] or "unknown"] += 1
        if sample.run["bundle_trainer_commit"] or sample.run["bundle_generated_at"]:
            bundle_revisions[(sample.run["bundle_trainer_commit"], sample.run["bundle_generated_at"])] += 1
        exclusion = _forecast_exclusion(sample, frozen)
        if exclusion:
            exclusions[exclusion] += 1
        joined.append((frozen, _actual_dispatch(sample), exclusion))
    metrics = {}
    for key, pred_key, fixed in (
        ("subprocess_ms", "pred_ms", FIXED["subprocess_ms"]),
        ("cli_cost_usd", "pred_cost", FIXED["cli_cost_usd"]),
        ("acceptance", "pred_success", FIXED["probability"]),
    ):
        probability = key == "acceptance"
        score = probability_errors if probability else numeric_errors
        actual_known = [(row, actual[key], exclusion) for row, actual, exclusion in joined
                        if actual[key] is not None]
        paired = [(pred, actual) for row, actual, exclusion in actual_known if exclusion is None
                  and (pred := _number(row[pred_key], probability=probability)) is not None]
        calibratable = fitted.get(key)
        metrics[key] = {
            "observed_n": len(actual_known), "missing_forecasts_on_observed": len(actual_known) - len(paired),
            "frozen_predictor": score(paired, confidence),
            "fixed_baseline_same_rows": score(((fixed, y) for _, y in paired), confidence),
            "calibrated_same_rows": score(((calibratable, y) for _, y in paired
                                           if calibratable is not None), confidence),
            "calibrated_all_observed": score(((calibratable, y) for _, y, _ in actual_known
                                              if calibratable is not None), confidence),
        }
    return {
        "scope": "first_worker_in_independent_run_or_case",
        "n": len(reps), "dispatch_sources": dict(sources), "bundle_sources": dict(bundles),
        "bundle_revisions": [{"trainer_commit": commit, "generated_at": generated, "n": n}
                             for (commit, generated), n in sorted(bundle_revisions.items(), key=repr)],
        "frozen_baseline_scope": "as_deployed_dispatch_forecasts",
        "forecast_exclusions": dict(exclusions), "metrics": metrics,
        "quality": {"reason": "independent_attempt_quality_target_unavailable"},
        "prediction_interval_coverage": {"reason": "dispatch_prediction_intervals_unavailable"},
    }


def _summary(samples, policy, fit, predictions, *, holdout):
    reps, exclusions = _representatives(samples)
    unit = "first_run_per_case_family" if any(s.family for s in reps) else "distinct_run"
    attempts = [o for sample in samples for o in sample.observations]
    success = binary((s.label for s in reps), policy.confidence, unit)
    reasons = {"observational_selection_bias"}
    if not all(s.context_known for s in samples):
        reasons.add("execution_context_unknown")
    if any(o.dimensions["eligibility"] != "potentially_comparable" for o in attempts):
        reasons.add("identity_or_environment_uncertain")
    if any(s.label is not None and not s.run["verification"]["provenance_complete"] for s in reps):
        reasons.add("evaluation_provenance_incomplete")
    if success["labeled"] < policy.min_units:
        reasons.add("insufficient_independent_samples")
    if success["missing"] or not success["labeled"]:
        reasons.add("missing_independent_labels")
    if (success["coverage"] or 0) < policy.min_coverage:
        reasons.add("insufficient_label_coverage")
    if success["interval"] and success["interval"][1] - success["interval"][0] > policy.max_interval_width:
        reasons.add("insufficient_statistical_precision")
    costs = _costs(samples, reps, policy)
    if reps and not any(summary["complete_runs"] == len(reps)
                        for currencies in costs["retry_and_review_inclusive"]["complete_runs_by_basis"].values()
                        for summary in currencies.values()):
        reasons.add("missing_same_basis_cost_evidence")
    if any(o.timing["subprocess"]["status"] == "censored" for o in attempts) or any(
            s.run["end_to_end"]["status"] == "censored" for s in reps):
        reasons.add("censored_durations")
    dispatch = _dispatch_diagnostics(reps, predictions, fit or {}, policy.confidence)
    if dispatch["forecast_exclusions"] or not reps:
        reasons.add("prediction_provenance_unavailable")

    # Independent-unit intervals use the same selection for every outcome.
    rates = {}
    for key, field in (("execution_completion", "subprocess_completed"),
                       ("deterministic_attempt_check", "attempt_checks_passed")):
        rates[key] = binary((s.first.outcome[field] for s in reps), policy.confidence, unit)
    rates.update({
        "acceptance": binary((_actual_dispatch(s)["acceptance"] for s in reps), policy.confidence, unit),
        "retry": binary((s.run["retry_count"] > 0 for s in reps), policy.confidence, unit),
        "cancellation": binary((s.run["status"] == "cancelled" or any(
            o.outcome["attempt_status"] == "cancelled" for o in s.observations)
            for s in reps), policy.confidence, unit),
        "timeout": binary((any(o.outcome["subprocess_status"] in ("timeout", "stalled")
                               or o.outcome["attempt_status"] in ("timeout", "stalled")
                               for o in s.observations) for s in reps), policy.confidence, unit),
        "deterministic_run_check": binary((s.run["verification"]["final_checks_passed"]
                                           for s in reps), policy.confidence, unit),
        "reviewer_acceptance": {
            "estimate": None, "interval": None, "sample_unit": unit,
            "observations": len(reps), "explicit_rework": sum(any(
                o.outcome["reviewer_accepted"] is False for o in s.observations) for s in reps),
            "reason": "explicit_positive_acceptance_unavailable",
        },
    })
    result = {
        "attempts": len(attempts), "associated_runs": len(samples),
        "independent_runs": len(reps),
        "independent_benchmark_cases": sum(s.family is not None for s in reps),
        "first_run_started_at": min((s.run["created_at"] for s in samples), default=None),
        "last_run_started_at": max((s.run["created_at"] for s in samples), default=None),
        "exclusions": exclusions, "independent_success": success, "rates": rates,
        "phase4a_protocol_counts": dict(Counter(s.run["verification"]["protocol_id"] for s in samples)),
        "registry_snapshot_attempt_counts": dict(Counter(
            o.provenance["registry_snapshot_hash"] or "unknown" for o in attempts)),
        "attempt_outcomes_descriptive": {
            key: dict(Counter(str(o.outcome[key]) for o in attempts))
            for key in ("subprocess_completed", "attempt_checks_passed", "reviewer_accepted", "attempt_status")},
        "cost": costs, "latency_ms": _latency(samples, reps, policy.confidence),
        "dispatch_diagnostics": dispatch,
        "reasons": sorted(reasons),
    }
    if holdout:
        labels = [s.label for s in reps if s.label is not None]
        p = fit.get("verified_success") if fit else None
        result["verification_backtest"] = {
            "missing_training_forecast_count": len(labels) if p is None else 0,
            "calibrated": probability_errors(((p, y) for y in labels if p is not None), policy.confidence),
            "fixed_baseline": probability_errors(((FIXED["probability"], y) for y in labels),
                                                 policy.confidence),
            "dispatch_predictor": {"reason": "predictor_forecasts_attempt_acceptance"},
        }
    return result, reps


def _ready(summary, policy):
    outcome = summary["independent_success"]
    return (outcome["labeled"] >= policy.min_units
            and (outcome["coverage"] or 0) >= policy.min_coverage
            and not set(summary["reasons"]).intersection({
                "identity_or_environment_uncertain", "execution_context_unknown",
                "evaluation_provenance_incomplete", "insufficient_statistical_precision"}))


def _comparison_key(dimensions):
    return digest({key: value for key, value in dimensions.items() if key not in IDENTITY_FIELDS})


def _paired(left, right, policy):
    a, b = [{s.case_match: s.label for s in units if s.case_match is not None}
            for units in (left, right)]
    shared = a.keys() & b.keys()
    labeled = sorted((key for key in shared if a[key] is not None and b[key] is not None), key=repr)
    # Include units without version evidence in the denominator. They cannot establish overlap.
    union_size = len({s.family for s in (*left, *right) if s.family})
    overlap = len(labeled) / union_size if union_size else 0.0
    enough = len(labeled) >= policy.min_units and overlap >= policy.min_overlap
    matched = {"left": [a[key] for key in labeled], "right": [b[key] for key in labeled]}
    marginals = {side: binary(outcomes, policy.confidence, "matched_case_family")
                 for side, outcomes in matched.items()}
    result = {"labeled_matched_cases": len(labeled), "case_overlap": overlap,
              "case_union": union_size, "eligible_overlap": enough,
              "matched_success": marginals,
              "difference_left_minus_right": None, "interval": None, "precise": False,
              "interval_width": None, "method": "paired_difference_hoeffding",
              "confidence": policy.confidence}
    if enough:
        point = fmean(int(a[key]) - int(b[key]) for key in labeled)
        radius = sqrt(2 * log(2 / (1 - policy.confidence)) / len(labeled))
        interval = [max(-1.0, point - radius), min(1.0, point + radius)]
        width = interval[1] - interval[0]
        precise = width <= 2 * policy.max_interval_width and all(
            estimate["interval"][1] - estimate["interval"][0] <= policy.max_interval_width
            for estimate in marginals.values())
        result.update(interval_width=width, precise=precise)
        if precise:
            result.update(difference_left_minus_right=point, interval=interval)
    return result, matched


def _matched_validation(cohort, labels, policy):
    p = cohort["fit"]["verified_success"]
    calibrated = probability_errors(((p, y) for y in labels if p is not None), policy.confidence)
    fixed = probability_errors(((FIXED["probability"], y) for y in labels), policy.confidence)
    gap = abs(p - fmean(labels)) if p is not None else None
    reasons = []
    if gap is None:
        reasons.append("missing_training_forecast")
    elif gap > policy.max_calibration_gap:
        reasons.append("holdout_calibration_gap_exceeds_policy")
    if calibrated["brier"] is not None and calibrated["brier"] > fixed["brier"]:
        reasons.append("holdout_brier_worse_than_fixed")
    return {"calibration_gap": gap, "calibrated": calibrated, "fixed_baseline": fixed,
            "validated": not reasons, "reasons": reasons}


def _comparisons(cohorts, units, policy, backtest):
    contexts: dict = defaultdict(list)
    for key, cohort in cohorts.items():
        contexts[_comparison_key(cohort["dimensions"])].append(key)
    result = []
    for keys in contexts.values():
        for left, right in combinations(sorted(keys), 2):
            a, b = (cohorts[key] for key in (left, right))
            if not a["dimensions"]["observed_model"] or not b["dimensions"]["observed_model"] or (
                    a["dimensions"]["observed_model"], a["dimensions"]["observed_version"]) == (
                    b["dimensions"]["observed_model"], b["dimensions"]["observed_version"]):
                continue
            # Run-policy signatures and evaluation protocol are required to match by construction.
            pair, _ = _paired(units[left][0], units[right][0], policy)
            reasons = ["observational_selection_bias"]
            if not pair["eligible_overlap"]:
                reasons.append("insufficient_task_overlap")
            elif not pair["precise"]:
                reasons.append("insufficient_paired_precision")
            if not all(_ready(c["training"], policy) for c in (a, b)):
                reasons.append("cohort_not_comparison_ready")
                pair.update(difference_left_minus_right=None, interval=None)
            eligible = len(reasons) == 1
            if eligible:
                for c in (a, b):
                    if c["readiness"] != "calibration_validated":
                        c["readiness"] = "comparison_eligible"
            validation = None
            if eligible and backtest:
                validation, matched = _paired(units[left][1], units[right][1], policy)
                if not all(_ready(c["evaluation"], policy) for c in (a, b)):
                    validation.update(difference_left_minus_right=None, interval=None,
                                      reason="holdout_cohort_not_comparison_ready")
                elif not validation["eligible_overlap"]:
                    validation["reason"] = "insufficient_holdout_overlap"
                elif not validation["precise"]:
                    validation["reason"] = "insufficient_holdout_precision"
                else:
                    validation["matched_forecasts"] = {}
                    for side, cohort in (("left", a), ("right", b)):
                        score = _matched_validation(cohort, matched[side], policy)
                        validation["matched_forecasts"][side] = score
                        if score["validated"]:
                            cohort["readiness"] = "calibration_validated"
            result.append({"left_cohort": left, "right_cohort": right, "comparison_eligible": eligible,
                           "reasons": reasons, "training": pair, "evaluation": validation})
    return result


def analyze(data, *, cutoff: float, until: float | None, level: str,
            benchmark_pool: bool, policy: Policy) -> dict:
    """Fit training-only empirical estimators and evaluate disjoint future cases."""
    policy.validate()
    if level not in LEVELS or not isfinite(cutoff) or (
            until is not None and (not isfinite(until) or until <= cutoff)):
        raise ValueError("invalid cohort level or time window")
    groups, exclusions = _groups(data, cutoff, until, level, benchmark_pool)
    cohorts = {}
    units = {}
    for key, (dimensions, _, samples) in sorted(groups.items()):
        training = [sample for sample in samples if not sample.held_out]
        evaluation = [sample for sample in samples if sample.held_out]
        train, train_units = _summary(training, policy, None, data["predictions"], holdout=False)
        fit = {**_dispatch_fit(train_units), "verified_success": train["independent_success"]["estimate"]}
        readiness = "insufficient_evidence" if (
            train["independent_success"]["labeled"] < policy.min_units) else "descriptive_only"
        missing = set(train["reasons"])
        if not any(s.case_match for s in train_units):
            missing.add("insufficient_task_overlap")
        kind = ("identity_uncertain" if dimensions["eligibility"] != "potentially_comparable" else
                "non_comparable" if "execution_context_unknown" in missing or not train_units else
                "explicitly_broadened" if LEVELS[level] or dimensions["evaluation_scope"] == "benchmark_suite"
                else "exact")
        result = {
            "dimensions": dimensions, "kind": kind,
            "relaxed_dimensions": list(LEVELS[level]) + (
                ["benchmark_case_identity_in_protocol"] if dimensions["evaluation_scope"] == "benchmark_suite"
                else []),
            "training": train, "fit": fit, "readiness": readiness,
            "reasons": sorted(missing),
        }
        eval_units = []
        if until is not None:
            result["evaluation"], eval_units = _summary(
                evaluation, policy, fit, data["predictions"], holdout=True)
        cohorts[key] = result
        units[key] = (train_units, eval_units)
    comparisons = _comparisons(cohorts, units, policy, until is not None)
    for cohort in cohorts.values():
        if cohort["readiness"] in ("insufficient_evidence", "descriptive_only"):
            cohort["reasons"] = sorted(set(cohort["reasons"]) | {"no_eligible_comparison"})
    protocols = {c["dimensions"]["verification_protocol"] for c in cohorts.values()}
    reasons = ["observational_selection_bias"]
    if len(protocols) > 1:
        reasons.append("evaluation_protocol_mismatch")
    if not any(c["training"]["independent_success"]["labeled"] >= policy.min_units for c in cohorts.values()):
        reasons.append("insufficient_independent_samples")
    if until is not None and not any(c["evaluation"]["independent_success"]["labeled"] >= policy.min_units
                                    for c in cohorts.values()):
        reasons.append("insufficient_holdout_data")
    return {"cohorts": cohorts, "comparisons": comparisons, "split_exclusions": exclusions,
            "reasons": reasons, "scoped_attempts": len(data["observations"]),
            "scoped_runs": len(data["runs"])}


def collect(store, filters: EvidenceFilters, cutoff: float, until: float | None, level: str):
    """Load one read-only SQLite snapshot, with an indexed run scope when available."""
    if not isfinite(cutoff) or (until is not None and (not isfinite(until) or until <= cutoff)):
        raise ValueError("evaluation end must follow a finite cutoff")
    if filters.until is not None:
        raise ValueError("use the analysis window for the exclusive end")
    if filters.since is not None and filters.since >= cutoff:
        raise ValueError("analysis start must precede the cutoff")
    data = calibration_evidence(store, replace(filters, until=until if until is not None else cutoff), level=level)
    if filters.since is not None:
        data["since"] = filters.since
    return data


def snapshot_fingerprint(data) -> str:
    """Hash a canonical projection. Runtime paths and the database file stay out of artifacts."""
    payload = hashlib.sha256()
    for run_id, run in sorted(data["runs"].items()):
        payload.update(canonical(["run", run_id, run]) + b"\n")
    for link in data["case_links"]:
        payload.update(canonical(["benchmark_family_link", link]) + b"\n")
    for obs in sorted(data["observations"], key=lambda row: (row.run_id, row.attempt_id)):
        payload.update(canonical(["attempt", vars(obs), data["predictions"][obs.attempt_id]]) + b"\n")
    return payload.hexdigest()
