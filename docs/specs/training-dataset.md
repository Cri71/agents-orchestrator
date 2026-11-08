# Spec: orch.db as the predictor's training dataset (DB schema v2, execution timing extension v3)

Status: accepted 2026-11-06; runtime collection implemented on the large-run preparation branch (2026-11-08). Schema v3 adds separate execution timing; format 7 and richer reports remain deferred.

Goal: every finished task in `~/.orch/orch.db` is a complete training row for a predictor of
time, tokens, cost and pass rate per (task × agent profile), and every run is a complete row
for run-level questions (mode, critical path, utilization). Training stays in
`orch_trainer`. Scheduling behaviour does not change in any of these PRs: the predictor's
keys stay (cli, model, effort, type, difficulty).

## Historical baseline (main at 70cf96b)

Most of the requested fields are already recorded. Coverage in the current DB: 308 worker
attempts, 300 with `pred_ms`, 300 with `ready_at`; 303 tasks, 288 tagged; 114 of 117
runs have `run_metrics`.

| Requested | Where it is today |
| --- | --- |
| profile: CLI, model, effort | `attempts.backend`, `model`, `model_resolved`, `effort` |
| orch + CLI versions | `runs.orch_version`, `runs.cli_versions` (JSON), `runs.prompts_hash`, `runs.orch_commit` |
| task type, difficulty | `tasks.type`, `tasks.difficulty` (planner; solo runs via the tagger) |
| predicted time/tokens/cost at dispatch | `attempts.pred_ms`, `pred_tokens`, `pred_cost`, `pred_quality` |
| which predictor | `attempts.pred_source` (`hardcoded`/`bundled` = prior, `local` = history, `blended`), `runs.predictions` (which prior file) |
| actual time/tokens/cost | `attempts.wall_ms`, token columns, `cost_usd`, `cost_source` |
| queue wait | `attempts.started_at − attempts.ready_at` (not exported) |
| retries / rework | `attempts.attempt_no`, `retry_reason`, `tasks.attempts`, `attempts.rework` |
| test/build pass | `checks` (per attempt, and run-level `hidden` from benches) |
| reviewer score, human rating | `attempts.reviewer_score`, `human_score` |
| per run: mode, wall, critical path, bottleneck, utilization | `runs.mode`, `run_metrics.*` |

So the real gaps are:

1. **The schema has no version.** `PRAGMA user_version` is 0; `_ADDED_COLUMNS` adds
   columns ad hoc and backfills are keyed on "column was just added". Nothing stops an
   older orch from opening a newer DB.
2. **No size tag** separate from difficulty.
3. **The prediction is only partly stored**: predicted pass rate (`Prediction.success`),
   the quality uncertainty, the local sample size and the history weight are computed at
   dispatch and thrown away. Without them the trainer cannot tell a confident prediction
   from a guess.
4. **No task-level row.** Predictions and actuals live on attempts; a task's queue wait,
   end-to-end time and first-dispatch prediction need a join nobody has written.
5. **The export has no predictions, no queue wait and no run-level rows.** `run_metrics`
   never leaves the machine.

## Versioning

The contract is [db-schema.md](../db-schema.md): every table and column, the version that
added it, and what is local only. The rules:

- `PRAGMA user_version` holds the DB schema version.
- **v1** = the schema at main 70cf96b. Opening an unversioned DB runs today's `_migrate`
  unchanged (its backfills included), then sets `user_version = 1`. `_ADDED_COLUMNS` is
  frozen from then on.
- **v2+**: `MIGRATIONS = ((2, _V2), ...)` in `store.py`. Each step runs once, in one
  transaction that ends by setting `user_version`; a failure leaves the previous version.
  A step only adds tables, columns, indexes and views, or backfills.
- Before migrating an existing file, orch copies it to `orch.db.bak-v<old>` next to it
  (an existing copy is kept, never overwritten).
- A DB newer than the running orch: `runs`, `show`, `stats`, `export` and `bench report`
  open it read-only; every other command exits 2 and says which version it needs.
- Views (`task_outcomes`, `task_rows`) are recreated on every start.

## Schema v2

```sql
-- tasks: planner-assigned size, and who assigned the tags
ALTER TABLE tasks ADD COLUMN size        TEXT;     -- xs | s | m | l | xl
ALTER TABLE tasks ADD COLUMN tags_source TEXT;     -- planner | tagger

-- attempts (every attempt, retries included): the rest of the dispatch-time prediction;
-- pred_ms, pred_tokens, pred_cost, pred_quality, pred_source exist since v1
ALTER TABLE attempts ADD COLUMN pred_success    REAL;    -- predicted chance it is accepted
ALTER TABLE attempts ADD COLUMN pred_quality_se REAL;    -- standard error of pred_quality
ALTER TABLE attempts ADD COLUMN pred_n          INTEGER; -- local tasks in the exact bucket
ALTER TABLE attempts ADD COLUMN pred_w          REAL;    -- local history weight n/(n+k); 0 = prior only
ALTER TABLE attempts ADD COLUMN queue_wait_ms   INTEGER; -- started_at - ready_at, workers only
-- attempts: actual size of the diff, to check the planner's size against
ALTER TABLE attempts ADD COLUMN lines_added     INTEGER;
ALTER TABLE attempts ADD COLUMN lines_removed   INTEGER;
ALTER TABLE attempts ADD COLUMN files_changed_n INTEGER;

-- run_metrics: aggregates only, named as such
ALTER TABLE run_metrics ADD COLUMN queue_wait_mean_ms INTEGER;
ALTER TABLE run_metrics ADD COLUMN queue_wait_max_ms  INTEGER;

-- runs: your rating of the whole result (fanout vs solo is judged on it)
ALTER TABLE runs ADD COLUMN human_score    REAL;
ALTER TABLE runs ADD COLUMN human_note     TEXT;  -- local only
ALTER TABLE runs ADD COLUMN human_rated_at REAL;

-- benches: which benches compare directly
ALTER TABLE benches ADD COLUMN cohort TEXT;

CREATE INDEX idx_tasks_size ON tasks(type, size);
```

Backfills in v2, from what v1 recorded:

- `tags_source`: `tagger` for tagged tasks of solo runs, `planner` for fanout runs
  (NULL when the topology is unknown).
- `queue_wait_ms`: `started_at − ready_at` for worker attempts with `ready_at`.
- `files_changed_n`: the length of `files_changed`.
- `queue_wait_mean_ms`, `queue_wait_max_ms`: from those.
- `benches.cohort = 'through-round-d'` for every existing bench.
- Everything else stays NULL for old rows: the predictor's inputs and diff line counts
  at the time can't be recovered.

On a copy of the current DB: 230 planner and 58 tagger tasks, 15 untagged; 300 worker
attempts get a queue wait (mean 39 s, max 220 s); 278 get `files_changed_n`; 24 benches
become `through-round-d`.

`size` (planner prompt, PR 2) is the expected size of the change, independent of how
hard it is to get right, in lines added plus removed with tests and docs: `xs` < 10,
`s` < 50, `m` < 200, `l` < 500, `xl` ≥ 500. A task orch merges from several gets their
original exclusive upper bounds summed without intermediate rounding (`s` + `s` → `m`); an invalid or missing size is NULL. `lines_added + lines_removed` and `files_changed_n` are the actual size per
attempt (from the attempt's diff), so the labels can be checked.

`pred_source` keeps its four values (`hardcoded`/`bundled` = prior, `local` = history,
`blended`); a trained model will add `model`. `runs.predictions` already identifies the
prior file. `pred_ms` stays the predictor's raw number: the scheduler's in-run speed
correction (#46) is in `sched_json` and is not a prediction to train against.

### View `task_rows` (one row per task)

The first dispatch's prediction next to what the task took; every attempt's own
prediction stays on `attempts`. Columns: task tags (`type`, `difficulty`, `size`,
`tags_source`, `depth`, `on_critical_path`); the accepted attempt's profile;
`first_pred_*`; the first attempt's `queue_wait_ms`; `busy_ms`, `tokens`, `cost` over all
worker attempts; `span_ms` (first start to accepted finish); `attempts`, `retries`,
`rework`, `done`, `excluded`; the accepted attempt's actual size, checks and scores.

### Bench cohorts

The planner prompt change in PR 2 changes `prompts_hash`, so benches after it are not
directly comparable with reportD. PR 2 makes `orch bench` write
`cohort = 'post-round-d'`, and `orch bench report` shows it in its title (a report covers
one bench, so it never mixes cohorts; comparisons across benches should group by it).

## Deferred export proposal (format 7; not implemented)

Attempt rows (`orch export --anonymized`) gain:
`db_schema_version`, `size`, `tags_source`, `queue_wait_ms`, `lines_added`,
`lines_removed`, `files_changed_n`, `pred_ms`, `pred_tokens`, `pred_cost`,
`pred_quality`, `pred_quality_se`, `pred_success`, `pred_source`, `pred_n`, `pred_w`.

New run rows (`orch export --anonymized --runs`), one per finished run:
`export_format_version, db_schema_version, orch_version, prompts_hash, run_id, mode,
topology, permission_profile, slots, tasks, tasks_done, wall_ms, makespan_ms,
critical_path_ms, pred_critical_path_ms, critical_chain_len, bottleneck_task_id,
utilization, parallelism, max_parallelism, queue_wait_mean_ms, queue_wait_max_ms,
retries, reworks, total_cost, total_tokens, cost_estimated, final_check_passed,
human_score, bench_cohort`.

Not exported: `critical_chain` (task keys are planner-written text, so only its length),
`budget_stop`, `solo_pick`, `human_note`, and everything already on the never-exported
list. The free-text marker test is extended to the run export.

## Delivery status

Schema/versioning and size/diff collection are implemented, including original-component
size merging and scoped bytecode commit filtering. PR 3 runtime collection is implemented:
full raw dispatch snapshots, per-worker queue waits and aggregates, and independent
`orch rate --run` ratings. Schema v3 records execution spans separately from legacy
CLI-based metrics; see [db-schema.md](../db-schema.md). No history-dependent values are
reconstructed after dispatch. Export remains format 6 and PR 4 reporting is deferred.
The next step is a reproducible integration case study, not a new scheduling policy.

## Original PR breakdown (historical plan)

1. **Schema v2 + versioning** (this PR): `store.py`, `docs/db-schema.md`, this spec,
   `tests/test_schema.py`. Nothing writes the new columns yet, apart from the migration's
   backfills.
2. **Planner/tagger emit `size`** (`_tags.md`, `planner.py`); the supervisor writes `size`
   and `tags_source`, and `lines_added`/`lines_removed`/`files_changed_n` from the
   attempt's diff; `orch bench` writes `cohort = 'post-round-d'`. The predictor ignores
   `size`.
3. **Record the full prediction** on every attempt at dispatch (`pred_success`,
   `pred_quality_se`, `pred_n`, `pred_w`, `queue_wait_ms`), the run_metrics queue
   aggregates, `orch rate --run` for the run rating; export format 7 with attempt and run
   rows; `trainer-contract.md` updated. `scheduler.py` is read, not changed.
4. **Report**: `orch stats --by prediction` grouped by CLI × type × size (difficulty as an
   option): time, token and cost error (median |log(actual/pred)| and bias), n, split by
   `pred_source`, and planner size against actual diff size.
