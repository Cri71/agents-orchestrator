"""Regressions use canaries even when the parent shell has real destinations."""

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from fixture_environment import EVIDENCE_ENV

import orch
from orch import evidence_collection, evidence_db
from orch.evidence_archive import Archive
from orch.store import Store

TESTS = Path(__file__).resolve().parent
CLI = [sys.executable, "-c", "from orch.cli import main; raise SystemExit(main())"]
RUN = ["run", "--topology", "solo", "--workspace", "shared", "--no-review", "--no-tui", "fixture"]
CHILD = """
import json
import os
import signal
import subprocess
import time
from pathlib import Path

def test_fixture():
    keys = ("ORCH_EVIDENCE_ARCHIVE", "ORCH_EVIDENCE_DB")
    assert not any(key in os.environ for key in (*keys, "BASH_ENV", "ENV"))
    assert not (Path.home() / "parent-home-marker").exists()
    argv = json.loads(os.environ["ORCH_FIXTURE_ARGV"])
    mode = os.environ.get("ORCH_FIXTURE_EXIT")
    if mode == "cancel":
        with subprocess.Popen(argv) as proc:
            try:
                deadline = time.monotonic() + 10
                while not Path("worker-ready").exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                assert Path("worker-ready").exists()
                proc.send_signal(signal.SIGINT)
                assert proc.wait(timeout=10) == 130
            finally:
                if proc.poll() is None:
                    proc.kill()
    else:
        subprocess.run(argv, check=True, timeout=20)
    assert json.loads(Path("agent-env.json").read_text()) == [False, False]
    if mode == "fail":
        raise AssertionError("intentional fixture failure")
    if mode == "interrupt":
        raise KeyboardInterrupt("intentional fixture interruption")
"""


@pytest.fixture
def canary(tmp_path):
    archive, database = tmp_path / "inherited-archive", tmp_path / "inherited.db"
    with Archive(archive, initialize="observational"):
        pass
    Store(database).close()
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / "parent-home-marker").touch()
    startup = parent / ".bash_env"
    startup.write_text(f'export ORCH_EVIDENCE_ARCHIVE="{archive}" ORCH_EVIDENCE_DB="{database}"\n')
    env = {**os.environ, "HOME": str(parent), "BASH_ENV": str(startup), "ENV": str(startup),
           "ORCH_DB": str(tmp_path / "inherited-execution.db"),
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONPATH": str(Path(orch.__file__).resolve().parents[1]),
           **dict(zip(EVIDENCE_ENV, map(str, (archive, database))))}
    return archive, database, env


def configure_run(directory, env):
    directory.mkdir()
    fake = directory / "claude"
    source = (TESTS / "fakes/fake_claude").read_text()
    probe = '''
with open("agent-env.json", "w") as marker:
    json.dump([key in os.environ for key in ("ORCH_EVIDENCE_ARCHIVE", "ORCH_EVIDENCE_DB")], marker)
if os.environ.get("ORCH_FIXTURE_EXIT") == "cancel" and "Your task (" in sys.argv[sys.argv.index("-p") + 1]:
    open("worker-ready", "w").close()
    time.sleep(4)
'''
    fake.write_text(source.replace('prompt = sys.argv', probe + 'prompt = sys.argv', 1))
    fake.chmod(0o700)
    return {**env, "ORCH_CLAUDE_BIN": str(fake)}


def fixture_rows(archive, database):
    with Archive(archive) as source, closing(Store(database, read_only=True)) as target:
        return source.names(), list(evidence_db.validated_records(target.conn))


def test_disposable_reproduction_of_inherited_publication(canary, tmp_path):
    archive, database, env = canary
    directory = tmp_path / "raw"
    env = configure_run(directory, env)
    subprocess.run([*CLI, "--db", str(directory / "execution.db"), *RUN], cwd=directory, env=env,
                   check=True, capture_output=True, timeout=25)
    assert json.loads((directory / "agent-env.json").read_text()) == [True, True]
    names, [(doc, labels)] = fixture_rows(archive, database)
    assert len(names) == 2
    assert doc["provenance"] == "observational" and not doc["requested"] and not labels
    assert not evidence_collection.prepare_pairs([(doc, None)])["rows"]


def test_pytest_configure_blocks_inherited_evidence_in_child_runs(canary, tmp_path):
    archive, database, env = canary

    def run(name, code):
        directory = tmp_path / name
        clean = configure_run(directory, env)
        for file in ("conftest.py", "fixture_environment.py"):
            shutil.copyfile(TESTS / file, directory / file)
        (directory / "test_child.py").write_text(CHILD)
        argv = [*CLI, *RUN]
        if name == "explicit":
            target, dest = tmp_path / "explicit.db", tmp_path / "explicit-archive"
            Store(target).close()
            with Archive(dest, initialize="synthetic"):
                pass
            argv[-1:-1] = ["--evidence-archive", str(dest), "--evidence-db", str(target)]
        clean.update(ORCH_FIXTURE_ARGV=json.dumps(argv), ORCH_FIXTURE_EXIT=name)
        result = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_child.py"], check=False, cwd=directory,
                                env=clean, capture_output=True, text=True, timeout=35)
        assert result.returncode == code, result.stdout + result.stderr
        if name in ("fail", "interrupt"):
            assert "intentional fixture" in result.stdout
        if name == "explicit":
            _, [(doc, labels)] = fixture_rows(dest, target)
            assert doc["provenance"] == "synthetic" and not labels

    with ThreadPoolExecutor(2) as executor:
        ok = executor.submit(run, "ok", 0)
        fail = executor.submit(run, "fail", 1)
        ok.result()
        fail.result()
    run("interrupt", 2)
    run("cancel", 0)
    run("explicit", 0)
    names, records = fixture_rows(archive, database)
    assert list(names) == ["archive.json"] and not records
    assert not Path(env["ORCH_DB"]).exists()


def test_standalone_exploration_benchmark_leaves_canaries_empty(canary, tmp_path):
    archive, database, env = canary
    result = subprocess.run([sys.executable, str(TESTS / "benchmark_exploration.py"), "--repetitions", "1", "2"],
                            cwd=tmp_path, env=env, check=True, capture_output=True, text=True, timeout=25)
    assert json.loads(result.stdout)["candidates"] == 2
    names, records = fixture_rows(archive, database)
    assert list(names) == ["archive.json"] and not records
