"""Prompts for the planner, workers and reviewer, and parsing of the plan."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .config import BACKENDS


@dataclass
class PlannedTask:
    key: str
    title: str
    prompt: str
    depends_on: list[str] = field(default_factory=list)
    agent: str | None = None  # preferred backend, or None for any
    type: str | None = None  # see TASK_TYPES
    difficulty: str | None = None  # easy | medium | hard


TASK_TYPES = ("code", "fix", "refactor", "test", "docs", "config", "research")
DIFFICULTIES = ("easy", "medium", "hard")


def tagger_prompt(goal: str) -> str:
    return f"""You are the tagger. Classify the user's goal below; do not do the work.

- type: one of {", ".join(TASK_TYPES)}. code is a new feature, fix is debugging or a bug fix,
  config is build, CI or packaging, research is an answer with no file changes.
- difficulty: easy (one file, obvious change), medium (a few files or some design),
  hard (cross-cutting, or needs debugging).

Reply with JSON only: {{"type": "code", "difficulty": "medium"}}

User goal:
{goal}
"""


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
    return f"""You are the planner of a team of up to {agents} coding agents that work in parallel
in the same working directory. Split the user's goal into between 1 and {max_tasks}
self-contained tasks.

Rules:
- Make tasks as independent as possible so they can run in parallel. Use depends_on only
  when a task truly needs another task's result.
- Tasks that run at the same time must not edit the same files. Name the files each task owns.
- Each task prompt must be complete on its own: the agent sees only the overall goal,
  its own task, and the results of the tasks it depends on.
- Do not do the work yourself. Do not create a task just for planning or final review.
- Optional "agent" field: one of {", ".join(backends)}, or omit it.

Reply with JSON only, no prose, in exactly this shape:
{{"tasks": [{{"id": "t1", "title": "short title", "prompt": "full instructions",
  "depends_on": [], "agent": "claude"}}]}}

User goal:
{goal}
"""


def worker_prompt(goal: str, task: PlannedTask, agent_name: str,
                  dep_results: dict[str, str], previous_error: str | None,
                  can_run_commands: bool = False) -> str:
    parts = [
        f"You are {agent_name}, one of several agents working in parallel toward a larger goal.",
        f"Overall goal:\n{goal}",
        f"Your task ({task.key}: {task.title}):\n{task.prompt}",
    ]
    if dep_results:
        deps = "\n\n".join(f"--- {k} ---\n{_truncate(v, 4000)}" for k, v in dep_results.items())
        parts.append(f"Results of the tasks you depend on:\n{deps}")
    if previous_error:
        parts.append(
            "A previous attempt at this task failed with this error. Avoid repeating it:\n"
            + _truncate(previous_error, 2000)
        )
    parts.append(
        "You can run shell commands. Use them to test and check your own work, and "
        "leave the work in a state that passes those checks."
        if can_run_commands else
        "You can edit files but cannot run shell commands, so don't try; note in your "
        "summary anything that still needs to be run or tested."
    )
    parts.append(
        "Work only on your task; other agents handle the rest. Do not edit files that "
        "belong to other tasks. Finish with a short summary of what you did and which "
        "files you changed."
    )
    return "\n\n".join(parts)


def reviewer_prompt(goal: str, results: list[tuple[PlannedTask, str, str]],
                    diff: str | None = None) -> str:
    body = "\n\n".join(
        f"--- {t.key}: {t.title} [{status}] ---\n{_truncate(out or '(no output)', 6000)}"
        for t, status, out in results
    )
    diff_part = (f"\nThe changes in the working tree (`git diff` against the starting commit). "
                 f"Judge the result by this diff, not only by the summaries:\n{diff or '(no changes)'}\n"
                 if diff is not None else "")
    return f"""You are the reviewer of a team of agents. They worked in parallel on the goal below.
Check their results for consistency, then write the final answer for the user: what
was done, anything that failed or is missing, and suggested next steps. If the goal
asked for an answer rather than code changes, give the merged answer.

Goal:
{goal}

Task results:
{body}
{diff_part}
After the answer, on the very last line, rate how well each task's result does what its
task asked, from 0 (useless) to 1 (fully correct and complete), as one line of JSON:
{SCORES_TAG} {{"t1": 0.9, "t2": 0.4}}
"""


SCORES_TAG = "SCORES:"


def split_scores(text: str) -> tuple[str, dict[str, float]]:
    """Remove the reviewer's trailing SCORES line and return (answer, {task key: score}).

    The line may be wrapped in its own code fence; only that fence is removed, so a
    code block that ends the answer itself stays intact."""
    idx = text.rfind(SCORES_TAG)
    if idx == -1:
        return text, {}
    payload = text[idx + len(SCORES_TAG):].strip()
    fenced = payload.endswith("```")
    if fenced:
        payload = payload[:-3].strip()
    try:
        raw = json.loads(payload)
    except json.JSONDecodeError:
        return text, {}
    scores: dict[str, float] = {}
    if isinstance(raw, dict):
        for key, val in raw.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                scores[str(key)] = min(1.0, max(0.0, float(val)))
    answer = text[:idx]
    if fenced:  # drop the fence that opened the SCORES block, e.g. "```json"
        answer = re.sub(r"```[\w-]*\s*$", "", answer)
    return answer.rstrip(), scores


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
        tasks.append(PlannedTask(
            key=key,
            title=str(item.get("title") or key)[:120],
            prompt=str(item["prompt"]),
            depends_on=[str(d) for d in item.get("depends_on") or []],
            agent=agent if agent in BACKENDS else None,
        ))
    keys = {t.key for t in tasks}
    for t in tasks:
        t.depends_on = [d for d in t.depends_on if d in keys and d != t.key]
    _check_acyclic(tasks)
    return tasks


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
