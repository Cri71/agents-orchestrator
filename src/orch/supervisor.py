"""The supervisor: plans, schedules tasks onto agent slots, retries and
reassigns failed tasks, and records every attempt in the store."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import __version__, gitutil, predictions
from .agents import AgentResult, UsageLimitError, make_backend, run_agent, usage_limit_error
from .checks import CheckResult, run_check
from .config import PERMISSION_PROFILES, Config
from .execution_facts import encode
from .metrics import finish_run_metrics
from .planner import (PlannedTask, handoff_text, parse_plan, parse_tags, planner_prompt,
                      reviewer_prompt, shared_files, split_result, split_review, tagger_prompt,
                      worker_prompt)
from .prices import estimate_cost, execution_rate_basis, fallback_attempt_cost, load_prices
from .prompt_files import prompts_hash
from .scheduler import Predictor, Scheduler, SlotView, TaskView
from .profiles import AgentProfile
from .store import Store
from .topology import decide, prior_minutes
from .workspace import Workspace, repo_root

if TYPE_CHECKING:
    from .codex_rules import Invocation as CodexInvocation
    from .live_routing import Invocation
    from .router import ShadowRouter


@dataclass
class SlotState:
    name: str
    profile: AgentProfile
    status: str = "idle"  # idle | busy
    task_key: str | None = None
    model_resolved: str | None = None  # learned from the CLI after the first call
    started: float | None = None
    live_tokens: int = 0
    tokens: int = 0
    cost: float = 0.0
    completed: int = 0
    failed: int = 0
    attempt_id: int | None = None  # the attempt running, or the last one
    pred_ms: float | None = None  # predicted duration of the running attempt
    reserved: float = 0.0  # --max-cost: what the running attempt is expected to cost

    route: dict | None = None
    live_claim_id: int | None = None
    invocation: Invocation | CodexInvocation | None = None

    @property
    def backend(self) -> str:
        return self.profile.backend

    @property
    def label(self) -> str:
        return self.profile.label(self.model_resolved)


@dataclass
class TaskState:
    planned: PlannedTask
    id: int
    status: str = "pending"  # pending | running | done | failed | skipped | skipped_budget
    attempts: int = 0
    agent: str | None = None
    backend: str | None = None
    started: float | None = None
    finished: float | None = None
    tokens: int = 0
    output: str = ""
    last_error: str | None = None
    tried_agents: set[str] = field(default_factory=set)
    ok_attempt_id: int | None = None  # the attempt whose output was accepted
    ready_at: float | None = None  # when the next attempt could start
    result: dict | None = None  # the accepted attempt's RESULT block
    files_changed: list[str] | None = None  # from git, in worktree mode
    attempt_started: float | None = None  # start of the running attempt
    sched: dict | None = None  # prediction and scheduler decision for the next attempt
    live_reviewed_start: bool = False

    @property
    def key(self) -> str:
        return self.planned.key


class Supervisor:
    def __init__(self, cfg: Config, store: Store, log: Callable[[str], None] | None = None):
        if cfg.router == "adaptive":
            raise ValueError("adaptive_live_unavailable: promotion gates are unsatisfied")
        self.cfg = cfg
        self.store = store
        self._log_cb = log
        self.logs: deque[str] = deque(maxlen=500)
        self.slots = [SlotState(f"agent-{i + 1}", p) for i, p in enumerate(cfg.slot_profiles())]
        self.tasks: dict[str, TaskState] = {}
        self.phase = "idle"
        self.run_id: int | None = None
        self.goal = ""
        self.final_output: str | None = None
        self.started: float | None = None
        self.finished: float | None = None
        self.tokens = 0
        self.cost = 0.0
        self.special = SlotState("planner", cfg.planner)  # planner / reviewer activity
        self.base_commit: str | None = None  # HEAD of cwd at run start, if it is a git repo
        self.final_checks: list[CheckResult] = []
        self.ws: Workspace | None = None  # set in worktree mode
        self.topology = cfg.topology  # auto resolves to solo or fanout after planning
        self.sched: Scheduler | None = None
        self.pred_critical_path_ms: int | None = None
        self._held: set[str] = set()  # tasks whose hold-back was logged
        self._downgraded: set[str] = set()  # tasks the budget forced to a cheaper slot
        # --max-cost: actual spend, with an unknown attempt cost counted at its prediction
        self.spent = Decimal(0) if cfg.router == "rules" else 0.0
        self.unknown_cost_attempts = 0
        self.budget_stop: str | None = None  # why dispatch stopped, once it has
        self.usage_limit: str | None = None  # the CLI's message, once a call hit the limit
        self.review_skipped_for_budget = False
        self._budget_waits: set[str] = set()  # tasks whose wait for budget was logged
        self._shadow: ShadowRouter | None = None
        self._exploration_uid: str | None = None
        self._live_uid: str | None = None
        self._live_selection = cfg.exploration_live
        self._live_workspace_initial = self._live_workspace_expected = None
        self._live_assignments = 0
        self._live_reserved = Decimal(0)
        self._live_generation = 0
        self._live_resource_uncertain = False
        self._shadow_cli_versions: dict[str, str | None] = {}
        self._shadow_codex = None
        self._rules_codex: CodexInvocation | None = None
        self._adaptive_invocation: Invocation | None = None
        self._adaptive_context: dict = {}
        self._adaptive_profiles: tuple[AgentProfile, ...] = ()

    # logging
    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.logs.append(line)
        if self._log_cb:
            self._log_cb(line)

    # main entry
    async def run(self, goal: str) -> int:
        if self.cfg.router == "adaptive":
            raise ValueError("adaptive_live_unavailable: promotion gates are unsatisfied")
        if self.cfg.codex_execution == "hardened":
            from .codex_hardened import validate_run_paths

            validate_run_paths(self.cfg)
        self.goal = goal
        self.started = time.time()
        serializable_cfg = (replace(self.cfg, exploration_shadow=None, exploration_live=None)
                            if self.cfg.exploration_shadow is not None or self.cfg.exploration_live is not None
                            else self.cfg)
        cfg_dict = {k: v for k, v in asdict(serializable_cfg).items()
                    if k not in ("db_path", "calibration_path", "adaptive_protocol", "adaptive_policy", "adaptive_fallback",
                                 "cold_start", "performance_shadow", "exploration_shadow", "exploration_live", "topology_advice", "topology_explicit", "agents_explicit",
                                 "evidence_archive", "evidence_db", "provider_policy", "public_validation")}
        if self.cfg.codex_execution is None:
            del cfg_dict["codex_execution"]
        else:
            from .codex_hardened import POLICY

            cfg_dict["codex_execution"] = POLICY
        if not self.cfg.codex_request_profiles:
            for key in ("codex_request_profiles", "codex_auth", "codex_input_tokens", "codex_output_tokens"):
                del cfg_dict[key]
        if self.cfg.router == "off":
            del cfg_dict["router"], cfg_dict["registry_path"], cfg_dict["ranking_policy"]
        cfg_dict["resolved"] = self.cfg.resolved()
        cfg_dict["_review_started_at"] = None
        cfg_dict["_review_finished_at"] = None
        cfg_dict["_execution_boundary_complete"] = None
        initial_interactive_config = None
        self.base_commit = gitutil.head_commit(self.cfg.cwd)
        workspace = self.workspace_mode(self.cfg)
        if self.cfg.evidence_archive is not None:
            self._collect_evidence(cfg_dict, register=True)
        elif self.cfg.evidence_db is not None:
            self.log("evidence ingestion invalid_configuration: configure an archive")
        if self.cfg.exploration_shadow is not None:
            from uuid import uuid4

            from .exploration import POLICY
            from .router import _digest

            policy = self.cfg.exploration_shadow.policy
            self._exploration_uid = cfg_dict.get("_evidence_collection", {}).get("uid") or uuid4().hex
            # Private run metadata is retained for replay and excluded from the execution protocol.
            cfg_dict["_exploration_shadow_run"] = {
                "execution_uid": self._exploration_uid,
                "policy_sha256": _digest([POLICY, asdict(policy)]),
                "allow_profiles": policy.allow_profiles,
            }
        if self.cfg.exploration_live is not None:
            from uuid import uuid4

            from .router import _digest

            live = self.cfg.exploration_live
            self._live_uid = cfg_dict.get("_evidence_collection", {}).get("uid") or uuid4().hex
            cfg_dict["exploration_live_policy"] = live.protocol()
            cfg_dict["_exploration_live"] = {"execution_uid": self._live_uid, "seed": live.review.policy.seed,
                                             "policy_sha256": _digest(live.protocol()),
                                             "seed_source": live.seed_source, "plan_sha256": live.plan_sha256}
            if live.interactive:
                cfg_dict["_exploration_live"]["interactive"] = True
                initial_interactive_config = cfg_dict.copy()
        self.run_id = self.store.create_run(
            goal, str(self.cfg.cwd), cfg_dict,
            topology=None if self.topology == "auto" else self.topology,
            topology_reason=None if self.topology == "auto" else "explicit",
            base_commit=self.base_commit, orch_commit=gitutil.orch_commit(),
            bench_id=self.cfg.bench_id, workspace=workspace, mode=self.cfg.mode,
            orch_version=__version__, prompts_hash=prompts_hash(),
            permission_profile=PERMISSION_PROFILES[self.cfg.permissions])
        lineup = ", ".join(f"{s.name} {s.label}" for s in self.slots)
        self.log(f"run #{self.run_id} ({self.topology}, {workspace}) started in "
                 f"{self.cfg.cwd}: {lineup}")
        try:
            if self.cfg.router != "off":
                self._pin_registry(workspace)
            if self._shadow and self._shadow.adaptive_policy is not None:
                self._prepare_adaptive_shadow(workspace)
                cfg_dict["adaptive_calibration"] = {
                    "policy": self._shadow.adaptive_policy, "projection": self._shadow.frozen.record,
                    "approved_worker_profiles": [asdict(profile) for profile in self._adaptive_profiles],
                    "scope": self._adaptive_context,
                }
                try:
                    self.store.update_run(self.run_id, config_json=json.dumps(cfg_dict, default=str))
                except sqlite3.Error as exc:
                    del cfg_dict["adaptive_calibration"]
                    self.log(f"adaptive snapshot write failed ({type(exc).__name__}); continuing")
            if self.cfg.router == "rules":
                from .live_routing import RoutingUnavailable

                decision, _ = self._rules_decision("worker", self.slots[0], None, pool=self.slots)
                if decision["recommendation"] is None:
                    raise RoutingUnavailable(self._record_rules_abstention("worker", None, decision))
                cli_versions = decision["context"]["cli_versions"]
            else:
                cli_versions = await self._cli_versions()
            if (self.cfg.router == "shadow" and "codex" in cli_versions
                    and self._shadow is not None and self._shadow.snapshot is not None):
                from .codex_capability import inspect

                self._shadow_codex = await asyncio.to_thread(inspect, self.cfg)
            if (self.cfg.router == "shadow" and not self.cfg.adaptive_shadow
                    and self.cfg.performance_shadow is not None and self._shadow is not None):
                self._prepare_performance_shadow(cfg_dict)
            self._shadow_cli_versions = cli_versions
            self.store.update_run(self.run_id, cli_versions=json.dumps(cli_versions))
            if workspace == "worktree":
                self._setup_workspace()
            self._set_phase("planning")
            if self.cfg.topology_advice is not None:
                self._observe_topology(cfg_dict, workspace, "pre_plan")
            plan = await (self._tag_solo() if self.topology == "solo" else self._plan())
            if self.cfg.topology_advice is not None:
                self._observe_topology(cfg_dict, workspace, "post_plan", plan)
            self._start_scheduler()
            if self.topology == "auto":
                self.topology, reason, plan = decide(self.goal, plan, self._predicted_minutes)
                self.store.update_run(self.run_id, topology=self.topology, topology_reason=reason)
                self.log(f"topology {reason}")
            if self.topology == "solo":
                self._solo_slot(plan[0])
            if self._live_selection is not None:
                from .exploration_live import workspace_snapshot

                self._live_workspace_initial = self._live_workspace_expected = workspace_snapshot(
                    self.cfg.cwd, self.base_commit)
            if self._live_selection is not None and self._live_selection.interactive:
                from .exploration_live import plan_binding, review_plan
                from .router import _digest

                try:
                    reviewed = await review_plan(self._live_selection, self.goal, plan, self.cfg.cwd, self.base_commit)
                    if reviewed.interactive:
                        self.log("live task review declined or expired; using Rules")
                    elif (self._live_workspace_initial is None or time.time() >= reviewed.expires_at
                          or reviewed.plan_sha256 != plan_binding(self.goal, plan, self.cfg.cwd, self.base_commit,
                                                                 workspace=self._live_workspace_initial)):
                        self.log("live task review no longer matches the accepted plan; using Rules")
                    else:
                        pending = cfg_dict["_exploration_live"]
                        binding = {**pending, "plan_sha256": reviewed.plan_sha256,
                                   "review_expires_at": reviewed.expires_at,
                                   "task_reviews": {key: _digest(dict(facts))
                                                    for key, facts in reviewed.review.task_safety.items()}}
                        self.store.commit_live_review(self.run_id, pending, binding)
                        self._live_selection = reviewed
                except sqlite3.Error as exc:
                    self.log(f"live task review persistence unavailable ({type(exc).__name__}); using Rules")
                except (OSError, ValueError, TypeError, ArithmeticError) as exc:
                    self.log(f"live task review unavailable ({type(exc).__name__}); using Rules")
                if self._live_selection.interactive:
                    self._live_selection = self._live_uid = self._live_workspace_expected = None
            for t in plan:
                tid = self.store.create_task(self.run_id, t.key, t.title, t.prompt,
                                             t.depends_on, t.agent, type=t.type,
                                             difficulty=t.difficulty, size=t.size,
                                             # NULL when the task carries no tag at all
                                             tags_source=t.tags_source
                                             if (t.type or t.difficulty or t.size) else None,
                                             files=json.dumps(t.files),
                                             interface=t.interface, depth=t.depth,
                                             merged_from=json.dumps(t.merged_from)
                                             if t.merged_from else None)
                self.tasks[t.key] = TaskState(planned=t, id=tid)
            if self._exploration_uid is not None:
                from .exploration_shadow import task_review

                try:
                    cfg_dict["_exploration_shadow_run"]["task_bindings"] = {
                        str(t.id): task_review(self.cfg.exploration_shadow, self.goal, t.planned,
                                               self.cfg.cwd, self.base_commit) for t in self.tasks.values()
                    }
                    self.store.update_run(self.run_id, config_json=json.dumps(cfg_dict, default=str))
                except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
                    self.log(f"exploration Shadow task binding unavailable ({type(exc).__name__}); continuing")
            self.log(f"plan ready: {len(plan)} task(s)")
            self._log_critical_path()
            self._set_phase("running")
            cfg_dict["_execution_boundary_complete"] = False
            try:
                await self._execute()
                cfg_dict["_execution_boundary_complete"] = True
            finally:
                if self.store.run(self.run_id)["execution_started_at"] is not None:
                    self.store.update_run(self.run_id, execution_finished_at=time.time())
            if self.cfg.checks:
                self._set_phase("checking")
                await self._final_checks()
            if (self.cfg.review and any(t.status == "done" for t in self.tasks.values())
                    and (self.cfg.router == "rules" or self._review_fits_budget())):
                cfg_dict["_review_started_at"] = time.time()
                self._set_phase("reviewing")
                try:
                    self.final_output = await self._review()
                finally:
                    cfg_dict["_review_finished_at"] = time.time()
            else:
                self.final_output = "\n\n".join(
                    f"## {t.key}: {t.planned.title} [{t.status}]\n{t.output or t.last_error or ''}"
                    for t in self.tasks.values()
                )
            if self.budget_stop:
                self.final_output = (self.final_output or "") + "\n\n## Budget\n" + self._budget_report()
            failed = sum(t.status != "done" for t in self.tasks.values())
            final = "done" if failed == 0 else ("failed" if failed == len(self.tasks) else "partial")
            if self.cfg.router == "rules" and (self.unknown_cost_attempts or self.spent > Decimal(str(self.cfg.max_cost))):
                self.log("rules budget outcome uncertain or above estimate; no further calls")
                final = "failed"
            self._set_phase(final)
        except asyncio.CancelledError:
            self._set_phase("cancelled")
            raise
        except UsageLimitError as exc:  # every later call would fail the same way
            self.log(f"run stopped: {exc}")
            self._set_phase("failed")
        except Exception as exc:  # noqa: BLE001 - record any crash on the run
            self.log(f"run failed: {exc}")
            self._set_phase("failed")
        finally:
            if self.cfg.router == "rules":
                self._release_route(self.special)
            if self.ws:
                try:
                    self.log(f"result on branch {self.ws.branch}:\n{self.ws.diff_stat() or '(no changes)'}")
                    self.ws.cleanup()
                except Exception as exc:
                    self.log(f"workspace cleanup failed: {exc}")
            self.finished = time.time()
            if initial_interactive_config is None:
                config_write = {"config_json": json.dumps(cfg_dict, default=str)}
            else:
                # The committed approval is Store-owned. Patch only fields this run changed.
                config_write = {"config_updates": {key: value for key, value in cfg_dict.items()
                                                    if initial_interactive_config.get(key) != value}}
            self.store.update_run(self.run_id, status=self.phase,
                                  final_output=self.final_output, finished_at=self.finished,
                                  budget_stop=self._budget_report() if self.budget_stop else None, **config_write)
            try:
                finish_run_metrics(self.store, self.run_id, len(self.slots),
                                   self.pred_critical_path_ms)
            except Exception as exc:  # noqa: BLE001 - metrics must never fail a run
                self.log(f"could not compute run metrics: {exc}")
            if self.cfg.evidence_archive is not None and "_evidence_collection" in cfg_dict:
                self._collect_evidence(cfg_dict)
        return self.run_id

    def _collect_evidence(self, config, *, register=False):
        try:
            from .evidence_archive import Archive
            from .evidence_collection import capture, marker

            if register:
                checkout = repo_root(self.cfg.cwd) or self.cfg.cwd.resolve()
                if self.cfg.evidence_archive.resolve().is_relative_to(checkout.resolve()):
                    raise ValueError("evidence archive must be outside the checkout")
            with Archive(self.cfg.evidence_archive) as archive:
                if register:
                    config["_evidence_collection"] = marker(archive)
                else:
                    status, identity = capture(self.store, self.run_id, archive)
                    self.log(f"evidence export {status}: {identity}")
                    if self.cfg.evidence_db is not None and status in ("published", "duplicate"):
                        self._ingest_evidence(archive, identity)
        except Exception as exc:  # noqa: BLE001 - evidence never changes the execution verdict
            self.log(f"evidence export failed ({type(exc).__name__}); check archive and reconcile")

    def _ingest_evidence(self, archive, identity):
        from .evidence_ingestion import ingest

        try:
            checkout = repo_root(self.cfg.cwd) or self.cfg.cwd.resolve()
            if self.cfg.evidence_db.resolve().is_relative_to(checkout.resolve()):
                self.log(f"evidence ingestion invalid_destination: {identity} (database is inside checkout)")
                return
            result = ingest(archive, identity, self.cfg.evidence_db)
            reason = f" ({result['reason']})" if result.get("reason") else ""
            self.log(f"evidence ingestion {result['status']}: {identity}{reason}")
        except Exception as exc:  # noqa: BLE001 - terminal execution and archive publication already succeeded
            self.log(f"evidence ingestion deferred: {identity} ({type(exc).__name__}); reconcile archive")

    def _observe_topology(self, config, workspace, stage, plan=None):
        from .router import _digest
        from .topology_advisor import shadow_advice

        try:
            advice = shadow_advice(self.cfg, workspace, stage, plan)
            config.setdefault("topology_advice", {})[stage] = {"advice": advice, "sha256": _digest(advice)}
        except Exception as exc:  # noqa: BLE001 - observational failure cannot affect execution
            self.log(f"topology observation failed ({type(exc).__name__}); continuing")

    def _set_phase(self, phase: str) -> None:
        self.phase = phase
        if self.run_id is not None:
            self.store.update_run(self.run_id, status=phase)
        self.log(f"phase: {phase}")

    def _pin_registry(self, workspace: str) -> None:
        from . import registry
        from .live_routing import SANDBOX_TEMP_ROOTS
        from .router import ShadowRouter

        try:
            roots = (self.cfg.cwd.resolve(), *SANDBOX_TEMP_ROOTS)
            if self.cfg.registry_path is None and workspace == "worktree" and (root := repo_root(self.cfg.cwd)):
                roots += (root.resolve() / ".orch" / "worktrees",)
            snapshot, _, _ = registry.selection(self.cfg.registry_path, write_roots=roots)
            self.store.pin_registry(self.run_id, snapshot)
        except (ValueError, OSError, sqlite3.Error) as exc:
            if self.cfg.router != "rules":
                self.log(f"shadow registry unavailable ({type(exc).__name__}); continuing")
            snapshot = None
        try:
            self._shadow = ShadowRouter(snapshot, self.cfg)
        except (TypeError, ValueError) as exc:
            if self.cfg.router == "rules":
                raise
            self.log(f"shadow policy unavailable ({type(exc).__name__}); continuing")

    def _prepare_performance_shadow(self, config):
        from uuid import uuid4

        from .performance_shadow import PerformanceShadow

        try:
            uid = self._exploration_uid or config.get("_evidence_collection", {}).get("uid") or uuid4().hex
            observer = PerformanceShadow(self.cfg.performance_shadow, uid)
            observer.bind(self.cfg, self._shadow_codex)
            self._shadow.performance = observer
            self.log(f"performance Shadow {observer.status}")
        except Exception as exc:  # noqa: BLE001
            # The optional observer cannot stop a run.
            self.log(f"performance Shadow unavailable ({type(exc).__name__}); continuing")

    def _prepare_adaptive_shadow(self, workspace: str) -> None:
        from .adaptive import run_policy
        from .live_routing import RoutingUnavailable, invocation

        self._adaptive_profiles = tuple(dict.fromkeys(slot.profile for slot in self.slots))
        self._adaptive_context = {
            "invocation_kind": None, "orch_version": __version__, "execution_protocol": prompts_hash(),
            "stall_timeout_seconds": self.cfg.stall_timeout, "mode": self.cfg.mode,
            "router": "rules", "run_policy": run_policy(self.cfg, len(self.slots)),
        }
        if (not self._shadow.snapshot or self.topology != "fanout" or workspace != "shared"
                or self.cfg.max_cost is None or self.cfg.permissions != "edit"):
            self._adaptive_context["scope_reason"] = "rules_comparison_scope_unsupported"
            return
        try:
            self._adaptive_invocation = invocation(self.cfg)
        except RoutingUnavailable as exc:
            self._adaptive_context["scope_reason"] = str(exc)
            return
        self._adaptive_context["invocation_kind"] = "rules_verified_claude"

    # planner
    async def _plan(self) -> list[PlannedTask]:
        prompt = planner_prompt(self.goal, self.cfg.max_tasks, self.cfg.agents, self.cfg.backends)
        last_error = ""
        for attempt in range(1, 3):
            res = await self._attempt("planner", self.special, prompt + last_error, None)
            if res.ok:
                try:
                    return parse_plan(res.text, self.cfg.max_tasks)
                except ValueError as exc:
                    self.log(f"planner reply unusable ({exc}), attempt {attempt}")
                    last_error = (f"\n\nYour previous reply was rejected: {exc}. "
                                  "Reply with the JSON object only.")
            else:
                self.log(f"planner failed: {res.error}")
        self.log("falling back to a single task with the whole goal")
        return [PlannedTask(key="t1", title="Whole goal", prompt=self.goal)]

    async def _cli_versions(self) -> dict[str, str | None]:
        """`<cli> --version` for every backend this run may call; None when it fails."""
        out: dict[str, str | None] = {}
        profiles = [*self.cfg.profiles, self.cfg.planner, self.cfg.reviewer]
        for backend in sorted({p.backend for p in profiles if p}):
            binary = self.cfg.claude_bin if backend == "claude" else self.cfg.codex_bin
            out[backend] = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    binary, "--version", stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
            except OSError:
                continue
            try:
                text, _ = await asyncio.wait_for(proc.communicate(), 10)
            except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
                proc.kill()
                await proc.wait()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                continue
            match = re.search(r"\d+(?:\.\d+)+", text.decode(errors="replace"))
            if proc.returncode == 0 and match:
                out[backend] = match.group(0)
        return out

    # predictions and scheduling
    @property
    def live(self) -> bool:
        """The scheduler dispatches only fanout runs; solo has one task."""
        return self.sched is not None and self.cfg.scheduler == "live" and self.topology == "fanout"

    def _start_scheduler(self) -> None:
        try:
            bundle, warning = predictions.load(self.cfg.predictions)
            if warning:
                self.log(warning)
            self.store.update_run(self.run_id, predictions=json.dumps(
                bundle.describe() if bundle else {"source": "hardcoded"}))
            self.sched = Scheduler(Predictor(self.store, exclude_run=self.run_id, bundle=bundle,
                                             k=self.cfg.prior_k, exclude_bench=self.cfg.bench_id,
                                             permission_profile=PERMISSION_PROFILES[
                                                 self.cfg.permissions]),
                                   self.cfg.params, [s.profile for s in self.slots])
        except Exception as exc:  # noqa: BLE001 - predictions must never fail a run
            self.sched = None
            self.log(f"predictions unavailable: {exc}")

    def _log_critical_path(self) -> None:
        if not self.sched:
            return
        cp, chain = self.sched.critical_path(self._task_views(), time.time())
        self.pred_critical_path_ms = int(cp)
        self.log(f"predicted critical path {cp / 60000:.1f} min through {' → '.join(chain)}")

    def _predicted_minutes(self, t: PlannedTask) -> float:
        view = TaskView(t.key, t.depends_on, t.type, t.difficulty, "pending")
        return self.sched.best_ms(view) / 60000 if self.sched else prior_minutes(t)

    def _solo_slot(self, task: PlannedTask) -> None:
        """One agent: the first -a profile, or without -a the mode's pick of the lineup."""
        profile = self.slots[0].profile
        if not self.cfg.profiles_explicit and self.sched and len(set(self.cfg.profiles)) > 1:
            view = TaskView(task.key, [], task.type, task.difficulty, "pending")
            profile = self.sched.pick_solo(view, self.cfg.profiles)
            self.log(f"{self.cfg.mode} mode picked {profile.label()} for the solo run")
            self.store.update_run(self.run_id, solo_pick=json.dumps(
                {"mode": self.cfg.mode, "chosen": profile.spec, "type": task.type,
                 "difficulty": task.difficulty,
                 "candidates": self.sched.candidates_json(view, self.cfg.profiles)}))
        self.slots = [SlotState("agent-1", profile)]
        if self.sched:
            self.sched.profiles = [profile]

    def _reviewer_profile(self) -> AgentProfile:
        """--planner (or an explicit reviewer) wins; otherwise the mode's tier among the
        lineup and the planner, judged from each profile's history."""
        tier = self.cfg.params["reviewer"]
        if self.cfg.reviewer or tier == "planner" or not self.sched:
            return self.cfg.reviewer or self.cfg.planner
        pool = list(dict.fromkeys([self.cfg.planner, *self.cfg.profiles]))
        known = [(p, *self.sched.pred.profile_summary(p)) for p in pool]
        if tier == "cheapest":
            costed = [k for k in known if k[1] is not None]
            return min(costed, key=lambda k: k[1])[0] if costed else self.cfg.planner
        rated = [k for k in known if k[2] is not None]
        return max(rated, key=lambda k: k[2])[0] if rated else self.cfg.planner

    def _task_views(self) -> dict[str, TaskView]:
        slots = {s.name: s for s in self.slots}
        return {k: TaskView(k, t.planned.depends_on, t.planned.type, t.planned.difficulty,
                            t.status, t.planned.agent,
                            slots[t.agent].profile if t.status == "running" and t.agent in slots
                            else None, t.attempt_started)
                for k, t in self.tasks.items()}

    def _slot_views(self) -> list[SlotView]:
        # a slot reserved in this dispatch pass has not started yet: it starts now
        now = time.time()
        return [SlotView(s.name, s.profile, s.status == "idle",
                         ((s.started or now) + s.pred_ms / 1000)
                         if s.status != "idle" and s.pred_ms else None)
                for s in self.slots]

    # budget (--max-cost)
    def _attempt_cost(self, profile: AgentProfile, task: TaskState | None) -> tuple[float, str]:
        """Conservative USD for one attempt (see Predictor.budget_cost), and its basis."""
        kind, difficulty = (task.planned.type, task.planned.difficulty) if task else (None, None)
        if self.sched:
            return self.sched.pred.budget_cost(profile, kind, difficulty)
        return fallback_attempt_cost(profile.effort), "fallback"

    def _committed(self) -> float:
        """Spent so far plus what the running attempts are expected to cost."""
        return float(self.spent) + sum(s.reserved for s in [*self.slots, self.special]
                                if s.status == "busy")

    def _budget_gate(self, task: TaskState, slot: SlotState | None) -> SlotState | None:
        """The slot if its attempt fits the budget, else a cheaper idle slot that fits,
        else None: wait while running attempts hold part of the budget (they may cost less
        than expected), otherwise stop dispatch for the rest of the run."""
        if slot is None or self.cfg.max_cost is None:
            return slot
        budget, committed = self.cfg.max_cost, self._committed()
        cost, basis = self._attempt_cost(slot.profile, task)
        if committed + cost > budget:
            others = sorted(((self._attempt_cost(s.profile, task)[0], s.name, s)
                             for s in self.slots if s.status == "idle" and s is not slot
                             and s.name not in task.tried_agents), key=lambda x: x[:2])
            fit = next(((c, s) for c, _, s in others if committed + c <= budget), None)
            if fit is None and committed > self.spent:
                if task.key not in self._budget_waits:
                    self._budget_waits.add(task.key)
                    self.log(f"budget: {task.key} waits for running attempts to finish "
                             f"(~${cost:.2f} needed, ${budget - committed:.2f} uncommitted)")
                return None
            if fit is None:
                self.budget_stop = (f"{task.key} on {slot.name} would cost about ${cost:.2f} "
                                    f"({basis}) with ${committed:.2f} spent or committed of "
                                    f"${budget:.2f}")
                self.log(f"budget: stopping dispatch: {self.budget_stop}")
                return None
            self.log(f"budget: {task.key} goes to {fit[1].name} (~${fit[0]:.2f}) instead of "
                     f"{slot.name} (~${cost:.2f})")
            cost, slot = fit
        slot.reserved = cost
        return slot

    def _review_fits_budget(self) -> bool:
        if self.cfg.max_cost is None:
            return True
        cost, basis = self._attempt_cost(self._reviewer_profile(), None)
        if self._committed() + cost <= self.cfg.max_cost:
            self.special.reserved = cost
            return True
        reason = (f"the review would cost about ${cost:.2f} ({basis}) with "
                  f"${self._committed():.2f} spent of ${self.cfg.max_cost:.2f}")
        self.budget_stop = self.budget_stop or reason
        self.review_skipped_for_budget = True
        self.log(f"budget: skipping the review: {reason}")
        return False

    def _budget_report(self) -> str:
        skipped = [k for k, t in self.tasks.items() if t.status == "skipped_budget"]
        basis = "Accounted API-equivalent estimate" if self._rules_codex else "Spent"
        lines = [f"Budget ${self.cfg.max_cost:.2f} stopped the run: {self.budget_stop}.",
                 f"{basis} ${self.spent:.2f}"
                 + (f" ({self.unknown_cost_attempts} attempt(s) of unknown cost counted at "
                    "their predicted cost)" if self.unknown_cost_attempts else "") + ".",
                 "Not run (budget): " + (", ".join(skipped) or "none") + "."]
        if self.review_skipped_for_budget:
            lines.append("The final review was skipped.")
        return "\n".join(lines)

    def _pick_slot(self, task: TaskState, slots: list[SlotState] | None = None) -> SlotState | None:
        """Live: the scheduler's choice (None = wait). Otherwise first fit, with the
        scheduler's choice recorded next to it (shadow). Either way the attempt must fit
        --max-cost."""
        def first_fit():
            slot = self._free_slot(task, slots)
            return self._budget_gate(task, slot) if slots is None else slot

        if not self.sched:
            return first_fit()
        try:
            now = time.time()
            views = self._task_views()
            slot_views = self._slot_views()
            if slots is not None:
                names = {s.name for s in slots}
                slot_views = [view for view in slot_views if view.name in names]
            choice = self.sched.choose(views[task.key], slot_views, task.tried_agents,
                                       views, now, spent=self._committed(),
                                       max_cost=self.cfg.max_cost if slots is None else None)
        except Exception as exc:  # noqa: BLE001 - fall back to first fit
            self.log(f"scheduler failed for {task.key}: {exc}; first fit")
            return first_fit()
        by_name = {s.name: s for s in self.slots}
        if self.live:
            if choice.slot is None:
                if choice.reason.startswith("hold back") and task.key not in self._held:
                    self._held.add(task.key)
                    self.log(f"{task.key}: {choice.reason}")
                return None
            slot = by_name[choice.slot]
            if choice.reason.startswith("budget") and task.key not in self._downgraded:
                self._downgraded.add(task.key)
                self.log(f"{task.key}: {choice.reason}")
        else:
            slot = self._free_slot(task, slots)
        if slots is None:
            slot = self._budget_gate(task, slot)
        if slot is None:
            return None
        # pred_* stay the predictor's own numbers (history compares them with actuals);
        # the run's speed correction is recorded beside them and used for busy_until
        p = self.sched.pred.predict(slot.profile, task.planned.type, task.planned.difficulty)
        speed = self.sched.speed(slot.profile)
        task.sched = {
            "pred_ms": int(p.ms), "pred_tokens": int(p.tokens) if p.tokens is not None else None,
            "pred_cost": p.cost, "pred_quality": p.quality, "pred_source": p.source,
            "pred_success": p.success, "pred_quality_se": p.quality_se,
            "pred_n": p.n, "pred_w": p.w,
            "rank_ms": choice.rank_ms,
            "slack_ms": choice.slack_ms,
            "sched_json": json.dumps({"mode": "live" if self.live else "shadow",
                                      "dispatched": slot.name, "speed": round(speed, 3),
                                      **choice.sched_json()})}
        slot.pred_ms = p.ms * speed
        self.sched.dispatched(slot.profile)
        return slot

    @staticmethod
    def workspace_mode(cfg: Config) -> str:
        """`worktree` or `shared`, from cfg.workspace and whether cwd is in a git repo
        with at least one commit."""
        in_git = gitutil.head_commit(cfg.cwd) is not None and repo_root(cfg.cwd) is not None
        if cfg.workspace == "worktree" and not in_git:
            raise ValueError(f"--workspace worktree needs a git repository with a commit; "
                             f"{cfg.cwd} is not one")
        return "worktree" if cfg.workspace != "shared" and in_git else "shared"

    def _setup_workspace(self) -> None:
        self.ws = Workspace(self.cfg.cwd, self.run_id, self.base_commit, self.cfg.keep_worktrees)
        self.ws.setup()
        self.store.update_run(self.run_id, result_branch=self.ws.branch)
        if gitutil.git(self.cfg.cwd, "status", "--porcelain", "--untracked-files=no").strip():
            self.log("warning: uncommitted changes in the working directory are not visible to "
                     f"agents; they start from {self.base_commit[:8]}")

    async def _tag_solo(self) -> list[PlannedTask]:
        """Solo: no split, one cheap call so the task gets a type, difficulty and size."""
        res = await self._attempt("planner", self.special, tagger_prompt(self.goal), None)
        kind, difficulty, size = parse_tags(res.text) if res.ok else (None, None, None)
        if not res.ok:
            self.log(f"tagger failed: {res.error}")
        self.log(f"solo task tagged {kind or '?'} / {difficulty or '?'} / {size or '?'}")
        return [PlannedTask(key="t1", title="Whole goal", prompt=self.goal, type=kind,
                            difficulty=difficulty, size=size, tags_source="tagger")]

    # reviewer
    async def _review(self) -> str:
        if self.ws:  # the reviewer reads the code itself; it gets the claims and pointers
            results = [(t.planned, t.status,
                        handoff_text(t.result, t.output, t.files_changed) if t.status == "done"
                        else t.last_error or "") for t in self.tasks.values()]
        else:
            results = [(t.planned, t.status, t.output or t.last_error or "")
                       for t in self.tasks.values()]
        diff = None
        hardened = self.cfg.codex_execution == "hardened"
        if self.topology == "solo" and self.base_commit and not self.ws and not hardened:
            try:
                diff = gitutil.diff_text(self.cfg.cwd, self.base_commit)
            except RuntimeError as exc:
                self.log(f"could not diff for the reviewer: {exc}")
        checks = "\n".join(
            f"- `{c.command}`: {'passed' if c.passed else f'FAILED (exit {c.exit_code})'}"
            + ("" if c.passed else f"\n  {c.output_tail[-500:].strip()}")
            for c in self.final_checks) or None
        self.special.name = "reviewer"
        reviewer = self._reviewer_profile()
        if reviewer != self.special.profile:
            self.special.profile, self.special.model_resolved = reviewer, None
            self.log(f"reviewer: {reviewer.label()} ({self.cfg.mode} mode)")
        worktree, cwd = None, None
        if self.ws:
            worktree = {"branch": self.ws.branch, "base": self.base_commit,
                        "stat": self.ws.diff_stat()}
            self.ws.install_skills(self.ws.integration)
            cwd = self.ws.cwd_in(self.ws.integration)
        prompt = reviewer_prompt(self.goal, results, diff, checks, worktree)
        if hardened and self.base_commit:
            prompt += f"\nInspect the candidate diff against commit {self.base_commit} inside your read-only workspace."
        res = await self._attempt("reviewer", self.special, prompt,
                                  None, cwd=cwd, read_only=bool(self.ws))
        if res.ok:
            answer, scores, rework = split_review(res.text)
            for key, score in scores.items():
                task = self.tasks.get(key)
                if task and task.ok_attempt_id:
                    self.store.set_reviewer_score(task.ok_attempt_id, score,
                                                  self.special.attempt_id)
            for key in rework:
                task = self.tasks.get(key)
                if task and task.ok_attempt_id:
                    self.store.set_rework(task.ok_attempt_id, "reviewer")
            if scores:
                self.log("reviewer scores: " + ", ".join(f"{k} {v:.2f}" for k, v in scores.items()))
            if rework:
                self.log("reviewer flagged for rework: " + ", ".join(sorted(rework)))
            return answer
        self.log(f"reviewer failed: {res.error}")
        if self.cfg.router == "rules":
            from .live_routing import RoutingUnavailable

            raise RoutingUnavailable("required_review_failed")
        return "\n\n".join(f"## {t.key}: {t.title} [{s}]\n{o}" for t, s, o in results)

    # checks
    async def _final_checks(self) -> None:
        """Run-level checks on the final tree, before the reviewer; the authoritative ones."""
        cwd = self.ws.cwd_in(self.ws.integration) if self.ws else self.cfg.cwd
        for cmd in self.cfg.checks:
            r = await run_check(cmd, cwd, self.cfg.task_timeout)
            self.store.add_check(self.run_id, None, r)
            self.final_checks.append(r)
            self.log(f"final check `{cmd}`: {'passed' if r.passed else 'FAILED'}")

    async def _attempt_checks(self, task: TaskState, slot: SlotState,
                              cwd: Path, attempt_id: int) -> CheckResult | None:
        """Checks after a successful attempt. In a shared directory another agent may be
        mid-edit, so the number of other running attempts is stored too; in a worktree
        nobody else can touch the files. With --require-checks, returns the first failed
        check that can only be this attempt's (worktree, or nobody else running)."""
        failed = None
        slot.status, slot.task_key, slot.started = "busy", f"{task.key} checks", time.time()
        try:
            for cmd in self.cfg.checks:
                concurrent = (0 if self.ws else
                              sum(s.status == "busy" for s in self.slots if s is not slot))
                r = await run_check(cmd, cwd, self.cfg.task_timeout)
                self.store.add_check(self.run_id, attempt_id, r, concurrent)
                if r.passed:
                    continue
                if self.cfg.checks_required() and concurrent == 0 and failed is None:
                    failed = r
                else:
                    self.log(f"{task.key}: check `{cmd}` failed (recorded only"
                             f"{f', {concurrent} other agent(s) running' if concurrent else ''})")
        finally:
            slot.task_key = task.key  # _work owns the slot through finalization
        return failed

    def _check_failed(self, task: TaskState, attempt_id: int, res: AgentResult,
                      check: CheckResult) -> AgentResult:
        """--require-checks: the attempt fails and the retry gets the check output."""
        task.ok_attempt_id = None
        self.store.update_attempt(attempt_id, status="check_failed", retry_reason="check_failed")
        error = (f"check `{check.command}` failed (exit {check.exit_code}):\n"
                 f"{check.output_tail[-1500:].strip()}")
        self.log(f"{task.key}: check `{check.command}` failed; the attempt counts as failed")
        return replace(res, status="check_failed", error=error)

    # scheduling
    async def _execute(self) -> None:
        running: dict[asyncio.Task, tuple[TaskState, SlotState]] = {}
        interrupted = None
        try:
            while True:
                self._skip_blocked()
                ready = self._ready()
                if ready and self.store.run(self.run_id)["execution_started_at"] is None:
                    self.store.update_run(self.run_id, execution_started_at=time.time())
                for task in ready:
                    if task.ready_at is None:
                        task.ready_at = time.time()
                if self.live:  # highest rank (most work behind it) first
                    ranks = self.sched.ranks(self._task_views(), time.time())
                    ready.sort(key=lambda t: -ranks.get(t.key, 0.0))
                for task in ready:
                    if self.budget_stop:
                        break
                    if self._overlaps_running(task):
                        continue
                    slot = (self._pick_rules_slot(task) if self.cfg.router == "rules"
                            else self._pick_slot(task))
                    if slot is None:
                        continue
                    slot.status = "busy"  # reserve now; the coroutine starts later
                    task.status = "running"
                    running[asyncio.create_task(self._work(task, slot))] = (task, slot)
                    if slot.live_claim_id is not None and slot.route["exploration_live"]["randomisation"]["draw"]:
                        # Let the Worker reach its synchronous authorisation gate before
                        # another claim can change the counterfactual reservation state.
                        await asyncio.sleep(0)
                if not running:
                    break
                # a held-back task is reconsidered when something finishes
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for fut in done:
                    task, slot = running.pop(fut)
                    res = fut.result()
                    self._settle(task, slot, res)
        except asyncio.CancelledError:
            interrupted = "cancelled"
            raise
        except Exception:
            interrupted = "failed"
            raise
        finally:
            for fut in running:
                fut.cancel()
            try:
                if running:
                    await asyncio.gather(*running, return_exceptions=True)
            finally:
                if self.cfg.router == "rules":
                    for slot in self.slots:
                        self._release_route(slot)
            if interrupted:
                for task in self.tasks.values():
                    if task.status in ("running", "pending"):
                        self._finish_task(task, interrupted, error="execution interrupted")
        for t in self.tasks.values():
            if t.status == "pending" and self.budget_stop:
                self._finish_task(t, "skipped_budget", error=f"budget: {self.budget_stop}")
            elif t.status == "pending":
                self._finish_task(t, "skipped", error="never became ready")

    def _ready(self) -> list[TaskState]:
        done = {k for k, t in self.tasks.items() if t.status == "done"}
        return [t for t in self.tasks.values()
                if t.status == "pending" and set(t.planned.depends_on) <= done]

    def _skip_blocked(self) -> None:
        changed = True
        while changed:
            changed = False
            for t in self.tasks.values():
                if t.status != "pending":
                    continue
                bad = [d for d in t.planned.depends_on
                       if self.tasks[d].status in ("failed", "skipped")]
                if bad:
                    self._finish_task(t, "skipped", error=f"dependency {bad[0]} did not finish")
                    self.log(f"{t.key} skipped: dependency {bad[0]} did not finish")
                    changed = True

    def _overlaps_running(self, task: TaskState) -> bool:
        """Tasks that own the same (non-ignored) file never run at the same time."""
        return any(shared_files(task.planned.files, t.planned.files)
                   for t in self.tasks.values() if t.status == "running" and t is not task)

    def _free_slot(self, task: TaskState, slots: list[SlotState] | None = None) -> SlotState | None:
        """An idle slot this task has not failed on yet. While such a slot exists
        but is busy, wait for it; reuse a tried slot only once all were tried."""
        slots = self.slots if slots is None else slots
        idle = [s for s in slots if s.status == "idle"]
        fresh = [s for s in idle if s.name not in task.tried_agents]
        if fresh:
            preferred = [s for s in fresh if s.backend == task.planned.agent]
            return (preferred or fresh)[0]
        untried_busy = any(s.name not in task.tried_agents for s in slots)
        return None if untried_busy or not idle else idle[0]

    async def _work(self, task: TaskState, slot: SlotState) -> AgentResult:
        task.live_reviewed_start = False
        if self._live_uid is not None:
            for other in self.tasks.values():
                if other.status == "running":
                    other.live_reviewed_start = False
        task.attempts += 1
        task.status, task.agent, task.backend = "running", slot.name, slot.backend
        task.tried_agents.add(slot.name)
        task.attempt_started = time.time()
        slot.attempt_id = None
        if task.started is None:
            task.started = time.time()
        if (task.attempts > 1 and self.cfg.reset_on_retry and self.topology == "solo"
                and self.base_commit and not self.ws):
            gitutil.reset_hard(self.cfg.cwd, self.base_commit)
            self.log(f"{task.key}: working tree reset to {self.base_commit[:8]} for the retry")
        self.store.update_task(task.id, status="running", attempts=task.attempts,
                               started_at=task.started)
        deps = {d: handoff_text(self.tasks[d].result, self.tasks[d].output,
                                self.tasks[d].files_changed)
                for d in task.planned.depends_on}
        prompt = worker_prompt(self.goal, task.planned, slot.name, deps, task.last_error,
                               # both CLIs' edit sandboxes run commands without network
                               sandboxed=self.cfg.permissions == "edit",
                               base=self.base_commit if self.ws else None)
        verb = "assigned" if task.attempts == 1 else f"reassigned (attempt {task.attempts})"
        self.log(f"{task.key} {verb} to {slot.name} [{slot.label}]: {task.planned.title}")
        # a clean worktree for every attempt, from the integration branch
        wt = self.ws.new_attempt(task.key, task.attempts) if self.ws else None
        cwd = self.ws.cwd_in(wt) if wt else self.cfg.cwd
        attempt_id = None
        try:
            attempt_id = self._start_attempt("worker", slot, task, wt)
            res = await self._attempt("worker", slot, prompt, task, cwd=cwd, worktree=wt,
                                      attempt_id=attempt_id)
            if res.ok:
                _, result = split_result(res.text)
                task.result = result
                if result:
                    self.store.set_attempt_handoff(attempt_id, result)
            if res.ok and self.cfg.checks and self.cfg.checks_per_attempt():
                failed = await self._attempt_checks(task, slot, cwd, attempt_id)
                if failed is not None:
                    res = self._check_failed(task, attempt_id, res, failed)
            if res.ok and wt:
                res = self._merge(task, attempt_id, wt, res)
        except asyncio.CancelledError:
            if attempt_id is not None:
                self.store.update_attempt(attempt_id, status="cancelled", retry_reason="cancelled")
            raise
        except Exception as exc:
            if attempt_id is not None:
                self.store.update_attempt(attempt_id, status="failed", retry_reason="failed",
                                          error=str(exc))
            raise
        finally:
            try:
                if wt:
                    if attempt_id is not None:
                        self._record_size(attempt_id, wt)
                    self.ws.release(wt)
            finally:
                if slot.attempt_id == attempt_id:
                    slot.status, slot.task_key, slot.started, slot.live_tokens = "idle", None, None, 0
                    slot.pred_ms = None
                    if self.cfg.router == "rules":
                        self._release_route(slot)
                if attempt_id is not None:
                    ended = time.time()
                    self.store.update_attempt(attempt_id, execution_finished_at=ended,
                                              execution_span_ms=max(0, round(
                                                  (ended - task.attempt_started) * 1000)))
        return res

    def _record_size(self, attempt_id: int, wt: Path) -> None:
        """The attempt's actual size, from its worktree: only worktree mode has a diff
        that belongs to one attempt."""
        try:
            added, removed, files = self.ws.attempt_size(wt)
        except RuntimeError as e:  # e.g. the agent broke its worktree
            self.log(f"attempt #{attempt_id}: no diff size ({e})")
            return
        self.store.update_attempt(attempt_id, lines_added=added, lines_removed=removed,
                                  files_changed_n=files)

    def _merge(self, task: TaskState, attempt_id: int, wt: Path, res: AgentResult) -> AgentResult:
        """Commit the attempt and merge it into the integration branch. Only a merged
        attempt is accepted; a conflict becomes a failed try with the paths in its error."""
        title = task.planned.title
        files = self.ws.commit(wt, f"orch: {task.key} attempt {task.attempts}: {title}")
        if not files and self.cfg.permissions == "edit" and task.planned.type != "research":
            # reported ok but edited nothing (bench #2: Codex "blocked" from reading files);
            # research tasks answer in the reply and are meant to change nothing
            task.ok_attempt_id = None
            self.store.update_attempt(attempt_id, status="no_changes", retry_reason="no_changes",
                                      files_changed="[]", merge_status="skipped")
            error = ("you reported success but changed no files; this task needs file edits. "
                     "Read the files you need and make the change.")
            self.log(f"{task.key}: attempt changed no files; it counts as failed")
            return replace(res, status="no_changes", error=error)
        merged = self.ws.merge(task.key, f"orch: merge {task.key}: {title}")
        self.store.update_attempt(attempt_id, files_changed=json.dumps(files),
                                  merge_status=merged.status)
        if merged.status != "conflict":
            task.files_changed = files
            return res
        task.ok_attempt_id = None
        self.store.update_attempt(attempt_id, retry_reason="merge_conflict")
        error = (f"merge conflict in {', '.join(merged.conflicts)}: other tasks changed these "
                 "files after your attempt started. Your retry starts from their changes.")
        self.log(f"{task.key}: {error}")
        return replace(res, status="merge_conflict", error=error)

    def _settle(self, task: TaskState, slot: SlotState, res: AgentResult) -> None:
        task.tokens += res.total_tokens
        if res.ok:
            slot.completed += 1
            if self.sched and res.wall_ms:
                self.sched.observe(slot.profile, task.planned.type, task.planned.difficulty,
                                   res.wall_ms)
            task.output = res.text
            self.store.update_task(task.id, accepted_attempt_id=task.ok_attempt_id)
            self._finish_task(task, "done")
            if self._live_workspace_expected is not None:
                self._record_reviewed_workspace_changes(task)
            self.log(f"{task.key} done by {slot.name} in {res.wall_ms / 1000:.1f}s, "
                     f"{res.total_tokens:,} tokens")
            return
        slot.failed += 1
        task.last_error = res.error or res.status
        task.ready_at = time.time()  # a retry could start now
        if task.attempts < self.cfg.attempts_limit():
            task.status = "pending"
            self.store.update_task(task.id, status="pending")
            self.log(f"{task.key} {res.status} on {slot.name}: {task.last_error}; will retry")
        else:
            self._finish_task(task, "failed", error=task.last_error)
            self.log(f"{task.key} failed after {task.attempts} attempt(s): {task.last_error}")

    def _finish_task(self, task: TaskState, status: str, error: str | None = None) -> None:
        task.status = status
        task.finished = time.time()
        if error:
            task.last_error = error
        self.store.update_task(task.id, status=status, output=task.output or error,
                               finished_at=task.finished,
                               execution_span_ms=max(0, round((task.finished - task.started) * 1000))
                               if task.started is not None else None)

    def _start_attempt(self, role: str, slot: SlotState, task: TaskState | None,
                       worktree: Path | None = None, read_only: bool = False) -> int:
        """Create the durable ID before a worker can yield or its slot can be reused."""
        profile = slot.profile
        extra = {"attempt_no": task.attempts, "ready_at": task.ready_at,
                 "execution_started_at": task.attempt_started} if task else {}
        if task and task.sched:
            extra.update(task.sched)
            task.sched = None
        if worktree:
            extra["worktree"] = str(worktree)
        args = (self.run_id, task.id if task else None, role, slot.name, profile.backend,
                profile.model, profile.effort, slot.label)
        observation = (self._exploration_options(role, task, profile)
                       if self._exploration_uid is not None and role == "worker" else {})
        if self.cfg.router == "rules":
            from .router import encode

            assert slot.route is not None
            if slot.live_claim_id is not None:
                attempt_id = self.store.start_attempt(*args, decision_id=slot.live_claim_id, **extra)
            else:
                attempt_id = self._write_observed_route(self.store.start_attempt, args, encode(slot.route),
                                                        observation, **extra)
            slot.attempt_id = attempt_id
            return attempt_id
        if self._shadow is not None:
            try:
                decision = self._shadow_decision(role, slot, task, read_only)
            except Exception as exc:
                self.log(f"shadow observation unavailable ({type(exc).__name__}); continuing")
                decision = None
            if decision is not None:
                try:
                    attempt_id = self._write_observed_route(self.store.start_attempt, args, decision,
                                                            observation, **extra)
                except sqlite3.Error as exc:
                    if self._shadow.performance is not None:
                        from .router import encode

                        baseline = json.loads(decision)
                        if baseline.pop("performance_shadow", None) is not None:
                            baseline.pop("performance_shadow_sha256", None)
                            try:
                                attempt_id = self._write_observed_route(self.store.start_attempt, args, encode(baseline),
                                                                        observation, **extra)
                            except sqlite3.Error:
                                pass
                            else:
                                self.log("performance Shadow write failed; recorded baseline decision")
                                slot.attempt_id = attempt_id
                                return attempt_id
                    self.log(f"shadow decision write failed ({type(exc).__name__}); recording attempt alone")
                else:
                    slot.attempt_id = attempt_id
                    return attempt_id
        attempt_id = self.store.start_attempt(*args, **extra)
        slot.attempt_id = attempt_id
        return attempt_id

    def _exploration_options(self, role, task, profile=None):
        if self._exploration_uid is None or role != "worker" or task is None:
            return {}
        from .exploration_shadow import observe

        def observer(baseline, identity, attempt_id):
            try:
                return observe(baseline, identity, attempt_id, selection=self.cfg.exploration_shadow,
                               uid=self._exploration_uid, goal=self.goal, task=task.planned, cwd=self.cfg.cwd,
                               base_commit=self.base_commit, profile=profile, attempt_no=task.attempts if attempt_id is not None else task.attempts + 1)
            except Exception as exc:  # noqa: BLE001 - preserve baseline on any advisory failure
                self.log(f"exploration Shadow unavailable ({type(exc).__name__}); recorded baseline decision")

        return {"decision_observer": observer}

    def _write_observed_route(self, write, args, decision_json, observation, **extra):
        try:
            return write(*args, decision_json=decision_json, **observation, **extra)
        except sqlite3.Error:
            if not observation:
                raise
            # The Store rolls back the attempt and its decision together.
            self.log("exploration Shadow write failed; retrying baseline decision")
            return write(*args, decision_json=decision_json, **extra)

    def _routing_decision(self, role: str, slot: SlotState, task: TaskState | None,
                          read_only: bool, *, rule_slots: list[SlotState] | None = None,
                          invocation: Invocation | CodexInvocation | None = None) -> dict:
        from .admission import BudgetState, CostEvidence, RequiredReserves
        from .eligibility import ProfilePin, Requirement, TaskRequirements
        profile = slot.profile
        planned = task.planned if task else None
        context = {
            "topology": self.topology, "workspace": "worktree" if self.ws else "shared",
            "permission_profile": PERMISSION_PROFILES[self.cfg.permissions],
            "read_only": read_only, "cli_versions": self._shadow_cli_versions,
            "subrole": "tagger" if role == "planner" and self.topology == "solo" else role,
            "task": {k: getattr(planned, k) for k in
                     ("type", "difficulty", "size", "tags_source", "depends_on", "depth")}
            if planned else None,
            "attempt_no": (task.attempts + (self.cfg.router == "rules" and task.status == "pending")
                           if task else None),
            "evaluated_at": time.time(),
            "budget": {"max_cost": self.cfg.max_cost, "accounted_spend": float(self.spent),
                       "spent_and_reserved": self._committed(),
                       "unknown_cost_attempts": self.unknown_cost_attempts},
        }
        adaptive = self._shadow.adaptive_policy is not None and role == "worker"
        if adaptive:
            invocation = self._adaptive_invocation
            context["adaptive_scope"] = self._adaptive_context
        pool = [profile]
        if role == "worker":
            if self.topology == "fanout":
                pool = [slot.profile for slot in self.slots]
            elif not self.cfg.profiles_explicit:
                pool = self.cfg.profiles
        elif role == "reviewer":
            pool = self._shadow_reviewer_pool()
        if self.cfg.router == "rules":
            pool = [s.profile for s in rule_slots] if rule_slots is not None else [profile]
        elif adaptive:
            pool = self._adaptive_profiles
        pin = None
        if ((role == "worker" and self.cfg.profiles_explicit and len(set(pool)) == 1)
                or (role == "planner" and self.cfg.reviewer is self.cfg.planner)
                or (role == "reviewer" and self.cfg.reviewer is not None)):
            pin = Requirement(ProfilePin(profile.backend, profile.model, profile.effort), "explicit")
        elif ((role == "worker" and not self.cfg.profiles_explicit) or role == "planner"):
            if self.cfg.model or self.cfg.effort:
                pin = Requirement(ProfilePin(model=self.cfg.model, effort=self.cfg.effort), "explicit")
        if self.cfg.router == "rules":
            if role != "worker":
                pin = Requirement(ProfilePin(profile.backend, profile.model, profile.effort), "task_metadata")
            elif self.cfg.model or self.cfg.effort:
                pin = Requirement(ProfilePin(model=self.cfg.model, effort=self.cfg.effort), "explicit")
        if adaptive and (self.cfg.model or self.cfg.effort):
            pin = Requirement(ProfilePin(model=self.cfg.model, effort=self.cfg.effort), "explicit")
        requirements = TaskRequirements(
            role=Requirement(context["subrole"], "task_metadata"),
            task_type=Requirement(planned.type, "task_metadata") if planned and planned.type else None,
            difficulty=Requirement(planned.difficulty, "task_metadata")
            if planned and planned.difficulty else None,
            size=Requirement(planned.size, "task_metadata") if planned and planned.size else None,
            workspace=Requirement(context["workspace"], "verified_environment"),
            permission=Requirement(context["permission_profile"], "explicit"),
            capabilities=(Requirement("text_input", "inferred"),
                          Requirement("text_output", "inferred")),
            budget_basis=Requirement("estimated", "inferred") if self.cfg.max_cost is not None else None,
            pin=pin,
            allowed_backends=Requirement(("codex",) if self._rules_codex else ("claude",), "verified_environment")
            if self.cfg.router == "rules" or adaptive else None,
        )

        def quote(candidate, for_task):
            if self.cfg.max_cost is None:
                return CostEvidence(None, "estimate", "uncapped")
            amount, basis = self._attempt_cost(candidate, for_task)
            # A legacy fallback or prior priced with incomplete rates is not a
            # covered cost quote. Keep the basis visible without inventing a price.
            return CostEvidence(amount if basis == "local p90" else None, "estimate",
                                f"legacy:{basis}", prediction_reference=basis)

        rules = self.cfg.router == "rules"
        active = [s.reserved for s in [*self.slots, self.special] if s is not slot and s.status == "busy"]
        other_reserved = sum((Decimal(str(cost)) for cost in active), Decimal(0)) if rules else sum(active)
        # The actual worker might already have a legacy reservation. The quote
        # replaces it hypothetically, so only other attempts are counted here.
        state = BudgetState(self.cfg.max_cost, self.spent, other_reserved,
                            self.unknown_cost_attempts, not rules and self.cfg.max_cost is not None,
                            "estimated" if rules else "legacy_accounted")
        if self._rules_codex:
            context["budget"]["basis"] = "api_equivalent_estimate"
            context["identity_policy"] = "request_verified"
            context["authentication"] = self._rules_codex.account.mode
        reserve_review = self.cfg.review and role != "reviewer"
        reviewers = self._shadow_reviewer_pool() if reserve_review else []
        environments = None
        if invocation is None:
            estimates = {p: quote(p, task) for p in dict.fromkeys(pool)}
            reserve_quotes = tuple(quote(p, None) for p in reviewers)
        else:
            if self._rules_codex:
                from .attestations import shared_evidence

                attested = {p: shared_evidence(self.cfg, self._shadow.snapshot, p, invocation, context["evaluated_at"])
                            for p in dict.fromkeys([*pool, *reviewers])}
            else:
                from .live_routing import evidence

                attested = {p: evidence(self._shadow.snapshot, p, invocation, context["evaluated_at"])
                            for p in dict.fromkeys([*pool, *reviewers])}
            environments = {p: environment for p, (environment, _) in attested.items()}
            estimates = {p: estimate for p, (_, estimate) in attested.items()}
            reserve_quotes = tuple(estimates[p] for p in reviewers)
            context["cli_versions"] = {"codex" if self._rules_codex else "claude": invocation.version}
            context["attestations"] = {p.spec: [e.reference for e in env.evidence]
                                       for p, env in environments.items()}
            context["review_attestations"] = {p.spec: context["attestations"][p.spec]
                                              for p in reviewers}
        if self._shadow_codex is not None and invocation is None and not adaptive:
            from .attestations import compatibility
            from .eligibility import Environment

            environments, diagnostics = {}, {}
            for candidate in dict.fromkeys(p for p in pool if p.backend == "codex"):
                check = compatibility(self.cfg, self._shadow.snapshot, candidate, self._shadow_codex,
                                      now=context["evaluated_at"], workspace=context["workspace"],
                                      read_only=read_only, permission=context["permission_profile"],
                                      requirements=requirements)
                diagnostic = {key: value for key, value in check.items() if key != "receipt"}
                if receipt := check.get("receipt"):
                    diagnostic["attestation"] = receipt["attestation"]
                    diagnostic["verification_registry_hash"] = receipt["registry_hash"]
                diagnostics[candidate.spec] = diagnostic
                environments[candidate] = Environment(
                    now=context["evaluated_at"], invocation_check=("unknown", check["status"]))
            if diagnostics:
                context["codex_verification"] = diagnostics
        reserves = RequiredReserves("required" if reserve_review else "disabled", reserve_quotes)
        # The current Predictor measures worker history. Do not pass it off as role evidence.
        predictor = self.sched.pred if role == "worker" and self.sched else None
        try:
            decision = self._shadow.observe(pool, planned, predictor, context, requirements=requirements,
                                            budget=state, reserves=reserves, estimates=estimates,
                                            **({"environments": environments} if environments is not None else {}))
            if self.cfg.router == "shadow" and not adaptive:
                from .router import encode
                encode(decision)  # retain the original shadow serialization failure boundary
            return decision
        except Exception as exc:
            if self.cfg.router == "rules":
                raise
            self.log(f"shadow observation failed ({type(exc).__name__}); continuing")
            return self._shadow.unavailable(context)

    def _shadow_decision(self, role, slot, task, read_only) -> str | None:
        from .router import encode

        return encode(self._routing_decision(role, slot, task, read_only))

    def _rules_decision(self, role, slot, task, *, pool=None):
        from .live_routing import (
            InvocationContextChanged,
            RoutingUnavailable,
            invocation,
        )

        try:
            if self._shadow.snapshot is None:
                raise RoutingUnavailable("registry_unavailable")
            if self.cfg.codex_auth:
                from .codex_capability import inspect
                from .codex_rules import Invocation, project_check

                project_check(self.cfg.cwd)
                if self._rules_codex is None:
                    capability = inspect(self.cfg)
                    if capability.reason != "supported":
                        raise RoutingUnavailable(capability.reason)
                    self._rules_codex = Invocation.resolve(self.cfg, capability, self.cfg.codex_auth)
                scope = self._rules_codex
                scope.require_current(self.cfg)
            else:
                scope = invocation(self.cfg)
        except InvocationContextChanged as exc:
            return {**self._shadow.unavailable({}), "reason": str(exc), "context_changes": list(exc.changes)}, None
        except RoutingUnavailable as exc:
            return {**self._shadow.unavailable({}), "reason": str(exc)}, None
        return self._routing_decision(role, slot, task, False, rule_slots=pool, invocation=scope), scope

    def _record_rules_abstention(self, role, task, decision):
        from .router import encode

        payload = encode({**decision, "selection": None, "reservation": None, "abstained": True})
        args = (self.run_id, task.id if task else None, role)
        observation = self._exploration_options(role, task)
        try:
            decision_id = self.store.record_abstention(*args, payload, **observation)
        except sqlite3.Error:
            if not observation:
                raise
            self.log("exploration Shadow write failed; retrying baseline abstention")
            decision_id = self.store.record_abstention(*args, payload)
        details = sorted({reason for candidate in decision["candidates"] for reason in candidate["reasons"]})
        message = f"rules {role} abstained [{decision['reason']}] (routing decision #{decision_id})"
        if details:
            message += ": " + ", ".join(details)
        self.log(message)
        return message

    @staticmethod
    def _claimed_route(slot, decision):
        profile = asdict(slot.profile)
        admission = next(c["budget_admission"] for c in decision["candidates"] if c["profile"] == profile)
        assert admission["status"] == "admitted"
        return {**decision, "selection": {"profile": profile, "slot": slot.name, "admission": admission},
                "reservation": {"estimated_usd": admission["candidate_reservation_usd"],
                                "review_estimate_usd": admission["review_reservation_usd"]}}

    def _reserve_route(self, slot, decision, scope):
        # Admission and claim share one event-loop turn.
        assert slot.status == "idle" and slot.route is None and not slot.reserved
        slot.route = self._claimed_route(slot, decision)
        slot.reserved = slot.route["reservation"]["estimated_usd"]
        slot.status = "busy"
        slot.invocation = scope
        if self._live_uid is not None:
            self._live_generation += 1

    @staticmethod
    def _release_route(slot):
        slot.reserved = 0.0
        slot.status, slot.task_key, slot.started = "idle", None, None
        slot.route = slot.invocation = slot.live_claim_id = None

    def _pick_rules_slot(self, task):
        # Preserve the existing retry tier. Busy slots wait for their owner.
        slots = self.slots
        if self._rules_codex and task.agent is not None and task.tried_agents:
            # An automatic retry cannot change the requested model or effort.
            previous = next(s.profile for s in slots if s.name == task.agent)
            slots = [s for s in slots if s.profile == previous]
        fresh = [s for s in slots if s.name not in task.tried_agents]
        pool = [s for s in (fresh or slots) if s.status == "idle"]
        if not pool:
            return None
        decision, scope = self._rules_decision("worker", pool[0], task, pool=pool)
        recommendation = decision["recommendation"]
        if recommendation is None:
            if any(s.status == "busy" for s in self.slots):
                return None  # retry the evaluation against reconciled spend
            self._finish_task(task, "failed", self._record_rules_abstention("worker", task, decision))
            return None
        if self._live_uid is not None:
            claimed = self._pick_live_rules_slot(task, pool, decision, scope)
            if claimed is not None:
                return claimed
            decision = {**decision, "exploration_live_fallback": "claim_unavailable"}
        compatible = [s for s in (fresh or slots) if asdict(s.profile) == recommendation]
        slot = self._pick_slot(task, compatible)
        if slot is not None:
            self._reserve_route(slot, decision, scope)
        return slot

    def _record_reviewed_workspace_changes(self, task):
        from .exploration_live import workspace_snapshot

        if (not task.live_reviewed_start or not task.planned.files
                or any(t.status == "running" for t in self.tasks.values())):
            return
        current = workspace_snapshot(self.cfg.cwd, self.base_commit)
        if current is None:
            return
        expected = self._live_workspace_expected
        changed = {file for file in current.keys() | expected.keys() if current.get(file) != expected.get(file)}
        if changed <= set(task.planned.files):
            self._live_workspace_expected = current

    def _live_review(self, task):
        from .exploration_live import plan_binding, workspace_snapshot
        from .exploration_shadow import task_binding

        selection = self._live_selection
        binding = task_binding(self.goal, task.planned, self.cfg.cwd, self.base_commit)
        actual_plan = plan_binding(self.goal, [t.planned for t in self.tasks.values()],
                                   self.cfg.cwd, self.base_commit, workspace=self._live_workspace_initial)
        if (actual_plan != selection.plan_sha256 or time.time() >= selection.expires_at
                or gitutil.head_commit(self.cfg.cwd) != self.base_commit):
            return binding, {}, "plan_review_changed_or_expired"
        if (self._live_workspace_expected is None
                or workspace_snapshot(self.cfg.cwd, self.base_commit) != self._live_workspace_expected):
            return binding, {}, "reviewed_workspace_changed"
        return binding, dict(selection.review.task_safety.get(binding, {})), None

    def _pick_live_rules_slot(self, task, pool, decision, scope):
        from .exploration_live import assign
        from .router import _digest, encode

        by_profile = {}
        for slot in pool:
            by_profile.setdefault(slot.profile.spec, []).append(slot)
        binding, safety, suppression = self._live_review(task)
        if task.attempts:
            suppression = "retry_uses_rules"
        elif self._live_resource_uncertain:
            suppression = "exploration_usage_uncertain"
        state = {"assignments": self._live_assignments, "reserved_usd": str(self._live_reserved),
                 "generation": self._live_generation + 1, "suppression": suppression,
                 "attempt_no": task.attempts + 1}
        route = None
        selected = None

        def build(identity):
            nonlocal route, selected
            assignment = assign(decision, identity, selection=self._live_selection, uid=self._live_uid,
                                binding=binding, safety=safety, state=state)
            if self.cfg.exploration_live.interactive:
                assignment["approval_mode"] = "interactive"
            assignment["support_slots"] = {
                p: self._free_slot(task, by_profile[p]).name
                for p, weight in assignment["distribution"]["probabilities"].items() if weight != "0"
            }
            assignment["ordinary_store"] = self.store.live_claim_uses_standard_writes()
            selected = by_profile[assignment["selected_profile"]]
            route = {**decision, "exploration_live": assignment, "exploration_live_sha256": _digest(assignment)}
            slot = self._free_slot(task, selected)
            if slot is None:
                raise ValueError("selected Rules slot cannot be claimed")
            return encode(self._claimed_route(slot, route))

        try:
            decision_id = self.store.record_live_claim(self.run_id, task.id, build)
        except (sqlite3.Error, ValueError, TypeError, LookupError, ArithmeticError) as exc:
            self.log(f"live exploration claim unavailable ({type(exc).__name__}); using Rules")
            return None
        slot = self._pick_slot(task, selected)
        assert slot is not None
        self._reserve_route(slot, route, scope)
        slot.live_claim_id = decision_id
        assignment = route["exploration_live"]
        self._live_assignments += assignment["count_consumed"]
        self._live_reserved += Decimal(assignment["reserved_usd"])
        return slot

    def _revalidate_live_claim(self, slot, task, attempt_id):
        from .exploration import _risk, task_features
        from .exploration_live import authorisation

        saved = slot.route["exploration_live"]
        support = {p for p, mass in saved["distribution"]["probabilities"].items() if mass != "0"}
        support.add(slot.profile.spec)
        check, scope = self._rules_decision("worker", slot, task,
                                            pool=[s for s in self.slots if s.profile.spec in support])
        binding, safety, blocked = self._live_review(task)
        slots = {s.name: s for s in self.slots}
        support_current = (
            set(saved.get("support_slots", {})) == {
                p for p, mass in saved["distribution"]["probabilities"].items() if mass != "0"
            } and all(name in slots and slots[name].profile.spec == p
                      and (slots[name] is slot or slots[name].status == "idle")
                      for p, name in saved.get("support_slots", {}).items())
        )
        status = authorisation(
            slot.route, check, same_scope=scope == slot.invocation,
            owns_reservation=slot.attempt_id == attempt_id and slot.status == "busy"
            and slot.reserved == slot.route["reservation"]["estimated_usd"],
            stationary=(support_current and saved.get("ordinary_store") is True
                        and self.store.live_claim_uses_standard_writes()
                        and saved["state_at_draw"]["generation"] == self._live_generation
                        and check["context"].get("budget_state") == slot.route["context"].get("budget_state")),
            approved=blocked is None and binding == saved["binding"] and safety == saved["frozen"]["task_safety"],
        )
        self.store.authorise_live_claim(slot.live_claim_id, attempt_id, slot.route["exploration_live_sha256"],
                                        status, check["reason"], check.get("context_changes", []))
        task.live_reviewed_start = (
            status in ("identity_mapping", "uncertified_action_mapping", "unqualified_baseline")
            and not any(t is not task and t.status == "running" for t in self.tasks.values())
            and blocked is None and _risk(task_features(check["context"]), safety)[1] == "low_reversible"
            and safety.get("ownership_cleared") is True and safety.get("requires_abstention") is False
            and safety.get("exact_model_required") is False
        )
        return status, check.get("context_changes", [])

    def _shadow_reviewer_pool(self) -> list[AgentProfile]:
        if self.cfg.reviewer is not None or self.cfg.params["reviewer"] == "planner":
            return [self.cfg.reviewer or self.cfg.planner]
        # Include all approved alternatives even before the planner starts.
        return list(dict.fromkeys([self.cfg.planner, *self.cfg.profiles]))

    def _codex_backend(self, invocation, root, cwd, *, role, attempt_id, before_launch):
        from .codex_rules import Backend

        return Backend(self.cfg, invocation, root, cwd, role=role, before_launch=before_launch)

    async def _attempt(self, role: str, slot: SlotState, prompt: str,
                       task: TaskState | None, cwd: Path | None = None,
                       worktree: Path | None = None, read_only: bool = False,
                       attempt_id: int | None = None) -> AgentResult:
        profile = slot.profile
        rules = self.cfg.router == "rules"
        if rules and attempt_id is None:
            from .live_routing import RoutingUnavailable

            decision, scope = self._rules_decision(role, slot, task)
            if decision["recommendation"] is None:
                raise RoutingUnavailable(self._record_rules_abstention(role, task, decision))
            self._reserve_route(slot, decision, scope)
        if attempt_id is None:
            attempt_id = self._start_attempt(role, slot, task, worktree, read_only)
        slot.status, slot.started = "busy", time.time()
        slot.task_key = task.key if task else role
        slot.live_tokens = 0

        def on_event(r: AgentResult) -> None:
            nonlocal res
            res = r  # retain partial CLI telemetry if the await is interrupted
            slot.live_tokens = r.total_tokens
            if r.model_resolved:
                slot.model_resolved = r.model_resolved

        res = AgentResult(status="cancelled", error="cancelled")
        call_started = False
        request_config = None
        context_changes = []
        equivalent = None
        live_status = None
        validation_backend = None
        validation_workspace = None
        def before_live_launch():
            nonlocal live_status, context_changes
            from .live_routing import RoutingUnavailable

            try:
                live_status, context_changes = self._revalidate_live_claim(slot, task, attempt_id)
            except (sqlite3.Error, ValueError, TypeError, LookupError):
                live_status = "live_authorisation_unavailable"
            if live_status in ("selected_context_changed", "review_changed", "live_authorisation_unavailable"):
                raise RoutingUnavailable("live_context_changed")

        try:
            backend = make_backend(profile.backend, self.cfg)
            if slot.live_claim_id is not None:
                scope = slot.invocation
            elif rules:
                # Revalidate the claimed profile against current account/evidence
                # and spend, with its own reservation excluded from the quote.
                check, scope = self._rules_decision(role, slot, task)
                original = slot.route["selection"]["admission"]
                updated = next((c["budget_admission"] for c in check["candidates"]), None)
                original_context = slot.route["context"]
                if (scope != slot.invocation or check["recommendation"] != asdict(profile)
                        or updated["candidate_evidence"] != original["candidate_evidence"]
                        or updated["required_reserves"] != original["required_reserves"]
                        or check["context"]["attestations"][profile.spec]
                        != original_context["attestations"][profile.spec]
                        or check["context"]["review_attestations"] != original_context["review_attestations"]):
                    res.status, res.error = "failed", "live_context_changed"
                    context_changes = check.get("context_changes", [])
                    return res
                if not self._rules_codex:
                    backend = scope.executor(self.cfg)
            attempt_cwd = cwd or self.cfg.cwd
            if self._rules_codex:
                from tempfile import TemporaryDirectory

                from .live_routing import RoutingUnavailable

                with TemporaryDirectory(prefix="orch-codex-run-", dir="/tmp") as directory:
                    backend = self._codex_backend(
                        scope, Path(directory), attempt_cwd, role=role, attempt_id=attempt_id,
                        before_launch=before_live_launch if slot.live_claim_id is not None else None)
                    if backend.validation is not None:
                        from .codex_hardened import workspace_identity

                        validation_backend = backend
                        validation_workspace = workspace_identity(attempt_cwd)
                    call_started = True
                    try:
                        res = await run_agent(backend, profile, prompt, attempt_cwd, self.cfg.task_timeout,
                                              self.cfg.stall_timeout, on_event,
                                              read_only=read_only or scope.parent is not None and role != "worker")
                    except RoutingUnavailable as exc:
                        call_started = False
                        res.status, res.error = "failed", str(exc)
                        context_changes = list(getattr(exc, "changes", ())) or context_changes
                    except (ValueError, TypeError, OSError, RecursionError):
                        res.status, res.error = "failed", "codex_execution_stream_invalid"
                    if res.facts.process_started is False:
                        call_started = False
                    if res.ok:
                        try:
                            configured, _ = backend.configured(res, profile)
                            scope.require_current(self.cfg)
                            request_config = configured
                        except RoutingUnavailable as exc:
                            res.status, res.error = "failed", str(exc)
                            context_changes = list(getattr(exc, "changes", ()))
                    elif usage_limit_error(res):
                        res.error = "usage limit reached"
                    elif call_started and not (res.error or "").startswith("codex_"):
                        res.error = ("codex_authentication_unavailable" if backend.auth_failed
                                     else "codex_execution_failed")
            else:
                call_started = True
                res = await run_agent(backend, profile, prompt, attempt_cwd,
                                      self.cfg.task_timeout, self.cfg.stall_timeout, on_event,
                                      read_only=read_only)
            if rules and not self._rules_codex and (res.ok or res.model_resolved is not None) and res.model_resolved != profile.model:
                res.status = "failed"
                res.error = "observed_model_unknown" if res.model_resolved is None else "observed_model_mismatch"
            if res.model_resolved:
                slot.model_resolved = res.model_resolved
            if res.ok and task:
                task.ok_attempt_id = attempt_id
            if res.denied_tools:
                hint = (" (rerun with --permissions commands to allow network access)"
                        if self.cfg.permissions == "edit" else "")
                self.log(f"{slot.name} was refused {len(res.denied_tools)} tool call(s): "
                         f"{', '.join(sorted(set(res.denied_tools)))}{hint}")
        except asyncio.CancelledError:
            res.status, res.error = "cancelled", "cancelled"
            raise
        except Exception as exc:
            res.status, res.error = "failed", str(exc)
            raise
        finally:
            if rules and (type(res.cost_usd) not in (int, float)
                          or not isfinite(res.cost_usd) or res.cost_usd < 0):
                res.cost_usd = None
            cost_source = "reported" if res.cost_usd is not None else None
            version = slot.invocation.version if rules and slot.invocation else (
                self._shadow_cli_versions.get(profile.backend))
            custom_args = self.cfg.claude_args if profile.backend == "claude" else self.cfg.codex_args
            if not call_started:
                res.facts.process_started = False
            facts = res.facts.record(
                profile.backend, read_only=read_only, cli_version=version,
                custom_config=bool(custom_args or self.cfg.allowed_tools))
            facts["context"]["subrole"] = (
                "tagger" if role == "planner" and self.topology == "solo" else role)
            if self._rules_codex:
                from .codex_rules import accounted_cost

                if request_config is not None:
                    equivalent = accounted_cost(self._shadow.snapshot, profile, res.facts)
                facts["codex_request"] = {
                    "evidence_level": "request_verified", "authentication": self.cfg.codex_auth,
                    "requested": {"model": profile.model, "effort": profile.effort},
                    "locally_confirmed": request_config,
                    "provider_observed": {"model": None, "version": None, "effort": None},
                    "api_equivalent_usd": equivalent, "billed_usd": None, "subscription_quota": None,
                    "status": res.status,
                }
                if context_changes:
                    facts["codex_request"]["context_changes"] = context_changes
                # Keep estimated USD exclusively in routing admission/accounting.
                res.cost_usd = None
                cost_source = None
            if validation_backend is not None:
                validation = validation_backend
                facts["public_validation"] = validation.validation_events.record(
                    validation.validation, attempt_cwd, role=role, run_id=self.run_id, attempt_id=attempt_id,
                    task_id=task.id if task else None, workspace_id=validation_workspace,
                    root_session_id=res.session_id,
                    terminal=res.status, valid=validation.validation.matches_workspace(attempt_cwd)
                    and not validation.bad_stream and (
                        request_config is not None or res.status in ("cancelled", "timeout", "stalled")
                        and bool(res.session_id)
                    ))
            if not rules and res.cost_usd is None and (res.usage_reported or res.total_tokens):
                price_model = res.model_resolved or profile.model
                prices = load_prices()
                facts["token_rate_basis"] = execution_rate_basis(facts["identity"]["model"], prices)
                res.cost_usd = estimate_cost(
                    profile.backend, price_model, res.input_tokens, res.output_tokens,
                    res.cache_read_tokens, res.cache_write_tokens, prices)
                cost_source = "estimated" if res.cost_usd is not None else None
            if slot.live_claim_id is not None:
                from .exploration_live import outcome_facts

                facts["exploration_live"] = outcome_facts(slot.route["exploration_live"], live_status,
                                                         res.facts.process_started)
            metrics = res.metrics()
            if not res.usage_reported and not res.total_tokens:
                for name in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
                    metrics[name] = None
            reason = None if res.ok else res.status
            if slot.live_claim_id is not None and not call_started:
                reason = ("cancelled" if res.status == "cancelled" else
                          "codex_spawn_failed" if res.facts.process_status == "spawn_failed" else
                          "live_context_changed")
            elif rules and not call_started:
                reason = "live_context_changed"
            elif rules and (res.error in ("observed_model_unknown", "observed_model_mismatch")
                            or self._rules_codex and res.error and res.error.startswith("codex_")):
                reason = res.error
            self.store.finish_attempt(attempt_id, label=slot.label, cost_source=cost_source,
                                      retry_reason=reason, result_json=encode(facts), **metrics)
            self.store.add_skills(attempt_id, res.skills)
            slot.tokens += res.total_tokens
            slot.cost += res.cost_usd or 0.0
            self.tokens += res.total_tokens
            self.cost += res.cost_usd or 0.0
            if equivalent is not None:
                self.spent += Decimal(str(equivalent))
            elif res.cost_usd is not None:
                self.spent += Decimal(str(res.cost_usd)) if rules else res.cost_usd
            elif self.cfg.max_cost is not None and (not rules or call_started):
                # Unknown incurred cost blocks further rules admission. Keep
                # the estimate in the existing accounting for reporting.
                if rules:
                    self.spent += Decimal(str(slot.reserved))
                else:
                    self.spent += slot.reserved or self._attempt_cost(profile, task)[0]
                self.unknown_cost_attempts += 1
            if (slot.live_claim_id is not None and slot.route["exploration_live"]["exploration_assignment"]
                    and call_started and (equivalent is None or Decimal(str(equivalent)) > Decimal(str(slot.reserved)))):
                self._live_resource_uncertain = True
            slot.reserved = 0.0
            if task is None:  # workers release their slot after checks and integration
                slot.status, slot.task_key, slot.started = "idle", None, None
                if rules:
                    self._release_route(slot)
            slot.live_tokens = 0
            slot.pred_ms = None
        if limit := usage_limit_error(res):
            self.usage_limit = limit
            raise UsageLimitError(f"{profile.backend} usage limit reached: {limit}")
        return res
