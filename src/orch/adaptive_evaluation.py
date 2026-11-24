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
from .profiles import AgentProfile
from .router import apply_adaptive, recommend, replay_ranking
from .store import SCHEMA_VERSION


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
    labels = [r["verification"]["verified_success"] for r in runs]
    independent_n = len(runs) if independent else None

    def rate(values):
        result = binary(values, .95, "first_run_per_benchmark_family" if independent else "distinct_run")
        if not independent:
            result.update(interval=None, confidence=None, method="descriptive_only")
        return result

    wall = [r["end_to_end"]["ms"] for r in runs if r["end_to_end"]["status"] == "measured"]
    totals = {}
    with localcontext() as ctx:
        ctx.prec = 50
        for basis in ("actual_billed", "cli_reported", "token_estimate", "api_list_estimate"):
            money = defaultdict(list)
            for r, label in zip(runs, labels):
                if quote := _full_run_cost(r["non_grader_attempt_costs"], basis):
                    currency, cost = quote
                    money[currency].append((cost, label))
            totals[basis] = {"complete_runs": sum(map(len, money.values())),
                             "missing_or_partial_runs": len(runs) - sum(map(len, money.values())),
                             "currencies": {}}
            for currency, pairs in sorted(money.items()):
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
            "retry": rate(r["retry_count"] > 0 for r in runs),
            "required_review_completion": rate(review_outcome(r) for r in runs if r["review"]["required"]),
            "duration_ms": {**quantiles(wall, .95, independent=independent),
                            "coverage": dict(Counter(r["end_to_end"]["status"] for r in runs))},
            "run_cost": totals}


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
    if store.schema_version() != SCHEMA_VERSION:
        raise ValueError(f"routing evaluation requires Schema v{SCHEMA_VERSION}")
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
    store.conn.execute("BEGIN")
    try:
        data = calibration_evidence(store, EvidenceFilters(role="worker", since=end, until=until),
                                    level="exact")
        records = store.adaptive_evaluation_rows(end, until)
    finally:
        store.conn.rollback()
    scoped_runs = data["runs"]
    observations = defaultdict(list)
    for obs in data["observations"]:
        observations[obs.run_id].append(obs)
    eligible_runs = {}
    exclusions = Counter()
    families, seen = _families(scoped_runs, [*source_links, *data["case_links"]], end, until)
    for run_id, run in scoped_runs.items():
        if run["created_at"] < end or run["finished_at"] is None or run["available_at"] >= until:
            exclusions["outside_observation_window"] += 1
        elif families.get(run_id) in seen:
            exclusions["previously_seen_benchmark_family"] += 1
        else:
            eligible_runs[run_id] = run
    by_attempt = {obs.attempt_id: obs.requested_and_observed for obs in data["observations"]}
    choices = defaultdict(lambda: defaultdict(list))
    counts = defaultdict(Counter)
    strata = defaultdict(set)
    stratum_definitions = {}
    for row in records:
        run = eligible_runs.get(row["run_id"])
        if run is None:
            continue
        record = json.loads(row["decision_json"])
        if (record.get("router_version") not in (3, 4) or record.get("registry_hash") != registry.content_hash
                or record["policy"].get("ranking_registry_hash") != registry.content_hash
                or record.get("context", {}).get("subrole") != "worker"):
            exclusions["incompatible_decision"] += 1
            continue
        obs = observations[row["run_id"]][0]
        scope = record["context"].get("adaptive_scope")
        if scope is None and record.get("router_mode") == "rules":
            record["context"]["adaptive_scope"] = {
                "invocation_kind": "rules_verified_claude", "router": "rules",
                **{key: obs.dimensions[key] for key in ("orch_version", "execution_protocol",
                                                      "stall_timeout_seconds", "mode")},
                "run_policy": {**{key: run["run_policy"][key] for key in RUN_POLICY},
                               "ranking_policy": run["run_policy"]["ranking_policy"] or "balanced"},
            }
        if record["context"].get("evaluated_at", -1) < end:
            exclusions["decision_precedes_frozen_evidence"] += 1
            continue
        dimensions, _ = _cohort_dimensions(obs, run, "exact", True)
        definition = {
            "protocol": dimensions["verification_protocol"],
            "workspace": obs.dimensions["workspace"], "topology": obs.dimensions["topology"],
            "permissions": obs.dimensions["permission_profile"], "run_policy": run["run_policy"],
            "pool": sorted((c["profile"] for c in record["candidates"] if c.get("profile")), key=canonical),
        }
        stratum = digest(definition)
        stratum_definitions[stratum] = definition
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
            observed = by_attempt.get(row["attempt_id"], {})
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
        "observed_outcomes": _metrics(list(eligible_runs.values())),
        "matched_comparisons": "observed_agreement_subsets_within_recorded_conditions",
        "prediction_based_scenarios": {"status": "unused", "reason": "dispatch_forecasts_are_not_outcomes"},
        "synthetic_counterfactuals": {"status": "unavailable", "reason": "no_counterfactual_fixture_supplied"},
        "propensity_adjustment": "unavailable", "causal_effect_estimate": None,
        "worst_case_cost_and_latency": "unbounded_by_recorded_evidence",
        "live_enabled": False, "live_blockers": list(LIVE_BLOCKERS),
    }


def save_evaluation(path: Path, record: dict) -> None:
    payload = {**record, "evaluation_sha256": digest(record)}
    with NamedTemporaryFile(dir=path.parent, prefix=".orch-policy-eval-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(canonical(payload) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, path)
        finally:
            temporary.unlink()
