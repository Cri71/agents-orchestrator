"""Prompts for the planner, workers and reviewer, and parsing of the plan."""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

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
    size: str | None = None  # expected change size, see SIZES
    size_parts: tuple[str | None, ...] = ()  # original sizes retained across merges
    tags_source: str | None = None  # planner | tagger: who set type, difficulty and size
    files: list[str] = field(default_factory=list)  # files the task owns
    interface: str = ""  # what other tasks may rely on
    depth: int = 1  # tasks on the longest dependency chain ending here, roots are 1
    merged_from: list[str] = field(default_factory=list)  # planner keys merged into this one


TASK_TYPES = ("code", "fix", "refactor", "test", "docs", "config", "research")

# files many tasks touch for unrelated reasons; sharing one is not a reason to serialize
# or merge tasks (Part 2 of the roadmap)
IGNORED_FILES = ("README*", "CHANGELOG*", "pyproject.toml", "package.json", "__init__.py",
                 "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock",
                 "Cargo.lock", "Gemfile.lock", "go.sum")


def shared_files(a: list[str], b: list[str]) -> set[str]:
    """Files both lists name, minus the ignore list (matched on the file name)."""
    norm = lambda f: f.strip().lstrip("./")
    common = {norm(f) for f in a} & {norm(f) for f in b}
    return {f for f in common
            if f and not any(fnmatch.fnmatch(Path(f).name, pat) for pat in IGNORED_FILES)}
DIFFICULTIES = ("easy", "medium", "hard")
# expected change size: lines added plus removed, tests included (the rubric in _tags.md),
# with each size's upper bound; the actual size is attempts.lines_added + lines_removed
SIZE_MAX_LINES = {"xs": 10, "s": 50, "m": 200, "l": 500, "xl": None}
SIZES = tuple(SIZE_MAX_LINES)


def tagger_prompt(goal: str) -> str:
    return render("tagger", goal=goal, tags=body("_tags").strip())


def parse_tags(text: str) -> tuple[str | None, str | None, str | None]:
    """(type, difficulty, size) from the tagger's reply. An unknown type becomes 'other';
    an unknown difficulty or size is None; an unusable reply gives (None, None, None)."""
    try:
        data = _extract_json(text)
    except ValueError:
        return None, None, None
    if not isinstance(data, dict):
        return None, None, None
    return (normalize_type(data.get("type")), normalize_difficulty(data.get("difficulty")),
            normalize_size(data.get("size")))


def normalize_type(value) -> str | None:
    if value is None:
        return None
    value = str(value).strip().lower()
    return value if value in TASK_TYPES else "other"


def normalize_difficulty(value) -> str | None:
    value = str(value or "").strip().lower()
    return value if value in DIFFICULTIES else None


def normalize_size(value) -> str | None:
    value = str(value or "").strip().lower()
    return value if value in SIZES else None


def combined_size(sizes: list[str | None] | tuple[str | None, ...]) -> str | None:
    """The size of tasks done as one: their upper bounds added up. None if any part is
    invalid or untagged, so a merge never guesses. Finite bounds are exclusive; a sum
    equal to a bucket boundary still fits that bucket."""
    if not sizes or any(s not in SIZES for s in sizes):
        return None
    if "xl" in sizes:
        return "xl"
    total = sum(SIZE_MAX_LINES[s] for s in sizes)
    return next(s for s, top in SIZE_MAX_LINES.items() if top is None or total <= top)


def planner_prompt(goal: str, max_tasks: int, agents: int, backends: list[str]) -> str:
    return render("planner", goal=goal, max_tasks=str(max_tasks), agents=str(agents),
                  backends=", ".join(backends), tags=body("_tags").strip())


def worker_prompt(goal: str, task: PlannedTask, agent_name: str,
                  deps: dict[str, str], previous_error: str | None,
                  sandboxed: bool = True, base: str | None = None) -> str:
    """`deps` maps each dependency to its handoff text (see handoff_text). `sandboxed`:
    commands run without network (`--permissions edit`). `base` is the run's base commit in
    worktree mode, None in a shared directory."""
    parts = [render("worker", agent_name=agent_name, goal=goal, key=task.key, title=task.title,
                    prompt=task.prompt).rstrip()]
    if deps:
        text = "\n\n".join(f"--- {k} ---\n{v}" for k, v in deps.items())
        parts.append(render("worker", "deps_worktree", deps=text, base=base[:12]) if base
                     else render("worker", "deps_shared", deps=text))
    if previous_error:
        parts.append(render("worker", "retry", error=_truncate(previous_error, 2000)))
    parts.append(render("worker", "commands"))
    if sandboxed:
        parts.append(render("worker", "sandbox"))
    if not base:
        parts.append(render("worker", "shared"))
    parts.append(render("worker", "end"))
    return "\n\n".join(parts)


def handoff_text(result: dict | None, output: str, files_changed: list[str] | None) -> str:
    """What a dependent task learns about a dependency: its RESULT block and the files
    git says it changed. Without a RESULT block, the start of its final text."""
    if result:
        lines = [f"summary: {result['summary'] or '-'}"]
        if result["interface"]:
            lines.append(f"interface: {result['interface']}")
        if result["open_issues"]:
            lines.append("open issues: " + "; ".join(result["open_issues"]))
    else:
        lines = [f"summary: {_truncate(output or '(no output)', 4000)}"]
    if files_changed:
        lines.append("files changed: " + ", ".join(files_changed))
    return "\n".join(lines)


def reviewer_prompt(goal: str, results: list[tuple[PlannedTask, str, str]],
                    diff: str | None = None, checks: str | None = None,
                    worktree: dict[str, str] | None = None) -> str:
    """`worktree` ({branch, base, stat}) when the reviewer runs in a read-only checkout of
    the integration branch; then `results` hold handoff texts rather than full output."""
    body_ = "\n\n".join(
        f"--- {t.key}: {t.title} [{status}] ---\n{_truncate(out or '(no output)', 6000)}"
        for t, status, out in results
    )
    extra = ""
    if worktree:
        extra += "\n" + render("reviewer", "worktree", branch=worktree["branch"],
                                base=worktree["base"][:12],
                                stat=worktree["stat"] or "(no changes)") + "\n"
    elif diff is not None:
        extra += "\n" + render("reviewer", "diff", diff=diff or "(no changes)") + "\n"
    if checks:
        extra += "\n" + render("reviewer", "checks", checks=checks) + "\n"
    return render("reviewer", goal=goal, results=body_, extra=extra)


RESULT_TAG = "RESULT:"


def split_result(text: str) -> tuple[str, dict | None]:
    """(text without the RESULT line, {summary, interface, open_issues}) from a worker's
    reply; the dict is None when there is no usable RESULT line."""
    idx = text.rfind(RESULT_TAG)
    if idx == -1:
        return text, None
    payload = text[idx + len(RESULT_TAG):].strip()
    fenced = payload.endswith("```")
    payload = payload.removesuffix("```").strip()
    try:
        raw = json.loads(payload)
    except json.JSONDecodeError:
        return text, None
    if not isinstance(raw, dict):
        return text, None
    issues = raw.get("open_issues") or []
    if isinstance(issues, str):
        issues = [issues]
    result = {"summary": str(raw.get("summary") or ""),
              "interface": str(raw.get("interface") or ""),
              "open_issues": [str(i) for i in issues if str(i).strip()]}
    before = text[:idx]
    if fenced:
        before = re.sub(r"```[\w-]*\s*$", "", before)
    return before.rstrip(), result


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
            size=normalize_size(item.get("size")), tags_source="planner",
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
