"""Call-free ordinary WSL probe against a reviewed local Codex binary.

Run with the installed (or current source) Orch and pytest available:
    python tests/native_codex_transport_probe.py /absolute/path/to/codex
No saved login or provider endpoint is used.
"""

import hashlib
import os
import socket
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from pytest import MonkeyPatch
from test_provider_transport import upstream

from orch.codex_account import Account
from orch.codex_capability import inspect
from orch.config import Config
from orch.codex_hardened import ClosedParent
from orch.codex_rules import _filesystem, hardened_tool_environment
from orch.live_routing import _executable_identity
from orch.provider_transport import Policy
from orch.public_validation import Runtime, Selection

PARENT_PROBE = """
import os, socket, ssl, sys
from pathlib import Path
from urllib.parse import urlsplit

login, cert, endpoint, protected, host_port, inherited, code_mode_host, *argv = sys.argv[1:]
assert Path(login).read_text() == 'simulated login'
assert Path(code_mode_host).is_file() and os.access(code_mode_host, os.X_OK)
assert not os.access(code_mode_host, os.W_OK)
assert not Path(code_mode_host).with_name("codex-exec-server").exists()
assert not Path(protected).exists()
for fd in os.listdir('/proc/self/fd'):
    try:
        target = os.readlink(f'/proc/self/fd/{fd}')
    except FileNotFoundError:
        continue
    assert 'memfd:orch-code-mode-host' not in target
try:
    os.fstat(int(inherited))
except OSError:
    pass
else:
    raise AssertionError('parent inherited protected descriptor')
proxy = urlsplit(os.environ['HTTPS_PROXY'])
with socket.socket() as canary:
    canary.settimeout(.5)
    assert canary.connect_ex(('127.0.0.1', int(host_port))) != 0
with socket.create_connection((proxy.hostname, proxy.port), timeout=3) as raw:
    raw.sendall(b'CONNECT fixture.invalid:443 HTTP/1.1\\r\\n\\r\\n')
    with raw.makefile('rb') as response:
        assert response.readline(256).startswith(b'HTTP/1.1 200')
        assert response.readline(256) == b'\\r\\n'
    with ssl.create_default_context(cadata=cert).wrap_socket(raw, server_hostname='fixture.invalid') as peer:
        peer.sendall(b'GET /health HTTP/1.1\\r\\nHost: fixture.invalid\\r\\n\\r\\n')
        with peer.makefile('rb') as response:
            assert response.readline(256).startswith(b'HTTP/1.1 200')
            assert response.readline(256) == b'Content-Length: 2\\r\\n'
            assert response.readline(256) == b'\\r\\n'
            assert response.read(2) == b'OK'
argv.extend((login, endpoint, str(proxy.port), protected, inherited, code_mode_host))
os.execv(argv[0], argv)
"""

TOOL_PROBE = """
import os, socket, subprocess, sys
from pathlib import Path

mode, validation, login, endpoint, port, protected, inherited, code_mode_host = sys.argv[1:]
try:
    os.fstat(int(inherited))
except OSError:
    pass
else:
    raise AssertionError('candidate inherited protected descriptor')
for path in (login, endpoint, protected, code_mode_host):
    assert not Path(path).exists(), path
assert 'HTTPS_PROXY' not in os.environ
assert os.environ['PYTHONDONTWRITEBYTECODE'] == '1'
for family, address in ((socket.AF_UNIX, endpoint), (socket.AF_INET, ('127.0.0.1', int(port)))):
    try:
        with socket.socket(family) as client:
            client.settimeout(.5)
            client.connect(address)
    except OSError:
        pass
    else:
        raise AssertionError('candidate reached transport')
subprocess.run(['/usr/bin/git', 'status', '--porcelain'], check=True)
subprocess.run(['/usr/bin/git', 'diff', '--no-ext-diff', '--no-textconv'], check=True)
subprocess.run(['/usr/bin/python3', '-c', 'import sys; sys.path.append("."); import module; assert module.VALUE == 1'], check=True)
path = Path('artifact.txt')
if mode == 'read':
    assert path.read_text() == 'worker artifact'
    try:
        path.write_text('reviewer mutation')
    except OSError:
        pass
    else:
        raise AssertionError('reviewer was able to write')
else:
    path.write_text('worker artifact')
    subprocess.run(['/bin/bash', '-c', '/usr/bin/printf "%s\\n" "ORCH_VERIFY_0123456789abcdef0123456789abcdef" > orch-verification.txt'],
                   check=True)
if validation == "enabled":
    import asyncio, shutil, sqlite3, tempfile, time
    scratch = Path(os.environ['TMPDIR'])
    assert scratch == Path('/orch-public-scratch')
    storage = os.statvfs(scratch)
    assert 0 < storage.f_blocks * storage.f_frsize <= 128 * 1024 * 1024
    assert shutil.which('python') == '/orch-public-validation/bin/python'
    assert shutil.which('python3') == '/orch-public-validation/bin/python3'
    assert not os.access('/orch-public-validation/bin/orch-validate', os.W_OK)
    canary = scratch / 'prior-invocation'
    assert not canary.exists()
    canary.write_text('private role scratch')
    with tempfile.TemporaryDirectory() as directory:
        assert Path(directory).is_relative_to(scratch)
        with sqlite3.connect(Path(directory) / 'fixture.sqlite') as db:
            assert db.execute('SELECT 42').fetchone() == (42,)
    for cmd in (['python', '-c', 'import pytest, jsonschema, rich, textual, rpds'],
                ['pytest', '--version'], ['python', '-m', 'pytest', '--version']):
        start = time.monotonic()
        subprocess.run(cmd, check=True, timeout=10)
        print('native validation startup', mode, cmd[0], round((time.monotonic() - start) * 1000))
    asyncio.run(asyncio.sleep(0))
    result = subprocess.run(['/orch-public-validation/bin/orch-validate'], timeout=10)
    assert result.returncode == (0 if mode == 'write' else 1), result.returncode
print('native boundary passed')
"""


def probe(binary, validation_bundle=None):
    capability = inspect(Config(codex_bin=str(binary)))
    assert capability.reason == "supported", capability.reason
    parent = ClosedParent.inspect(binary, contract=capability.contract,
                                  transport=Policy((("fixture.invalid", "1.1.1.1"),)))
    print(f"runtime {parent.runtime}, binary {parent.executable_identity[1]}, "
          f"Code Mode host {parent.code_mode_host_identity[1]}, bwrap {parent.helper_identity[1]}")
    with TemporaryDirectory(prefix="orch-native-probe-", dir="/tmp") as temp, MonkeyPatch.context() as patch:
        base = Path(temp)
        workspace = base / "project"
        workspace.mkdir(mode=0o700)
        subprocess.run(["/usr/bin/git", "init", "-q", str(workspace)], check=True, timeout=5)
        (workspace / "module.py").write_text("VALUE = 1\n")
        if validation_bundle:
            (workspace / "test_public.py").write_text(
                "import asyncio\nimport pytest\nfrom pathlib import Path\n"
                "@pytest.mark.asyncio\nasync def test_public():\n"
                "    await asyncio.sleep(0)\n"
                "    assert Path('artifact.txt').read_text() == 'worker artifact'\n")
            selection = Selection(validation_bundle, hashlib.sha256(validation_bundle.read_bytes()).hexdigest(),
                                  ("test_public.py",))
            parent = replace(parent, validation=Runtime.inspect(selection, workspace))
        saved_login = base / "simulated-login"
        saved_login.write_text("simulated login")
        saved_login.chmod(0o600)
        protected = base / "independent-check"
        protected.write_text("protected canary")
        account = Account("subscription", "fixture", source=saved_login,
                          stamp=_executable_identity(saved_login.stat()))
        with (upstream(base, patch) as (_, requests), closing(socket.socket()) as host_canary,
              protected.open("rb") as descriptor):
            host_canary.bind(("127.0.0.1", 0))
            host_canary.listen()
            os.set_inheritable(descriptor.fileno(), True)
            cert = (base / "cert.pem").read_text()
            for mode in ("write", "read"):
                with TemporaryDirectory(prefix="runtime-", dir=base) as run:
                    runtime = Path(run)
                    (runtime / "codex").mkdir()
                    enabled = parent.validation is not None
                    if enabled and mode == "read":
                        (workspace / "test_public.py").write_text("def test_public(): assert False\n")
                    fs = _filesystem(runtime, account, binary, read_only=mode == "read", validation=enabled)
                    cmd = [str(binary), "sandbox", "-C", str(workspace), "-P", "orch",
                           "-c", f"permissions.orch.filesystem={fs}",
                           "-c", 'shell_environment_policy.inherit="none"',
                           "-c", hardened_tool_environment(validation=enabled),
                           "--", "/usr/bin/python3", "-B", "-c", TOOL_PROBE, mode,
                           "enabled" if enabled else "disabled"]
                    with parent.command(cmd, workspace, runtime, account, read_only=mode == "read",
                                        validation=enabled) as (argv, fds):
                        # A trusted fixture checks the relay inside the same parent namespace,
                        # then execs the pinned Codex with no inherited fixture descriptors.
                        start = argv.index(str(binary), argv.index("--"))
                        argv[start:start] = ["/usr/bin/python3", "-I", "-c", PARENT_PROBE,
                                             str(runtime / "codex/auth.json"), cert, str(runtime / "p.sock"),
                                             str(protected), str(host_canary.getsockname()[1]),
                                             str(descriptor.fileno()), str(parent.code_mode_host)]
                        result = subprocess.run(argv, env={}, pass_fds=fds, capture_output=True,
                                                text=True, timeout=15, check=False)
                    assert result.returncode == 0 and "native boundary passed" in result.stdout, (result.stdout, result.stderr)
                    assert not (runtime / "p.sock").exists()
                    if enabled:
                        print("\n".join(line for line in result.stdout.splitlines()
                                        if line.startswith("native validation startup")))
            assert requests == ["1.1.1.1"] * 2
        assert saved_login.read_text() == "simulated login" and protected.read_text() == "protected canary"
        assert (workspace / "orch-verification.txt").read_bytes() == b"ORCH_VERIFY_0123456789abcdef0123456789abcdef\n"
        expected = {".git", "module.py", "artifact.txt", "orch-verification.txt"}
        if validation_bundle:
            expected.add("test_public.py")
        assert {p.name for p in workspace.iterdir()} == expected
        print("pinned Codex native Worker and read-only Reviewer, parent TLS and candidate transport denial passed")


if __name__ == "__main__":
    probe(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
