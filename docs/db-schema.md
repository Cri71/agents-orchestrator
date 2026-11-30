# orch.db schema (a versioned contract)

The database (`~/.orch/orch.db`, or `--db`) records every run, task and agent attempt. Its
schema version is SQLite's `PRAGMA user_version`. Current: `user_version` = 5.

`tests/test_schema.py::test_schema_doc_lists_every_column` fails if a table, view or column
of a fresh database is missing from this file.

## Rules

- **Versions only add.** A schema change is a new step in `MIGRATIONS` (`src/orch/store.py`)
  with the next version number. A step may add tables, columns, indexes and views, and
  backfill them. It never drops or renames a column, and never changes what an existing
  column means. It is listed under [History](#history) with its backfills.
- The version steps for one upgrade run in a single writer transaction. Setting
  `user_version` commits with the schema changes. A failure leaves the prior schema intact.
- Before migrating an existing file, Orch publishes a validated SQLite backup at
  `<file>.bak-v<old version>`. Each new migration attempt uses a fresh snapshot.
  An occupied name is kept and the new backup receives a numeric suffix.
- Phase 8A leaves existing v4 Stores on v4 during regular CLI execution. Use the explicit
  operator commands in [persistent evidence](persistent-evidence.md) on a disposable copy.
  Fresh Stores initialize at v5.
- A database whose `user_version` is newer than the running orch: `runs`, `show`, `stats`,
  `export` and `bench report` open it read-only, and every other command exits with
  status 2 and says which version it needs. The offline `models` commands bypass the
  database. `routing show` opens a SQLite read-only connection at every version.
- Views are not versioned data: they are dropped and recreated on every start. Their
  columns are listed here all the same.
- **Local only** marks free text, prompts, paths and output. It never goes into
  `orch export --anonymized` (see [trainer-contract.md](trainer-contract.md)).

## History

| Version | Change | Backfill |
| --- | --- | --- |
| 0 | unversioned: databases from before versioning | |
| 1 | the schema at main `70cf96b`: `SCHEMA` plus `Store._ADDED_COLUMNS` (frozen) | score split, `permission_profile`, bench hidden checks copied into `checks` |
| 2 | `tasks.size`, `tasks.tags_source`; attempts `pred_success`, `pred_quality_se`, `pred_n`, `pred_w`, `queue_wait_ms`, `lines_added`, `lines_removed`, `files_changed_n`; run_metrics `queue_wait_mean_ms`, `queue_wait_max_ms`; runs `human_score`, `human_note`, `human_rated_at`; `benches.cohort`; index `idx_tasks_size` | `tags_source` from the run's topology for tagged tasks; `queue_wait_ms` from `started_at − ready_at` for worker attempts; `files_changed_n` from `files_changed`; the run_metrics queue aggregates from those; `cohort = 'through-round-d'` for every existing bench. The v2 prediction, diff-line and rating columns stay NULL for old rows |
| 3 | runs `execution_started_at`, `execution_finished_at`; tasks `execution_span_ms`; attempts `execution_started_at`, `execution_finished_at`, `execution_span_ms`; run_metrics `execution_makespan_ms`, `execution_parallelism`, `execution_utilization` | None: historical execution boundaries were not recorded and cannot be reconstructed exactly. Legacy metrics are unchanged |
| 4 | Immutable registry snapshots, shadow routing decisions, and nullable run and attempt references | None |
| 5 | Finalized portable observations and independent acceptance evaluations | None |

Runtime collection now writes v2 size, prediction, queue-wait and rating columns.
Export remains format 6; expanded exports and prediction dashboards are deferred.

## Tables

Times are Unix seconds (`*_at`) or milliseconds (`*_ms`). Scores are 0–1.

### `evidence_observations`

One finalized Phase 7E observation. `id` is its stable primary key. The unique
`(source, provenance, uid)` binding names the execution. The unique
`(source, provenance, source_unit)` binding also enforces the controlled source run
identity. `local_run_id` is an optional unique FK to `runs.id`. It requires matching
native execution facts. External and Direct Solo records use NULL.

| Column | Since | Meaning |
| --- | --- | --- |
| `id`, `source`, `uid` | 5 | Observation ID, source namespace, execution UID |
| `provenance`, `source_unit` | 5 | Phase 7E cohort and original source unit |
| `local_run_id` | 5 | Optional native Store run binding |
| `sha256`, `origin_sha256` | 5 | Original sealed document digest and first input envelope digest when present |
| `available_at`, `received_at` | 5 | Portable evidence availability and first local receipt |
| `backend`, `model`, `effort` | 5 | Unanimous requested Worker dimensions, including NULL for missing or mixed values |
| `task_category`, `topology`, `outcome` | 5 | Portable inspection dimensions |
| `payload_json` | 5 | Versioned, sealed, sanitized Phase 7E document |

### `evidence_acceptance`

Independent evaluations keyed by `(observation_id, sha256)`. The first field is an
FK to `evidence_observations.id`. Labels stay separate from execution facts and have
their own measurement and availability chronology.

| Column | Since | Meaning |
| --- | --- | --- |
| `observation_id`, `sha256` | 5 | Stable observation binding and sealed label digest |
| `verdict` | 5 | Original formal or manual result, including unknown |
| `available_at`, `received_at` | 5 | Portable label availability and first local receipt |
| `origin_sha256` | 5 | First input envelope digest when present |
| `payload_json` | 5 | Versioned sealed label with artifact, evaluator protocol, proof, provenance, observed time and test/integrity flags |

### `model_registry_snapshots`

| Column | Since | Meaning |
| --- | --- | --- |
| `id` | 4 | Snapshot ID |
| `content_hash` | 4 | Unique SHA-256 of the canonical Phase 1 payload |
| `payload_json` | 4 | Canonical registry JSON with original unknown values. Local only |
| `created_at` | 4 | Time first stored |

### `routing_decisions`

Phase 4D prospective protocols, assessments and operator rehearsal records
are versioned files. They add no routing decision fields or schema migration.
See [prospective routing](prospective-routing.md).

| Column | Since | Meaning |
| --- | --- | --- |
| `id` | 4 | Decision ID |
| `run_id` | 4 | Owning run and its registry pin |
| `task_id` | 4 | Worker task, or NULL for a preflight, planner or reviewer |
| `role` | 4 | Attempt role |
| `sequence_no` | 4 | Unique per-run decision order |
| `created_at` | 4 | Time recorded before the invocation |
| `decision_json` | 4 | Versioned inputs, recommendation, reasons and any live selection and reservation. Local only |

An attempt links to at most one decision, and a decision links to at most one attempt.
A live abstention can have no linked attempt. Requested and observed model, reservation
reconciliation and execution status come from the linked attempt when present.
See [Model Router](model-router.md) for the decision payload and replay contract.

Phase 4A stores versioned invocation evidence at `attempts.result_json._execution_facts`.
Worker handoff fields keep their existing keys in the same object. Run phase observations
use reserved keys in `runs.config_json`. Historical rows are read with unknown evidence
where provenance is absent. See the [execution evidence contract](model-performance.md).

### `runs`

| Column | Since | Meaning |
| --- | --- | --- |
| `id` | 1 | |
| `registry_snapshot_id` | 4 | Registry pinned before planning for a shadow run. NULL if off or unavailable. |
| `prompt` | 1 | the goal. Local only |
| `status` | 1 | planning, running, done, failed, cancelled |
| `workdir` | 1 | Local only |
| `config_json` | 1 | the run's config. Local only |
| `final_output` | 1 | Local only |
| `created_at`, `finished_at` | 1 | |
| `orch_commit` | 1 | orch's own git commit |
| `orch_version` | 1 | `orch.__version__` |
| `cli_versions` | 1 | JSON `{cli: version}` |
| `prompts_hash` | 1 | hash of `src/orch/prompts/*` |
| `topology` | 1 | `solo` or `fanout` |
| `topology_reason` | 1 | why `auto` chose it. Local only |
| `mode` | 1 | `low`, `medium`, `high` |
| `permission_profile` | 1 | what `--permissions` meant (`config.PERMISSION_PROFILES`) |
| `base_commit` | 1 | commit the run started from |
| `bench_id` | 1 | the bench this run belongs to, else NULL |
| `workspace` | 1 | worktree or in-place. Local only |
| `result_branch` | 1 | Local only |
| `predictions` | 1 | JSON: which prior the run's predictions used |
| `budget_stop` | 1 | `--max-cost` stopped dispatch: what and why. Local only |
| `solo_pick` | 1 | JSON: the solo run's agent choice and each candidate's predictions |
| `human_score` | 2 | whole-result rating via `orch rate --run RUN_ID SCORE [--note TEXT]`; independent of attempt ratings |
| `execution_started_at`, `execution_finished_at` | 3 | first task ready through execution-phase completion, including retry handling and integration; excludes final run checks and review. NULL if execution never reached a ready task |
| `human_note` | 2 | Local only |
| `human_rated_at` | 2 | |

### `tasks`

| Column | Since | Meaning |
| --- | --- | --- |
| `id`, `run_id` | 1 | |
| `key`, `title`, `prompt` | 1 | planner-written. Local only |
| `depends_on` | 1 | JSON list of task keys. Local only (exported as a count) |
| `preferred` | 1 | CLI the planner suggested |
| `status` | 1 | pending, running, done, failed, ... |
| `attempts` | 1 | worker attempts made |
| `output` | 1 | Local only |
| `started_at`, `finished_at` | 1 | first execution start and terminal task settlement, including checks, retries and integration |
| `execution_span_ms` | 3 | terminal task finish minus first execution start, retries and waiting between them included; NULL for tasks never started and historical rows |
| `type` | 1 | planner/tagger tag: code, fix, refactor, test, docs, ... |
| `difficulty` | 1 | `easy`, `medium`, `hard` |
| `size` | 2 | expected size of the change, from the planner or tagger: lines added plus removed, tests and docs included, `xs` < 10, `s` < 50, `m` < 200, `l` < 500, `xl` ≥ 500. A task orch merged from several gets their original exclusive upper bounds summed without intermediate rounding; NULL when any part, or the reply, has no valid size. Not used by the scheduler |
| `tags_source` | 2 | who set type/difficulty/size: `planner` (also when `auto` collapsed the plan to solo) or `tagger` (solo); NULL when the task has none of the three |
| `accepted_attempt_id` | 1 | the attempt whose result the task kept |
| `files` | 1 | JSON list of planned files. Local only (exported as a count) |
| `interface` | 1 | Local only |
| `depth` | 1 | depth in the dependency graph |
| `on_critical_path` | 1 | membership in the latest-finish dependency chain; not necessarily the longest busy-time path |
| `merged_from` | 1 | JSON keys of planned tasks merged into this one. Local only |

### `attempts`

One agent call: planner, worker, reviewer or grader. Retries are separate rows.

| Column | Since | Meaning |
| --- | --- | --- |
| `id`, `run_id`, `task_id` | 1 | `task_id` NULL for planner rows |
| `routing_decision_id` | 4 | Routing decision recorded with this attempt. NULL when no decision was recorded. |
| `role` | 1 | planner, worker, reviewer, grader |
| `agent` | 1 | slot name |
| `backend` | 1 | `claude` or `codex` |
| `model`, `model_resolved`, `effort` | 1 | requested model, reported model, effort |
| `label` | 1 | display name |
| `status` | 1 | running, ok, failed, timeout, stalled, cancelled |
| `started_at`, `finished_at`, `wall_ms` | 1 | attempt timestamps surround the CLI adapter; monotonic `wall_ms` counts CLI process startup/shutdown, excluding orch checks/commit/merge |
| `ready_at` | 1 | when this attempt could have started (deps done, or the previous try failed) |
| `queue_wait_ms` | 2 | `started_at − ready_at`, workers only |
| `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens` | 1 | as the CLI reports them (Codex counts cache inside `input_tokens`) |
| `cost_usd`, `cost_source` | 1 | `reported` or `estimated` |
| `exit_code` | 1 | |
| `session_id` | 1 | Local only |
| `error` | 1 | Local only |
| `permission_denials`, `num_turns` | 1 | |
| `score`, `score_source` | 1 | legacy, no longer written |
| `attempt_no` | 1 | 1 for the first try at the task |
| `retry_reason` | 1 | why this attempt led to a retry |
| `reviewer_score`, `reviewer_attempt_id` | 1 | |
| `human_score`, `human_rated_at` | 1 | `orch rate` |
| `human_note` | 1 | Local only |
| `rework`, `rework_source` | 1 | the result was later marked for rework |
| `rework_note` | 1 | Local only |
| `worktree`, `result_json` | 1 | Local only |
| `files_changed` | 1 | JSON paths. Local only (exported as a count) |
| `files_changed_n` | 2 | files the attempt's diff changed |
| `lines_added`, `lines_removed` | 2 | lines in the attempt's diff |

| `execution_started_at`, `execution_finished_at`, `execution_span_ms` | 3 | attempt execution start (before worktree setup) through checks, commit/merge and worktree release; CLI timestamps remain separate. NULL for historical/non-worker attempts |
| `merge_status` | 1 | how the attempt's branch merged; NULL if not reached |
| `pred_ms`, `pred_tokens`, `pred_cost`, `pred_quality` | 1 | the predictor's numbers at this attempt's dispatch (retries too) |
| `pred_source` | 1 | `hardcoded`, `bundled` (prior), `local` (history), `blended` |
| `pred_success` | 2 | predicted chance this attempt is accepted |
| `pred_quality_se` | 2 | standard error of `pred_quality` |
| `pred_n` | 2 | local tasks in the exact bucket behind the prediction |
| `pred_w` | 2 | actual local-history weight used at dispatch; n/(n+k) uses the effective (possibly wider) local bucket count, which can differ from `pred_n`; 0 = prior only |
| `rank_ms`, `slack_ms`, `sched_json` | 1 | the scheduler's view at dispatch |
| `excluded_reason` | 1 | `orch exclude`. Local only (exported as a flag) |


The three diff columns are measured when a worker attempt ends, failed ones included,
against the commit its worktree started from: the agent's own commits, staged, unstaged
and untracked files, minus `.gitignore`d files, lockfiles and Python bytecode
(`gitutil.GENERATED_FILES`). A
binary file counts as a file with no lines. Worktree mode only; NULL in a shared
directory, where a diff can't be told apart by attempt. Unlike `files_changed`, which
lists what orch committed, `files_changed_n` also sees the agent's own commits.

### `attempt_skills`

| Column | Since | Meaning |
| --- | --- | --- |
| `attempt_id`, `skill`, `at` | 1 | a skill the attempt loaded |

### `checks`

| Column | Since | Meaning |
| --- | --- | --- |
| `id`, `run_id` | 1 | |
| `attempt_id` | 1 | NULL for run-level checks |
| `kind` | 1 | test, build, lint, custom, hidden (bench) |
| `command` | 1 | Local only |
| `exit_code`, `passed`, `wall_ms` | 1 | |
| `concurrent_attempts` | 1 | other workers running at the time |
| `output_tail` | 1 | Local only |
| `created_at` | 1 | |

### `run_metrics`

| Column | Since | Meaning |
| --- | --- | --- |
| `run_id`, `slots` | 1 | |
| `wall_ms`, `plan_ms`, `review_ms`, `check_ms` | 1 | |
| `makespan_ms` | 1 | first task ready to last worker finish |
| `critical_path_ms`, `pred_critical_path_ms` | 1 | longest dependency path weighted by summed worker CLI time (retries included), and the predicted length at plan time |
| `schedule_overhead_ms` | 1 | legacy makespan minus busy-time critical path: a composite gap, not directly scheduler waste |
| `retry_ms` | 1 | worker time spent on attempts that were not accepted |
| `critical_chain` | 1 | latest-finish dependency chain: walk back from the latest terminal task via the latest-finishing dependency. May differ from the longest busy-time path. JSON task keys, local only |
| `bottleneck_task_id` | 1 | largest summed CLI busy time on the latest-finish chain; not a causal diagnosis |
| `utilization`, `parallelism` | 1 | legacy worker CLI busy sum divided by slots × legacy makespan, or legacy makespan respectively |
| `max_parallelism` | 1 | summed task CLI busy time / busy-time critical path: a dependency-based average-parallelism upper bound with unlimited slots, fixed task weights and only dependency constraints; not peak concurrency or evidence of insufficient slots |
| `execution_makespan_ms` | 3 | persisted execution finish minus first-ready timestamp, including checks, retry handling and integration; NULL if boundaries unavailable |
| `execution_parallelism`, `execution_utilization` | 3 | worker CLI busy sum divided by execution makespan, or slots × execution makespan; NULL for zero/unavailable denominator |
| `tasks`, `tasks_done`, `retries`, `reworks` | 1 | |
| `total_cost`, `total_tokens`, `cost_estimated` | 1 | |
| `avg_quality`, `unscored` | 1 | |
| `final_check_passed` | 1 | |
| `queue_wait_mean_ms`, `queue_wait_max_ms` | 2 | over the run's worker attempts |

### `benches`

| Column | Since | Meaning |
| --- | --- | --- |
| `id`, `suite` | 1 | |
| `orch_commit`, `prompts_hash`, `grader_profile` | 1 | |
| `configs_json`, `repeats`, `created_at` | 1 | |
| `cohort` | 2 | benches that can be compared directly. `through-round-d`: every bench before the planner's size tag changed the prompts; `post-round-d`: written by `orch bench` since (`bench.BENCH_COHORT`) |

### `bench_results`

| Column | Since | Meaning |
| --- | --- | --- |
| `id`, `bench_id`, `suite`, `case_id`, `config`, `repeat_no`, `run_id` | 1 | |
| `checks_json`, `rubric_json`, `rules_json` | 1 | grading detail. Local only |
| `score`, `passed`, `wall_ms`, `cost_usd`, `created_at` | 1 | |
| `case_hash`, `hidden_hash` | 1 | |

## Views

### `task_outcomes`

One row per task, for `orch stats --by type` and the predictor: `task_id`, `run_id`,
`mode`, `topology`, `type`, `difficulty`, `depth`, `backend`, `model`, `effort` (of the
accepted, else last, worker attempt), `done`, `attempts`, `busy_ms`, `tokens`, `cost`,
`cost_unknown_attempts`, `quality`, `scored`, `rework`.

### `task_rows`

One row per task, for training: the first dispatch's prediction next to what the task
took. Each attempt keeps its own prediction in `attempts`.

`task_id`, `run_id`, `type`, `difficulty`, `size`, `tags_source`, `depth`,
`on_critical_path`, `execution_span_ms` (new execution span, distinct from legacy `span_ms`); `backend`, `model`, `effort` (accepted, else last, worker attempt);
`first_pred_ms`, `first_pred_tokens`, `first_pred_cost`, `first_pred_success`,
`first_pred_source` (the first worker attempt); `queue_wait_ms` (the first worker
attempt's); `busy_ms`, `tokens`, `cost`, `cost_unknown_attempts` (all worker attempts);
`span_ms` (first start to accepted finish, done tasks only); `attempts`, `retries`,
`rework`, `done`, `excluded`; `lines_added`, `lines_removed`, `files_changed_n`,
`checks_run`, `checks_passed`, `reviewer_score`, `human_score` (accepted attempt).

## Timing and collection interpretation

Agent timestamps on attempts surround the adapter call; `wall_ms` uses its monotonic
clock. Worker `queue_wait_ms` is max(0, rounded (started_at - ready_at) × 1000),
rounded to the nearest millisecond (half up, matching the v2 backfill), including
worktree setup before the CLI. Every retry gets a new ready timestamp after
settlement of the previous try; non-workers and unavailable readiness remain NULL.
Run queue aggregates use only non-NULL worker waits, retries included, and stay NULL
when there are no observations.

`runs.created_at` through `finished_at` is run wall time: CLI-version probing, planning, execution, final
checks, review and cleanup. The run row exists before version probing. Task spans use task timestamps; attempt execution spans
use their separate v3 timestamps. Execution finishes after all workers are settled,
remaining tasks are skipped, and interrupted workers are cancelled/collected. A phase
that reached readiness but dispatched nothing (e.g. budget stop) has a recorded duration;
a run failing before readiness has NULL execution boundaries. Unstarted tasks have
NULL spans; failed/cancelled tasks that started have spans through terminal settlement.
Zero durations are possible; ratios with zero denominator are NULL.

Final run checks and review follow the execution boundary. `check_ms` is the sum of
completed check durations, including per-attempt and final checks; `plan_ms` and
`review_ms` are role CLI sums. These are not additive wall-time phases: work can overlap.
A status of done means task execution completed, not that the final checks passed;
read `final_check_passed` and whole-deliverable acceptance separately.

Missing CLI usage is NULL, while reported zero remains zero. Graceful cancellation
retains partial streamed usage/model/cost and CLI time when available. Completed check
rows survive interruption; a check interrupted before returning has no completed row.
A hard kill/power loss cannot execute finalizers: unfinished rows remain unfinished;
no terminal timestamp, cost or acceptance is fabricated. There is no crash-recovery
tracing service. Execution timestamps use wall clocks; clock adjustments can affect
spans (durations are clamped at zero).

Historical legacy makespan, critical-path and composite-gap metrics can be recomputed
from retained rows. V3 execution fields cannot be inferred from worker CLI finishes:
checks and merges occurred later. No v3 backfill is attempted. Dispatch predictions
are stored before execution, never rebuilt from later history; raw values remain
separate from the scheduler speed correction in `sched_json`. Prediction keys and
selection rules are unchanged; size is recorded only.
