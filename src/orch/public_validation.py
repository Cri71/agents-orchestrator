"""Opt-in public test runtime and scoped observations from the pinned Codex CLI."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from . import cache
from . import isolation, provider_policy, registry, validation_snapshot
from .live_routing import SANDBOX_TEMP_ROOTS, RoutingUnavailable, _executable_identity

RUNTIME = Path("/orch-public-validation")
SCRATCH = Path("/orch-public-scratch")
COMMAND = str(RUNTIME / "bin/orch-validate")
PYTHON = Path("/usr/bin/python3")
GIT = Path("/usr/bin/git")
BASH = Path("/usr/bin/bash")
# /bin is a trusted alias of /usr/bin in the hardened parent.
SHELL_FORMS = ("/bin/bash -lc", "/usr/bin/bash -lc", "/usr/bin/bash -c")
LIMIT = 48 * 1024 * 1024
MAX_ENTRIES = 8192
SCRATCH_LIMIT = 128 * 1024 * 1024
WHEEL_NAME = re.compile(r"([a-zA-Z0-9_]+)-[^/\\]+\.whl")
MAX_RECORDS = 32
MAX_EXECUTOR_BYTES = 16384
EXECUTOR_FIELDS = 14
LINUX_MAX_SIGNAL = 64
MAX_COMMAND_DIAGNOSTIC_LENGTH = 512
TIMEOUT = 120
TIMEOUT_EXIT = 124


@dataclass(frozen=True)
class Selection:
    path: Path
    sha256: str
    tests: tuple[str, ...]

    def __post_init__(self):
        if (not provider_policy.SHA256.fullmatch(self.sha256) or not 1 <= len(self.tests) <= 16
                or len(set(self.tests)) != len(self.tests)
                or any(not re.fullmatch(r"(?:[a-zA-Z0-9_-]+/)*test_[a-zA-Z0-9_-]+\.py", name)
                       for name in self.tests)):
            raise ValueError("public validation needs an exact SHA-256 and distinct relative test_*.py files")

    def read(self, workspace: Path) -> bytes:
        try:
            if (not self.path.is_absolute() or ".." in self.path.parts
                    or any(self.path.is_relative_to(root)
                           for root in (workspace, *SANDBOX_TEMP_ROOTS))):
                raise ValueError
            with (provider_policy._trusted_directory(self.path.parent) as directory,
                  registry._state_file(self.path.name, directory) as stream):
                info = os.fstat(stream.fileno())
                if info.st_mode & 0o077:
                    raise ValueError
                data = stream.read(LIMIT + 1)
                if _executable_identity(os.fstat(stream.fileno())) != _executable_identity(info):
                    raise ValueError
        except (OSError, ValueError, RuntimeError) as exc:
            raise RoutingUnavailable("public_validation_bundle_untrusted") from exc
        if len(data) > LIMIT or hashlib.sha256(data).hexdigest() != self.sha256:
            raise RoutingUnavailable("public_validation_bundle_digest_mismatch")
        return data

    def check_tests(self, workspace):
        for name in self.tests:
            path = workspace / name
            if not path.is_file() or path.resolve() != path:
                raise RoutingUnavailable("public_validation_test_unavailable")


def _system_digest(path: Path) -> str:
    try:
        target = path.resolve(strict=True)
        isolation._system_path(target)
        with target.open("rb") as stream:
            digest = hashlib.sha256()
            while data := stream.read(1024 * 1024):
                digest.update(data)
            return digest.hexdigest()
    except (OSError, isolation.IsolationUnavailable) as exc:
        raise RoutingUnavailable("public_validation_system_tool_untrusted") from exc


def _bash_digest():
    try:
        mode = BASH.lstat().st_mode
    except OSError as exc:
        raise RoutingUnavailable("public_validation_system_tool_untrusted") from exc
    if not stat.S_ISREG(mode) or not mode & 0o111:
        raise RoutingUnavailable("public_validation_system_tool_untrusted")
    return _system_digest(BASH)


def _open(data, python):
    """Inspect the same bytes that will be extracted into the private mount."""
    bundle = zipfile.ZipFile(io.BytesIO(data))
    try:
        entries = bundle.infolist()
        if (len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > LIMIT
                or len({entry.filename for entry in entries}) != len(entries)):
            raise ValueError
        for entry in entries:
            name = PurePosixPath(entry.filename)
            if (entry.is_dir() or str(name) != entry.orig_filename or name.is_absolute()
                    or "\\" in entry.filename or not entry.filename.isprintable()
                    or ".." in name.parts or entry.flag_bits & 1
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                    or (entry.filename != "bundle.json" and (
                        name.parts[0] != "site" or len(name.parts) < 2 or name.suffix == ".pth"
                        or "__pycache__" in name.parts
                        or name.parts[1] in ("sitecustomize.py", "sitecustomize", "usercustomize.py", "usercustomize")))):
                raise ValueError
        manifest = json.loads(bundle.read("bundle.json"), object_pairs_hook=registry._object)
        if (not isinstance(manifest, dict) or manifest.keys() != {"version", "python_sha256", "wheels"} or type(manifest["version"]) is not int
                or manifest["version"] != 1 or manifest["python_sha256"] != python
                or not isinstance(manifest["wheels"], dict) or not manifest["wheels"]
                or any(not WHEEL_NAME.fullmatch(name) or not isinstance(digest, str)
                       or not provider_policy.SHA256.fullmatch(digest)
                       for name, digest in manifest["wheels"].items())
                or not {"site/pytest/__init__.py", "site/pytest_asyncio/plugin.py"}
                <= {entry.filename for entry in entries}):
            raise ValueError
        distributions = {WHEEL_NAME.fullmatch(name)[1].lower().replace("_", "-") for name in manifest["wheels"]}
        if len(distributions) != len(manifest["wheels"]):
            raise ValueError
        return bundle
    except BaseException:
        bundle.close()
        raise


def _implementation(helper=None):
    if helper is None:
        helper = Path(validation_snapshot.__file__).read_bytes()
    return hashlib.sha256(Path(__file__).read_bytes() + b"\0" + helper).hexdigest()


@dataclass(frozen=True)
class Runtime:
    selection: Selection
    workspace: Path
    python: str
    git: str
    implementation: str
    bash: str
    workspace_stamp: tuple[int, int] | None = None

    def matches_workspace(self, workspace):
        try:
            info = workspace.stat()
            return (workspace == self.workspace and workspace.resolve(strict=True) == workspace
                    and (info.st_dev, info.st_ino) == self.workspace_stamp)
        except OSError:
            return False

    @classmethod
    def inspect(cls, selection, workspace):
        python, git = _system_digest(PYTHON), _system_digest(GIT)
        implementation = _implementation()
        info = workspace.stat()
        runtime = cls(selection, workspace, python, git, implementation, _bash_digest(),
                      (info.st_dev, info.st_ino))
        selection.check_tests(workspace)
        with runtime.bundle():
            return runtime

    def binding(self):
        return {"version": 1, "bundle_sha256": self.selection.sha256, "python_sha256": self.python,
                "git_sha256": self.git, "bash_sha256": self.bash, "source_sha256": self.implementation,
                "command": COMMAND, "tests": list(self.selection.tests), "timeout": TIMEOUT,
                "mount": str(RUNTIME), "private_scratch": str(SCRATCH), "scratch_limit_bytes": SCRATCH_LIMIT}

    @contextmanager
    def bundle(self):
        try:
            if (_system_digest(PYTHON) != self.python or _system_digest(GIT) != self.git
                    or _bash_digest() != self.bash
                    or _implementation() != self.implementation):
                raise RoutingUnavailable("public_validation_runtime_changed")
            archive = _open(self.selection.read(self.workspace), self.python)
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
            raise RoutingUnavailable("public_validation_bundle_invalid") from exc
        with archive:
            yield archive

    @contextmanager
    def mounts(self, workspace):
        if not self.matches_workspace(workspace):
            raise RoutingUnavailable("public_validation_workspace_changed")
        if any(workspace.is_relative_to(path) or path.is_relative_to(workspace) for path in (RUNTIME, SCRATCH)):
            raise RoutingUnavailable("public_validation_mount_overlaps_workspace")
        self.selection.check_tests(workspace)
        with (cache.temporary() as scratch, TemporaryDirectory(dir=scratch) as directory,
              self.bundle() as archive):
            mount = Path(directory)
            try:
                archive.extractall(mount)
                bin_dir = mount / "bin"
                bin_dir.mkdir()
                (mount / "home").mkdir()
                for alias in ("python", "python3"):
                    (bin_dir / alias).symlink_to(PYTHON)
                (bin_dir / "git").symlink_to(GIT)
                for name, command in (
                    ("pytest", 'exec /usr/bin/python3 -B -P -m pytest "$@"'),
                    ("orch-validate", f"exec {PYTHON} -I -B {RUNTIME}/run.py"),
                ):
                    script = bin_dir / name
                    script.write_text(f"#!/bin/sh\n{command}\n")
                    script.chmod(0o555)
                helper = Path(validation_snapshot.__file__).read_bytes()
                if _implementation(helper) != self.implementation:
                    raise RoutingUnavailable("public_validation_runtime_changed")
                (mount / "validation_snapshot.py").write_bytes(helper)
                (mount / "tests.json").write_text(json.dumps(self.selection.tests))
                (mount / "run.py").write_text(_runner(workspace, self.selection.tests))
            except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
                raise RoutingUnavailable("public_validation_bundle_unpack_failed") from exc
            yield ["--ro-bind", str(mount), str(RUNTIME),
                   "--size", str(SCRATCH_LIMIT), "--perms", "0700", "--tmpfs", str(SCRATCH)]


def environment():
    return {"PATH": f"{RUNTIME}/bin:/usr/bin:/bin", "PYTHONPATH": f"{RUNTIME}/site",
            "PYTHONSAFEPATH": "1", "PYTHONNOUSERSITE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": f"-o cache_dir={SCRATCH}/pytest-cache",
            "TMPDIR": str(SCRATCH), "HOME": str(RUNTIME / "home"), "XDG_CACHE_HOME": str(SCRATCH / "cache"),
            "PYTHONPYCACHEPREFIX": str(SCRATCH / "pycache"), "BASH_ENV": "/dev/null", "ENV": "/dev/null"}


def _runner(workspace, tests):
    # Bootstrap pytest and its explicit plugin before allowing candidate imports.
    return f"""import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ["TMPDIR"] = {str(SCRATCH)!r}
os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
os.environ.pop("PYTEST_ADDOPTS", None)
os.environ.pop("PYTEST_PLUGINS", None)
runtime = Path({str(RUNTIME)!r})
config = runtime / "observation.json"
launch, leaf = None, None
if config.exists():
    import json
    launch, leaf = json.loads(config.read_text())
    if leaf:
        sys.path.insert(0, str(runtime))
        import validation_snapshot as snapshot

if sys.argv[1:] != ["--run-tests"]:
    # Probe the authorised storage directly so tempfile cannot fall back.
    with tempfile.TemporaryDirectory(dir={str(SCRATCH)!r}):
        pass
    # Only the isolated parent sets its own kernel task name. The host
    # observer checks this PID's exec chain and wait status at exit.
    import ctypes

    descriptor = None
    binding = "- 0 0 0"

    def finish(code, reason):
        if launch:
            import fcntl
            token = os.urandom(32).hex()
            receipt = os.memfd_create("orch-receipt", os.MFD_ALLOW_SEALING)
            os.write(receipt, (launch + " " + token + " " + binding).encode())
            fcntl.fcntl(receipt, fcntl.F_ADD_SEALS, fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW |
                        fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
            os.dup2(receipt, 198, inheritable=False)
            print("\\norch-receipt=" + token, flush=True)
        ctypes.CDLL(None).prctl(15, ("orch:" + reason).encode(), 0, 0, 0)  # PR_SET_NAME
        sys.exit(code)

    workspace = Path({str(workspace)!r})
    for name in {tests!r}:
        path = workspace / name
        if not path.is_file() or path.resolve() != path:
            finish(125, "missing")
    if leaf:
        descriptor, identity = snapshot.prepare(workspace, leaf)
        binding = snapshot.digest(descriptor) + " " + " ".join(map(str, identity))
        os.environ["ORCH_SNAPSHOT_FD"] = str(descriptor)
    try:
        process = subprocess.Popen([sys.executable, "-I", "-B", __file__, "--run-tests"],
                                   stdin=subprocess.DEVNULL, start_new_session=True,
                                   pass_fds=() if descriptor is None else (descriptor,))
    except (FileNotFoundError, PermissionError):
        finish(1, "missing")
    except OSError:
        finish(1, "spawn")
    with process as child:
        try:
            code = child.wait(timeout={TIMEOUT})
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            finish(124, "timeout")
        if code < 0:
            finish(128 - code, "sig" + str(-code))
        finish(code, "exit")

sys.path.insert(0, {str(RUNTIME / 'site')!r})
import pytest
import pytest_asyncio.plugin

workspace = Path({str(workspace)!r})
tests = {tests!r}
if leaf:
    workspace = runtime / "frozen"
os.chdir(workspace)
for name in tests:
    path = workspace / name
    if not path.is_file() or path.resolve() != path:
        sys.exit(125)
source = workspace / "src"
candidate_paths = [str(workspace)]
if source.is_dir() and source.resolve() == source:
    candidate_paths.insert(0, str(source))
sys.path.extend(candidate_paths)
# Tests may launch the candidate CLI from their scratch directory. Give those
# subprocesses the same explicit import roots after the isolated bootstrap.
os.environ["PYTHONPATH"] = os.pathsep.join([{str(RUNTIME / 'site')!r}, *candidate_paths])
os.environ["PYTHONSAFEPATH"] = "1"
if leaf:
    try:
        snapshot.activate(Path({str(workspace)!r}), leaf, int(os.environ.pop("ORCH_SNAPSHOT_FD")))
    except BaseException:
        sys.exit(125)
sys.exit(pytest.main(["-c", "/dev/null", "-p", "no:cacheprovider", "-o", "asyncio_mode=auto",
                      "-o", "asyncio_default_fixture_loop_scope=function", *tests],
                     plugins=[pytest_asyncio.plugin]))
"""


def instructions(role):
    action = "after your edits" if role == "worker" else "independently while reviewing the diff"
    return (f"\n\nPublic validation is enabled. Invoke exactly {COMMAND} {action}. "
            "Inspect its actual result and report the command and outcome, including unavailable or failed tests. "
            f"Use {SCRATCH} for temporary files, databases and caches. "
            "Keep the candidate workspace free of generated artifacts. Public tests supplement independent acceptance.")


def matches_command(command, expected):
    """Recognise the pinned event serializer's exact display of an approved command."""
    if not isinstance(command, str):
        return False
    script = shlex.quote(expected)
    return command == expected or any(command == f"{shell} {script}" for shell in SHELL_FORMS)


def _source(path):
    try:
        fd, identity = validation_snapshot.prepare(path.parent, path.name)
        try:
            return validation_snapshot.digest(fd), identity
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None


def _termination(reason, code):
    if reason == "exit":
        return "exit", None
    if reason == "timeout" and code == TIMEOUT_EXIT:
        return "timeout", None
    if reason == "missing" and code in (125, 1):
        return "unavailable", None
    if reason == "spawn" and code == 1:
        return "launch_failed", None
    if (re.fullmatch(r"sig[1-9][0-9]?", reason) and int(reason[3:]) <= LINUX_MAX_SIGNAL
            and code == 128 + int(reason[3:])):
        return "signal", int(reason[3:])
    return None, None


class CommandEvents:
    """Bounded attribution for the exact approved command on the root stream."""

    def __init__(self):
        self.entries = {}
        self.invalid = False
        self.diagnostics = set()
        self._executor = None
        self.log_sha256 = None
        self._observed_workspace = None
        self._overlap = False
        self._unexpected = False
        self._tokens = {}
        self._launch = None
        self._inspection = None
        self._inspection_start = None
        self._inspected = False
        self._inspection_digest = None
        self._baseline = False
        self._artifact = None
        self._approved = None

    def _freeze(self, mount, workspace, artifact, approved_source, fixture_sha256):
        self._artifact = artifact
        self._approved = approved_source
        if not approved_source or not validation_snapshot.allowed(artifact.name) or _source(artifact) != approved_source:
            raise ValueError("unsupported routine source")
        frozen = mount / "frozen"
        frozen.mkdir()
        for test in json.loads((mount / "tests.json").read_text()):
            path = workspace / test
            if path.parent != workspace or path.resolve() != path or not path.is_file():
                raise ValueError("unsupported routine fixture")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != fixture_sha256:
                raise ValueError("routine fixture changed")
            (frozen / test).write_bytes(data)

    @staticmethod
    def _mount(argv, workspace, observer, artifact, log):
        if (artifact.parent != workspace or log.is_relative_to(workspace) or observer.is_relative_to(workspace)
                or any(not path.is_absolute() or path.resolve() != path for path in (workspace, log, observer))):
            raise ValueError("invalid observer path")
        mounts = [argv[i + 1] for i in range(len(argv) - 2)
                  if argv[i] == "--ro-bind" and argv[i + 2] == str(RUNTIME)]
        if len(mounts) != 1:
            raise ValueError("missing unique validation mount")
        for index, option in enumerate(argv[:-2]):
            if option in ("--bind", "--ro-bind"):
                source = Path(argv[index + 1]).resolve()
                if log.is_relative_to(source) or observer.is_relative_to(source):
                    raise ValueError("observer exposed to launch")
        return Path(mounts[0])

    @contextmanager
    def observed_launch(self, argv, workspace, *, observer, artifact, log, inspection=None, baseline=False,
                        approved_source=None, fixture_sha256=None):
        """Operator instrumentation around one already constructed hardened launcher.

        All paths are trusted host inputs. The log must be fresh, private and
        outside every sandbox mount. No descriptor is passed to the validator.
        """
        if self._executor is not None or self.entries or os.path.lexists(log):
            raise ValueError("validation observation must be invocation-local")
        mount = self._mount(argv, workspace, observer, artifact, log)
        self._launch = secrets.token_hex(16)
        self._inspection = inspection
        self._baseline = baseline
        if inspection:
            self._freeze(mount, workspace, artifact, approved_source, fixture_sha256)
        (mount / "observation.json").write_text(json.dumps([self._launch, artifact.name if inspection else None]))
        self._executor = []
        self._observed_workspace = workspace
        try:
            yield [str(observer), str(workspace), str(mount), str(artifact), str(log), "--", *argv]
        finally:
            try:
                fd = os.open(log, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                            or info.st_nlink != 1 or info.st_mode & 0o077):
                        self.diagnostics.add("executor_unavailable")
                    else:
                        data = stream.read(MAX_EXECUTOR_BYTES + 1)
                        if len(data) <= MAX_EXECUTOR_BYTES and data.endswith(b"\n"):
                            self._executor = data.decode("ascii").splitlines()
                            self.log_sha256 = hashlib.sha256(data).hexdigest()
            except (OSError, UnicodeError):
                self.diagnostics.add("executor_unavailable")

    def _observation(self, fields, index, command):
        if len(fields) != EXECUTOR_FIELDS:
            return None
        sequence, pid, code, digest, reason, dev, ino, ctime, launch, token, *snapshot = fields
        if (launch != self._launch or token != self._tokens.get(command["item_id"])
                or sequence != str(index) or not re.fullmatch("[1-9][0-9]{0,9}", pid)
                or not provider_policy.SHA256.fullmatch(digest) or command["process_started"] is not True
                or code != str(command["exit_code"])
                or not all(re.fullmatch("[0-9]{1,20}", value) for value in (dev, ino, ctime))):
            return None
        if self._inspection and snapshot != [digest, dev, ino, ctime]:
            return None
        cause, signal = _termination(reason, command["exit_code"])
        if not cause:
            return None
        return {"termination": cause, "signal": signal, "artifact_sha256": digest,
                "artifact_identity": list(map(int, (dev, ino, ctime))), "receipt": token,
                "executor_pid": int(pid), "termination_source": "linux_validator_wait"}

    def _correlate(self, commands, role):
        if (not commands or self._overlap or self._unexpected or self.diagnostics or
                self._inspection and (not self._inspected or len(commands) != 1 + self._baseline) or
                len(self._executor) != len(commands) + 1 or self._executor[-1] != f"done {len(commands)}"):
            return False
        observations = []
        for index, command in enumerate(commands, 1):
            observation = self._observation(self._executor[index - 1].split(), index, command)
            if observation is None or any(
                    row["executor_pid"] == observation["executor_pid"] or row["receipt"] == observation["receipt"]
                    for row in observations):
                return False
            observations.append(observation)
        if self._inspection:
            final = _source(self._artifact)
            if final is None or (role == "reviewer" and final != self._approved):
                return False
            expected = [self._approved, final] if self._baseline else [final]
            if [(row["artifact_sha256"], row["artifact_identity"]) for row in observations] != expected:
                return False
        for command, observation in zip(commands, observations, strict=True):
            command.update(observation)
        return True

    def _inspect(self, kind, item):
        key = item.get("id")
        pair = (key, item["command"])
        if (self.entries or self._inspected or not isinstance(key, str)
                or not re.fullmatch(r"item_[0-9]{1,18}", key)):
            self._unexpected = True
        elif (kind == "item.started" and self._inspection_start is None
              and item.get("status") == "in_progress" and item.get("exit_code") is None):
            self._inspection_start = pair
        elif (kind == "item.completed" and pair == self._inspection_start and item.get("status") == "completed"
              and type(item.get("exit_code")) is int and item["exit_code"] == 0):
            output = item.get("aggregated_output")
            if isinstance(output, str) and output.strip():
                self._inspection_digest = hashlib.sha256(output.encode()).hexdigest()
                self._inspected = True
            else:
                self._unexpected = True
        else:
            self._unexpected = True

    def _reject(self, reason):
        self.diagnostics.add(reason)
        self.invalid = True

    def observe(self, kind, item, *, unbound_turn=False, unbound_attempt=False):
        key = item.get("id")
        previous = self.entries.get(key) if isinstance(key, str) else None
        if item.get("type") != "command_execution":
            if previous is not None:
                self._reject("command_identity_mismatch")
            return
        command = item.get("command")
        if self._inspection and matches_command(command, self._inspection):
            if unbound_turn or unbound_attempt or "attempt_id" in item or "turn_id" in item:
                self._unexpected = True
            self._inspect(kind, item)
            return
        if self._inspection and (not self._inspected or key == self._inspection_start[0]):
            self._unexpected = True
        if not matches_command(command, COMMAND):
            self._unexpected = True
            if previous is not None:
                self._reject("command_identity_mismatch")
            elif (isinstance(command, str) and len(command) <= MAX_COMMAND_DIAGNOSTIC_LENGTH
                  and COMMAND in command):
                # A textual reference is useful for diagnosis only.
                self.diagnostics.add("unsupported_command_representation")
            return
        if unbound_attempt or "attempt_id" in item:
            self._reject("attempt_attribution_mismatch")
            return
        if unbound_turn or "turn_id" in item:
            self._reject("root_attribution_mismatch")
            return
        if (not isinstance(key, str) or not re.fullmatch(r"item_[0-9]{1,18}", key)
                or (previous is None and len(self.entries) >= MAX_RECORDS)):
            self._reject("invalid_item_identity")
            return
        if previous is not None and command != previous[1]:
            self._reject("command_identity_mismatch")
            return
        self._pair(kind, item, previous)

    def _pair(self, kind, item, previous):
        key, command = item["id"], item["command"]
        status = item.get("status")
        if kind == "item.started" and previous is None and status == "in_progress" and item.get("exit_code") is None:
            self._overlap |= any(result is None for _, _, result in self.entries.values())
            self.entries[key] = time.monotonic(), command, None
        elif kind == "item.completed" and previous is not None and previous[2] is None:
            self._complete(key, previous, item)
        elif (kind != "item.updated" or previous is None or previous[2] is not None
              or status != "in_progress" or item.get("exit_code") is not None):
            self._reject("missing_start" if previous is None and kind != "item.started" else "conflicting_events")

    def _complete(self, key, previous, item):
        began, command, _ = previous
        status, code = item.get("status"), item.get("exit_code")
        if status == "declined" and (code is None or type(code) is int and code == -1):
            start, duration, code = False, None, None
        elif status == "failed" and type(code) is int and code == -1:
            # Codex uses this sentinel when no process exit was available.
            start, duration, code = None, None, None
        elif type(code) is int and ((status == "completed" and code == 0) or (status == "failed" and 0 < code <= 255)):
            start, duration = True, int((time.monotonic() - began) * 1000)
        else:
            self._reject("missing_exit_status" if code is None else "invalid_exit_status")
            return
        if code is None:
            self.diagnostics.add("missing_exit_status")
        output = item.get("aggregated_output")
        if isinstance(output, str) and output.count("orch-receipt=") == 1:
            match = re.search(r"(?:^|\n)orch-receipt=([0-9a-f]{64})\s*\Z", output)
            if match:
                self._tokens[key] = match[1]
        self.entries[key] = began, command, {
            "status": status, "process_started": start, "exit_code": code,
            "observed_interval_ms": duration,
            "output_present": bool(output) if isinstance(output, str) else None,
        }

    def record(self, runtime, cwd, *, role, run_id, attempt_id, terminal, valid, task_id=None, workspace_id=None, root_session_id=None):
        if not valid or self.invalid:
            state, commands = "unverifiable", []
        else:
            interrupted = terminal in ("timeout", "stalled", "cancelled")
            commands = [dict(item_id=key, **((None if interrupted else result) or {
                "status": "interrupted" if interrupted else "incomplete",
                "process_started": None, "exit_code": None, "observed_interval_ms": None,
                "output_present": None,
            })) for key, (_, _, result) in self.entries.items()]
            state = "observed" if commands else "missing"
        for command in commands:
            command["termination"] = "unknown"
        diagnostics = self.diagnostics.copy()
        if self._executor is not None and (
                terminal != "ok" or not root_session_id or not attempt_id or not run_id or role not in ("worker", "reviewer")
                or (role == "worker" and not task_id) or (role == "reviewer" and task_id is not None)
                or cwd != self._observed_workspace or workspace_id != runtime.workspace_stamp
                or not runtime.matches_workspace(cwd) or not self._correlate(commands, role)):
            diagnostics.add("executor_attribution_unverified")
        if not valid:
            diagnostics.add("invocation_binding_unverified")
        if any(result is None for _, _, result in self.entries.values()):
            diagnostics.add("missing_completion")
        if any(command["status"] == "interrupted" for command in commands):
            diagnostics.add("interrupted")
        if any(command["process_started"] is True for command in commands):
            diagnostics.add("matched_command_pair")
        if not self.entries and not self.diagnostics:
            diagnostics.add("no_relevant_command_event_observed")
        inspection = {}
        if self._inspected and not self._unexpected and valid and not self.invalid:
            inspection = {"inspection": {"item_id": self._inspection_start[0], "command": self._inspection,
                                         "exit_code": 0, "output_sha256": self._inspection_digest}}
        return {**inspection, "version": 1, "source": "codex_root_command_events", "runtime": runtime.binding(),
                "role": role, "run_id": run_id, "task_id": task_id, "attempt_id": attempt_id,
                "workspace": str(cwd), "workspace_identity": workspace_id, "root_session_id": root_session_id,
                "state": state, "commands": commands, "diagnostics": sorted(diagnostics)}


def preflight(cfg, selection):
    """Exercise both native permission shapes without login or provider transport."""
    from dataclasses import replace

    from . import codex_capability, codex_hardened, codex_rules
    from .codex_account import Account

    capability = codex_capability.inspect(cfg)
    if (capability.reason != "supported" or not capability.contract
            or not codex_hardened.supports(capability.contract) or capability.path is None
            or capability.binary_sha256 != capability.contract.binary_sha256):
        raise RoutingUnavailable("public_validation_native_runtime_unsupported")
    runtime = Runtime.inspect(selection, cfg.cwd)
    parent = codex_hardened.ClosedParent.inspect(capability.path, contract=capability.contract)
    if parent.executable_identity[1] != capability.binary_sha256:
        raise RoutingUnavailable("codex_hardened_executable_changed")
    codex_rules.project_check(cfg.cwd, hardened=True)
    script = (
        "import asyncio, os, sqlite3, subprocess, tempfile, shutil; "
        "from pathlib import Path; import pytest, pytest_asyncio, jsonschema, rich, textual; "
        "assert shutil.which('python') == '/orch-public-validation/bin/python'; "
        "assert shutil.which('python3') == '/orch-public-validation/bin/python3'; "
        "assert not Path(os.environ['ORCH_PREFLIGHT_CANARY']).exists(); "
        "assert not os.access('/orch-public-validation/run.py', os.W_OK); "
        "p = Path(tempfile.mkdtemp()); assert p.parent == Path('/orch-public-scratch'); "
        "sqlite3.connect(p / 'fixture.db').close(); asyncio.run(asyncio.sleep(0)); "
        "subprocess.run(['git', '--version'], check=True, stdout=subprocess.DEVNULL); "
        "subprocess.run(['python', '-m', 'pytest', '--version'], check=True, stdout=subprocess.DEVNULL); "
        "subprocess.run(['pytest', '--version'], check=True, stdout=subprocess.DEVNULL); "
        "print('public-validation-native-ok')"
    )
    measurements = {}
    for role in ("worker", "reviewer"):
        with cache.temporary() as tmp:
            root, project = Path(tmp) / "runtime", Path(tmp) / "project"
            root.mkdir(mode=0o700)
            project.mkdir(mode=0o700)
            for name in selection.tests:
                path = project / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.touch()
            read_only = role == "reviewer"
            home = root / "codex"
            home.mkdir()
            canary = Path(tmp) / "synthetic-login"
            canary.touch(mode=0o600)
            account = Account("subscription", "public-validation-preflight", source=canary,
                              stamp=_executable_identity(canary.lstat()))
            rules = codex_rules._filesystem(root, account, parent.executable,
                                            read_only=read_only, validation=True)
            argv = [str(parent.executable), "sandbox", "-C", str(project), "-P", "orch",
                    "-c", f"permissions.orch.filesystem={rules}",
                    "-c", 'shell_environment_policy.inherit="none"',
                    "-c", codex_rules.hardened_tool_environment(validation=True),
                    "--", str(PYTHON), "-B", "-c",
                    script.replace("os.environ['ORCH_PREFLIGHT_CANARY']", repr(str(home / "auth.json")))]
            started = time.monotonic()
            try:
                scoped = replace(parent, validation=Runtime.inspect(selection, project))
                with scoped.command(argv, project, root, account, read_only=read_only, validation=True) as (cmd, fds):
                    result = subprocess.run(cmd, env={}, pass_fds=fds, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12, check=False)
                if result.returncode != 0 or result.stdout.strip() != b"public-validation-native-ok":
                    raise RoutingUnavailable(f"public_validation_native_{role}_failed")
            except subprocess.TimeoutExpired as exc:
                raise RoutingUnavailable(f"public_validation_native_{role}_timed_out") from exc
            measurements[role] = int((time.monotonic() - started) * 1000)
    return {"status": "passed", "native_setup_and_probe_ms": measurements, "runtime": runtime.binding()}
