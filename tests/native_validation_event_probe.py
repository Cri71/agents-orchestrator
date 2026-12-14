"""Trace pinned native events against a deterministic loopback Responses fixture.

Run with the installed wheel: python -I tests/native_validation_event_probe.py CODEX BUNDLE SHA256 [EXIT [OBSERVER [routine|worker]]]
With a compiled host observer, EXIT may also be 137 or sig9. Both must produce a native 137.
The child namespace has no external network route, real HOME, or authentication files.
"""

import hashlib
import json
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

COMMAND = "/orch-public-validation/bin/orch-validate"
INSPECT = "/usr/bin/git diff --no-ext-diff --no-textconv HEAD -- candidate.py"
WORKER = "/usr/bin/git show HEAD:candidate.py"
CASES = (
    (COMMAND, {"shell": "/bin/bash"}, True),
    (COMMAND, {"shell": "/usr/bin/bash"}, True),
    (COMMAND, {"shell": "/usr/bin/bash", "login": False}, True),
    (COMMAND + " || true", {}, False),
)


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        index = self.server.calls
        self.server.calls += 1
        rid = f"fixture-{index}"
        if index < len(CASES):
            command, options, _ = CASES[index]
            arguments = json.dumps({"cmd": command, **options})
            if self.server.code_mode:
                item = {"type": "custom_tool_call", "name": "exec",
                        "input": f"text(JSON.stringify(await tools.exec_command({arguments})));"}
            else:
                item = {"type": "function_call", "name": "exec_command", "arguments": arguments}
            if command == "patch":
                patch = "*** Begin Patch\n*** Update File: candidate.py\n@@\n-value = 1\n+value = 2\n*** End Patch"
                item["input"] = "text(await tools.apply_patch(" + json.dumps(patch) + "));"
            item["call_id"] = f"call-{index}"
        else:
            item = {"type": "message", "role": "assistant", "id": "fixture-output",
                    "content": [{"type": "output_text", "text": "fixture done"}]}
        events = [
            {"type": "response.created", "response": {"id": rid}},
            {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {"id": rid, "usage": {
                "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}},
        ]
        data = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def run_fixture(workspace, expected_exit, observed=False):
    editing = CASES[0][0] == WORKER
    permission = "write" if editing else "read"
    for mode in (("code_mode",) if observed else ("direct", "code_mode")):
        home = Path(workspace).parent / "fixture" / mode
        home.mkdir()
        with ThreadingHTTPServer(("127.0.0.1", 0), Responses) as server:
            server.calls = 0
            server.code_mode = mode == "code_mode"
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                result = subprocess.run(
                    ["/codex/bin/codex", "exec", "--json", "-C", workspace, "-m",
                     "gpt-6-luna" if CASES[0][0] in (WORKER, INSPECT) else "gpt-5.4",
                     "-c", f'openai_base_url="http://127.0.0.1:{server.server_port}/v1"',
                     "-c", 'model_reasoning_effort="high"', "-c", 'approval_policy="never"',
                     "-c", "analytics.enabled=false", "-c", "features.shell_tool=true",
                     "-c", "features.unified_exec=true", "-c", f"features.code_mode={str(server.code_mode).lower()}",
                     "-c", 'default_permissions="orch"',
                     "-c", 'permissions.orch.filesystem={":minimal"="read",":workspace_roots"="' + permission + '",'
                     '"/orch-public-validation"="read","/orch-public-scratch"="write",'
                     '"/codex/bin/codex"="read","/proc"="deny"}',
                     "-c", 'shell_environment_policy.set={PATH="/orch-public-validation/bin:/usr/bin:/bin"}',
                     "fixture only"],
                    env={"PATH": "/usr/bin:/bin", "SHELL": "/bin/bash", "HOME": str(home),
                         "CODEX_HOME": str(home), "CODEX_API_KEY": "fixture", "TOKIO_WORKER_THREADS": "2"},
                    capture_output=True, text=True, timeout=75, check=False)
            finally:
                server.shutdown()
                worker.join()
            assert result.returncode == 0 and server.calls == len(CASES) + 1, (mode, result.returncode, server.calls)
        root = None
        edited = False
        for line in result.stdout.splitlines():
            event = json.loads(line)
            if event["type"] == "thread.started":
                assert root is None
                root = event["thread_id"]
            item = event.get("item", {})
            if item.get("type") == "file_change":
                assert editing and item["changes"] == [{"path": str(Path(workspace) / "candidate.py"), "kind": "update"}]
                edited = item["status"] == "completed"
                print(json.dumps({"change": event}))
            if item.get("type") == "command_execution":
                assert root and all(row.get("thread_id", root) == root for row in (event, item))
                if event["type"] == "item.completed":
                    if expected_exit in ("0", "1") and item.get("command", "").endswith(COMMAND):
                        marker = "1 failed" if expected_exit == "1" or (editing and not edited) else "1 passed"
                        assert marker in item.get("aggregated_output", ""), (mode, "pytest summary missing")
                print(json.dumps({"mode": mode, **({"root": root} if observed else {}), "event": event["type"], "item": {
                    key: item.get(key) for key in ("type", "id", "command", "status", "exit_code", "aggregated_output")}}))


def prepare_project(project, expected_exit, signal_test, routine):
    project.mkdir(mode=0o700)
    subprocess.run(["/usr/bin/git", "init", "-q", str(project)], check=True)
    source = f"def test_fixture():\n    assert {expected_exit} == 0\n"
    if expected_exit == "137":
        action = "os.kill(os.getpid(), 9)" if signal_test else "os._exit(137)"
        source = f"import os\n{action}\n"
    if routine:
        (project / "candidate.py").write_text("value = 1\n")
        subprocess.run(["/usr/bin/git", "add", "candidate.py"], cwd=project, check=True)
        subprocess.run(["/usr/bin/git", "-c", "user.email=fixture@invalid", "-c", "user.name=Fixture",
                        "commit", "-qm", "fixture"], cwd=project, check=True)
        if CASES[0][0] != WORKER:
            (project / "candidate.py").write_text("value = 2\n")
        source = "from candidate import value\ndef test_fixture():\n    assert value == 2\n"
    (project / "test_public.py").write_text(source)
    return source


def main(binary, bundle, digest, expected_exit="1", observer=None):
    # The system Python fixture-server path only has the standard library.
    from orch.codex_capability import _configuration, inspect
    from orch.config import Config
    from orch.profiles import AgentProfile  # noqa: PLC0415
    from orch.public_validation import (  # noqa: PLC0415
        CommandEvents,
        Runtime,
        Selection,
        matches_command,
        _source,
    )

    assert expected_exit in ("0", "1") or (observer and expected_exit in ("137", "sig9"))
    editing = CASES[0][0] == WORKER
    routine = editing or CASES[0][0] == INSPECT
    signal_test = expected_exit == "sig9"
    expected_exit = "137" if signal_test else expected_exit
    binary = Path(binary).resolve(strict=True)
    capability = inspect(Config(codex_bin=str(binary)))
    assert capability.reason == "supported" and capability.contract.code_mode_host_sha256
    assert capability.binary_sha256 == hashlib.sha256(binary.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="orch-native-events-", dir="/tmp") as directory:
        root = Path(directory)
        project = root / "project"
        source = prepare_project(project, expected_exit, signal_test, routine)
        fixture = root / "fixture"
        fixture.mkdir(mode=0o700)
        runtime = Runtime.inspect(Selection(Path(bundle), digest, ("test_public.py",)), project)
        rec = CommandEvents()
        with runtime.mounts(project) as mounts:
            argv = ["/usr/bin/bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent",
                 "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                 "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                 "--ro-bind", str(binary.parents[1]), "/codex", "--bind" if editing else "--ro-bind", str(project), str(project),
                 "--ro-bind", str(Path(__file__).resolve()), "/probe.py", "--bind", str(fixture), str(fixture),
                 *mounts, "--clearenv", "/usr/bin/python3", "-BI", "/probe.py", "--fixture-server", str(project), expected_exit]
            launch = nullcontext(argv)
            if observer:
                argv.append("--worker" if editing else "--routine" if routine else "--observed")
                artifact = project / ("candidate.py" if routine else "test_public.py")
                options = dict(inspection=CASES[0][0], baseline=editing, approved_source=_source(artifact),
                               fixture_sha256=hashlib.sha256(source.encode()).hexdigest()) if routine else {}
                launch = rec.observed_launch(argv, project, observer=Path(observer).resolve(), artifact=artifact,
                                             log=root / "kernel.log", **options)
            with launch as command:
                output = subprocess.check_output(command, text=True, timeout=170, env={})
        rows = [json.loads(line) for line in output.splitlines()]
        if editing:
            assert [row["change"]["item"]["status"] for row in rows if "change" in row] == ["in_progress", "completed"]
            assert "change" in rows[4] and "change" in rows[5]
            rows = [row for row in rows if "change" not in row]
        commands = [case for case in CASES if case[0] != "patch"]
        for mode in (("code_mode",) if observer else ("direct", "code_mode")):
            items = [row for row in rows if row["mode"] == mode]
            assert len(items) == len(commands) * 2, (mode, items)
            if not observer:
                rec = CommandEvents()
            for index, (command, _, approved) in enumerate(commands):
                began, ended = items[index * 2:index * 2 + 2]
                first, last = began["item"], ended["item"]
                assert first["id"] == last["id"] and first["command"] == last["command"]
                if approved:
                    expected = 1 if editing and index == 1 else int(expected_exit)
                    assert last["exit_code"] == expected and matches_command(first["command"], command), (mode, last)
                rec.observe(began["event"], first)
                rec.observe(ended["event"], last)
                first.pop("aggregated_output", None)
                last.pop("aggregated_output", None)
                print(json.dumps(began))
                print(json.dumps(ended))
            root, = {row.get("root") for row in items}
            record = rec.record(runtime, project, role="worker" if editing else "reviewer",
                                task_id=1 if editing else None, run_id=1, attempt_id=1, terminal="ok", valid=True,
                                root_session_id=root, workspace_id=runtime.workspace_stamp)
            if routine:
                profile = AgentProfile("codex", "gpt-6-luna", "high")
                checks = {}
                local_config, rollout_sha = _configuration(
                    project, root, capability.version, profile, home=fixture / mode,
                    deny_paths=(Path("/proc"),), sandbox_executable=Path("/codex/bin/codex"),
                    workspace_read_only=not editing, validation=True, checks=checks)
                print(json.dumps({"local_configuration": local_config, "rollout_sha256": rollout_sha}))
            if observer:
                cause = "signal" if signal_test else "exit"
                assert all(entry["termination"] == cause for entry in record["commands"]), record
                print(json.dumps({"mode": mode, "root": root, "case": "sig9" if signal_test else expected_exit,
                                  "commands": record["commands"], "runtime": record["runtime"]}))
            codes = [1, 0] if editing else [int(expected_exit)] * (1 if routine else 3)
            assert [entry["exit_code"] for entry in record["commands"]] == codes, record


if __name__ == "__main__":
    # Run the observer on a separate exact-command-only stream. The compound
    # control in the default probe executes a fourth, unapproved validator.
    worker_cases = ((WORKER, {}, False), CASES[1], ("patch", {}, False), CASES[1])
    if sys.argv[1] == "--fixture-server":
        if sys.argv[-1] == "--worker":
            CASES = worker_cases
        elif sys.argv[-1] == "--routine":
            CASES = ((INSPECT, {}, False), CASES[1])
        elif sys.argv[-1] == "--observed":
            CASES = CASES[:3]
        run_fixture(sys.argv[2], sys.argv[3], sys.argv[-1] in ("--observed", "--routine", "--worker"))
    else:
        binary, bundle, digest, *options = sys.argv[1:]
        if options[2:]:
            role = options.pop()
            assert role in ("worker", "routine")
            CASES = worker_cases if role == "worker" else ((INSPECT, {}, False), CASES[1])
        elif options[1:]:
            CASES = CASES[:3]
        main(binary, bundle, digest, *options)
