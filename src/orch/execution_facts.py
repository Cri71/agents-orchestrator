"""Allowlisted invocation facts kept alongside the existing attempt result."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

KEY = "_execution_facts"
VERSION = 1
TOKEN_KEYS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "total_tokens", "tool_tokens", "web_search_requests",
    "web_fetch_requests", "cache_write_5m_tokens", "cache_write_1h_tokens",
)
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+\[\]-]{0,127}")
COMMON_KEYS = {
    "input_tokens": "input_tokens", "output_tokens": "output_tokens",
    "reasoning_tokens": "reasoning_output_tokens", "total_tokens": "total_tokens",
    "tool_tokens": "tool_tokens",
}
CLAUDE_KEYS = {
    **COMMON_KEYS, "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}
CODEX_KEYS = {
    **COMMON_KEYS, "cache_read_tokens": "cached_input_tokens",
    "cache_write_tokens": "cache_write_input_tokens",
}


def mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def identifier(value) -> str | None:
    if isinstance(value, str) and IDENTIFIER.fullmatch(value):
        return value
    return None


def money(value) -> Decimal | None:
    if type(value) not in (int, float, str, Decimal):
        return None
    try:
        amount = Decimal(str(value))
        return amount if amount.is_finite() and amount >= 0 else None
    except InvalidOperation:
        return None


def count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _usage(raw, keys: dict) -> dict[str, int]:
    data = mapping(raw)
    values = {key: n for key, source in keys.items() if (n := count(data.get(source))) is not None}
    if "reasoning_tokens" not in values and (n := count(data.get("reasoning_tokens"))) is not None:
        values["reasoning_tokens"] = n
    tools = mapping(data.get("server_tool_use"))
    for key in ("web_search_requests", "web_fetch_requests"):
        if (n := count(tools.get(key))) is not None:
            values[key] = n
    cache = mapping(data.get("cache_creation"))
    for ttl in ("5m", "1h"):
        if (n := count(cache.get(f"ephemeral_{ttl}_input_tokens"))) is not None:
            values[f"cache_write_{ttl}_tokens"] = n
    return values


def _combine_usage(records) -> dict:
    return {key: sum(record[key] for record in records) for key in TOKEN_KEYS
            if all(key in record for record in records)}


def _invalid_usage(values: dict, cache_in_input: bool) -> bool:
    cached = sum(values.get(k, 0) for k in ("cache_read_tokens", "cache_write_tokens"))
    if cache_in_input and cached > values.get("input_tokens", cached):
        return True
    reasoning = values.get("reasoning_tokens", 0)
    if cache_in_input and reasoning > values.get("output_tokens", reasoning):
        return True
    ttl_writes = sum(values.get(k, 0) for k in ("cache_write_5m_tokens", "cache_write_1h_tokens"))
    return ttl_writes > values.get("cache_write_tokens", ttl_writes)


@dataclass
class ExecutionFacts:
    """Evidence counters remain independent of the historical accounting counters."""

    _identity: dict = field(default_factory=lambda: defaultdict(dict))
    _snapshots: dict = field(default_factory=dict)
    _turns: dict = field(default_factory=dict)
    _claude_messages: dict = field(default_factory=dict)
    _pending: set = field(default_factory=set)
    _turn: int = 0
    _active_turn: str | int = 0
    _usage_conflict: bool = False
    _claude_message_conflict: bool = False
    _stream_incomplete: bool = False
    _terminal: bool = False
    _cost: Decimal | None = None
    _cost_conflict: bool = False
    process_started: bool | None = None
    process_status: str | None = None
    termination: str = "unknown"
    wall_ms: int | None = None

    def observe(self, field: str, value, source: str) -> None:
        if (value := identifier(value)) is not None:
            self._identity[field].setdefault(value, set()).add(source)

    def identity(self) -> dict:
        result = {}
        for name in ("model", "version", "effort", "cli_version"):
            seen = self._identity[name]
            result[name] = next(iter(seen)) if len(seen) == 1 else None
            result[f"{name}_sources"] = sorted({source for sources in seen.values() for source in sources})
            result[f"{name}_conflict"] = len(seen) > 1
        return result

    def claude(self, obj: dict) -> None:
        kind = obj.get("type")
        if kind == "system" and obj.get("subtype") == "init":
            self.observe("cli_version", obj.get("claude_code_version"), "claude_init")
        elif kind == "assistant":
            message = mapping(obj.get("message"))
            self._observe_model(message, "claude_assistant")
            usage = _usage(message.get("usage"), CLAUDE_KEYS)
            if usage:
                message_id = identifier(message.get("id"))
                prior = self._claude_messages.get(message_id)
                if prior and (message_id is None or any(
                        usage[key] < prior[key] for key in usage.keys() & prior.keys())):
                    self._claude_message_conflict = True
                self._claude_messages[message_id] = usage
        elif kind == "result":
            self._terminal = True
            self._snapshot("claude_result", _usage(obj.get("usage"), CLAUDE_KEYS))
            for model, usage in mapping(obj.get("modelUsage")).items():
                if any(count(mapping(usage).get(key)) for key in (
                        "inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")):
                    self.observe("model", model, "claude_result_model_usage")
            if (amount := money(obj.get("total_cost_usd"))) is not None:
                self._cost_conflict |= self._cost is not None and amount != self._cost
                self._cost = amount

    def _observe_model(self, data: dict, source: str) -> None:
        if identifier(data.get("model")) is None:
            return
        self.observe("model", data.get("model"), source)
        self.observe("version", data.get("model_version"), source)
        self.observe("effort", data.get("reasoning_effort"), source)

    def codex(self, obj: dict) -> None:
        kind = obj.get("type")
        if kind == "turn.started":
            turn_id = identifier(obj.get("turn_id"))
            if turn_id in self._turns or (turn_id is None and self._active_turn in self._pending):
                return
            self._turn += 1
            self._active_turn = turn_id or self._turn
            if self._active_turn not in self._turns:
                self._pending.add(self._active_turn)
        elif kind == "turn.completed":
            turn = identifier(obj.get("turn_id")) or self._active_turn
            if (turn not in self._turns and turn not in self._pending
                    and isinstance(self._active_turn, int)):
                self._pending.discard(self._active_turn)
            self._pending.discard(turn)
            self._terminal = True
            self._observe_model(obj, "codex_turn_completed")
            usage = _usage(obj.get("usage"), CODEX_KEYS)
            if turn in self._turns and self._turns[turn] != usage:
                self._usage_conflict = True
            else:
                if isinstance(turn, int) and usage in self._turns.values() and turn not in self._turns:
                    self._usage_conflict = True
                self._turns[turn] = usage
        elif kind == "turn.failed":
            self._stream_incomplete = True
        else:
            self._codex_snapshot(mapping(obj.get("msg")), "codex_token_count")

    def _snapshot(self, source: str, usage: dict) -> None:
        previous = self._snapshots.get(source)
        if previous is not None and source == "claude_result" and previous != usage:
            self._usage_conflict = True
        if (previous is not None and source != "claude_result"
                and any(usage[key] < previous[key] for key in previous.keys() & usage.keys())):
            self._usage_conflict = True
        self._snapshots[source] = usage

    def _codex_snapshot(self, event: dict, source: str) -> None:
        if event.get("type") == "token_count":
            total = mapping(event.get("info")).get("total_token_usage")
            values = _usage(total if total is not None else event, CODEX_KEYS)
            if values:
                self._snapshot(source, values)

    def codex_log(self, obj: dict) -> None:
        kind, data = obj.get("type"), mapping(obj.get("payload"))
        if kind == "turn_context":
            self._observe_model(data, "codex_rollout")
            if identifier(data.get("model")) is not None:
                self.observe("effort", data.get("effort"), "codex_rollout")
        elif kind == "session_meta":
            self.observe("cli_version", data.get("cli_version"), "codex_rollout")
        elif (kind == "event_msg" and not any(self._turns.values())
              and not self._snapshots.get("codex_token_count")):
            self._codex_snapshot(data, "codex_rollout")

    def finish_codex_log(self) -> None:
        """Rollout context alone may describe a turn that never reached the model."""
        if not (self._terminal or self._snapshots.get("codex_rollout")
                or self._snapshots.get("codex_token_count")):
            for field_name in ("model", "version", "effort"):
                for value, sources in list(self._identity[field_name].items()):
                    sources.discard("codex_rollout")
                    if not sources:
                        del self._identity[field_name][value]

    def truncated(self) -> None:
        self._stream_incomplete = True

    def usage(self, backend: str) -> dict:
        source = None
        values = {}
        records = ()
        if any(self._turns.values()):
            source = "codex_completed_turns"
            records = self._turns.values()
            values = _combine_usage(records)
        else:
            for candidate in ("claude_result", "codex_token_count", "codex_rollout"):
                if self._snapshots.get(candidate):
                    source, values = candidate, self._snapshots[candidate]
                    break
            if not values and self._claude_messages:
                source = "claude_assistant_messages"
                records = self._claude_messages.values()
                values = _combine_usage(records)

        cache_in_input = backend == "codex"
        required = ["input_tokens", "output_tokens", "cache_read_tokens"]
        if not cache_in_input:
            required.append("cache_write_tokens")
        accounted = ["input_tokens", "output_tokens"] if cache_in_input else required
        inconsistent = _invalid_usage(values, cache_in_input) or any(
            _invalid_usage(record, cache_in_input) for record in records)
        calculated = sum(values[k] for k in accounted) if all(k in values for k in accounted) else None
        # Providers may include additional dimensions in a reported total.
        invalid_total = calculated is not None and values.get("total_tokens", calculated) < calculated
        alternate = self._snapshots.get("codex_token_count", {})
        conflicting_formats = source == "codex_completed_turns" and any(
            k in alternate and values[k] != alternate[k] for k in values)
        message_conflict = source == "claude_assistant_messages" and self._claude_message_conflict
        if (self._usage_conflict or inconsistent or invalid_total
                or conflicting_formats or message_conflict):
            status = "ambiguous"
        elif not values:
            status = "partial" if source is not None else "missing"
        elif (source in ("claude_result", "codex_completed_turns")
              and all(k in values for k in required) and self._terminal and not self._pending
              and not self._stream_incomplete and self.process_status == "ok"):
            status = "complete"
        else:
            status = "partial"
        known_partial = ({key: sum(record[key] for record in records if key in record)
                          for key in TOKEN_KEYS if key not in values and any(key in r for r in records)}
                         if status == "partial" else {})
        return {
            **dict.fromkeys(TOKEN_KEYS), **values, "known_partial_subtotals": known_partial,
            "calculated_total_tokens": calculated if status != "ambiguous" else None,
            "status": status, "source": source, "cache_in_input": cache_in_input,
            "from_fallback": source == "codex_rollout",
        }

    def record(self, backend: str, *, read_only: bool, cli_version: str | None,
               custom_config: bool) -> dict:
        return {
            "version": VERSION,
            "identity": self.identity(),
            "usage": self.usage(backend),
            "cli_reported_cost": {
                "amount": str(self._cost) if self._cost is not None and not self._cost_conflict else None,
                "currency": "USD" if self._cost is not None else None,
                "source": "claude_result" if self._cost is not None else None,
                "ambiguous": self._cost_conflict,
                "complete": self.process_status not in ("timeout", "stalled", "cancelled")
                            and not self._stream_incomplete,
            },
            "process": {
                "started": self.process_started, "status": self.process_status,
                "termination": self.termination,
                "wall_ms": self.wall_ms, "source": "monotonic_subprocess_boundary",
            },
            "context": {"read_only": read_only, "cli_version_probe": identifier(cli_version),
                        "custom_config": custom_config},
        }


def encode(facts: dict) -> str:
    return json.dumps({KEY: facts}, separators=(",", ":"), allow_nan=False)
