"""`--topology auto`: decide in code, after the plan, whether to split (Part 2 of the roadmap).

1. Merge a task into one it depends on when they share a non-ignored file (at most
   AUTO_RULES["merge_cap"] original tasks per merged task).
2. Order independent tasks that share a file: the smaller one first.
3. Collapse to solo when one task is left, the plan's width is 1, its max parallelism is
   below AUTO_RULES["min_max_parallelism"], or every task is research.
4. Otherwise fan out with the resulting plan.

Durations for max parallelism come from predictions (per-difficulty priors until there
is history); it is a ratio, so only their relative size matters."""

from __future__ import annotations

from dataclasses import replace
from typing import Callable

from .planner import DIFFICULTIES, PlannedTask, combined_size, set_depths, shared_files

# tuned from bench results; every threshold of the rule lives here
AUTO_RULES = {
    "merge_cap": 3,  # original tasks per merged task
    "min_max_parallelism": 1.5,  # below this, splitting saves too little time
}
# cold-start prior for one attempt, by difficulty (Part 8 of the roadmap)
PRIOR_MINUTES = {"easy": 2.0, "medium": 6.0, "hard": 15.0}


def _reach(tasks: list[PlannedTask]) -> dict[str, set[str]]:
    """key -> every task it depends on, directly or not."""
    deps = {t.key: set(t.depends_on) for t in tasks}
    memo: dict[str, set[str]] = {}

    def up(k: str) -> set[str]:
        if k not in memo:
            memo[k] = set()
            for d in deps[k]:
                memo[k] |= {d} | up(d)
        return memo[k]

    return {k: up(k) for k in deps}


def _size_parts(tasks: list[PlannedTask]) -> tuple[str | None, ...]:
    return tuple(s for t in tasks for s in (t.size_parts or (t.size,)))


def _merge_pair(first: PlannedTask, second: PlannedTask) -> PlannedTask:
    """`second` depends on `first`; the merged task keeps `first`'s key."""
    parts = [first, second]
    largest = max(parts, key=lambda t: len(t.files))
    rank = {d: i for i, d in enumerate(DIFFICULTIES)}
    hardest = max((t.difficulty for t in parts if t.difficulty), key=rank.get, default=None)
    origins = (first.merged_from or [first.key]) + (second.merged_from or [second.key])
    return replace(
        first,
        title=f"{first.title} + {second.title}"[:120],
        prompt=f"{first.prompt}\n\nThen:\n{second.prompt}",
        depends_on=sorted((set(first.depends_on) | set(second.depends_on)) - {first.key, second.key}),
        type=largest.type, difficulty=hardest,
        size=combined_size(_size_parts(parts)), size_parts=_size_parts(parts),
        files=list(dict.fromkeys(first.files + second.files)),
        interface="\n".join(i for i in (first.interface, second.interface) if i),
        merged_from=origins,
    )


def merge_coupled(tasks: list[PlannedTask]) -> tuple[list[PlannedTask], list[str]]:
    """Merge dependent pairs that share a file until nothing changes. Returns the new
    plan and one note per merge."""
    tasks = list(tasks)
    notes: list[str] = []
    changed = True
    while changed:
        changed = False
        reach = _reach(tasks)
        by_key = {t.key: t for t in tasks}
        for b in tasks:
            for a_key in b.depends_on:
                a = by_key[a_key]
                if not shared_files(a.files, b.files):
                    continue
                if len(a.merged_from or [a.key]) + len(b.merged_from or [b.key]) > AUTO_RULES["merge_cap"]:
                    continue
                # another path a -> ... -> b would become a cycle through the merged task
                if any(a_key in reach[d] for d in b.depends_on if d != a_key):
                    continue
                merged, new = _merge_pair(a, b), []
                for t in tasks:
                    if t.key == b.key:
                        continue
                    if t.key == a.key:
                        t = merged
                    elif b.key in t.depends_on:  # dependents of b now depend on the merge
                        t = replace(t, depends_on=sorted({a.key if d == b.key else d
                                                          for d in t.depends_on}))
                    new.append(t)
                tasks = new
                notes.append(f"merged {b.key} into {a.key} "
                             f"(share {', '.join(sorted(shared_files(a.files, b.files)))})")
                changed = True
                break
            if changed:
                break
    return tasks, notes


def order_shared(tasks: list[PlannedTask]) -> tuple[list[PlannedTask], list[str]]:
    """Independent tasks that share a file run one after the other, smaller first."""
    tasks = [replace(t, depends_on=list(t.depends_on)) for t in tasks]
    notes: list[str] = []
    for i, a in enumerate(tasks):
        for b in tasks[i + 1:]:
            reach = _reach(tasks)
            if a.key in reach[b.key] or b.key in reach[a.key]:
                continue
            if not shared_files(a.files, b.files):
                continue
            first, then = sorted((a, b), key=lambda t: (len(t.files), t.key))
            then.depends_on.append(first.key)
            notes.append(f"ordered {first.key} before {then.key}")
    return tasks, notes


def width(tasks: list[PlannedTask]) -> int:
    """The most tasks that could run at the same time (largest antichain). By Dilworth's
    theorem, n minus a maximum matching in the reachability graph."""
    reach = _reach(tasks)
    keys = [t.key for t in tasks]
    match: dict[str, str] = {}  # later task -> earlier task it is matched to

    def augment(k: str, seen: set[str]) -> bool:
        for later in keys:
            if k in reach[later] and later not in seen:
                seen.add(later)
                if later not in match or augment(match[later], seen):
                    match[later] = k
                    return True
        return False

    matched = sum(augment(k, set()) for k in keys)
    return len(keys) - matched


def prior_minutes(task: PlannedTask) -> float:
    return PRIOR_MINUTES.get(task.difficulty or "medium", PRIOR_MINUTES["medium"])


def max_parallelism(tasks: list[PlannedTask],
                    minutes_of: Callable[[PlannedTask], float] = prior_minutes) -> float:
    """Total predicted task time over the longest dependency chain. `minutes_of` gives a
    task's predicted time: the priors, or predictions from history once there are some."""
    minutes = {t.key: minutes_of(t) for t in tasks}
    deps = {t.key: t.depends_on for t in tasks}
    memo: dict[str, float] = {}

    def chain(k: str) -> float:
        if k not in memo:
            memo[k] = minutes[k] + max((chain(d) for d in deps[k]), default=0.0)
        return memo[k]

    return sum(minutes.values()) / max(chain(k) for k in deps)


def solo_task(goal: str, tasks: list[PlannedTask]) -> PlannedTask:
    """The whole goal as one task, tagged like a merge of the plan."""
    rank = {d: i for i, d in enumerate(DIFFICULTIES)}
    largest = max(tasks, key=lambda t: len(t.files))
    return PlannedTask(
        key="t1", title="Whole goal", prompt=goal, type=largest.type,
        difficulty=max((t.difficulty for t in tasks if t.difficulty), key=rank.get, default=None),
        size=combined_size(_size_parts(tasks)), size_parts=_size_parts(tasks),
        tags_source=tasks[0].tags_source,
        files=list(dict.fromkeys(f for t in tasks for f in t.files)),
        merged_from=[k for t in tasks for k in (t.merged_from or [t.key])])


def decide(goal: str, plan: list[PlannedTask],
           minutes_of: Callable[[PlannedTask], float] = prior_minutes,
           ) -> tuple[str, str, list[PlannedTask]]:
    """(topology, reason, tasks) for an `auto` run."""
    tasks, notes = merge_coupled(plan)
    tasks, order_notes = order_shared(tasks)
    notes += order_notes
    after = f" after {'; '.join(notes)}" if notes else ""
    reason = None
    if len(tasks) == 1:
        reason = f"one task{after}"
    elif (w := width(tasks)) == 1:
        reason = f"width 1{after}"
    elif (mp := max_parallelism(tasks, minutes_of)) < AUTO_RULES["min_max_parallelism"]:
        reason = (f"max parallelism {mp:.2f} < {AUTO_RULES['min_max_parallelism']}"
                  f" (width {w}){after}")
    elif all(t.type == "research" for t in tasks):
        reason = f"every task is research{after}"
    if reason:
        return "solo", f"collapsed: {reason}", [solo_task(goal, plan)]
    set_depths(tasks)
    return "fanout", (f"fanout: {len(tasks)} tasks, width {width(tasks)}, max parallelism "
                      f"{max_parallelism(tasks, minutes_of):.2f}{after}"), tasks
