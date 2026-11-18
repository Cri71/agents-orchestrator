"""Registry CLI isolation and unchanged legacy profile execution."""

import json
import os
import subprocess
import sys

import pytest

from orch import cli, registry
from orch.store import SCHEMA_VERSION, Store


def test_registry_commands_never_open_database(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("registry command attempted database or model access")

    monkeypatch.setattr(cli, "Store", forbidden)
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", forbidden)
    db = tmp_path / "never-created" / "production.db"
    monkeypatch.setenv("ORCH_DB", str(db))
    snapshot = tmp_path / "imported.json"
    commands = [
        (["list"], 0),
        (["list", "--json"], 0),
        (["show", "openai/gpt-5-codex"], 0),
        (["show", "missing/no-model"], 2),
        (["validate", str(registry.SHIPPED)], 0),
        (["validate", str(tmp_path / "missing")], 2),
        (["import", str(registry.SHIPPED), "--output", str(snapshot)], 0),
        (["import", str(registry.SHIPPED), "--output", str(snapshot)], 2),
        (["list", "--registry", str(snapshot)], 0),
        (["show", "openai/gpt-5-codex", "--registry", str(snapshot)], 0),
    ]
    for args, expected in commands:
        assert cli.main(["--db", str(db), "models", *args]) == expected
        capsys.readouterr()
    assert not db.parent.exists()


def test_cli_show_includes_provenance_and_unknowns(capsys):
    assert cli.main(["models", "show", "openai/gpt-5-codex"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["model"]["version"] is None
    assert data["model"]["backends"]["codex"] is None
    assert data["sources"][0]["reference"].startswith("https://developers.openai.com/")
    assert data["model"]["pricing"][0]["kind"] == "api_list"
    assert len(data["content_hash"]) == 64


def test_cli_json_list_and_validation(capsys):
    assert cli.main(["models", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == registry.load().as_dict()
    assert cli.main(["models", "validate", str(registry.SHIPPED)]) == 0
    assert "Valid registry format 1: 2 models; sha256" in capsys.readouterr().out


def test_list_preserves_literal_model_identifier(tmp_path, capsys):
    data = registry.load().as_dict()
    data["models"][0]["model_id"] = "[red]test[/red]"
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps(data))
    assert cli.main(["models", "list", "--registry", str(path)]) == 0
    assert "[red]test[/red]" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["models"], ["models", "import", "source.json"],
                                  ["models", "show"], ["models", "unknown"]])
def test_registry_usage_errors_before_database(args, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("opened Store")

    monkeypatch.setattr(cli, "Store", forbidden)
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2


def test_malformed_cli_update_leaves_destination_unchanged(tmp_path, capsys):
    source = tmp_path / "bad.json"
    source.write_text('{"format_version":2}')
    policy = tmp_path / "policy.toml"
    before = b'preferred_model = "keep"\n'
    policy.write_bytes(before)
    assert cli.main(["models", "import", str(source), "--output", str(policy)]) == 2
    assert policy.read_bytes() == before
    assert "orch models:" in capsys.readouterr().err


def test_subprocess_cli_smoke(tmp_path):
    db = tmp_path / "absent" / "db.sqlite"
    env = {**os.environ, "ORCH_DB": str(db), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, "-m", "orch.cli", "models", "list", "--json"],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["format_version"] == 1
    result = subprocess.run([sys.executable, "-m", "orch.cli", "models", "show",
                             "missing/model"], env=env, capture_output=True, text=True)
    assert result.returncode == 2
    assert "model not found" in result.stderr
    assert "Traceback" not in result.stderr
    assert not db.parent.exists()


def test_existing_cli_execution_does_not_consult_registry(cfg, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("legacy execution consulted registry")

    monkeypatch.setattr(registry, "load", forbidden)
    monkeypatch.setenv("ORCH_CODEX_BIN", cfg.codex_bin)
    code = cli.main(["--db", str(cfg.db_path), "run", "do a synthetic test", "--no-tui",
                     "-C", str(cfg.cwd), "--topology", "solo", "--no-review",
                     "-a", "codex:explicit-test:high", "--planner", "codex:planner-test:medium",
                     "--predictions", "off"])
    assert code == 0
    store = Store(cfg.db_path)
    try:
        assert store.schema_version() == SCHEMA_VERSION == 4
        attempts = store.attempts(store.runs(1)[0]["id"])
        assert [(a["role"], a["backend"], a["model"], a["effort"]) for a in attempts] == [
            ("planner", "codex", "planner-test", "medium"),
            ("worker", "codex", "explicit-test", "high"),
        ]
    finally:
        store.close()
