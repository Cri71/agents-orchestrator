"""Deterministic observations over a frozen registry and existing predictions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from math import isfinite

from .admission import (BudgetPolicy, BudgetState, CostEvidence, RequiredReserves,
                        evaluate_budget_admission)
from .config import Config
from .eligibility import (EligibilityPolicy, Environment, Requirement,
                          TaskRequirements, evaluate_eligibility)
from .profiles import AgentProfile
from .registry import Registry
from .scheduler import MIN_BUCKET, Predictor

VERSION = 2


def encode(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data) -> str:
    return hashlib.sha256(encode(data).encode()).hexdigest()


def _rank(candidates: list[dict], policy: dict) -> tuple[list[dict], str]:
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


def recommend(candidates: list[dict], policy: dict) -> tuple[dict | None, str]:
    """Replay v1 or v2 using captured candidate evaluations and resolved policy."""
    ranked, reason = _rank(candidates, policy)
    return ranked[0]["profile"] if ranked else None, reason


class ShadowRouter:
    def __init__(self, snapshot: Registry | None, cfg: Config):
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
            "budget_admission": asdict(BudgetPolicy(allow_accounted_unknowns=True)),
            "review_reserve": "maximum_approved_estimate" if cfg.review else "disabled",
        }
        self.policy_hash = _digest(self.policy)
        self.prediction_artifact = None

    def observe(self, profiles, task, predictor: Predictor | None, context: dict, *,
                requirements: TaskRequirements | None = None,
                environments: dict[str, Environment] | None = None,
                budget: BudgetState | None = None,
                reserves: RequiredReserves = RequiredReserves(),
                estimates: dict[AgentProfile, CostEvidence] | None = None) -> dict:
        versions = context.get("cli_versions", {})
        requirements = requirements or TaskRequirements(
            role=Requirement(context.get("subrole", "worker"), "task_metadata"),
            capabilities=(Requirement("text_input", "inferred"),
                          Requirement("text_output", "inferred")),
        )
        budget = budget or BudgetState(self.policy["max_cost"], None, None)
        eligibility_policy = EligibilityPolicy()
        budget_policy = BudgetPolicy(
            basis=requirements.budget_basis.value if requirements.budget_basis else "estimated",
            allow_accounted_unknowns=True,
        )
        context = {**context, "requirements": asdict(requirements), "budget_state": asdict(budget),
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
            supplied = (environments or {}).get(profile.backend) or Environment(now=0)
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
                               "prediction": prediction, "rank": None})
        ranked, reason = _rank(candidates, self.policy)
        for rank, candidate in enumerate(ranked, 1):
            candidate["rank"] = rank
        recommendation = ranked[0]["profile"] if ranked else None
        return self._record(context, candidates, recommendation, reason,
                            self.prediction_artifact if predictor is not None else None,
                            budget_policy=budget_policy)

    def unavailable(self, context: dict) -> dict:
        return self._record(context, [], None, "observer_error", None)

    def _record(self, context, candidates, recommendation, reason, artifact, *, budget_policy=None):
        policy = self.policy if budget_policy is None else {
            **self.policy, "budget_admission": asdict(budget_policy),
        }
        return {"router_version": VERSION, "router_mode": "shadow",
                "registry_hash": self.snapshot_hash, "policy": policy,
                "policy_hash": self.policy_hash if policy == self.policy else _digest(policy),
                "context": context,
                "prediction_artifact": artifact, "candidates": candidates,
                "recommendation": recommendation, "reason": reason,
                "abstained": recommendation is None}
