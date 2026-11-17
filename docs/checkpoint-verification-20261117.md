# Preparation branch checkpoint — 17 November 2026

Reviewed `prep/large-assignment` at `26f5431` against local `main` (`102622e`).
The starting working tree was clean: the preparation implementation was already
committed. This checkpoint finishes verification of that scope and fixes the misleading
`rework` help text, which advertised the run-rating option supported only by `rate`.
No Model Registry, Adaptive Model Router, new selection policy or export format is added.

## Completed scope and review

- Size tags and original-component size merging; attributable attempt diff sizes and
  separate filtering of newly added bytecode from orch-created commits.
- Raw dispatch prediction snapshots, queue waits/aggregates, whole-run ratings and
  partial telemetry on graceful interruption.
- Additive schema-v3 execution boundaries/spans, distinct from existing CLI timing and
  legacy metrics. Execution includes attempt checks and integration, excluding final
  checks/review; historical execution fields are not guessed.
- Existing format-6 export and prediction keys/policy are preserved. Reviewed runtime,
  CLI, workspace, schema and contract changes; no blocking regression was found in the
  verified scope. The only runtime-source correction here restores attempt-only
  `rework` help.
- Strengthened the v2-to-v3 migration test with populated runs, tasks, attempts, ratings,
  skills, checks, metrics and benchmark results. It compares every pre-existing table
  column/value, checks database integrity and NULL execution fields, and injects a
  failure after the v3 statements to verify rollback and successful retry.

## Verification executed

Project interpreter: Python 3.14.4, `.venv/bin/python`, importing this checkout.

| Check | Result |
| --- | --- |
| Baseline `.venv/bin/pytest -q` | 269 passed |
| Strengthened `tests/test_schema.py` | 10 passed |
| Final `.venv/bin/pytest -q` | 270 passed in 29.23 s |
| Subprocess CLI smoke checks | 37 invocations passed, including expected error exits |
| Pyflakes on all changed branch Python files | Passed |
| `.venv/bin/python -m pip check` | No broken requirements |
| `git diff --check` | Passed |

CLI smoke checks used fake agents, a disposable Git repository and an explicit scratch
database: help, fanout execution with checks/review/integration, runs/show, all stats
groupings, attempt/run ratings, invalid/missing ratings, rework, exclude/undo, format-6
export, benchmark reporting and apply. They verified the user's original checkout and
staged edit survive the run, and tested apply after committing that fixture edit.
A simulated newer-schema database remained readable through reporting/export commands
and refused a rating write without changing its schema version or existing rating.
Existing suite coverage also exercises solo/auto, scheduling, budgets, retries,
cancellation, worktree isolation, migrations and export contracts.

Reproduction script and per-command output are local scratch artifacts:
`~/scratch/20261117_orch-checkpoint/verify_cli.py` and
`~/scratch/20261117_orch-checkpoint/cli-0h5u890a/cli-results.json`.
The scratch script creates a new fixture directory on every invocation.

## Database compatibility and remaining limits

No production database was opened through Store/CLI, migrated, reset or overwritten.
All verification writes targeted temporary/scratch databases and repositories.
Schema v3 is additive, backed up before migration, and retains legacy values. Existing
backup files are kept. CLI reporting commands can also migrate older databases on open;
they are not a way to avoid an upgrade. Version-aware older writers reject a v3 DB;
unversioned older binaries should not be used against it. No production upgrade or
rollback was exercised in this checkpoint.

No implementation item remains unfinished within the preparation scope. Format-7
exports, richer training/prediction reports and learned policies remain deferred per
the existing plan. Model Registry and Adaptive Model Router remain unstarted.

Verification used fake agents rather than paid end-to-end model calls. Python 3.10/3.13
CI compatibility was not run locally. Pytest emits its existing unset asyncio fixture
scope deprecation warning. Hard process death can leave incomplete telemetry; shared
directory diff sizes and unavailable usage/cost remain NULL; historical execution tails
cannot be reconstructed; agent-created commits can still contain bytecode. Wall-clock
changes can affect persisted spans. Comparative scheduling/topology benefits still
require controlled evaluation.

The verified state is stable enough to serve as the checkpoint for a new feature
branch. This conclusion covers local implementation and CLI compatibility, not broad
model-performance claims or a production-database rollout.
