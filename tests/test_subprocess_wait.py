"""Regression coverage for the subprocess exit stall observed in PR #55."""

import asyncio
import sys


async def test_repeated_short_subprocesses_report_exit():
    for _ in range(20):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "print('fixture')", stdout=asyncio.subprocess.PIPE
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=2)
        assert stdout.splitlines() == [b"fixture"]
        assert proc.returncode == 0
