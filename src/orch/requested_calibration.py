"""Offline calibration over requested-profile evidence, with family and time guards."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from decimal import Decimal

from . import calibration_stats as stats
from .calibration import Policy, digest
from .execution_facts import money
from .profiles import AgentProfile
from .ranking import (
    MetricEvidence,
    RankingCandidate,
    RankingEvidence,
    RankingPolicy,
    rank_candidates,
)
from .requested_evidence import number, require

KIND = "orch_requested_profile_report_v1"
FRESHNESS_SECONDS = 30 * 86400


def labels(row, as_of):
    label = row["label"]
    verdict = label["verdict"] if label and label["available_at"] < as_of else None
    functional = {"functional_pass": True, "functional_failure": False}.get(verdict)
    delivery = (False if verdict == "integrity_failure" or functional is False else
                True if functional is True and label["integrity"] is True else None)
    operational = (None if row["unresolved_invocations"] else delivery) if row["execution"] == "completed" else (
        None if row["execution"] == "unknown" else False)
    return functional, delivery, operational


def compatible_profile(row, role="worker"):
    attempts = [a for a in row["attempts"] if a["role"] == role and a["started"] is not False]
    if row["unresolved_invocations"] or not attempts or any(a["confirmed"] is None for a in attempts):
        return None
    a = attempts[0]
    if any((b["confirmed"], b["cli_version"]) != (a["confirmed"], a["cli_version"]) for b in attempts):
        return None
    return {"backend": a["backend"], **a["confirmed"], "cli_version": a["cli_version"], "role": role}


def family_index(rows):
    """Link repeated cases even when they reuse a case fingerprint under a new family name."""
    parent = {}

    def root(node):
        while node in parent:
            ancestor = parent[node]
            if ancestor in parent:
                parent[node] = parent[ancestor]
            node = ancestor
        return node

    for row in rows:
        if row["provenance"] != "controlled":
            continue
        first, second = root(("family", row["family"])), root(("case", row["case"]))
        if first != second:
            parent[max(first, second)] = min(first, second)
    return {row["id"]: root(("family", row["family"])) if row["family"] else row["id"] for row in rows}


def representatives(rows, families):
    chosen = {}
    for row in sorted(rows, key=lambda r: (r["started_at"], r["id"])):
        chosen.setdefault(families[row["id"]], row)
    return chosen


def _metric(values, policy, unit, *, decimal=False):
    known = [v for v in values if v is not None]
    return {**stats.quantiles(known, policy.confidence, independent=unit == "case_family", decimal=decimal),
            "missing": len(values) - len(known), "coverage": len(known) / len(values) if values else None}


def _resources(row, role=None):
    invoked = [a for a in row["attempts"] if a["started"] is not False and (role is None or a["role"] == role)]
    def duration(items):
        return sum(a["wall_ms"] for a in items) if items and all(a["timing"] == "measured" for a in items) else None

    durations = duration(invoked) if not row["unresolved_invocations"] else None
    usages = [a["usage"] for a in invoked]
    complete = not row["unresolved_invocations"] and invoked and all(a["started"] is True and u and u["status"] == "complete"
                               for a, u in zip(invoked, usages))
    costs = [money(a["cost_usd"]) for a in invoked]
    monetary = sum(costs, Decimal(0)) if complete and None not in costs else None
    return {
        "execution_ms": durations, "api_equivalent_usd": monetary,
        **({"worker_execution_ms": (duration([a for a in invoked if a["role"] == "worker"])
                                   if not row["unresolved_invocations"] else None)} if role is None else {}),
        "total_tokens": sum(u["input_tokens"] + u["output_tokens"] for u in usages) if complete else None,
        **{name: sum(u[key] for u in usages) if complete else None for name, key in (
            ("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
            ("cached_input_tokens", "cache_read_tokens"))},
        "uncached_input_tokens": (sum(u["input_tokens"] - u["cache_read_tokens"] - (u["cache_write_tokens"] or 0)
                                     for u in usages) if complete else None),
        "input_envelope_error": (sum(a["envelope_error"]["input"] for a in invoked)
                                 if complete and all(a["envelope_error"] for a in invoked) else None),
        "output_envelope_error": (sum(a["envelope_error"]["output"] for a in invoked)
                                  if complete and all(a["envelope_error"] for a in invoked) else None),
    }


def _ratios(resources, wall, verdicts, policy, unit):
    # Unknown independent verdicts suppress the ratio. Complete failed runs stay in its numerator.
    result = {}
    for name, values in (("cost_per_verified_success", [r["api_equivalent_usd"] for r in resources]),
                         ("time_ms_per_verified_success", wall),
                         ("tokens_per_verified_success", [r["total_tokens"] for r in resources])):
        complete = None not in values and None not in verdicts
        pairs = list(zip(map(Decimal, values), verdicts)) if complete else []
        ratio = stats.cost_per_success(pairs, policy.confidence, policy.min_units)
        if unit != "case_family":
            ratio["interval"] = None
        result[name] = {**ratio, "complete": complete}
    return result


def _summary(rows, families, as_of, policy, *, role=None, materialised=False):
    unit = "case_family" if rows[0]["provenance"] == "controlled" else "observed_run"
    selected = list(representatives(rows, families).values())
    metrics = [_resources(r, role) for r in selected]
    wall = [r["wall_ms"] if r["timing"] == "measured" else None for r in selected]
    assessment = [labels(r, as_of) for r in selected]

    def rate(values):
        result = stats.binary(values, policy.confidence, unit)
        if unit != "case_family":
            result["interval"] = None  # Daily run independence is unverified.
        return result

    result = {"observations": len(rows), "units": len(selected), "sample_unit": unit,
              "duplicates_within_family": len(rows) - len(selected),
              "resources": {k: _metric([v[k] for v in metrics], policy, unit, decimal=k == "api_equivalent_usd")
                            for k in metrics[0]},
              "unresolved_invocations": sum(r["unresolved_invocations"] for r in selected),
              "censored_wall": sum(r["timing"] == "censored" for r in selected),
              "censored_execution": sum(any(a["timing"] == "censored" for a in r["attempts"]
                                            if role is None or a["role"] == role) for r in selected)}
    if role is None:
        functional, delivery, operational = map(list, zip(*assessment))
        result.update(
            functional_success=rate(functional), independently_verified_success=rate(delivery),
            operational_success=rate(operational),
            execution_failures=rate([r["execution"] != "completed" if r["execution"] != "unknown" else None
                                     for r in selected]),
            retries=rate([None if r["retries"] is None else r["retries"] > 0 for r in selected]),
            wall_ms=_metric(wall, policy, unit), **_ratios(metrics, wall, delivery, policy, unit),
        )
    if materialised:
        result.update(
            abstentions=rate([None if r["abstentions"] is None else r["abstentions"] > 0 for r in selected]),
            independent_acceptance=rate([bool(r["label"] and r["label"]["available_at"] < as_of)
                                         for r in selected]),
        )
        resources = result["resources"]
        censored_by_metric = {"execution_ms": result["censored_execution"]}
        if role is None:
            worker_censored = sum(any(
                a["role"] == "worker" and a["started"] is not False and a["timing"] == "censored"
                for a in row["attempts"]
            ) for row in selected)
            censored_by_metric["worker_execution_ms"] = worker_censored
            if worker_censored:
                resources["worker_execution_ms"]["censored"] = worker_censored
        for name, values in resources.items():
            censored = censored_by_metric.get(name, 0)
            values["availability"] = "measured" if values["n"] else "censored" if censored else "unavailable"
        if role is None:
            result["wall_ms"]["availability"] = ("measured" if result["wall_ms"]["n"] else
                                                  "censored" if result["censored_wall"] else "unavailable")
            for name, values in (("cost_per_verified_success", [r["api_equivalent_usd"] for r in metrics]),
                                 ("time_ms_per_verified_success", wall),
                                 ("tokens_per_verified_success", [r["total_tokens"] for r in metrics])):
                ratio = result[name]
                known = [v for v in values if v is not None]
                ratio.update(
                    numerator_known_subtotal=str(sum(known)) if known else None,
                    numerator_coverage=len(known) / len(values),
                    availability=("unavailable" if not ratio["complete"] else
                                  "undefined" if ratio["estimate"] is None else
                                  "insufficient_evidence" if ratio["interval"] is None else "measured"),
                )
    return result


def _cohorts(rows, families, as_of, policy, *, materialised=False):
    groups = defaultdict(list)
    definitions = {}
    for row in rows:
        profile = compatible_profile(row)
        common = {"provenance": row["provenance"], "scope": row["scope"], "task": row["task"]}
        assigned = {"provenance": row["provenance"], "scope": row["scope"],
                    "task": {"type": None, "size": None, "difficulty": None},
                    "group": "assigned_strategy", "strategy": row["strategy"]}
        keys = [assigned]
        if profile is not None:
            keys.append({**common, "group": "requested_profile", "profile": profile, "strategy": row["strategy"]})
        keys.extend({**common, "group": "role_resources", "profile": role_profile}
                    for role in ("planner", "reviewer")
                    if (role_profile := compatible_profile(row, role)) is not None)
        for key in keys:
            ref = digest(key)
            definitions[ref] = key
            groups[ref].append(row)
    return [{"key": definitions[k], "sha256": k, **_summary(
        rows, families, as_of, policy, materialised=materialised, role=(definitions[k]["profile"]["role"]
                                          if definitions[k]["group"] == "role_resources" else None))}
            for k, rows in sorted(groups.items())]


def _fixed_pairs(training, held, train_families, held_families, cutoff, until, freshness, policy):
    def group(rows, families):
        groups = defaultdict(lambda: defaultdict(list))
        for row in rows:
            if row["provenance"] == "controlled" and row["strategy"] in ("A", "B"):
                # Include incomplete or mixed attempts in coverage. A paired unit requires both verified profiles.
                key = digest([row["scope"], row["task"], row["evaluator"]])
                groups[key][row["strategy"]].append(row)
        return {key: {arm: representatives(items, families) for arm, items in arms.items()}
                for key, arms in groups.items()}

    def pairs(grouped, key, as_of):
        arms = grouped.get(key, {})
        left, right = arms.get("A", {}), arms.get("B", {})
        matches = []
        for family in sorted(left.keys() & right.keys()):
            low, high = left[family], right[family]
            a, b = compatible_profile(low), compatible_profile(high)
            if (a and b and a["effort"] == "low" and b["effort"] == "high"
                    and all(a[k] == b[k] for k in a if k != "effort")
                    and low["edition"] == high["edition"] and low["source"] == high["source"]
                    and all(r["label"] and r["label"]["available_at"] < as_of for r in (low, high))
                    and low["label"]["protocol"] == high["label"]["protocol"]
                    and None not in (labels(low, as_of)[1], labels(high, as_of)[1])):
                matches.append((low, high))
        return matches, len(left.keys() | right.keys())

    train, test = group(training, train_families), group(held, held_families)
    output = []
    for key in sorted(train.keys() | test.keys()):
        matched, possible = pairs(train, key, cutoff)
        later, held_possible = pairs(test, key, until)
        reasons = []
        if len(matched) < policy.min_units:
            reasons.append("insufficient_training_families")
        if len(later) < policy.min_units:
            reasons.append("insufficient_holdout_families")
        if until is not None and any(r["finished_at"] < until - freshness for pair in matched for r in pair):
            reasons.append("training_stale_at_holdout_end")
        if not possible or len(matched) / possible < policy.min_overlap or (
                not held_possible or len(later) / held_possible < policy.min_overlap):
            reasons.append("insufficient_matched_overlap")
        profiles, metrics = [], []
        for i in (0, 1):
            side = [m[i] for m in matched]
            values = [labels(r, cutoff)[1] for r in side]
            rate = stats.binary(values, policy.confidence, "case_family")
            duration = [_resources(r, "worker")["execution_ms"] for r in side]
            latency = _metric(duration, policy, "case_family")
            future_latency = _metric([_resources(m[i], "worker")["execution_ms"] for m in later],
                                     policy, "case_family")
            if len({digest(compatible_profile(m[i])) for m in (*matched, *later)}) > 1:
                reasons.append("incompatible_profiles_across_windows")
            future = [labels(m[i], until)[1] for m in later]
            error = (stats.probability_errors((rate["estimate"], value) for value in future)
                     if future and rate["estimate"] is not None else None)
            held_rate = stats.binary(future, policy.confidence, "case_family")
            if any(rate_["interval"] is None or rate_["interval"][1] - rate_["interval"][0] > policy.max_interval_width
                   for rate_ in (rate, held_rate)):
                reasons.append("success_interval_too_wide")
            if any(not v["coverage"] or v["coverage"] < policy.min_coverage
                   or None in (v["p50"]["interval"] or [None]) for v in (latency, future_latency)):
                reasons.append("insufficient_latency_coverage_or_precision")
            if error is None or abs(rate["estimate"] - held_rate["estimate"]) > policy.max_calibration_gap:
                reasons.append("holdout_calibration_unverified")
            if side:
                profiles.append(compatible_profile(side[0]))
            metrics.append({"success": rate, "worker_latency_ms": latency, "holdout_success": held_rate,
                            "holdout_worker_latency_ms": future_latency, "holdout_calibration": error})
        output.append({"comparison_sha256": key, "matched_training": len(matched), "training_union": possible,
                       "registry": matched[0][0]["scope"]["registry"] if matched else None,
                       "matched_holdout": len(later), "holdout_union": held_possible, "profiles": profiles,
                       "metrics": metrics, "ready_for_offline_projection": not reasons,
                       "reasons": sorted(set(reasons))})
    return output


def split(artifact, cutoff, until, freshness_seconds):
    from .evidence_scope import decision_row
    require(all(decision_row(row) for row in artifact["rows"]),
            "benchmark evidence cannot enter requested-profile training or selection")
    require(number(cutoff), "invalid historical cutoff")
    if until is not None:
        require(number(until) and cutoff < until, "holdout end must follow the cutoff")
    require(type(freshness_seconds) is int and 0 < freshness_seconds <= FRESHNESS_SECONDS,
            "freshness must be within 30 days")
    visible = [r for r in artifact["rows"] if r["finished_at"] is not None and r["available_at"] < cutoff]
    training = [r for r in visible if r["finished_at"] >= cutoff - freshness_seconds]
    later_visible = [r for r in artifact["rows"] if r["available_at"] < until] if until is not None else visible
    train_families, held_families = family_index(visible), family_index(later_visible)
    seen = {held_families[r["id"]] for r in later_visible if r["started_at"] < cutoff}
    proposed = [r for r in later_visible if r["started_at"] >= cutoff and r["finished_at"] is not None]
    held = [r for r in proposed if held_families[r["id"]] not in seen and r["provenance"] == "controlled"]
    return visible, training, proposed, held, train_families, held_families


def report(artifact, *, cutoff, until=None, freshness_seconds=FRESHNESS_SECONDS):
    policy = Policy()
    visible, training, proposed, held, train_families, held_families = split(artifact, cutoff, until, freshness_seconds)
    comparisons = _fixed_pairs(training, held, train_families, held_families, cutoff, until, freshness_seconds, policy)
    return {"kind": KIND, "evidence_sha256": artifact["sha256"], "cutoff": cutoff, "holdout_end": until,
            "freshness_seconds": freshness_seconds, "policy": asdict(policy), "training_rows": len(training),
            "unavailable_at_cutoff": len(artifact["rows"]) - len(visible), "stale_training_rows": len(visible) - len(training),
            "unattributed_worker_rows": sum(compatible_profile(r) is None for r in training),
            "holdout_rows": len(held), "holdout_excluded_rows": len(proposed) - len(held),
            "cohorts": _cohorts(training, train_families, cutoff, policy),
            "comparisons": comparisons, "live_eligible": False,
            "readiness": "offline_projection_only" if any(c["ready_for_offline_projection"] for c in comparisons)
            else "insufficient_comparable_evidence"}


def demonstrate(report_data, snapshot, model, quote, comparison=None, *, reviewed_report=None):
    """Replay the existing ranker against hypothetical affirmative admission, offline only."""
    reg = snapshot.find(f"openai/{model}")
    published = reg.get("published", {})
    require(published.get("codex_cli_listed") and {"low", "high"} <= set(published.get("codex_cli_efforts") or ()),
            "offline candidates must be listed in the Registry")
    chosen = next((r for r in report_data["comparisons"] if r["comparison_sha256"] == comparison), None)
    require(comparison is None or chosen is not None, "unknown matched comparison")
    report_digest = digest(report_data)
    require(reviewed_report is None or reviewed_report == report_digest,
            "reviewed report digest does not match this replay")
    projected = bool(chosen and chosen["ready_for_offline_projection"] and reviewed_report)
    candidates = []
    for i, effort in enumerate(("low", "high")):
        cost = (MetricEvidence(quote, "operator_quote_same_basis", "offline_operator_quote"),)
        evidence = RankingEvidence(cost_usd=cost)
        if projected:
            require(chosen["registry"] == snapshot.content_hash and chosen["profiles"][i]["model"] == model,
                    "offline comparison differs from candidate configuration")
            basis = chosen["comparison_sha256"]
            estimate = chosen["metrics"][i]
            evidence = RankingEvidence(cost, (
                MetricEvidence(estimate["worker_latency_ms"]["p50"]["estimate"], basis, basis),), (
                MetricEvidence(estimate["success"]["estimate"], basis, basis),))
        candidates.append(RankingCandidate(AgentProfile("codex", model, effort),
                                           ("openai", model, reg["version"]),
                                           snapshot.content_hash, "eligible", "admitted", evidence=evidence))
    result = asdict(rank_candidates(tuple(candidates), RankingPolicy("balanced"), snapshot.content_hash))
    return {"kind": "orch_requested_profile_offline_ranking_v1", "admission": "hypothetical",
            "live_eligible": False, "report_sha256": report_digest, "ranking": result,
            "comparison": comparison, "readiness": report_data["readiness"],
            "projection_used": projected, "operator_review_confirmed": reviewed_report is not None}
