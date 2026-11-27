"""Audited Codex request execution and API-equivalent cost evidence for Rules."""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from . import codex_capability as codex
from .admission import CostEvidence, estimate_token_cost
from .agents import CodexBackend, run_agent, usage_limit_error
from .codex_account import LOGIN, Account
from .execution_facts import count, mapping
from .live_routing import RoutingUnavailable
from .registry import Invalid, _state_dir, _state_file

METHOD = "codex-exec-shared-edit-v1"
STANDARD = "Standard text tokens (untiered table)"


@dataclass(frozen=True)
class Invocation:
    capability: codex.Capability
    account: Account

    @property
    def version(self):
        return self.capability.version

    def current(self, cfg):
        return codex.current(cfg, self.capability) and self.account.current(cfg)


def project_check(cwd: Path):
    # exec ignores the user config but still discovers project config layers.
    # Reject any project-local Codex config rather than applying it to this policy.
    for root in (cwd, *cwd.parents):
        if root not in (Path.home().resolve(), Path("/tmp"), Path("/")) and os.path.lexists(root / ".codex"):
            raise RoutingUnavailable("codex_project_configuration_unverified")


def arguments(cfg, profile, mode):
    args = CodexBackend(cfg).command("", profile, read_only=False)[1:-1]
    i = args.index("--sandbox")
    del args[i:i + 2]
    options = list(codex.OPTIONS)
    for setting in ("features.shell_tool=false", "features.unified_exec=false"):
        i = options.index(setting)
        del options[i - 1:i + 1]
    return args + options + ["-c", 'default_permissions="orch"'] + (
        list(LOGIN) if mode == "subscription" else [])


def _denied_paths(root, account):
    return (root, Path("/proc"), *((account.source,) if account.source else ()))


def _filesystem(root, account, executable):
    # Codex starts its native sandbox helper from this same binary.
    entries = {":minimal": "read", ":workspace_roots": "write", str(executable): "read"}
    entries.update((str(path), "deny") for path in _denied_paths(root, account))
    return "{" + ",".join(f"{json.dumps(path)}={json.dumps(access)}"
                          for path, access in entries.items()) + "}"


class Backend(CodexBackend):
    bounded_cleanup = strict_json = True

    def __init__(self, cfg, invocation, root, cwd):
        super().__init__(replace(cfg, codex_bin=str(invocation.capability.path)))
        self.invocation = invocation
        self.root = root
        self.cwd = cwd
        self.environment = invocation.account.environment(root)
        self.phase = 0
        self.bad_stream = False
        self.edited = False
        self.auth_failed = False

    def command(self, prompt, profile, read_only=False):
        if read_only or not self.invocation.current(self.cfg):
            raise RoutingUnavailable("codex_invocation_context_changed")
        project_check(self.cwd)
        account = self.invocation.account
        (self.root / "codex").mkdir(mode=0o700, exist_ok=True)
        filesystem = _filesystem(self.root, account, self.invocation.capability.path)
        argv = [self.cfg.codex_bin, *arguments(self.cfg, profile, account.mode),
                "-c", f"permissions.orch.filesystem={filesystem}",
                "--", prompt]
        return account.launch(self.root, argv)

    def handle(self, obj, state, result):
        kind = obj.get("type")
        if {"model", "model_version", "reasoning_effort"} & obj.keys():
            self.bad_stream = True
            return
        if kind == "thread.started" and self.phase == 0:
            session = obj.get("thread_id")
            if isinstance(session, str) and codex.THREAD_ID.fullmatch(session):
                self.phase = 1
            else:
                self.bad_stream = True
                return
        elif kind == "turn.started" and self.phase == 1:
            self.phase = 2
        elif kind == "turn.completed" and self.phase == 2:
            usage = mapping(obj.get("usage"))
            if any(count(usage.get(key)) is None for key in ("input_tokens", "output_tokens")) or any(
                key in usage and count(usage[key]) is None for key in (
                    "cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens")
            ):
                self.bad_stream = True
                result.facts.truncated()
                return
            self.phase = 3
        elif kind in ("item.started", "item.updated", "item.completed") and self.phase == 2:
            item = mapping(obj.get("item"))
            if item.get("type") == "error":
                self.bad_stream = True
            if kind == "item.completed" and item.get("type") in ("command_execution", "file_change"):
                self.edited = True
        elif kind in ("turn.failed", "error"):
            error = mapping(obj.get("error"))
            message = error.get("message", obj.get("message", ""))
            if isinstance(message, str):
                self.auth_failed = any(marker in message.lower() for marker in ("401", "unauthorized",
                                                                               "authentication", "sign in"))
        else:
            self.bad_stream = True
            return
        super().handle(obj, state, result)

    def finish(self, result):
        # Never use the general executor's fallback to treat rollout config as
        # provider identity. Complete the local configuration check separately.
        pass

    def configured(self, result, profile):
        if self.bad_stream or self.phase != 3 or not result.session_id:
            raise RoutingUnavailable("codex_execution_evidence_missing")
        configured, digest = codex._configuration(self.cwd, result.session_id, self.invocation.version,
                                                  profile, home=self.root / "codex",
                                                  deny_paths=_denied_paths(self.root, self.invocation.account),
                                                  sandbox_executable=self.invocation.capability.path)
        return configured, digest


async def witness(cfg, invocation, profile):
    with TemporaryDirectory(prefix="orch-codex-edit-proof-", dir="/tmp") as directory:
        root = Path(directory)
        cwd = root / "project"
        cwd.mkdir()
        home = root / "runtime"
        home.mkdir(mode=0o700)
        challenge = "ORCH_VERIFY_" + secrets.token_hex(16)
        backend = Backend(cfg, invocation, home, cwd)
        prompt = (f"Create the file orch-verification.txt in the current directory with exactly "
                  f"{challenge} followed by a newline. Then reply with exactly {challenge}.")
        result = await run_agent(backend, profile, prompt, cwd, 60, 30)
        if not result.ok:
            reason = "codex_verification_usage_limit" if usage_limit_error(result) else "codex_verification_incomplete"
            raise RoutingUnavailable(reason)
        configured, digest = backend.configured(result, profile)
        try:
            with _state_dir(cwd) as fd, _state_file("orch-verification.txt", fd) as proof:
                written = proof.read(128)
        except (OSError, Invalid):
            raise RoutingUnavailable("codex_verification_edit_missing") from None
        usage = result.facts.usage("codex")
        if (not backend.edited or written != (challenge + "\n").encode()
                or result.text != challenge or usage["status"] != "complete"
                or not usage["input_tokens"] or not usage["output_tokens"]):
            raise RoutingUnavailable("codex_verification_edit_unverified")
    if not invocation.current(cfg):
        raise RoutingUnavailable("codex_invocation_context_changed")
    return {"configured": configured, "observed": {"model": None, "version": None, "effort": None},
            "verified_capabilities": ["text_input", "text_output", "workspace_edit"],
            "completed": True, "usage": {name: usage[name] for name in ("input_tokens", "output_tokens")},
            "provenance": {"completion": usage["source"], "configuration": "codex_rollout_turn_context",
                           "rollout_sha256": digest}}


TIER_SCOPE = re.compile(r"Standard text tokens; (short|long) context(?: \(<[0-9]+K context length\))?; "
                        r"(30m|12h) cache writes")


def rates(snapshot, profile):
    matches = snapshot.records(profile.model)
    if len(matches) != 1:
        return ()
    rows = [row for row in matches[0].get("pricing") or ()
            if row["kind"] == "api_list" and row["platform"] == "openai-api"
            and row["currency"] == "USD" and row["effective_from"] is None]
    if len(rows) == 1 and rows[0]["scope"] == STANDARD:
        return tuple(rows)
    tiers = [TIER_SCOPE.fullmatch(row["scope"]) for row in rows]
    required = {(context, duration) for context in ("short", "long") for duration in ("30m", "12h")}
    if len(rows) == len(required) and all(tiers) and {tier.groups() for tier in tiers} == required:
        return tuple(rows)
    return ()


def quote(snapshot, cfg, profile):
    rows = rates(snapshot, profile)
    amounts = []
    for row in rows:
        if any(row.get(field) is None for field in ("input", "output")):
            break
        input_rate = max(Decimal(row[key]) for key in ("input", "cache_read", "cache_write") if row.get(key) is not None)
        total = (input_rate * cfg.codex_input_tokens + Decimal(row["output"]) * cfg.codex_output_tokens)
        amounts.append(total / row["unit_tokens"])
    if not rows or len(amounts) != len(rows):
        return CostEvidence(None, "estimate", "codex_api_equivalent_rate_unknown")
    source = "codex_api_equivalent_maximum_standard_tier" if len(rows) > 1 else "codex_api_equivalent_token_envelope"
    return CostEvidence(float(max(amounts)), "estimate", source, price_reference=snapshot.content_hash,
                        prediction_reference=f"operator_envelope:{cfg.codex_input_tokens}:{cfg.codex_output_tokens}")


def accounted_cost(snapshot, profile, facts):
    rows = rates(snapshot, profile)
    usage = facts.usage("codex")
    if not rows or usage["status"] != "complete":
        return None
    cached = usage["cache_read_tokens"]
    # The audited JSONL schema defaults an omitted cache-write counter to zero.
    written = usage["cache_write_tokens"] or 0
    counts = {"input": usage["input_tokens"] - cached - written, "output": usage["output_tokens"],
              "cache_read": cached, "cache_write": written}
    estimates = [estimate_token_cost(counts, row, row["unit_tokens"], snapshot.content_hash,
                                     "codex_completed_turns").usd for row in rows]
    return None if None in estimates else max(estimates)
