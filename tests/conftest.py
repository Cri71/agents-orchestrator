import asyncio
import os
import sys
from pathlib import Path

import pytest
from fixture_environment import isolate_fixture_environment

from orch.config import Config
from orch.profiles import AgentProfile
from orch.store import Store

FAKES = Path(__file__).parent / "fakes"
CLAUDE = AgentProfile("claude")
CODEX = AgentProfile("codex")


def pytest_configure(config):
    isolate_fixture_environment(config.add_cleanup)
    if sys.platform != "linux" or sys.version_info[:2] != (3, 10):
        return
    if not hasattr(os, "pidfd_open"):
        return
    try:
        pidfd = os.pidfd_open(os.getpid())
    except OSError:
        return  # The kernel or sandbox cannot provide pidfds.
    os.close(pidfd)
    # PR #55 reproduced lost child-exit notifications with ThreadedChildWatcher.
    asyncio.set_child_watcher(asyncio.PidfdChildWatcher())


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))  # never the real ~/.codex
    return Config(agents=3, cwd=tmp_path, claude_bin=str(FAKES / "fake_claude"),
                  codex_bin=str(FAKES / "fake_codex"), claude_args=[], codex_args=[],
                  task_timeout=10, stall_timeout=5, db_path=tmp_path / "t.db")


@pytest.fixture
def store(cfg):
    s = Store(cfg.db_path)
    yield s
    s.close()


@pytest.fixture
def ordered_fake_agents(monkeypatch):
    """Gate c1 on side's settlement, retaining real fake CLI calls and live scheduling.
    Fixed durations and a fixed supervisor clock make decisions exactly comparable."""
    import time
    from types import SimpleNamespace

    import orch.supervisor as supervisor

    run_agent = supervisor.run_agent
    settle = supervisor.Supervisor._settle
    released = asyncio.Event()

    async def controlled(*args, **kwargs):
        if "Your task (c1:" in args[2]:
            await released.wait()
        result = await run_agent(*args, **kwargs)
        result.wall_ms = 100
        return result

    def settled(self, task, slot, result):
        settle(self, task, slot, result)
        if task.key == "side":
            released.set()

    monkeypatch.setattr(supervisor, "run_agent", controlled)
    monkeypatch.setattr(supervisor.Supervisor, "_settle", settled)
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(time=lambda: 1_800_000_000.0,
                                                          strftime=time.strftime))
    return released.clear
