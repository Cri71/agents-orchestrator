"""Adapters that run one prompt through the Claude Code or Codex CLI.

Each backend builds its command line and parses the CLI's JSONL output.
All CLI-specific flags live here, so a flag change in either CLI is a
one-file fix.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import time
from collections import deque
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .config import Config
from .execution_facts import ExecutionFacts, identifier
from .profiles import AgentProfile

if TYPE_CHECKING:
    from .isolation import OfflineIsolation

STREAM_LIMIT = 32 * 1024 * 1024  # stream-json lines can be large
SKILL_PATH = re.compile(r"([\w.-]+)/SKILL\.md\b")
# the CLI account's usage cap, e.g. Claude's "You've hit your 5-hour limit · resets 2:40am";
# every later call fails the same way, so retrying or grading is pointless
USAGE_LIMIT = re.compile(r"hit your [\w -]{0,30}limit|usage limit reached", re.IGNORECASE)
# the model a Codex session ran on, from its rollout log (its turn_context lines)
ROLLOUT_MODEL = re.compile(r'"model":"([^"]+)"')


class UsageLimitError(RuntimeError):
    """An agent CLI refused a call because the account's usage limit was reached."""


def usage_limit_error(res: "AgentResult") -> str | None:
    """The CLI's usage-limit message when this failed call hit the account's limit."""
    if res.ok:
        return None
    text = res.error or res.text or ""
    return text.strip() if USAGE_LIMIT.search(text) else None


@dataclass
class AgentResult:
    status: str = "failed"  # ok | failed | timeout | stalled | cancelled
    text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    usage_reported: bool = False  # distinguish missing telemetry from measured zero
    cache_in_input: bool = False  # Codex: input_tokens already includes the cache tokens
    cost_usd: float | None = None
    session_id: str | None = None
    exit_code: int | None = None
    error: str | None = None
    wall_ms: int = 0
    events: int = 0
    denied_tools: list[str] = field(default_factory=list)
    model_resolved: str | None = None  # the model the CLI reports it used
    num_turns: int | None = None
    skills: list[tuple[str, float]] = field(default_factory=list)  # (skill, time loaded)

    facts: ExecutionFacts = field(default_factory=ExecutionFacts, repr=False, compare=False)

    def add_skill(self, name: str) -> None:
        if name and name not in {s for s, _ in self.skills}:
            self.skills.append((name, time.time()))

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def total_tokens(self) -> int:
        cache = 0 if self.cache_in_input else self.cache_read_tokens + self.cache_write_tokens
        return self.input_tokens + self.output_tokens + cache

    def metrics(self) -> dict:
        return {
            "status": self.status,
            "wall_ms": self.wall_ms,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cost_usd": self.cost_usd,
            "exit_code": self.exit_code,
            "session_id": self.session_id,
            "error": self.error,
            "permission_denials": len(self.denied_tools),
            "model_resolved": self.model_resolved,
            "num_turns": self.num_turns,
        }


@dataclass
class _ParseState:
    final_text: str | None = None
    messages: list[str] = field(default_factory=list)
    is_error: bool = False
    error: str | None = None


class Backend:
    name = ""
    environment: dict[str, str] | None = None
    bounded_cleanup = False
    strict_json = False

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def command(self, prompt: str, profile: AgentProfile, read_only: bool = False) -> list[str]:
        raise NotImplementedError

    def handle(self, obj: dict, st: _ParseState, res: AgentResult) -> None:
        raise NotImplementedError

    def launcher(self, command, cwd, *, read_only):
        return nullcontext((command, ()))

    def finish(self, res: AgentResult) -> None:
        """Fill in what the output stream left out, once the CLI has exited."""


class ClaudeBackend(Backend):
    """`claude -p --output-format stream-json --verbose`."""

    name = "claude"

    def command(self, prompt: str, profile: AgentProfile, read_only: bool = False) -> list[str]:
        cmd = [self.cfg.claude_bin, "-p", prompt, "--output-format", "stream-json", "--verbose"]
        if profile.model:
            cmd += ["--model", profile.model]
        if profile.effort:
            cmd += ["--effort", profile.effort]
        return cmd + self.cfg.claude_permission_args(read_only) + self.cfg.claude_args

    def handle(self, obj: dict, st: _ParseState, res: AgentResult) -> None:
        res.facts.claude(obj)
        kind = obj.get("type")
        if kind == "system":
            res.session_id = obj.get("session_id") or res.session_id
            res.model_resolved = obj.get("model") or res.model_resolved
        elif kind == "assistant":
            for block in (obj.get("message") or {}).get("content") or []:
                if block.get("type") == "text" and block.get("text"):
                    st.messages.append(block["text"])
                elif block.get("type") == "tool_use":
                    # a skill load is a `Skill` tool call, or a Read of a SKILL.md file
                    inp = block.get("input") or {}
                    if block.get("name") == "Skill":
                        res.add_skill(str(inp.get("skill") or inp.get("name") or ""))
                    elif m := SKILL_PATH.search(str(inp.get("file_path") or "")):
                        res.add_skill(m.group(1))
        elif kind == "result":
            st.final_text = obj.get("result")
            st.is_error = bool(obj.get("is_error")) or obj.get("subtype", "success") != "success"
            if st.is_error:
                st.error = obj.get("result") or obj.get("subtype")
            res.session_id = obj.get("session_id") or res.session_id
            res.cost_usd = obj.get("total_cost_usd", res.cost_usd)
            res.num_turns = obj.get("num_turns", res.num_turns)
            res.denied_tools = [d.get("tool_name", "?") for d in obj.get("permission_denials") or []]
            usage = obj.get("usage") or {}
            res.usage_reported = res.usage_reported or bool(usage)
            res.input_tokens = int(usage.get("input_tokens") or 0)
            res.output_tokens = int(usage.get("output_tokens") or 0)
            res.cache_read_tokens = int(usage.get("cache_read_input_tokens") or 0)
            res.cache_write_tokens = int(usage.get("cache_creation_input_tokens") or 0)


class CodexBackend(Backend):
    """`codex exec --json`. Handles both the current `item.*`/`turn.*` event
    format and the older `{"msg": {...}}` format."""

    name = "codex"

    def command(self, prompt: str, profile: AgentProfile, read_only: bool = False) -> list[str]:
        cmd = [self.cfg.codex_bin, "exec", "--json"]
        if profile.model:
            cmd += ["--model", profile.model]
        if profile.effort:
            cmd += ["-c", f"model_reasoning_effort={profile.effort}"]
        return (cmd + self.cfg.codex_permission_args(read_only) + self.cfg.codex_args
                + [prompt])

    def handle(self, obj: dict, st: _ParseState, res: AgentResult) -> None:
        res.cache_in_input = True
        res.facts.codex(obj)
        kind = obj.get("type")
        if kind == "thread.started":
            res.session_id = obj.get("thread_id")
            res.model_resolved = obj.get("model") or res.model_resolved
        elif kind == "item.completed":
            item = obj.get("item") or {}
            if item.get("type") in ("agent_message", "assistant_message") and item.get("text"):
                st.messages.append(item["text"])
            elif item.get("type") == "command_execution":  # a skill load is a SKILL.md read
                for m in SKILL_PATH.finditer(str(item.get("command") or "")):
                    res.add_skill(m.group(1))
        elif kind == "turn.completed":
            usage = obj.get("usage") or {}
            res.usage_reported = res.usage_reported or bool(usage)
            res.input_tokens += int(usage.get("input_tokens") or 0)
            res.cache_read_tokens += int(usage.get("cached_input_tokens") or 0)
            res.cache_write_tokens += int(usage.get("cache_write_input_tokens") or 0)
            res.output_tokens += int(usage.get("output_tokens") or 0)
        elif kind in ("turn.failed", "error"):
            st.is_error = True
            err = obj.get("error")
            st.error = (err.get("message") if isinstance(err, dict) else err) or obj.get("message")
        elif isinstance(obj.get("msg"), dict):  # legacy format
            msg = obj["msg"]
            mtype = msg.get("type")
            if mtype == "session_configured":
                res.model_resolved = msg.get("model") or res.model_resolved
            elif mtype == "agent_message" and msg.get("message"):
                st.messages.append(msg["message"])
            elif mtype == "token_count":
                usage = (msg.get("info") or {}).get("total_token_usage") or msg
                res.usage_reported = True
                res.input_tokens = int(usage.get("input_tokens") or 0)
                res.cache_read_tokens = int(usage.get("cached_input_tokens") or 0)
                res.cache_write_tokens = int(usage.get("cache_write_input_tokens") or 0)
                res.output_tokens = int(usage.get("output_tokens") or 0)
            elif mtype == "error":
                st.is_error = True
                st.error = msg.get("message")

    def finish(self, res: AgentResult) -> None:
        if not res.session_id or (res.model_resolved and not identifier(res.session_id)):
            return
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        paths = sorted((home / "sessions").glob(f"*/*/*/rollout-*-{res.session_id}.jsonl"))
        # Keep the legacy model-resolution path used by pricing and scheduling.
        if not res.model_resolved:
            for path in paths:
                try:
                    with path.open() as log:
                        match = next((match for line in log if (match := ROLLOUT_MODEL.search(line))), None)
                except OSError:
                    break
                if match:
                    res.model_resolved = match.group(1)
                    break
        if len(paths) != 1 or self.cfg.codex_args or not identifier(res.session_id):
            return
        try:
            with paths[0].open(errors="replace") as log:
                for line in log:
                    try:
                        obj = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(obj, dict):
                        res.facts.codex_log(obj)
        except OSError:
            return
        finally:
            res.facts.finish_codex_log()


def make_backend(name: str, cfg: Config) -> Backend:
    return {"claude": ClaudeBackend, "codex": CodexBackend}[name](cfg)


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def _close_verified_process(proc: asyncio.subprocess.Process, stderr_task: asyncio.Task,
                                  *, abort: bool) -> int | None:
    """Bound pipe and process cleanup for rules invocations, including descendants."""
    def kill_group() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    async def join() -> None:
        await proc.wait()
        await asyncio.gather(stderr_task, return_exceptions=True)

    if abort:
        kill_group()
    try:
        await asyncio.wait_for(join(), 2)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        kill_group()
        # Process has no public close for inherited pipe transports. Closing
        # here releases handles even if a descendant escaped its process group.
        proc._transport.close()
        stderr_task.cancel()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return None
    return proc.returncode


async def run_agent(
    backend: Backend,
    profile: AgentProfile,
    prompt: str,
    cwd: Path,
    timeout: float,
    stall_timeout: float,
    on_event: Callable[[AgentResult], None] | None = None,
    read_only: bool = False,
    *,
    isolation: OfflineIsolation | None = None,
) -> AgentResult:
    """Run one CLI invocation to completion and collect its metrics.

    `timeout` bounds total wall time; `stall_timeout` bounds the gap between
    two output lines. `on_event` is called after each parsed line so the
    supervisor can show live token counts.
    """
    with ExitStack() as lifetime:
        return await _run_agent(lifetime, backend, profile, prompt, cwd, timeout, stall_timeout,
                                on_event, read_only, isolation)


async def _run_agent(lifetime, backend, profile, prompt, cwd, timeout, stall_timeout, on_event, read_only, isolation):
    res = AgentResult()
    st = _ParseState()
    started = time.monotonic()
    bounded_cleanup = backend.bounded_cleanup or isolation is not None
    argv = None
    try:
        command = backend.command(prompt, profile, read_only)
        launcher = (isolation.command(command, cwd, read_only=read_only)
                    if isolation is not None else backend.launcher(command, cwd, read_only=read_only))
        argv, descriptors = lifetime.enter_context(launcher)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env={} if isolation is not None else backend.environment,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LIMIT,
            start_new_session=True,
            **({"pass_fds": descriptors} if descriptors else {}),
        )
    except OSError as exc:
        if argv is None and not isinstance(exc, (FileNotFoundError, PermissionError)):
            raise
        unavailable = (argv and isinstance(exc, (FileNotFoundError, PermissionError, NotADirectoryError))
                       and exc.filename == os.fspath(argv[0]) and exc.filename != str(cwd))
        res.facts.termination = "unavailable" if unavailable else "launch_failed"
        res.facts.process_started = False
        res.facts.process_status = "spawn_failed"
        res.error = f"could not start {backend.name}: {exc}"
        return res

    res.facts.process_started = True
    stderr_tail: deque[str] = deque(maxlen=20)

    async def drain_stderr() -> None:
        assert proc.stderr
        if bounded_cleanup:
            # A line iterator stops on an oversized line, leaving the child
            # blocked on stderr. Drain the pipe while retaining a bounded tail.
            tail = b""
            while chunk := await proc.stderr.read(4096):
                tail = (tail + chunk)[-4096:]
            stderr_tail.extend(tail.decode(errors="replace").rstrip().splitlines())
            return
        async for raw in proc.stderr:
            stderr_tail.append(raw.decode(errors="replace").rstrip())

    stderr_task = asyncio.create_task(drain_stderr())
    deadline = started + timeout
    abort = False
    json_options = {}
    if backend.strict_json:
        from .registry import _constant, _object

        json_options = {"object_pairs_hook": _object, "parse_constant": _constant}
    try:
        assert proc.stdout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                res.status, res.error = "timeout", f"exceeded {timeout:.0f}s"
                break
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), min(remaining, stall_timeout))
            except ValueError:
                if not backend.strict_json:
                    raise
                abort = st.is_error = True
                st.error = "structured_line_too_long"
                break
            except asyncio.TimeoutError:
                if time.monotonic() >= deadline:
                    res.status, res.error = "timeout", f"exceeded {timeout:.0f}s"
                else:
                    res.status, res.error = "stalled", f"no output for {stall_timeout:.0f}s"
                break
            if not raw:
                break
            try:
                line = raw.decode(errors="strict" if backend.strict_json else "replace").strip()
                if not line.startswith("{") and not backend.strict_json:
                    continue
                obj = json.loads(line, **json_options)
                if backend.strict_json and not isinstance(obj, dict):
                    raise ValueError("expected JSON object")
            except (ValueError, RecursionError):
                res.facts.truncated()
                if backend.strict_json:
                    abort = st.is_error = True
                    st.error = "invalid_structured_output"
                    break
                continue
            if not isinstance(obj, dict):
                continue
            res.events += 1
            backend.handle(obj, st, res)
            if on_event:
                on_event(res)
    except asyncio.CancelledError:
        abort = True
        if not bounded_cleanup:
            _kill(proc)
        res.status, res.error = "cancelled", "cancelled"
        raise
    except Exception:
        abort = True
        raise
    finally:
        timed_out = res.status in ("timeout", "stalled")
        intervention = "cancelled" if res.status == "cancelled" else "timeout" if timed_out else None
        killing_launcher = abort and bounded_cleanup and proc.returncode is None
        if bounded_cleanup:
            res.exit_code = await _close_verified_process(proc, stderr_task, abort=abort or timed_out)
            if res.exit_code is None and not abort and not timed_out:
                st.is_error, st.error = True, "subprocess_cleanup_timeout"
        else:
            if timed_out:
                _kill(proc)
            try:
                res.exit_code = await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                killing_launcher = proc.returncode is None
                proc.kill()
                res.exit_code = await proc.wait()
            await asyncio.gather(stderr_task, return_exceptions=True)
        # This is the direct launcher wait status. It says nothing about
        # commands executed within the CLI or an isolation wrapper.
        if intervention:
            res.facts.termination = intervention
        elif killing_launcher and os.name == "posix" and res.exit_code == -signal.SIGKILL:
            res.facts.termination = "supervisor_terminated"
        elif res.exit_code is not None:
            res.facts.termination = "signal" if res.exit_code < 0 and os.name == "posix" else "exit"
        res.wall_ms = int((time.monotonic() - started) * 1000)
        res.facts.wall_ms = res.wall_ms
        if abort:
            res.facts.truncated()
            res.facts.process_status = res.status
            res.text = st.final_text if st.final_text is not None else "\n\n".join(st.messages)
            backend.finish(res)
            if on_event:
                on_event(res)

    res.text = st.final_text if st.final_text is not None else "\n\n".join(st.messages)
    backend.finish(res)
    if res.status in ("timeout", "stalled"):
        res.facts.process_status = res.status
        return res
    if st.is_error or res.exit_code != 0:
        res.status = "failed"
        res.error = st.error or (stderr_tail[-1] if stderr_tail else None) or f"exit code {res.exit_code}"
    else:
        res.status = "ok"
    res.facts.process_status = res.status
    return res
