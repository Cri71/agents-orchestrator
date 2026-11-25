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
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .isolation import OfflineIsolation

TAIL_CHARS = 2000
ISOLATED_OUTPUT_LIMIT = 64 * 1024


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


async def run_check(command: str, cwd: Path, timeout: float, kind: str | None = None, *,
                    isolation: OfflineIsolation | None = None,
                    expected_stdout: bytes | None = None) -> CheckResult:
    """Run `command` in a shell. The directory of the Python running orch comes first on
    PATH for legacy checks. Isolated checks compare only stdout with a frozen
    expectation, and discard stderr."""
    started = time.monotonic()
    if isolation is not None and expected_stdout is None:
        raise ValueError("expected stdout required for an isolated check")
    if expected_stdout is not None and (isolation is None or len(expected_stdout) > ISOLATED_OUTPUT_LIMIT):
        raise ValueError("bounded stdout verification requires isolation")
    options = {"cwd": str(cwd), "stdin": asyncio.subprocess.DEVNULL, "stdout": asyncio.subprocess.PIPE,
               "stderr": asyncio.subprocess.STDOUT, "start_new_session": True}
    if isolation is None:
        env = {**os.environ,
               "PATH": os.pathsep.join([os.path.dirname(sys.executable), os.environ.get("PATH", "")])}
        proc = await asyncio.create_subprocess_shell(command, env=env, **options)
    else:
        with isolation.command(("/bin/sh", "-c", command), cwd, read_only=True) as (argv, descriptors):
            options["stderr"] = asyncio.subprocess.DEVNULL
            proc = await asyncio.create_subprocess_exec(*argv, pass_fds=descriptors, env={}, **options)

    async def bounded_output():
        assert proc.stdout is not None
        try:
            await proc.stdout.readexactly(ISOLATED_OUTPUT_LIMIT + 1)
        except asyncio.IncompleteReadError as exc:
            await proc.wait()
            return exc.partial
        raise OverflowError("isolated_check_output_over_limit")

    passed = False
    try:
        if isolation is None:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        else:
            out = await asyncio.wait_for(bounded_output(), timeout)
        code = proc.returncode
        text = out.decode(errors="replace")
        # The trusted parent decides the verdict. Candidate exit 0 cannot
        # substitute for an independently frozen expected output.
        passed = code == 0 and (expected_stdout is None or out == expected_stdout)
    except (asyncio.TimeoutError, asyncio.CancelledError, OverflowError) as exc:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if isolation is None:
            await proc.wait()
        else:
            # Drain the bounded pipe after killing the namespace launcher.
            # This also releases a transport paused at its high-water mark.
            await proc.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        code = None
        text = str(exc) if isinstance(exc, OverflowError) else f"timed out after {timeout:.0f}s"
    return CheckResult(command=command, kind=kind or guess_kind(command), exit_code=code,
                       passed=passed, wall_ms=int((time.monotonic() - started) * 1000),
                       output_tail=text[-TAIL_CHARS:])
