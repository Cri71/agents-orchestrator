"""Standalone trusted helper copied into the read-only validation runtime."""

import ctypes
import fcntl
import hashlib
import keyword
import os
import re
import stat
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

LIMIT = 1024 * 1024
# Same Linux sealing contract as codex_hardened, including Python 3.10 builds.
_ADD_SEALS, _GET_SEALS = 1033, 1034
SEALS = 0x0F  # SEAL | SHRINK | GROW | WRITE


def allowed(leaf):
    if not isinstance(leaf, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*\.py", leaf):
        return False
    name = leaf[:-3]
    return (not keyword.iskeyword(name) and name not in sys.stdlib_module_names
            and name not in ("__init__", "__main__", "conftest", "pytest", "snapshot")
            and not name.startswith("test_"))


def _identity(info):
    return [info.st_dev, info.st_ino, info.st_ctime_ns]


def prepare(workspace, leaf):
    """Pin source bytes once. The host separately checks identity and digest."""
    if not allowed(leaf):
        raise ValueError("unsupported validation source")
    source = workspace / leaf
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(source, flags), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > LIMIT:
            raise ValueError("invalid validation artifact")
        data = stream.read(LIMIT + 1)
        identity = _identity(before)
        if (len(data) != before.st_size or identity != _identity(os.fstat(stream.fileno()))
                or identity != _identity(source.lstat())):
            raise ValueError("validation artifact changed during capture")
    fd = os.memfd_create("orch-validation-source", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("incomplete artifact snapshot")
        fcntl.fcntl(fd, _ADD_SEALS, SEALS)
        return fd, identity
    except BaseException:
        os.close(fd)
        raise


def _read(fd):
    if fcntl.fcntl(fd, _GET_SEALS) & SEALS != SEALS:
        raise ValueError("unsealed validation artifact")
    data = os.pread(fd, LIMIT + 1, 0)
    if len(data) > LIMIT or len(data) != os.fstat(fd).st_size:
        raise ValueError("incomplete validation artifact")
    return data


def digest(fd):
    return hashlib.sha256(_read(fd)).hexdigest()


# Linux x86-64 UAPI. Require the full ABI 3 filesystem mask through TRUNCATE.
_CREATE, _ADD, _RESTRICT = 444, 445, 446
_FS = (1 << 15) - 1
_READ_EXECUTE = (1 << 0) | (1 << 2) | (1 << 3)
_NO_NEW_PRIVS = 38


class _PathRule(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _confine(workspace):
    """Remove access to mutable project files before loading any user code."""
    if os.uname().machine != "x86_64":
        raise OSError("unsupported validation platform")
    libc = ctypes.CDLL(None, use_errno=True)

    def checked(result):
        if result < 0:
            raise OSError(ctypes.get_errno(), "validation Landlock unavailable")
        return result

    mask = ctypes.c_uint64(_FS)
    rules = checked(libc.syscall(_CREATE, ctypes.byref(mask), ctypes.sizeof(mask), 0))
    try:
        for path, rights in (("/usr", _READ_EXECUTE), ("/dev", _FS),
                             ("/orch-public-validation", _READ_EXECUTE), ("/orch-public-scratch", _FS)):
            if workspace.is_relative_to(path):
                raise ValueError("workspace overlaps validation runtime")
            directory = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                rule = _PathRule(rights, directory)
                checked(libc.syscall(_ADD, rules, 1, ctypes.byref(rule), 0))
            finally:
                os.close(directory)
        checked(libc.prctl(_NO_NEW_PRIVS, 1, 0, 0, 0))
        checked(libc.syscall(_RESTRICT, rules, 0))
    finally:
        os.close(rules)


def activate(workspace, leaf, fd):
    """Preload the selected module from sealed bytes, bypassing source and pyc lookup."""
    if not allowed(leaf) or leaf[:-3] in sys.modules:
        raise ValueError("ambiguous validation source")
    data = _read(fd)
    _confine(Path(workspace))
    spec = spec_from_file_location(leaf[:-3], workspace / leaf)
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    exec(compile(data, spec.origin, "exec", dont_inherit=True), module.__dict__)
