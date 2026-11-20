"""Read-only admission and reserve planning over the caller's accounting snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from typing import Literal, Mapping

CostKind = Literal["api_list", "estimate", "cli_reported", "billed", "billing_bound"]


@dataclass(frozen=True)
class CostEvidence:
    usd: float | None
    kind: CostKind
    source: str  # e.g. Predictor local p90; a list rate is not an invocation estimate
    price_reference: str | None = None
    prediction_reference: str | None = None

    def __post_init__(self):
        if self.usd is not None and (not isfinite(self.usd) or self.usd < 0):
            raise ValueError("cost must be nonnegative and finite")


def estimate_token_cost(
    counts: Mapping[str, int | None],
    rates: Mapping[str, str | None],
    tokens_per_unit: int,
    price_reference: str,
    prediction_reference: str,
) -> CostEvidence:
    """Estimate USD from normalized, disjoint token buckets and a USD price schedule."""
    if tokens_per_unit <= 0:
        raise ValueError("token unit must be positive")
    total = Decimal(0)
    for key in ("input", "output", "cache_read", "cache_write"):
        count, rate = counts.get(key), rates.get(key)
        if count is None or (count != 0 and rate is None):
            return CostEvidence(None, "estimate", f"incomplete_token_quote:{key}",
                                price_reference, prediction_reference)
        if count < 0:
            raise ValueError("token counts must be nonnegative")
        if count:
            price = Decimal(rate)
            if not price.is_finite() or price < 0:
                raise ValueError("token rates must be nonnegative and finite")
            total += price * count
    return CostEvidence(float(total / tokens_per_unit), "estimate", "api_list_token_estimate",
                        price_reference, prediction_reference)


@dataclass(frozen=True)
class BudgetState:
    cap: float | None
    accounted_spend: float | Decimal | None
    active_reservations: float | Decimal | None
    unknown_cost_attempts: int = 0
    unknown_costs_accounted: bool = False
    accounting_basis: Literal["legacy_accounted", "estimated", "actual_billed"] = "estimated"
    active_reservations_bounded: bool = False

    def __post_init__(self):
        if any(v is not None and (not isfinite(v) or v < 0)
               for v in (self.cap, self.accounted_spend, self.active_reservations)):
            raise ValueError("budget amounts must be nonnegative and finite")
        if self.unknown_cost_attempts < 0:
            raise ValueError("unknown attempt count must be nonnegative")


@dataclass(frozen=True)
class RequiredReserves:
    review: Literal["disabled", "optional", "required"] = "disabled"
    reviewer_options: tuple[CostEvidence, ...] = ()  # one approved reviewer will run
    paid_verification: tuple[CostEvidence, ...] = ()  # every listed check will run


@dataclass(frozen=True)
class BudgetPolicy:
    basis: Literal["estimated", "strict_billing"] = "estimated"
    allow_accounted_unknowns: bool = False


@dataclass(frozen=True)
class BudgetAdmissionResult:
    status: Literal["admitted", "rejected", "insufficient_evidence"]
    available_usd: float | None
    candidate_reservation_usd: float | None
    review_reservation_usd: float | None
    paid_verification_reservation_usd: float | None
    remaining_after_candidate_usd: float | None
    unknown_cost_attempts: int
    reasons: tuple[str, ...]
    accounting_basis: str
    assurance: str
    candidate_evidence: tuple[CostEvidence, ...]
    required_reserves: RequiredReserves


def evaluate_budget_admission(
    state: BudgetState,
    candidate: CostEvidence,
    reserves: RequiredReserves = RequiredReserves(),
    policy: BudgetPolicy = BudgetPolicy(),
    *,
    additional_attempts: tuple[CostEvidence, ...] = (),
    billing_bound_enforced: bool = False,
) -> BudgetAdmissionResult:
    """Quote one attempt and any explicit repair/retry allowances. Never reserve funds.

    The caller supplies other in-flight reservations and only future mandatory
    services, excluding the current attempt. Re-evaluate with fresh state at commit.
    """
    strict = policy.basis == "strict_billing"
    kind = "billing_bound" if strict else "estimate"
    candidate_evidence = (candidate, *additional_attempts)
    reasons = []

    def amounts(items, reason):
        result = []
        for item in items:
            if item.usd is None or item.kind != kind:
                reasons.append(reason)
                return None
            result.append(Decimal(str(item.usd)))
        return result

    work = amounts(candidate_evidence, "candidate_cost_unknown")
    review = Decimal(0)
    if reserves.review == "required":
        options = amounts(reserves.reviewer_options, "review_cost_unknown")
        review = max(options) if options else None
        if not reserves.reviewer_options:
            reasons.append("review_cost_unknown")
    verification = amounts(reserves.paid_verification, "verification_cost_unknown")

    proposed = sum(work, Decimal(0)) if work is not None else None
    verify = sum(verification, Decimal(0)) if verification is not None else None
    available = None
    if state.accounted_spend is None or state.active_reservations is None:
        reasons.append("budget_state_unavailable")
    elif state.cap is not None and review is not None and verify is not None:
        available = (Decimal(str(state.cap)) - Decimal(str(state.accounted_spend))
                     - Decimal(str(state.active_reservations)) - review - verify)
    if strict and not billing_bound_enforced:
        reasons.append("billing_bound_unsupported")
        status = "rejected"
    else:
        if strict and (state.cap is None or state.accounting_basis != "actual_billed"
                       or (state.active_reservations and not state.active_reservations_bounded)):
            reasons.append("billing_bound_accounting_unknown")
        if state.unknown_cost_attempts:
            if (not strict and policy.allow_accounted_unknowns and state.unknown_costs_accounted):
                uncertain_spend = False
                reasons.append("unknown_spend_estimated")
            else:
                uncertain_spend = True
                reasons.append("unknown_spend")
        else:
            uncertain_spend = False
        if state.cap is None and not strict:
            status = "admitted"  # no budget gate; still show missing cost evidence
            reasons.append("no_budget_cap")
        elif (available is not None and (available < 0 or
                                         (proposed is not None and proposed > available))):
            status = "rejected"
            reasons.append("budget_insufficient")
        elif (available is None or proposed is None or uncertain_spend
              or "billing_bound_accounting_unknown" in reasons):
            status = "insufficient_evidence"
        else:
            status = "admitted"
            reasons.append("budget_fits")

    def value(amount):
        return float(amount) if amount is not None else None

    return BudgetAdmissionResult(
        status, value(available), value(proposed), value(review), value(verify),
        value(available - proposed) if available is not None and proposed is not None else None,
        state.unknown_cost_attempts, tuple(reasons), state.accounting_basis,
        "billing_bound" if strict and status == "admitted" else
        "unavailable" if strict else "estimated_only", candidate_evidence, reserves,
    )
