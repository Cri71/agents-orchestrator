"""Pure statistical estimators for independent calibration sample units."""

from __future__ import annotations

from decimal import Decimal, localcontext
from math import ceil, log, sqrt
from statistics import NormalDist, fmean, median, stdev


def wilson(positive: int, n: int, confidence: float = .95) -> list[float] | None:
    """Two-sided Wilson score interval for Bernoulli probability."""
    if type(positive) is not int or type(n) is not int or not (
            0 <= positive <= n and 0 < confidence < 1):
        raise ValueError("invalid binomial counts or confidence")
    if not n:
        return None
    z = -NormalDist().inv_cdf((1 - confidence) / 2)
    p = positive / n
    denominator = 1 + z * z / n
    midpoint = (p + z * z / (2 * n)) / denominator
    margin = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return [0.0 if not positive else max(0.0, midpoint - margin),
            1.0 if positive == n else min(1.0, midpoint + margin)]


def binary(values, confidence: float, unit: str) -> dict:
    values = list(values)
    known = sum(value is not None for value in values)
    positive = sum(value is True for value in values)
    return {"observations": len(values), "labeled": known, "missing": len(values) - known,
            "positive": positive, "coverage": known / len(values) if values else None,
            "estimate": positive / known if known else None, "sample_unit": unit,
            "interval": wilson(positive, known, confidence), "method": "wilson_score",
            "confidence": confidence}


def quantiles(values, confidence: float, *, independent: bool, decimal: bool = False) -> dict:
    """Nearest-rank point estimates and inverted DKW simultaneous confidence bands."""
    values = sorted(values)
    n = len(values)

    def order_statistic(rank):
        if not 1 <= rank <= n:
            return None
        value = values[rank - 1]
        return str(value) if decimal else value

    def quantile(p):
        return order_statistic(ceil(n * p)) if 0 < p <= 1 else None

    epsilon = sqrt(log(2 / (1 - confidence)) / (2 * n)) if n and independent else None
    return {"n": n, "method": "nearest_rank", "interval_method": "dkw" if independent else None,
            "confidence": confidence if independent else None,
            **{f"p{k}": {"estimate": order_statistic((n * k + 99) // 100),
                         "interval": ([quantile(k / 100 - epsilon),
                                       quantile(k / 100 + epsilon)] if epsilon is not None else None)}
               for k in (50, 90, 95)}}


def _mean_interval(values, confidence, *, nonnegative=False):
    if len(values) < 20 or (spread := stdev(values)) == 0:
        return None
    point = fmean(values)
    width = -NormalDist().inv_cdf((1 - confidence) / 2) * spread / sqrt(len(values))
    return [max(0, point - width) if nonnegative else point - width, point + width]


def numeric_errors(pairs, confidence=.95) -> dict:
    errors = [predicted - actual for predicted, actual in pairs]
    absolute = [abs(error) for error in errors]
    return {"n": len(errors), "mae": fmean(absolute) if errors else None,
            "median_absolute_error": median(absolute) if errors else None,
            "bias_predicted_minus_observed": fmean(errors) if errors else None,
            "mae_interval": _mean_interval(absolute, confidence, nonnegative=True),
            "bias_interval": _mean_interval(errors, confidence),
            "mean_interval_method": "normal_approximation_independent_units",
            "confidence": confidence}


def probability_errors(pairs, confidence=.95) -> dict:
    pairs = list(pairs)
    buckets: list[list] = [[] for _ in range(5)]
    for predicted, actual in pairs:
        if not (0 <= predicted <= 1 and actual in (False, True)):
            raise ValueError("invalid probability forecast or binary label")
        buckets[min(int(predicted * 5), 4)].append((predicted, actual))
    brier = fmean((predicted - actual) ** 2 for predicted, actual in pairs) if pairs else None
    radius = sqrt(log(2 / (1 - confidence)) / (2 * len(pairs))) if pairs else None
    return {
        **numeric_errors(pairs, confidence),
        "brier": brier,
        "brier_interval": ([max(0.0, brier - radius), min(1.0, brier + radius)]
                           if brier is not None else None),
        "brier_interval_method": "hoeffding_bounded_mean",
        "reliability": [
            {"bounds": [i / 5, (i + 1) / 5], "n": len(bucket),
             "mean_prediction": fmean(p for p, _ in bucket) if bucket else None,
             "observed_frequency": fmean(y for _, y in bucket) if bucket else None,
             "observed_frequency_interval": wilson(sum(int(y) for _, y in bucket), len(bucket), confidence)}
            for i, bucket in enumerate(buckets)],
    }


def cost_per_success(pairs: list[tuple[Decimal, bool]], confidence: float, minimum: int) -> dict:
    """Ratio of paired run cost and success means, with an approximate delta interval."""
    n = len(pairs)
    successes = sum(label for _, label in pairs)
    with localcontext() as ctx:
        ctx.prec = 50
        point = sum(cost for cost, _ in pairs) / successes if successes else None
        interval = None
        if point is not None and n >= minimum and min(successes, n - successes) >= 5:
            residual_ss = sum((cost - point * label) ** 2 for cost, label in pairs)
            standard_error = (residual_ss / (n * (n - 1))).sqrt() * n / successes
            z = Decimal(str(-NormalDist().inv_cdf((1 - confidence) / 2)))
            interval = [str(max(Decimal(0), point - z * standard_error)),
                        str(point + z * standard_error)]
    return {"n": n, "successes": successes, "estimate": str(point) if point is not None else None,
            "interval": interval, "confidence": confidence, "method": "paired_run_ratio_delta"}
