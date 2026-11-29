"""Read-only topology advice over frozen task facts and admitted capacity."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import asdict, dataclass, fields, replace
from decimal import Decimal
from hashlib import sha256
from pathlib import PurePosixPath
from typing import Literal

from .admission import (
    BudgetState,
    CostEvidence,
    RequiredReserves,
    evaluate_budget_admission,
)
from .cold_start import EvidenceLookup, Fact, TaskFeatures, assess, task_features
from .config import TOPOLOGIES, WORKSPACES
from .requested_evidence import is_hash, number
from .router import _digest

VERSION = 1
MAX_NODES = 1000
NODE_ID = re.compile(r"[a-zA-Z0-9_.-]{1,80}")
Stage = Literal["pre_plan", "post_plan"]


def _count(value):
    return type(value) is int and value >= 0


@dataclass(frozen=True)
class TopologyLimits:
    topology: str
    agents: int
    workspace: str
    router: str = "off"
    topology_pinned: bool = False
    agents_explicit: bool = False
    max_tasks: int = 20
    max_attempts: int = 1
    review_required: bool = True
    checks_required: bool = False
    checks_configured: bool = False
    independent_required: bool = False
    capped: bool = False
    permission: str = "edit-sandbox"
    budget_cap_usd: float | None = None

    def __post_init__(self):
        if (self.topology not in TOPOLOGIES or self.workspace not in WORKSPACES
                or self.permission not in ("edit-sandbox", "commands")
                or self.router not in ("off", "shadow", "rules")
                or any(not _count(n) or n == 0 for n in (self.agents, self.max_tasks, self.max_attempts))
                or self.agents > 10
                or (self.budget_cap_usd is not None and (
                    not self.capped or not number(self.budget_cap_usd) or self.budget_cap_usd == 0))
                or any(type(v) is not bool for v in (
                    self.topology_pinned, self.agents_explicit, self.review_required,
                    self.checks_required, self.checks_configured, self.independent_required, self.capped,
                ))):
            raise ValueError("invalid topology limits")


@dataclass(frozen=True)
class Admission:
    """Supply already-evaluated capacity for the specified task, roles, and scope."""

    worker_slots: int | None = None
    budget_slots: int | None = None
    reviewer: bool | None = None
    planner: bool | None = None
    independent_check: bool | None = None
    reference: str | None = None
    topologies: tuple[str, ...] = ()
    workspace: str | None = None
    permission: str | None = None
    plan_sha256: str | None = None

    def __post_init__(self):
        facts = (self.worker_slots, self.budget_slots, self.reviewer, self.planner, self.independent_check)
        if (any(n is not None and not _count(n) for n in facts[:2])
                or any(v is not None and type(v) is not bool for v in facts[2:])
                or (self.reference is not None and not is_hash(self.reference))
                or (self.plan_sha256 is not None and not is_hash(self.plan_sha256))
                or not isinstance(self.topologies, (list, tuple))
                or any(t not in ("solo", "fanout") for t in self.topologies)
                or (any(v is not None for v in facts) and (
                    self.reference is None or not self.topologies or self.workspace not in ("shared", "worktree")
                    or self.permission not in ("edit-sandbox", "commands")))):
            raise ValueError("invalid topology admission evidence")
        object.__setattr__(self, "topologies", tuple(sorted(set(self.topologies))))


@dataclass(frozen=True)
class WorkflowBudget:
    accounted_usd: float
    active_reservations_usd: float
    worker_attempt_ceiling_usd: float
    remaining_planner_usd: float
    reviewer_usd: float | None
    paid_verification_usd: float
    unknown_cost_attempts: int

    def __post_init__(self):
        amounts = (self.accounted_usd, self.active_reservations_usd, self.worker_attempt_ceiling_usd,
                   self.remaining_planner_usd, self.paid_verification_usd)
        if (not all(number(value) for value in amounts)
                or (self.reviewer_usd is not None and not number(self.reviewer_usd))
                or not _count(self.unknown_cost_attempts)):
            raise ValueError("invalid topology workflow budget")


def workflow_admission(stage, limits, structure, budget):
    if not limits.capped:
        return {"status": "uncapped", "reasons": ("no_budget_cap",)}
    if budget is None or limits.budget_cap_usd is None or (stage == "post_plan" and structure.status != "valid"):
        return {"status": "insufficient_evidence", "reasons": ("graph_wide_budget_unavailable",)}

    def quote(value):
        return CostEvidence(value, "estimate", "supplied_workflow_ceiling")

    tasks = limits.max_tasks if stage == "pre_plan" else structure.tasks
    work = (Decimal(str(budget.worker_attempt_ceiling_usd)) * tasks * limits.max_attempts
            + Decimal(str(budget.remaining_planner_usd)))
    result = evaluate_budget_admission(
        BudgetState(limits.budget_cap_usd, budget.accounted_usd, budget.active_reservations_usd,
                    unknown_cost_attempts=budget.unknown_cost_attempts),
        quote(work),
        RequiredReserves("required" if limits.review_required else "disabled",
                         (quote(budget.reviewer_usd),), (quote(budget.paid_verification_usd),)),
    )
    return {key: getattr(result, key) for key in ("status", "reasons", "available_usd", "candidate_reservation_usd",
                                                  "review_reservation_usd", "paid_verification_reservation_usd")}


@dataclass(frozen=True)
class TopologyPolicy:
    minimal: bool = True
    parallel: bool = True
    staged: bool = True
    version: int = VERSION

    def __post_init__(self):
        if type(self.version) is not int or self.version != VERSION or any(
                type(v) is not bool for v in (self.minimal, self.parallel, self.staged)):
            raise ValueError("invalid topology policy")


@dataclass(frozen=True)
class Node:
    id: str
    dependencies: tuple[str, ...] | None
    ownership: tuple[str, ...] | None

    def __post_init__(self):
        if (not isinstance(self.id, str) or not NODE_ID.fullmatch(self.id)
                or (self.dependencies is not None and (
                    not isinstance(self.dependencies, (list, tuple))
                    or any(not isinstance(d, str) or not NODE_ID.fullmatch(d) for d in self.dependencies)))
                or (self.ownership is not None and (
                    not isinstance(self.ownership, (list, tuple))
                    or any(not is_hash(f) for f in self.ownership)))):
            raise ValueError("invalid topology node")
        if self.dependencies is not None:
            object.__setattr__(self, "dependencies", tuple(sorted(set(self.dependencies))))
        if self.ownership is not None:
            object.__setattr__(self, "ownership", tuple(sorted(set(self.ownership))))


def ownership(paths):
    if paths is None:
        return None
    if not isinstance(paths, (tuple, list)):
        raise TypeError("invalid file ownership")
    normalized = []
    for raw in paths:
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            raise ValueError("invalid owned path")
        path = PurePosixPath(raw.replace("\\", "/"))
        if path.is_absolute() or ".." in path.parts or str(path) == ".":
            return None
        normalized.append(sha256(str(path).encode()).hexdigest())
    return tuple(sorted(set(normalized)))


def planned_nodes(plan):
    """Freeze a sanitized Planner graph before auto can coalesce or reorder tasks."""
    if len(plan) > MAX_NODES or sum(len(t.depends_on) for t in plan) > 100_000:
        raise ValueError("topology observation exceeds graph bounds")
    aliases = {key: f"t{i}" for i, key in enumerate(sorted({t.key for t in plan}), 1)}
    return tuple(Node(aliases[t.key], tuple(aliases.get(d, "unresolved") for d in t.depends_on),
                      ownership(t.files or None)) for t in plan)


@dataclass(frozen=True)
class Structure:
    status: str
    tasks: int | None = None
    dependencies: int | None = None
    depth: int | None = None
    ready_width: int | None = None
    frontier_width: int | None = None
    parallel_upper_bound: int | None = None
    critical_path: tuple[str, ...] = ()
    groups: tuple[tuple[str, ...], ...] = ()
    unknown_ownership: int | None = None
    overlapping_owners: bool | None = None


def dependency_structure(nodes: tuple[Node, ...] | None) -> Structure:
    if nodes is None:
        return Structure("unavailable")
    count = len(nodes)
    if not count or count > MAX_NODES or sum(len(n.dependencies or ()) for n in nodes) > 100_000:
        return Structure("unsupported_graph_size", count)
    graph = {n.id: n for n in nodes}
    if len(graph) != count:
        return Structure("duplicate_tasks", count)
    if any(n.dependencies is None for n in nodes):
        return Structure("unknown_dependencies", count)
    if any(dep not in graph for n in nodes for dep in n.dependencies):
        return Structure("unresolved_dependency", count)

    successors, remaining = defaultdict(list), {}
    for node in nodes:
        remaining[node.id] = len(node.dependencies)
        for dep in node.dependencies:
            successors[dep].append(node.id)
    frontier = sorted(k for k, degree in remaining.items() if degree == 0)
    roots, widest, processed = len(frontier), len(frontier), 0
    parents = {}
    depth = 0
    while frontier:
        depth += 1
        processed += len(frontier)
        end = frontier[0]
        upcoming = []
        for key in frontier:
            for child in successors[key]:
                remaining[child] -= 1
                if remaining[child] == 0:
                    parents[child] = key
                    upcoming.append(child)
        frontier = sorted(upcoming)
        widest = max(widest, len(frontier))
    if processed != count:
        return Structure("dependency_cycle", count)
    path = [end]
    while path[-1] in parents:
        path.append(parents[path[-1]])

    groups, seen = [], set()
    for key in sorted(graph):
        if key in seen:
            continue
        group, work = [], [key]
        seen.add(key)
        while work:
            key = work.pop()
            group.append(key)
            for neighbor in (*graph[key].dependencies, *successors[key]):
                if neighbor not in seen:
                    seen.add(neighbor)
                    work.append(neighbor)
        groups.append(tuple(sorted(group)))
    files = [f for n in nodes for f in (n.ownership or ())]
    return Structure("valid", count, sum(len(n.dependencies) for n in nodes), depth, roots, widest,
                     count - depth + 1, tuple(reversed(path)), tuple(groups),
                     sum(n.ownership is None for n in nodes), len(files) != len(set(files)))


def validate_boundary(stage, facts, nodes):
    if stage == "post_plan":
        return
    if stage != "pre_plan" or nodes is not None:
        raise ValueError("invalid topology decision boundary")
    for field in fields(facts):
        fact = getattr(facts, field.name)
        if (isinstance(fact, Fact) and fact.value is not None
                and fact.source not in {"explicit", "operator", "verified_environment"}
                and (field.name, fact.source) != ("reversibility", "inferred")):
            raise ValueError("pre-plan facts require independent provenance")


def reconcile_plan(facts, nodes, structure, source):
    """Keep the caller's claims and mark differences against the actual plan."""
    if structure.status != "valid":
        return facts
    known = {"dependency_count": structure.dependencies, "dependency_depth": structure.depth}
    if not structure.unknown_ownership:
        known["file_count"] = len({path for node in nodes for path in node.ownership})
    updates, conflicts = {}, list(facts.conflicts)
    for name, value in known.items():
        fact = getattr(facts, name)
        if fact.value is None:
            updates[name] = Fact(value, source)
        elif fact.value != value:
            conflicts.append(name)
    return replace(facts, **updates, conflicts=tuple(dict.fromkeys(conflicts)))


@dataclass(frozen=True)
class Candidate:
    strategy: str
    topology: str | None
    worker_concurrency: int
    reasons: tuple[str, ...]


def eligible_candidates(stage, limits, admission, structure, shared_state, conflicts=(), *,
                        budget_status=None, plan_sha256=None):
    barriers = []
    if admission.worker_slots is None:
        barriers.append("worker_verification_unknown")
    elif not admission.worker_slots:
        barriers.append("no_verified_workers")
    if stage == "pre_plan" and admission.planner is not True:
        barriers.append("planner_or_tagger_unverified")
    if limits.review_required and admission.reviewer is not True:
        barriers.append("mandatory_reviewer_unverified")
    if limits.checks_required and not limits.checks_configured:
        barriers.append("mandatory_checks_unavailable")
    if limits.independent_required and admission.independent_check is not True:
        barriers.append("independent_check_unverified")
    if limits.capped and budget_status != "admitted":
        barriers.append("graph_wide_budget_exceeded" if budget_status == "rejected" else "graph_wide_budget_unavailable")
    if admission.budget_slots == 0:
        barriers.append("budget_or_review_reserve_unavailable")
    if admission.reference and admission.plan_sha256 != plan_sha256:
        barriers.append("preflight_graph_mismatch")
    if limits.workspace not in ("shared", "worktree"):
        barriers.append("workspace_unresolved")
    if limits.router == "rules":
        if limits.workspace != "shared":
            barriers.append("rules_requires_shared_workspace")
        if not limits.capped:
            barriers.append("rules_requires_budget")
        if limits.permission != "edit-sandbox":
            barriers.append("rules_requires_edit_permissions")
        if limits.topology != "fanout":
            barriers.append("rules_requires_configured_fanout")
    if admission.reference and (admission.workspace != limits.workspace or admission.permission != limits.permission):
        barriers.append("preflight_scope_mismatch")
    if stage == "post_plan":
        if structure.status != "valid":
            barriers.append(structure.status)
        elif structure.tasks > limits.max_tasks:
            barriers.append("task_limit_exceeded")

    cap = min(limits.agents, admission.worker_slots or 0,
              admission.budget_slots if admission.budget_slots is not None else limits.agents)
    risk = ["conflicting_task_facts"] if conflicts else []
    if structure.overlapping_owners:
        risk.append("overlapping_file_ownership")
    if structure.unknown_ownership:
        risk.append("file_ownership_unknown")
    if shared_state == "shared" or (shared_state == "unknown" and limits.workspace == "shared"):
        risk.append("shared_state_conflict_or_unknown")
    if limits.permission == "commands":
        risk.append("unbounded_command_side_effects")
    width = min(cap, structure.frontier_width or 0)

    def candidate(strategy, topology, count, extra=()):
        pin = (("topology_pinned",) if limits.topology_pinned and limits.topology != topology else ())
        scope = (("topology_preflight_unavailable",)
                 if admission.reference and topology not in admission.topologies else ())
        return Candidate(strategy, topology, count, (*barriers, *pin, *scope, *extra))

    staged = bool(structure.dependencies)
    solo = ("post_plan_preserve_plan",) if stage == "post_plan" else ()
    if limits.router == "rules":
        solo += ("rules_requires_fanout",)
    parallel = ("no_parallel_frontier",) if width < 2 else ()
    return (
        candidate("orch_solo", "solo", 1, solo),
        candidate("single_worker_fanout", "fanout", 1),
        candidate("parallel_fanout", "fanout", width,
                  (*parallel, *risk, *(("plan_has_dependencies",) if staged else ()))),
        candidate("staged_fanout", "fanout", width,
                  (*parallel, *risk, *(("no_staged_plan",) if not staged else ()))),
        Candidate("external_direct_solo", None, 1, ("outside_orch_execution",)),
    )


def choose(stage, assessment, facts, policy, structure, candidates):
    eligible = {c.strategy: c for c in candidates if not c.reasons}
    if stage == "pre_plan":
        simple = (assessment.complexity in ("trivial", "simple") and facts.reversibility.value == "reversible"
                  and facts.consequence.value != "high")
        if simple and policy.minimal:
            choice = eligible.get("orch_solo") or eligible.get("single_worker_fanout")
            if choice:
                return choice, "minimal_execution_prior"
        return None, "pre_plan_structure_unavailable"
    for enabled, strategy, reason in (
        (policy.staged, "staged_fanout", "dependency_limited"),
        (policy.parallel, "parallel_fanout", "independent_subtasks"),
    ):
        if enabled and strategy in eligible:
            return eligible[strategy], reason
    if policy.minimal and "single_worker_fanout" in eligible:
        reason = ("dependency_limited" if structure.frontier_width == 1 and structure.dependencies
                  else "conservative_concurrency")
        return eligible["single_worker_fanout"], reason
    return None, "baseline_fallback"


def recommend(stage: Stage, facts: TaskFeatures, limits: TopologyLimits, policy: TopologyPolicy,
              *, nodes=None, admission=Admission(), shared_state="unknown", history=None,
              budget: WorkflowBudget | None = None, plan_source="operator"):
    validate_boundary(stage, facts, nodes)
    if shared_state not in ("unknown", "shared", "isolated") or plan_source not in ("operator", "planner"):
        raise ValueError("invalid topology decision inputs")
    structure = dependency_structure(nodes)
    if structure.status == "unsupported_graph_size":
        nodes = None
    elif nodes is not None:
        nodes = tuple(sorted(nodes, key=lambda n: n.id))
    plan = [asdict(n) for n in nodes] if nodes is not None else None
    plan_sha256 = _digest(plan) if structure.status == "valid" else None
    facts = reconcile_plan(facts, nodes, structure, plan_source)
    admission_result = workflow_admission(stage, limits, structure, budget)
    assessment = assess(facts)
    candidates = eligible_candidates(stage, limits, admission, structure, shared_state, facts.conflicts,
                                     budget_status=admission_result["status"], plan_sha256=plan_sha256)
    choice, reason = choose(stage, assessment, facts, policy, structure, candidates)
    config = asdict(policy)
    roles = (["tagger" if choice.topology == "solo" else "planner", "worker"]
             + (["reviewer"] if limits.review_required else [])) if choice else None
    return {
        "version": VERSION, "stage": stage, "features": asdict(facts), "assessment": asdict(assessment),
        "limits": asdict(limits), "admission": asdict(admission),
        "admission_source": "supplied_preflight" if admission.reference else "unknown",
        "shared_state": {"value": shared_state, "source": "operator" if shared_state != "unknown" else "unknown"},
        "plan": plan, "plan_sha256": plan_sha256, "plan_source": plan_source if nodes is not None else None,
        "workflow_budget": asdict(budget) if budget is not None else None, "budget_admission": admission_result,
        "structure": asdict(structure), "policy": config, "policy_sha256": _digest(config),
        "candidates": [{**asdict(c), "eligible": not c.reasons} for c in candidates], "reason": reason,
        "recommendation": asdict(choice) if choice else None, "roles": roles,
        "configured_worker_limit": limits.agents,
        "structural_worker_limit": min(limits.agents, structure.frontier_width) if structure.frontier_width else None,
        "cli_invocations": None, "model_requests": None,
        "planning_overhead_already_incurred": stage == "post_plan",
        "history": history if history is not None else {"status": "topology_evidence_unready"},
        "dispatch_changed": False,
    }


def shadow_advice(cfg, workspace, stage: Stage, plans=None):
    limits = TopologyLimits(cfg.topology, cfg.agents, workspace, router=cfg.router,
                            topology_pinned=cfg.topology_explicit, agents_explicit=cfg.agents_explicit,
                            max_tasks=cfg.max_tasks, max_attempts=cfg.attempts_limit(),
                            review_required=cfg.review,
                            checks_required=cfg.require_checks is True or (bool(cfg.checks) and cfg.checks_required()),
                            checks_configured=bool(cfg.checks), capped=cfg.max_cost is not None,
                            budget_cap_usd=cfg.max_cost,
                            permission="edit-sandbox" if cfg.permissions == "edit" else "commands")
    policy = cfg.topology_advice
    plans = plans if cfg.topology != "solo" else None
    context = {"requirements": {"workspace": {"value": workspace, "source": "verified_environment"},
                                "permission": {"value": limits.permission, "source": "explicit"}}}
    if plans is not None and len(plans) == 1:
        context["task"] = {"tags_source": plans[0].tags_source}
    facts = task_features(context, plans[0] if plans is not None and len(plans) == 1 else None)
    return recommend(stage, facts, limits, policy, nodes=planned_nodes(plans) if plans is not None else None,
                     plan_source="planner")


def topology_history(source: EvidenceLookup, reviewed_digest, as_of):
    """Phase 7B artifacts describe profiles. No Phase 7D topology cohort is promotable."""
    from .cold_start_evidence import reviewed_source

    if not is_hash(reviewed_digest):
        return {"status": "review_required"}
    try:
        _, report = reviewed_source(source, reviewed_digest)
    except Exception:  # noqa: BLE001 - optional evidence cannot disrupt advice
        return {"status": "invalid_or_unreviewed_snapshot"}
    result = {"reference": reviewed_digest, "artifact": report["evidence_sha256"], "kind": report["kind"]}
    if not number(as_of) or as_of < report["holdout_end"]:
        return {**result, "status": "evidence_unavailable_at_boundary"}
    if as_of - report["cutoff"] > report["freshness_seconds"]:
        return {**result, "status": "stale_evidence"}
    return {**result, "status": "incompatible_profile_comparison",
            "profile_readiness": report["readiness"], "profile_training_rows": report["training_rows"],
            "profile_holdout_rows": report["holdout_rows"]}


def describe_observation(row, as_of):
    """Reuse strict requested-profile resource accounting without adding role time to elapsed time."""
    from .requested_calibration import _resources, labels

    def breakdown(role=None):
        resources = _resources(row, role)
        cost = resources["api_equivalent_usd"]
        return {**resources, "api_equivalent_usd": str(cost) if cost is not None else None}

    functional, delivery, operational = labels(row, as_of)
    return {
        "functional_correctness": functional,
        "independent_delivery": delivery,
        "operational_success": operational,
        "execution": row["execution"],
        "elapsed_wall_ms": row["wall_ms"], "wall_timing": row["timing"],
        "summed_execution": breakdown(),
        "roles": {role: breakdown(role) for role in ("planner", "worker", "reviewer")
                  if any(a["role"] == role for a in row["attempts"])},
        "known_started_invocations": sum(a["started"] is True for a in row["attempts"]),
        "unresolved_invocations": row["unresolved_invocations"],
        "retries": row["retries"], "actual_billed_usd": None, "model_requests": None,
    }
