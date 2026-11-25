"""Capture the complete trial schedule for inspection without granting evidence authority."""

from __future__ import annotations

from collections import Counter, defaultdict

from .adaptive import sha256
from .adaptive_evaluation import save_evaluation
from .calibration import _cohort_dimensions, digest
from .evidence import EvidenceFilters, calibration_evidence, distribution
from .evidence_cost import CostSummary
from .execution_facts import identifier, mapping
from .prospective import validate_protocol

KIND = "prospective_capture"
EVIDENCE_KIND = "unverified_local_capture"
BLOCKERS = (
    "worker_recorder_isolation_unverified",
    "deterministic_checker_runs_with_recorder_authority",
    "authenticated_execution_and_verdict_receipts_unavailable",
    "experiment_scope_and_invocation_budget_unenforced",
    "production_revocation_dispatch_boundary_unavailable",
)


def readiness(protocol):
    """Dry-run scope and activation status. Never probe an account or open a database."""
    validate_protocol(protocol)
    spec = protocol["spec"]
    return {
        "protocol_sha256": protocol["protocol_sha256"], "protocol_evidence_kind": protocol["evidence_kind"],
        "profiles": spec["profiles"], "runtime": spec["runtime"],
        "scheduled_runs": sum(len(case["order"]) for case in protocol["schedule"]),
        "maximum_model_invocations": None, "estimated_budget_usd": spec["estimated_budget_usd"],
        "accounting_basis": spec["cost_basis"], "estimate_is_billing_cap": False,
        "real_evaluation_enabled": False, "production_promotion_enabled": False,
        "live_enabled": False, "blockers": list(BLOCKERS),
    }


def _profile(value):
    value = mapping(value)
    return {key: identifier(value.get(key)) for key in ("backend", "model", "effort")} if value else None


def _decision(store, decision_id, run_id):
    result = store.routing_decision(decision_id)
    if result is None or result["run_id"] != run_id:
        raise ValueError("foreign_or_missing_decision")
    selection = mapping(result.get("selection"))
    applied = mapping(mapping(result.get("policy")).get("adaptive"))
    artifact = mapping(applied.get("artifact"))
    calibration = artifact.get("analysis_sha256")
    return {
        "id": decision_id, "task_id": result["task_id"], "sequence_no": result["sequence_no"],
        "created_at": result["created_at"],
        "role": identifier(result["role"]), "mode": identifier(result.get("router_mode")),
        "version": result.get("router_version"),
        "attempt_id": mapping(result.get("actual")).get("attempt_id"),
        "abstained": result.get("abstained") is True, "reason": identifier(result.get("reason")),
        "recommended": _profile(result.get("recommendation")), "selected": _profile(selection.get("profile")),
        "calibration_sha256": calibration if sha256(calibration) else None,
        "record_sha256": digest(result),
    }


def _assignments(protocol, manifest, cells):
    if (not isinstance(manifest, dict) or manifest.keys() != {"protocol_sha256", "assignments"}
            or manifest["protocol_sha256"] != protocol["protocol_sha256"]
            or not isinstance(manifest["assignments"], list)):
        raise ValueError("assignment_manifest_mismatch")
    assigned, used = {}, set()
    for row in manifest["assignments"]:
        if not isinstance(row, dict) or row.keys() != {"family_sha256", "arm", "run_id"}:
            raise ValueError("invalid_assignment")
        if not sha256(row["family_sha256"]) or row["arm"] not in ("rules", "adaptive"):
            raise ValueError("invalid_assignment")
        key = row["family_sha256"], row["arm"]
        run_id = row["run_id"]
        if key not in cells or type(run_id) is not int or run_id <= 0:
            raise ValueError("assignment_not_in_schedule")
        if key in assigned or run_id in used:
            raise ValueError("duplicate_assignment_or_run")
        assigned[key] = run_id
        used.add(run_id)
    return assigned


def _observed_cell(store, protocol, case, arm, run, dimensions, observations, verification_events):
    run_id = run["run_id"]
    spec = protocol["spec"]
    worker = [obs for obs in observations if obs.dimensions["role"] == "worker"]
    decision_ids = set(store.routing_abstentions(run_id))
    decision_ids.update(obs.provenance["routing_decision_id"] for obs in observations
                        if obs.provenance["routing_decision_id"] is not None)
    decisions = [_decision(store, decision_id, run_id) for decision_id in sorted(decision_ids)]
    reasons = []
    if arm == "adaptive":
        # No production or evaluation-only adaptive dispatcher exists.
        reasons.append("adaptive_execution_unverified")
    elif dimensions["router"] != "rules":
        reasons.append("assigned_rules_arm_did_not_use_rules")
    if dimensions["registry_snapshot_hash"] != spec["registry_sha256"]:
        reasons.append("registry_snapshot_mismatch")
    contexts = run["case_contexts"]
    if (len(contexts) != 1 or contexts[0]["case_identity"] != case["family_sha256"]
            or contexts[0]["case_hash"] not in (case["case_sha256"], case["case_sha256"][:16])):
        reasons.append("case_binding_unverified")
    if run["created_at"] <= protocol["registered_at"]:
        reasons.append("run_precedes_registration")
    runtime, policy = spec["runtime"], run["run_policy"]
    if arm == "rules" and (policy["ranking_policy"] or "balanced") != spec["baseline"]:
        reasons.append("rules_policy_mismatch")
    if (any(dimensions[key] != runtime[key] for key in ("topology", "workspace", "permission_profile"))
            or dimensions["cli_versions"].get(runtime["backend"]) != runtime["cli_version"]
            or any(policy[key] != runtime[key] for key in ("scheduler", "slots", "retry_limit", "review"))
            or policy["budget_limit"] != runtime["run_budget_usd"]):
        reasons.append("runtime_scope_mismatch_or_missing")
    cohort, _ = _cohort_dimensions(dimensions, run, "exact", True)
    if cohort["verification_protocol"] != spec["verification_protocol_sha256"]:
        reasons.append("verification_protocol_mismatch_or_missing")
    executed = [obs for obs in worker if obs.outcome["subprocess_started"] is True]
    for obs in worker:
        identity = obs.requested_and_observed
        requested = {key: identity["requested_" + key] for key in ("backend", "model", "effort")}
        if requested not in spec["profiles"]:
            reasons.append("worker_profile_outside_protocol")
        if obs.outcome["subprocess_started"] is True and (
            any(identity[flag] for flag in ("model_conflict", "version_conflict", "effort_conflict"))
            or not identity["observed_model"] or not identity["observed_effort"]
        ):
            reasons.append("observed_worker_identity_unknown")
        elif obs.outcome["subprocess_started"] is True and (
            identity["observed_model"] != requested["model"] or identity["observed_effort"] != requested["effort"]
        ):
            reasons.append("observed_worker_identity_mismatch")

    if run["finished_at"] is None:
        state = "interrupted"
    elif not worker and any(decision["abstained"] and decision["role"] == "worker" for decision in decisions):
        state = "attemptless_abstention"
    else:
        state = "recorded"

    summary = CostSummary()
    for obs in observations:
        if obs.dimensions["role"] != "grader":
            summary.add(obs.costs)
    return {
        "state": state, "issues": sorted(set(reasons)), "run_id": run_id, "run_status": run["status"],
        "started_at": run["created_at"], "finished_at": run["finished_at"], "evidence_available_at": run["available_at"],
        "runtime": dimensions, "run_policy": policy, "recorded_case_contexts": run["case_contexts"],
        "recorded_verification": {
            **run["verification"],
            "verified_success": run["verification"]["verified_success"] if executed else None,
            "human_score": run["run_human_score"],
            "events": verification_events,
            "authentication": "unverified_database_claim",
        },
        "review": run["review"], "retry_count": run["retry_count"], "run_cost": summary.report(distribution),
        "run_wall": run["end_to_end"], "execution_makespan": run["execution_makespan"],
        "routing_decisions": decisions,
        "attempts": [
            {
                "id": obs.attempt_id, "task_id": obs.task_id, "started_at": obs.started_at,
                "attempt_no": obs.attempt_no, "role": obs.dimensions["role"],
                "identity": obs.requested_and_observed, "routing_decision_id": obs.provenance["routing_decision_id"],
                "usage": obs.usage, "timing": obs.timing, "costs": obs.costs, "outcome": obs.outcome,
            } for obs in observations
        ],
    }


def capture(store, protocol, manifest):
    validate_protocol(protocol)
    cells = {(case["family_sha256"], arm): case for case in protocol["schedule"] for arm in case["order"]}
    assigned = _assignments(protocol, manifest, cells)
    ids = tuple(sorted(assigned.values()))
    output = []
    store.conn.execute("BEGIN")
    try:
        data = calibration_evidence(store, EvidenceFilters(), level="exact", include_run_ids=ids, selected_runs=ids)
        observed = defaultdict(list)
        for row in data["observations"]:
            observed[row.run_id].append(row)
        for (family, arm), case in cells.items():
            run_id = assigned.get((family, arm))
            run = data["runs"].get(run_id)
            record = {"state": "unassigned" if run_id is None else "missing_run", "run_id": run_id}
            if run is not None:
                record = _observed_cell(store, protocol, case, arm, run, data["run_dimensions"][run_id],
                                        observed[run_id], data["verification_events"][run_id])
            output.append({"family_sha256": family, "case_sha256": case["case_sha256"], "arm": arm, **record})
    finally:
        store.conn.rollback()
    payload = {
        "format_version": 1, "kind": KIND, "evidence_kind": EVIDENCE_KIND,
        "protocol_sha256": protocol["protocol_sha256"], "registry_sha256": protocol["spec"]["registry_sha256"],
        "calibration_sha256": protocol["spec"]["calibration_sha256"], "deployment_eligible": False,
        "assignments_authentication": "operator_supplied_mapping_unverified",
        "coverage": dict(Counter(item["state"] for item in output)), "cells": output,
    }
    return {**payload, "capture_sha256": digest(payload)}


def validate(value):
    if (value.keys() != {"kind", "format_version", "evidence_kind", "protocol_sha256", "registry_sha256",
                        "calibration_sha256", "deployment_eligible", "assignments_authentication",
                        "coverage", "cells", "capture_sha256"}
            or value.get("kind") != KIND or type(value.get("format_version")) is not int or value["format_version"] != 1
            or value.get("evidence_kind") != EVIDENCE_KIND or value.get("deployment_eligible") is not False
            or value.get("assignments_authentication") != "operator_supplied_mapping_unverified"
            or value.get("capture_sha256") != digest({key: item for key, item in value.items()
                                                       if key != "capture_sha256"})):
        raise ValueError("capture_integrity_failed")
    return value


def save(path, value):
    validate(value)
    save_evaluation(path, {key: item for key, item in value.items() if key != "capture_sha256"},
                    hash_field="capture_sha256")
