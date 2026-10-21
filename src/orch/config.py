from __future__ import annotations

import os
import shlex
from dataclasses import dataclass, field
from pathlib import Path

BACKENDS = ("claude", "codex")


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
    max_attempts: int = 3
    task_timeout: float = 900.0
    stall_timeout: float = 300.0
    review: bool = True
    claude_bin: str = field(default_factory=lambda: os.environ.get("ORCH_CLAUDE_BIN", "claude"))
    codex_bin: str = field(default_factory=lambda: os.environ.get("ORCH_CODEX_BIN", "codex"))
    claude_args: list[str] = field(
        default_factory=lambda: shlex.split(
            os.environ.get("ORCH_CLAUDE_ARGS", "--permission-mode acceptEdits")
        )
    )
    codex_args: list[str] = field(
        default_factory=lambda: shlex.split(
            os.environ.get("ORCH_CODEX_ARGS", "--full-auto --skip-git-repo-check")
        )
    )
    model: str | None = None
    db_path: Path = field(default_factory=default_db_path)

    def __post_init__(self) -> None:
        if not 1 <= self.agents <= 10:
            raise ValueError("agents must be between 1 and 10")
        if self.max_tasks < 1 or self.max_attempts < 1:
            raise ValueError("max tasks and max attempts must be at least 1")
        if self.task_timeout <= 0 or self.stall_timeout <= 0:
            raise ValueError("timeouts must be positive")
        unknown = [b for b in self.backends if b not in BACKENDS]
        if unknown or not self.backends:
            raise ValueError(f"backends must be a non-empty subset of {BACKENDS}")
        if self.planner_backend not in BACKENDS:
            raise ValueError(f"planner backend must be one of {BACKENDS}")
