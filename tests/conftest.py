from pathlib import Path

import pytest

from orch.config import Config
from orch.profiles import AgentProfile
from orch.store import Store

FAKES = Path(__file__).parent / "fakes"
CLAUDE = AgentProfile("claude")
CODEX = AgentProfile("codex")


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
