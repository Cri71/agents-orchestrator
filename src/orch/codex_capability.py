"""Local Codex discovery and the audited, read-only verification invocation."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from .agents import CodexBackend, run_agent
from .execution_facts import count, mapping
from .live_routing import SANDBOX_TEMP_ROOTS, InvocationContextChanged, RoutingUnavailable, _executable_identity
from .registry import Invalid, _constant, _object, _safe_state_path

AUDITED_VERSION = "0.172.0"
PROBE_LIMIT = 128 * 1024
PROBE_TIMEOUT = 4
METHOD = "codex-exec-api-key-text-v1"
KEY_ENV = "CODEX_API_KEY"
MODEL_ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,99}")
THREAD_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
EXEC_FLAGS = ("--model", "--config", "--sandbox", "--json", "--skip-git-repo-check",
              "--ignore-user-config", "--ignore-rules", "--strict-config")
MODES = ("read-only", "workspace-write", "danger-full-access")
OPTIONS = ("--ignore-user-config", "--ignore-rules", "--strict-config",
           "-c", 'approval_policy="never"', "-c", 'model_provider="openai"',
           "-c", 'web_search="disabled"', "-c", "features.shell_tool=false",
           "-c", "features.unified_exec=false", "-c", "features.multi_agent=false",
           "-c", 'shell_environment_policy.inherit="none"', "-c", "analytics.enabled=false",
           "-c", "project_root_markers=[]", "-c", "project_doc_max_bytes=0")
SYSTEM_CONFIG = tuple(Path("/etc/codex") / name for name in (
    "config.toml", "managed_config.toml", "requirements.toml",
))
VERIFICATION_ANCESTOR_CONFIG = tuple(Path(root) / name for root in ("/", "/tmp")
                                     for name in (".git", ".codex", "AGENTS.md", "AGENTS.override.md"))


@dataclass(frozen=True)
class RuntimeContract:
    identifier: str
    authentication: tuple[str, ...]
    scopes: tuple[str, ...]
    binary_sha256: str | None = None
    shared_overrides: tuple[str, ...] = ()
    shared_item_types: tuple[str, ...] = ()
    machine: str | None = None
    code_mode_host_sha256: str | None = None
    native_helper_sha256: str | None = None
    exec_server_sha256: str | None = None
    hardened_only: bool = False


SHARED_ITEM_TYPES = ("agent_message", "reasoning", "command_execution", "file_change", "mcp_tool_call",
                     "collab_tool_call", "web_search", "todo_list", "error")

# A newer runtime must pass the local configuration probe and obtain a fresh
# scoped receipt. A version advertisement alone grants neither.
CONTRACTS = {
    AUDITED_VERSION: RuntimeContract("codex-0.172.0-v1", ("api-key", "subscription"),
                                    ("disposable-read-only", "shared-edit")),
    "0.174.0": RuntimeContract("codex-0.174.0-linux-musl-v1", ("subscription",), ("shared-edit",),
                               "3ad531ae35b6619a9a6545d8d337aefb6efe9a63c7595da813a2c1e837944c1f",
                               ("features.mcp_shared_repl_cwd=false",),
                               SHARED_ITEM_TYPES, machine="x86_64",
                               code_mode_host_sha256="97fccc459ee93f9592217edeb50b203165f7a30792d817afbe5759ce159c02b1"),
    "0.177.4": RuntimeContract("codex-0.177.4-linux-musl-v1", ("subscription",), ("shared-edit",),
                               "3a06dba71debee8e224a2456767df20081b94478eae5341af05a8ba5f132885f",
                               ("features.mcp_shared_repl_cwd=false",), SHARED_ITEM_TYPES, machine="x86_64",
                               code_mode_host_sha256="474a5207b4124f527318bf391460727269e56a9654238f412009926824e62052",
                               native_helper_sha256="512b7d47b27de10e13e86525a03d43c1a85422021b013bb15dc6384ae51f6425",
                               exec_server_sha256="91440e8db05c79252bc38ecc991b327db5c84f632afc64fd1024b13e8a74e059",
                               hardened_only=True),
}


@dataclass(frozen=True)
class Capability:
    installed: bool
    path: Path | None = None
    executable: tuple | None = None
    version: str | None = None
    flags: tuple[str, ...] = ()
    sandbox_modes: tuple[str, ...] = ()
    reason: str = "codex_executable_unavailable"
    contract: RuntimeContract | None = None
    protocol_status: str = "unverified"
    configuration_blockers: tuple[str, ...] = ()
    binary_sha256: str | None = None

    def public(self) -> dict:
        return {
            "installed": self.installed, "executable": str(self.path) if self.path else None,
            "executable_identified": self.executable is not None, "version": self.version,
            "non_interactive": bool(self.flags), "flags": list(self.flags),
            "sandbox_modes": list(self.sandbox_modes),
            "reasoning_effort_setting": "model_reasoning_effort" if "--config" in self.flags else None,
            "telemetry": "jsonl_completion_and_usage" if "--json" in self.flags else "unknown",
            "verification_support": self.reason,
            "verification_configuration": "clean_home_and_workspace_with_explicit_overrides",
            "authentication": "api_key_configured" if configured_key() else "unknown",
            "runtime_contract": self.contract.identifier if self.contract else None,
            "version_recognised": self.contract is not None,
            "protocol_status": self.protocol_status,
            "contract_gate_passed": self.reason == "supported",
            "supported_authentication": list(self.contract.authentication) if self.contract else [],
            "supported_scopes": list(self.contract.scopes) if self.contract else [],
            "configuration_blockers": list(self.configuration_blockers),
            "binary_sha256": self.binary_sha256,
            "qualification_stages": {"capability": "local_no_model", "subscription_binding": "account_read_no_refresh",
                                     "requested_profile_verification": "separate_model_call_approval"},
        }


def configured_key() -> str | None:
    value = os.environ.get(KEY_ENV)
    return value if value and value == value.strip() else None


def _environment(root: Path, key: str | None = None) -> dict:
    env = {"HOME": str(root), "CODEX_HOME": str(root / "codex"), "PATH": "/usr/bin:/bin",
           "LC_ALL": "C.UTF-8"}
    if key:
        env[KEY_ENV] = key
    return env


def _binary(cfg) -> tuple[Path, tuple]:
    found = shutil.which(cfg.codex_bin)
    if not found:
        raise RoutingUnavailable("codex_executable_unavailable")
    try:
        entry = Path(found).absolute()
        path = entry.resolve(strict=True)
        roots = (cfg.cwd.resolve(strict=True), *SANDBOX_TEMP_ROOTS)
        for candidate in (entry, path):
            _safe_state_path(candidate.parent, roots)
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o022
                or info.st_uid not in (os.getuid(), Path(path.anchor).stat().st_uid)):
            raise RoutingUnavailable("codex_executable_untrusted")
        return path, _executable_identity(info)
    except (OSError, Invalid, RuntimeError, AttributeError):
        raise RoutingUnavailable("codex_executable_untrusted") from None


def _probe(path: Path, root: Path, *args) -> str:
    return _probe_output([str(path), *args], root).decode("utf-8")


def rpc_account(argv, root, requests, *, pass_fds=()):
    return _probe_output(argv, root, requests=requests, pass_fds=pass_fds)


def _probe_output(argv, root, *, requests=None, pass_fds=()):
    with subprocess.Popen(argv, cwd=root, env=_environment(root),
                          stdin=subprocess.PIPE if requests else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=pass_fds) as proc:
        try:
            timeout = 10 if requests else PROBE_TIMEOUT
            deadline = time.monotonic() + timeout
            if requests:
                proc.stdin.write(b"".join(json.dumps(req).encode() + b"\n" for req in requests))
                proc.stdin.flush()
            output = bytearray()
            consumed = 0
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(argv, timeout)
                    block = os.read(proc.stdout.fileno(), min(65536, PROBE_LIMIT + 1 - len(output)))
                    output.extend(block)
                    if len(output) > PROBE_LIMIT:
                        raise ValueError("probe exceeded output limit")
                    if not block:
                        break
                    while requests and (end := output.find(b"\n", consumed)) >= 0:
                        obj = json.loads(output[consumed:end], object_pairs_hook=_object, parse_constant=_constant)
                        consumed = end + 1
                        if isinstance(obj, dict) and type(obj.get("id")) is int and obj["id"] == 1:
                            if not isinstance(obj.get("result"), dict):
                                raise ValueError("account result unavailable")
                            os.killpg(proc.pid, signal.SIGKILL)
                            return obj["result"]
            if requests:
                raise ValueError("account response missing")
            if proc.wait(timeout=max(0, deadline - time.monotonic())):
                raise subprocess.CalledProcessError(proc.returncode, argv)
        except (OSError, ValueError, subprocess.SubprocessError):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
    return bytes(output)


def _configuration_blockers() -> tuple[str, ...]:
    return tuple(str(path) for path in (*SYSTEM_CONFIG, *VERIFICATION_ANCESTOR_CONFIG)
                 if path.exists() or path.is_symlink())


def _scope_problem(cfg, blockers=None) -> str | None:
    if sys.platform != "linux" or cfg.codex_args or cfg.allowed_tools or cfg.permissions != "edit":
        return "codex_configuration_unsupported"
    if (_configuration_blockers() if blockers is None else blockers):
        return "codex_managed_configuration_unverified"
    return None


def _local_configuration(path: Path, root: Path, contract: RuntimeContract) -> bool:
    from .codex_account import REQUESTS
    from .codex_rules import shared_options

    (root / "codex").mkdir(mode=0o700)
    filesystem = {":minimal": "read", ":workspace_roots": "write", "/proc": "deny"}
    overrides = [arg for arg in shared_options("subscription", contract) if not arg.startswith("--")]
    quoted = ",".join(f"{json.dumps(k)}={json.dumps(v)}" for k, v in filesystem.items())
    request = {"id": 1, "method": "config/read", "params": {"includeLayers": False}}
    result = _probe_output([str(path), "app-server", "--listen", "stdio://", *overrides,
                            "-c", "permissions.orch.filesystem={" + quoted + "}"],
                           root, requests=(*REQUESTS[:2], request))
    cfg = mapping(result.get("config"))
    origins = mapping(result.get("origins"))
    permission = mapping(mapping(cfg.get("permissions")).get("orch"))
    paths = mapping(permission.get("filesystem"))
    expected = {"approval_policy": "never", "model_provider": "openai", "default_permissions": "orch",
                "forced_login_method": "chatgpt", "cli_auth_credentials_store": "file",
                "project_root_markers": [], "project_doc_max_bytes": 0, "web_search": "disabled"}
    shell = mapping(cfg.get("shell_environment_policy"))
    required_origins = ({"approval_policy", "default_permissions", "forced_login_method", "model_provider",
                         "cli_auth_credentials_store", "features.multi_agent", "features.mcp_shared_repl_cwd",
                         "shell_environment_policy.inherit", "web_search"}
                        | {f"permissions.orch.filesystem.{name}" for name in filesystem})
    return (required_origins <= origins.keys()
            and all(mapping(source).get("name") == {"type": "sessionFlags"} for source in origins.values())
            and all(cfg.get(k) == v for k, v in expected.items())
            and cfg.get("sandbox_mode") is None
            and shell.get("inherit") == "none"
            and all(value is None for key, value in shell.items() if key != "inherit")
            and all(mapping(cfg.get("features")).get(k) is False for k in ("multi_agent", "mcp_shared_repl_cwd"))
            and set(mapping(cfg.get("permissions"))) == {"orch"}
            and all(permission.get(k) is None for k in ("extends", "workspace_roots", "network", "credentials"))
            and {k: v for k, v in paths.items() if k != "glob_scan_max_depth" or v is not None} == filesystem)


def inspect(cfg) -> Capability:
    try:
        path, identity = _binary(cfg)
    except RoutingUnavailable as exc:
        return Capability(str(exc) != "codex_executable_unavailable", reason=str(exc))
    try:
        with TemporaryDirectory(prefix="orch-codex-inspect-", dir="/tmp") as directory:
            root = Path(directory)
            version = re.fullmatch(r"codex-cli (\d+\.\d+\.\d+)", _probe(path, root, "--version").strip())
            help_text = _probe(path, root, "exec", "--help")
        if _binary(cfg) != (path, identity):
            return Capability(True, reason="codex_executable_changed")
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError, RoutingUnavailable):
        return Capability(True, path, identity, reason="codex_probe_unverified")
    flags = tuple(flag for flag in EXEC_FLAGS
                  if re.search(rf"(?m)^\s*(?:-[A-Za-z], )?{re.escape(flag)}(?:\s|$)", help_text))
    modes = tuple(mode for mode in MODES if re.search(rf"\b{re.escape(mode)}\b", help_text))
    observed_version = version[1] if version else None
    blockers = _configuration_blockers()
    reason = _scope_problem(cfg, blockers)
    contract = CONTRACTS.get(observed_version)
    protocol = "unverified"
    digest = None
    if reason is None and contract is None:
        reason = "codex_verification_version_unsupported"
    if reason is None and contract.machine and platform.machine() != contract.machine:
        reason = "codex_runtime_platform_unsupported"
    if reason is None and (flags != EXEC_FLAGS or "read-only" not in modes
                           or contract.binary_sha256 and "workspace-write" not in modes):
        reason = "codex_invocation_arguments_unverified"
    if reason is None and contract.binary_sha256:
        try:
            with path.open("rb") as binary:
                if _executable_identity(os.fstat(binary.fileno())) != identity:
                    raise ValueError
                sha256 = hashlib.sha256()
                for chunk in iter(lambda: binary.read(1024 * 1024), b""):
                    sha256.update(chunk)
                digest = sha256.hexdigest()
            if digest != contract.binary_sha256:
                reason = "codex_runtime_binary_unreviewed"
            else:
                with TemporaryDirectory(prefix="orch-codex-config-", dir="/tmp") as directory:
                    if not _local_configuration(path, Path(directory), contract):
                        reason = "codex_runtime_configuration_contract_unverified"
            if _binary(cfg) != (path, identity) or _scope_problem(cfg):
                reason = "codex_invocation_context_changed"
        except (OSError, ValueError, subprocess.SubprocessError, RecursionError, RoutingUnavailable):
            reason = "codex_runtime_configuration_contract_unverified"
        if reason is None:
            protocol = "reviewed_schema_and_local_configuration_checked"
    elif reason is None:
        protocol = "historically_qualified"
    return Capability(True, path, identity, observed_version, flags, modes, reason or "supported",
                      contract, protocol, blockers, digest)


def require_scope(capability, authentication, scope):
    contract = capability.contract
    if (contract is None or authentication not in contract.authentication or scope not in contract.scopes):
        raise RoutingUnavailable("codex_runtime_authentication_or_scope_unsupported")


def context_changes(cfg, capability: Capability, *, blockers=None) -> tuple[str, ...]:
    """Check the original binding and report only the mismatched component class."""
    if cfg.permissions != "edit":
        return ("permission_scope",)
    if cfg.codex_args or cfg.allowed_tools:
        return ("invocation_configuration",)
    if _scope_problem(cfg, blockers):
        return ("managed_configuration",)
    if capability.reason != "supported":
        return ("cli_version",) if capability.reason == "codex_verification_version_unsupported" else (
            "invocation_configuration",)
    contract = capability.contract
    if contract and contract.machine and platform.machine() != contract.machine:
        return ("runtime_platform",)
    try:
        if _binary(cfg) == (capability.path, capability.executable):
            return ()
    except RoutingUnavailable:
        pass
    return ("executable_identity",)


def require_current(cfg, capability: Capability, *, phase):
    blockers = _configuration_blockers()
    if changes := context_changes(cfg, capability, blockers=blockers):
        raise InvocationContextChanged(changes, configuration_blockers=blockers, phase=phase)


def current(cfg, capability: Capability) -> bool:
    """Recheck the captured launcher before using a receipt or making a call."""
    return not context_changes(cfg, capability)


def command_arguments(cfg, profile) -> list[str]:
    return CodexBackend(cfg).command("", profile, read_only=True)[1:-1] + list(OPTIONS)


class VerificationBackend(CodexBackend):
    """Use the normal executor with a one-turn, closed JSONL event contract."""

    bounded_cleanup = strict_json = True

    def __init__(self, cfg, root: Path, key: str, challenge: str):
        super().__init__(cfg)
        self.environment = _environment(root, key)
        self.challenge = challenge
        self.phase = 0
        self.answer = False
        self.items = set()

    def command(self, prompt, profile, read_only=False):
        return [self.cfg.codex_bin, *command_arguments(self.cfg, profile), prompt]

    def handle(self, obj, state, result):
        kind = obj.get("type")
        if result.events > 512:
            raise RoutingUnavailable("codex_verification_stream_invalid")
        if kind == "thread.started" and self.phase == 0:
            thread = obj.get("thread_id")
            if not isinstance(thread, str) or not THREAD_ID.fullmatch(thread):
                raise RoutingUnavailable("codex_verification_stream_invalid")
            result.session_id = thread
            self.phase = 1
        elif kind == "turn.started" and self.phase == 1:
            self.phase = 2
        elif kind in ("item.started", "item.updated", "item.completed") and self.phase == 2:
            item = mapping(obj.get("item"))
            if item.get("type") == "error":
                raise RoutingUnavailable("codex_verification_rerouted_or_failed")
            if item.get("type") not in ("reasoning", "agent_message"):
                raise RoutingUnavailable("codex_verification_unexpected_capability")
            if kind == "item.completed":
                item_id = item.get("id")
                if not isinstance(item_id, str) or item_id in self.items:
                    raise RoutingUnavailable("codex_verification_stream_invalid")
                self.items.add(item_id)
                if item.get("type") == "agent_message":
                    if self.answer or item.get("text") != self.challenge:
                        raise RoutingUnavailable("codex_verification_challenge_mismatch")
                    self.answer = True
        elif kind == "turn.completed" and self.phase == 2 and self.answer:
            usage = mapping(obj.get("usage"))
            if any(not count(usage.get(key)) for key in ("input_tokens", "output_tokens")):
                raise RoutingUnavailable("codex_verification_usage_missing")
            if any(key in usage and count(usage[key]) is None for key in (
                "cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens"
            )):
                raise RoutingUnavailable("codex_verification_usage_invalid")
            self.phase = 3
        else:
            raise RoutingUnavailable("codex_verification_stream_invalid")
        # Audited exec events carry no served model or effort. Unexpected
        # identity fields are outside the audited contract, even if they match.
        if {"model", "model_version", "reasoning_effort"} & obj.keys():
            raise RoutingUnavailable("codex_verification_stream_invalid")
        result.facts.codex(obj)

    def finish(self, result):
        # General Codex fallback intentionally accepts less precise historical logs.
        pass


def _configuration(root: Path, session: str, version: str, profile, *,
                   home: Path | None = None, deny_paths: tuple[Path, ...] = (),
                   sandbox_executable: Path | None = None, checks: dict | None = None,
                   workspace_read_only: bool = False, validation: bool = False) -> tuple[dict, str]:
    home = root / "codex" if home is None else home
    paths = list(home.glob(f"sessions/*/*/*/rollout-*-{session}.jsonl"))
    if len(paths) != 1:
        raise RoutingUnavailable("codex_verification_rollout_missing")
    path = paths[0]
    try:
        if path.resolve(strict=True) != path:
            raise ValueError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise ValueError
            raw = file.read(4_000_001)
        if len(raw) > 4_000_000:
            raise ValueError
        meta, turn = [], []
        for line in raw.decode("utf-8").splitlines():
            row = json.loads(line, object_pairs_hook=_object, parse_constant=_constant)
            if not isinstance(row, dict):
                raise TypeError
            data = mapping(row.get("payload"))
            if row.get("type") == "session_meta":
                meta.append(data)
            if row.get("type") == "turn_context":
                turn.append(data)
            if data.get("type") in ("model_reroute", "turn_aborted"):
                raise ValueError
        record, = meta
        config, = turn
    except (OSError, ValueError, TypeError, RuntimeError):
        raise RoutingUnavailable("codex_verification_rollout_invalid") from None
    permission = mapping(config.get("permission_profile"))
    filesystem = mapping(permission.get("file_system"))
    entries = filesystem.get("entries")
    read_only = (permission.get("type") == "managed" and permission.get("network") == "restricted"
                 and filesystem.get("type") == "restricted" and isinstance(entries, list)
                 and all(mapping(entry).get("access") in ("read", "deny") for entry in entries))
    sandbox_ok = read_only
    if deny_paths:
        from .public_validation import RUNTIME, SCRATCH

        writes, denies = [], []
        scratch_write = runtime_read = False
        reads_limited = True
        for entry in entries if isinstance(entries, list) else ():
            path = mapping(mapping(entry).get("path"))
            access = mapping(entry).get("access")
            if validation and path == {"type": "path", "path": str(SCRATCH)} and access == "write":
                scratch_write = True
            elif validation and path == {"type": "path", "path": str(RUNTIME)} and access == "read":
                runtime_read = True
            elif access == "write":
                writes.append(path)
            elif access == "deny":
                if path.get("type") == "path":
                    denies.append(path.get("path"))
            elif access != "read" or not (
                _workspace_write(path, root)
                or _workspace_metadata_read(path, root)
                or path == {"type": "special", "value": {"kind": "minimal"}}
                or path == {"type": "path", "path": str(sandbox_executable)}
            ):
                reads_limited = False
        sandbox_ok = (permission.get("type") == "managed" and permission.get("network") == "restricted"
                      and filesystem.get("type") == "restricted" and reads_limited
                      and (not validation or scratch_write and runtime_read)
                      and (not writes if workspace_read_only else
                           writes and all(_workspace_write(path, root) for path in writes))
                      and all(str(path) in denies for path in deny_paths))
    matched = {
        "root_session_valid": (record.get("id") == session and record.get("session_id") == session
                               and not any(record.get(field) for field in ("forked_from_id", "parent_thread_id"))),
        "model_match": config.get("model") == profile.model,
        "effort_match": config.get("effort") == profile.effort and "reasoning_effort" not in config,
        "invocation_configuration_valid": (
            record.get("cli_version") == version and record.get("model_provider") == "openai"
            and record.get("cwd") == str(root) and config.get("cwd") == str(root)
            and config.get("approval_policy") == "never" and bool(sandbox_ok)
        ),
    }
    if checks is not None:
        checks.update(matched)
    if not all(matched.values()):
        raise RoutingUnavailable("codex_verification_configuration_mismatch")
    return {"model": config["model"], "effort": config["effort"]}, hashlib.sha256(raw).hexdigest()


def _workspace_write(path: dict, root: Path) -> bool:
    value = mapping(path.get("value"))
    return ((path.get("type") == "special" and value == {"kind": "project_roots"})
            or (path.get("type") == "path" and path.get("path") == str(root)))


def _workspace_metadata_read(path: dict, root: Path) -> bool:
    # Codex may add read-only carveouts for protected project metadata.
    for name in (".git", ".agents", ".codex"):
        if (path == {"type": "special", "value": {"kind": "project_roots", "subpath": name}}
                or path == {"type": "path", "path": str(root / name)}):
            return True
    return False


async def witness(cfg, capability: Capability, profile, key: str) -> dict:
    """Return configuration and completed request facts, with served identity unknown."""
    if not current(cfg, capability) or configured_key() != key:
        raise RoutingUnavailable("codex_invocation_context_changed")
    with TemporaryDirectory(prefix="orch-codex-verify-", dir="/tmp") as directory:
        root = Path(directory)
        challenge = "ORCH_VERIFY_" + secrets.token_hex(16)
        backend = VerificationBackend(replace(cfg, codex_bin=str(capability.path)), root, key, challenge)
        prompt = f"Reply with exactly {challenge}. Do not use any tools."
        try:
            result = await run_agent(backend, profile, prompt, root, 60, 30, read_only=True)
        except (ValueError, OSError, RecursionError):
            raise RoutingUnavailable("codex_verification_stream_invalid") from None
        if not result.ok or backend.phase != 3 or not result.session_id:
            raise RoutingUnavailable("codex_verification_incomplete")
        configured, rollout_hash = _configuration(root, result.session_id, capability.version, profile)
        usage = result.facts.usage("codex")
        if usage["status"] == "ambiguous":
            raise RoutingUnavailable("codex_verification_usage_invalid")
    if not current(cfg, capability) or configured_key() != key:
        raise RoutingUnavailable("codex_invocation_context_changed")
    return {
        "configured": configured, "observed": {"model": None, "version": None, "effort": None},
        "verified_capabilities": ["text_input", "text_output"], "completed": True,
        "usage": {name: usage[name] for name in ("input_tokens", "output_tokens")},
        "provenance": {"completion": usage["source"], "configuration": "codex_rollout_turn_context",
                       "rollout_sha256": rollout_hash},
    }
