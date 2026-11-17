# Large integration run readiness — 2026-11-08

**Decision:** the prepared software is ready for a large integration case study using
an explicit project environment and case database. The assignment is not launch-ready:
its inputs, exact prompt, requirements, acceptance checks, profiles and budget are
pending. No assignment, paid agent run or comparison was launched during preparation.

## Prepared source

Repository: `/home/tianyizh/projects/agents-orchestrator` (WSL; no Windows checkout used).
Branch: `prep/large-assignment`. Runtime implementation: `d6befa9`; documentation is
committed immediately after it on this branch. Use `git log -2 --oneline` for both.

The clean starting checkout was `fix/pr52-size-review` at `aab0234`. The preparation
branch starts from existing `verify/pr52-with-bytecode` at `14ed7f6`, which already
contains `aab0234` and the bytecode patch. `14ed7f6` and original `bac5133` have identical
stable patch IDs (`f9733501460930ba604374a79491d9aba6ba195b`); it was not applied twice.
Original branches/worktrees remain intact. No unrelated work was overwritten; no
push, GitHub mutation or merge into main was performed.

## Collection and timing now available

- All raw dispatch prediction fields, including success, quality uncertainty, exact
  sample count and effective history weight, plus existing rank/slack/decision details.
  These are written before execution; speed correction stays separately in sched_json.
- Worker readiness, CLI timestamps, queue waits and run queue aggregates, including
  retries. Missing readiness/predictions/usage remain NULL; measured zero is retained.
- Existing profile, resolved-model, usage, cost/source, checks, retry and merge records
  remain in place. Graceful cancellation retains partial telemetry and attributable
  worktree diff size, including cancellation after CLI completion during checks.
- Independent whole-result rating: `orch rate --run RUN_ID SCORE [--note TEXT]`.
- Additive schema v3: explicit run execution boundaries, task/attempt execution spans,
  execution makespan and execution-based average agent activity/utilization. Attempt
  checks and integration are included; final run checks/reviewer are outside execution.
  CLI-version probing is inside the durable run and its wall time.
- Legacy makespan, gap, ratios and task_rows.span_ms retain their meanings and data.
  No guessed execution backfill. Migration backup, idempotence, rollback and newer-DB
  protection remain covered. Export format 6 and prediction keys/policy are unchanged.
- Existing original-size merge and bytecode commit fixes remain intact: legitimate
  lockfiles, tracked bytecode, agent commits and user edits are preserved.

For definitions and caveats use [db-schema.md](db-schema.md). A legacy composite gap
is not measured scheduler waste. The dependency busy-time ratio is an average-
parallelism bound under fixed weights/unlimited slots, not peak concurrency or proof
of slot shortage. Latest-finish and longest busy-time dependency chains may differ.

## Verified local environment

| Component | Observed |
| --- | --- |
| Project Python | `.venv/bin/python`, Python 3.14.4 |
| Imported orch | `/home/tianyizh/projects/agents-orchestrator/src/orch/__init__.py` |
| Project console script | `.venv/bin/orch`, shebang points to project `.venv/bin/python3` |
| Global orch | `/home/tianyizh/.local/bin/orch` → pipx environment; not used for the prepared invocation |
| Codex | `/home/tianyizh/.local/bin/codex`, `codex-cli 0.167.0`; exec help supports adapter flags |
| Prompt hash | `dff91b60f81fe86c` |
| Key dependencies | Textual 8.2.8, Rich 15.0.0, jsonschema 4.26.0, pytest 9.2.0, pytest-asyncio 1.4.1 |
| Tools | Git 2.53.0; Node v24.21.0 |
| Python 3.10/3.13 | Not available on local PATH; CI matrix not run locally |
| MATLAB / Octave | Not available on local PATH; runtime execution unverified |
| Claude | Not required or validated; all eventual profiles must explicitly select Codex |

Codex version/help checks were local only, not authentication, model-access or paid
execution checks. This sandbox prints a PATH-alias warning during Codex help/version;
the commands still exit successfully. No global installation or shell setup changed.

Explicit non-agent invocation that loads this checkout:

```bash
cd /home/tianyizh/projects/agents-orchestrator
.venv/bin/python -c 'import sys, orch; print(sys.executable); print(orch.__file__)'
.venv/bin/python -m orch.cli --help
```

The [evaluation protocol](assignment-evaluation.md#explicit-wsl-environment) contains
the later run-command template with explicit Codex worker/planner profiles and an
explicit case DB. It has pending placeholders deliberately and was not executed.
Do not use the unqualified global `orch` or the default real database.

## Validation

| Check | Result |
| --- | --- |
| Focused runtime/schema/record/size/bytecode/scheduler/topology tests | 115 passed |
| Full repository suite (`.venv/bin/pytest -q`) | 269 passed |
| Scheduling invariance, independent pytest processes | 30/30 passed on final implementation |
| Pyflakes on changed Python files | Passed |
| `.venv/bin/python -m pip check` | No broken requirements |
| `git diff --check` | Clean |
| Explicit project import and CLI help/rate help | Passed |

Tests cover solo and fanout, Codex-only configuration without Claude, raw vs corrected
predictions, exact vs effective history counts, retries, missing/zero queue waits and
migration-consistent rounding, delayed checks/integration, interrupted CLI/check/version
probe, partial usage/diffs, failed/no-worker runs, latest-finish vs busy-time paths, run
ratings, and additive migration/data preservation. Existing export-contract, size-merge,
bytecode and scheduler tests pass. Controlled clocks/events replace timing sleeps in
the new lifecycle tests. Tests use fake CLIs, temporary repositories and temporary DBs;
`~/.orch/orch.db` was never opened, migrated or modified.

Pytest reports its existing asyncio fixture-loop-scope deprecation warning. No linter
or type-check command is mandated by pyproject/CI; Pyflakes was available and was run.
Only Python 3.14.4 was tested locally; 3.10/3.13 compatibility still needs CI.

## Remaining gates and limitations

**Missing assignment details:** freeze input hashes and initial target commit, exact
prompt, authoritative requirements/checklist, required runtime/dependencies, acceptance
checks/manual rubric, requested model/effort, slots/topology/settings, independent
history seed, budget and launch authorization. Fill the
[acceptance checklist](assignment-acceptance-template.md). If MATLAB is required,
MATLAB/toolboxes must be made available or execution must remain unverified; static
review and an unqualified Octave substitution are not a MATLAB pass.

**Software/data limits:** no known blocking failure in the local suite. Broader runtime
and real assignment behaviour are not yet validated. Hard kill/power loss can leave
unfinished rows; no crash-recovery tracing is added. Incomplete checks have no completed
check row. Shared-directory actual diff sizes remain NULL. Agent-created commits are
preserved intact and can still contain conflicting bytecode. Unknown costs remain
unknown; totals can be partial. Historical execution tails cannot be recovered. Wall
clock adjustments affect persisted spans. Expanded format-7 exports, richer prediction
reports and learned policies remain deferred.

One large run can evaluate whether this assignment's decomposition, integration,
verification and data collection work end to end, and whether its whole deliverable
meets the frozen criteria. It cannot establish general superiority of fanout, solo,
the scheduler or the size rubric. Earlier easy xs/s real runs are smoke tests only.
