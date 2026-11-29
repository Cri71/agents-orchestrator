"""Read-only, observational policy replay. It never imputes alternative outcomes."""

from __future__ import annotations

import json
import os
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from decimal import Decimal, localcontext
from pathlib import Path
from tempfile import NamedTemporaryFile

from .adaptive import (
    LIVE_BLOCKERS,
    MAX_ARTIFACT_BYTES,
    ORDERS,
    RUN_POLICY,
    FrozenEvidence,
    _freeze_validated,
    artifact_time,
    hard_admitted,
    make_policy,
    metadata,
    number,
)
from .calibration import (
    Policy,
    _cohort_dimensions,
    _families,
    _full_run_cost,
    analyze,
    canonical,
    collect,
    digest,
    snapshot_fingerprint,
)
from .calibration_artifact import load
from .calibration_stats import binary, cost_per_success, quantiles
from .evidence import EvidenceFilters, calibration_evidence
from .execution_facts import identifier, money
from .profiles import AgentProfile
from .router import apply_adaptive, recommend, replay_ranking
from .store import EXECUTION_SCHEMA_VERSIONS


def source_check(artifact, store) -> tuple[dict, list]:
    """Rebuild against a supplied historical snapshot, independent of readiness strings."""
    definition = artifact["cohort_definition"]
    policy = Policy(**artifact["policy"]["thresholds"])
    cutoff, until = (artifact["window"][key] for key in ("cutoff", "until"))
    filters = EvidenceFilters(**definition["filters"])
    data = collect(store, filters, cutoff, until, definition["level"])
    fresh = analyze(data, cutoff=cutoff, until=until, level=definition["level"],
                    benchmark_pool=definition["benchmark_suite_pooling"], policy=policy)
    fingerprint = snapshot_fingerprint(data)
    same = fingerprint == artifact["evidence_source"]["snapshot_sha256"] and fresh == artifact["analysis"]
    return {"verified": same, "observed_source_fingerprint": fingerprint,
            "reason": "reproduced_from_supplied_snapshot" if same else "source_or_analysis_mismatch"}, (
                data["case_links"] if same else [])


def inspect(path: Path, registry, *, source=None) -> dict:
    try:
        artifact = load(path, max_bytes=MAX_ARTIFACT_BYTES)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return {**metadata(FrozenEvidence("artifact_invalid", "calibration_load_failed")),
                "live_enabled": False, "live_blockers": list(LIVE_BLOCKERS)}
    frozen = _freeze_validated(artifact, registry)
    provenance = (source_check(artifact, source)[0] if source is not None else
                  {"verified": False, "reason": "historical_snapshot_not_supplied"})
    if source is not None and not provenance["verified"]:
        frozen = FrozenEvidence("artifact_invalid", "historical_source_mismatch")
    meta = metadata(frozen)
    supported = {key for _, keys in frozen.bindings for key in keys}
    return {
        **meta, **(artifact_time(meta, time.time()) or {}),
        "supported_cohort_ids": sorted(supported),
        "supported_protocols": sorted({protocol for _, protocol in frozen.protocol_index}),
        "historical_source": provenance, "live_enabled": False, "live_blockers": list(LIVE_BLOCKERS),
    }


def _metrics(runs, *, independent=False) -> dict:
    labels = [r["verification"]["verified_success"] if r["worker_attempt_ids"] else None for r in runs]
    independent_n = len(runs) if independent else None

    def rate(values):
        result = binary(values, .95, "first_run_per_benchmark_family" if independent else "distinct_run")
        if not independent:
            result.update(interval=None, confidence=None, method="descriptive_only")
        return result

    attempted = [r for r in runs if r["worker_attempt_ids"]]
    wall = [r["end_to_end"]["ms"] for r in attempted if r["end_to_end"]["status"] == "measured"]
    wall_coverage = Counter(r["end_to_end"]["status"] for r in attempted)
    if len(attempted) != len(runs):
        wall_coverage["not_dispatched"] = len(runs) - len(attempted)
    totals = {}
    with localcontext() as ctx:
        ctx.prec = 50
        for basis in ("actual_billed", "cli_reported", "token_estimate", "api_list_estimate"):
            by_currency = defaultdict(list)
            partial = defaultdict(Decimal)
            for r, label in zip(runs, labels):
                costs = r["non_grader_attempt_costs"]
                if quote := _full_run_cost(costs, basis):
                    currency, cost = quote
                    by_currency[currency].append((cost, label))
                else:
                    for cost in costs:
                        entry = cost[basis]
                        if entry and entry["currency"] and (amount := money(entry["amount"])) is not None:
                            partial[entry["currency"]] += amount
            complete = sum(map(len, by_currency.values()))
            totals[basis] = {"complete_runs": complete, "missing_or_partial_runs": len(runs) - complete,
                             "known_subtotals_in_partial_runs": {key: str(value) for key, value in partial.items()},
                             "currencies": {}}
            for currency, pairs in sorted(by_currency.items()):
                labeled = [(amount, yes) for amount, yes in pairs if yes is not None]
                ratio = (cost_per_success(labeled, .95, 20) if labeled and
                         len(labeled) == sum(yes is not None for yes in labels) else None)
                if ratio is not None and not independent:
                    ratio.update(interval=None, confidence=None, method="descriptive_only")
                totals[basis]["currencies"][currency] = {
                    "complete": len(pairs), "missing_or_partial": len(runs) - len(pairs),
                    "subtotal": str(sum((amount for amount, _ in pairs), Decimal(0))),
                    "cost_per_verified_success": ratio,
                }

    def review_outcome(run):
        value = run["review"]["mandatory_failure"]
        return None if value is None else not value

    return {"runs": len(runs), "independent_case_units": independent_n,
            "verified_success": rate(labels),
            "retry": rate(r["retry_count"] > 0 if r["worker_attempt_ids"] else None for r in runs),
            "required_review_completion": rate(review_outcome(r) for r in runs if r["review"]["required"]),
            "duration_ms": {**quantiles(wall, .95, independent=independent),
                            "coverage": dict(wall_coverage)},
            "run_cost": totals}


def _routing_coverage(records, attempts) -> dict:
    """Count logged decisions and dispatch coverage by distinct request and run."""
    requests, dispatched_requests = set(), set()
    runs, dispatched_runs = set(), set()
    abstention_reasons, candidate_reasons = Counter(), Counter()
    counts = Counter()
    for row, record in records:
        run = row["run_id"]
        request = (run, row["task_id"])
        requests.add(request)
        runs.add(run)
        counts["decisions"] += 1
        counts["recommended"] += record.get("recommendation") is not None
        counts["selected"] += record.get("selection") is not None
        counts["abstained"] += record.get("abstained") is True
        if record.get("abstained") is True:
            counts["abstained_without_dispatch"] += row["attempt_id"] is None
            abstention_reasons[identifier(record.get("reason")) or "unknown"] += 1
            candidate_reasons.update({code for candidate in record["candidates"]
                                      for reason in candidate.get("reasons", ())
                                      if (code := identifier(reason)) is not None})
        if row["attempt_id"] is not None:
            dispatched_requests.add(request)
            dispatched_runs.add(run)
            counts["dispatched"] += 1
            attempt = attempts.get(row["attempt_id"])
            outcome = attempt.outcome if attempt is not None else {}
            for field, evidence in (("executed", "subprocess_started"), ("completed", "subprocess_completed")):
                value = outcome.get(evidence)
                counts[field] += value is True
                counts[f"unknown_{field}"] += value is None

    def coverage(units, dispatched):
        return {"eligible": len(units), "dispatched": len(dispatched),
                "coverage": len(dispatched) / len(units) if units else None}

    return {
        **{key: counts[key] for key in ("decisions", "recommended", "selected", "abstained",
                                       "abstained_without_dispatch", "dispatched", "executed", "completed",
                                       "unknown_executed", "unknown_completed")},
        "abstention_rate": counts["abstained"] / counts["decisions"] if counts["decisions"] else None,
        "abstention_reasons": dict(abstention_reasons), "abstention_candidate_reasons": dict(candidate_reasons),
        "requests": coverage(requests, dispatched_requests), "runs": coverage(runs, dispatched_runs),
    }


def _recommendations(record, frozen, meta, protocol, fixed, fallback):
    recommendations = {}
    expected = record["policy"]["ranking_policy"]
    for name in ORDERS:
        policy = {**record["policy"], "ranking_policy": {**expected, "name": name}}
        policy.pop("adaptive", None)
        baseline = replay_ranking(record["candidates"], policy)
        allowed = {AgentProfile(**c["profile"]) for c in record["candidates"]
                   if hard_admitted(c, baseline.registry_hash)}
        baseline_selection = next((asdict(row.profile) for row in baseline.ordered if row.profile in allowed), None)
        recommendations[f"rules:{name}"] = (baseline_selection, None)
        version = {**record, "policy": policy, "candidates": [dict(c) for c in record["candidates"]]}
        advice = apply_adaptive(version, frozen, make_policy(meta, name, protocol, fallback), baseline)
        recommendations[f"adaptive:{name}"] = (advice["recommendation"], advice["adaptive_ranking"]["fallback"])
    recommendations["fixed"] = (asdict(fixed) if fixed in allowed else None, None)
    if "adaptive" in record["policy"] and record.get("router_mode") == "shadow":
        value, _ = recommend(record["candidates"], record["policy"])
        if value != record.get("recommendation"):
            value = None
        recommendations["recorded_adaptive_shadow"] = (
            value, record.get("adaptive_ranking", {}).get("fallback") if value else None)
    for key, (profile, rules) in recommendations.items():
        yield key, profile, rules, profile is not None and AgentProfile(**profile) not in allowed


def evaluate(store, path: Path, registry, *, protocol: str, until: float, fixed: AgentProfile,
             data_kind: str, fallback: str = "abstain", source=None) -> dict:
    if store.schema_version() not in EXECUTION_SCHEMA_VERSIONS:
        raise ValueError("routing evaluation requires Schema v4 or v5")
    artifact = load(path, max_bytes=MAX_ARTIFACT_BYTES)
    frozen = _freeze_validated(artifact, registry)
    meta = metadata(frozen)
    end = artifact["window"]["until"]
    if end is None or until <= end:
        raise ValueError("evaluation deadline must follow the calibration holdout deadline")
    source_result, source_links = (source_check(artifact, source) if source is not None else
                                   ({"verified": False, "reason": "historical_snapshot_not_supplied"}, []))
    if source is not None and not source_result["verified"]:
        frozen = FrozenEvidence("artifact_invalid", "historical_source_mismatch")
        meta = {**meta, **metadata(frozen)}
    effective_kind = "synthetic" if "synthetic" in (data_kind, artifact["evidence_kind"]) else "historical"
    exclusions = Counter()
    store.conn.execute("BEGIN")
    try:
        records = []
        for row in store.adaptive_evaluation_rows(end, until):
            record = json.loads(row["decision_json"])
            if (record.get("router_version") not in (3, 4)
                    or record.get("router_mode") not in ("rules", "shadow")
                    or record.get("registry_hash") != registry.content_hash
                    or record["policy"].get("ranking_registry_hash") != registry.content_hash
                    or record.get("context", {}).get("subrole", "worker") != "worker"):
                exclusions["incompatible_decision"] += 1
                continue
            # Rules startup can abstain before it builds an invocation context.
            evaluated = number(record["context"].get("evaluated_at", row["created_at"]))
            if evaluated is None:
                exclusions["incompatible_decision"] += 1
                continue
            if evaluated < end:
                exclusions["decision_precedes_frozen_evidence"] += 1
                continue
            if evaluated >= until:
                exclusions["decision_outside_observation_window"] += 1
                continue
            records.append((row, record))
        data = calibration_evidence(store, EvidenceFilters(role="worker", since=end, until=until),
                                    level="exact", include_run_ids=tuple(row["run_id"] for row, _ in records))
    finally:
        store.conn.rollback()
    scoped_runs = data["runs"]
    eligible_runs = {}
    routing_run_ids = {row["run_id"] for row, _ in records}
    routing_run_ids.update(obs.run_id for obs in data["observations"]
                           if obs.dimensions["router"] in ("rules", "shadow"))
    families, seen = _families(scoped_runs, [*source_links, *data["case_links"]], end, until)
    for run_id, run in scoped_runs.items():
        if run_id not in routing_run_ids:
            continue
        if run["created_at"] < end or run["finished_at"] is None or run["available_at"] >= until:
            exclusions["outside_observation_window"] += 1
        elif families.get(run_id) in seen:
            exclusions["previously_seen_benchmark_family"] += 1
        else:
            eligible_runs[run_id] = run
    by_attempt = {obs.attempt_id: obs for obs in data["observations"]}
    choices = defaultdict(lambda: defaultdict(list))
    counts = defaultdict(Counter)
    strata = defaultdict(set)
    stratum_records = defaultdict(list)
    stratum_definitions = {}
    for row, record in records:
        run = eligible_runs.get(row["run_id"])
        if run is None:
            continue
        run_dimensions = data["run_dimensions"][row["run_id"]]
        scope = record["context"].get("adaptive_scope")
        if scope is None and record.get("router_mode") == "rules":
            record["context"]["adaptive_scope"] = {
                "invocation_kind": "rules_verified_claude", "router": "rules",
                **{key: run_dimensions[key] for key in ("orch_version", "execution_protocol",
                                                       "stall_timeout_seconds", "mode")},
                "run_policy": {**{key: run["run_policy"][key] for key in RUN_POLICY},
                               "ranking_policy": run["run_policy"]["ranking_policy"] or "balanced"},
            }
        dimensions, _ = _cohort_dimensions(run_dimensions, run, "exact", True)
        definition = {
            "protocol": dimensions["verification_protocol"],
            "workspace": run_dimensions["workspace"], "topology": run_dimensions["topology"],
            "permissions": run_dimensions["permission_profile"], "run_policy": run["run_policy"],
            "pool": sorted((c["profile"] for c in record["candidates"] if c.get("profile")), key=canonical),
        }
        stratum = digest(definition)
        stratum_definitions[stratum] = definition
        stratum_records[stratum].append((row, record))
        strata[row["run_id"]].add(stratum)
        for key, profile, fallback_used, violation in _recommendations(record, frozen, meta, protocol, fixed, fallback):
            count = counts[stratum, key]
            count["decisions"] += 1
            count["abstentions"] += profile is None
            count["rules_fallbacks"] += fallback_used == "rules"
            count["hard_constraint_violations"] += violation
            count["budget_violations"] += violation and any(
                profile == c["profile"] and c["budget_admission"]["status"] != "admitted"
                for c in record["candidates"])
            count["capability_or_permission_violations"] += violation and any(
                profile == c["profile"] and any(check["mandatory"] and check["status"] != "supported"
                                                for check in c["constraint_evaluation"]["constraints"])
                for c in record["candidates"])
            actual = {name: row[name] for name in ("backend", "model", "effort")} if row["attempt_id"] else None
            attempt = by_attempt.get(row["attempt_id"])
            observed = attempt.requested_and_observed if attempt is not None else {}
            identity = next((c["constraint_evaluation"].get("identity") for c in record["candidates"]
                             if c["profile"] == profile), None)
            agreement = (profile is not None and actual == profile and not violation
                         and bool(identity) and observed.get("observed_version") == identity[2]
                         and protocol == dimensions["verification_protocol"]
                         and observed.get("observed_model") == profile["model"]
                         and observed.get("observed_effort") == profile["effort"]
                         and not any(observed.get(key) for key in
                                     ("model_conflict", "effort_conflict", "version_conflict")))
            choices[stratum, key][row["run_id"]].append((row["attempt_id"], agreement))
    results = {}
    for (stratum, key), count in sorted(counts.items()):
        relevant = choices[stratum, key]
        matches, kept = [], set()
        for run_id in sorted(relevant, key=lambda value: (eligible_runs[value]["created_at"], value)):
            run = eligible_runs[run_id]
            rows = relevant[run_id]
            family = families.get(run_id)
            if (len(strata[run_id]) == 1 and run["worker_attempt_ids"]
                    and {a_id for a_id, _ in rows} == set(run["worker_attempt_ids"])
                    and all(agree for _, agree in rows)
                    and run["worker_profile_count"] == 1 and (not family or family not in kept)):
                matches.append(run)
                if family:
                    kept.add(family)
        independent = bool(matches) and source_result["verified"] and all(
            families.get(run["run_id"]) for run in matches)
        known_matching = sum(r["verification"]["verified_success"] is not None for r in matches)
        successes = sum(r["verification"]["verified_success"] is True for r in matches)
        n = len(relevant)
        results.setdefault(stratum, {})[key] = {
            **dict(count), "abstention_rate": count["abstentions"] / count["decisions"],
            "fallback_rate": count["rules_fallbacks"] / count["decisions"],
            "observed_agreement": _metrics(matches, independent=independent),
            "runs_without_attributable_label": n - known_matching,
            "worst_case_label_sensitivity": [successes / n, (successes + n - known_matching) / n],
        }
    return {
        "format_version": 1, "evidence_kind": effective_kind, "calibration_hash": meta.get("analysis_sha256"),
        "calibration_status": {"status": meta["status"], "reason": meta["reason"]},
        "registry_hash": registry.content_hash, "policy_versions": {"adaptive": 1, "rules": 3},
        "window": {"since": end, "until": until}, "declared_protocol": protocol, "fixed_profile": asdict(fixed),
        "source_check": source_result, "exclusions": dict(exclusions), "strata": results,
        "stratum_definitions": stratum_definitions,
        "observed_routing": _routing_coverage(
            ((row, record) for row, record in records if row["run_id"] in eligible_runs), by_attempt),
        "stratum_routing": {key: _routing_coverage(items, by_attempt) for key, items in stratum_records.items()},
        "observed_outcomes": _metrics(list(eligible_runs.values())),
        "matched_comparisons": "observed_agreement_subsets_within_recorded_conditions",
        "prediction_based_scenarios": {"status": "unused", "reason": "dispatch_forecasts_are_not_outcomes"},
        "synthetic_counterfactuals": {"status": "unavailable", "reason": "no_counterfactual_fixture_supplied"},
        "propensity_adjustment": "unavailable", "causal_effect_estimate": None,
        "worst_case_cost_and_latency": "unbounded_by_recorded_evidence",
        "live_enabled": False, "live_blockers": list(LIVE_BLOCKERS),
    }


def save_evaluation(path: Path, record: dict, *, hash_field: str = "evaluation_sha256") -> None:
    payload = {**record, hash_field: digest(record)}
    with NamedTemporaryFile(dir=path.parent, prefix=".orch-policy-eval-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(canonical(payload) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, path)
        finally:
            temporary.unlink()
