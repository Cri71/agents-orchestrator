"""Persist proposal-only advice beside an existing Worker routing decision."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType

from . import exploration
from .cold_start import task_features
from .execution_facts import identifier
from .exploration_cli import _exact_number
from .profiles import AgentProfile
from .requested_evidence import fields, is_hash, read, require
from .router import _digest, encode

VERSION = 1


@dataclass(frozen=True)
class Selection:
    policy: exploration.Config
    task_safety: Mapping

    def __post_init__(self):
        require(isinstance(self.policy, exploration.Config) and self.policy.enabled
                and self.policy.seed is not None and self.policy.allow_profiles,
                "Shadow requires an enabled policy, explicit seed and exact profile allowlist")
        require(isinstance(self.task_safety, dict) and all(map(is_hash, self.task_safety)),
                "task safety must be keyed by exact task binding SHA-256")
        reviews = {}
        for key, review in self.task_safety.items():
            exploration._risk(task_features({}), review)
            reviews[key] = MappingProxyType(dict(review))
        object.__setattr__(self, "task_safety", MappingProxyType(reviews))

    def __deepcopy__(self, memo):
        # Only the run-enabled marker is persisted in run config.
        return self

    @classmethod
    def read(cls, path):
        doc = read(path, parse_float=_exact_number)
        fields(doc, "version policy task_safety", "invalid exploration Shadow selection")
        require(type(doc["version"]) is int and doc["version"] == VERSION,
                "unsupported exploration Shadow selection version")
        require(isinstance(doc["policy"], dict) and {"version", "epsilon"} <= doc["policy"].keys(),
                "policy version and epsilon must be explicit")
        return cls(exploration.Config(**doc["policy"]), doc["task_safety"])


def task_binding(goal, task, cwd, base_commit=None):
    return _digest([str(cwd.resolve()), base_commit, goal, asdict(task)])



def task_review(selection, goal, task, cwd, base_commit):
    binding = task_binding(goal, task, cwd, base_commit)
    safety = dict(selection.task_safety.get(binding, {}))
    return {"task": binding, "review": _digest([binding, safety]) if safety else None}

def _eligible(proposal, config):
    if config.epsilon:
        return proposal["pool"]["eligible_alternatives"]
    # At epsilon zero preserve the Phase 9A proposal and still measure whether
    # the same risk, scope and admission gates would allow an alternative.
    return exploration._filter(proposal["frozen"], config, (),
                               check_zero_eligibility=True)["eligible_alternatives"]


def _disagreement(proposal, profile):
    proposed = proposal["proposal_candidate"]
    return proposed != AgentProfile(**profile).spec if proposed is not None and profile is not None else None


def observe(baseline, identity, attempt_id, *, selection, uid, goal, task, cwd, base_commit=None,
            profile, attempt_no):
    """The Store owns the IDs and invokes this after the baseline has selected its slot."""
    from time import perf_counter_ns

    start = perf_counter_ns()
    actual = asdict(profile) if profile is not None else None
    binding = task_binding(goal, task, cwd, base_commit)
    safety = dict(selection.task_safety.get(binding, {}))
    advice = {
        "version": VERSION, "kind": "orch_exploration_shadow", "identity": identity,
        "execution_uid": uid, "attempt_id": attempt_id, "attempt_no": attempt_no,
        "selected_profile": actual, "actual_action_propensity": None,
        "baseline_authority": ("rules_admitted_ranking" if baseline["router_mode"] == "rules"
                               else "hypothetical_shadow_ranking"),
        "task_binding_sha256": binding, "task_review_sha256": _digest([binding, safety]) if safety else None,
    }
    try:
        frozen = exploration.freeze({**baseline, **identity}, execution_uid=uid, task_safety=safety, shadow=True)
        proposal = exploration._evaluate(frozen, selection.policy, start=start)
        advice.update(status="recorded", proposal=proposal,
                      eligibility_opportunities=_eligible(proposal, selection.policy),
                      differs_from_selected_profile=_disagreement(proposal, actual))
        checksum = _digest(advice)
    except Exception:  # noqa: BLE001 - failure of advisory evaluation preserves baseline dispatch
        advice = {**{k: v for k, v in advice.items() if k not in (
            "proposal", "eligibility_opportunities", "differs_from_selected_profile")},
                  "status": "observer_error", "proposal": None, "eligibility_opportunities": [],
                  "differs_from_selected_profile": None}
        checksum = _digest(advice)
    return advice, checksum


def checked_advice(record):
    """Validate recorded advice and its binding to the original routing and attempt rows."""
    try:
        if "exploration_shadow" not in record and "exploration_shadow_sha256" not in record:
            return None
        return _checked_advice(record)
    except (TypeError, LookupError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("invalid exploration Shadow record structure") from exc


def _checked_advice(record):
    advice = record.get("exploration_shadow")
    fields(advice, "version kind identity execution_uid attempt_id attempt_no selected_profile "
           "actual_action_propensity baseline_authority task_binding_sha256 task_review_sha256 status "
           "proposal eligibility_opportunities differs_from_selected_profile",
           "invalid exploration Shadow record fields")
    identity = {k: record[k] for k in exploration.IDENTITY_KEYS}
    actual = record.get("actual")
    run = record.get("exploration_run") or {}
    profile = ({k: actual[k] for k in ("backend", "model", "effort")} if actual is not None else None)
    authority = {"rules": "rules_admitted_ranking", "shadow": "hypothetical_shadow_ranking"}
    require(type(advice["version"]) is int and advice["version"] == VERSION
            and advice["kind"] == "orch_exploration_shadow"
            and _digest(advice) == record.get("exploration_shadow_sha256")
            and advice["identity"] == identity and identity["role"] == "worker"
            and advice["baseline_authority"] == authority[record["router_mode"]]
            and (record["router_mode"] != "rules" or profile == record["recommendation"])
            and identifier(advice["execution_uid"])
            and advice["execution_uid"] == run.get("execution_uid", advice["execution_uid"])
            and (run.get("registry_hash") is None or record["registry_hash"] == run["registry_hash"])
            and advice["attempt_id"] == (actual["attempt_id"] if actual else None)
            and type(advice["attempt_no"]) is int and advice["attempt_no"] > 0
            and (not actual or advice["attempt_no"] == actual["attempt_no"])
            and advice["selected_profile"] == profile and advice["actual_action_propensity"] is None
            and is_hash(advice["task_binding_sha256"])
            and (advice["task_review_sha256"] is None or is_hash(advice["task_review_sha256"])),
            "invalid exploration Shadow decision binding")
    binding = run.get("task_binding")
    if binding is not None:
        require(advice["task_binding_sha256"] == binding["task"]
                and advice["task_review_sha256"] == binding["review"],
                "invalid exploration task review binding")
    proposal = advice["proposal"]
    if advice["status"] == "observer_error":
        require(proposal is None and advice["eligibility_opportunities"] == []
                and advice["differs_from_selected_profile"] is None, "invalid exploration observer diagnostic")
        return advice
    require(advice["status"] == "recorded", "unsupported exploration Shadow status")
    exploration.replay(proposal)
    config = exploration.Config(**proposal["config"])
    safety = proposal["frozen"]["task_safety"]
    expected = exploration.freeze(record, execution_uid=advice["execution_uid"], task_safety=safety, shadow=True)
    require(proposal["proposal_kind"] == "offline" and config.enabled and config.seed is not None
            and config.allow_profiles and encode(expected) == encode(proposal["frozen"])
            and proposal["policy_sha256"] == run.get("policy_sha256", proposal["policy_sha256"])
            and advice["task_review_sha256"] == (_digest([advice["task_binding_sha256"], safety]) if safety else None)
            and advice["eligibility_opportunities"] == _eligible(proposal, config)
            and advice["differs_from_selected_profile"] is _disagreement(proposal, profile),
            "inconsistent exploration Shadow proposal")
    return advice
