"""Rootless, offline subprocess isolation for disposable prospective fixtures."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import platform
import socket
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

BWRAP = Path("/usr/bin/bwrap")
SECCOMP = Path("/usr/lib/x86_64-linux-gnu/libseccomp.so.2")
DEVELOPMENT_TOOLS = ("/usr/bin/cat", "/usr/bin/printf", "/usr/bin/git", "/usr/bin/python3")
DEVELOPMENT_ENV = {
    "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": "/tmp/orch-pycache",
    "PYTEST_ADDOPTS": "-o cache_dir=/tmp/orch-pytest-cache", "TMPDIR": "/tmp",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
}

DEFAULT_WORKSPACE_BYTES = 32 * 1024**2
MAX_WORKSPACE_BYTES = 1024**3
MAX_WORKSPACE_FILE_BYTES = 128 * 1024**2
MAX_MANIFEST_ENTRIES = 4096
_HASH_CHUNK = 1024**2


class IsolationUnavailable(RuntimeError):
    """The requested subprocess isolation could not be established."""


def _system_path(path: Path) -> None:
    for part in (path.resolve(strict=True), *path.resolve(strict=True).parents):
        info = part.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise IsolationUnavailable("isolation_system_path_untrusted")


class _Argument(ctypes.Structure):
    _fields_ = [("index", ctypes.c_uint), ("operation", ctypes.c_int),
                ("value", ctypes.c_uint64), ("mask", ctypes.c_uint64)]


@contextmanager
def _offline_filter(*, native_parent=False):
    # Network namespaces alone do not contain every socket family (e.g. AF_VSOCK).
    library = ctypes.CDLL(str(SECCOMP))
    library.seccomp_init.argtypes = (ctypes.c_uint32,)
    library.seccomp_init.restype = ctypes.c_void_p
    library.seccomp_release.argtypes = (ctypes.c_void_p,)
    library.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    library.seccomp_rule_add.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint)
    library.seccomp_export_bpf.argtypes = (ctypes.c_void_p, ctypes.c_int)
    allow = 0x7FFF0000
    deny = 0x00050000 | errno.EPERM
    context = library.seccomp_init(allow)
    if not context:
        raise IsolationUnavailable("isolation_filter_initialization_failed")
    try:
        names = (b"io_uring_setup",) if native_parent else (b"socket", b"socketpair", b"io_uring_setup")
        for name in names:
            call = library.seccomp_syscall_resolve_name(name)
            if call < 0 or library.seccomp_rule_add(context, deny, call, 0) != 0:
                raise IsolationUnavailable("isolation_filter_rule_unavailable")
        if native_parent:
            _native_socket_rules(library, context, deny)
        fd = os.memfd_create("orch-offline-filter", os.MFD_CLOEXEC)
        try:
            if library.seccomp_export_bpf(context, fd) != 0:
                raise IsolationUnavailable("isolation_filter_export_failed")
            os.lseek(fd, 0, os.SEEK_SET)
            yield fd
        finally:
            os.close(fd)
    finally:
        library.seccomp_release(context)


def _native_socket_rules(library, context, deny):
    """Allow only local IPC and route setup inside an already private network namespace."""
    library.seccomp_rule_add_array.argtypes = (
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(_Argument),
    )
    not_equal, greater, equal, masked_equal = 1, 6, 4, 7  # libseccomp comparison constants

    def reject(name, *conditions):
        syscall = library.seccomp_syscall_resolve_name(name)
        args = (_Argument * len(conditions))(*conditions)
        if syscall < 0 or library.seccomp_rule_add_array(context, deny, syscall, len(args), args) != 0:
            raise IsolationUnavailable("isolation_filter_rule_unavailable")

    families = (socket.AF_UNIX, socket.AF_INET, socket.AF_NETLINK)
    for value in range(max(families)):
        if value not in families:
            reject(b"socket", _Argument(0, equal, value, 0))
    reject(b"socket", _Argument(0, greater, max(families), 0))
    reject(b"socket", _Argument(0, equal, socket.AF_NETLINK, 0),
           _Argument(2, not_equal, socket.NETLINK_ROUTE, 0))
    for family in families:
        allowed_types = ((socket.SOCK_RAW,) if family == socket.AF_NETLINK
                         else (socket.SOCK_STREAM, socket.SOCK_DGRAM))
        for value in range(16):
            if value not in allowed_types:
                reject(b"socket", _Argument(0, equal, family, 0), _Argument(1, masked_equal, 15, value))
    reject(b"socketpair", _Argument(0, not_equal, socket.AF_UNIX, 0))


def _no_submounts(mounts, *, include_roots=False):
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        point = line.split()[4]
        for encoded, character in ((r"\040", " "), (r"\011", "\t"), (r"\012", "\n"), (r"\134", "\\")):
            point = point.replace(encoded, character)
        if include_roots and point in mounts:
            raise IsolationUnavailable("isolation_workspace_has_mount")
        if any(point.startswith(root + "/") for root in mounts):
            raise IsolationUnavailable("isolation_system_mount_has_submount")


def _development_mounts(mounts: tuple[str, ...]) -> tuple[str, ...]:
    """Bind exact targets for reviewed tools whose symlinks leave the system mounts."""
    extra = set()
    for name in DEVELOPMENT_TOOLS:
        path = Path(name)
        _system_path(path.parent)
        target = path.resolve(strict=True)
        _system_path(target)
        info = target.stat()
        if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
            raise IsolationUnavailable("isolation_development_tool_unavailable")
        if not any(target.is_relative_to(root) for root in mounts):
            if not target.is_relative_to("/usr/lib"):
                raise IsolationUnavailable("isolation_development_tool_target_unsupported")
            extra.add(str(target))
    return tuple(sorted(extra))


def _system_mounts(*, development_tools):
    python = Path("/usr/bin/python3").resolve(strict=True)
    mounts = ("/usr/bin", "/usr/lib/x86_64-linux-gnu", "/usr/lib64", f"/usr/lib/{python.name}")
    for path in (BWRAP, SECCOMP, python, *(Path(root) for root in mounts)):
        _system_path(path)
    _no_submounts(mounts)
    return mounts + (_development_mounts(mounts) if development_tools else ())


def _entry_stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_ctime_ns, info.st_mtime_ns)


def _file_digest(fd, name, info):
    digest = hashlib.sha256()
    stamp = _entry_stamp(info)
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as file:
        if _entry_stamp(os.fstat(file.fileno())) != stamp:
            raise IsolationUnavailable("isolation_manifest_file_changed")
        remaining = info.st_size
        while remaining:
            chunk = file.read(min(remaining, _HASH_CHUNK))
            if not chunk:
                raise IsolationUnavailable("isolation_manifest_file_changed")
            digest.update(chunk)
            remaining -= len(chunk)
        if file.read(1) or _entry_stamp(os.fstat(file.fileno())) != stamp:
            raise IsolationUnavailable("isolation_manifest_file_changed")
        if _entry_stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)) != stamp:
            raise IsolationUnavailable("isolation_manifest_file_changed")
    return digest.hexdigest()


def _manifest_entries(workspace):
    yield ".", None, None, _workspace_root(workspace)
    for directory, subdirs, names, fd in os.fwalk(workspace, follow_symlinks=False, onerror=_workspace_error):
        relative = Path(directory).relative_to(workspace)
        for name in (*subdirs, *names):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            _check_workspace_entry(info)
            yield str(relative / name), fd, name, info


def workspace_manifest(workspace: Path, *, max_bytes=DEFAULT_WORKSPACE_BYTES) -> dict[str, tuple[int, str | None]]:
    """Fingerprint a quiesced private workspace, including Git metadata and ignored files."""
    if type(max_bytes) is not int or not 0 < max_bytes <= MAX_WORKSPACE_BYTES:
        raise IsolationUnavailable("isolation_manifest_capacity_invalid")
    entries = {}
    stamps = {}
    remaining = max_bytes
    try:
        for path, fd, name, info in _manifest_entries(workspace):
            if len(entries) >= MAX_MANIFEST_ENTRIES:
                raise IsolationUnavailable("isolation_manifest_limit")
            mode = info.st_mode
            digest = None
            if stat.S_ISLNK(mode):
                digest = hashlib.sha256(os.fsencode(os.readlink(name, dir_fd=fd))).hexdigest()
            elif stat.S_ISREG(mode):
                if info.st_size > MAX_WORKSPACE_FILE_BYTES:
                    raise IsolationUnavailable("isolation_manifest_file_too_large")
                if info.st_size > remaining:
                    raise IsolationUnavailable("isolation_manifest_checkout_too_large")
                digest = _file_digest(fd, name, info)
                remaining -= info.st_size
            entries[path] = mode, digest
            stamps[path] = _entry_stamp(info)
        # Detect drift elsewhere in the tree while a large file was being read.
        for path, _, _, info in _manifest_entries(workspace):
            if stamps.pop(path, None) != _entry_stamp(info):
                raise IsolationUnavailable("isolation_manifest_file_changed")
        if stamps:
            raise IsolationUnavailable("isolation_manifest_file_changed")
    except OSError as exc:
        raise IsolationUnavailable("isolation_manifest_unreadable") from exc
    return entries


def _check_binary_formats():
    # A fixed binfmt interpreter can remain executable even when its path
    # is absent from the sandbox's mount namespace.
    directory = Path("/proc/sys/fs/binfmt_misc")
    if (directory / "status").read_text().strip() == "enabled":
        for entry in directory.iterdir():
            if entry.name in ("status", "register"):
                continue
            lines = entry.read_text().splitlines()
            if lines and lines[0] == "enabled" and any(
                line.startswith("flags:") and "F" in line[6:] for line in lines[1:]
            ):
                raise IsolationUnavailable("isolation_fixed_binary_interpreter_unsupported")


def _workspace_error(error):
    raise IsolationUnavailable("isolation_workspace_unreadable") from error


def _workspace_root(workspace: Path):
    info = workspace.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise IsolationUnavailable("isolation_workspace_untrusted")
    _no_submounts((str(workspace),), include_roots=True)
    return info


def _check_workspace_entry(info):
    if not stat.S_ISDIR(info.st_mode):
        if info.st_nlink != 1:
            raise IsolationUnavailable("isolation_workspace_hardlink")
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise IsolationUnavailable("isolation_workspace_special_file")


def _check_workspace(workspace: Path) -> None:
    """Reject staged aliases before exposing workspace objects to either jail."""
    try:
        _workspace_root(workspace)
        for _, directories, files, descriptor in os.fwalk(workspace, follow_symlinks=False, onerror=_workspace_error):
            for name in (*directories, *files):
                _check_workspace_entry(os.stat(name, dir_fd=descriptor, follow_symlinks=False))
    except OSError as exc:
        raise IsolationUnavailable("isolation_workspace_unreadable") from exc


class OfflineIsolation:
    """Bind only a recorder-created working directory and trusted fixture bytes."""

    def __init__(self, workspace: Path, program: Path, mounts: tuple[str, ...], *, development_tools=False):
        self.workspace = workspace
        self._program = program
        self._mounts = mounts
        self._development_tools = development_tools

    @classmethod
    @contextmanager
    def create(cls, fixture: bytes, *, development_tools=False):
        if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() == 0:
            raise IsolationUnavailable("isolation_requires_unprivileged_linux_x86_64")
        try:
            mounts = _system_mounts(development_tools=development_tools)
            _check_binary_formats()
            info = Path("/tmp").lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or not info.st_mode & stat.S_ISVTX:
                raise IsolationUnavailable("isolation_temp_directory_untrusted")
        except OSError as exc:
            raise IsolationUnavailable("isolation_prerequisite_unavailable") from exc
        with TemporaryDirectory(prefix="orch-isolated-fixture-", dir="/tmp") as root:
            workspace = Path(root) / "workspace"
            workspace.mkdir(mode=0o700)
            program = Path(root) / "fixture.py"
            program.write_bytes(fixture)
            isolation = cls(workspace, program, mounts, development_tools=development_tools)
            isolation._probe()
            yield isolation

    def _probe(self):
        try:
            with self.command(("/usr/bin/python3", "-I", "-c", "print('orch-offline-ready')"),
                              self.workspace, read_only=True) as (argv, fds):
                result = subprocess.run(argv, pass_fds=fds, env={}, capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise IsolationUnavailable("isolation_probe_failed") from exc
        if result.returncode != 0 or result.stdout != b"orch-offline-ready\n":
            raise IsolationUnavailable("isolation_probe_failed")

    @contextmanager
    def command(self, command, cwd: Path, *, read_only=False):
        if cwd.resolve(strict=True) != self.workspace or not command:
            raise IsolationUnavailable("isolation_workspace_out_of_scope")
        _check_workspace(self.workspace)
        args = [
            str(BWRAP), "--unshare-all", "--unshare-user", "--disable-userns", "--cap-drop", "ALL",
            "--die-with-parent", "--new-session", "--clearenv",
        ]
        for path in self._mounts:
            args.extend(("--ro-bind", path, path))
        args.extend((
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--dir", "/home", "--setenv", "HOME", "/home",
            "--setenv", "PATH", "/usr/bin", "--setenv", "LC_ALL", "C",
            "--ro-bind", str(self._program), "/fixture.py",
            "--ro-bind" if read_only else "--bind", str(self.workspace), "/work", "--chdir", "/work",
        ))
        if self._development_tools:
            for key, value in DEVELOPMENT_ENV.items():
                args.extend(("--setenv", key, value))
        with _offline_filter() as fd:
            yield [*args, "--seccomp", str(fd), "--", *command], (fd,)
