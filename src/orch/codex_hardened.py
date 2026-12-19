"""Closed Codex subscription parent and its fail-closed qualification boundary."""

from __future__ import annotations

import hashlib
import os
import platform
import stat
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryFile

from . import cache
from . import codex_capability, gitutil, isolation, provider_policy, provider_transport, public_validation
from .live_routing import RoutingUnavailable, _directory, _executable_identity

POLICY = "hardened-subscription-v2-private-proxy"
METHOD = "codex-exec-hardened-shared-edit-v1"
DEFAULT_CONTRACT = codex_capability.CONTRACTS["0.174.0"]
RUNTIME = DEFAULT_CONTRACT.identifier
CODE_MODE_HOST_SHA256 = DEFAULT_CONTRACT.code_mode_host_sha256


def supports(contract):
    return bool(contract and contract.code_mode_host_sha256 and contract.binary_sha256
                and contract in codex_capability.CONTRACTS.values())
# Linux UAPI values, including on Python builds without the fcntl constants.
F_ADD_SEALS = 1033
IMMUTABLE_FILE_SEALS = 0x0F  # F_SEAL_SEAL | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_WRITE
CA_BUNDLE = Path("/etc/ssl/certs/ca-certificates.crt")


def policy_context(runtime=RUNTIME):
    if not any(contract.identifier == runtime and supports(contract)
               for contract in codex_capability.CONTRACTS.values()):
        raise RoutingUnavailable("codex_hardened_runtime_unsupported")
    try:
        return {"runtime_contract": runtime,
                "broker_sha256": hashlib.sha256(Path(provider_transport.__file__).read_bytes()).hexdigest(),
                "tls_ca_bundle_sha256": _ca_digest()}
    except (isolation.IsolationUnavailable, OSError):
        raise RoutingUnavailable("codex_hardened_provider_context_unavailable") from None


def inspect_policy(selection, workspace, *, runtime=RUNTIME):
    policy = provider_policy.load(selection, workspace)
    context = policy_context(runtime)
    return policy, policy.status(selection, runtime=context["runtime_contract"], broker=context["broker_sha256"],
                                 ca_bundle=context["tls_ca_bundle_sha256"])


def qualify(capability, selection, workspace, *, validation=None):
    if (not supports(capability.contract)
            or capability.binary_sha256 != capability.contract.binary_sha256
            or capability.path is None):
        raise RoutingUnavailable("codex_hardened_runtime_unsupported")
    if capability.reason != "supported":
        raise RoutingUnavailable(capability.reason)
    runtime = capability.contract.identifier
    policy, status = inspect_policy(selection, workspace, runtime=runtime)
    if status != "approved":
        raise RoutingUnavailable(status)
    parent = ClosedParent.inspect(capability.path, transport=policy.transport, contract=capability.contract)
    if capability.contract.hardened_only and not parent.release:
        raise RoutingUnavailable("codex_hardened_release_unverified")
    if parent.executable_identity[1] != capability.binary_sha256:
        raise RoutingUnavailable("codex_hardened_executable_changed")
    status = policy.status(selection, runtime=runtime, broker=dict(parent.implementation)["transport_source"],
                           ca_bundle=parent.ca_sha256)
    if status != "approved":
        raise RoutingUnavailable(status)
    return replace(parent, provider_selection=selection, provider_workspace=workspace,
                   provider_sha256=policy.sha256,
                   validation=public_validation.Runtime.inspect(validation, workspace) if validation else None)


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


def _identity(path, *, snapshot=None):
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
                if snapshot is not None:
                    snapshot.write(chunk)
            if _executable_identity(os.fstat(stream.fileno())) != _executable_identity(info):
                raise ValueError
            return _executable_identity(info), digest.hexdigest()
    except (OSError, ValueError) as exc:
        raise RoutingUnavailable("codex_hardened_executable_untrusted") from exc


def _ca_contents():
    isolation._system_path(CA_BUNDLE)
    return CA_BUNDLE.read_bytes()


def _ca_digest():
    return hashlib.sha256(_ca_contents()).hexdigest()


def _implementation_binding():
    return tuple((label, hashlib.sha256(Path(path).read_bytes()).hexdigest()) for label, path in (
        ("launcher_source", __file__), ("isolation_source", isolation.__file__),
        ("transport_source", provider_transport.__file__),
    ))


@dataclass(frozen=True)
class ClosedParent:
    executable: Path
    helper: Path
    code_mode_host: Path
    executable_identity: tuple
    helper_identity: tuple
    code_mode_host_identity: tuple
    launcher_identity: tuple
    mounts: tuple[str, ...]
    implementation: tuple[tuple[str, str], ...]
    transport: provider_transport.Policy | None = None
    ca_sha256: str | None = None

    provider_selection: provider_policy.Selection | None = None
    provider_workspace: Path | None = None
    provider_sha256: str | None = None
    validation: public_validation.Runtime | None = None

    runtime: str = RUNTIME
    release: str | None = None

    @classmethod
    def inspect(cls, executable, *, transport=None, contract=None):
        if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() == 0:
            raise RoutingUnavailable("codex_hardened_platform_unsupported")
        helper = executable.parents[1] / "codex-resources/bwrap"
        code_mode_host = executable.with_name("codex-code-mode-host")
        try:
            code_mode_host_identity = _identity(code_mode_host)
        except RoutingUnavailable:
            raise RoutingUnavailable("codex_hardened_code_mode_host_unverified") from None
        if code_mode_host_identity[1] != (contract.code_mode_host_sha256 if contract else CODE_MODE_HOST_SHA256):
            raise RoutingUnavailable("codex_hardened_code_mode_host_unverified")
        try:
            mounts = isolation._system_mounts(development_tools=True)
            isolation._check_binary_formats()
            isolation._system_path(isolation.BWRAP)
            ca_sha256 = _ca_digest() if transport is not None else None
            executable_identity, helper_identity = _identity(executable), _identity(helper)
            if contract is not None:
                if not supports(contract) or executable_identity[1] != contract.binary_sha256:
                    raise RoutingUnavailable("codex_hardened_executable_changed")
                if contract.native_helper_sha256 and helper_identity[1] != contract.native_helper_sha256:
                    raise RoutingUnavailable("codex_hardened_native_helper_unverified")
                # Verify the distribution companion without mounting or running it.
                if contract.exec_server_sha256 and (
                        _identity(executable.with_name("codex-exec-server"))[1] != contract.exec_server_sha256):
                    raise RoutingUnavailable("codex_hardened_exec_server_unverified")
            return cls(executable, helper, code_mode_host, executable_identity, helper_identity, code_mode_host_identity,
                       _identity(isolation.BWRAP), mounts, _implementation_binding(), transport, ca_sha256,
                       runtime=contract.identifier if contract else RUNTIME,
                       release=gitutil.orch_commit() if contract and contract.hardened_only else None)
        except (isolation.IsolationUnavailable, OSError) as exc:
            raise RoutingUnavailable("codex_hardened_mount_policy_unavailable") from exc

    def binding(self):
        return {
            "policy": POLICY, "executable": self.executable_identity[1], "native_helper": self.helper_identity[1],
            "code_mode_host": self.code_mode_host_identity[1],
            "bubblewrap": self.launcher_identity[1], "mounts": list(self.mounts),
            **dict(self.implementation),
            **({"runtime_contract": self.runtime, "orch_release": self.release} if self.runtime != RUNTIME else {}),
            "tls_ca_bundle": self.ca_sha256,
            "provider_destinations": [list(item) for item in self.transport.destinations] if self.transport else None,
            "provider_policy_sha256": self.provider_sha256,
            "provider_expires_at": self.transport.expires_at if self.transport else None,
            **({"public_validation": self.validation.binding()} if self.validation else {}),
        }

    def require_current_policy(self):
        if self.provider_selection is None:
            return
        policy, status = inspect_policy(self.provider_selection, self.provider_workspace, runtime=self.runtime)
        if status != "approved":
            raise RoutingUnavailable(status)
        if policy.sha256 != self.provider_sha256 or policy.transport != self.transport:
            raise RoutingUnavailable("codex_hardened_provider_policy_mismatch")

    @contextmanager
    def command(self, argv, workspace, root, account, *, read_only, validation=False):
        import fcntl

        if (not argv or argv[0] != str(self.executable) or account.source is None
                or workspace.resolve(strict=True) != workspace or root.resolve(strict=True) != root
                or workspace.is_relative_to(root) or root.is_relative_to(workspace)
                or any(path.is_relative_to(workspace) for path in (self.executable, self.helper, self.code_mode_host))
                or account.source.is_relative_to(workspace)):
            raise RoutingUnavailable("codex_hardened_path_out_of_scope")
        if any(_identity(path) != expected for path, expected in (
                (self.executable, self.executable_identity), (self.helper, self.helper_identity),
                (isolation.BWRAP, self.launcher_identity))):
            raise RoutingUnavailable("codex_hardened_executable_changed")
        try:
            self.require_current_policy()
            if self.release and gitutil.orch_commit() != self.release:
                raise RoutingUnavailable("codex_hardened_release_changed")
            if _implementation_binding() != self.implementation:
                raise RoutingUnavailable("codex_hardened_launcher_changed")
            if self.transport is not None and not self.transport.current():
                raise RoutingUnavailable("codex_hardened_transport_policy_expired_or_undated")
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
            with ExitStack() as resources:
                if validation:
                    if self.validation is None:
                        raise RoutingUnavailable("public_validation_runtime_missing")
                    args += resources.enter_context(self.validation.mounts(workspace))
                host_fd = os.memfd_create("orch-code-mode-host", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
                host = resources.enter_context(os.fdopen(host_fd, "w+b"))
                if _identity(self.code_mode_host, snapshot=host) != self.code_mode_host_identity:
                    raise RoutingUnavailable("codex_hardened_executable_changed")
                host.flush()
                fcntl.fcntl(host_fd, F_ADD_SEALS, IMMUTABLE_FILE_SEALS)
                host.seek(0)
                args += ["--perms", "0555", "--ro-bind-data", str(host_fd), str(self.code_mode_host)]
                fd = resources.enter_context(isolation._offline_filter(native_parent=True))
                pass_fds = (fd, host_fd)
                if self.transport is not None:
                    ca = _ca_contents()
                    if hashlib.sha256(ca).hexdigest() != self.ca_sha256:
                        raise RoutingUnavailable("codex_hardened_ca_bundle_changed")
                    endpoint = resources.enter_context(provider_transport.broker(root, self.transport))
                    bootstrap = "/orch-provider-transport.py"
                    bundle = resources.enter_context(TemporaryFile(dir=root))
                    bundle.write(ca)
                    bundle.seek(0)
                    pass_fds += (bundle.fileno(),)
                    args += ["--ro-bind-data", str(bundle.fileno()), str(CA_BUNDLE),
                             "--ro-bind", provider_transport.__file__, bootstrap]
                    argv = ["/usr/bin/python3", "-I", bootstrap, str(endpoint), *argv]
                yield [*args, "--seccomp", str(fd), "--", *argv], pass_fds
        except (isolation.IsolationUnavailable, OSError) as exc:
            raise RoutingUnavailable("codex_hardened_boundary_unavailable") from exc
