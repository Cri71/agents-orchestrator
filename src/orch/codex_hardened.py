"""Closed Codex subscription parent and its fail-closed qualification boundary."""

from __future__ import annotations

import hashlib
import os
import platform
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import isolation
from .live_routing import RoutingUnavailable, _directory, _executable_identity

POLICY = "hardened-subscription-v1-offline"
METHOD = "codex-exec-hardened-shared-edit-v1"
RUNTIME = "codex-0.174.0-linux-musl-v1"


def qualify(capability):
    """No real subscription transport has passed qualification for this policy."""
    if not capability.contract or capability.contract.identifier != RUNTIME:
        raise RoutingUnavailable("codex_hardened_runtime_unsupported")
    raise RoutingUnavailable("codex_hardened_transport_unqualified")


def validate_run_paths(cfg):
    workspace = cfg.cwd.resolve(strict=True)
    paths = (cfg.db_path, cfg.registry_path, cfg.evidence_db, cfg.evidence_archive,
             _directory(), sys.executable, __file__)
    if (Path.home().resolve().is_relative_to(workspace)
            or any(path is not None and Path(path).resolve().is_relative_to(workspace) for path in paths)):
        raise RoutingUnavailable("codex_hardened_trusted_path_inside_workspace")
    try:
        isolation._check_workspace(workspace)
    except isolation.IsolationUnavailable as exc:
        raise RoutingUnavailable("codex_hardened_workspace_untrusted") from exc


def workspace_identity(workspace):
    info = workspace.stat()
    return info.st_dev, info.st_ino


def _identity(path):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_mode & 0o111
                or info.st_mode & 0o022 or info.st_uid not in (0, os.getuid())):
            raise ValueError
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError
            digest = hashlib.sha256()
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
            return _executable_identity(info), digest.hexdigest()
    except (OSError, ValueError) as exc:
        raise RoutingUnavailable("codex_hardened_executable_untrusted") from exc


@dataclass(frozen=True)
class ClosedParent:
    executable: Path
    helper: Path
    executable_identity: tuple
    helper_identity: tuple
    launcher_identity: tuple
    mounts: tuple[str, ...]

    @classmethod
    def inspect(cls, executable):
        if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() == 0:
            raise RoutingUnavailable("codex_hardened_platform_unsupported")
        helper = executable.parents[1] / "codex-resources/bwrap"
        try:
            mounts = isolation._system_mounts(development_tools=True)
            isolation._check_binary_formats()
            isolation._system_path(isolation.BWRAP)
            return cls(executable, helper, _identity(executable), _identity(helper),
                       _identity(isolation.BWRAP), mounts)
        except (isolation.IsolationUnavailable, OSError) as exc:
            raise RoutingUnavailable("codex_hardened_mount_policy_unavailable") from exc

    def binding(self):
        return {
            "policy": POLICY, "executable": self.executable_identity[1], "native_helper": self.helper_identity[1],
            "bubblewrap": self.launcher_identity[1], "mounts": list(self.mounts),
            "launcher_source": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "isolation_source": hashlib.sha256(Path(isolation.__file__).read_bytes()).hexdigest(),
        }

    @contextmanager
    def command(self, argv, workspace, root, account, *, read_only):
        if (not argv or argv[0] != str(self.executable) or account.source is None
                or workspace.resolve(strict=True) != workspace or root.resolve(strict=True) != root
                or workspace.is_relative_to(root) or root.is_relative_to(workspace)
                or self.executable.is_relative_to(workspace) or self.helper.is_relative_to(workspace)
                or account.source.is_relative_to(workspace)):
            raise RoutingUnavailable("codex_hardened_path_out_of_scope")
        if any(_identity(path) != expected for path, expected in (
                (self.executable, self.executable_identity), (self.helper, self.helper_identity),
                (isolation.BWRAP, self.launcher_identity))):
            raise RoutingUnavailable("codex_hardened_executable_changed")
        try:
            isolation._check_workspace(workspace)
            isolation._check_workspace(root)
            isolation._no_submounts(self.mounts)
            if _executable_identity(account.source.lstat()) != account.stamp:
                raise RoutingUnavailable("codex_hardened_credential_changed")
            args = [str(isolation.BWRAP), "--unshare-all", "--unshare-user", "--cap-drop", "ALL",
                    "--new-session", "--die-with-parent", "--clearenv"]
            for path in self.mounts:
                args += ["--ro-bind", path, path]
            args += ["--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                     "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
                     "--tmpfs", "/tmp", "--bind", str(root), str(root),
                     "--ro-bind" if read_only else "--bind", str(workspace), str(workspace)]
            git = workspace / ".git"
            if os.path.lexists(git):
                if not stat.S_ISDIR(git.lstat().st_mode):
                    raise RoutingUnavailable("codex_hardened_git_directory_untrusted")
                args += ["--ro-bind", str(git), str(git)]
            args += ["--ro-bind", str(self.executable), str(self.executable),
                     "--ro-bind", str(self.helper), str(self.helper),
                     "--ro-bind", str(account.source), str(root / "codex/auth.json"),
                     "--chdir", str(workspace)]
            env = {**account.environment(root), **isolation.DEVELOPMENT_ENV}
            for key, value in env.items():
                args += ["--setenv", key, value]
            with isolation._offline_filter() as fd:
                yield [*args, "--seccomp", str(fd), "--", *argv], (fd,)
        except (isolation.IsolationUnavailable, OSError) as exc:
            raise RoutingUnavailable("codex_hardened_boundary_unavailable") from exc
