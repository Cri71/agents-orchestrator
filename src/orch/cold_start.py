"""Task-aware advisory tie-breaking over existing ranked and admitted candidates."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, fields, replace
from typing import Literal, Protocol

from .planner import DIFFICULTIES, SIZES, TASK_TYPES
from .profiles import AgentProfile
from .ranking import RANKING_POLICIES, RankingEvidence, RankingResult
from .router import _digest, replay_ranking

VERSION = 2
POLICY_VERSION = 1
COMPLEXITIES = ("trivial", "simple", "moderate", "complex")
PERFORMANCE_DIMENSIONS = {"latency_ms", "reliability"}
NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
SOURCES = {"explicit", "task_metadata", "verified_environment", "inferred", "planner", "tagger", "operator"}
REVERSIBILITY = ("reversible", "irreversible")
CONSEQUENCE = ("low", "high")
VERIFICATION = ("deterministic", "independent", "manual")


@dataclass(frozen=True)
class Fact:
    value: str | int | tuple[str, ...] | None = None
    source: str = "unknown"


@dataclass(frozen=True)
class TaskHints:
    file_count: int | None = None
    reversibility: str | None = None
    consequence: str | None = None
    verification: str | None = None
    difficulty: str | None = None

    def __post_init__(self):
        if (self.file_count is not None and (type(self.file_count) is not int or self.file_count < 0)
                or self.reversibility not in (None, *REVERSIBILITY)
                or self.consequence not in (None, *CONSEQUENCE)
                or self.verification not in (None, *VERIFICATION)
                or self.difficulty not in (None, *DIFFICULTIES)):
            raise ValueError("invalid cold-start task hints")


@dataclass(frozen=True)
class TaskFeatures:
    category: Fact
    size: Fact
    difficulty: Fact
    file_count: Fact
    dependency_count: Fact
    dependency_depth: Fact
    context_tokens: Fact
    output_tokens: Fact
    capabilities: Fact
    tools: Fact
    permission: Fact
    workspace: Fact
    quality_floor_declared: Fact
    reversibility: Fact
    consequence: Fact
    verification: Fact
    conflicts: tuple[str, ...]
    version: int = VERSION


def _number(value):
    return type(value) is int and value >= 0


def _fact(value, source):
    return Fact(value, source) if value is not None else Fact()


def task_features(context, task=None, hints=TaskHints()):
    """Summarise metadata only. Task prompts, file paths and dependency IDs stay out."""
    tags = context.get("task") or {}
    requirements = context.get("requirements", {})
    source = tags.get("tags_source")
    source = source if source in ("planner", "tagger") else "task_metadata"
    conflicts = []

    def requirement(name, valid):
        item = requirements.get(name)
        if not isinstance(item, dict) or not valid(item.get("value")):
            return Fact()
        provenance = item.get("source")
        return _fact(item["value"], provenance if provenance in SOURCES else "unknown")

    def tag(name, allowed, requirement_name=None):
        value = getattr(task, name, None) if task is not None else tags.get(name)
        declared = requirement(requirement_name or name, lambda x: x in allowed)
        if value in allowed and declared.value is not None and declared.value != value:
            conflicts.append(name)
        return declared if declared.source == "explicit" or value not in allowed else Fact(value, source)

    def names(key):
        items = requirements.get(key, ())
        values = [r for r in items if isinstance(r, dict) and isinstance(r.get("value"), str)
                  and NAME.fullmatch(r["value"])]
        sources = {r["source"] for r in values if r.get("source") in SOURCES}
        if not values or len(values) != len(items):
            return Fact()
        return Fact(tuple(sorted({r["value"] for r in values})),
                    next(iter(sources)) if len(sources) == 1 else "mixed")

    category = tag("type", (*TASK_TYPES, "other"), "task_type")
    size = tag("size", SIZES)
    difficulty = tag("difficulty", DIFFICULTIES)
    if hints.difficulty is not None:
        if difficulty.value is not None and hints.difficulty != difficulty.value:
            conflicts.append("difficulty")
        if difficulty.source != "explicit":
            difficulty = Fact(hints.difficulty, "operator")
    dependencies = task.depends_on if task is not None else tags.get("depends_on")
    depth = task.depth if task is not None else tags.get("depth")
    files = len(set(task.files)) if task is not None and task.files else None
    if hints.file_count is not None and files is not None and hints.file_count != files:
        conflicts.append("file_count")
    permission = requirement("permission", lambda x: x in ("edit-sandbox", "edit-asymmetric", "commands"))
    workspace = requirement("workspace", lambda x: x in ("shared", "worktree"))
    reversal = _fact(hints.reversibility, "operator")
    if reversal.value is None and workspace.value == "worktree" and permission.value == "edit-sandbox":
        reversal = Fact("reversible", "inferred")
    quality = requirement("quality_floor", lambda x: type(x) in (int, float))
    return TaskFeatures(
        category, size, difficulty, _fact(hints.file_count, "operator") if hints.file_count is not None
        else _fact(files, "planner"),
        _fact(len(dependencies), "task_metadata") if isinstance(dependencies, (tuple, list)) else Fact(),
        _fact(depth, "inferred") if _number(depth) else Fact(), requirement("context_tokens", _number),
        requirement("output_tokens", _number), names("capabilities"), names("tools"),
        permission, workspace, _fact("declared" if quality.value is not None else None, quality.source),
        reversal, _fact(hints.consequence, "operator"),
        _fact(hints.verification, "operator"), tuple(dict.fromkeys(conflicts)),
    )


@dataclass(frozen=True)
class Assessment:
    category: str | None
    complexity: str
    uncertainty: Literal["incomplete", "conflicting", "heuristic"]
    missing: tuple[str, ...]
    reasons: tuple[str, ...]


def assess(task: TaskFeatures) -> Assessment:
    missing = tuple(k for k, v in vars(task).items() if isinstance(v, Fact) and v.value is None)
    category = task.category.value
    structure = tuple(code for condition, code in (
        (task.size.value in ("l", "xl"), "large_change"),
        ((task.file_count.value or 0) >= 5, "many_files"),
        ((task.dependency_depth.value or 0) >= 3, "deep_dependencies"),
    ) if condition)
    difficult = task.difficulty.value == "hard"
    if task.conflicts or (structure and task.difficulty.value == "easy"):
        return Assessment(category, "unknown", "conflicting", missing, ("conflicting_task_features", *structure))
    if task.consequence.value == "high" or difficult or structure:
        reasons = (*(("high_consequence",) if task.consequence.value == "high" else ()),
                   *(("declared_hard",) if difficult else ()), *structure)
        complexity = "complex"
    elif category in ("fix", "test", "docs") and task.size.value in ("xs", "s") and task.difficulty.value == "easy":
        if (task.difficulty.source not in ("explicit", "operator") or task.dependency_count.value is None
                or task.dependency_depth.value is None or task.file_count.value is None):
            return Assessment(category, "unknown", "incomplete", missing, ("unconfirmed_small_change",))
        if task.dependency_count.value == 0 and task.dependency_depth.value == 1 and task.file_count.value == 1:
            complexity = "trivial" if task.size.value == "xs" else "simple"
            reasons = ("corroborated_small_easy_local_change",)
        else:
            complexity, reasons = "moderate", ("small_change_scope_not_local",)
    elif any(value is None for value in (category, task.size.value, task.difficulty.value)):
        return Assessment(category, "unknown", "incomplete", missing, ("missing_task_classification",))
    else:
        complexity, reasons = "moderate", ("no_simple_or_complex_rule",)
    return Assessment(category, complexity, "incomplete" if missing else "heuristic", missing, reasons)


@dataclass(frozen=True)
class ColdStartPolicy:
    preferences: tuple[tuple[str, str, str], ...]
    version: int = POLICY_VERSION

    def __post_init__(self):
        keys = [(p, c) for p, c, _ in self.preferences]
        if (type(self.version) is not int or self.version != POLICY_VERSION or len(set(keys)) != len(keys)
                or any(p not in RANKING_POLICIES or c not in COMPLEXITIES or e not in ("low", "high")
                       for p, c, e in self.preferences)):
            raise ValueError("invalid cold-start policy")
        object.__setattr__(self, "preferences", tuple(sorted(self.preferences)))

    def preference(self, policy, complexity):
        return next((e for p, c, e in self.preferences if (p, c) == (policy, complexity)), None)


DEFAULT = ColdStartPolicy(tuple(sorted((
    ("balanced", "trivial", "low"), ("balanced", "simple", "low"),
    ("balanced", "complex", "high"), ("performance", "complex", "high"),
))))


def load_policy(setting):
    if setting == "default":
        return DEFAULT
    from pathlib import Path

    from .requested_evidence import read

    doc = read(Path(setting))
    if set(doc) != {"version", "preferences"} or not isinstance(doc["preferences"], dict):
        raise ValueError("invalid cold-start policy file")
    if any(p not in RANKING_POLICIES or not isinstance(values, dict) for p, values in doc["preferences"].items()):
        raise ValueError("invalid cold-start preferences")
    return ColdStartPolicy(tuple(sorted((p, c, e) for p, values in doc["preferences"].items()
                                        for c, e in values.items())), doc["version"])


@dataclass(frozen=True)
class HistoricalProjection:
    status: str
    evidence: tuple[tuple[AgentProfile, RankingEvidence], ...] = ()
    reference: str | None = None
    identity: str | None = None
    gate_reasons: tuple[str, ...] = ()
    review: dict | None = None


@dataclass(frozen=True)
class CalibrationSnapshot:
    artifact: dict
    cutoff: float
    until: float


class EvidenceLookup(Protocol):
    """Supply a frozen evidence snapshot. Approval is an independent advisor input."""

    def snapshot(self) -> CalibrationSnapshot: ...


def _preferred(snapshot, baseline, assessment, task, policy, requirements):
    if len(baseline.ordered) < 2:
        return None, "no_candidate_tie"
    if PERFORMANCE_DIMENSIONS.intersection(baseline.compared_dimensions):
        return None, "comparable_performance_available"
    if assessment.complexity == "unknown":
        return None, "task_complexity_unknown"
    effort = policy.preference(baseline.policy.name, assessment.complexity)
    if effort is None:
        return None, "no_operator_preference"
    if effort == "low" and task.difficulty.source not in ("explicit", "operator"):
        return None, "uncorroborated_difficulty"
    if effort == "low" and (task.reversibility.value != "reversible" or task.consequence.value == "high"):
        return None, "reversibility_or_consequence_guard"
    pin = requirements.get("pin") or {}
    if (pin.get("value") or {}).get("effort") is not None:
        return None, "effort_pinned"
    left, *others = baseline.ordered
    if (left.profile.backend != "codex" or left.identity[0] != "openai"
            or any(r.identity != left.identity or r.profile.backend != left.profile.backend
                   or r.profile.model != left.profile.model for r in others)
            or {r.profile.effort for r in baseline.ordered} != {"low", "high"}):
        return None, "incomparable_effort_settings"
    records = snapshot.records(left.identity[1]) if snapshot and snapshot.content_hash == baseline.registry_hash else []
    model = next((m for m in records if (m["provider"], m["model_id"], m["version"]) == left.identity), {})
    facts = model.get("published", {})
    if not facts.get("codex_cli_listed") or not {"low", "high"} <= set(facts.get("codex_cli_efforts") or ()):
        return None, "effort_support_unverified"
    return next(r.profile for r in baseline.ordered if r.profile.effort == effort), "operator_effort_preference"


def advise(record, snapshot, policy, task, *, baseline: RankingResult | None = None, lookup: EvidenceLookup | None = None,
           reviewed_digest: str | None = None, scope_bindings: dict | None = None):
    baseline = baseline if baseline is not None else replay_ranking(record["candidates"], record["policy"])
    assessment = assess(task)
    requirements = record["context"].get("requirements", {})
    projection = HistoricalProjection("not_supplied")
    if lookup is not None:
        from .cold_start_evidence import project

        if snapshot is None or snapshot.content_hash != baseline.registry_hash:
            projection = HistoricalProjection("incompatible_registry")
        else:
            projection = project(lookup, reviewed_digest, scope_bindings, record, task, baseline)
    evidence = dict(projection.evidence) if projection.status == "ready" else {}
    candidates, measured = record["candidates"], baseline
    # A supplemental metric must not displace an already comparable performance criterion.
    missing = (() if PERFORMANCE_DIMENSIONS.intersection(baseline.compared_dimensions) else
               tuple(dim for dim, state in baseline.omitted_dimensions
                     if dim in PERFORMANCE_DIMENSIONS and state == "missing"))
    if projection.status == "ready" and (not evidence or set(evidence) != {r.profile for r in baseline.ordered}):
        projection = replace(projection, status="incomplete_candidate_projection")
    elif evidence and missing:
        # Existing comparable metrics have priority. Fill only genuinely missing dimensions.
        enriched = []
        for candidate in candidates:
            profile = AgentProfile(**candidate["profile"])
            additions = asdict(evidence[profile]) if profile in evidence else {}
            metrics = {**candidate.get("ranking_evidence", {}),
                       **{dim: additions[dim] for dim in missing if additions.get(dim)}}
            enriched.append({**candidate, "ranking_evidence": metrics})
        candidates = enriched
        measured = replay_ranking(candidates, record["policy"])
    projected_dimensions = tuple(dim for dim in measured.compared_dimensions if dim in missing)
    preferred, reason = _preferred(snapshot, measured, assessment, task, policy, requirements)
    experimental = (replay_ranking(candidates, record["policy"], cold_start_preferred=preferred)
                    if preferred is not None else measured)
    config = asdict(policy)
    return {
        "version": VERSION, "policy": config, "policy_sha256": _digest(config),
        "features": asdict(task), "assessment": asdict(assessment),
        "pin": requirements.get("pin"), "preference": asdict(preferred) if preferred else None,
        "preference_reason": reason, "history": {"status": projection.status, "reference": projection.reference,
                                                  "identity": projection.identity,
                                                  "gate_reasons": projection.gate_reasons,
                                                  "review": projection.review,
                                                  "projected_dimensions": projected_dimensions},
        "baseline": asdict(baseline), "historical_ranking": asdict(measured) if projected_dimensions else None,
        "experimental": asdict(experimental), "dispatch_changed": False,
    }


def replay_features(data):
    """Decode the metadata-only feature snapshot retained by shadow."""
    names = {f.name for f in fields(TaskFeatures)} - {"version", "conflicts"}
    if set(data) != names | {"version", "conflicts"} or data["version"] not in (1, VERSION):
        raise ValueError("unsupported cold-start feature snapshot")
    facts = {name: Fact(**data[name]) for name in names}
    if any(f.source not in SOURCES | {"unknown", "mixed"} for f in facts.values()):
        raise ValueError("invalid task feature provenance")
    # Restore tuple-valued facts after a JSON round trip.
    for name in ("capabilities", "tools"):
        if isinstance(facts[name].value, list):
            facts[name] = replace(facts[name], value=tuple(facts[name].value))
    return TaskFeatures(**facts, conflicts=tuple(data["conflicts"]), version=data["version"])
