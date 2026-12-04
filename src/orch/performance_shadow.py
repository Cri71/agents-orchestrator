"""Explicit, run-scoped requested-profile counterfactuals for the Shadow router."""

from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from time import perf_counter_ns

from . import attestations, codex_account, codex_rules, materialised, registry
from .cold_start import (
    DEFAULT,
    HistoricalProjection,
    advise,
    rank_projection,
    replay_features,
    task_features,
)
from .cold_start_evidence import project
from .eligibility import evaluate_eligibility
from .live_routing import RoutingUnavailable
from .profiles import AgentProfile
from .ranking import RANKING_POLICIES
from .requested_evidence import COMMIT, fields, is_hash, require
from .router import VERSION as ROUTER_VERSION
from .router import _digest, replay_ranking

VERSION = 1
SELECTION = "orch_performance_shadow_selection_v1"


@dataclass(frozen=True)
class Selection:
    snapshot: Path
    snapshot_sha256: str
    review: Path
    review_sha256: str
    authentication: str
    ranking_policy: str
    bindings: dict

    @classmethod
    def read(cls, path):
        doc = materialised.read(path, limit=64 * 1024)
        fields(doc, "kind snapshot snapshot_sha256 review review_sha256 authentication ranking_policy bindings",
               "invalid performance Shadow selection")
        bindings = doc["bindings"]
        fields(bindings, "implementation protocol environment evaluator", "invalid performance Shadow bindings")
        require(doc["kind"] == SELECTION
                and all(is_hash(doc[k]) for k in ("snapshot_sha256", "review_sha256"))
                and is_hash(bindings["implementation"], COMMIT)
                and all(is_hash(bindings[k]) for k in ("protocol", "environment", "evaluator"))
                and doc["authentication"] in ("api-key", "subscription")
                and doc["ranking_policy"] in RANKING_POLICIES
                and all(isinstance(doc[k], str) and doc[k] for k in ("snapshot", "review")),
                "invalid performance Shadow selection")
        return cls(path.parent / doc["snapshot"], doc["snapshot_sha256"], path.parent / doc["review"],
                   doc["review_sha256"], doc["authentication"], doc["ranking_policy"], bindings)


def _elapsed(start):
    return (perf_counter_ns() - start) / 1000


def _baseline_binding(record):
    keys = ("registry_hash", "policy_hash", "context", "candidates", "recommendation", "reason", "router_version")
    require(all(k in record for k in keys), "invalid performance Shadow baseline")
    return _digest({k: record[k] for k in keys})


def _may_qualify(candidate):
    return (candidate["budget_admission"]["status"] == "admitted"
            and not any(c["mandatory"] and c["status"] == "unsupported"
                        for c in candidate["constraint_evaluation"]["constraints"]))


def checked_advice(record):
    advice = record.get("performance_shadow")
    if "performance_shadow" in record or "performance_shadow_sha256" in record:
        require(isinstance(advice, dict) and advice.get("version") == VERSION
                and _digest(advice) == record.get("performance_shadow_sha256")
                and advice.get("baseline_sha256") == _baseline_binding(record)
                and _digest(record.get("policy")) == record.get("policy_hash"),
                "invalid recorded performance Shadow decision binding")
    return advice


class PerformanceShadow:
    def __init__(self, selection, run_uid):
        self.selection = replace(selection, bindings=dict(selection.bindings))
        self.run_uid = run_uid
        self.lookup = None
        self.invocation = None
        self.status = "snapshot_unavailable"
        start = perf_counter_ns()
        try:
            review = materialised.read(selection.review, limit=64 * 1024)
            lookup = materialised.MaterialisedLookup(selection.snapshot, selection.snapshot_sha256,
                                                    self.selection.bindings, review=review,
                                                    trusted_review=selection.review_sha256, descriptive=True)
            self.details = lookup.comparison_details()
            self.lookup = lookup
            self.status = self.details["status"]
        except FileNotFoundError:
            self.status = "snapshot_or_review_missing"
        except (OSError, ValueError, TypeError, LookupError, ArithmeticError, RecursionError):
            self.status = "invalid_snapshot_or_review"
        self.load_us = _elapsed(start)

    def bind(self, cfg, capability):
        # Use existing call-free account inspection. Never construct a launch or write a receipt.
        if (self.status != "reviewed" or not self.details["matched"]["ready_for_offline_projection"]
                or capability is None or capability.reason != "supported"):
            return
        try:
            if cfg.codex_args or cfg.allowed_tools or cfg.permissions != "edit":
                return
            codex_rules.project_check(cfg.cwd)
            self.invocation = codex_rules.Invocation(
                capability, codex_account.resolve(cfg, capability, self.selection.authentication))
        except (RoutingUnavailable, OSError, ValueError):
            self.invocation = None

    def _qualified(self, cfg, snapshot, record, requirements, timings):
        context = record["context"]
        if (self.invocation is None or self.invocation.account.mode != self.selection.authentication
                or context.get("read_only") or context["workspace"] != "shared"
                or context["permission_profile"] != "edit-sandbox"
                or cfg.codex_args or cfg.allowed_tools):
            return [], "invocation_scope_unverified"
        profiles = self.details["matched"]["profiles"]
        expected = {AgentProfile(p["backend"], p["model"], p["effort"]) for p in profiles}
        if (len(expected) != 2 or len(record["candidates"]) < 2
                or {p["cli_version"] for p in profiles} != {context["cli_versions"].get("codex")}
                or self.invocation.version != context["cli_versions"].get("codex")):
            return [], "incompatible_candidate_scope"
        start = perf_counter_ns()
        try:
            codex_rules.project_check(cfg.cwd)
        except RoutingUnavailable as exc:
            return [], str(exc)
        finally:
            timings["receipt_us"] += _elapsed(start)
        start = perf_counter_ns()
        changes = self.invocation.context_changes(cfg)
        timings["receipt_us"] += _elapsed(start)
        if changes:
            return [], "incompatible_invocation_context"
        # Only the reviewed pair can be qualified. Other admitted profiles must
        # still participate in the ranker, so the adapter can reject a larger pool.
        qualified = []
        for candidate in record["candidates"]:
            profile = AgentProfile(**candidate["profile"])
            if profile not in expected or not _may_qualify(candidate):
                continue
            now = context["evaluated_at"]
            start = perf_counter_ns()
            check = attestations.shared_compatibility(cfg, snapshot, profile, self.invocation, now)
            timings["receipt_us"] += _elapsed(start)
            if check["status"] != "attestation_request_verified":
                return [], check["status"]
            start = perf_counter_ns()
            environment = attestations._shared_environment(
                snapshot, profile, self.invocation, now, check["receipt"],
                reason="codex_request_verified_for_shadow_comparison",
            )
            result = evaluate_eligibility(profile, requirements, snapshot, environment)
            timings["eligibility_us"] += _elapsed(start)
            if result.status == "eligible":
                qualified.append({"profile": candidate["profile"], "constraint_evaluation": asdict(result)})
        return qualified, "qualified" if len(qualified) == 2 else "incomplete_admission"

    def _applicability(self, registry_snapshot, record):
        if self.status != "reviewed":
            return self.status
        if (record["policy"]["ranking_policy"]["name"] != self.selection.ranking_policy
                or record["policy"]["ranking_policy"]["preferred_profiles"]):
            return "incompatible_ranking_policy"
        if (registry_snapshot is None or registry_snapshot.content_hash != record["registry_hash"]
                or self.details["matched"]["registry"] not in (None, record["registry_hash"])):
            return "incompatible_registry"
        if not self.details["matched"]["ready_for_offline_projection"]:
            return "insufficient_comparable_evidence"
        if record["context"]["evaluated_at"] < self.details["evidence_cutoff"]:
            return "unavailable_at_decision_time"
        if record["context"]["evaluated_at"] > (self.details["expires_at"] or 0):
            return "stale_training"
        return "applicable"

    def measure(self, record, task, qualified, status):
        lookup_us, ranking_us = 0.0, 0.0
        projection = HistoricalProjection(status)
        recommendation = None
        ranking = None
        dimensions = ()
        if status == "qualified":
            start = perf_counter_ns()
            by_profile = {AgentProfile(**c["profile"]): c["constraint_evaluation"] for c in qualified}
            candidates = [
                {**c, "eligibility": "eligible", "constraint_evaluation": by_profile[p]}
                if (p := AgentProfile(**c["profile"])) in by_profile and _may_qualify(c) else c
                for c in record["candidates"]
            ]
            context = {**record["context"], "identity_policy": "request_verified",
                       "authentication": self.selection.authentication}
            view = {**record, "candidates": candidates, "context": context, "abstained": False}
            baseline = replay_ranking(candidates, record["policy"])
            ranking_us += _elapsed(start)
            start = perf_counter_ns()
            projection = project(self.lookup, self.selection.review_sha256, self.selection.bindings,
                                 view, task, baseline)
            lookup_us = _elapsed(start)
            start = perf_counter_ns()
            projection, _, measured, dimensions = rank_projection(view, baseline, projection)
            ranking_us += _elapsed(start)
            if dimensions:
                ranking = asdict(measured)
                if measured.reason in dimensions and measured.recommended is not None:
                    recommendation = asdict(measured.recommended)
                else:
                    projection = replace(projection, status=("measured_tie" if measured.reason == "canonical_identity"
                                                             else "existing_criterion_decided"))
            elif projection.status == "ready":
                projection = replace(projection, status="no_missing_comparable_dimension")
        return {"status": projection.status, "recommendation": recommendation, "ranking": ranking,
                "deciding_criterion": ranking["reason"] if ranking is not None else None,
                "reference": projection.reference, "projected_dimensions": dimensions,
                "gate_reasons": projection.gate_reasons,
                "lookup_us": lookup_us, "ranking_us": ranking_us}

    def observe(self, cfg, snapshot, record, task, baseline, requirements):
        facts = task_features(record["context"], task)
        policy = cfg.cold_start or DEFAULT
        cold = record.get("cold_start") or advise(record, snapshot, policy, facts, baseline=baseline)
        cold_ranking = cold.get("experimental", {})
        status = self._applicability(snapshot, record)
        qualified = []
        timings = {"receipt_us": 0.0, "eligibility_us": 0.0}
        if status == "applicable":
            qualified, status = self._qualified(cfg, snapshot, record, requirements, timings)
        result = {**self.measure(record, facts, qualified, status), **timings}
        evidence = deepcopy(self.details) if self.lookup is not None else {
            "snapshot_sha256": self.selection.snapshot_sha256, "review_sha256": self.selection.review_sha256,
        }
        # Detached data only. The Store joins the saved advice to the actual attempt.
        return {
            "version": VERSION, "dispatch_changed": False, "execution_uid": self.run_uid,
            "evaluated_at": record["context"]["evaluated_at"], "baseline_sha256": _baseline_binding(record),
            "baseline": {"recommendation": record["recommendation"], "reason": record["reason"]},
            "cold_start": {"recommendation": cold_ranking.get("recommended"), "reason": cold_ranking.get("reason"),
                           "preference_reason": cold.get("preference_reason")},
            "features": cold.get("features"), "evidence": evidence, "qualified_candidates": qualified,
            "runtime_bindings": dict(self.selection.bindings), "authentication": self.selection.authentication,
            "qualification_status": status, "result": result,
            "disagrees_with_baseline": (result["recommendation"] != record["recommendation"]
                                        if result["recommendation"] is not None else None),
            "fallback": (None if result["recommendation"] is not None else
                         "cold_start" if cold_ranking.get("recommended") is not None else "baseline"),
            "load_us": self.load_us,
        }


def inspect(args):
    """Read recorded advice, or explicitly compare an alternate reviewed selection."""
    from contextlib import closing

    from .cold_start import TaskHints, apply_hints
    from .requested_evidence import read
    from .store import Store

    try:
        with closing(Store(args.db, read_only=True)) as store:
            record = store.routing_decision(args.decision_id)
        require(record is not None, "unknown routing decision")
        advice = checked_advice(record)
        require(advice is not None, "no saved performance Shadow advice")
        result = {"replay": "recorded", "decision": record}
        if args.selection:
            require(args.registry is not None, "counterfactual replay requires the recorded Registry")
            selection = Selection.read(args.selection)
            snapshot = registry.load(args.registry)
            require(record["router_version"] == ROUTER_VERSION and snapshot.content_hash == record["registry_hash"]
                    and selection.bindings == advice["runtime_bindings"]
                    and selection.authentication == advice["authentication"],
                    "incompatible recorded scope or Registry")
            observer = PerformanceShadow(selection, advice["execution_uid"])
            status = observer._applicability(snapshot, record)
            if status == "applicable":
                status = advice["qualification_status"]
            task = replay_features(advice["features"])
            if args.hints:
                task = apply_hints(task, TaskHints(**read(args.hints)))
            result.update(
                replay="counterfactual", features=asdict(task),
                counterfactual=observer.measure(record, task, advice["qualified_candidates"], status),
                selected_snapshot_sha256=selection.snapshot_sha256, dispatch_changed=False,
            )
        else:
            require(args.registry is None and args.hints is None, "counterfactual options require --selection")
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RecursionError, sqlite3.Error):
        print(json.dumps({"status": "invalid_performance_shadow_replay"}))
        return 2
    return 0
