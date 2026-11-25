"""Rootless, offline subprocess isolation for disposable prospective fixtures."""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

BWRAP = Path("/usr/bin/bwrap")
SECCOMP = Path("/usr/lib/x86_64-linux-gnu/libseccomp.so.2")


class IsolationUnavailable(RuntimeError):
    """The requested subprocess isolation could not be established."""


def _system_path(path: Path) -> None:
    for part in (path.resolve(strict=True), *path.resolve(strict=True).parents):
        info = part.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise IsolationUnavailable("isolation_system_path_untrusted")


@contextmanager
def _offline_filter():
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
        for name in (b"socket", b"socketpair", b"io_uring_setup"):
            call = library.seccomp_syscall_resolve_name(name)
            if call < 0 or library.seccomp_rule_add(context, deny, call, 0) != 0:
                raise IsolationUnavailable("isolation_filter_rule_unavailable")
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


def _no_submounts(mounts):
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        point = line.split()[4]
        if any(point.startswith(root + "/") for root in mounts):
            raise IsolationUnavailable("isolation_system_mount_has_submount")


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


def _check_workspace(workspace: Path) -> None:
    """Reject staged aliases before exposing workspace objects to either jail."""
    try:
        info = workspace.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise IsolationUnavailable("isolation_workspace_untrusted")
        _no_submounts((str(workspace),))
        for _, directories, files, descriptor in os.fwalk(workspace, follow_symlinks=False, onerror=_workspace_error):
            for name in (*directories, *files):
                entry = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                mode = entry.st_mode
                if stat.S_ISDIR(mode):
                    continue
                if entry.st_nlink != 1:
                    raise IsolationUnavailable("isolation_workspace_hardlink")
                if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                    raise IsolationUnavailable("isolation_workspace_special_file")
    except OSError as exc:
        raise IsolationUnavailable("isolation_workspace_unreadable") from exc


class OfflineIsolation:
    """Bind only a recorder-created working directory and trusted fixture bytes."""

    def __init__(self, workspace: Path, program: Path, mounts: tuple[str, ...]):
        self.workspace = workspace
        self._program = program
        self._mounts = mounts

    @classmethod
    @contextmanager
    def create(cls, fixture: bytes):
        if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() == 0:
            raise IsolationUnavailable("isolation_requires_unprivileged_linux_x86_64")
        try:
            python = Path("/usr/bin/python3").resolve(strict=True)
            mounts = ("/usr/bin", "/usr/lib/x86_64-linux-gnu", "/usr/lib64", f"/usr/lib/{python.name}")
            for path in (BWRAP, SECCOMP, python, *(Path(root) for root in mounts)):
                _system_path(path)
            _no_submounts(mounts)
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
            isolation = cls(workspace, program, mounts)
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
        with _offline_filter() as fd:
            yield [*args, "--seccomp", str(fd), "--", *command], (fd,)
