"""Rank recorded Phase 3A evaluations. This module has no execution dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from .profiles import AgentProfile

if TYPE_CHECKING:
    from .eligibility import Constraint

_DIMENSIONS = MappingProxyType({
    "balanced": ("capability_fit", "cost_usd", "latency_ms", "reliability"),
    "cost": ("cost_usd", "capability_fit", "reliability", "latency_ms"),
    "performance": ("capability_fit", "reliability", "latency_ms", "cost_usd"),
    "latency": ("latency_ms", "capability_fit", "reliability", "cost_usd"),
})
RANKING_POLICIES = tuple(_DIMENSIONS)
DEFAULT_RANKING_POLICY = "balanced"
Identity = tuple[str, str, str | None]


@dataclass(frozen=True)
class RankingPolicy:
    name: str = DEFAULT_RANKING_POLICY
    preferred_profiles: tuple[AgentProfile, ...] = ()

    def __post_init__(self):
        if self.name not in _DIMENSIONS:
            raise ValueError(f"unknown ranking policy: {self.name}")
        if len(set(self.preferred_profiles)) != len(self.preferred_profiles):
            raise ValueError("duplicate preferred profiles")


@dataclass(frozen=True)
class MetricEvidence:
    value: float
    basis: str  # comparable only within the same unit, method and cohort identifier
    reference: str  # opaque evidence ID or a pointer to a field in the decision

    def __post_init__(self):
        if not isfinite(self.value) or self.value < 0 or not self.basis or not self.reference:
            raise ValueError("ranking evidence needs a finite nonnegative value, basis and reference")
        # Serialize equivalent values identically, including signed zero.
        object.__setattr__(self, "value", float(self.value) if self.value else 0.0)


@dataclass(frozen=True)
class RankingEvidence:
    cost_usd: tuple[MetricEvidence, ...] = ()
    latency_ms: tuple[MetricEvidence, ...] = ()
    reliability: tuple[MetricEvidence, ...] = ()  # verified success proportion

    def __post_init__(self):
        if any(e.value > 1 for e in self.reliability):
            raise ValueError("reliability must be between zero and one")


@dataclass(frozen=True)
class RankingCandidate:
    profile: AgentProfile
    identity: Identity | None
    registry_hash: str | None
    eligibility: str
    budget_status: str | None
    constraints: tuple[Constraint, ...] = ()
    budget_reasons: tuple[str, ...] = ()
    evidence: RankingEvidence = RankingEvidence()
    budget_evidence_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Dimension:
    name: str
    state: Literal["known", "missing", "conflicting", "incomparable", "not_applicable"]
    value: float | None = None
    basis: str | None = None
    references: tuple[str, ...] = ()


@dataclass(frozen=True)
class RankedCandidate:
    profile: AgentProfile
    identity: Identity
    position: int
    evidence: tuple[Dimension, ...]
    eligibility_reasons: tuple[str, ...]
    budget_reasons: tuple[str, ...]
    admission_evidence_refs: tuple[str, ...]
    preference: int | None
    canonical_key: tuple[str, ...]
    deciding_factor: str


@dataclass(frozen=True)
class ExcludedCandidate:
    profile: AgentProfile
    identity: Identity | None
    eligibility: str
    budget_status: str | None
    reasons: tuple[str, ...]
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True)
class RankingResult:
    policy: RankingPolicy
    registry_hash: str | None
    ordered: tuple[RankedCandidate, ...]
    excluded: tuple[ExcludedCandidate, ...]
    recommended: AgentProfile | None
    compared_dimensions: tuple[str, ...]
    omitted_dimensions: tuple[tuple[str, str], ...]
    confidence: Literal["full_evidence", "reduced", "no_selection"]
    reason: str
    explanation: str


def _canonical(profile: AgentProfile, identity: Identity | None) -> tuple[str, ...]:
    provider, model, version = identity or ("", "", None)
    return provider, model, version or "", profile.backend, profile.model or "", profile.effort or ""


def _admission_refs(candidate: RankingCandidate) -> tuple[str, ...]:
    return tuple(sorted({*candidate.budget_evidence_refs,
                         *(ref for check in candidate.constraints for ref in check.evidence)}))


def _metric(name: str, evidence: tuple[MetricEvidence, ...]) -> Dimension:
    if not evidence:
        return Dimension(name, "missing")
    bases = {item.basis for item in evidence}
    values = {item.value for item in evidence}
    refs = tuple(sorted({item.reference for item in evidence}))
    if len(bases) != 1:
        return Dimension(name, "incomparable", references=refs)
    if len(values) != 1:
        return Dimension(name, "conflicting", references=refs)
    return Dimension(name, "known", min(values), min(bases), refs)


def _capability_fit(candidate: RankingCandidate, optional_names: set[str]) -> Dimension:
    name = "capability_fit"
    if not optional_names:
        return Dimension(name, "not_applicable")
    checks = [c for c in candidate.constraints if not c.mandatory]
    refs = tuple(sorted({ref for c in checks for ref in c.evidence}))
    states = {key: {c.status for c in checks if c.name == key} for key in optional_names}
    if any(len(value) > 1 for value in states.values()):
        return Dimension(name, "conflicting", references=refs)
    if any(not value or "unknown" in value for value in states.values()):
        return Dimension(name, "missing", references=refs)
    return Dimension(name, "known", sum(value == {"supported"} for value in states.values()),
                     "verified_optional_constraint_count", refs)


def rank_candidates(
    candidates: tuple[RankingCandidate, ...], policy: RankingPolicy, registry_hash: str | None,
    *, cold_start_preferred: AgentProfile | None = None,
) -> RankingResult:
    """Rank only affirmative evaluations bound to the supplied immutable registry hash.

    One incomparable candidate disables that dimension for the whole comparison.
    This keeps optional evidence from rewarding or penalising an unknown value.
    The caller supplies the verified hash of the snapshot used for admission.
    """
    admitted = {}
    excluded = []
    for c in candidates:
        key = _canonical(c.profile, c.identity)
        reasons = tuple(sorted({*(x.reason for x in c.constraints if x.status != "supported"),
                                *c.budget_reasons}))
        refs = _admission_refs(c)
        if c.eligibility != "eligible" or c.budget_status != "admitted":
            excluded.append(ExcludedCandidate(c.profile, c.identity, c.eligibility, c.budget_status,
                                              ("admission_not_affirmative", *reasons), refs))
        elif not registry_hash or c.registry_hash != registry_hash or c.identity is None:
            excluded.append(ExcludedCandidate(c.profile, c.identity, c.eligibility, c.budget_status,
                                              ("registry_binding_unverified", *reasons), refs))
        else:
            if key in admitted:
                raise ValueError("duplicate admitted candidate identity")
            admitted[key] = c
    excluded.sort(key=lambda c: (_canonical(c.profile, c.identity), c.eligibility,
                                c.budget_status or "", c.reasons, c.evidence_refs))
    if not admitted:
        return RankingResult(policy, registry_hash, (), tuple(excluded), None, (), (),
                             "no_selection", "no_admitted_candidates",
                             "No candidate has affirmative eligibility and budget admission for this snapshot.")

    optional = {check.name for c in admitted.values() for check in c.constraints if not check.mandatory}
    order = _DIMENSIONS[policy.name]
    evidence = {
        key: {"capability_fit": _capability_fit(c, optional),
              **{name: _metric(name, getattr(c.evidence, name)) for name in order
                 if name != "capability_fit"}}
        for key, c in admitted.items()
    }
    compared, omitted = [], []
    for name in order:
        values = [dimensions[name] for dimensions in evidence.values()]
        states = {value.state for value in values}
        if states == {"known"} and len({value.basis for value in values}) == 1:
            compared.append(name)
        else:
            reason = next((s for s in ("conflicting", "incomparable", "missing", "not_applicable")
                           if s in states), "incomparable")
            omitted.append((name, reason))

    preferences = {profile: i for i, profile in enumerate(policy.preferred_profiles, 1)}

    def sort_key(key):
        values = (evidence[key][name].value * (-1 if name in ("capability_fit", "reliability") else 1)
                  for name in compared)
        profile = admitted[key].profile
        prior = (profile != cold_start_preferred,) if cold_start_preferred is not None else ()
        return (preferences.get(profile, len(preferences) + 1), *values, *prior, key)

    keys = sorted(admitted, key=sort_key)
    factors = ("policy_preference", *compared,
               *(("cold_start_effort_preference",) if cold_start_preferred is not None else ()),
               "canonical_identity")

    def deciding_factor(i):
        if len(keys) == 1:
            return "only_admitted_candidate"
        previous = keys[i - 1] if i else keys[1]
        return next(name for name, a, b in zip(factors, sort_key(keys[i]), sort_key(previous)) if a != b)

    records = tuple(
        RankedCandidate(
            c.profile, c.identity, i + 1, tuple(evidence[key][name] for name in order),
            tuple(sorted({x.reason for x in c.constraints if x.status != "supported"})),
            tuple(sorted(set(c.budget_reasons))),
            _admission_refs(c),
            preferences.get(c.profile), key, deciding_factor(i),
        )
        for i, key in enumerate(keys) for c in (admitted[key],)
    )
    reduced = any(reason != "not_applicable" for _, reason in omitted)
    factor = records[0].deciding_factor
    explanation = ("Selected the only admitted candidate." if len(records) == 1 else
                   f"First distinguishing criterion: {factor.replace('_', ' ')}.")
    if reduced:
        explanation += " Missing, conflicting or incomparable evidence reduced the comparison."
    return RankingResult(policy, registry_hash, records, tuple(excluded), records[0].profile,
                         tuple(compared), tuple(omitted), "reduced" if reduced else "full_evidence",
                         factor, explanation)
