"""Local verification for the Claude executor used by rules routing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path

from .admission import CostEvidence
from .agents import ClaudeBackend, run_agent
from .config import Config, PERMISSION_PROFILES
from .eligibility import Environment, LocalEvidence, LocalScope, Requirement, TaskRequirements, evaluate_eligibility
from .profiles import AgentProfile
from .registry import Registry

VALID_FOR = 24 * 60 * 60
SANDBOX_TEMP_ROOTS = (Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"))


class RoutingUnavailable(RuntimeError):
    """A safe abstention with a stable reason code."""


class InvocationContextChanged(RoutingUnavailable):
    """A failed context check with category codes, without binding values."""

    def __init__(self, changes: tuple[str, ...], *, configuration_blockers=(), phase=None):
        super().__init__("codex_invocation_context_changed")
        self.changes = changes
        self.configuration_blockers = configuration_blockers
        self.phase = phase


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Invocation:
    binary: str
    env: dict[str, str]
    version: str
    fingerprint: str

    def executor(self, cfg: Config) -> ClaudeBackend:
        backend = VerifiedClaudeBackend(replace(cfg, claude_bin=self.binary))
        backend.environment = self.env
        return backend


class VerifiedClaudeBackend(ClaudeBackend):
    """Use the assistant message's model as evidence of execution."""

    bounded_cleanup = True
    missing_model = False

    def command(self, prompt, profile, read_only=False):
        self.requested_model = profile.model
        return [*super().command(prompt, profile, read_only), "--setting-sources", "user",
                "--strict-mcp-config"]

    def handle(self, obj, state, result):
        if obj.get("type") == "system":
            # The init event may describe the requested configuration before
            # a provider completes a request.
            obj = {k: v for k, v in obj.items() if k != "model"}
        super().handle(obj, state, result)
        if obj.get("type") == "assistant":
            model = (obj.get("message") or {}).get("model")
            if isinstance(model, str) and model:
                if result.model_resolved in (None, self.requested_model):
                    result.model_resolved = model
            else:
                self.missing_model = True

    def finish(self, result):
        if self.missing_model and result.model_resolved == self.requested_model:
            result.model_resolved = None


def _settings(cwd: Path) -> list[tuple[str, str]]:
    home = Path.home()
    paths = {home / ".claude" / "settings.json", Path("/etc/claude-code/managed-settings.json")}
    if Path("/etc/claude-code/managed-mcp.json").exists():
        raise RoutingUnavailable("managed_mcp_unverified")
    managed = Path("/etc/claude-code/managed-settings.d")
    if managed.exists():
        paths.update(managed.glob("*.json"))
    for directory in (cwd, *cwd.parents):
        for name in ("settings.json", "settings.local.json"):
            paths.add(directory / ".claude" / name)
    result = []
    for path in sorted(paths):
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        settings = json.loads(raw)
        if not isinstance(settings, dict) or settings.get("enabledPlugins") or settings.keys() & {
            "env", "apiKeyHelper", "model", "modelOverrides", "awsAuthRefresh",
            "awsCredentialExport", "gcpAuthRefresh", "agent", "fallbackModel", "hooks",
            "permissions", "sandbox", "disableSandbox",
        }:
            raise RoutingUnavailable("claude_settings_unverified")
        result.append((str(path), hashlib.sha256(raw).hexdigest()))
    return result


def _executable_identity(info: os.stat_result) -> tuple:
    # Reading or executing a file can update atime without replacing the CLI.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def invocation(cfg: Config) -> Invocation:
    """Measure account and invocation context locally. No model request is made."""
    if sys.platform != "linux" or cfg.permissions != "edit" or cfg.allowed_tools or cfg.claude_args:
        raise RoutingUnavailable("invocation_scope_unsupported")
    if any(key.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "AWS_", "GOOGLE_"))
           or key in ("CLAUDE_CONFIG_DIR", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
           for key in os.environ):
        raise RoutingUnavailable("account_override_unverified")
    try:
        found = shutil.which(cfg.claude_bin)
        if found is None:
            raise RoutingUnavailable("claude_executable_unavailable")
        binary = str(Path(found).resolve(strict=True))
        file = Path(binary).stat()
        if not stat.S_ISREG(file.st_mode):
            raise RoutingUnavailable("claude_executable_unavailable")
        identity = _executable_identity(file)
        cwd = cfg.cwd.resolve(strict=True)
        search_path = tuple(Path(part) for part in os.get_exec_path())
        roots = (cwd, *SANDBOX_TEMP_ROOTS)

        def writable(path):
            return any(path.is_relative_to(root) or path.resolve().is_relative_to(root)
                       for root in roots)

        if writable(Path(found).absolute()) or any(
            not part.is_absolute() or writable(part) for part in search_path
        ):
            raise RoutingUnavailable("executable_path_unverified")
        home = Path.home()
        if any(writable(path) for path in (home, home / ".claude.json", home / ".claude",
                                           home / ".claude" / ".credentials.json", _directory())):
            raise RoutingUnavailable("attestation_storage_in_agent_write_scope")
        settings = _settings(cwd)
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "USER", "LOGNAME")
               if k in os.environ}
        env["HOME"] = str(Path.home().resolve())

        def probe(*args):
            return subprocess.run([binary, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=5, check=True).stdout

        account = json.loads(probe("auth", "status", "--json"))
        if (account.get("loggedIn") is not True or account.get("authMethod") != "claude.ai"
                or account.get("apiProvider") != "firstParty"
                or not all(isinstance(account.get(k), str) and account[k] for k in ("email", "orgId"))
                or account.get("configDirectory") != str(Path(env["HOME"]) / ".claude")):
            raise RoutingUnavailable("account_unverified")
        version = probe("--version").split()[0]
        if re.fullmatch(r"\d+(?:\.\d+)+", version) is None:
            raise RoutingUnavailable("cli_version_unverified")
        if identity != _executable_identity(Path(binary).stat()) or settings != _settings(cwd):
            raise RoutingUnavailable("invocation_context_changed")
        # Only the digest stays in the private attestation. Emails, org IDs and
        # auth output never enter SQLite, diagnostics or the execution prompts.
        fingerprint = _hash((account["email"], account["orgId"], os.getuid(), str(cwd), env,
                             binary, identity, version, settings, cfg.claude_permission_args(),
                             "rules-verified-claude-v2"))
        return Invocation(binary, env, version, fingerprint)
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, IndexError) as exc:
        raise RoutingUnavailable("account_or_environment_unverifiable") from exc


def _directory() -> Path:
    return Path.home() / ".orch" / "routing-attestations"


def _attestation_file(snapshot: Registry, profile: AgentProfile, scope: Invocation) -> Path:
    return _directory() / (_hash((snapshot.content_hash, profile.spec, scope.fingerprint)) + ".json")


def _private(info: os.stat_result, *, directory: bool = False):
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if (not check(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or (not directory and info.st_nlink != 1)):
        raise RoutingUnavailable("attestation_storage_untrusted")


def evidence(snapshot: Registry, profile: AgentProfile, scope: Invocation, now: float
             ) -> tuple[Environment, CostEvidence]:
    permission = PERMISSION_PROFILES["edit"]
    local = LocalScope("claude", scope.fingerprint, scope.version, permission, "shared")
    empty = Environment(now, cli_version=scope.version, permission=permission, workspace="shared")
    if profile.backend != "claude" or not profile.model:
        return empty, CostEvidence(None, "estimate", "profile_unverified")
    path = _attestation_file(snapshot, profile, scope)
    try:
        _private(path.parent.lstat(), directory=True)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as record:
            _private(os.fstat(record.fileno()))
            data = json.load(record)
        if not isinstance(data, dict) or "version" in data:
            raise ValueError("unsupported legacy attestation format")
        ref, timestamp, identity = data["reference"], data["verified_at"], tuple(data["identity"])
        estimate = data["estimate_usd"]
        if (type(timestamp) not in (float, int) or not isfinite(timestamp) or timestamp > now
                or type(estimate) not in (float, int) or not isfinite(estimate) or estimate <= 0
                or ref != _hash((path.name, timestamp, identity, estimate))
                or len(identity) != 3 or identity[1] != profile.model):
            raise ValueError("invalid attestation")
        attestation = LocalEvidence(identity, local, timestamp + VALID_FOR, ref, available=True,
                                    capabilities=(("text_input", True), ("text_output", True)),
                                    efforts=(profile.effort,) if profile.effort else None)
        quote = CostEvidence(estimate, "estimate", "operator_verified_profile_quote",
                             "operator-estimate-usd", "single-invocation")
    except FileNotFoundError:
        return empty, CostEvidence(None, "estimate", "attestation_missing")
    except (OSError, RoutingUnavailable, ValueError, TypeError, KeyError, OverflowError):
        return empty, CostEvidence(None, "estimate", "attestation_unverifiable")
    environment = replace(empty, scope=local, evidence=(attestation,))
    if now >= attestation.expires_at:
        quote = CostEvidence(None, "estimate", "attestation_expired")
    return environment, quote


async def verify(cfg: Config, snapshot: Registry, profile: AgentProfile, estimate: float) -> str:
    """Witness one expressly authorised call. Rules runs never invoke this workflow."""
    if profile.backend != "claude" or not profile.model:
        raise RoutingUnavailable("explicit_claude_model_required")
    if type(estimate) not in (float, int) or not isfinite(estimate) or estimate <= 0:
        raise RoutingUnavailable("positive_attempt_estimate_required")
    matches = [m for m in snapshot.as_dict()["models"] if m["model_id"] == profile.model]
    if len(matches) != 1 or matches[0]["provider"] != "anthropic":
        raise RoutingUnavailable("exact_registered_anthropic_model_required")
    model, = matches
    if model.get("published", {}).get("identity") == "moving_alias":
        raise RoutingUnavailable("exact_registered_anthropic_model_required")
    if model["backends"].get("claude") is False:
        raise RoutingUnavailable("backend_unsupported")
    scope = invocation(cfg)
    identity = (model["provider"], model["model_id"], model["version"])
    now = time.time()
    local = LocalScope("claude", scope.fingerprint, scope.version, PERMISSION_PROFILES["edit"], "shared")
    potential = LocalEvidence(identity, local, now + VALID_FOR, "verification_pending",
                              available=True, capabilities=(("text_input", True), ("text_output", True)),
                              efforts=(profile.effort,) if profile.effort else None)
    env = Environment(now, local, scope.version, local.permission, local.workspace,
                      evidence=(potential,))
    req = TaskRequirements(role=Requirement("worker", "explicit"),
                           capabilities=(Requirement("text_input", "explicit"),
                                         Requirement("text_output", "explicit")))
    checked = evaluate_eligibility(profile, req, snapshot, env)
    if checked.status != "eligible":
        raise RoutingUnavailable(checked.explanation)
    directory = _directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(directory.lstat(), directory=True)
    result = await run_agent(scope.executor(cfg), profile, "Reply ORCH_VERIFY and do not use tools.",
                             cfg.cwd, 60, 30)
    if not result.ok or result.model_resolved != profile.model:
        raise RoutingUnavailable("verification_did_not_observe_requested_model")
    if (type(result.cost_usd) not in (int, float) or not isfinite(result.cost_usd)
            or not 0 <= result.cost_usd <= estimate):
        raise RoutingUnavailable("verification_cost_missing_or_above_estimate")
    if invocation(cfg) != scope:
        raise RoutingUnavailable("invocation_context_changed")
    _private(directory.lstat(), directory=True)
    path = _attestation_file(snapshot, profile, scope)
    now = time.time()
    ref = _hash((path.name, now, identity, estimate))
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            json.dump({"identity": identity, "verified_at": now, "reference": ref,
                       "estimate_usd": estimate}, tmp)
            tmp.close()
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)
    return ref
