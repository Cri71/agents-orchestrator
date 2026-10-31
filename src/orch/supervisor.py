"""The supervisor: plans, schedules tasks onto agent slots, retries and
reassigns failed tasks, and records every attempt in the store."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Callable

from . import gitutil
from .agents import AgentResult, make_backend, run_agent
from .config import Config
from .planner import (PlannedTask, parse_plan, parse_tags, planner_prompt, reviewer_prompt,
                      split_scores, tagger_prompt, worker_prompt)
from .profiles import AgentProfile
from .store import Store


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
    status: str = "pending"  # pending | running | done | failed | skipped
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

    @property
    def key(self) -> str:
        return self.planned.key


class Supervisor:
    def __init__(self, cfg: Config, store: Store, log: Callable[[str], None] | None = None):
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

    # logging
    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.logs.append(line)
        if self._log_cb:
            self._log_cb(line)

    # main entry
    async def run(self, goal: str) -> int:
        self.goal = goal
        self.started = time.time()
        cfg_dict = {k: v for k, v in asdict(self.cfg).items() if k != "db_path"}
        self.base_commit = gitutil.head_commit(self.cfg.cwd)
        self.run_id = self.store.create_run(
            goal, str(self.cfg.cwd), cfg_dict, topology=self.cfg.topology,
            base_commit=self.base_commit, orch_commit=gitutil.orch_commit(),
            bench_id=self.cfg.bench_id)
        lineup = ", ".join(f"{s.name} {s.label}" for s in self.slots)
        self.log(f"run #{self.run_id} ({self.cfg.topology}) started in {self.cfg.cwd}: {lineup}")
        try:
            self._set_phase("planning")
            plan = await (self._tag_solo() if self.cfg.topology == "solo" else self._plan())
            for t in plan:
                tid = self.store.create_task(self.run_id, t.key, t.title, t.prompt,
                                             t.depends_on, t.agent, type=t.type,
                                             difficulty=t.difficulty)
                self.tasks[t.key] = TaskState(planned=t, id=tid)
            self.log(f"plan ready: {len(plan)} task(s)")
            self._set_phase("running")
            await self._execute()
            if self.cfg.review and any(t.status == "done" for t in self.tasks.values()):
                self._set_phase("reviewing")
                self.final_output = await self._review()
            else:
                self.final_output = "\n\n".join(
                    f"## {t.key}: {t.planned.title} [{t.status}]\n{t.output or t.last_error or ''}"
                    for t in self.tasks.values()
                )
            failed = sum(t.status != "done" for t in self.tasks.values())
            final = "done" if failed == 0 else ("failed" if failed == len(self.tasks) else "partial")
            self._set_phase(final)
        except asyncio.CancelledError:
            self._set_phase("cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - record any crash on the run
            self.log(f"run failed: {exc}")
            self._set_phase("failed")
        finally:
            self.finished = time.time()
            self.store.update_run(self.run_id, status=self.phase,
                                  final_output=self.final_output, finished_at=self.finished)
        return self.run_id

    def _set_phase(self, phase: str) -> None:
        self.phase = phase
        if self.run_id is not None:
            self.store.update_run(self.run_id, status=phase)
        self.log(f"phase: {phase}")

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

    async def _tag_solo(self) -> list[PlannedTask]:
        """Solo: no split, one cheap call so the task gets a type and difficulty."""
        res = await self._attempt("planner", self.special, tagger_prompt(self.goal), None)
        kind, difficulty = parse_tags(res.text) if res.ok else (None, None)
        if not res.ok:
            self.log(f"tagger failed: {res.error}")
        self.log(f"solo task tagged {kind or '?'} / {difficulty or '?'}")
        return [PlannedTask(key="t1", title="Whole goal", prompt=self.goal, type=kind,
                            difficulty=difficulty)]

    # reviewer
    async def _review(self) -> str:
        results = [(t.planned, t.status, t.output or t.last_error or "")
                   for t in self.tasks.values()]
        diff = None
        if self.cfg.topology == "solo" and self.base_commit:
            try:
                diff = gitutil.diff_text(self.cfg.cwd, self.base_commit)
            except RuntimeError as exc:
                self.log(f"could not diff for the reviewer: {exc}")
        self.special.name = "reviewer"
        res = await self._attempt("reviewer", self.special,
                                  reviewer_prompt(self.goal, results, diff), None)
        if res.ok:
            answer, scores = split_scores(res.text)
            for key, score in scores.items():
                task = self.tasks.get(key)
                if task and task.ok_attempt_id:
                    self.store.set_score(task.ok_attempt_id, score, "reviewer")
            if scores:
                self.log("reviewer scores: " + ", ".join(f"{k} {v:.2f}" for k, v in scores.items()))
            return answer
        self.log(f"reviewer failed: {res.error}")
        return "\n\n".join(f"## {t.key}: {t.title} [{s}]\n{o}" for t, s, o in results)

    # scheduling
    async def _execute(self) -> None:
        running: dict[asyncio.Task, tuple[TaskState, SlotState]] = {}
        try:
            while True:
                self._skip_blocked()
                for task in self._ready():
                    slot = self._free_slot(task)
                    if slot is None:
                        continue
                    slot.status = "busy"  # reserve now; the coroutine starts later
                    task.status = "running"
                    running[asyncio.create_task(self._work(task, slot))] = (task, slot)
                if not running:
                    break
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for fut in done:
                    task, slot = running.pop(fut)
                    res = fut.result()
                    self._settle(task, slot, res)
        finally:
            for fut in running:
                fut.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)
        for t in self.tasks.values():
            if t.status == "pending":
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

    def _free_slot(self, task: TaskState) -> SlotState | None:
        """An idle slot this task has not failed on yet. While such a slot exists
        but is busy, wait for it; reuse a tried slot only once all were tried."""
        idle = [s for s in self.slots if s.status == "idle"]
        fresh = [s for s in idle if s.name not in task.tried_agents]
        if fresh:
            preferred = [s for s in fresh if s.backend == task.planned.agent]
            return (preferred or fresh)[0]
        untried_busy = any(s.name not in task.tried_agents for s in self.slots)
        return None if untried_busy or not idle else idle[0]

    async def _work(self, task: TaskState, slot: SlotState) -> AgentResult:
        task.attempts += 1
        task.status, task.agent, task.backend = "running", slot.name, slot.backend
        task.tried_agents.add(slot.name)
        if task.started is None:
            task.started = time.time()
        if task.attempts > 1 and self.cfg.reset_on_retry and self.base_commit:
            gitutil.reset_hard(self.cfg.cwd, self.base_commit)
            self.log(f"{task.key}: working tree reset to {self.base_commit[:8]} for the retry")
        self.store.update_task(task.id, status="running", attempts=task.attempts,
                               started_at=task.started)
        deps = {d: self.tasks[d].output for d in task.planned.depends_on}
        prompt = worker_prompt(self.goal, task.planned, slot.name, deps, task.last_error,
                               can_run_commands=self.cfg.permissions == "commands")
        verb = "assigned" if task.attempts == 1 else f"reassigned (attempt {task.attempts})"
        self.log(f"{task.key} {verb} to {slot.name} [{slot.label}]: {task.planned.title}")
        return await self._attempt("worker", slot, prompt, task)

    def _settle(self, task: TaskState, slot: SlotState, res: AgentResult) -> None:
        task.tokens += res.total_tokens
        if res.ok:
            slot.completed += 1
            task.output = res.text
            self.store.update_task(task.id, accepted_attempt_id=task.ok_attempt_id)
            self._finish_task(task, "done")
            self.log(f"{task.key} done by {slot.name} in {res.wall_ms / 1000:.1f}s, "
                     f"{res.total_tokens:,} tokens")
            return
        slot.failed += 1
        task.last_error = res.error or res.status
        if task.attempts < self.cfg.max_attempts:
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
                               finished_at=task.finished)

    async def _attempt(self, role: str, slot: SlotState, prompt: str,
                       task: TaskState | None) -> AgentResult:
        profile = slot.profile
        attempt_id = self.store.start_attempt(self.run_id, task.id if task else None, role,
                                              slot.name, profile.backend, profile.model,
                                              profile.effort, slot.label)
        slot.status, slot.started = "busy", time.time()
        slot.task_key = task.key if task else role
        slot.live_tokens = 0

        def on_event(r: AgentResult) -> None:
            slot.live_tokens = r.total_tokens
            if r.model_resolved:
                slot.model_resolved = r.model_resolved

        res = AgentResult(status="cancelled", error="cancelled")
        try:
            res = await run_agent(make_backend(profile.backend, self.cfg), profile, prompt,
                                  self.cfg.cwd, self.cfg.task_timeout, self.cfg.stall_timeout,
                                  on_event)
            if res.model_resolved:
                slot.model_resolved = res.model_resolved
            if res.ok and task:
                task.ok_attempt_id = attempt_id
            if res.denied_tools:
                hint = (" (rerun with --permissions commands to let agents run shell commands)"
                        if self.cfg.permissions == "edit" else "")
                self.log(f"{slot.name} was refused {len(res.denied_tools)} tool call(s): "
                         f"{', '.join(sorted(set(res.denied_tools)))}{hint}")
        finally:
            self.store.finish_attempt(attempt_id, label=slot.label, **res.metrics())
            self.store.add_skills(attempt_id, res.skills)
            slot.tokens += res.total_tokens
            slot.cost += res.cost_usd or 0.0
            self.tokens += res.total_tokens
            self.cost += res.cost_usd or 0.0
            slot.status, slot.task_key, slot.started, slot.live_tokens = "idle", None, None, 0
        return res
