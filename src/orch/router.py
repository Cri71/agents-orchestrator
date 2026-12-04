"""Deterministic observations over a frozen registry and existing predictions."""

from __future__ import annotations

import hashlib
import json
import time
from copy import deepcopy
from dataclasses import asdict, replace
from decimal import Decimal
from math import isfinite

from .admission import (BudgetPolicy, BudgetState, CostEvidence, RequiredReserves,
                        evaluate_budget_admission)
from .config import Config
from .eligibility import (Constraint, EligibilityPolicy, Environment, Requirement,
                          TaskRequirements, evaluate_eligibility)
from .profiles import AgentProfile
from .ranking import (DEFAULT_RANKING_POLICY, MetricEvidence, RankingCandidate, RankingEvidence,
                      RankingPolicy, RankingResult, rank_candidates)
from .registry import Registry
from .scheduler import MIN_BUCKET, Predictor

VERSION = 3


def encode(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data) -> str:
    return hashlib.sha256(encode(data).encode()).hexdigest()


def _rank_legacy(candidates: list[dict], policy: dict) -> tuple[list[dict], str]:
    if any("prediction_error" in c["reasons"] for c in candidates):
        return [], "prediction_error"
    eligible = [c for c in candidates if c["eligibility"] == "eligible"
                and c.get("budget_admission", {}).get("status", "admitted") == "admitted"]
    if not eligible:
        return [], ("budget_blocks_candidates" if any(c["eligibility"] == "eligible"
                                                      for c in candidates)
                    else "no_verified_candidate")
    mode = policy["mode"]

    def comparable(c):
        p = c["prediction"]
        return (p is not None and p["source"] in ("local", "blended")
                and p["n"] >= policy["min_history"]
                and (mode == "high" or p["cost"] is not None))

    if len(eligible) == 1 or not all(map(comparable, eligible)):
        return eligible, "configured_order"

    def score(c):
        p = c["prediction"]
        if mode == "high":
            return -max(0.0, p["quality"] - p["quality_se"])
        success = max(p["success"], 0.05)
        cost = p["cost"] / success
        return cost if mode == "low" else cost + policy["lam"] * p["ms"] / success / 60000

    target = policy["quality_target"]
    return sorted(eligible, key=lambda c: (
        c["prediction"]["quality"] + c["prediction"]["quality_se"] < target, score(c)
    )), "mode_prediction_rank"


def replay_ranking(candidates: list[dict], policy: dict, *,
                   cold_start_preferred: AgentProfile | None = None) -> RankingResult:
    """Adapt the stored evaluation records, so replay needs no live inputs."""
    inputs = []
    for c in candidates:
        eligibility = c.get("constraint_evaluation", {})
        budget = c.get("budget_admission", {})
        identity = eligibility.get("identity")
        budget_refs = {quote[field] for quote in budget.get("candidate_evidence", ())
                       for field in ("price_reference", "prediction_reference") if quote.get(field)}
        inputs.append(RankingCandidate(
            AgentProfile(**c["profile"]), tuple(identity) if identity else None,
            eligibility.get("registry_hash"), eligibility.get("status", "unknown"),
            budget.get("status"),
            tuple(Constraint(**check) for check in eligibility.get("constraints", ())),
            tuple(budget.get("reasons", ())),
            RankingEvidence(**{key: tuple(MetricEvidence(**item) for item in items)
                               for key, items in c.get("ranking_evidence", {}).items()}),
            tuple(sorted(budget_refs)),
        ))
    config = policy["ranking_policy"]
    ranking_policy = RankingPolicy(config["name"],
                                   tuple(AgentProfile(**p) for p in config["preferred_profiles"]))
    return rank_candidates(tuple(inputs), ranking_policy, policy["ranking_registry_hash"],
                           cold_start_preferred=cold_start_preferred)


def _selection(ranking: RankingResult, candidates: list[dict]) -> tuple[dict | None, str]:
    if ranking.recommended is not None:
        return asdict(ranking.recommended), ranking.reason
    if any("prediction_error" in c["reasons"] for c in candidates):
        return None, "prediction_error"
    if any(c["eligibility"] == "eligible" and c["budget_admission"]["status"] != "admitted"
           for c in candidates):
        return None, "budget_blocks_candidates"
    return None, ranking.reason


def recommend(candidates: list[dict], policy: dict) -> tuple[dict | None, str]:
    """Replay a decision using its recorded inputs and version-specific policy."""
    if "adaptive" in policy:
        from .adaptive import rank

        decision = rank(candidates, policy["adaptive"], replay_ranking(candidates, policy))
        return decision["recommendation"], decision["reason"]
    if "ranking_policy" in policy:
        return _selection(replay_ranking(candidates, policy), candidates)
    ranked, reason = _rank_legacy(candidates, policy)
    return ranked[0]["profile"] if ranked else None, reason


class ShadowRouter:
    def __init__(self, snapshot: Registry | None, cfg: Config):
        self.mode = cfg.router if cfg.router == "rules" else "shadow"
        self.cold_start = cfg.cold_start if cfg.router == "shadow" and not cfg.adaptive_shadow else None
        self.performance = None
        self.performance_cfg = cfg if cfg.performance_shadow is not None else None
        self.snapshot = snapshot
        self.snapshot_hash = snapshot.content_hash if snapshot else None
        self.models = snapshot.as_dict()["models"] if snapshot else []
        self.passthrough = {"claude": bool(cfg.claude_args), "codex": bool(cfg.codex_args)}
        self.tool_policy_hash = _digest(cfg.allowed_tools) if cfg.allowed_tools else None
        self.policy = {
            "mode": cfg.mode, "lam": cfg.params["lam"],
            "quality_target": cfg.params["quality_target"], "min_history": MIN_BUCKET,
            "max_cost": cfg.max_cost, "review": cfg.review, "reviewer_tier": cfg.params["reviewer"],
            "scheduler": cfg.scheduler, "max_attempts": cfg.attempts_limit(),
            "profiles_explicit": cfg.profiles_explicit, "require_checks": cfg.checks_required(),
            "eligibility": asdict(EligibilityPolicy()),
            "budget_admission": asdict(BudgetPolicy(allow_accounted_unknowns=self.mode != "rules")),
            "review_reserve": "maximum_approved_estimate" if cfg.review else "disabled",
            "ranking_policy": asdict(RankingPolicy(cfg.ranking_policy or DEFAULT_RANKING_POLICY)),
            "ranking_registry_hash": self.snapshot_hash,
        }
        self.policy_hash = _digest(self.policy)
        self.prediction_artifact = None
        self.adaptive_policy = self.frozen = None
        if cfg.adaptive_shadow:
            from .adaptive import load_frozen, make_policy, metadata

            self.frozen = load_frozen(cfg.calibration_path, snapshot)
            self.adaptive_policy = make_policy(metadata(self.frozen),
                                               cfg.adaptive_policy or DEFAULT_RANKING_POLICY,
                                               cfg.adaptive_protocol, cfg.adaptive_fallback)

    def observe(self, profiles, task, predictor: Predictor | None, context: dict, *,
                requirements: TaskRequirements | None = None,
                environments: dict[str | AgentProfile, Environment] | None = None,
                budget: BudgetState | None = None,
                reserves: RequiredReserves = RequiredReserves(),
                estimates: dict[AgentProfile, CostEvidence] | None = None,
                ranking_evidence: dict[AgentProfile, RankingEvidence] | None = None) -> dict:
        versions = context.get("cli_versions", {})
        requirements = requirements or TaskRequirements(
            role=Requirement(context.get("subrole", "worker"), "task_metadata"),
            capabilities=(Requirement("text_input", "inferred"),
                          Requirement("text_output", "inferred")),
        )
        budget = budget or BudgetState(self.policy["max_cost"], None, None)
        eligibility_policy = EligibilityPolicy()
        adaptive_policy = self.adaptive_policy if context.get("subrole") == "worker" else None
        budget_policy = BudgetPolicy(
            basis=requirements.budget_basis.value if requirements.budget_basis else "estimated",
            allow_accounted_unknowns=self.mode != "rules" and adaptive_policy is None,
        )
        budget_facts = {k: str(v) if isinstance(v, Decimal) else v for k, v in asdict(budget).items()}
        context = {**context, "requirements": asdict(requirements), "budget_state": budget_facts,
                   "tool_policy_hash": self.tool_policy_hash}
        candidates = []
        kind, difficulty = (task.type, task.difficulty) if task else (None, None)
        if predictor is not None and self.prediction_artifact is None:
            bundle = predictor.bundle
            if bundle is None:
                self.prediction_artifact = {"source": "hardcoded"}
            else:
                artifact = asdict(bundle)
                artifact.pop("path")
                self.prediction_artifact = {
                    "source": "bundle", "sha256": _digest(artifact),
                    "generated_at": bundle.generated_at, "trainer_commit": bundle.trainer_commit,
                    "k": predictor.k if predictor.k is not None else bundle.k,
                }
        for profile in dict.fromkeys(profiles):
            supplied = ((environments or {}).get(profile) or (environments or {}).get(profile.backend)
                        or Environment(now=0))
            environment = replace(
                supplied, now=context.get("evaluated_at", supplied.now),
                cli_version=versions.get(profile.backend) if "cli_versions" in context else supplied.cli_version,
                permission=context.get("permission_profile", supplied.permission),
                workspace=context.get("workspace", supplied.workspace),
                passthrough=supplied.passthrough or self.passthrough.get(profile.backend, False),
                read_only=context.get("read_only", supplied.read_only),
                tool_policy_hash=self.tool_policy_hash,
            )
            eligibility = evaluate_eligibility(profile, requirements, self.snapshot,
                                               environment, eligibility_policy)
            reasons = [c.reason for c in eligibility.constraints if c.status != "supported"]
            estimate = (estimates or {}).get(profile, CostEvidence(None, "estimate", "no_quote"))
            admission = evaluate_budget_admission(budget, estimate, reserves, budget_policy)
            reasons.extend(admission.reasons)
            evidence = (ranking_evidence or {}).get(profile, RankingEvidence())
            if (not evidence.cost_usd and estimate.kind == "estimate" and estimate.usd is not None
                    and estimate.price_reference and estimate.prediction_reference):
                evidence = replace(evidence, cost_usd=(
                    MetricEvidence(estimate.usd, encode((estimate.source, estimate.price_reference,
                                                        estimate.prediction_reference)),
                                   "budget_admission.candidate_evidence[0]"),
                ))
            binding = None
            if eligibility.identity is not None:
                provider, model_id, version = eligibility.identity
                model = next(m for m in self.models if
                             (m["provider"], m["model_id"], m["version"]) == eligibility.identity)
                binding = {
                    "provider": provider, "model_id": model_id, "version": version,
                    "api_lifecycle": model["lifecycle"]["status"],
                    "provider_capabilities": model["capabilities"],
                    "registry_backend_claim": model["backends"].get(profile.backend),
                    "provider_efforts": model["reasoning_efforts"],
                    "api_list_pricing_known": bool(model["pricing"]) if model["pricing"] is not None else None,
                }
            prediction = None
            if predictor is not None:
                try:
                    prediction = asdict(predictor.predict(profile, kind, difficulty))
                    if any(isinstance(v, float) and not isfinite(v) for v in prediction.values()):
                        raise ValueError("nonfinite prediction")
                except Exception:
                    prediction = None
                    reasons.append("prediction_error")
            if prediction is None:
                reasons.append("prediction_unavailable")
            elif prediction["n"] < self.policy["min_history"]:
                reasons.append("insufficient_history")
            if prediction is not None and prediction["cost"] is None:
                reasons.append("prediction_cost_unknown")
            candidates.append({"profile": asdict(profile), "binding": binding,
                               "eligibility": eligibility.status,
                               "constraint_evaluation": {**asdict(eligibility),
                                                         "unknown_evidence": eligibility.unknown_evidence},
                               "budget_admission": asdict(admission), "reasons": reasons,
                               "prediction": prediction, "rank": None,
                               "ranking_evidence": asdict(evidence)})
        ranking = replay_ranking(candidates, self.policy)
        positions = {c.profile: c.position for c in ranking.ordered}
        for candidate in candidates:
            candidate["rank"] = positions.get(AgentProfile(**candidate["profile"]))
        recommendation, reason = _selection(ranking, candidates)
        record = self._record(context, candidates, recommendation, reason,
                              self.prediction_artifact if predictor is not None else None,
                              budget_policy=budget_policy, ranking=asdict(ranking))
        if self.cold_start is not None and context.get("subrole") == "worker":
            from .cold_start import VERSION as COLD_START_VERSION
            from .cold_start import advise, task_features

            try:
                advice = advise(record, self.snapshot, self.cold_start, task_features(context, task), baseline=ranking)
                checksum = _digest(advice)
            except Exception:  # noqa: BLE001
                # Advisory extraction and encoding cannot replace an existing decision.
                advice = {"version": COLD_START_VERSION, "status": "observer_error", "dispatch_changed": False}
                checksum = _digest(advice)
            record.update(cold_start=advice, cold_start_sha256=checksum)
        if self.performance is not None and context.get("subrole") == "worker":
            from .performance_shadow import VERSION as PERFORMANCE_VERSION
            from .performance_shadow import _baseline_binding

            start = time.perf_counter_ns()
            try:
                advice = self.performance.observe(deepcopy(self.performance_cfg), self.snapshot, deepcopy(record),
                                                  deepcopy(task), ranking, requirements)
                encoding = time.perf_counter_ns()
                encode(advice)
                advice["encoding_us"] = (time.perf_counter_ns() - encoding) / 1000
                advice["observer_us"] = (time.perf_counter_ns() - start) / 1000
                checksum = _digest(advice)
            except Exception:  # noqa: BLE001 - advisory failure must preserve the baseline
                advice = {"version": PERFORMANCE_VERSION, "dispatch_changed": False,
                          "baseline_sha256": _baseline_binding(record), "result": {"status": "observer_error"}}
                checksum = _digest(advice)
            record.update(performance_shadow=advice, performance_shadow_sha256=checksum)
        if adaptive_policy is not None:
            apply_adaptive(record, self.frozen, adaptive_policy, ranking)
        return record

    def unavailable(self, context: dict) -> dict:
        return self._record(context, [], None, "observer_error", None)

    def _record(self, context, candidates, recommendation, reason, artifact, *,
                budget_policy=None, ranking=None):
        policy = self.policy if budget_policy is None else {
            **self.policy, "budget_admission": asdict(budget_policy),
        }
        return {"router_version": VERSION, "router_mode": self.mode,
                "registry_hash": self.snapshot_hash, "policy": policy,
                "policy_hash": self.policy_hash if policy == self.policy else _digest(policy),
                "context": context,
                "ranking": ranking,
                "prediction_artifact": artifact, "candidates": candidates,
                "recommendation": recommendation, "reason": reason,
                "abstained": recommendation is None}


def apply_adaptive(record, frozen, policy, ranking=None):
    """Apply adaptive advice to existing hard-gated candidate records."""
    from .adaptive import hard_admitted, match, rank

    candidates = record["candidates"]
    baseline = ranking if ranking is not None else replay_ranking(candidates, record["policy"])
    for candidate in candidates:
        candidate["adaptive_evidence"] = (
            match(frozen, policy, candidate, record["context"])
            if hard_admitted(candidate, baseline.registry_hash)
            else {"status": "non_comparable", "reason": "candidate_not_hard_admitted"}
        )
    adaptive = rank(candidates, policy, baseline)
    applied = {**record["policy"], "adaptive": policy}
    positions = {AgentProfile(**profile): i for i, profile in enumerate(adaptive["ordered"], 1)}
    for candidate in candidates:
        candidate["rank"] = positions.get(AgentProfile(**candidate["profile"]))
    record.update(router_version=4, policy=applied, policy_hash=_digest(applied),
                  adaptive_ranking=adaptive, recommendation=adaptive["recommendation"],
                  reason=adaptive["reason"], abstained=adaptive["recommendation"] is None)
    return record
