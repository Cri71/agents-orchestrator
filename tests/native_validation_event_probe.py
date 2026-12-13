"""Trace pinned native events against a deterministic loopback Responses fixture.

Run with the installed wheel: python -I tests/native_validation_event_probe.py CODEX BUNDLE SHA256
The child namespace has no external network route, real HOME, or authentication files.
"""

import hashlib
import json
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

COMMAND = "/orch-public-validation/bin/orch-validate"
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


def run_fixture(workspace, expected_exit):
    for mode in ("direct", "code_mode"):
        home = Path("/fixture") / mode
        home.mkdir()
        with ThreadingHTTPServer(("127.0.0.1", 0), Responses) as server:
            server.calls = 0
            server.code_mode = mode == "code_mode"
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                result = subprocess.run(
                    ["/codex/bin/codex", "exec", "--json", "-C", workspace, "-m", "gpt-5.4",
                     "-c", f'openai_base_url="http://127.0.0.1:{server.server_port}/v1"',
                     "-c", "analytics.enabled=false", "-c", "features.shell_tool=true",
                     "-c", "features.unified_exec=true", "-c", f"features.code_mode={str(server.code_mode).lower()}",
                     "-c", 'default_permissions="orch"',
                     "-c", 'permissions.orch.filesystem={":minimal"="read",":workspace_roots"="read",'
                     '"/orch-public-validation"="read","/orch-public-scratch"="write",'
                     '"/codex/bin/codex"="read"}',
                     "-c", 'shell_environment_policy.set={PATH="/orch-public-validation/bin:/usr/bin:/bin"}',
                     "fixture only"],
                    env={"PATH": "/usr/bin:/bin", "SHELL": "/bin/bash", "HOME": str(home),
                         "CODEX_HOME": str(home), "CODEX_API_KEY": "fixture", "TOKIO_WORKER_THREADS": "2"},
                    capture_output=True, text=True, timeout=75, check=False)
            finally:
                server.shutdown()
                worker.join()
            assert result.returncode == 0 and server.calls == len(CASES) + 1, (mode, result.returncode, server.calls)
        completed = 0
        for line in result.stdout.splitlines():
            event = json.loads(line)
            item = event.get("item", {})
            if item.get("type") == "command_execution":
                if event["type"] == "item.completed":
                    if completed < len(CASES) - 1:
                        marker = "1 failed" if expected_exit == "1" else "1 passed"
                        assert marker in item.get("aggregated_output", ""), (mode, "pytest summary missing")
                    completed += 1
                print(json.dumps({"mode": mode, "event": event["type"], "item": {
                    key: item.get(key) for key in ("type", "id", "command", "status", "exit_code")}}))


def main(binary, bundle, digest, expected_exit="1"):
    # The system Python fixture-server path only has the standard library.
    from orch.codex_capability import CONTRACTS  # noqa: PLC0415
    from orch.public_validation import (  # noqa: PLC0415
        CommandEvents,
        Runtime,
        Selection,
        matches_command,
    )

    assert expected_exit in ("0", "1")
    binary = Path(binary).resolve(strict=True)
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == CONTRACTS["0.174.0"].binary_sha256
    with tempfile.TemporaryDirectory(prefix="orch-native-events-", dir="/tmp") as directory:
        root = Path(directory)
        project = root / "project"
        project.mkdir(mode=0o700)
        subprocess.run(["/usr/bin/git", "init", "-q", str(project)], check=True)
        (project / "test_public.py").write_text(f"def test_fixture():\n    assert {expected_exit} == 0\n")
        fixture = root / "fixture"
        fixture.mkdir(mode=0o700)
        runtime = Runtime.inspect(Selection(Path(bundle), digest, ("test_public.py",)), project)
        with runtime.mounts(project) as mounts:
            output = subprocess.check_output(
                ["/usr/bin/bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent",
                 "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                 "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                 "--ro-bind", str(binary.parents[1]), "/codex", "--ro-bind", str(project), str(project),
                 "--ro-bind", str(Path(__file__).resolve()), "/probe.py", "--bind", str(fixture), "/fixture",
                 *mounts, "--clearenv", "/usr/bin/python3", "-BI", "/probe.py", "--fixture-server", str(project), expected_exit],
                text=True, timeout=170, env={})
        rows = [json.loads(line) for line in output.splitlines()]
        for mode in ("direct", "code_mode"):
            items = [row for row in rows if row["mode"] == mode]
            assert len(items) == len(CASES) * 2, (mode, items)
            rec = CommandEvents()
            for index, (command, _, approved) in enumerate(CASES):
                began, ended = items[index * 2:index * 2 + 2]
                first, last = began["item"], ended["item"]
                assert first["id"] == last["id"] and first["command"] == last["command"]
                if approved:
                    assert last["exit_code"] == int(expected_exit) and matches_command(first["command"], command), (mode, last)
                rec.observe(began["event"], first)
                rec.observe(ended["event"], last)
                print(json.dumps(began))
                print(json.dumps(ended))
            record = rec.record(runtime, project, role="reviewer", run_id=1, attempt_id=1, terminal="ok", valid=True)
            assert [entry["exit_code"] for entry in record["commands"]] == [int(expected_exit)] * 3, record


if __name__ == "__main__":
    if sys.argv[1] == "--fixture-server":
        run_fixture(*sys.argv[2:])
    else:
        main(*sys.argv[1:])
