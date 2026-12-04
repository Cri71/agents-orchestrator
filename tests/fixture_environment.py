"""Process defaults for repository fixtures and standalone test measurements."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

EVIDENCE_ENV = ("ORCH_EVIDENCE_ARCHIVE", "ORCH_EVIDENCE_DB")


def isolate_fixture_environment(cleanup):
    """Keep implicit CLI destinations and shell startup files inside this process's fixture home."""
    home = TemporaryDirectory(prefix="orch-fixture-home-")
    cleanup(home.cleanup)
    root = Path(home.name)
    overrides = {
        **dict.fromkeys((*EVIDENCE_ENV, "BASH_ENV", "ENV")),
        "HOME": str(root),
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "ORCH_DB": str(root / "execution.db"),
        "CODEX_HOME": str(root / "codex"),
        "GIT_AUTHOR_NAME": "Orch Fixture",
        "GIT_AUTHOR_EMAIL": "orch-fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Orch Fixture",
        "GIT_COMMITTER_EMAIL": "orch-fixture@example.invalid",
    }
    previous = {key: os.environ.get(key) for key in overrides}

    def set_values(values):
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    cleanup(lambda: set_values(previous))
    set_values(overrides)
