"""Resolve Codex's saved file-backed login through the audited app-server."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from . import codex_capability as codex
from .live_routing import (
    SANDBOX_TEMP_ROOTS,
    InvocationContextChanged,
    RoutingUnavailable,
    _executable_identity,
)
from .registry import Invalid, _safe_state_path

BWRAP = Path("/usr/bin/bwrap")
LOGIN = ("-c", 'cli_auth_credentials_store="file"', "-c", 'forced_login_method="chatgpt"')
REQUESTS = (
    {"id": 0, "method": "initialize", "params": {
        "clientInfo": {"name": "orch", "version": "1"},
        "capabilities": {"experimentalApi": True},
    }},
    {"method": "initialized"},
    {"id": 1, "method": "account/read", "params": {"refreshToken": False}},
)


@dataclass(frozen=True)
class Account:
    mode: str
    binding: str = field(repr=False)
    key: str | None = field(default=None, repr=False, compare=False)
    source: Path | None = None
    stamp: tuple = ()
    launcher: tuple = ()

    def environment(self, root: Path) -> dict:
        return codex._environment(root, self.key)

    def launch(self, root: Path, arguments: list[str]) -> list[str]:
        if self.source is None:
            return arguments
        target = root / "codex" / "auth.json"
        target.parent.mkdir(mode=0o700, exist_ok=True)
        target.touch(mode=0o600, exist_ok=True)
        # The nested native tool sandbox needs /dev/null to mask denied files.
        # Bubblewrap's root bind alone leaves inherited device nodes unusable.
        return [str(BWRAP), "--die-with-parent", "--bind", "/", "/", "--dev", "/dev",
                "--ro-bind", str(self.source), str(target), *arguments]

    def context_changes(self, cfg) -> tuple[str, ...]:
        if self.mode == "api-key":
            return () if codex.configured_key() == self.key else ("credential_state",)
        try:
            path, stamp, launcher = _subscription_source(cfg)
        except RoutingUnavailable:
            try:
                _launcher_identity()
            except (OSError, ValueError):
                return ("sandbox_launcher",)
            return ("credential_state",)
        return tuple(name for name, changed in (
            ("credential_state", (path, stamp) != (self.source, self.stamp)),
            ("sandbox_launcher", launcher != self.launcher),
        ) if changed)

    def current(self, cfg) -> bool:
        return not self.context_changes(cfg)


def _subscription_source(cfg) -> tuple[Path, tuple, tuple]:
    if "CODEX_API_KEY" in os.environ or "OPENAI_API_KEY" in os.environ:
        raise RoutingUnavailable("codex_subscription_api_key_override")
    try:
        home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
        if not home.is_absolute():
            raise ValueError
        path = home / "auth.json"
        _safe_state_path(path, (cfg.cwd.resolve(strict=True), *SANDBOX_TEMP_ROOTS))
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError
        return path, _executable_identity(info), _launcher_identity()
    except FileNotFoundError as exc:
        raise RoutingUnavailable("codex_subscription_file_login_or_bubblewrap_missing") from exc
    except (OSError, ValueError, Invalid, RuntimeError) as exc:
        raise RoutingUnavailable("codex_subscription_login_path_untrusted") from exc


def _launcher_identity():
    binary = BWRAP.stat()
    if not stat.S_ISREG(binary.st_mode) or binary.st_uid != 0 or binary.st_mode & 0o022:
        raise ValueError
    return _executable_identity(binary)


def _account_scope(data: dict) -> str:
    account = data.get("account")
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        raise RoutingUnavailable("codex_subscription_authentication_unavailable")
    # Plan labels are descriptive and can change independently of account scope.
    workspace = data.get("workspaceRouting")
    if not isinstance(workspace, dict):
        raise RoutingUnavailable("codex_subscription_workspace_unverified")
    user, owner = data.get("userId"), workspace.get("chatgptAccountId")
    origin, override = workspace.get("backendOrigin"), workspace.get("accountRoutingOverride")
    if not all(isinstance(value, str) and 0 < len(value) <= 256 for value in (user, owner, origin)):
        raise RoutingUnavailable("codex_subscription_account_unverified")
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or parsed.netloc not in ("chatgpt.com", "us.chatgpt.com")
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or override not in ("NO_CONSTRAINT", "us", "us_cr")):
        raise RoutingUnavailable("codex_subscription_backend_unverified")
    return hashlib.sha256(json.dumps([user, owner, origin, override], separators=(",", ":")).encode()).hexdigest()


def resolve(cfg, capability: codex.Capability, mode: str, *, parent=None) -> Account:
    if parent is None and capability.contract and capability.contract.hardened_only:
        raise RoutingUnavailable("codex_hardened_execution_required")
    if changes := codex.context_changes(cfg, capability):
        raise InvocationContextChanged(changes)
    if mode in ("api-key", "subscription"):
        codex.require_scope(capability, mode, "shared-edit")
    if mode == "api-key":
        if key := codex.configured_key():
            return Account(mode, key, key)
        raise RoutingUnavailable("codex_api_key_required")
    if mode != "subscription":
        raise RoutingUnavailable("codex_explicit_authentication_required")
    source, stamp, launcher = _subscription_source(cfg)
    account = Account(mode, "", source=source, stamp=stamp, launcher=launcher)
    with TemporaryDirectory(prefix="orch-codex-account-", dir="/tmp") as directory:
        root = Path(directory)
        argv = [str(capability.path), "app-server", "--listen", "stdio://", *LOGIN]
        try:
            if parent is None:
                response = codex.rpc_account(account.launch(root, argv), root, REQUESTS)
            else:
                workspace, runtime = root / "project", root / "runtime"
                workspace.mkdir(mode=0o700)
                (runtime / "codex").mkdir(mode=0o700, parents=True)
                runtime.chmod(0o700)
                with parent.command(argv, workspace, runtime, account, read_only=True) as (command, fds):
                    response = codex.rpc_account(command, runtime, REQUESTS, pass_fds=fds)
            binding = _account_scope(response)
            if parent is not None and parent.provider_selection is not None:
                authority = urlsplit(response["workspaceRouting"]["backendOrigin"]).hostname
                if not any(host == authority for host, _ in parent.transport.destinations):
                    raise RoutingUnavailable("codex_hardened_provider_account_context_mismatch")
        except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
            raise RoutingUnavailable("codex_subscription_account_probe_failed") from None
    if changes := account.context_changes(cfg) or codex.context_changes(cfg, capability):
        raise InvocationContextChanged(changes)
    return Account(mode, binding, source=source, stamp=stamp, launcher=launcher)
