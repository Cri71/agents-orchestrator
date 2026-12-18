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
    for doc, _ in validated_records(connection, purpose="production"):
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


def live_report(store, *, run_id=None, requested=(), evidence=None):
    """Report first-attempt assignments and subsequent execution separately."""
    from .evidence_collection import FORMAL
    from .evidence_db import validated_records
    from .exploration_live import attribution, checked_assignment
    from .router import _digest

    def totals():
        return {"worker_decisions": 0, "tasks": set(), "attempts": 0, "retries": 0,
                "process_starts": 0, "completed_invocations": 0, "failed_invocations": 0,
                "failed_starts": 0, "unknown_starts": 0, "sufficient_context": 0, "eligible": 0, "suppressed": 0,
                "abstentions": 0, "missing_assignment": 0, "expected_alternatives": Fraction(0),
                "claims": 0, "sampled_alternatives": 0, "reserved_alternatives": 0, "authorized_alternatives": 0,
                "started_alternatives": 0, "fallbacks": 0, "cancelled": 0, "failed_alternatives": 0,
                "exact_propensity": 0, "unknown_propensity": 0, "assignments_consumed": 0,
                "reserved_usd": Fraction(0), "reasons": Counter(), "profiles": defaultdict(_profile_counts)}

    def add(result, decision, saved, observed, allowlist, registry_models):
        result["worker_decisions"] += 1
        result["tasks"].add(decision["task_id"])
        actual = decision.get("actual") or {}
        present = {_spec(c["profile"]) for c in decision.get("candidates", ())}
        for name in set(allowlist) | set(requested) | present:
            profile = result["profiles"][name]
            profile["approved"] += name in allowlist
            profile["registry_listed"] += parse_spec(name)[0].model in registry_models
        result["abstentions"] += bool(decision.get("abstained"))
        result["cancelled"] += actual.get("status") == "cancelled" or (
            not actual and decision.get("task_status") == "cancelled")
        if actual:
            profile = result["profiles"][_spec(actual)]
            started = actual.get("process_started")
            result["attempts"] += 1
            result["retries"] += (actual.get("attempt_no") or 1) > 1
            result["process_starts"] += started is True
            result["unknown_starts"] += started is None
            result["failed_starts"] += started is False and actual.get("status") != "cancelled"
            invocation = (actual.get("codex_request") or {}).get("status")
            result["completed_invocations"] += started is True and invocation == "ok"
            result["failed_invocations"] += started is True and invocation not in (None, "ok", "cancelled", "running")
            profile["starts"] += started is True
            profile["missing_start"] += started is None
            if observed:
                attempt, labels = observed
                profile["genuine_outcomes"] += 1
                profile["operational_passes"] += attempt["status"] == "ok"
                if attempt["accepted"] is True:
                    profile["independent_acceptance"] += any(r["verdict"] in FORMAL - {"unknown"} for r in labels)
                    profile["independent_delivery_passes"] += any(
                        r["verdict"] == "functional_pass" and r["integrity"] is True for r in labels)
            usage = actual.get("exploration_usage", {})
            for name in ("input_tokens", "output_tokens", "cache_read_input_tokens"):
                if usage.get(name) is not None:
                    profile[name] += usage[name]
                elif actual.get("process_started") is True:
                    profile[f"missing_{name}"] += 1
            if started is True and actual.get("exploration_wall_ms") is not None:
                profile["wall_ms"] += actual["exploration_wall_ms"]
            local_cost = (actual.get("codex_request") or {}).get("api_equivalent_usd")
            if local_cost is not None:
                profile["api_equivalent_usd"] += Fraction(str(local_cost))
            elif actual.get("process_started") is True:
                profile["missing_api_equivalent_usd"] += 1
        if saved is None:
            fallback = decision.get("exploration_live_fallback") == "claim_unavailable"
            result["fallbacks"] += fallback
            result["missing_assignment"] += not (fallback or decision.get("abstained"))
            return
        result["claims"] += 1
        pool, probabilities = saved["pool"], saved["distribution"]
        explored = saved["exploration_assignment"]
        outcome = attribution(decision, saved)
        alternatives = pool["eligible_alternatives"]
        result["sufficient_context"] += (pool["baseline_candidate"] is not None and
                                         pool["task_risk"] not in RISK_GAPS)
        result["eligible"] += bool(alternatives)
        result["suppressed"] += pool["selection_mode"] == "exploration_suppressed"
        result["expected_alternatives"] += Fraction(probabilities["effective_epsilon"])
        result["sampled_alternatives"] += explored
        result["reserved_alternatives"] += explored
        result["authorized_alternatives"] += explored and outcome["authorization"] in (
            "identity_mapping", "uncertified_action_mapping")
        result["started_alternatives"] += explored and outcome["process_started"] is True
        result["failed_alternatives"] += explored and bool(actual) and actual["status"] not in (
            "ok", "running", "cancelled")
        result["exact_propensity"] += outcome["actual_action_propensity"] is not None
        result["unknown_propensity"] += outcome["actual_action_propensity"] is None
        result["assignments_consumed"] += saved["count_consumed"]
        result["reserved_usd"] += Fraction(saved["reserved_usd"])
        result["reasons"][pool["reason"]] += 1
        result["reasons"][outcome["propensity_status"]] += 1
        for spec in pool["admitted_candidates"]:
            result["profiles"][spec]["admitted"] += 1
        for spec, mass in probabilities["probabilities"].items():
            result["profiles"][spec]["expected_selections"] += Fraction(mass)
            result["profiles"][spec]["sampled_selections"] += saved["proposal_candidate"] == spec
        for spec in alternatives:
            profile = result["profiles"][spec]
            profile["eligible"] += 1
            probability = Fraction(probabilities["probabilities"][spec])
            profile["positive"] += probability > 0
            profile["expected"] += probability
            profile["sampled"] += saved["proposal_candidate"] == spec

    genuine = {}
    if evidence is not None:
        for doc, labels in validated_records(evidence, purpose="production"):
            if doc["provenance"] != "observational":
                continue
            independent = [label["result"] for label in labels if label["provenance"] == "independent_attestation"]
            for attempt in doc["record"]["attempts"]:
                if attempt["role"] == "worker" and attempt["started"] is True:
                    key = (doc["source"], doc["uid"], doc["record"]["run_id"], attempt["id"],
                           attempt["routing"], doc["record"]["registry"], _spec(attempt["requested"]))
                    genuine[key] = (attempt, independent)
    total, strata = totals(), defaultdict(totals)
    for name in requested:
        total["profiles"][name]
    if store.schema_version() >= 4:
        for run in store.conn.execute(
                """SELECT id, config_json, prompts_hash, predictions FROM runs
                   WHERE (? IS NULL OR id=?) AND json_valid(config_json)
                   AND json_type(config_json,'$._exploration_live')='object' ORDER BY id""", (run_id, run_id)):
            cfg = json.loads(run["config_json"])
            from .requested_evidence import execution_protocol

            protocol = execution_protocol(run, cfg)
            registration = cfg.get("_evidence_collection", {})
            policy = cfg["exploration_live_policy"]
            allowlist = policy["policy"]["allow_profiles"]
            registry_hash = None
            names = set()
            for row in store.conn.execute(
                    """SELECT d.id,t.status AS task_status FROM routing_decisions d JOIN tasks t ON t.id=d.task_id
                       WHERE d.run_id=? AND d.role='worker' ORDER BY d.sequence_no""", (run["id"],)):
                decision = store.routing_decision(row["id"])
                decision["task_status"] = row["task_status"]
                saved = checked_assignment(decision)
                actual = decision.get("actual")
                if registry_hash != decision["registry_hash"]:
                    registry_hash = decision["registry_hash"]
                    snapshot = store.conn.execute(
                        "SELECT payload_json FROM model_registry_snapshots WHERE content_hash=?",
                        (registry_hash,)).fetchone()
                    names = {m["model_id"] for m in json.loads(snapshot[0])["models"]} if snapshot else set()
                observed = None
                if actual:
                    key = (registration.get("source"), registration.get("uid"), run["id"], actual["attempt_id"],
                           decision["id"], registry_hash, _spec(actual))
                    observed = genuine.get(key)
                task = decision.get("context", {}).get("task") or {}
                context = decision.get("context", {})
                key = (protocol, registry_hash, _digest(policy), task.get("type"), task.get("difficulty"),
                       task.get("size"), context.get("authentication"),
                       tuple(sorted(context.get("cli_versions", {}).items())))
                add(total, decision, saved, observed, allowlist, names)
                add(strata[key], decision, saved, observed, allowlist, names)

    def exact(values):
        return {k: str(v) if isinstance(v, Fraction) else v for k, v in values.items()}

    def finish(values):
        return exact({**values, "tasks": len(values["tasks"]),
                      "profiles": {name: exact(row) for name, row in sorted(values["profiles"].items())}})

    keys = ("protocol", "registry", "policy", "type", "difficulty", "size", "authentication", "cli_versions")
    return {"kind": "orch_exploration_live_coverage_v1", "evidence_checked": evidence is not None,
            "overall": finish(total),
            "strata": [{"scope": dict(zip(keys, key)), **finish(counts)} for key, counts in strata.items()]}


def _profile_counts():
    return {"registry_listed": 0, "approved": 0, "admitted": 0, "eligible": 0, "positive": 0, "expected": Fraction(0),
            "sampled": 0, "expected_selections": Fraction(0), "sampled_selections": 0, "starts": 0, "missing_start": 0, "genuine_outcomes": 0, "operational_passes": 0,
            "independent_acceptance": 0, "independent_delivery_passes": 0,
            "wall_ms": 0, "input_tokens": 0, "output_tokens": 0,
            "cache_read_input_tokens": 0, "missing_input_tokens": 0, "missing_output_tokens": 0,
            "missing_cache_read_input_tokens": 0, "api_equivalent_usd": Fraction(0),
            "missing_api_equivalent_usd": 0}
