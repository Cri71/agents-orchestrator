import asyncio
import json
import signal
import sys

import pytest

from orch.agents import AgentResult, ClaudeBackend, CodexBackend, _ParseState, run_agent
from orch.profiles import AgentProfile


def capture(backend, events, status="ok"):
    result = AgentResult()
    state = _ParseState()
    for event in events:
        backend.handle(event, state, result)
    result.facts.process_status = status
    return result


def test_claude_init_is_not_an_observation_and_result_zeros_are_known(cfg):
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    init = {"type": "system", "subtype": "init", "model": "opus", "claude_code_version": "2.1.0"}
    result = {"type": "result", "usage": usage, "total_cost_usd": 0}
    res = capture(ClaudeBackend(cfg), [init, result, result])
    assert res.model_resolved == "opus"  # existing scheduler/export data
    assert res.facts.identity()["model"] is None
    assert res.facts.identity()["cli_version"] == "2.1.0"
    evidence = res.facts.record("claude", read_only=False, cli_version=None, custom_config=False)
    assert evidence["usage"]["status"] == "complete"
    assert evidence["usage"]["input_tokens"] == 0
    assert evidence["usage"]["calculated_total_tokens"] == 0
    assert evidence["usage"]["total_tokens"] is None
    assert evidence["usage"]["reasoning_tokens"] is None
    assert evidence["cli_reported_cost"]["amount"] == "0"


def test_mixed_model_is_not_attributed_to_first_or_requested_model(cfg):
    events = [
        {"type": "assistant", "message": {"model": "claude-a-20261101", "reasoning_effort": "low"}},
        {"type": "assistant", "message": {"model": "claude-b-20261101", "reasoning_effort": "high"}},
        {"type": "result", "usage": {"input_tokens": 10, "output_tokens": 7,
                                     "cache_read_input_tokens": 2, "cache_creation_input_tokens": 1,
                                     "server_tool_use": {"web_search_requests": 2}}},
    ]
    res = capture(ClaudeBackend(cfg), events)
    assert res.facts.identity()["model"] is None
    assert res.facts.identity()["model_conflict"]
    assert res.facts.identity()["effort_conflict"]
    assert res.facts.usage("claude")["calculated_total_tokens"] == 20
    assert res.facts.usage("claude")["web_search_requests"] == 2


def test_codex_repeated_turn_events_and_cumulative_snapshots(cfg):
    stream = CodexBackend(cfg)
    counts = {"input_tokens": 14, "output_tokens": 9, "cached_input_tokens": 3,
              "reasoning_output_tokens": 4, "total_tokens": 23}
    turn = {"type": "turn.completed", "turn_id": "first", "usage": counts}

    def cumulative(input_tokens):
        return {"msg": {"type": "token_count", "info": {
            "total_token_usage": {**counts, "input_tokens": input_tokens},
        }}}

    completed = capture(stream, [
        {"type": "turn.started", "turn_id": "first"}, cumulative(10),
        turn, turn, cumulative(14), cumulative(14),
    ]).facts.usage("codex")
    assert completed["status"] == "complete"
    assert completed["input_tokens"] == 14
    assert completed["calculated_total_tokens"] == completed["total_tokens"] == 23
    assert completed["reasoning_tokens"] == 4
    assert completed["cache_write_tokens"] is None
    assert completed["cache_in_input"] is True

    legacy = capture(stream, [cumulative(10), cumulative(14), cumulative(14)]).facts.usage("codex")
    assert legacy["status"] == "partial"
    assert legacy["input_tokens"] == 14
    conflicting = capture(stream, [turn, {**turn, "usage": {**counts, "output_tokens": 11}}])
    assert conflicting.facts.usage("codex")["status"] == "ambiguous"
    assert conflicting.facts.usage("codex")["calculated_total_tokens"] is None


def test_incomplete_codex_turn_does_not_substitute_zeros(cfg):
    events = [
        {"type": "turn.started"},
        {"type": "turn.completed", "usage": {"input_tokens": 0, "cached_input_tokens": 0}},
        {"type": "turn.started"},
    ]
    usage = capture(CodexBackend(cfg), events).facts.usage("codex")
    assert usage["status"] == "partial"
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] is None
    assert usage["calculated_total_tokens"] is None


def test_codex_local_log_from_same_session_only(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    directory = tmp_path / "sessions/2026/11/21"
    directory.mkdir(parents=True)
    events = [
        {"type": "other", "payload": {"model": "wrong"}},
        {"type": "session_meta", "payload": {"cli_version": "1.2.3"}},
        {"type": "turn_context", "payload": {"model": "gpt-5-2026-11-20", "effort": "medium"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 123, "output_tokens": 0},
        }}},
    ]
    (directory / "rollout-date-exact.jsonl").write_text(
        "\n".join(json.dumps(item, separators=(",", ":")) for item in events))
    (directory / "rollout-date-other.jsonl").write_text(json.dumps({"type": "turn_context",
                                                                   "payload": {"model": "wrong"}}))
    res = AgentResult(session_id="exact")
    CodexBackend(cfg).finish(res)
    identity = res.facts.identity()
    assert identity["model"] == "gpt-5-2026-11-20"
    assert identity["model_sources"] == ["codex_rollout"]
    assert identity["effort"] == "medium"
    usage = res.facts.usage("codex")
    assert usage["source"] == "codex_rollout" and usage["from_fallback"]
    assert usage["status"] == "partial" and usage["input_tokens"] == 123


class ScriptedClaude(ClaudeBackend):
    bounded_cleanup = True

    def command(self, prompt, profile, read_only=False):
        return [sys.executable, "-u", "-c", prompt]


@pytest.mark.parametrize("case", ["truncated", "timeout", "cancellation", "failed", "not_started"])
async def test_subprocess_partial_boundaries(cfg, case):
    backend = ScriptedClaude(cfg)
    profile = AgentProfile("claude", "alias")
    event = {"type": "assistant", "message": {"model": "claude-a-20261101"}}
    script = f"print({json.dumps(event)!r}, flush=True)\n"
    if case == "not_started":
        class Missing(ScriptedClaude):
            def command(self, prompt, profile, read_only=False):
                return [str(cfg.cwd / "missing")]

        result = await run_agent(Missing(cfg), profile, "", cfg.cwd, 1, 1)
        assert result.facts.process_started is False
        assert result.facts.wall_ms is None
        assert result.facts.termination == "unavailable"
        return
    if case in ("timeout", "cancellation"):
        script += "import time; time.sleep(30)"
    elif case == "truncated":
        script += "print('{\"type\": \"result\",')"
    else:
        script += "raise SystemExit(3)"

    seen = []
    emitted = asyncio.Event()

    def on_event(result):
        seen.append(result)
        emitted.set()

    future = asyncio.create_task(run_agent(backend, profile, script, cfg.cwd,
                                           .5 if case == "timeout" else 10, 10, on_event))
    if case == "cancellation":
        await asyncio.wait_for(emitted.wait(), 2)
        future.cancel()
        with pytest.raises(asyncio.CancelledError):
            await future
        result = seen[-1]
    else:
        result = await future
    assert result.facts.process_started
    assert result.facts.process_status == {"truncated": "ok", "cancellation": "cancelled"}.get(case, case)
    assert result.facts.wall_ms is not None
    assert result.facts.termination == {"timeout": "timeout", "cancellation": "cancelled"}.get(case, "exit")
    assert result.facts.identity()["model"] == "claude-a-20261101"
    assert result.facts.usage("claude")["status"] == "missing"


def test_claude_message_usage_preserved_when_result_is_missing(cfg):
    backend = ClaudeBackend(cfg)
    first = {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 10}}}
    second = {"type": "assistant", "message": {"id": "m2", "usage": {"output_tokens": 2}}}
    evidence = capture(backend, [first, first, second], "failed").facts.usage("claude")
    assert evidence["status"] == "partial"
    assert evidence["source"] == "claude_assistant_messages"
    assert evidence["input_tokens"] is None
    assert evidence["known_partial_subtotals"] == {"input_tokens": 10, "output_tokens": 2}


def test_codex_fallback_does_not_reuse_session_totals_with_custom_resume(cfg, tmp_path):
    cfg.codex_args = ["resume"]
    directory = tmp_path / "codex-home/sessions/2026/11/21"
    directory.mkdir(parents=True)
    (directory / "rollout-date-exact.jsonl").write_text(
        '{"type":"event_msg","payload":{"type":"token_count","input_tokens":123}}\n')
    result = AgentResult(session_id="exact")
    CodexBackend(cfg).finish(result)
    assert result.facts.usage("codex")["status"] == "missing"


def test_replayed_codex_events_do_not_close_another_turn(cfg):
    backend = CodexBackend(cfg)
    first = {"type": "turn.started", "turn_id": "first"}
    completion = {"type": "turn.completed", "turn_id": "first",
                  "usage": {"input_tokens": 12, "output_tokens": 2, "cached_input_tokens": 4}}
    for replay in ([completion], [first, completion]):
        result = capture(backend, [first, completion, {"type": "turn.started"}, *replay])
        assert result.facts.usage("codex")["status"] == "partial"
        assert result.facts.usage("codex")["input_tokens"] == 12


def test_qualifiers_without_model_do_not_describe_other_assistant_message(cfg):
    result = capture(ClaudeBackend(cfg), [
        {"type": "assistant", "message": {"model": "claude-example"}},
        {"type": "assistant", "message": {"model_version": "revision-2", "reasoning_effort": "low"}},
    ])
    identity = result.facts.identity()
    assert identity["model"] == "claude-example"
    assert identity["version"] is None
    assert identity["effort"] is None


def test_codex_unexecuted_rollout_context_is_not_observed(cfg):
    folder = cfg.cwd / "codex-home/sessions/2026/11/21"
    folder.mkdir(parents=True)
    (folder / "rollout-date-exact.jsonl").write_text(
        '{"type":"turn_context","payload":{"model":"configured","effort":"high"}}\n')
    result = AgentResult(session_id="exact")
    CodexBackend(cfg).finish(result)
    assert result.model_resolved == "configured"  # legacy accounting retains its historical input
    assert result.facts.identity()["model"] is None
    assert result.facts.identity()["effort"] is None


def test_valid_invocation_sum_cannot_hide_impossible_cache_count_in_one_turn(cfg):
    result = capture(CodexBackend(cfg), [
        {"type": "turn.completed", "turn_id": "a",
         "usage": {"input_tokens": 10, "cached_input_tokens": 12, "output_tokens": 1}},
        {"type": "turn.completed", "turn_id": "b",
         "usage": {"input_tokens": 20, "cached_input_tokens": 0, "output_tokens": 1}},
    ])
    assert result.facts.usage("codex")["status"] == "ambiguous"
    assert result.facts.usage("codex")["calculated_total_tokens"] is None


@pytest.mark.parametrize(("script", "code", "cause"), [
    ("raise SystemExit(124)", 124, "exit"),
    ("raise SystemExit(127)", 127, "exit"),
    ("raise SystemExit(137)", 137, "exit"),
    ("import os; os.kill(os.getpid(), 9)", -9, "signal"),
])
async def test_launcher_wait_status(cfg, script, code, cause):
    result = await run_agent(ScriptedClaude(cfg), AgentProfile("claude"), script, cfg.cwd, 5, 5)
    assert result.exit_code == code
    assert result.facts.termination == cause


async def test_missing_working_directory_is_launch_failure(cfg):
    result = await run_agent(ScriptedClaude(cfg), AgentProfile("claude"), "", cfg.cwd / "absent", 5, 5)
    assert result.exit_code is None and result.facts.process_started is False
    assert result.facts.termination == "launch_failed"


async def test_supervisor_abort_is_distinct_from_child_signal(cfg):
    class Strict(ScriptedClaude):
        strict_json = True

    result = await run_agent(Strict(cfg), AgentProfile("claude"),
                             "import time; print('broken'); time.sleep(30)", cfg.cwd, 5, 5)
    assert result.exit_code == -signal.SIGKILL and result.facts.termination == "supervisor_terminated"


async def test_supervisor_abort_preserves_completed_launcher_exit(cfg, monkeypatch):
    class Strict(ScriptedClaude):
        strict_json = True

    create = asyncio.create_subprocess_exec

    async def exited_process(*args, **kwargs):
        proc = await create(*args, **kwargs)
        await proc.wait()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", exited_process)
    result = await run_agent(Strict(cfg), AgentProfile("claude"),
                             "print('broken'); raise SystemExit(3)", cfg.cwd, 5, 5)
    assert result.status == "failed"
    expected_exit = 3
    assert result.exit_code == expected_exit and result.facts.termination == "exit"


async def test_exec_format_error_is_not_command_not_found(cfg):
    binary = cfg.cwd / "malformed"
    binary.write_bytes(b"invalid executable")
    binary.chmod(0o700)

    class Invalid(ScriptedClaude):
        def command(self, prompt, profile, read_only=False):
            return [str(binary)]

    result = await run_agent(Invalid(cfg), AgentProfile("claude"), "", cfg.cwd, 5, 5)
    assert result.exit_code is None and result.facts.process_started is False
    assert result.facts.termination == "launch_failed"
