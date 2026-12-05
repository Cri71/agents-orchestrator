"""Offline exact coverage for recorded Shadow decisions and their actual attempt links."""

import json
from collections import Counter, defaultdict
from fractions import Fraction

from .execution_facts import KEY
from .exploration_shadow import checked_advice
from .profiles import AgentProfile, parse_spec
from .store import exploration_run

RISK_GAPS = {"unknown_task_risk", "conflicting_task_facts", "task_risk_provenance_unverified"}


def _profile():
    return {"registry_model_present_decisions": 0, "approved_alternative_decisions": 0,
            "candidate_decisions": 0, "admitted_decisions": 0,
            "eligibility_opportunities": 0,
            "eligible_zero_exploration_probability": 0, "positive_exploration_probability": 0,
            "expected_hypothetical_selections": Fraction(0), "expected_exploration_assignments": Fraction(0),
            "sampled_hypothetical_selections": 0, "sampled_hypothetical_exploration": 0,
            "actual_selected_attempts": 0, "actual_process_starts": 0, "unknown_process_starts": 0,
            "genuine_actual_observations": Counter()}


def _spec(profile):
    return AgentProfile(**{k: profile[k] for k in ("backend", "model", "effort")}).spec


def _coverage():
    return {"worker_decisions": 0, "worker_tasks": set(), "retry_attempts": 0, "allowlist_known_decisions": 0,
            "sufficient_context": 0, "exploration_eligible": 0,
            "suppressed": 0, "abstentions": 0, "unobserved": 0, "observer_errors": 0,
            "missing_or_conflicting_risk": 0, "proposal_comparisons": 0, "proposal_disagreements": 0,
            "expected_exploration_assignments": Fraction(0), "sampled_hypothetical_exploration": 0,
            "suppression_reasons": Counter(), "abstention_reasons": Counter(),
            "configured_epsilon": Counter(), "effective_epsilon": Counter(),
            "profiles": defaultdict(_profile)}


def _add(bucket, decision, advice, requested, genuine, registered):
    profiles = bucket["profiles"]
    for spec in requested:
        profiles[spec]["registry_model_present_decisions"] += spec in registered
    bucket["worker_decisions"] += 1
    if decision.get("task_id") is not None:
        bucket["worker_tasks"].add((decision["run_id"], decision["task_id"]))
    run = decision.get("exploration_run") or {}
    proposal = advice["proposal"] if advice else None
    allowlist = run.get("allow_profiles")
    if allowlist is None and proposal:
        allowlist = proposal["config"]["allow_profiles"]
    if allowlist is not None:
        bucket["allowlist_known_decisions"] += 1
        for spec in allowlist:
            profiles[spec]["approved_alternative_decisions"] += 1
    actual = decision.get("actual")
    if actual:
        profile = profiles[_spec(actual)]
        profile["actual_selected_attempts"] += 1
        started = actual.get("process_started")
        profile["actual_process_starts"] += started is True
        profile["unknown_process_starts"] += started is None
        bucket["retry_attempts"] += (actual.get("attempt_no") or 0) > 1
        if started is True and run.get("source") and run.get("execution_uid"):
            key = (run["source"], run["execution_uid"], decision["run_id"], actual["attempt_id"],
                   decision.get("id"), run["registry_hash"], _spec(actual))
            profile["genuine_actual_observations"].update(genuine.get(key, {}))
    if not advice:
        bucket["unobserved"] += 1
        return
    if advice["status"] == "observer_error":
        bucket["observer_errors"] += 1
        return
    pool, distribution = proposal["pool"], proposal["distribution"]
    mode, reason = proposal["selection_mode"], pool["reason"]
    alternatives = set(advice["eligibility_opportunities"])
    admitted = set(pool["admitted_candidates"])
    facts_missing = pool["task_risk"] in RISK_GAPS
    bucket["missing_or_conflicting_risk"] += facts_missing
    context = proposal["frozen"]["baseline"]["context"]
    restrictions = proposal["frozen"]["task_safety"]
    bucket["sufficient_context"] += (bool(context.get("task")) and not facts_missing
                                      and pool["baseline_candidate"] is not None
                                      and (pool["task_risk"] != "low_reversible" or
                                           {"ownership_cleared", "exact_model_required", "requires_abstention"}
                                           <= restrictions.keys()))
    bucket["exploration_eligible"] += bool(alternatives)
    if mode == "abstention":
        bucket["abstentions"] += 1
        bucket["abstention_reasons"][reason] += 1
    if mode == "exploration_suppressed" or reason == "epsilon_zero":
        bucket["suppressed"] += 1
        bucket["suppression_reasons"][reason] += 1
    comparison = advice["differs_from_selected_profile"]
    bucket["proposal_comparisons"] += comparison is not None
    bucket["proposal_disagreements"] += comparison is True
    bucket["configured_epsilon"][str(Fraction(str(proposal["configured_epsilon"])))] += 1
    bucket["effective_epsilon"][distribution["effective_epsilon"]] += 1
    bucket["sampled_hypothetical_exploration"] += mode == "exploration"
    for spec, value in distribution["probabilities"].items():
        profile = profiles[spec]
        probability = Fraction(value)
        profile["candidate_decisions"] += 1
        profile["admitted_decisions"] += spec in admitted
        profile["expected_hypothetical_selections"] += probability
        profile["sampled_hypothetical_selections"] += proposal["proposal_candidate"] == spec
        if spec in alternatives:
            profile["eligibility_opportunities"] += 1
            profile["eligible_zero_exploration_probability"] += probability == 0
            profile["positive_exploration_probability"] += probability > 0
            profile["expected_exploration_assignments"] += probability
            profile["sampled_hypothetical_exploration"] += mode == "exploration" and proposal["proposal_candidate"] == spec
            bucket["expected_exploration_assignments"] += probability


def _finish(bucket):
    def exact(values):
        return {k: str(v) if isinstance(v, Fraction) else v for k, v in values.items()}

    return exact({**bucket, "worker_tasks": len(bucket["worker_tasks"]), "proposal_disagreement_rate": (
        Fraction(bucket["proposal_disagreements"], bucket["proposal_comparisons"])
        if bucket["proposal_comparisons"] else None),
        "profiles": {spec: exact(profile) for spec, profile in sorted(bucket["profiles"].items())}})


def _genuine(connection):
    from .evidence_db import validated_records

    result = {}
    if connection is None:
        return result
    for doc, _ in validated_records(connection):
        if doc["provenance"] != "observational":
            continue
        for attempt in doc["record"]["attempts"]:
            if attempt["role"] == "worker" and attempt["started"] is True:
                key = (doc["source"], doc["uid"], doc["record"]["run_id"], attempt["id"], attempt["routing"],
                       doc["record"]["registry"], _spec(attempt["requested"]))
                # The sealed source and run UID uniquely identify a finalized publication.
                # A duplicate link cannot increase the number of actual executions.
                result[key] = {"requested": 1}
                if attempt["confirmed"] == attempt["requested"]:
                    result[key]["locally_confirmed"] = 1
    return result


def report(store, *, run_id=None, requested=(), evidence=None):
    overall = _coverage()
    for spec in requested:
        overall["profiles"][spec]
    strata = defaultdict(_coverage)
    if store.schema_version() >= 4:
        genuine = _genuine(evidence)
        requested_models = {spec: parse_spec(spec)[0].model for spec in requested}
        registered = {None: set()}
        # Include Worker attempts whose optional observation could not be
        # produced and Rules abstentions for real tasks. Startup admission
        # can abstain with the Worker role before the run has any tasks.
        ids = store.conn.execute(
            """WITH enabled AS (
                   SELECT id FROM runs
                   WHERE (? IS NULL OR id = ?) AND json_valid(config_json)
                       AND (json_type(config_json, '$._exploration_shadow_run') = 'object'
                            OR json_extract(config_json, '$.exploration_shadow_enabled') = 1)
               )
               SELECT d.id AS decision_id, NULL AS attempt_id FROM routing_decisions d
               JOIN enabled r ON r.id = d.run_id WHERE d.role = 'worker' AND d.task_id IS NOT NULL
               UNION ALL
               SELECT NULL, a.id FROM attempts a JOIN enabled r ON r.id = a.run_id
               WHERE a.role = 'worker' AND a.routing_decision_id IS NULL
               ORDER BY decision_id, attempt_id""", (run_id, run_id))
        for row in ids:
            if row["decision_id"] is None:
                actual = store.conn.execute(
                    f"""SELECT a.id AS attempt_id, a.run_id, a.task_id, a.backend, a.model, a.effort,
                               a.attempt_no, r.config_json, rs.content_hash,
                               CASE WHEN json_valid(a.result_json)
                                    THEN json_type(a.result_json, '$.{KEY}.process.started') END AS process_type
                        FROM attempts a JOIN runs r ON r.id = a.run_id
                        LEFT JOIN model_registry_snapshots rs ON rs.id = r.registry_snapshot_id
                        WHERE a.id=?""", (row["attempt_id"],)).fetchone()
                decision = {"run_id": actual["run_id"], "task_id": actual["task_id"],
                            "exploration_run": exploration_run(json.loads(actual["config_json"]),
                                                               actual["content_hash"], actual["task_id"]),
                            "actual": {**dict(actual), "process_started": {"true": True, "false": False}.get(
                                actual["process_type"])}}
                advice = None
            else:
                decision = store.routing_decision(row["decision_id"])
                advice = checked_advice(decision)
            registry_hash = decision["exploration_run"]["registry_hash"]
            if requested_models and registry_hash not in registered:
                row = store.conn.execute("SELECT payload_json FROM model_registry_snapshots WHERE content_hash=?",
                                         (registry_hash,)).fetchone()
                models = {model["model_id"] for model in json.loads(row["payload_json"])["models"]}
                registered[registry_hash] = {spec for spec, model in requested_models.items() if model in models}
            _add(overall, decision, advice, requested, genuine, registered.get(registry_hash, ()))
            context = decision.get("context", {})
            task = context.get("task") or {}
            stratum = (task.get("type"), task.get("difficulty"), task.get("size"), context.get("workspace"),
                       context.get("permission_profile"), context.get("topology"), context.get("authentication"),
                       tuple(sorted(context.get("cli_versions", {}).items())), registry_hash,
                       decision.get("router_mode"))
            _add(strata[stratum], decision, advice, requested, genuine, registered.get(registry_hash, ()))
    keys = ("category", "difficulty", "size", "workspace", "permission", "topology",
            "authentication", "cli_versions", "registry", "router")
    return {"kind": "orch_exploration_shadow_coverage_v1", "run_id": run_id,
            "genuine_observational_evidence_checked": evidence is not None, "overall": _finish(overall),
            "strata": [{"stratum": dict(zip(keys, key)), **_finish(value)} for key, value in strata.items()]}
