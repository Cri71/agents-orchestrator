"""Read frozen routine assignments and their native measurements offline."""

from collections import Counter, defaultdict
from itertools import combinations
from math import comb

from . import benchmark_manifest as manifest, calibration_stats as stats
from .requested_evidence import require


def _native(row):
    if row["process_started"] is not True:
        return "unknown"
    if row["launcher_termination"] == "exit" and row["exit_code"] is not None:
        return "success" if row["exit_code"] == 0 else "failure"
    if row["launcher_termination"] == "signal":
        return "failure"
    return "unknown"


def _functional(result):
    measurement = result.get("measurement", {})
    return measurement.get("functional") if measurement.get("stage") == "completed" else None


def _worker(result):
    attempts = (result.get("measurement", {}).get("usage") or {}).get("attempts", [])
    return next((row for row in attempts if row["role"] == "worker"), {})


def _summary(cells):
    worker = []
    launches = []
    for _, result in cells:
        measurement = result.get("measurement", {})
        attempts = (measurement.get("usage") or {}).get("attempts", [])
        worker.append(_worker(result))
        launches.extend(row for row in attempts if row["process_started"] is True)
        for verification in measurement.get("verifications", {}).values():
            exit_code = verification["cli_exit_code"]
            if verification.get("process_started", exit_code is not None) is True:
                counts = verification["observations"].get("token_counts") or {}
                launches.append({"role": "verification", "process_started": True,
                                 "exit_code": exit_code, "wall_ms": None,
                                 "launcher_termination": verification.get("launcher_termination", "exit"),
                                 "input_tokens": counts.get("input_tokens"), "output_tokens": counts.get("output_tokens"),
                                 "cached_input_tokens": counts.get("cached_input_tokens"),
                                 "api_equivalent_usd": verification.get("api_equivalent_usd")})
    resource = {}
    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "api_equivalent_usd"):
        values = [row[key] for row in launches if row.get(key) is not None]
        resource[key] = {"measured": len(values), "missing_for_confirmed_launches": len(launches) - len(values),
                         "subtotal": sum(values) if values else None}
    verdicts = [_functional(result) for _, result in cells]
    accepted = sum(result.get("outcome") == "passed" for _, result in cells)
    costs = resource["api_equivalent_usd"]
    complete = all(result.get("measurement", {}).get("stage") == "completed" for _, result in cells)
    expected = sum(sum(cell["expected"].values()) + manifest.verification_count(cell["config"])
                   for cell, _ in cells)
    return {
        "assigned": len(cells),
        "outcomes": dict(Counter(result["outcome"] for _, result in cells)),
        "stages": dict(Counter(result.get("measurement", {}).get("stage", "unknown") for _, result in cells)),
        "failure_attribution": dict(Counter(result["measurement"]["failure"] for _, result in cells
                                            if result.get("measurement", {}).get("failure") is not None)),
        "functional": stats.binary([None if value is None else value == "pass" for value in verdicts], .95, "family"),
        "accepted_assignments": accepted,
        "confirmed_native_launches": len(launches),
        "native_outcomes_by_role": {role: dict(Counter(
            _native(row) for row in launches if row["role"] == role)) for role in ("verification", "planner", "worker", "reviewer")},
        "worker_native_outcomes": dict(Counter(_native(row) if row else "unknown" for row in worker)),
        "worker_wall_ms": stats.quantiles([row["wall_ms"] for row in worker
                                         if row.get("timing") == "measured" and row["wall_ms"] is not None],
                                        .95, independent=True),
        "verification_wall_ms": None,
        "resources": resource,
        "api_equivalent_cost_per_accepted": (costs["subtotal"] / accepted
                                             if accepted and complete and len(launches) == expected
                                             and not costs["missing_for_confirmed_launches"]
                                             else None),
    }


def report(archive, batch):
    plan = manifest._load(archive, batch)
    require(plan["scope"].get("protocol") in manifest.ROUTINE_PROTOCOLS, "not a hardened routine batch")
    groups = defaultdict(list)
    families = defaultdict(dict)
    for cell, state in zip(plan["cells"], manifest.status(archive, batch), strict=True):
        outcome = state["status"]
        result = (archive.read(f"result-{batch}-{cell['id']}.json") if outcome == "recorded" else {"outcome": outcome})
        window, worker = cell["window"], cell["config"]["worker"]
        groups[window, worker].append((cell, result))
        require(worker not in families[window, cell["family"]], "ambiguous matching profile")
        families[window, cell["family"]][worker] = result

    pairs = []
    for window in sorted({window for window, _ in groups}):
        profiles = sorted(worker for split, worker in groups if split == window)
        for left, right in combinations(profiles, 2):
            assigned = [values for (split, _), values in families.items() if window == split
                        and {left, right} <= values.keys()]
            verdicts = [tuple(_functional(values[arm]) for arm in (left, right))
                        for values in assigned]
            known = [pair for pair in verdicts if None not in pair]
            worker_pairs = [(_worker(values[left]), _worker(values[right])) for values in assigned]
            latency_delta = [b["wall_ms"] - a["wall_ms"] for a, b in worker_pairs
                             if all(row.get("timing") == "measured" and row["wall_ms"] is not None for row in (a, b))]
            cost_delta = [b["api_equivalent_usd"] - a["api_equivalent_usd"] for a, b in worker_pairs
                          if all(row.get("api_equivalent_usd") is not None for row in (a, b))]
            left_only = known.count(("pass", "fail"))
            right_only = known.count(("fail", "pass"))
            discordant = left_only + right_only
            p_value = (min(1., 2 * sum(comb(discordant, n) for n in range(min(left_only, right_only) + 1))
                           / 2 ** discordant) if known else None)
            pairs.append({"window": window, "profiles": [left, right], "assigned_pairs": len(assigned),
                          "evaluated_pairs": len(known), "missing_pairs": len(assigned) - len(known),
                          "left_only_pass": left_only, "right_only_pass": right_only,
                          "exact_p_value": p_value,
                          "right_minus_left_worker_wall_ms": stats.quantiles(latency_delta, .95, independent=True),
                          "right_minus_left_worker_api_equivalent_usd": stats.quantiles(cost_delta, .95, independent=True)})
    scope = plan["scope"]
    mode = ({"approval_method": manifest.DETERMINISTIC, "implementation": scope["implementation"]}
            if scope["protocol"] == manifest.UNATTENDED else {})
    return {"batch": batch, "ranking": None, "pairs": pairs, **mode,
            "profiles": [{"window": window, "profile": worker, **_summary(cells)}
                         for (window, worker), cells in sorted(groups.items())]}
