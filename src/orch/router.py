"""Deterministic observations over a frozen registry and existing predictions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from math import isfinite

from .config import Config
from .registry import Registry
from .scheduler import MIN_BUCKET, Predictor

VERSION = 1


def encode(data) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data) -> str:
    return hashlib.sha256(encode(data).encode()).hexdigest()


def _rank(candidates: list[dict], policy: dict) -> tuple[list[dict], str]:
    if any("prediction_error" in c["reasons"] for c in candidates):
        return [], "prediction_error"
    eligible = [c for c in candidates if c["eligibility"] == "eligible"]
    if not eligible:
        return [], "no_verified_candidate"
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
    """Replay v1 using captured candidate evaluations and resolved policy."""
    ranked, reason = _rank(candidates, policy)
    return ranked[0]["profile"] if ranked else None, reason


class ShadowRouter:
    def __init__(self, snapshot: Registry | None, cfg: Config):
        self.snapshot_hash = snapshot.content_hash if snapshot else None
        self.models = snapshot.as_dict()["models"] if snapshot else []
        self.passthrough = {"claude": bool(cfg.claude_args), "codex": bool(cfg.codex_args)}
        self.policy = {
            "mode": cfg.mode, "lam": cfg.params["lam"],
            "quality_target": cfg.params["quality_target"], "min_history": MIN_BUCKET,
            "max_cost": cfg.max_cost, "review": cfg.review, "reviewer_tier": cfg.params["reviewer"],
            "scheduler": cfg.scheduler, "max_attempts": cfg.attempts_limit(),
            "profiles_explicit": cfg.profiles_explicit, "require_checks": cfg.checks_required(),
        }
        self.policy_hash = _digest(self.policy)
        self.prediction_artifact = None

    def _binding(self, profile) -> tuple[dict | None, str, list[str]]:
        if self.snapshot_hash is None:
            return None, "unknown", ["registry_unavailable"]
        matches = [m for m in self.models if m["model_id"] == profile.model]
        if not matches:
            reason = "cli_default_identity_unknown" if profile.model is None else "model_not_in_registry"
            return None, "unknown", [reason]
        if len(matches) != 1:
            return None, "unknown", ["ambiguous_model_identity"]

        model = matches[0]
        backend = model["backends"].get(profile.backend)
        facts = {
            "provider": model["provider"], "model_id": model["model_id"],
            "version": model["version"], "api_lifecycle": model["lifecycle"]["status"],
            "provider_capabilities": model["capabilities"], "local_backend_support": backend,
            "provider_efforts": model["reasoning_efforts"],
            "api_list_pricing_known": bool(model["pricing"]) if model["pricing"] is not None else None,
        }
        reasons = ["account_access_unverified", "local_evidence_scope_unverified"]
        eligibility = "eligible"
        if backend is False:
            eligibility = "ineligible"
            reasons.append("backend_unsupported")
        elif backend is None:
            eligibility = "unknown"
            reasons.append("backend_support_unknown")
        if model["lifecycle"]["status"] == "retired":
            eligibility = "ineligible"
            reasons.append("provider_api_retired")
        if self.passthrough.get(profile.backend, False):
            if eligibility == "eligible":
                eligibility = "unknown"
            reasons.append("cli_passthrough_unverified")
        if model["version"] is None:
            reasons.append("model_version_unknown")
        if not facts["api_list_pricing_known"]:
            reasons.append("api_list_price_unknown")
        for capability in ("text_input", "text_output"):
            support = model["capabilities"].get(capability)
            if support is False:
                eligibility = "ineligible"
                reasons.append(f"{capability}_unsupported")
            elif support is None:
                if eligibility == "eligible":
                    eligibility = "unknown"
                reasons.append(f"{capability}_unknown")
        if profile.effort:
            # Published API effort values do not establish the CLI's accepted values.
            reasons.append("cli_effort_unverified")
        return facts, eligibility, reasons

    def observe(self, profiles, task, predictor: Predictor | None, context: dict) -> dict:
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
            binding, eligibility, reasons = self._binding(profile)
            versions = context.get("cli_versions")
            if versions is not None and versions.get(profile.backend) is None:
                if eligibility == "eligible":
                    eligibility = "unknown"
                reasons.append("cli_version_unverified")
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
                               "eligibility": eligibility, "reasons": reasons,
                               "prediction": prediction, "rank": None})
        ranked, reason = _rank(candidates, self.policy)
        for rank, candidate in enumerate(ranked, 1):
            candidate["rank"] = rank
        recommendation = ranked[0]["profile"] if ranked else None
        return self._record(context, candidates, recommendation, reason,
                            self.prediction_artifact if predictor is not None else None)

    def unavailable(self, context: dict) -> dict:
        return self._record(context, [], None, "observer_error", None)

    def _record(self, context, candidates, recommendation, reason, artifact):
        return {"router_version": VERSION, "router_mode": "shadow",
                "registry_hash": self.snapshot_hash, "policy": self.policy,
                "policy_hash": self.policy_hash, "context": context,
                "prediction_artifact": artifact, "candidates": candidates,
                "recommendation": recommendation, "reason": reason,
                "abstained": recommendation is None}
