# Follow-up: bound subprocess cleanup after kill

The PR #55 investigation reproduced delayed child-exit notifications on Linux
Python 3.10. Two production cleanup paths can wait indefinitely when subprocess
completion is never delivered to asyncio.

- [Supervisor._cli_versions](../src/orch/supervisor.py) waits up to 10 seconds for
  `proc.communicate()`. On timeout or cancellation it kills the process and
  awaits `proc.wait()` without a deadline.
- [run_agent](../src/orch/agents.py) gives the first `proc.wait()` 10 seconds.
  After escalating to `proc.kill()`, the second `proc.wait()` has no deadline.
  The subsequent stderr drain also depends on the pipe reaching EOF.

In a separate change, bound the post-kill wait and pipe drain while preserving
cancellation and making incomplete cleanup visible in diagnostics. Test with a
controlled process double that withholds the exit notification. Verify that
normal exits and cancellations still reap the child. The pytest watcher override
applies only within the test process.
