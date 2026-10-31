"""Prompts for the planner, workers and reviewer, and parsing of the plan."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .config import BACKENDS
from .prompt_files import body, render


@dataclass
class PlannedTask:
    key: str
    title: str
    prompt: str
    depends_on: list[str] = field(default_factory=list)
    agent: str | None = None  # preferred backend, or None for any
    type: str | None = None  # see TASK_TYPES
    difficulty: str | None = None  # easy | medium | hard
    files: list[str] = field(default_factory=list)  # files the task owns
    interface: str = ""  # what other tasks may rely on
    depth: int = 1  # tasks on the longest dependency chain ending here, roots are 1


TASK_TYPES = ("code", "fix", "refactor", "test", "docs", "config", "research")
DIFFICULTIES = ("easy", "medium", "hard")


def tagger_prompt(goal: str) -> str:
    return render("tagger", goal=goal, tags=body("_tags").strip())


def parse_tags(text: str) -> tuple[str | None, str | None]:
    """(type, difficulty) from the tagger's reply. An unknown type becomes 'other';
    an unusable reply gives (None, None)."""
    try:
        data = _extract_json(text)
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    return normalize_type(data.get("type")), normalize_difficulty(data.get("difficulty"))


def normalize_type(value) -> str | None:
    if value is None:
        return None
    value = str(value).strip().lower()
    return value if value in TASK_TYPES else "other"


def normalize_difficulty(value) -> str | None:
    value = str(value or "").strip().lower()
    return value if value in DIFFICULTIES else None


def planner_prompt(goal: str, max_tasks: int, agents: int, backends: list[str]) -> str:
    return render("planner", goal=goal, max_tasks=str(max_tasks), agents=str(agents),
                  backends=", ".join(backends), tags=body("_tags").strip())


def worker_prompt(goal: str, task: PlannedTask, agent_name: str,
                  dep_results: dict[str, str], previous_error: str | None,
                  can_run_commands: bool = False) -> str:
    parts = [render("worker", agent_name=agent_name, goal=goal, key=task.key, title=task.title,
                    prompt=task.prompt).rstrip()]
    if dep_results:
        deps = "\n\n".join(f"--- {k} ---\n{_truncate(v, 4000)}" for k, v in dep_results.items())
        parts.append(render("worker", "deps", deps=deps))
    if previous_error:
        parts.append(render("worker", "retry", error=_truncate(previous_error, 2000)))
    parts.append(render("worker", "commands" if can_run_commands else "no_commands"))
    parts.append(render("worker", "end"))
    return "\n\n".join(parts)


def reviewer_prompt(goal: str, results: list[tuple[PlannedTask, str, str]],
                    diff: str | None = None, checks: str | None = None) -> str:
    body_ = "\n\n".join(
        f"--- {t.key}: {t.title} [{status}] ---\n{_truncate(out or '(no output)', 6000)}"
        for t, status, out in results
    )
    extra = ""
    if diff is not None:
        extra += "\n" + render("reviewer", "diff", diff=diff or "(no changes)") + "\n"
    if checks:
        extra += "\n" + render("reviewer", "checks", checks=checks) + "\n"
    return render("reviewer", goal=goal, results=body_, extra=extra)


SCORES_TAG = "SCORES:"


def split_scores(text: str) -> tuple[str, dict[str, float]]:
    """Remove the reviewer's trailing SCORES line and return (answer, {task key: score}).
    See split_review for the rework flags."""
    answer, scores, _ = split_review(text)
    return answer, scores


def split_review(text: str) -> tuple[str, dict[str, float], set[str]]:
    """(answer, {task key: score}, {keys flagged for rework}) from the reviewer's reply.

    A score is a number or {"score": n, "rework": true}. The line may be wrapped in its
    own code fence; only that fence is removed, so a code block that ends the answer
    itself stays intact."""
    idx = text.rfind(SCORES_TAG)
    if idx == -1:
        return text, {}, set()
    payload = text[idx + len(SCORES_TAG):].strip()
    fenced = payload.endswith("```")
    if fenced:
        payload = payload[:-3].strip()
    try:
        raw = json.loads(payload)
    except json.JSONDecodeError:
        return text, {}, set()
    scores: dict[str, float] = {}
    rework: set[str] = set()
    if isinstance(raw, dict):
        for key, val in raw.items():
            if isinstance(val, dict):
                if val.get("rework") is True:
                    rework.add(str(key))
                val = val.get("score")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                scores[str(key)] = min(1.0, max(0.0, float(val)))
    answer = text[:idx]
    if fenced:  # drop the fence that opened the SCORES block, e.g. "```json"
        answer = re.sub(r"```[\w-]*\s*$", "", answer)
    return answer.rstrip(), scores, rework


def parse_plan(text: str, max_tasks: int) -> list[PlannedTask]:
    """Extract and validate the task list from the planner's reply."""
    data = _extract_json(text)
    raw = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(raw, list) or not raw:
        raise ValueError("plan has no tasks")
    tasks: list[PlannedTask] = []
    seen: set[str] = set()
    for i, item in enumerate(raw[:max_tasks], 1):
        if not isinstance(item, dict) or not str(item.get("prompt", "")).strip():
            raise ValueError(f"task {i} has no prompt")
        key = str(item.get("id") or f"t{i}")
        if key in seen:
            key = f"{key}_{i}"
        seen.add(key)
        agent = item.get("agent")
        files = item.get("files")
        tasks.append(PlannedTask(
            key=key,
            title=str(item.get("title") or key)[:120],
            prompt=str(item["prompt"]),
            depends_on=[str(d) for d in item.get("depends_on") or []],
            agent=agent if agent in BACKENDS else None,
            type=normalize_type(item.get("type")),
            difficulty=normalize_difficulty(item.get("difficulty")),
            files=[str(f) for f in files] if isinstance(files, list) else [],
            interface=str(item.get("interface") or ""),
        ))
    keys = {t.key for t in tasks}
    for t in tasks:
        t.depends_on = [d for d in t.depends_on if d in keys and d != t.key]
    _check_acyclic(tasks)
    set_depths(tasks)
    return tasks


def set_depths(tasks: list[PlannedTask]) -> None:
    """depth = tasks on the longest dependency chain ending at the task; roots are 1."""
    by_key = {t.key: t for t in tasks}
    memo: dict[str, int] = {}

    def depth(k: str) -> int:
        if k not in memo:
            memo[k] = 1 + max((depth(d) for d in by_key[k].depends_on), default=0)
        return memo[k]

    for t in tasks:
        t.depth = depth(t.key)


def _extract_json(text: str):
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    candidates = [fence.group(1)] if fence else []
    candidates.append(text)
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for c in candidates:
        try:
            return json.loads(c)
        except json.JSONDecodeError:
            continue
    raise ValueError("planner reply is not valid JSON")


def _check_acyclic(tasks: list[PlannedTask]) -> None:
    deps = {t.key: set(t.depends_on) for t in tasks}
    done: set[str] = set()
    while deps:
        ready = [k for k, d in deps.items() if d <= done]
        if not ready:
            raise ValueError(f"plan has a dependency cycle among {sorted(deps)}")
        for k in ready:
            done.add(k)
            del deps[k]


def _truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + f"\n...[truncated {len(s) - n} chars]"
