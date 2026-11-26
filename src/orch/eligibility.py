"""Pure evaluation of a configured model against evidenced execution requirements."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

from .profiles import BACKENDS, AgentProfile
from .registry import Registry

VERSION = 1
Status = Literal["supported", "unsupported", "unknown"]
Provenance = Literal["explicit", "task_metadata", "verified_environment", "inferred"]
T = TypeVar("T")


@dataclass(frozen=True)
class Requirement(Generic[T]):
    value: T
    source: Provenance
    mandatory: bool = True


@dataclass(frozen=True)
class ProfilePin:
    backend: str | None = None
    model: str | None = None
    effort: str | None = None


@dataclass(frozen=True)
class TaskRequirements:
    role: Requirement[str]
    task_type: Requirement[str] | None = None
    difficulty: Requirement[str] | None = None
    size: Requirement[str] | None = None
    workspace: Requirement[str] | None = None
    permission: Requirement[str] | None = None
    capabilities: tuple[Requirement[str], ...] = ()  # e.g. text_input, image_input
    tools: tuple[Requirement[str], ...] = ()
    context_tokens: Requirement[int] | None = None  # input tokens, including tool context
    output_tokens: Requirement[int] | None = None
    quality_floor: Requirement[float] | None = None
    budget_basis: Requirement[Literal["estimated", "strict_billing"]] | None = None
    pin: Requirement[ProfilePin] | None = None
    allowed_backends: Requirement[tuple[str, ...]] | None = None

    def __post_init__(self):
        if any(req is not None and req.value < 0
               for req in (self.context_tokens, self.output_tokens)):
            raise ValueError("token requirements must be nonnegative")
        if self.quality_floor is not None and not 0 <= self.quality_floor.value <= 1:
            raise ValueError("quality floor must be between zero and one")
        if self.budget_basis is not None and self.budget_basis.value not in ("estimated", "strict_billing"):
            raise ValueError("unknown budget basis")


@dataclass(frozen=True)
class LocalScope:
    backend: str
    environment: str  # opaque account/environment identifier, never a credential
    cli_version: str
    permission: str
    workspace: str
    read_only: bool = False
    tool_policy_hash: str | None = None


@dataclass(frozen=True)
class LocalEvidence:
    identity: tuple[str, str, str | None]
    scope: LocalScope
    expires_at: float
    reference: str
    available: bool | None = None
    backend_compatible: bool | None = None
    capabilities: tuple[tuple[str, bool], ...] = ()
    tools: tuple[tuple[str, bool], ...] = ()
    efforts: tuple[str, ...] | None = None  # complete verified set when supplied
    context_tokens: int | None = None
    output_tokens: int | None = None


@dataclass(frozen=True)
class Environment:
    now: float
    scope: LocalScope | None = None
    cli_version: str | None = None
    permission: str | None = None
    workspace: str | None = None
    passthrough: bool = False
    evidence: tuple[LocalEvidence, ...] = ()
    read_only: bool = False
    tool_policy_hash: str | None = None
    invocation_check: tuple[Status, str] | None = None


@dataclass(frozen=True)
class EligibilityPolicy:
    strict: bool = True
    allow_deprecated: bool = False


@dataclass(frozen=True)
class Constraint:
    name: str
    status: Status
    reason: str
    mandatory: bool
    provenance: Provenance
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class EligibilityResult:
    profile: AgentProfile
    identity: tuple[str, str, str | None] | None
    status: Literal["eligible", "ineligible", "unknown"]
    constraints: tuple[Constraint, ...]
    registry_hash: str | None
    policy_version: int
    explanation: str

    @property
    def unknown_evidence(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.constraints if c.status == "unknown")


def evaluate_eligibility(
    profile: AgentProfile,
    requirements: TaskRequirements,
    registry_snapshot: Registry | None,
    environment: Environment,
    policy: EligibilityPolicy = EligibilityPolicy(),
    *,
    measured_quality: tuple[float, str] | None = None,
) -> EligibilityResult:
    """Evaluate model facts and scoped observations at the supplied clock time."""
    checks = []

    def add(name, status, reason, req=None, refs=()):
        checks.append(Constraint(name, status, reason, req.mandatory if req else True,
                                 req.source if req else "inferred", tuple(sorted(set(refs)))))

    pin = requirements.pin
    if pin:
        matches = all(wanted is None or wanted == actual for wanted, actual in (
            (pin.value.backend, profile.backend), (pin.value.model, profile.model),
            (pin.value.effort, profile.effort),
        ))
        # A user pin is always binding.
        add("pin", "supported" if matches else "unsupported",
            "user_pin_matched" if matches else "user_pin_conflict",
            Requirement(pin.value, pin.source))

    allowed = requirements.allowed_backends
    backend_ok = profile.backend in BACKENDS and (allowed is None or profile.backend in allowed.value)
    add("backend", "supported" if backend_ok else "unsupported",
        "adapter_supported" if backend_ok else "backend_unsupported", allowed)

    for name, req, actual in (("permission", requirements.permission, environment.permission),
                              ("workspace", requirements.workspace, environment.workspace)):
        if req:
            state = "unknown" if actual is None else "supported" if actual == req.value else "unsupported"
            add(name, state, f"{name}_{'incompatible' if state == 'unsupported' else state}", req)
    if environment.passthrough:
        add("invocation", "unknown", "cli_passthrough_unverified")
    elif environment.invocation_check:
        add("invocation", *environment.invocation_check)
    if environment.cli_version is None:
        add("cli_version", "unknown", "cli_version_unverified")

    matches = registry_snapshot.records(profile.model) if registry_snapshot is not None else []
    model = matches[0] if len(matches) == 1 else None
    identity = None
    if model is None:
        reason = ("registry_unavailable" if registry_snapshot is None
                  else "ambiguous_model_identity" if matches
                  else "cli_default_identity_unknown" if profile.model is None
                  else "model_not_in_registry")
        add("identity", "unknown", reason)
    else:
        identity = (model["provider"], model["model_id"], model["version"])

    def refs(path):
        return [ref for key, ids in (model["evidence"].items() if model else ())
                if path == key or path.startswith(key + "/") or key.startswith(path + "/")
                for ref in ids]

    scope = environment.scope
    scope_matches = (scope is not None and bool(scope.environment) and scope.backend == profile.backend
                     and scope.cli_version == environment.cli_version
                     and scope.permission == environment.permission
                     and scope.workspace == environment.workspace
                     and scope.read_only == environment.read_only
                     and scope.tool_policy_hash == environment.tool_policy_hash)
    scoped = [e for e in environment.evidence
              if scope_matches and e.scope == scope and identity is not None and e.identity == identity]
    fresh = [e for e in scoped if environment.now < e.expires_at]

    def local(name, get, req=None, unsupported="capability_unsupported", published=None,
              source=(), compare_published=True):
        known = [(e, value) for e in fresh if (value := get(e)) is not None]
        evidence = [*source, *(e.reference for e, _ in known)]
        states = {value for _, value in known}
        if published is False or False in states:
            conflict = len(states) > 1 or (compare_published and published is False and True in states)
            reason = "evidence_conflict" if conflict else unsupported
            add(name, "unsupported", reason, req, evidence)
        elif states == {True} and published is True:
            add(name, "supported", "verified_support", req, evidence)
        else:
            expired = [e.reference for e in scoped if e not in fresh and get(e) is not None]
            add(name, "unknown", "evidence_expired" if expired and not known else "capability_unknown",
                req, [*evidence, *expired])

    if model:
        lifecycle = model["lifecycle"]["status"]
        if lifecycle == "retired" or (lifecycle == "deprecated" and not policy.allow_deprecated):
            add("lifecycle", "unsupported", f"model_{lifecycle}", refs=refs("/lifecycle/status"))
        else:
            add("lifecycle", "supported" if lifecycle else "unknown",
                "lifecycle_allowed" if lifecycle else "lifecycle_unknown", refs=refs("/lifecycle/status"))

    # Registry v1 backend scopes are free text. Keep their provenance but only
    # typed observations with a matching runtime scope can establish availability.
    local("backend_binding", lambda e: e.backend_compatible if e.backend_compatible is not None
          else True if e.available else None, unsupported="backend_unsupported",
          published=True, source=refs(f"/backends/{profile.backend}"))
    local("availability", lambda e: e.available, unsupported="model_unavailable",
          published=(model["availability"]["cli"] is not False) if model else None,
          source=refs("/availability/cli"))
    for req in requirements.capabilities:
        published = model["capabilities"].get(req.value) if model else None
        local(req.value, lambda e: dict(e.capabilities).get(req.value), req,
              published=published, source=refs(f"/capabilities/{req.value}"))
    for req in requirements.tools:
        local(f"tool:{req.value}", lambda e: dict(e.tools).get(req.value), req,
              published=True)  # tools are observed at the adapter, including permissions
    if profile.effort is not None:
        effort_path = "/published/codex_cli_efforts" if profile.backend == "codex" else "/reasoning_efforts"
        efforts = ((model.get("published", {}).get("codex_cli_efforts") if profile.backend == "codex"
                    else model["reasoning_efforts"]) if model else None)
        local("effort", lambda e: profile.effort in e.efforts if e.efforts is not None else None, unsupported="effort_unsupported",
              published=profile.effort in efforts if efforts is not None else None,
              source=refs(effort_path))

    for name, req in (("context_tokens", requirements.context_tokens),
                      ("output_tokens", requirements.output_tokens)):
        if not req:
            continue
        needed = req.value
        if name == "context_tokens" and requirements.output_tokens and requirements.output_tokens.mandatory:
            needed += requirements.output_tokens.value
        limit = model["limits"][name] if model else None
        local(name, lambda e: getattr(e, name) >= needed if getattr(e, name) is not None else None, req, "context_insufficient" if name == "context_tokens"
                     else "output_insufficient", limit >= needed if limit is not None else None,
              refs(f"/limits/{name}"), compare_published=False)
    if requirements.quality_floor:
        req = requirements.quality_floor
        status = ("unknown" if measured_quality is None else
                  "supported" if measured_quality[0] >= req.value else "unsupported")
        add("quality", status, f"quality_{status}", req,
            (measured_quality[1],) if measured_quality else ())

    blocking = [c for c in checks if c.mandatory and c.status != "supported"]
    if any(c.status == "unsupported" for c in blocking) or (blocking and policy.strict):
        status = "ineligible"
    else:
        status = "unknown" if blocking else "eligible"
    explanation = ", ".join(f"{c.name}: {c.reason}" for c in blocking) or "mandatory constraints satisfied"
    return EligibilityResult(profile, identity, status, tuple(checks),
                             registry_snapshot.content_hash if registry_snapshot else None,
                             VERSION, explanation)
