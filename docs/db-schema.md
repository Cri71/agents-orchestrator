# orch.db schema (a versioned contract)

The database (`~/.orch/orch.db`, or `--db`) records every run, task and agent attempt. Its
schema version is SQLite's `PRAGMA user_version`. Current: `user_version` = 2.

`tests/test_schema.py::test_schema_doc_lists_every_column` fails if a table, view or column
of a fresh database is missing from this file.

## Rules

- **Versions only add.** A schema change is a new step in `MIGRATIONS` (`src/orch/store.py`)
  with the next version number. A step may add tables, columns, indexes and views, and
  backfill them. It never drops or renames a column, and never changes what an existing
  column means. It is listed under [History](#history) with its backfills.
- A step runs once, in one transaction that ends by setting `user_version`. If it fails,
  the database stays at the previous version.
- Before migrating an existing file, orch copies it to `<file>.bak-v<old version>` next
  to it. An existing copy with that name is kept, never overwritten.
- A database whose `user_version` is newer than the running orch: `runs`, `show`, `stats`,
  `export` and `bench report` open it read-only, and every other command exits with
  status 2 and says which version it needs.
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

Written since v2 was added: `size`, `tags_source`, `lines_added`, `lines_removed`,
`files_changed_n` and `cohort`. The prediction columns, queue wait and run rating are
filled by later PRs (see [specs/training-dataset.md](specs/training-dataset.md)).

## Tables

Times are Unix seconds (`*_at`) or milliseconds (`*_ms`). Scores are 0–1.

### `runs`

| Column | Since | Meaning |
| --- | --- | --- |
| `id` | 1 | |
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
| `human_score` | 2 | your rating of the run's whole result |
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
| `started_at`, `finished_at` | 1 | |
| `type` | 1 | planner/tagger tag: code, fix, refactor, test, docs, ... |
| `difficulty` | 1 | `easy`, `medium`, `hard` |
| `size` | 2 | expected size of the change, from the planner or tagger: lines added plus removed, tests and docs included, `xs` < 10, `s` < 50, `m` < 200, `l` < 500, `xl` ≥ 500. A task orch merged from several gets their original exclusive upper bounds summed without intermediate rounding; NULL when any part, or the reply, has no valid size. Not used by the scheduler |
| `tags_source` | 2 | who set type/difficulty/size: `planner` (also when `auto` collapsed the plan to solo) or `tagger` (solo); NULL when the task has none of the three |
| `accepted_attempt_id` | 1 | the attempt whose result the task kept |
| `files` | 1 | JSON list of planned files. Local only (exported as a count) |
| `interface` | 1 | Local only |
| `depth` | 1 | depth in the dependency graph |
| `on_critical_path` | 1 | the task is on the run's critical chain |
| `merged_from` | 1 | JSON keys of planned tasks merged into this one. Local only |

### `attempts`

One agent call: planner, worker, reviewer or grader. Retries are separate rows.

| Column | Since | Meaning |
| --- | --- | --- |
| `id`, `run_id`, `task_id` | 1 | `task_id` NULL for planner rows |
| `role` | 1 | planner, worker, reviewer, grader |
| `agent` | 1 | slot name |
| `backend` | 1 | `claude` or `codex` |
| `model`, `model_resolved`, `effort` | 1 | requested model, reported model, effort |
| `label` | 1 | display name |
| `status` | 1 | running, ok, failed, timeout, stalled, cancelled |
| `started_at`, `finished_at`, `wall_ms` | 1 | |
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

The three diff columns are measured when a worker attempt ends, failed ones included,
against the commit its worktree started from: the agent's own commits, staged, unstaged
and untracked files, minus `.gitignore`d files, lockfiles and Python bytecode
(`gitutil.GENERATED_FILES`). A
binary file counts as a file with no lines. Worktree mode only; NULL in a shared
directory, where a diff can't be told apart by attempt. Unlike `files_changed`, which
lists what orch committed, `files_changed_n` also sees the agent's own commits.
| `merge_status` | 1 | how the attempt's branch merged |
| `pred_ms`, `pred_tokens`, `pred_cost`, `pred_quality` | 1 | the predictor's numbers at this attempt's dispatch (retries too) |
| `pred_source` | 1 | `hardcoded`, `bundled` (prior), `local` (history), `blended` |
| `pred_success` | 2 | predicted chance this attempt is accepted |
| `pred_quality_se` | 2 | standard error of `pred_quality` |
| `pred_n` | 2 | local tasks in the exact bucket behind the prediction |
| `pred_w` | 2 | weight of local history, n/(n+k); 0 = prior only |
| `rank_ms`, `slack_ms`, `sched_json` | 1 | the scheduler's view at dispatch |
| `excluded_reason` | 1 | `orch exclude`. Local only (exported as a flag) |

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
| `critical_path_ms`, `pred_critical_path_ms` | 1 | actual, and predicted at plan time |
| `schedule_overhead_ms` | 1 | makespan − critical path |
| `retry_ms` | 1 | worker time spent on attempts that were not accepted |
| `critical_chain` | 1 | JSON task keys. Local only |
| `bottleneck_task_id` | 1 | |
| `utilization`, `parallelism`, `max_parallelism` | 1 | |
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
`on_critical_path`; `backend`, `model`, `effort` (accepted, else last, worker attempt);
`first_pred_ms`, `first_pred_tokens`, `first_pred_cost`, `first_pred_success`,
`first_pred_source` (the first worker attempt); `queue_wait_ms` (the first worker
attempt's); `busy_ms`, `tokens`, `cost`, `cost_unknown_attempts` (all worker attempts);
`span_ms` (first start to accepted finish, done tasks only); `attempts`, `retries`,
`rework`, `done`, `excluded`; `lines_added`, `lines_removed`, `files_changed_n`,
`checks_run`, `checks_passed`, `reviewer_score`, `human_score` (accepted attempt).
