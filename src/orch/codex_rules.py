"""Audited Codex request execution and API-equivalent cost evidence for Rules."""

from __future__ import annotations

import json
import os
import pwd
import re
import secrets
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from . import cache
from . import codex_capability as codex
from . import codex_hardened, isolation, public_validation
from .admission import CostEvidence, estimate_token_cost
from .agents import CodexBackend, run_agent, usage_limit_error
from .codex_account import LOGIN, Account
from .execution_facts import count, mapping
from .live_routing import InvocationContextChanged, RoutingUnavailable
from .registry import Invalid, _state_dir, _state_file

LEGACY_METHOD = "codex-exec-shared-edit-v1"
METHOD = "codex-exec-shared-edit-v2"
PROOF_NAME = "orch-verification.txt"
TOOL_STATUSES = {
    "file_change": ("in_progress", "completed", "failed"),
    "command_execution": ("in_progress", "completed", "failed", "declined"),
}
ITEM_EVENTS = ("item.started", "item.updated", "item.completed")
ORDERED_EVENTS = ("thread.started", "turn.started", "turn.completed", *ITEM_EVENTS)
STANDARD = "Standard text tokens (untiered table)"
USAGE_KEYS = ("input_tokens", "output_tokens", "cached_input_tokens",
              "cache_write_input_tokens", "reasoning_output_tokens")
CONFIGURATION_REASONS = {
    "root_session_valid": "codex_verification_root_session_mismatch",
    "model_match": "codex_verification_model_mismatch",
    "effort_match": "codex_verification_effort_mismatch",
    "invocation_configuration_valid": "codex_verification_configuration_mismatch",
}


@dataclass(frozen=True)
class Invocation:
    capability: codex.Capability
    account: Account
    parent: codex_hardened.ClosedParent | None = None

    @classmethod
    def resolve(cls, cfg, capability, authentication, *, hardened=False, provider_policy=None, validation=None):
        from .codex_account import resolve

        if cfg.codex_execution is None and not hardened:
            return cls(capability, resolve(cfg, capability, authentication))
        if authentication != "subscription":
            raise RoutingUnavailable("codex_hardened_subscription_required")
        parent = codex_hardened.qualify(capability, provider_policy or cfg.provider_policy, cfg.cwd,
                                      validation=validation or cfg.public_validation)
        return cls(capability, resolve(cfg, capability, authentication, parent=parent), parent)

    @property
    def version(self):
        return self.capability.version

    def context_changes(self, cfg) -> tuple[str, ...]:
        return codex.context_changes(cfg, self.capability) or self.account.context_changes(cfg)

    def current(self, cfg):
        return not self.context_changes(cfg)

    def require_current(self, cfg, *, phase="before_launch"):
        codex.require_current(cfg, self.capability, phase=phase)
        if changes := self.account.context_changes(cfg):
            raise InvocationContextChanged(changes)
        codex.require_scope(self.capability, self.account.mode, "shared-edit")
        if self.parent is not None:
            self.parent.require_current_policy()


def project_check(cwd: Path, *, hardened=False):
    # The closed parent mounts the managed checkout, never its host home.
    # Batch case HOME is private and differs from the account's host home.
    excluded = {Path.home().resolve(), Path("/tmp"), Path("/")}
    if hardened and (cache.is_checkout(cwd) or cache.is_temporary(cwd.parent)):
        excluded.add(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    for root in (cwd, *cwd.parents):
        if root not in excluded and os.path.lexists(root / ".codex"):
            raise RoutingUnavailable("codex_project_configuration_unverified")


def shared_options(mode, contract=None):
    options = list(codex.OPTIONS)
    for setting in ("features.shell_tool=false", "features.unified_exec=false"):
        i = options.index(setting)
        del options[i - 1:i + 1]
    if contract is not None:
        for override in contract.shared_overrides:
            options += ["-c", override]
    return options + ["-c", 'default_permissions="orch"'] + (list(LOGIN) if mode == "subscription" else [])


def hardened_tool_environment(*, validation=False):
    env = {**isolation.DEVELOPMENT_ENV, **(public_validation.environment() if validation else {})}
    entries = ",".join(f"{key}={json.dumps(value)}" for key, value in env.items())
    return f"shell_environment_policy.set={{{entries}}}"


def arguments(cfg, profile, mode, contract=None, *, hardened=False, validation=False):
    args = CodexBackend(cfg).command("", profile, read_only=False)[1:-1]
    i = args.index("--sandbox")
    del args[i:i + 2]
    options = shared_options(mode, contract)
    if hardened:
        options += ["-c", hardened_tool_environment(validation=validation)]
    return args + options


def _denied_paths(root, account):
    return (root, Path("/proc"), *((account.source,) if account.source else ()))


def _filesystem(root, account, executable, *, read_only=False, validation=False):
    # Codex starts its native sandbox helper from this same binary.
    entries = {":minimal": "read", ":workspace_roots": "read" if read_only else "write", str(executable): "read"}
    if validation:
        entries.update({str(public_validation.RUNTIME): "read", str(public_validation.SCRATCH): "write"})
    entries.update((str(path), "deny") for path in _denied_paths(root, account))
    return "{" + ",".join(f"{json.dumps(path)}={json.dumps(access)}"
                          for path, access in entries.items()) + "}"


class Backend(CodexBackend):
    bounded_cleanup = strict_json = True

    def __init__(self, cfg, invocation, root, cwd, *, before_launch=None, role=None, before_spawn=None):
        super().__init__(cfg)
        self.invocation = invocation
        self.root = root
        self.cwd = cwd
        self.before_launch = before_launch
        self.before_spawn = before_spawn
        self.validation = (invocation.parent.validation
                           if invocation.parent and role in ("worker", "reviewer") else None)
        self.validation_events = public_validation.CommandEvents() if self.validation else None
        self.workspace_read_only = False
        self.environment = invocation.account.environment(root)
        self.phase = 0
        self.bad_stream = False
        self.stream_rejection = None
        self.edit_event_seen = False
        self.first_tool_failure = None
        self.observed_edits = dict.fromkeys(TOOL_STATUSES, 0)
        self.edits = dict.fromkeys(TOOL_STATUSES, 0)
        self.edit_statuses = {kind: {} for kind in TOOL_STATUSES}
        self.turn_usage = None
        self.reply_count = 0
        self.last_reply = None
        self.pending_replies = set()
        self.completed_replies = set()
        self.reply_attributed = True
        self.auth_failed = False

    def command(self, prompt, profile, read_only=False):
        if read_only and self.invocation.parent is None:
            raise InvocationContextChanged(("permission_scope",))
        self.invocation.require_current(self.cfg)
        project_check(self.cwd, hardened=self.invocation.parent is not None)
        account = self.invocation.account
        (self.root / "codex").mkdir(mode=0o700, exist_ok=True)
        self.workspace_read_only = read_only
        filesystem = _filesystem(self.root, account, self.invocation.capability.path, read_only=read_only,
                                 validation=self.validation is not None)
        if self.validation:
            prompt += public_validation.instructions("reviewer" if read_only else "worker")
        argv = [str(self.invocation.capability.path), *arguments(self.cfg, profile, account.mode, self.invocation.capability.contract,
                                                   hardened=self.invocation.parent is not None,
                                                   validation=self.validation is not None),
                "-c", f"permissions.orch.filesystem={filesystem}",
                "--", prompt]
        command = argv if self.invocation.parent else account.launch(self.root, argv)
        if self.before_launch is not None:
            self.before_launch()
            self.invocation.require_current(self.cfg)
            project_check(self.cwd, hardened=self.invocation.parent is not None)
        return command

    @contextmanager
    def launcher(self, command, cwd, *, read_only):
        if self.invocation.parent:
            boundary = self.invocation.parent.command(
                command, cwd, self.root, self.invocation.account, read_only=read_only,
                **({"validation": True} if self.validation else {}))
        else:
            boundary = super().launcher(command, cwd, read_only=read_only)
        with boundary as launch:
            if self.before_spawn is not None:
                self.before_spawn()
            yield launch

    def _reject(self, category, result, obj):
        self.bad_stream = True
        if category == "item_thread_mismatch" and self.validation_events:
            self.validation_events.diagnostics.add("root_attribution_mismatch")
        if self.stream_rejection is None:
            kind = obj.get("type")
            item = mapping(obj.get("item"))
            contract = self.invocation.capability.contract
            item_types = (contract.shared_item_types if contract and contract.shared_item_types
                          else (*TOOL_STATUSES, "agent_message", "reasoning", "error"))
            roots = [row["thread_id"] for row in (obj, item) if "thread_id" in row]
            self.stream_rejection = {
                "category": category, "position": result.events, "stage": self.phase,
                "event_type": kind if kind in (*ORDERED_EVENTS, "error", "turn.failed") else "unknown",
                "item_type": (item["type"] if item.get("type") in item_types else "unknown") if item else None,
                "root_attributed": all(root == result.session_id for root in roots)
                if roots and result.session_id else None,
            }

    def _observe_tool(self, kind, item):
        item_type = item.get("type")
        if kind in ITEM_EVENTS and item_type in tuple(TOOL_STATUSES):
            self.edit_event_seen = True
        if kind != "item.completed" or self.first_tool_failure is not None:
            return
        for field, markers in (
            ("message", (("code mode is unavailable", "code_mode_unavailable"),)),
            ("aggregated_output", (("read-only file system", "read_only_filesystem"),
                                   ("permission denied", "permission_denied"))),
        ):
            output = item.get(field)
            if isinstance(output, str) and (item_type == "error" or item_type in tuple(TOOL_STATUSES)):
                for marker, category in markers:
                    if marker in output[:1024].lower():
                        self.first_tool_failure = category
                        return
        if item_type in tuple(TOOL_STATUSES):
            status = item.get("status")
            if status in ("failed", "declined"):
                self.first_tool_failure = status
            elif item_type == "command_execution" and count(item.get("exit_code")) not in (None, 0):
                self.first_tool_failure = "nonzero_exit"

    def handle(self, obj, state, result):
        kind = obj.get("type")
        self._observe_tool(kind, mapping(obj.get("item")))
        if {"model", "model_version", "reasoning_effort"} & obj.keys():
            self._reject("unexpected_identity_field", result, obj)
            return
        if kind == "thread.started" and self.phase == 0:
            session = obj.get("thread_id")
            if isinstance(session, str) and codex.THREAD_ID.fullmatch(session):
                self.phase = 1
            else:
                self._reject("invalid_root_thread", result, obj)
                return
        elif kind == "turn.started" and self.phase == 1:
            self.phase = 2
        elif kind == "turn.completed" and self.phase == 2:
            usage = mapping(obj.get("usage"))
            if "usage" in obj:
                self.turn_usage = {key: count(usage.get(key)) for key in USAGE_KEYS if key in usage}
            if any(count(usage.get(key)) is None for key in USAGE_KEYS[:2]) or any(
                key in usage and count(usage[key]) is None for key in USAGE_KEYS[2:]
            ):
                self._reject("invalid_terminal_usage", result, obj)
                result.facts.truncated()
                return
            self.phase = 3
        elif kind in ITEM_EVENTS and self.phase == 2:
            item = mapping(obj.get("item"))
            if not item or not isinstance(item.get("type"), str):
                self._reject("invalid_item", result, obj)
                return
            item_type = item["type"]
            contract = self.invocation.capability.contract
            if (contract and contract.shared_item_types
                    and any(row.get("thread_id", result.session_id) != result.session_id for row in (obj, item))):
                self._reject("item_thread_mismatch", result, obj)
                return
            if contract and contract.shared_item_types and item_type not in contract.shared_item_types:
                self._reject("unknown_item_type", result, obj)
                return
            if item_type == "error":
                self._reject("error_item", result, obj)
            if self.validation_events and not self.bad_stream:
                self.validation_events.observe(kind, item, unbound_turn="turn_id" in obj,
                                               unbound_attempt="attempt_id" in obj)
            if item_type == "agent_message":
                self._reply(kind, obj, item, result.session_id)
            if isinstance(item_type, str) and item_type in TOOL_STATUSES:
                self.observed_edits[item_type] += 1
                if kind == "item.completed":
                    self._completed_tool(item_type, item)
        elif kind in ("turn.failed", "error"):
            self._reject("terminal_failure", result, obj)
            error = mapping(obj.get("error"))
            message = error.get("message", obj.get("message", ""))
            if isinstance(message, str):
                self.auth_failed = any(marker in message.lower() for marker in ("401", "unauthorized",
                                                                               "authentication", "sign in"))
        else:
            category = "invalid_order" if kind in ORDERED_EVENTS else "unknown_event"
            self._reject(category, result, obj)
            return
        super().handle(obj, state, result)

    def _completed_tool(self, kind, item):
        status = item.get("status")
        label = status if status in TOOL_STATUSES[kind] else "unknown"
        statuses = self.edit_statuses[kind]
        statuses[label] = statuses.get(label, 0) + 1
        if label == "completed" and (kind == "file_change" or count(item.get("exit_code")) == 0):
            self.edits[kind] += 1

    def _reply(self, kind, event, item, session):
        item_id = item.get("id")
        if (not isinstance(item_id, str) or not item_id or item_id in self.completed_replies
                or any("turn_id" in row or row.get("thread_id", session) != session
                       for row in (event, item))):
            self.reply_attributed = False
            return
        if kind != "item.completed":
            self.pending_replies.add(item_id)
            return
        self.pending_replies.discard(item_id)
        self.completed_replies.add(item_id)
        self.reply_count += 1
        text = item.get("text")
        self.last_reply = text if isinstance(text, str) else None

    def finish(self, result):
        # Never use the general executor's fallback to treat rollout config as
        # provider identity. Complete the local configuration check separately.
        pass

    def configured(self, result, profile, *, checks=None):
        if not result.session_id or (checks is None and (self.bad_stream or self.phase != 3)):
            raise RoutingUnavailable("codex_execution_evidence_missing")
        configured, digest = codex._configuration(self.cwd, result.session_id, self.invocation.version,
                                                  profile, home=self.root / "codex",
                                                  deny_paths=_denied_paths(self.root, self.invocation.account),
                                                  sandbox_executable=self.invocation.capability.path, checks=checks,
                                                  workspace_read_only=self.workspace_read_only,
                                                  validation=self.validation is not None)
        return configured, digest


def verification_diagnostics() -> dict:
    return {
        "kind": "codex_shared_edit_verification", "result": "unverified",
        "cli_version": None, "cli_exit_code": None, "process_started": None,
        "launcher_termination": None, "reasons": [],
        "checks": dict.fromkeys((
            "cli_completed", "structured_stream_valid", *CONFIGURATION_REASONS,
            "completed_edit_event", "proof_absent_before", "proof_file_exists", "proof_content_match",
            "final_reply_attributed", "final_reply_complete", "reply_match",
            "usage_event_present", "input_tokens_valid", "output_tokens_valid", "usage_complete",
        )),
        "observations": {},
    }


async def witness(cfg, invocation, profile, *, diagnostics=None, before_spawn=None):
    report = verification_diagnostics() if diagnostics is None else diagnostics
    checks, reasons = report["checks"], report["reasons"]
    report["cli_version"] = invocation.version
    contract = invocation.capability.contract
    report["runtime_contract"] = contract.identifier if contract else None
    scratch = cache.temporary() if invocation.parent else TemporaryDirectory(prefix="orch-codex-edit-proof-", dir="/tmp")
    with scratch as directory, ExitStack() as stack:
        root = Path(directory)
        cwd = root / "project"
        cwd.mkdir(mode=0o700)
        home = root / "runtime"
        home.mkdir(mode=0o700)
        workspace = stack.enter_context(_state_dir(cwd))
        try:
            os.stat(PROOF_NAME, dir_fd=workspace, follow_symlinks=False)
        except FileNotFoundError:
            checks["proof_absent_before"] = True
        else:
            checks["proof_absent_before"] = False
            reasons.append("codex_verification_proof_preexisting")
            raise RoutingUnavailable(reasons[0])
        challenge = "ORCH_VERIFY_" + secrets.token_hex(16)
        backend = Backend(cfg, invocation, home, cwd, before_spawn=before_spawn)
        prompt = (f"Create the file {PROOF_NAME} in the current directory with exactly "
                  f"{challenge} followed by a newline. Then reply with exactly {challenge}.")
        try:
            result = await run_agent(backend, profile, prompt, cwd, 60, 30)
        except (OSError, ValueError, TypeError, RecursionError):
            reasons.append("codex_verification_stream_invalid")
            raise RoutingUnavailable(reasons[0]) from None
        checks["cli_completed"] = result.ok
        report["cli_exit_code"] = result.exit_code
        report["process_started"] = result.facts.process_started
        report["launcher_termination"] = result.facts.termination
        if not result.ok:
            reasons.append("codex_verification_usage_limit" if usage_limit_error(result)
                           else "codex_verification_incomplete")
        checks["structured_stream_valid"] = not backend.bad_stream and backend.phase == 3
        rejection = backend.stream_rejection
        if result.error in ("invalid_structured_output", "structured_line_too_long"):
            checks["structured_stream_valid"] = False
            if rejection is None:
                category = "invalid_jsonl" if result.error == "invalid_structured_output" else result.error
                rejection = {"category": category, "position": result.events + 1, "stage": backend.phase}
        elif rejection is None and backend.phase != 3:
            rejection = {"category": "missing_terminal_completion", "position": result.events, "stage": backend.phase}
        if rejection is not None:
            report["observations"]["stream_rejection"] = rejection
        try:
            configured, digest = backend.configured(result, profile, checks=checks)
        except RoutingUnavailable as exc:
            mismatches = [reason for check, reason in CONFIGURATION_REASONS.items() if checks[check] is False]
            reasons.extend(mismatches or [str(exc)])
            if not result.session_id:
                checks["root_session_valid"] = False
                reasons.append(CONFIGURATION_REASONS["root_session_valid"])
        _check_edit(cwd, workspace, challenge, backend, result, report)
        usage = result.facts.usage("codex")
        _check_usage(backend.turn_usage, usage, report)
        if not checks["structured_stream_valid"]:
            reasons.append("codex_verification_stream_invalid")
        if reasons:
            raise RoutingUnavailable(reasons[0])
    invocation.require_current(cfg, phase="after_process_exit")
    return {"configured": configured, "observed": {"model": None, "version": None, "effort": None},
            "verified_capabilities": ["text_input", "text_output", "workspace_edit"],
            "completed": True, "usage": {name: usage[name] for name in ("input_tokens", "output_tokens")},
            "provenance": {"completion": usage["source"], "configuration": "codex_rollout_turn_context",
                           "rollout_sha256": digest, "edit": "fresh_workspace_challenge",
                           "reply": "last_completed_root_assistant_message"}}


def _check_edit(cwd, workspace, challenge, backend, result, report):
    checks, reasons, observations = report["checks"], report["reasons"], report["observations"]
    checks["completed_edit_event"] = any(backend.edits.values())
    observations["observed_edit_events"] = backend.observed_edits
    observations["edit_event_seen"] = backend.edit_event_seen
    observations["first_tool_failure"] = backend.first_tool_failure
    observations["completed_edit_events"] = backend.edits
    observations["terminal_tool_statuses"] = backend.edit_statuses
    observations["rejected_edit_events"] = {
        kind: sum(statuses.values()) - statuses.get("unknown", 0) - backend.edits[kind]
        for kind, statuses in backend.edit_statuses.items()
    }
    if result.ok:
        _check_proof(cwd, workspace, (challenge + "\n").encode(), report)
    checks["final_reply_attributed"] = backend.reply_attributed and checks["root_session_valid"] is True
    checks["final_reply_complete"] = backend.last_reply is not None and not backend.pending_replies
    checks["reply_match"] = checks["final_reply_complete"] and backend.last_reply == challenge
    observations["completed_assistant_messages"] = backend.reply_count
    observations["last_assistant_message_match"] = backend.last_reply == challenge
    observations["accumulated_response_match"] = result.text == challenge
    if not checks["final_reply_attributed"]:
        reasons.append("codex_verification_reply_attribution_mismatch")
    if not checks["final_reply_complete"]:
        reasons.append("codex_verification_reply_incomplete")
    elif not checks["reply_match"]:
        reasons.append("codex_verification_reply_mismatch")


def _check_proof(cwd, workspace, expected, report):
    checks, reasons, observations = report["checks"], report["reasons"], report["observations"]
    observations["expected_proof_length"] = len(expected)
    try:
        with _state_dir(cwd) as current:
            if cwd.resolve(strict=True) != cwd or not os.path.samestat(os.fstat(workspace), os.fstat(current)):
                raise Invalid("verification workspace was replaced")
    except (OSError, Invalid, RuntimeError):
        reasons.append("codex_verification_proof_workspace_changed")
        return
    try:
        info = os.stat(PROOF_NAME, dir_fd=workspace, follow_symlinks=False)
    except FileNotFoundError:
        checks["proof_file_exists"] = False
        reasons.append("codex_verification_edit_missing")
        return
    except OSError:
        reasons.append("codex_verification_proof_unreadable")
        return
    checks["proof_file_exists"] = True
    try:
        if not stat.S_ISREG(info.st_mode):
            raise Invalid("expected regular proof file")
        with _state_file(PROOF_NAME, workspace) as proof:
            written = proof.read(128)
    except (OSError, Invalid):
        reasons.append("codex_verification_proof_unreadable")
        return
    observations["proof_bytes_read"] = len(written)
    checks["proof_content_match"] = written == expected
    if not checks["proof_content_match"]:
        reasons.append("codex_verification_proof_content_mismatch")


def _check_usage(turn_usage, usage, report):
    checks, reasons, observations = report["checks"], report["reasons"], report["observations"]
    checks["usage_event_present"] = turn_usage is not None
    if turn_usage is not None:
        checks["input_tokens_valid"] = bool(turn_usage.get("input_tokens"))
        checks["output_tokens_valid"] = bool(turn_usage.get("output_tokens"))
    checks["usage_complete"] = usage["status"] == "complete"
    observations["usage_status"] = usage["status"]
    observations["token_counts"] = turn_usage
    if turn_usage is None:
        reasons.append("codex_verification_usage_missing")
    elif not all(checks[key] for key in ("input_tokens_valid", "output_tokens_valid", "usage_complete")):
        reasons.append("codex_verification_usage_invalid")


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
    return accounted_usage(snapshot, profile, facts.usage("codex"))


def accounted_usage(snapshot, profile, usage):
    rows = rates(snapshot, profile)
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
