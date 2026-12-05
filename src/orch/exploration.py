"""Offline alternative-only proposals over a frozen routing decision."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal
from fractions import Fraction
from hashlib import shake_256
from time import perf_counter_ns

from .admission import (
    BudgetPolicy,
    BudgetState,
    CostEvidence,
    RequiredReserves,
    evaluate_budget_admission,
)
from .cold_start import TaskHints, apply_hints, replay_features, task_features
from .eligibility import VERSION as ELIGIBILITY_VERSION
from .execution_facts import identifier
from .performance_shadow import checked_advice
from .profiles import AgentProfile, parse_spec
from .requested_evidence import fields, is_hash, number, require
from .router import VERSION as ROUTER_VERSION
from .router import _digest, encode

KIND = "orch_exploration_decision_v1"
POLICY = "alternative_only_epsilon_greedy"
RANDOMISATION = "shake256_integer_rejection_v1"
INDEPENDENT = {"operator", "explicit", "verified_environment"}
BASELINE_KEYS = ("router_version", "router_mode", "registry_hash", "policy_hash", "policy",
                 "context", "ranking", "recommendation", "reason", "abstained", "candidates",
                 "prediction_artifact")
IDENTITY_KEYS = ("id", "run_id", "task_id", "role", "sequence_no", "created_at")
CONTEXT_KEYS = ("task", "requirements", "evaluated_at", "subrole", "workspace", "permission_profile",
                "read_only", "cli_versions", "tool_policy_hash", "authentication", "attestations",
                "attempt_no", "budget_state", "identity_policy")


@dataclass(frozen=True)
class Config:
    version: int = 1
    enabled: bool = False
    epsilon: float = 0
    max_epsilon: float = 0.20
    seed: int | None = None
    randomisation: str = RANDOMISATION
    allow_profiles: tuple[str, ...] = ()
    task_risk: str = "low_reversible_only"
    max_candidate_usd: float | None = None

    def __post_init__(self):
        require(type(self.version) is int and self.version == 1, "unsupported exploration policy version")
        require(type(self.enabled) is bool, "enabled must be a boolean")
        require(number(self.epsilon) and number(self.max_epsilon)
                and self.epsilon <= self.max_epsilon <= 0.20, "require 0 <= epsilon <= max_epsilon <= 0.20")
        require(self.seed is None or (type(self.seed) is int and 0 <= self.seed < 2**64),
                "seed must be an unsigned 64-bit integer")
        require(self.randomisation == RANDOMISATION and self.task_risk == "low_reversible_only",
                "unsupported randomisation or risk policy")
        require(self.max_candidate_usd is None or number(self.max_candidate_usd),
                "invalid exploration cost limit")
        require(isinstance(self.allow_profiles, (list, tuple)), "allow_profiles must list exact profile specs")
        for spec in self.allow_profiles:
            require(isinstance(spec, str) and "*" not in spec, "invalid exploration profile")
            profiles = parse_spec(spec)
            require(identifier(profiles[0].model) and profiles[0].spec == spec,
                    "allow_profiles must list canonical exact profile specs")
        require(len(set(self.allow_profiles)) == len(self.allow_profiles), "duplicate allowlisted profile")
        require(not (self.enabled and self.epsilon) or (self.seed is not None and self.allow_profiles),
                "positive exploration requires an explicit seed and profile allowlist")
        object.__setattr__(self, "allow_profiles", tuple(sorted(self.allow_profiles)))


def _profile(data):
    fields(data, "backend model effort", "invalid requested profile")
    require(all(data[key] is None or identifier(data[key]) for key in ("model", "effort")),
            "invalid requested model or effort")
    return AgentProfile(**data)


def _identity(identity):
    fields(identity, " ".join((*IDENTITY_KEYS, "execution_uid")), "invalid decision identity")
    require(all(type(identity[k]) is int and identity[k] > 0 for k in ("id", "run_id", "sequence_no"))
            and identity["role"] in ("planner", "tagger", "worker", "reviewer")
            and (identity["task_id"] is None or type(identity["task_id"]) is int and identity["task_id"] > 0)
            and number(identity["created_at"]) and identifier(identity["execution_uid"]),
            "invalid decision identity or missing execution UID")


def freeze(record, *, execution_uid=None, task_safety=None, shadow=False):
    """Detach the inputs from routing show. The actual attempt and outcome are omitted."""
    performance = checked_advice(record)
    uid = performance.get("execution_uid") if performance else None
    require(uid is None or execution_uid is None or uid == execution_uid, "execution UID conflicts with saved advice")
    identity = {**{k: record[k] for k in IDENTITY_KEYS}, "execution_uid": uid or execution_uid}
    _identity(identity)
    baseline = deepcopy({k: record[k] for k in BASELINE_KEYS})
    context = record["context"]
    baseline["context"] = deepcopy({k: context[k] for k in CONTEXT_KEYS if k in context})
    baseline["candidates"].sort(key=lambda candidate: _profile(candidate["profile"]).spec)
    cold = record.get("cold_start")
    if cold is not None or "cold_start_sha256" in record:
        require(isinstance(cold, dict) and _digest(cold) == record.get("cold_start_sha256"),
                "invalid recorded cold-start advice")
    saved_facts = cold and cold.get("features")
    if saved_facts is None and performance:
        saved_facts = performance.get("features")
    facts = (replay_features(saved_facts) if saved_facts is not None and not shadow
             else task_features(context))
    safety = {} if task_safety is None else deepcopy(task_safety)
    facts, _ = _risk(facts, safety)
    evidence = {} if not performance else performance.get("evidence", {})
    reference = {k: evidence[k] for k in ("snapshot_sha256", "review_sha256") if k in evidence}
    return {"identity": identity, "baseline": baseline, "task_facts": asdict(facts),
            "task_safety": safety, "evidence_snapshot": reference}


def _risk(facts, safety):
    keys = ("consequence", "reversibility", "exact_model_required", "ownership_cleared", "requires_abstention")
    require(isinstance(safety, dict) and safety.keys() <= set(keys), "invalid task safety fields")
    require(all(type(safety[k]) is bool for k in keys[2:] if k in safety), "invalid task safety flag")
    hints = TaskHints(consequence=safety.get("consequence"), reversibility=safety.get("reversibility"))
    facts = apply_hints(facts, hints)
    if facts.conflicts:
        return facts, "conflicting_task_facts"
    if facts.consequence.value == "high" or facts.reversibility.value == "irreversible":
        return facts, "high_risk_or_irreversible"
    if (facts.consequence.value, facts.reversibility.value) != ("low", "reversible"):
        return facts, "unknown_task_risk"
    # The existing worktree/edit-sandbox inference is allowed for reversibility
    # when explicitly corroborated by the operator.
    if (facts.consequence.source not in INDEPENDENT
            or facts.reversibility.source not in INDEPENDENT and hints.reversibility != "reversible"):
        return facts, "task_risk_provenance_unverified"
    return facts, "low_reversible"


def _validate_baseline(frozen):
    fields(frozen, "identity baseline task_facts task_safety evidence_snapshot", "invalid frozen decision")
    identity, baseline = frozen["identity"], frozen["baseline"]
    _identity(identity)
    fields(baseline, " ".join(BASELINE_KEYS), "invalid exploration baseline")
    require(type(baseline["router_version"]) is int and baseline["router_version"] == ROUTER_VERSION
            and baseline["router_mode"] in ("shadow", "rules")
            and "adaptive" not in baseline["policy"], "unsupported baseline routing policy")
    require(_digest(baseline["policy"]) == baseline["policy_hash"]
            and baseline["policy"]["ranking_registry_hash"] == baseline["registry_hash"]
            and (baseline["registry_hash"] is None or is_hash(baseline["registry_hash"])),
            "invalid baseline policy or Registry binding")
    recommendation = baseline["recommendation"]
    require(baseline["abstained"] is (recommendation is None), "inconsistent baseline abstention")
    context = baseline["context"]
    role = context.get("subrole", identity["role"])
    require(context.keys() <= set(CONTEXT_KEYS)
            and number(context.get("evaluated_at", identity["created_at"]))
            and (role == identity["role"] or (identity["role"], role) == ("planner", "tagger")),
            "inconsistent baseline context")
    ranking = baseline["ranking"]
    if ranking is None:
        require(recommendation is None, "missing baseline ranking")
        return {}
    require(ranking["registry_hash"] == baseline["registry_hash"]
            and ranking["policy"] == baseline["policy"]["ranking_policy"]
            and ranking["recommended"] == recommendation
            and (ranking["ordered"][0]["profile"] if ranking["ordered"] else None) == recommendation,
            "inconsistent saved baseline ranking")
    ordered = {_profile(row["profile"]).spec: row for row in ranking["ordered"]}
    require(len(ordered) == len(ranking["ordered"]), "duplicate ranked candidate identity")
    require(all(type(row["position"]) is int and row["position"] == index
                for index, row in enumerate(ordered.values(), 1)), "invalid stored rank positions")
    return ordered


def _hard_exclusions(candidate, ranked, registry_hash, requirements, review, state, policy):
    eligibility, budget = candidate["constraint_evaluation"], candidate["budget_admission"]
    checks = eligibility["constraints"]
    if (type(eligibility["policy_version"]) is not int
            or eligibility["policy_version"] != ELIGIBILITY_VERSION
            or not all(identifier(c["name"]) and identifier(c["reason"])
                       and type(c["mandatory"]) is bool and c["status"] in ("supported", "unsupported", "unknown")
                       for c in checks)):
        return ["invalid_eligibility_checks"]
    reasons = {c["reason"] for c in checks if c["mandatory"] and c["status"] != "supported"}
    if candidate["eligibility"] != "eligible" or eligibility["status"] != "eligible":
        reasons.add("hard_eligibility_not_affirmative")
    if budget["status"] != "admitted":
        reasons.update(("budget_not_admitted", *budget["reasons"]))
    if ranked is None:
        reasons.add("outside_baseline_admitted_set")
        return sorted(reasons)
    profile = candidate["profile"]
    binding = candidate["binding"] or {}
    registry_identity = [binding.get(k) for k in ("provider", "model_id", "version")]
    if (not registry_hash or eligibility["registry_hash"] != registry_hash
            or eligibility["profile"] != profile or not registry_identity[0] or not registry_identity[1]
            or tuple(eligibility["identity"] or ()) != tuple(registry_identity)
            or tuple(ranked["identity"] or ()) != tuple(registry_identity)):
        reasons.add("registry_or_profile_binding_mismatch")
    mandatory = {"backend", "lifecycle", "backend_binding", "availability", "text_input", "text_output"}
    mandatory.update(r["value"] for r in requirements.get("capabilities", ()) if r["mandatory"])
    mandatory.update("tool:" + r["value"] for r in requirements.get("tools", ()) if r["mandatory"])
    mandatory.update(check for field, check in (("workspace", "workspace"), ("permission", "permission"),
                                                ("context_tokens", "context_tokens"), ("output_tokens", "output_tokens"),
                                                ("quality_floor", "quality"), ("pin", "pin"))
                     if requirements.get(field) and requirements[field]["mandatory"])
    if profile["effort"] is not None:
        mandatory.add("effort")
    if mandatory - {c["name"] for c in checks if c["status"] == "supported"}:
        reasons.add("required_eligibility_check_missing")
    if any(c["name"] in mandatory and c["status"] != "supported" for c in checks):
        reasons.add("required_eligibility_not_affirmative")
    if requirements.get("pin") is None and any(c["name"] == "pin" for c in checks):
        reasons.add("inconsistent_profile_pin")
    reserves = budget["required_reserves"]
    if (review and reserves["review"] != "required"
            or reserves["review"] == "required"
            and (not reserves["reviewer_options"] or not number(budget["review_reservation_usd"]))):
        reasons.add("mandatory_reviewer_reserve_unverified")
    if state is None or not _budget_matches(budget, state, policy):
        reasons.add("budget_admission_inconsistent")
    return sorted(reasons)


def _invocation_exclusions(candidate, context):
    profile = _profile(candidate["profile"])
    checks = candidate["constraint_evaluation"]["constraints"]
    refs = context.get("attestations", {}).get(profile.spec, ())
    available = {ref for c in checks if c["name"] == "availability" and c["status"] == "supported"
                 for ref in c["evidence"]}
    if not refs or not all(is_hash(ref) for ref in refs) or not available.intersection(refs):
        return "applicable_attestation_unverified"
    if not identifier(context.get("cli_versions", {}).get(profile.backend)):
        return "runtime_version_unverified"
    contradicted = any(c["name"] == "invocation" and c["status"] != "supported" for c in checks)
    if profile.backend != "codex" and contradicted:
        return "invocation_binding_unverified"
    if (profile.backend == "codex"
            and (contradicted or context.get("authentication") not in ("subscription", "api-key")
                 or context.get("identity_policy") != "request_verified"
                 or not any(c["name"] == "invocation" and c["status"] == "supported"
                            and c["reason"] == "codex_request_verified_operator_authorized" for c in checks))):
        return "codex_invocation_binding_unverified"
    return None


def _task_suppression(identity, context, safety, risk, baseline):
    requirements = context.get("requirements", {})
    if identity["role"] != "worker" or context.get("subrole") != "worker":
        return "worker_only"
    if identity["task_id"] is None:
        return "worker_task_identity_missing"
    if requirements.get("role", {}).get("value") != "worker":
        return "task_role_unverified"
    if (requirements.get("pin") is not None
            or any(c["name"] == "pin" for c in baseline["constraint_evaluation"]["constraints"])):
        return "explicit_profile_pin"
    if safety.get("requires_abstention") is True:
        return "task_risk_policy_abstention"
    if safety.get("exact_model_required") is True:
        return "exact_model_required"
    if risk != "low_reversible":
        return risk
    if (safety.get("ownership_cleared") is not True
            or safety.get("exact_model_required") is not False
            or safety.get("requires_abstention") is not False):
        return "task_execution_restrictions_unverified"
    if ((context.get("workspace"), context.get("permission_profile"), context.get("read_only"))
            != ("shared", "edit-sandbox", False)
            or context.get("tool_policy_hash") is not None
            or any(requirements.get(name) is not None and requirements[name]["value"] != context.get(field)
                   for name, field in (("workspace", "workspace"), ("permission", "permission_profile")))):
        return "invocation_scope_incompatible"
    return _invocation_exclusions(baseline, context)


def _budget_matches(budget, state, policy):
    saved = budget["required_reserves"]
    if saved["review"] not in ("required", "disabled", "optional"):
        return False
    reserves = RequiredReserves(saved["review"],
                                tuple(CostEvidence(**v) for v in saved["reviewer_options"]),
                                tuple(CostEvidence(**v) for v in saved["paid_verification"]))
    candidate_quote, *additional = [CostEvidence(**v) for v in budget["candidate_evidence"]]
    checked = evaluate_budget_admission(state, candidate_quote, reserves, policy,
                                        additional_attempts=tuple(additional))
    return encode(asdict(checked)) == encode(budget)


def _budget_exclusions(candidate, state, limit):
    budget = candidate["budget_admission"]
    if state.accounted_spend is None or state.active_reservations is None or state.unknown_cost_attempts:
        return "budget_or_active_reservations_unverified"
    if not set(budget["reasons"]) & {"budget_fits", "no_budget_cap"}:
        return "budget_admission_unverified"
    quote = budget["candidate_reservation_usd"]
    if not number(quote) or not number(budget["paid_verification_reservation_usd"]):
        return "resource_estimate_unverified"
    if limit is not None and quote > limit:
        return "exploration_cost_limit"
    return None


def _filter(frozen, config, excluded_profiles, *, check_zero_eligibility=False):
    ordered = _validate_baseline(frozen)
    baseline, context = frozen["baseline"], frozen["baseline"]["context"]
    facts = replay_features(frozen["task_facts"])
    checked_facts, risk = _risk(facts, frozen["task_safety"])
    require(checked_facts == facts, "inconsistent saved task facts")
    reference = frozen["evidence_snapshot"]
    require(reference.keys() <= {"snapshot_sha256", "review_sha256"} and all(map(is_hash, reference.values())),
            "invalid evidence snapshot reference")
    preferred = baseline["recommendation"]
    preferred = _profile(preferred).spec if preferred is not None else None
    requirements = context.get("requirements", {})
    state = context.get("budget_state")
    money_keys = {"cap", "accounted_spend", "active_reservations"}
    if state is not None:
        state = BudgetState(**{k: Decimal(v) if k in money_keys and isinstance(v, str) else v
                               for k, v in state.items()})
    candidates = {}
    if baseline["candidates"]:
        policy = BudgetPolicy(**baseline["policy"]["budget_admission"])
    for candidate in baseline["candidates"]:
        spec = _profile(candidate["profile"]).spec
        require(spec not in candidates, "duplicate candidate identity")
        ranked = ordered.get(spec)
        reasons = _hard_exclusions(candidate, ranked, baseline["registry_hash"], requirements,
                                   baseline["policy"]["review"] and frozen["identity"]["role"] != "reviewer",
                                   state, policy)
        candidates[spec] = (candidate, reasons)
    require(ordered.keys() <= candidates.keys() and list(candidates) == sorted(candidates),
            "missing or noncanonical frozen candidate")
    require(set(excluded_profiles) <= candidates.keys(), "counterfactual exclusion outside frozen candidates")
    allowed = set(config.allow_profiles)
    selected = preferred
    if preferred is None or candidates[preferred][1] or preferred in excluded_profiles:
        selected = None
        reason = ("baseline_missing" if preferred is None else "baseline_removed"
                  if preferred in excluded_profiles else "baseline_invalid")
        mode = "abstention"
    elif not config.enabled:
        mode, reason = "disabled", "policy_disabled"
    elif not config.epsilon and not check_zero_eligibility:
        mode, reason = "exploitation", "epsilon_zero"
    else:
        reason = _task_suppression(frozen["identity"], context, frozen["task_safety"], risk,
                                   candidates[preferred][0])
        if reason is None:
            reason = _budget_exclusions(candidates[preferred][0], state, None)
        mode = "exploration_suppressed" if reason else "exploitation"

    excluded, alternatives = {}, []
    for spec, (candidate, hard) in candidates.items():
        if spec == selected:
            continue
        reasons = list(hard)
        if spec in excluded_profiles:
            reasons.append("counterfactual_candidate_removed")
        if not reasons:
            if reason:
                reasons.append(reason)
            elif spec not in allowed:
                reasons.append("profile_not_allowlisted")
            elif candidate["profile"]["backend"] != candidates[preferred][0]["profile"]["backend"]:
                reasons.append("incompatible_candidate_scope")
            elif issue := (_invocation_exclusions(candidate, context)
                           or _budget_exclusions(candidate, state, config.max_candidate_usd)):
                reasons.append(issue)
        if reasons:
            excluded[spec] = sorted(set(reasons))
        else:
            alternatives.append(spec)
    if reason is None:
        if alternatives:
            reason = "eligible_worker_and_admitted_alternatives"
        else:
            mode, reason = "exploration_suppressed", "no_eligible_alternatives"
    return {"baseline_preferred": preferred, "baseline_candidate": selected, "task_risk": risk,
            "admitted_candidates": list(ordered), "eligible_alternatives": alternatives,
            "excluded_candidates": excluded, "selection_mode": mode, "reason": reason}


def _distribution(pool, config):
    """Build a complete exact distribution before requesting a random integer."""
    preferred, alternatives = pool["baseline_candidate"], pool["eligible_alternatives"]
    epsilon = Fraction(str(config.epsilon)) if alternatives else Fraction(0)
    probabilities = dict.fromkeys(pool["excluded_candidates"], "0")
    if preferred is not None:
        probabilities[preferred] = str(1 - epsilon)
    if alternatives:
        probabilities.update(dict.fromkeys(alternatives, str(epsilon / len(alternatives))))
    require(sum(map(Fraction, probabilities.values())) == (preferred is not None),
            "invalid exploration probability normalisation")
    return {"effective_epsilon": str(epsilon), "probabilities": probabilities}


def _random_input(identity, seed):
    # Sequence belongs to the persisted run. The execution UID namespaces exported
    # decisions across Stores. Separate recorded retry decisions keep separate keys.
    return _digest([KIND, RANDOMISATION, identity["execution_uid"], identity["run_id"],
                    identity["sequence_no"], identity["id"], seed])


def _random_integer(key, modulus, counter):
    width = (modulus - 1).bit_length()
    payload = bytes.fromhex(key) + counter.to_bytes(4, "big")
    return int.from_bytes(shake_256(payload).digest((width + 7) // 8), "big") & ((1 << width) - 1)


def _selection(pool, distribution, draw):
    if draw is None:
        return pool["baseline_candidate"]
    epsilon = Fraction(distribution["effective_epsilon"])
    alternatives = pool["eligible_alternatives"]
    baseline_mass = (epsilon.denominator - epsilon.numerator) * len(alternatives)
    value = draw["integer"]
    if value < baseline_mass:
        return pool["baseline_candidate"]
    return alternatives[(value - baseline_mass) // epsilon.numerator]


def _modulus(pool, distribution):
    epsilon = Fraction(distribution["effective_epsilon"])
    return epsilon.denominator * len(pool["eligible_alternatives"]) if epsilon else 0


def _sample(pool, distribution, key):
    modulus = _modulus(pool, distribution)
    if not modulus:
        return None, pool["baseline_candidate"]
    # Rejection sampling eliminates both modulo bias and rounded bucket widths.
    for counter in range(128):
        value = _random_integer(key, modulus, counter)
        if value < modulus:
            draw = {"modulus": modulus, "counter": counter, "integer": value}
            return draw, _selection(pool, distribution, draw)
    raise ValueError("randomisation rejection limit reached")


def _validate_draw(pool, distribution, key, draw):
    modulus = _modulus(pool, distribution)
    if not modulus:
        require(draw is None, "unexpected recorded randomisation draw")
        return
    fields(draw, "modulus counter integer", "invalid recorded randomisation draw")
    counter, value = draw["counter"], draw["integer"]
    require(type(draw["modulus"]) is int and draw["modulus"] == modulus
            and type(counter) is int and 0 <= counter < 128
            and type(value) is int and 0 <= value < modulus
            and value == _random_integer(key, modulus, counter)
            and all(_random_integer(key, modulus, i) >= modulus for i in range(counter)),
            "invalid recorded randomisation draw")


def _outcome(pool, distribution, selected):
    return {"proposal_candidate": selected,
            "proposal_propensity": distribution["probabilities"].get(selected),
            "selection_mode": "exploration" if selected in pool["eligible_alternatives"] else pool["selection_mode"]}


def _assemble(frozen, config, pool, distribution, key, draw, selected, excluded, parent, elapsed):
    result = {"kind": KIND, "proposal_kind": "offline" if parent is None else "counterfactual",
              "counterfactual_of": parent, "frozen": frozen, "policy": POLICY,
              "config": asdict(config), "policy_sha256": _digest([POLICY, asdict(config)]),
              "configured_epsilon": config.epsilon, "counterfactual_excluded_profiles": excluded,
              "decision_timestamp": frozen["baseline"]["context"].get("evaluated_at", frozen["identity"]["created_at"]),
              "evaluation_ns": elapsed, "pool": pool, "distribution": distribution,
              "randomisation": {"input_sha256": key, "draw": draw},
              **_outcome(pool, distribution, selected)}
    return {**result, "sha256": _digest(result)}


def _evaluate(frozen, config, excluded=(), parent=None, *, start=None):
    start = perf_counter_ns() if start is None else start
    pool = _filter(frozen, config, excluded)
    distribution = _distribution(pool, config)
    key = _random_input(frozen["identity"], config.seed)
    draw, selected = _sample(pool, distribution, key)
    return _assemble(frozen, config, pool, distribution, key, draw, selected, excluded, parent,
                     perf_counter_ns() - start)


def evaluate(record, config=Config(), *, execution_uid=None, task_safety=None):
    start = perf_counter_ns()
    frozen = freeze(record, execution_uid=execution_uid, task_safety=task_safety)
    return _evaluate(frozen, config, start=start)


def replay(record):
    """Validate the saved record and return it. The stored proposal remains authoritative."""
    try:
        return _validate_record(record)
    except (TypeError, LookupError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("invalid exploration record structure") from exc


def _validate_record(record):
    require(is_hash(record.get("sha256"))
            and _digest({k: v for k, v in record.items() if k != "sha256"}) == record["sha256"],
            "invalid exploration record digest")
    require(record["kind"] == KIND and record["policy"] == POLICY, "unsupported exploration record")
    config = Config(**record["config"])
    frozen = record["frozen"]
    excluded, parent, elapsed = (record[k] for k in
                                 ("counterfactual_excluded_profiles", "counterfactual_of", "evaluation_ns"))
    require(type(elapsed) is int and elapsed >= 0 and (parent is None or is_hash(parent)),
            "invalid evaluation provenance")
    require(isinstance(excluded, (list, tuple)) and list(excluded) == sorted(set(excluded))
            and (parent is not None or not excluded), "invalid counterfactual exclusions")
    pool = _filter(frozen, config, excluded)
    distribution = _distribution(pool, config)
    # Validate both the stored draw and its mapping to the saved action.
    key = _random_input(frozen["identity"], config.seed)
    draw = record["randomisation"]["draw"]
    _validate_draw(pool, distribution, key, draw)
    selected = _selection(pool, distribution, draw)
    expected = _assemble(frozen, config, pool, distribution, key, draw, selected, excluded, parent, elapsed)
    require(record["sha256"] == expected["sha256"], "inconsistent exploration decision")
    return record


def counterfactual(record, config=None, *, exclude_profiles=()):
    """Restrict the frozen candidate set and/or apply an explicit alternate configuration."""
    original = replay(record)
    excluded = tuple(sorted({*original["counterfactual_excluded_profiles"], *exclude_profiles}))
    return _evaluate(deepcopy(original["frozen"]), config or Config(**original["config"]),
                     excluded, original["sha256"])
