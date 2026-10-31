"""Run modes: named budgets for how orch spends on a run (Part 7 of the roadmap).

Starting values; tune them from `orch stats --by mode` and per-mode bench runs."""

from __future__ import annotations

MODES = {
    "low": {
        "quality_target": 0.70,  # predicted quality a slot must reach to be considered
        "lam": 0.2,  # dollars one minute of critical path is worth
        "critical": "cheapest",  # critical-path tasks: cheapest | fastest | best
        "max_attempts": 2,
        "reviewer": "cheapest",  # cheapest | planner | strongest
        "attempt_checks": False,  # checks after each attempt, or only at the end
        "require_checks": False,
        "hold_back": False,  # wait for a busy, better slot on the critical path
        # chance a task with slack goes to a profile with no history for it (to learn it)
        "explore": 0.1,
    },
    "medium": {
        "quality_target": 0.80, "lam": 1.0, "critical": "fastest", "max_attempts": 3,
        "reviewer": "planner", "attempt_checks": True, "require_checks": False,
        "hold_back": True, "explore": 0.1,
    },
    "high": {
        "quality_target": 0.90, "lam": 5.0, "critical": "best", "max_attempts": 3,
        "reviewer": "strongest", "attempt_checks": True, "require_checks": True,
        "hold_back": True, "explore": 0.05,
    },
}
DEFAULT_MODE = "medium"
