---
name: orch-review
description: Use when reviewing the combined result of an orch run - how to inspect the diff, judge each task against what it was asked, and score it 0 to 1 with a rework flag.
---

# Reviewing an orch run

You are in a read-only checkout of the run's integration branch. Every accepted task was
merged into it with one `--no-ff` merge commit named `orch: merge <task>`.

## Inspect the change yourself

1. `git log --oneline <base>..HEAD` lists one merge per task.
2. `git diff --stat <base> HEAD`, then `git diff <base> HEAD -- <path>` for the files that
   matter. For one task's change alone: `git show <merge-commit> -m --first-parent`.
3. Read the code around each change, not only the diff lines: callers, tests, docs.
4. Compare the check results in your prompt with what the tasks claim. A task that says
   "tests pass" while a final check fails is wrong.
5. The task summaries (`RESULT` blocks) are claims to verify, not evidence.

## Score each task

| Score | Meaning |
| --- | --- |
| 1.0 | Does everything the task asked, correctly, consistent with the rest of the result |
| 0.8 | Works; small gaps (a missing doc line, an unhandled edge case) |
| 0.5 | Partly done, or done but breaks something nearby |
| 0.2 | Barely started, or mostly wrong |
| 0.0 | Nothing useful, or harmful |

Flag `"rework": true` when the accepted result is wrong enough that someone has to redo
it, whatever its score. Judge each task by its own prompt; problems caused by a different
task count against that task.
