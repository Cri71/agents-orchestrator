from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from orch.admission import (BudgetPolicy, BudgetState, CostEvidence, RequiredReserves,
                            estimate_token_cost, evaluate_budget_admission)


def estimate(usd):
    return CostEvidence(usd, "estimate", "fixture-p90", prediction_reference="fixture-forecast")


def test_reservation_balances_spend_other_workers_and_mandatory_services():
    state = BudgetState(10, 2, 1)
    reserves = RequiredReserves("required", (estimate(1), estimate(2)), (estimate(.5), estimate(.5)))
    admitted = evaluate_budget_admission(state, estimate(4), reserves)
    assert (admitted.status, admitted.available_usd, admitted.review_reservation_usd,
            admitted.paid_verification_reservation_usd, admitted.remaining_after_candidate_usd) == (
                "admitted", 4, 2, 1, 0)
    rejected = evaluate_budget_admission(state, estimate(5), reserves)
    assert rejected.status == "rejected" and rejected.reasons == ("budget_insufficient",)
    for review in ("optional", "disabled"):
        result = evaluate_budget_admission(state, estimate(5), replace(reserves, review=review))
        assert result.status == "admitted" and result.review_reservation_usd == 0


@pytest.mark.parametrize("kind", ["api_list", "cli_reported", "billed"])
def test_source_amounts_do_not_automatically_become_reservations(kind):
    result = evaluate_budget_admission(BudgetState(1, 0, 0), CostEvidence(.1, kind, "fixture"))
    assert result.status == "insufficient_evidence"
    assert result.candidate_reservation_usd is None


def test_unknown_spend_prices_and_review_cost():
    assert evaluate_budget_admission(BudgetState(1, None, None), estimate(.1)).status == "insufficient_evidence"
    state = BudgetState(1, .2, .1, unknown_cost_attempts=1)
    assert evaluate_budget_admission(state, estimate(.1)).status == "insufficient_evidence"
    policy = BudgetPolicy(allow_accounted_unknowns=True)
    assert evaluate_budget_admission(state, estimate(.1), policy=policy).status == "insufficient_evidence"
    state = replace(state, unknown_costs_accounted=True)
    result = evaluate_budget_admission(state, estimate(.1), policy=policy)
    assert result.status == "admitted" and "unknown_spend_estimated" in result.reasons
    for reserves in (RequiredReserves("required"), RequiredReserves("required", (estimate(.1), estimate(None))),
                     RequiredReserves(paid_verification=(estimate(None),))):
        result = evaluate_budget_admission(state, estimate(None), reserves, policy)
        assert result.status == "insufficient_evidence" and result.available_usd is None
    assert evaluate_budget_admission(BudgetState(None, 0, 0), estimate(None)).candidate_reservation_usd is None


def test_partial_api_rates_preserve_unknown():
    counts = dict(input=100, output=50, cache_read=10, cache_write=0)
    rates = dict(input="1", output="2", cache_read=None, cache_write=None)
    quote = estimate_token_cost(counts, rates, 100, "catalog-hash", "prediction-id")
    assert quote.usd is None and quote.price_reference == "catalog-hash"
    assert estimate_token_cost(counts, {**rates, "cache_read": "0"}, 100, "hash", "p").usd == 2
    assert estimate_token_cost(dict(counts, cache_write=None), rates, 100, "hash", "p").usd is None


def test_planner_repairs_and_worker_retries_are_funded_from_same_snapshot():
    state = BudgetState(1.10, .10, 0)
    reserves = RequiredReserves("required", (estimate(.20),))
    initial = evaluate_budget_admission(state, estimate(.10), reserves)
    assert initial.status == "admitted"
    # The cheap first attempt is more expensive once explicit retry allowances are included.
    retry_path = evaluate_budget_admission(state, estimate(.10), reserves,
                                           additional_attempts=(estimate(.40), estimate(.40)))
    single = evaluate_budget_admission(state, estimate(.55), reserves)
    assert retry_path.status == "rejected" and single.status == "admitted"
    # Planner repair is another attempt against the current spend, not a second ledger.
    repaired = evaluate_budget_admission(replace(state, accounted_spend=.80), estimate(.15), reserves)
    assert repaired.status == "rejected"


def test_strict_billing_bound_rejects_current_cli_and_unbounded_inputs():
    state = BudgetState(1, 0, 0, accounting_basis="actual_billed")
    policy = BudgetPolicy("strict_billing")
    bound = CostEvidence(.1, "billing_bound", "verified-provider-limit")
    unsupported = evaluate_budget_admission(state, bound, policy=policy)
    assert unsupported.status == "rejected" and "billing_bound_unsupported" in unsupported.reasons
    unknown = evaluate_budget_admission(state, estimate(.1), policy=policy, billing_bound_enforced=True)
    assert unknown.status == "insufficient_evidence"
    active = evaluate_budget_admission(replace(state, active_reservations=.2), bound,
                                      policy=policy, billing_bound_enforced=True)
    assert active.status == "insufficient_evidence"


def test_concurrent_quotes_have_no_side_effects_and_need_fresh_state_at_commit():
    state = BudgetState(1, .1, .1)
    reserves = RequiredReserves("required", (estimate(.2),))
    with ThreadPoolExecutor(max_workers=4) as pool:
        quoted = list(pool.map(lambda _: evaluate_budget_admission(state, estimate(.5), reserves),
                               range(10)))
    assert len(set(quoted)) == 1 and quoted[0].status == "admitted"
    assert state.active_reservations == .1
    changed = replace(state, active_reservations=.6)
    assert evaluate_budget_admission(changed, estimate(.5), reserves).status == "rejected"
