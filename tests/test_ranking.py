from dataclasses import asdict, replace

import pytest

from orch import registry
from orch.eligibility import Constraint
from orch.profiles import AgentProfile
from orch.ranking import (MetricEvidence, RankingCandidate, RankingEvidence, RankingPolicy,
                          rank_candidates)

HASH = "fixture-snapshot-hash"


def metric(value, basis="fixture-cohort"):
    return (MetricEvidence(value, basis, "fixture-observation"),)


def candidate(name, fit=True, cost=1, latency=100, reliability=.9):
    profile = AgentProfile("claude", name)
    checks = (Constraint("image_input", "supported" if fit else "unsupported", "fixture_capability",
                         False, "explicit", ("fixture-capability-evidence",)),)
    return RankingCandidate(
        profile, ("fixture-provider", name, None), HASH, "eligible", "admitted", checks,
        ("budget_fits",),
        RankingEvidence(metric(cost), metric(latency), metric(reliability)),
    )


@pytest.mark.parametrize(("policy", "winner", "criterion"), [
    ("balanced", "a", "cost_usd"),
    ("cost", "b", "cost_usd"),
    ("performance", "c", "reliability"),
    ("latency", "d", "latency_ms"),
])
def test_policy_precedence_is_explicit(policy, winner, criterion):
    profiles = (candidate("a", True, 2, 300, .7), candidate("b", False, 1, 100, .8),
                candidate("c", True, 3, 200, .95), candidate("d", False, 4, 50, .6))
    result = rank_candidates(profiles, RankingPolicy(policy), HASH)
    assert result.recommended.model == winner
    assert result.reason == criterion
    assert result.ordered[0].position == 1
    assert result.ordered[0].admission_evidence_refs == ("fixture-capability-evidence",)
    assert result == rank_candidates(profiles[::-1], RankingPolicy(policy), HASH)


def test_canonical_tie_break_and_explicit_preferences_are_stable():
    a, b = candidate("a"), candidate("b")
    outcome = rank_candidates((b, a), RankingPolicy(), HASH)
    assert outcome.recommended == a.profile and outcome.reason == "canonical_identity"
    assert outcome.ordered[0].canonical_key[:3] == ("fixture-provider", "a", "")
    preferred = rank_candidates((b, a), RankingPolicy(preferred_profiles=(b.profile,)), HASH)
    assert preferred.recommended == b.profile and preferred.reason == "policy_preference"
    assert preferred == rank_candidates((a, b), preferred.policy, HASH)


def test_missing_conflicting_and_incomparable_dimensions_do_not_veto_admission():
    a, b = candidate("a"), candidate("b")
    unknown_fit = replace(b.constraints[0], status="unknown", reason="capability_unknown")
    b = replace(b, constraints=(unknown_fit,), evidence=RankingEvidence(
        cost_usd=metric(0, "other-price-method"),
        latency_ms=(),
        reliability=(*metric(.7), *metric(.9)),
    ))
    result = rank_candidates((b, a), RankingPolicy(), HASH)
    assert [c.profile.model for c in result.ordered] == ["a", "b"]
    assert result.compared_dimensions == ()
    assert dict(result.omitted_dimensions) == {
        "capability_fit": "missing", "cost_usd": "incomparable",
        "latency_ms": "missing", "reliability": "conflicting",
    }
    assert result.confidence == "reduced"
    assert {v.name: v.value for v in result.ordered[1].evidence}["latency_ms"] is None
    assert result.ordered[1].eligibility_reasons == ("capability_unknown",)


def test_missing_reliability_does_not_become_a_neutral_score():
    a, b = candidate("a", cost=2), candidate("b", cost=1)
    b = replace(b, evidence=replace(b.evidence, reliability=()))
    result = rank_candidates((a, b), RankingPolicy("performance"), HASH)
    assert ("reliability", "missing") in result.omitted_dimensions
    assert result.recommended == b.profile
    assert result.ordered[0].deciding_factor == "cost_usd"


@pytest.mark.parametrize(("eligibility", "budget"), [
    ("ineligible", "admitted"), ("unknown", "admitted"), ("unsupported", "admitted"),
    ("eligible", "rejected"), ("eligible", "insufficient_evidence"), ("eligible", None),
])
def test_only_affirmative_admission_can_be_ranked(eligibility, budget):
    rejected = replace(candidate("a"), eligibility=eligibility, budget_status=budget,
                       budget_reasons=("fixture_admission_reason",))
    result = rank_candidates((rejected,), RankingPolicy(), HASH)
    assert result.ordered == () and result.recommended is None and result.confidence == "no_selection"
    assert result.reason == "no_admitted_candidates"
    assert result.excluded[0].eligibility == eligibility and result.excluded[0].budget_status == budget
    assert "fixture_admission_reason" in result.excluded[0].reasons


def test_snapshot_hash_is_required_and_dictionary_key_order_is_immaterial():
    snapshot = registry.load()

    def reorder(value):
        if isinstance(value, dict):
            return {k: reorder(v) for k, v in reversed(tuple(value.items()))}
        if isinstance(value, list):
            return [reorder(v) for v in value]
        return value

    reordered = registry.parse(reorder(snapshot.as_dict()))
    a, b = (replace(candidate(x), registry_hash=snapshot.content_hash) for x in ("a", "b"))
    wrong = replace(candidate("wrong"), registry_hash="different")
    before = asdict(snapshot)
    result = rank_candidates((a, b, wrong), RankingPolicy(), snapshot.content_hash)
    assert result == rank_candidates((wrong, b, a), RankingPolicy(), reordered.content_hash)
    assert result.excluded[0].reasons[0] == "registry_binding_unverified"
    assert rank_candidates((a,), RankingPolicy(), None).recommended is None
    assert asdict(snapshot) == before


def test_invalid_policy_and_evidence_are_rejected():
    with pytest.raises(ValueError, match="unknown ranking policy"):
        RankingPolicy("arbitrary")
    with pytest.raises(ValueError, match="finite nonnegative"):
        MetricEvidence(float("nan"), "test", "test")
    with pytest.raises(ValueError, match="between zero and one"):
        RankingEvidence(reliability=metric(1.1))
    a = candidate("a")
    with pytest.raises(ValueError, match="duplicate admitted"):
        rank_candidates((a, a), RankingPolicy(), HASH)
