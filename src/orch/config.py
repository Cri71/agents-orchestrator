from __future__ import annotations

import json
import os
import shlex
from math import isfinite
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .cold_start import ColdStartPolicy
    from .exploration_live import Selection as LiveExplorationSelection
    from .exploration_shadow import Selection as ExplorationSelection
    from .performance_shadow import Selection
    from .provider_policy import Selection as ProviderPolicySelection
    from .public_validation import Selection as ValidationSelection
    from .topology_advisor import TopologyPolicy

from .modes import DEFAULT_MODE, MODES
from .profiles import BACKENDS, AgentProfile
from .ranking import RANKING_POLICIES

# What agents may do without a human to approve it. See "Permissions" in the README.
#   edit:     edit files and run shell commands in a sandbox: writes only in the working
#             directory, no network (Claude: Claude Code's Bash sandbox; Codex: workspace-write)
#   commands: shell commands with network (Claude: Bash unsandboxed; Codex: sandbox gets network)
PERMISSIONS = ("edit", "commands")
# what a run's permissions meant, recorded per run (runs.permission_profile): `edit` runs
# before this profile existed were "edit-asymmetric" (Claude had no shell, Codex a sandboxed one)
PERMISSION_PROFILES = {"edit": "edit-sandbox", "commands": "commands"}
# Claude Code's Bash sandbox for `edit` workers, matching Codex's workspace-write sandbox:
# Bash runs without approval but only sandboxed (no unsandboxed retry), writes stay in the
# working directory and temp, every host is refused, and Claude exits if the sandbox can't
# start (bubblewrap and socat on Linux) instead of running commands unsandboxed
CLAUDE_EDIT_SANDBOX = {"sandbox": {
    "enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
    "failIfUnavailable": True, "network": {"allowedDomains": [], "strictAllowlist": True}}}

# solo: one agent does the whole goal; fanout: the planner splits it across agents;
# auto: plan, then decide in code (see topology.py)
TOPOLOGIES = ("solo", "fanout", "auto")
# worktree: every attempt in its own git worktree; shared: everyone in the working
# directory; auto: worktree when the working directory is in a git repository
WORKSPACES = ("auto", "worktree", "shared")
# live: the critical-path scheduler dispatches fanout runs; shadow: first fit, with the
# scheduler's choice only recorded
SCHEDULERS = ("live", "shadow")

# git commands a read-only Claude agent (reviewer, grader) may run: its prompt tells it
# to read the diff itself (`git diff $base HEAD`), which `default` mode would refuse
READ_ONLY_GIT = ["Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
                 "Bash(git status:*)"]

CODEX_PERMISSION_ARGS = {
    # workspace-write: Codex edits the working directory, commands run sandboxed.
    # codex-cli 0.162 rejects `--full-auto`, the old alias for this sandbox.
    "edit": ["--sandbox", "workspace-write"],
    "commands": ["--sandbox", "workspace-write",
                 "-c", "sandbox_workspace_write.network_access=true"],
}


def default_db_path() -> Path:
    if env := os.environ.get("ORCH_DB"):
        return Path(env).expanduser()
    return Path.home() / ".orch" / "orch.db"


@dataclass
class Config:
    agents: int = 10
    backends: list[str] = field(default_factory=lambda: ["claude"])
    planner_backend: str = "claude"
    cwd: Path = field(default_factory=Path.cwd)
    max_tasks: int = 20
    max_attempts: int | None = None  # None: the mode's default
    task_timeout: float = 900.0
    stall_timeout: float = 300.0
    review: bool = True
    claude_bin: str = field(default_factory=lambda: os.environ.get("ORCH_CLAUDE_BIN", "claude"))
    codex_bin: str = field(default_factory=lambda: os.environ.get("ORCH_CODEX_BIN", "codex"))
    permissions: str = "edit"
    # Claude tools allowed without approval; "commands" defaults to all of Bash
    allowed_tools: list[str] = field(default_factory=list)
    # extra flags appended after the permission flags
    claude_args: list[str] = field(
        default_factory=lambda: shlex.split(os.environ.get("ORCH_CLAUDE_ARGS", ""))
    )
    codex_args: list[str] = field(
        default_factory=lambda: shlex.split(os.environ.get("ORCH_CODEX_ARGS", ""))
    )
    # used to build profiles when `profiles` is empty (the --backend/--model/--effort shorthand)
    model: str | None = None
    effort: str | None = None
    # one profile per agent slot, cycled when there are more slots than profiles
    profiles: list[AgentProfile] = field(default_factory=list)
    planner: AgentProfile | None = None  # planner and reviewer; defaults to planner_backend
    db_path: Path = field(default_factory=default_db_path)
    topology: str = "fanout"
    bench_id: int | None = None  # set for runs started by `orch bench`
    # bench only: a solo retry in a shared tree starts from the base commit (throwaway clones)
    reset_on_retry: bool = False
    # shell commands run after each successful worker attempt and once at the end
    checks: list[str] = field(default_factory=list)
    workspace: str = "auto"
    keep_worktrees: bool = False
    mode: str = DEFAULT_MODE  # see modes.py; explicit flags override its defaults
    require_checks: bool | None = None  # a failed attempt check fails the attempt
    max_cost: float | None = None  # hard USD budget for the run (see Supervisor._budget_gate)
    reviewer: AgentProfile | None = None  # None: picked by the mode (default: the planner)
    profiles_explicit: bool = False  # the lineup came from -a, so the mode may not pick
    scheduler: str = "shadow"
    # None: the bundled src/orch/data/predictions.json; "off": hardcoded priors; else a path
    predictions: str | None = None
    # debugging only: override the predictions file's k (history weight n / (n + k))
    prior_k: float | None = None
    explore: float | None = None  # None: the mode's chance of trying an untried profile
    router: str = "off"
    codex_request_profiles: tuple[AgentProfile, ...] = ()
    codex_auth: str | None = None
    codex_execution: str | None = None
    provider_policy: ProviderPolicySelection | None = None
    public_validation: ValidationSelection | None = None
    codex_input_tokens: int = 100_000
    codex_output_tokens: int = 20_000
    registry_path: Path | None = None
    ranking_policy: str | None = None
    calibration_path: Path | None = None
    adaptive_protocol: str | None = None
    adaptive_policy: str | None = None
    adaptive_fallback: str = "abstain"
    cold_start: ColdStartPolicy | None = None
    performance_shadow: Selection | None = None
    exploration_shadow: ExplorationSelection | None = None
    exploration_live: LiveExplorationSelection | None = None
    topology_advice: TopologyPolicy | None = None
    topology_explicit: bool = False
    agents_explicit: bool = False
    evidence_archive: Path | None = None
    evidence_db: Path | None = None

    @property
    def adaptive_shadow(self) -> bool:
        return (self.calibration_path is not None or self.adaptive_protocol is not None
                or self.adaptive_policy is not None or self.adaptive_fallback != "abstain")

    def __post_init__(self) -> None:
        if self.exploration_live is not None and (
                self.router != "rules" or self.scheduler != "shadow" or not self.codex_request_profiles
                or self.exploration_shadow is not None or self.performance_shadow is not None
                or not self.review or not self.profiles_explicit
                or not set(self.exploration_live.review.policy.allow_profiles) <= {
                    p.spec for p in set(self.profiles) & set(self.codex_request_profiles)}):
            raise ValueError("live exploration requires reviewed Codex Rules, first-fit placement, and an approved Worker pool")
        if self.exploration_shadow is not None and (self.router not in ("shadow", "rules") or self.adaptive_shadow):
            raise ValueError("exploration advice requires non-adaptive --router shadow or --router rules")
        if self.performance_shadow is not None and (self.router != "shadow" or self.adaptive_shadow):
            raise ValueError("performance advice requires non-adaptive --router shadow")
        if self.cold_start is not None and (self.router != "shadow" or self.adaptive_shadow):
            raise ValueError("cold-start advice requires --router shadow without adaptive options")
        if self.router == "adaptive":
            raise ValueError("adaptive_live_unavailable: promotion gates are unsatisfied")
        if self.adaptive_shadow:
            from .adaptive import sha256

            if self.router != "shadow":
                raise ValueError("adaptive evidence options require --router shadow")
            if self.adaptive_protocol is not None and not sha256(self.adaptive_protocol):
                raise ValueError("--adaptive-protocol requires a SHA-256 protocol ID")
            if self.adaptive_policy is not None and self.adaptive_policy not in RANKING_POLICIES:
                raise ValueError("invalid adaptive ranking policy")
            if self.adaptive_fallback not in ("abstain", "rules"):
                raise ValueError("invalid adaptive fallback policy")
        if self.router not in ("off", "shadow", "rules"):
            raise ValueError("router must be off, shadow or rules")
        if self.registry_path is not None and self.router == "off":
            raise ValueError("--registry requires --router shadow or rules")
        if self.ranking_policy is not None:
            if self.router == "off":
                raise ValueError("--ranking-policy requires --router shadow or rules")
            if self.ranking_policy not in RANKING_POLICIES:
                raise ValueError(f"unknown ranking policy: {self.ranking_policy}")
        if self.router == "rules":
            if self.topology != "fanout" or self.workspace != "shared":
                raise ValueError("--router rules requires --topology fanout --workspace shared")
            if self.max_cost is None or not isfinite(self.max_cost) or self.max_cost <= 0:
                raise ValueError("--router rules requires a finite positive --max-cost estimate")
            if self.permissions != "edit" or self.allowed_tools or self.claude_args or self.codex_args:
                raise ValueError("--router rules requires edit permissions without tool or CLI overrides")
        if not 1 <= self.agents <= 10:
            raise ValueError("agents must be between 1 and 10")
        if self.max_tasks < 1 or (self.max_attempts is not None and self.max_attempts < 1):
            raise ValueError("max tasks and max attempts must be at least 1")
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {tuple(MODES)}")
        if self.scheduler not in SCHEDULERS:
            raise ValueError(f"scheduler must be one of {SCHEDULERS}")
        if self.explore is not None and not 0 <= self.explore <= 1:
            raise ValueError("explore must be between 0 and 1")
        if self.prior_k is not None and self.prior_k < 0:
            raise ValueError("prior k must be at least 0")
        if self.max_cost is not None and self.max_cost <= 0:
            raise ValueError("max cost must be positive")
        if self.task_timeout <= 0 or self.stall_timeout <= 0:
            raise ValueError("timeouts must be positive")
        if self.topology not in TOPOLOGIES:
            raise ValueError(f"topology must be one of {TOPOLOGIES}")
        if self.workspace not in WORKSPACES:
            raise ValueError(f"workspace must be one of {WORKSPACES}")
        if self.permissions not in PERMISSIONS:
            raise ValueError(f"permissions must be one of {PERMISSIONS}")
        unknown = [b for b in self.backends if b not in BACKENDS]
        if unknown or not self.backends:
            raise ValueError(f"backends must be a non-empty subset of {BACKENDS}")
        if self.planner_backend not in BACKENDS:
            raise ValueError(f"planner backend must be one of {BACKENDS}")
        if not self.profiles:
            self.profiles = [AgentProfile(b, self.model, self.effort) for b in self.backends]
        if self.planner is None:
            self.planner = AgentProfile(self.planner_backend, self.model, self.effort)
        self.backends = list(dict.fromkeys(p.backend for p in self.profiles))
        if self.public_validation is not None and (self.codex_execution != "hardened" or self.workspace != "shared"):
            raise ValueError("public validation requires hardened execution and --workspace shared")
        if self.provider_policy is not None and self.codex_execution != "hardened":
            raise ValueError("provider policy requires hardened execution")
        if self.codex_execution is not None and (
                self.codex_execution != "hardened" or self.router != "rules" or self.codex_auth != "subscription"
                or not self.review or self.checks or self.exploration_live is not None
                or self.exploration_shadow is not None or self.topology_advice is not None
                or self.agents != 1):
            raise ValueError("hardened execution requires subscription Rules, one slot and mandatory review,"
                             " without host checks or exploration")
        if self.codex_request_profiles or self.codex_auth or self.router == "rules" and self.backends == ["codex"]:
            if (self.router != "rules" or self.backends != ["codex"] or self.planner.backend != "codex"
                    or self.review and (self.reviewer is None or self.reviewer.backend != "codex")
                    or self.codex_auth not in ("api-key", "subscription")):
                raise ValueError("Codex Rules requires a single Codex backend, explicit role profiles and --codex-auth")
            declared = set(self.profiles) | {self.planner}
            if self.review:
                declared.add(self.reviewer)
            if not set(self.codex_request_profiles) <= declared or not self.codex_request_profiles:
                raise ValueError("--allow-codex-request must name configured Codex profiles")
            if any(not p.model or not p.effort for p in declared):
                raise ValueError("Codex Rules profiles require exact requested model and effort")
            if any(type(n) is not int or not 0 < n <= 10_000_000
                   for n in (self.codex_input_tokens, self.codex_output_tokens)):
                raise ValueError("Codex token estimate envelopes must be between 1 and 10000000")

    @property
    def params(self) -> dict:
        if self.explore is None:
            return MODES[self.mode]
        return {**MODES[self.mode], "explore": self.explore}

    def attempts_limit(self) -> int:
        return self.max_attempts or self.params["max_attempts"]

    def checks_required(self) -> bool:
        return self.params["require_checks"] if self.require_checks is None else self.require_checks

    def checks_per_attempt(self) -> bool:
        return self.params["attempt_checks"] or self.checks_required()

    def resolved(self) -> dict:
        """The mode's defaults after explicit flags, as stored in runs.config_json."""
        return {"mode": self.mode, "max_attempts": self.attempts_limit(),
                "require_checks": self.checks_required(),
                "attempt_checks": self.checks_per_attempt(),
                "quality_target": self.params["quality_target"], "lam": self.params["lam"],
                "max_cost": self.max_cost, "scheduler": self.scheduler,
                "predictions": self.predictions, "prior_k": self.prior_k,
                "explore": self.params["explore"]}

    def slot_profiles(self) -> list[AgentProfile]:
        if self.topology == "solo":  # one agent, the first profile listed
            return self.profiles[:1]
        return [self.profiles[i % len(self.profiles)] for i in range(self.agents)]

    def claude_permission_args(self, read_only: bool = False) -> list[str]:
        if read_only:  # the reviewer: no file edits, refused rather than asked
            args = ["--permission-mode", "default", "--disallowedTools=Edit,Write,NotebookEdit"]
        else:
            args = ["--permission-mode", "acceptEdits"]
            if self.permissions == "edit":
                args.append("--settings=" + json.dumps(CLAUDE_EDIT_SANDBOX, separators=(",", ":")))
        tools = self.allowed_tools or (["Bash"] if self.permissions == "commands" else [])
        if read_only:
            tools = [*READ_ONLY_GIT, *tools]
        if tools:
            # `=` form: the flag is variadic and would otherwise swallow later arguments
            args.append("--allowedTools=" + ",".join(tools))
        return args

    def codex_permission_args(self, read_only: bool = False) -> list[str]:
        if read_only:
            return ["--sandbox", "read-only", "--skip-git-repo-check"]
        return [*CODEX_PERMISSION_ARGS[self.permissions], "--skip-git-repo-check"]
