# Large-assignment evaluation protocol

Status: protocol only. No assignment or paid comparison has been launched.
Use [the fill-in acceptance checklist](assignment-acceptance-template.md) before a run.
Unknown academic requirements stay pending; orch does not supply them.

## Freeze the case

Create a case directory outside the target checkout. Record every supplied input file
(relative name, byte length, SHA-256), including instructions, data and attachments.
Keep immutable originals and a manifest. Record the initial target Git commit and
verify a clean checkout; hash any required non-Git inputs separately. Freeze the exact
UTF-8 prompt in a file and hash it. Record the acceptance-checklist revision/hash and
source for each requirement. Freeze automatic check scripts too. Do not put solutions
or prior generated outputs in the agent's starting snapshot.

Record the orch commit and dirty status, prompt hash (`orch.prompt_files.prompts_hash`),
Python/environment dependency versions, actual orch import path, Codex CLI path and
`codex --version`. Request model and effort explicitly once chosen; preserve resolved
model from attempts (NULL if unavailable). Record planner/reviewer profiles as well as
worker profiles, slots, topology, mode, scheduler, predictions file/hash, prior weight,
exploration, permissions, timeouts, retry cap, budget, checks, workspace and extra CLI
arguments. Keep `config_json`, CLI versions and permission profile from the run row.
Save a resolved configuration snapshot, not just command-line defaults.

Inventory runtimes and libraries needed by the assignment: executable path, version,
license/toolbox availability and a non-paid local check where applicable. A missing
runtime means its execution check is **unverified**. For MATLAB, static inspection is
not MATLAB execution, and Octave is not a substitute unless the acceptance criteria
explicitly permit it. Record MATLAB/toolbox and data availability before calling any
MATLAB runtime criterion passed. Do not install or assume dependencies silently.

## Explicit WSL environment

The prepared source is `/home/tianyizh/projects/agents-orchestrator`. Use its `.venv`
explicitly; global `orch` can point to a different pipx environment. Non-agent preflight:

```bash
cd /home/tianyizh/projects/agents-orchestrator
.venv/bin/python -c 'import sys, orch; from orch.prompt_files import prompts_hash; print(sys.executable); print(orch.__file__); print(prompts_hash())'
.venv/bin/python -m orch.cli --help
.venv/bin/python -m pip check
codex --version
```

Run commands below are templates for later authorization, **not instructions to launch
now**. Fill every placeholder, freeze the command and verify the import before use:

```bash
ORCH_CODEX_BIN=/home/tianyizh/.local/bin/codex \
/home/tianyizh/projects/agents-orchestrator/.venv/bin/python -m orch.cli \
  --db /ABSOLUTE/CASE/run.db run - -C /ABSOLUTE/CLEAN-TARGET \
  -a 'codex:MODEL:EFFORT' --planner 'codex:MODEL:EFFORT' -n SLOTS \
  --topology TOPOLOGY --mode MODE --scheduler SCHEDULER --workspace worktree \
  --permissions edit --max-attempts ATTEMPTS --timeout TIMEOUT \
  --stall-timeout STALL_TIMEOUT --max-cost BUDGET --check 'FROZEN-CHECK-COMMAND' \
  --no-tui < /ABSOLUTE/CASE/prompt.txt
```

Set all profiles to Codex; the planner otherwise defaults to Claude. Freeze any
`ORCH_CODEX_ARGS`, price overrides and prediction overrides. Keep the case DB explicit;
never let the command fall back to `~/.orch/orch.db`. The prepared version migrates
schema to v3 with an adjacent backup when needed. For a fresh experiment use a new DB
or a deliberate copy of a frozen seed, never the user's live database.

## Outcomes and evidence

Whole-deliverable acceptance against the frozen checklist is the primary quality
outcome. Save automatic check commands, exit codes, logs, runtime versions and tested
commit. Manual review covers required functionality, numerical/semantic correctness,
reproducibility and deliverable completeness only as specified by the assignment.
Define critical failures in advance from actual requirements. Track every criterion as
passed, failed, unverified or pending with evidence; absent runtime is not a pass.
Task reviewer scores are supporting evidence and may not establish whole-run quality.
Record the whole-result human assessment independently:

```bash
/home/tianyizh/projects/agents-orchestrator/.venv/bin/python -m orch.cli \
  --db /ABSOLUTE/CASE/run.db rate --run RUN_ID SCORE --note 'assessment and evidence reference'
```

Log each human intervention with timestamp, reason, exact follow-up instruction, manual
edit/diff, affected run/commit and minutes spent. Separate autonomous output from the
post-intervention result and include human time in the case report. Preserve the
integration branch, output logs, result commit and a consistent SQLite backup after
completion. If copying a DB with WAL active, use SQLite's backup API rather than only
copying the main file.

## Timing and interpretation

Report CLI time, task execution spans, execution makespan and whole-run wall separately
using [the schema definitions](db-schema.md). Attempt checks and integration belong to
execution; final checks and reviewer follow it. Sum-of-check and agent times can
overlap and are not additive wall-time phases. Inspect unknown-cost and incomplete
attempts; do not treat NULL telemetry as measured zero. Final-check failures and human
acceptance are separate from orch's task-completion status.

`makespan_ms` is legacy agent-finish timing. New `execution_makespan_ms` includes the
execution tail. A makespan-minus-busy-critical-path gap is composite, not scheduler
waste. Summed busy time / busy critical path bounds dependency-based average
parallelism under fixed weights and unlimited slots, not peak concurrency. A gap from
observed parallelism does not diagnose slot shortage. Latest-finish dependency chains
can differ from the longest busy-time path.

## Optional solo/fanout comparison

Do not launch a comparison as part of preparation. If later authorized:

1. Create independent clean repositories from the same frozen target commit and input
   manifest. Neither may contain the other's solution or generated output.
2. Use SQLite backup to freeze a seed history, then make an independent DB copy for
   each run. Both start with identical history; the second must not learn from the first.
   A fresh empty seed is also valid if documented. Keep config/price/prediction files fixed.
3. Hold requested model, effort, permissions, mode, check scripts, budgets and relevant
   settings fixed except the intended experimental variable. State whether slot count
   is part of the treatment; solo necessarily uses one worker. Planner prompts/call
   counts and review overhead differ by topology and are part of the comparison.
4. Record run order, environment/load, human interventions and any deviations. Do not
   cherry-pick retries or omit failed runs. Evaluate both whole outputs blind to run
   identity where practical, against the same checklist.

One large run is an integration case study: it can expose recording, integration,
verification and task-decomposition problems for this case. Even a paired run cannot
establish general superiority of a topology, scheduler, model or size rubric. Repeated,
varied, controlled cases are needed for those claims.
