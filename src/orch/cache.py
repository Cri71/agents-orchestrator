"""Private disk-backed scratch space and conservative artifact reclamation."""
from __future__ import annotations

import argparse
from asyncio import CancelledError
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from uuid import uuid4

CATEGORIES = ("tmp", "builds", "tests", "staging")
GIB = 1024 ** 3
NAME = re.compile(r"[0-9a-f]{32}")
EPHEMERAL_FS = {"tmpfs", "ramfs", "devtmpfs", "hugetlbfs"}
MARKER = ".orch-artifact.json"
LOCK = ".orch-lock"
STATES = {"active", "disposable", "failed", "recoverable"}


def root():
    configured = os.environ.get("ORCH_CACHE_DIR")
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    if not base.is_absolute():  # XDG requires absolute paths.
        base = Path.home() / ".cache"
    return Path(configured).expanduser() if configured else base / "orch"


def mounts():
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount, details = line.split(" - ", 1)
        name = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), mount.split()[4])
        yield Path(name), details.split()[0]


def filesystem(path):
    resolved = path.resolve()
    matches = [(len(parent.parts), kind) for parent, kind in mounts() if resolved.is_relative_to(parent)]
    if not matches:
        raise ValueError("cache filesystem could not be identified")
    return max(matches)[1]


def limits():
    values = {key: int(os.environ.get(variable, default)) for key, variable, default in (
        ("warning_bytes", "ORCH_CACHE_WARNING_BYTES", 15 * GIB),
        ("soft_limit_bytes", "ORCH_CACHE_SOFT_LIMIT_BYTES", 20 * GIB),
        ("minimum_free_bytes", "ORCH_CACHE_MIN_FREE_BYTES", 5 * GIB),
        ("failed_retention_days", "ORCH_CACHE_FAILED_RETENTION_DAYS", 7))}
    if min(values.values()) < 0 or values["warning_bytes"] > values["soft_limit_bytes"]:
        raise ValueError("invalid Orch cache thresholds")
    return values


def private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"cache directory must be user-owned and private: {path}")
    return info


def location(*, create=False, check_capacity=False):
    path = root()
    if not path.is_absolute() or path == Path("/") or path == Path.home() or path != path.resolve():
        raise ValueError("Orch cache must be a dedicated canonical, link-free directory")
    for parent in reversed(path.parents):
        if parent.exists():
            info = parent.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                    or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                raise ValueError(f"untrusted cache ancestor: {parent}")
    if filesystem(path) in EPHEMERAL_FS:
        raise ValueError("Orch cache must be on disk-backed storage")
    if path.exists():
        private_directory(path)
    elif create:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        private_directory(path)
    if check_capacity:
        parent = next(item for item in (path, *path.parents) if item.exists())
        if shutil.disk_usage(parent).free < limits()["minimum_free_bytes"]:
            raise ValueError("Orch cache has insufficient available disk capacity")
        if not os.access(path, os.W_OK | os.X_OK):
            raise ValueError("Orch cache is not writable")
    return path


def environment(path, base=None):
    return {**(os.environ if base is None else base), **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(path))}


def open_lock(path, *, create=False):
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT if create else 0), 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError("unsafe cache lock")
    return fd


@contextmanager
def tree_lock(base):
    fd = open_lock(base / LOCK, create=True)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_marker(path, category, state, *, ephemeral):
    body = path.lstat()
    value = {"kind": "orch_cache_artifact_v1", "id": path.name, "category": category, "state": state,
             "identity": [body.st_dev, body.st_ino], "owner": os.getuid(), "updated": time.time(),
             "ephemeral": ephemeral}
    side = path / (MARKER + "." + uuid4().hex)
    with side.open("x") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(side, path / MARKER)
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_marker(path):
    st = private_directory(path)
    fd = os.open(path / MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("unsafe cache marker")
        row = json.loads(file.read(4096))
    if (not NAME.fullmatch(path.name) or row["kind"] != "orch_cache_artifact_v1" or row["id"] != path.name
            or row["category"] != path.parent.name or row["identity"] != [st.st_dev, st.st_ino]
            or row["state"] not in STATES or row["owner"] != os.getuid() or type(row["ephemeral"]) is not bool
            or not isinstance(row["updated"], (float, int)) or not 0 < row["updated"] <= time.time()):
        raise ValueError("invalid cache marker")
    return row


def allocate(category, *, recoverable=False, preflight=False):
    if category not in CATEGORIES:
        raise ValueError("unknown cache category")
    base = location(create=True, check_capacity=preflight)
    with tree_lock(base):
        group = base / category
        group.mkdir(mode=0o700, exist_ok=True)
        private_directory(group)
        entry = group / uuid4().hex
        entry.mkdir(mode=0o700)
        fd = open_lock(entry / LOCK, create=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            write_marker(entry, category, "recoverable" if recoverable else "active", ephemeral=not recoverable)
            workspace = entry / "work"
            workspace.mkdir(mode=0o700)
        except BaseException:
            os.close(fd)
            raise
    return base, workspace, fd


def checkout():
    """A registered campaign checkout must survive preparation, failure and resume."""
    _, workspace, fd = allocate("staging", recoverable=True, preflight=True)
    os.close(fd)
    return workspace


def is_checkout(path):
    try:
        base = location()
        if path.name != "work" or path.parent.parent != base / "staging" or path != path.resolve(strict=True):
            return False
        private_directory(path.parent.parent)
        private_directory(path)
        row = read_marker(path.parent)
        return not row["ephemeral"] and row["state"] == "recoverable"
    except (OSError, ValueError, KeyError, TypeError):
        return False


def is_temporary(workspace):
    try:
        base = location()
        entry = workspace.parent
        if (workspace.name != "work" or entry.parent != base / "tmp"
                or workspace != workspace.resolve(strict=True)):
            return False
        private_directory(entry.parent)
        private_directory(workspace)
        row = read_marker(entry)
        return row["ephemeral"] and row["state"] == "active"
    except (OSError, ValueError, KeyError, TypeError):
        return False


def inventory(path):
    """Count allocated bytes without following symlinks or nested mounts."""
    total = 0
    protected = None
    seen = set()
    mount_points = {mount for mount, _ in mounts() if mount.is_relative_to(path)}
    root_info = path.lstat()

    def visit(parent_fd, current, info):
        nonlocal total, protected
        if current in mount_points or info.st_dev != root_info.st_dev:
            protected = "nested mount"
            return
        key = (info.st_dev, info.st_ino)
        if key not in seen:
            total += info.st_blocks * 512
            seen.add(key)
        name = current.name.lower()
        if (stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid()
                or name in {"auth.json", ".git", ".codex", "credentials", "config.toml", "archive", "rollback"}
                or name.startswith(("claim-", "observation", "receipt", "rollback", "diagnostic", "label"))
                or name.endswith((".db", ".sqlite", ".sqlite3", "-wal", "-shm"))):
            protected = protected or "protected or untrusted contents"
        if not stat.S_ISDIR(info.st_mode):
            return
        fd = os.open(current if parent_fd is None else current.name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise ValueError("cache directory changed during inspection")
            for child in os.listdir(fd):
                visit(fd, current / child, os.stat(child, dir_fd=fd, follow_symlinks=False))
        finally:
            os.close(fd)

    visit(None, path, root_info)
    return total, protected


def remove(entry):
    # Linux shutil.rmtree uses directory descriptors and will not follow symlinks.
    if not shutil.rmtree.avoids_symlink_attacks:
        raise ValueError("safe cache removal is unavailable")
    original = entry.lstat()
    claimed = entry.with_name(".cleanup-" + uuid4().hex)
    entry.rename(claimed)
    if not os.path.samestat(original, claimed.lstat()) or inventory(claimed)[1]:
        raise ValueError("cache artifact changed during reclamation")
    # A crash here leaves an unmanaged tombstone, never a reusable operation.
    shutil.rmtree(claimed)


def retain(workspace, *, recoverable=False):
    entry = workspace.parent
    row = read_marker(entry)
    if row["state"] != "active":
        raise ValueError("cache retention requires an active operation")
    write_marker(entry, entry.parent.name, "recoverable" if recoverable else "failed", ephemeral=not recoverable)


@contextmanager
def temporary(category="tmp", *, preflight=False):
    _, workspace, fd = allocate(category, preflight=preflight)
    entry = workspace.parent
    try:
        yield workspace
    except (KeyboardInterrupt, SystemExit, CancelledError):
        write_marker(entry, category, "recoverable", ephemeral=False)
        raise
    except BaseException:
        write_marker(entry, category, "failed", ephemeral=True)
        raise
    else:
        if read_marker(entry)["state"] != "active":
            return
        if inventory(entry)[1]:
            write_marker(entry, category, "recoverable", ephemeral=False)
        else:
            write_marker(entry, category, "disposable", ephemeral=True)
            remove(entry)
    finally:
        os.close(fd)


def classification(path, fd, now, thresholds):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return "active", "operation holds an exclusive lease"
    row = read_marker(path)
    if row["state"] in {"active", "recoverable"} or not row["ephemeral"]:
        return "recoverable", "operation may require its workspace"
    if row["state"] == "failed" and now - row["updated"] < thresholds["failed_retention_days"] * 86400:
        return "retained", "failed operation within retention period"
    return "disposable", "verified disposable artifact" if row["state"] == "disposable" else "failed scratch retention elapsed"


def describe(path, thresholds, *, clean=False):
    fd = None
    try:
        size, protection = inventory(path)
        if not NAME.fullmatch(path.name):
            return {"path": str(path), "bytes": size, "state": "unmanaged", "reason": "unknown artifact"}
        private_directory(path)
        fd = open_lock(path / LOCK)
        state, reason = classification(path, fd, time.time(), thresholds)
        if state == "disposable" and protection:
            state, reason = "recoverable", protection
        if state == "disposable" and clean:
            # Recheck under the exclusive artifact lease before removing anything.
            require_unchanged = read_marker(path)
            if require_unchanged["ephemeral"] and not inventory(path)[1]:
                remove(path)
                state = "removed"
    except (OSError, ValueError, KeyError, TypeError):
        size, state, reason = 0, "unmanaged", "unverified or concurrently unavailable"
    finally:
        if fd is not None:
            os.close(fd)
    return {"path": str(path), "bytes": size, "state": state, "reason": reason}


def inspect(*, clean=False):
    base = location()
    thresholds = limits()
    rows = []
    if base.exists():
        with (tree_lock(base) if clean else nullcontext()):
            for path in sorted(base.iterdir()):
                if path.name == LOCK:
                    continue
                if path.name in CATEGORIES:
                    try:
                        private_directory(path)
                        rows.extend({"category": path.name, **describe(item, thresholds, clean=clean)}
                                    for item in sorted(path.iterdir()))
                        continue
                    except (OSError, ValueError):
                        pass
                rows.append({"category": "unmanaged", **describe(path, thresholds)})
    parent = next(item for item in (base, *base.parents) if item.exists())
    usage = {category: sum(row["bytes"] for row in rows if row["category"] == category
                          and row["state"] != "removed") for category in (*CATEGORIES, "unmanaged")}
    total = sum(usage.values())
    return {"path": str(base), "filesystem": filesystem(base), "available_bytes": shutil.disk_usage(parent).free,
            "usage_bytes": total, "usage_by_category": usage, "thresholds": thresholds,
            "warning": total >= thresholds["warning_bytes"], "over_soft_limit": total >= thresholds["soft_limit_bytes"],
            "reclaimable_bytes": sum(row["bytes"] for row in rows if row["state"] == "disposable"),
            "removed_bytes": sum(row["bytes"] for row in rows if row["state"] == "removed"), "artifacts": rows}


def options(parser):
    commands = parser.add_subparsers(dest="cache_action", required=True)
    commands.add_parser("status", help="show cache capacity and artifact states")
    commands.add_parser("clean", help="clean eligible temporary artifacts").add_argument("--dry-run", action="store_true")
    run = commands.add_parser("run", help="run a build or test with a private disk-backed TMPDIR")
    run.add_argument("category", choices=CATEGORIES)
    run.add_argument("argv", nargs=argparse.REMAINDER)


def execute(args):
    if args.cache_action == "run":
        argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        if not argv:
            raise ValueError("cache run requires a command")
        try:
            with temporary(args.category, preflight=True) as path:
                subprocess.run(argv, env=environment(path), check=True)
        except subprocess.CalledProcessError as exc:
            return exc.returncode
        return 0
    print(json.dumps(inspect(clean=args.cache_action == "clean" and not args.dry_run), indent=2))
    return 0
