"""Hidden check for orch-codex-sandbox-flag. Copied into the result tree only for grading."""
from orch.agents import CodexBackend
from orch.config import Config
from orch.profiles import AgentProfile


def sandbox(args):
    for i, a in enumerate(args):
        if a in ("--sandbox", "-s"):
            return args[i + 1]
        if a.startswith("--sandbox="):
            return a.split("=", 1)[1]
    return None


def command(**cfg):
    return CodexBackend(Config(codex_args=[], **cfg)).command("do it", AgentProfile("codex"))


def test_edit_mode_keeps_the_workspace_write_sandbox_without_full_auto():
    args = command()
    assert "--full-auto" not in args
    assert sandbox(args) == "workspace-write"
    assert not any("network_access=true" in a for a in args)


def test_commands_mode_adds_network_access():
    args = command(permissions="commands")
    assert "--full-auto" not in args
    assert sandbox(args) == "workspace-write"
    assert any("sandbox_workspace_write.network_access=true" in a for a in args)
