"""The check runner: run a shell command with a timeout and record the outcome.

Used for the bench's hidden checks (phase 0) and later for per-attempt checks."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

TAIL_CHARS = 2000


@dataclass
class CheckResult:
    command: str
    kind: str
    exit_code: int | None
    passed: bool
    wall_ms: int
    output_tail: str

    def to_dict(self) -> dict:
        return asdict(self)


def guess_kind(command: str) -> str:
    c = command.lower()
    if any(w in c for w in ("pytest", "unittest", " test", "jest", "vitest", "go test", "cargo test")):
        return "test"
    if any(w in c for w in ("ruff", "flake8", "eslint", "mypy", "pyright", "lint", "clippy")):
        return "lint"
    if any(w in c for w in ("build", "make", "tsc", "compile")):
        return "build"
    return "custom"


async def run_check(command: str, cwd: Path, timeout: float, kind: str | None = None) -> CheckResult:
    """Run `command` in a shell. The directory of the Python running orch comes first on
    PATH, as in an activated virtualenv, so `python -m pytest` finds orch's environment."""
    started = time.monotonic()
    env = {**os.environ,
           "PATH": os.pathsep.join([os.path.dirname(sys.executable), os.environ.get("PATH", "")])}
    proc = await asyncio.create_subprocess_shell(
        command, cwd=str(cwd), env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        code = proc.returncode
        text = out.decode(errors="replace")
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        code, text = None, f"timed out after {timeout:.0f}s"
    return CheckResult(command=command, kind=kind or guess_kind(command), exit_code=code,
                       passed=code == 0, wall_ms=int((time.monotonic() - started) * 1000),
                       output_tail=text[-TAIL_CHARS:])
