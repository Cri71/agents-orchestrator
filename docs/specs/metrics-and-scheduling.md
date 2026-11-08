> Historical draft superseded by [roadmap.md](roadmap.md) and the current
> [schema contract](../db-schema.md). In particular, the draft's scheduler-waste and
> slot-shortage interpretations below are obsolete: the gap is composite, the
> dependency ratio is an average-parallelism bound, and latest-finish and longest
> busy-time paths can differ. Use v3 execution boundaries for new runs.

# Spec: metrics for model selection, run modes and scheduling

Status: superseded by [roadmap.md](roadmap.md), which merges this spec with the other draft. Kept for history.

## Goal

orch already logs one row per CLI call in `attempts` (profile, time, tokens, cost, turns,
status, a 0 to 1 score). That is enough to say "model X was cheaper than model Y", but not
enough to say "model X is the right choice for *this* task in *this* run". This spec adds:

1. The data that makes a score comparable: what kind of task it was, whether objective
   checks passed, how much retrying it took, and who gave the score.
2. A run-level **mode** (`low`, `medium`, `high`) that sets how much the run trades cost
   against time and quality.
3. A scheduler that uses the history to put the right profile on the right task, so the
   critical path is short and cheap models take the tasks that have slack.
4. Metrics that show whether the scheduling worked: predicted vs actual, queue wait,
   critical path, bottleneck, utilization and parallelism, and a per-mode comparison.

Non-goals for now: training a model on the logs (the schema keeps that possible), per-role
prompts and skills, and per-agent git worktrees (but see [Checks and the shared
directory](#checks-and-the-shared-directory)).

## What exists today (main at `e6a0e42`)

| Piece | Today |
| --- | --- |
| `runs` | prompt, status, workdir, `config_json`, final output, `created_at`, `finished_at` |
| `tasks` | key, title, prompt, `depends_on` (JSON), `preferred` backend, status, attempt count, output, `started_at` (first attempt), `finished_at` |
| `attempts` | role, slot, backend, model, `model_resolved`, effort, label, status, timing, tokens, `cost_usd` (Claude only), `num_turns`, `permission_denials`, `score`, `score_source` |
| Planner | one LLM call returning `{id, title, prompt, depends_on, agent}` per task |
| Scheduling | first fit: any ready task goes to the first idle slot, preferring its `agent` backend and avoiding slots it already failed on |
| Scores | the reviewer writes one score per task on the accepted attempt; `orch rate` **overwrites** the same column with `score_source = 'human'` |
| Slots | fixed lineup from `-a` specs, cycled to `-n` slots |

Two gaps matter most: the human score replaces the reviewer's (so the two can't be
compared), and nothing records when a task became ready (so queue wait and critical path
can't be computed).

## Part 1: the five metrics

### 1. Task type and difficulty

The planner tags every task. Its JSON gains three fields:

```json
{"id": "t1", "title": "...", "prompt": "...", "depends_on": [], "agent": "claude",
 "type": "code", "difficulty": "medium", "files": ["src/orch/store.py"]}
```

- `type`, one of: `code` (new feature), `fix` (debug or bug fix), `refactor`, `test`,
  `docs`, `config` (build, CI, packaging), `research` (answer, no file changes). Unknown
  values are stored as `other`, so a bad tag never fails the plan.
- `difficulty`: `easy`, `medium` or `hard`. The prompt gives anchors: easy is one file and
  an obvious change, medium is a few files or needs some design, hard is cross-cutting or
  needs debugging.
- `files`: the files the task owns. The planner prompt already asks for this in prose;
  making it a field lets orch detect overlap between parallel tasks and, later, rework.

The planner does **not** estimate minutes or tokens. LLM guesses of those are poor, and orch
can predict them better from history once tasks are bucketed by type and difficulty (see
[Predictions](#predictions)). The planner's difficulty tag is the input to that prediction.

### 2. Objective checks

A check is a shell command whose exit code says pass or fail, such as `pytest -q`,
`npm run build` or `ruff check .`. Checks are configured per run:

```
orch run --check "pytest -q" --check "ruff check ." "add a --json flag to orch runs"
```

(or a `checks` list in a repo config file, see open questions).

Orch runs the checks itself, not the agent, so the result can't be talked around:

- **After each successful worker attempt**, with the attempt's own timeout. The results go
  in a new `checks` table linked to the attempt.
- **Once after all tasks finish**, before the reviewer, linked to the run. The reviewer
  sees the results in its prompt.

Each check row stores the command, kind (`test`, `build`, `lint`, `custom`, guessed from the
command and overridable), exit code, pass/fail, duration, and the last 2,000 characters of
output.

By default checks are only recorded. With `--require-checks`, a failed check after a worker
attempt counts as a failed attempt (status `check_failed`), and the task is retried with the
check output as the previous error, like any other failure.

#### Checks and the shared directory

All agents share one working directory today. A check that runs after task A can fail
because task B is half-way through an edit, which would blame A's model for B's work. Until
per-agent worktrees exist, orch handles this by:

- recording, on each check row, how many other worker attempts were running when it ran
  (`concurrent_attempts`), so analysis can filter to clean results (`= 0`);
- treating the run-level final check as the authoritative one;
- only letting `--require-checks` fail an attempt when `concurrent_attempts = 0`. A failure
  with other agents running is recorded but not acted on.

Worktrees would remove this caveat, which is a good reason to build them before or with
checks.

### 3. Retries and rework

**Retries** are already visible as several attempt rows per task. This spec adds, per
attempt:

- `attempt_no`: 1 for the first try at a task, 2 for the first retry, and so on.
- `retry_reason` on the attempt that *failed*: `failed`, `timeout`, `stalled`,
  `check_failed`, `cancelled`.

Per task, derived: `retries = attempts - 1`, and `retry_cost` / `retry_ms` = cost and time of
the attempts that were not accepted. A profile that often succeeds only on the second try is
more expensive than its per-attempt cost suggests, so efficiency metrics are computed per
task including failed attempts (see below).

**Rework** is when a task's accepted result turned out wrong and had to be redone later.
Orch can't detect that reliably on its own yet, so it is recorded three ways:

1. The reviewer's score line gains an optional flag: `SCORES: {"t1": 0.9, "t2": {"score":
   0.4, "rework": true}}`. Plain numbers keep working.
2. You can mark it: `orch rework ATTEMPT_ID [--note "..."]`.
3. Later, with worktrees and `files`, orch can flag a task whose files were changed again by
   a later task in the same run, or by a later run with a prompt that names it. That is
   phase 4 and not specified in detail here.

Stored as `rework` (0/1), `rework_source` and `rework_note` on the accepted attempt.

### 4. Human rating separate from the reviewer score

`attempts.score` / `score_source` split into separate columns:

| Column | Written by |
| --- | --- |
| `reviewer_score` | the reviewer, once per task, on the accepted attempt |
| `reviewer_attempt_id` | the reviewer call that produced it, so its profile is known |
| `human_score` | `orch rate ATTEMPT_ID SCORE [--note ...]` |
| `human_note`, `human_rated_at` | the same command |

`orch rate` no longer touches the reviewer's score. When a single number is needed, the
**quality** of an attempt is `COALESCE(human_score, reviewer_score)`.

Two things this enables:

- **Reviewer calibration.** Over attempts that have both, the mean and spread of
  `reviewer_score - human_score`, grouped by the reviewer's profile, show whether a reviewer
  model is too generous or too harsh, and which reviewer model agrees with you best.
- **Training data.** A later learned model can be trained on human scores and use reviewer
  scores as a feature.

Migration: existing rows with `score_source = 'reviewer'` move to `reviewer_score`; rows with
`score_source = 'human'` move to `human_score`, and their original reviewer score is lost
(it was overwritten). The old `score` and `score_source` columns stay for one release and
are no longer written.

### 5. Efficiency: score per dollar and per minute

Derived, not stored, and computed **per task** so retries count against the profile:

```
task_cost   = SUM(cost_usd)  over every worker attempt on the task
task_ms     = SUM(wall_ms)   over every worker attempt on the task
task_score  = quality of the accepted attempt, or 0 if the task failed
score_per_usd = task_score / task_cost
score_per_min = task_score / (task_ms / 60000)
```

Codex doesn't report cost, so `cost_usd` is NULL for it today. To compare across CLIs, orch
estimates cost from tokens with a price table (a small `prices.toml` shipped with orch and
overridable by the user, per model: input, output, cache read, cache write per million
tokens). A new `cost_source` column says `reported` or `estimated`. Claude's reported cost
stays as reported.

When a profile fails a task on every try, it gets a score of 0 for that task, so its
efficiency is 0 rather than missing. Reports also show `n` next to every average; a bucket
with fewer than 5 tasks is shown greyed and not used for scheduling decisions.

## Part 2: run modes

`orch run --mode low|medium|high` (default `medium`), stored as `runs.mode`. A mode is a
named budget. It does not change *what* is asked, only how orch spends on it.

| | `low` | `medium` | `high` |
| --- | --- | --- | --- |
| Aim | lowest cost, time matters least | balance | shortest time and best quality, cost matters least |
| Quality target per task (predicted) | 0.70 | 0.80 | 0.90 |
| Weight on time vs cost (λ, see below) | 0.2 | 1 | 5 |
| Critical-path tasks get | cheapest profile that meets the target | fastest profile that meets the target | fastest profile with the highest predicted quality |
| Slack tasks get | cheapest that meets the target | cheapest that meets the target | cheapest that meets the target |
| Max attempts per task | 2 | 3 | 3 |
| Reviewer | on, cheapest profile | on | on, strongest profile |
| Checks after each attempt | final only | yes | yes, `--require-checks` |
| Optional budget cap (`--max-cost`) | yes | yes | yes |

The numbers are starting values. They live in one table in code so they can be tuned from
the per-mode report.

Explicit flags still win: `-a`, `--max-attempts`, `--no-review` and the rest override the
mode's defaults, and the run stores the resolved values in `config_json`.

The slot lineup stays as given by `-a`/`-n`: the mode decides which slot gets which task, it
does not create new profiles. (Whether orch should instead pick freely from a pool of
profiles is an open question.)

## Part 3: scheduling

### Who decides what

- The **LLM planner** decides *what* the tasks are: split, dependencies, type, difficulty,
  files. It stays the only LLM step in planning.
- The **scheduler** in orch's Python code decides *who runs what, and when*, from the
  history and the mode. Doing this in code rather than in the LLM prompt makes it free,
  instant, testable, and easy to change when the data says the rule is wrong. The planner's
  `agent` field stays as a hint and becomes a small bonus in the score below, not a rule.

### Predictions

For every pair of (task, slot profile), orch predicts:

- `pred_ms`: wall time for one attempt
- `pred_tokens`, `pred_cost`
- `pred_success`: chance an attempt is accepted
- `pred_quality`: expected quality of an accepted attempt

From history, bucketed by (backend, resolved model, effort, task type, difficulty), using
worker attempts only. Medians for time and tokens (they have long tails), means for
success and quality.

Cold start and thin data, in order:

1. If the exact bucket has at least 5 tasks, use it.
2. Otherwise blend it with the same profile's numbers across all types at that difficulty,
   weighted by count (shrinkage), so a single lucky run doesn't dominate.
3. With no history for the profile, use priors: per-difficulty default times (easy 2 min,
   medium 6 min, hard 15 min), scaled by a per-effort factor, and a quality prior of 0.75.

Expected cost and time **including retries** are `pred_cost / pred_success` and
`pred_ms / pred_success`; those are what the scheduler compares.

Each attempt stores the prediction that was made for it when it was dispatched
(`pred_ms`, `pred_tokens`, `pred_cost`, `pred_quality`), so predicted vs actual is a simple
query, and the prediction rule can change over time without losing the record of what it
said.

### Algorithm

A list scheduler with critical-path priorities (the HEFT family), run inside the existing
event loop every time a slot frees up or a task becomes ready:

1. **Rank tasks.** For each unfinished task, `rank = its own best predicted duration + the
   largest rank among the tasks that depend on it`. A high rank means the task is on or near
   the critical path. Ranks are recomputed at every decision with the actual durations of
   finished tasks, so a task that runs long raises the priority of what follows it.
2. **Find slack.** The predicted critical path is the maximum rank among ready tasks plus
   elapsed time. A task's slack is how much later it could finish without making the run
   longer.
3. **Order the ready queue** by rank, highest first.
4. **For each ready task, pick a slot** from the idle slots it hasn't failed on (the current
   retry rule stays). Among slots whose `pred_quality` meets the mode's target, choose the
   lowest

   ```
   cost_term + λ × time_term
   ```

   where `cost_term` is the expected cost with retries, and `time_term` is how much the
   choice would extend the predicted critical path (zero when the task has enough slack).
   This is what puts fast models on the critical path and cheap models on slack tasks,
   with λ set by the mode. If no slot meets the target, choose the one with the highest
   `pred_quality`.
5. **Hold back when it pays.** If the best slot for a critical-path task is busy and
   predicted to free up sooner than the time the task would lose on the best idle slot, wait
   for it instead of starting on a slow one. In `low` mode this rule is off (it never waits
   to save time).
6. **Budget.** With `--max-cost`, a task whose cheapest acceptable choice would push the
   predicted total over the cap gets the cheapest slot regardless of the target, and the run
   logs that the budget forced a downgrade.

Tasks with overlapping `files` are never run at the same time, which turns today's prompt
rule into something orch enforces.

### Logging the decision

Each dispatch stores why it happened, on the attempt: `rank_ms`, `slack_ms`, the chosen
slot's score and the runner-up's (`sched_json`, a small JSON blob). That makes it possible
to replay a run later under a different rule and ask "what would have happened".

## Part 4: scheduling metrics

### Per task and attempt

| Metric | Definition | Stored as |
| --- | --- | --- |
| Predicted vs actual time | `wall_ms / pred_ms` per attempt; reported as the median of `abs(log(actual / predicted))`, per profile and per type | `attempts.pred_ms`, existing `wall_ms` |
| Predicted vs actual tokens | same with tokens | `attempts.pred_tokens` |
| Queue wait | `started_at - ready_at` for each attempt, where `ready_at` is when the task's dependencies were all done (first attempt) or when the previous attempt failed (retries) | `attempts.ready_at` |
| Dependency depth | number of tasks on the longest dependency chain ending at this task, roots are 1 | `tasks.depth`, computed at plan time |
| Rank and slack | as computed by the scheduler at dispatch | `attempts.rank_ms`, `attempts.slack_ms` |
| On critical path | whether the task ended up on the actual critical chain | `tasks.on_critical_path`, set at run end |

### Per run

Computed when the run finishes and stored in a new `run_metrics` table (one row per run),
so comparisons across hundreds of runs stay fast.

| Metric | Definition |
| --- | --- |
| `wall_ms` | `finished_at - created_at` |
| `plan_ms`, `review_ms`, `check_ms` | time in planning, the reviewer and checks |
| `makespan_ms` | from the first task becoming ready to the last task finishing (the execution phase) |
| `critical_path_ms` | the longest dependency chain, using each task's actual busy time (the sum of its attempts' `wall_ms`, so retries count) |
| `pred_critical_path_ms` | the same chain length as predicted at plan time |
| `schedule_overhead_ms` | `makespan_ms - critical_path_ms`: time lost to waiting for slots, poor ordering or holding back. With unlimited slots and perfect ordering this is 0 |
| `retry_ms` | busy time spent on attempts that were not accepted |
| `critical_chain` | the task keys on the actual critical chain, found by walking back from the last task to finish through the dependency that finished last |
| `bottleneck_task_id` | the task on the critical chain with the largest busy time, with its accepted attempt's profile |
| `utilization` | `sum of worker busy ms / (slots × makespan_ms)`, 0 to 1 |
| `parallelism` | `sum of worker busy ms / makespan_ms`, the average number of agents running at once |
| `max_parallelism` | `sum of task busy ms / critical_path_ms`, the most parallelism the plan allowed. When `parallelism` is far below this, the run was short of slots; when this itself is low, the plan was too sequential |
| `tasks`, `tasks_done`, `retries`, `reworks` | counts |
| `total_cost`, `total_tokens`, `cost_estimated` | totals, and whether any cost was estimated |
| `avg_quality` | mean quality over tasks, failed tasks counted as 0 |
| `final_check_passed` | result of the run-level checks, NULL if none |

`orch show RUN` gains a short "Schedule" section with these numbers and the critical chain,
and the dashboard shows the predicted critical path and each slot's queue.

### Per mode

`orch stats --by mode` groups `run_metrics` by `runs.mode`: number of runs, median wall time,
median makespan, median cost, mean quality, check pass rate, and mean utilization.

The check that matters: moving from `low` to `medium` to `high` should clearly buy a shorter
time or a better quality for the extra cost. If it doesn't, the mode table is retuned.

Different prompts make runs hard to compare. Two things help: comparing modes within the
same task type and difficulty mix, and (later) an `orch bench` command that replays a fixed
set of prompts in each mode on a throwaway copy of a repo.

## Schema changes

All additive, applied by the existing `_migrate()` mechanism (which today only covers
`attempts` and gets extended to every table). New tables are created by `SCHEMA` as usual.

```sql
-- runs
ALTER TABLE runs ADD COLUMN mode TEXT;                 -- low | medium | high

-- tasks
ALTER TABLE tasks ADD COLUMN type TEXT;                -- code | fix | refactor | test | docs | config | research | other
ALTER TABLE tasks ADD COLUMN difficulty TEXT;          -- easy | medium | hard
ALTER TABLE tasks ADD COLUMN files TEXT DEFAULT '[]';  -- JSON list from the planner
ALTER TABLE tasks ADD COLUMN depth INTEGER;            -- longest dependency chain, roots = 1
ALTER TABLE tasks ADD COLUMN ready_at REAL;            -- when its dependencies were all done
ALTER TABLE tasks ADD COLUMN on_critical_path INTEGER; -- set at run end

-- attempts
ALTER TABLE attempts ADD COLUMN attempt_no INTEGER;          -- 1 = first try at the task
ALTER TABLE attempts ADD COLUMN retry_reason TEXT;           -- set on a failed attempt
ALTER TABLE attempts ADD COLUMN ready_at REAL;               -- for queue wait
ALTER TABLE attempts ADD COLUMN pred_ms INTEGER;
ALTER TABLE attempts ADD COLUMN pred_tokens INTEGER;
ALTER TABLE attempts ADD COLUMN pred_cost REAL;
ALTER TABLE attempts ADD COLUMN pred_quality REAL;
ALTER TABLE attempts ADD COLUMN rank_ms INTEGER;
ALTER TABLE attempts ADD COLUMN slack_ms INTEGER;
ALTER TABLE attempts ADD COLUMN sched_json TEXT;             -- why this slot was chosen
ALTER TABLE attempts ADD COLUMN cost_source TEXT;            -- reported | estimated
ALTER TABLE attempts ADD COLUMN reviewer_score REAL;
ALTER TABLE attempts ADD COLUMN reviewer_attempt_id INTEGER; -- the reviewer call
ALTER TABLE attempts ADD COLUMN human_score REAL;
ALTER TABLE attempts ADD COLUMN human_note TEXT;
ALTER TABLE attempts ADD COLUMN human_rated_at REAL;
ALTER TABLE attempts ADD COLUMN rework INTEGER DEFAULT 0;
ALTER TABLE attempts ADD COLUMN rework_source TEXT;          -- reviewer | human | detected
ALTER TABLE attempts ADD COLUMN rework_note TEXT;

CREATE TABLE IF NOT EXISTS checks (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              INTEGER NOT NULL REFERENCES runs(id),
    attempt_id          INTEGER REFERENCES attempts(id),  -- NULL for the run-level check
    kind                TEXT NOT NULL,                     -- test | build | lint | custom
    command             TEXT NOT NULL,
    exit_code           INTEGER,
    passed              INTEGER NOT NULL,
    wall_ms             INTEGER,
    concurrent_attempts INTEGER NOT NULL DEFAULT 0,        -- other workers running at the time
    output_tail         TEXT,
    created_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checks_attempt ON checks(attempt_id);

CREATE TABLE IF NOT EXISTS run_metrics (
    run_id                INTEGER PRIMARY KEY REFERENCES runs(id),
    slots                 INTEGER,
    wall_ms               INTEGER,
    plan_ms               INTEGER,
    review_ms             INTEGER,
    check_ms              INTEGER,
    makespan_ms           INTEGER,
    critical_path_ms      INTEGER,
    pred_critical_path_ms INTEGER,
    schedule_overhead_ms  INTEGER,
    retry_ms              INTEGER,
    critical_chain        TEXT,      -- JSON list of task keys
    bottleneck_task_id    INTEGER REFERENCES tasks(id),
    utilization           REAL,
    parallelism           REAL,
    max_parallelism       REAL,
    tasks                 INTEGER,
    tasks_done            INTEGER,
    retries               INTEGER,
    reworks               INTEGER,
    total_cost            REAL,
    total_tokens          INTEGER,
    cost_estimated        INTEGER,
    avg_quality           REAL,
    final_check_passed    INTEGER
);

CREATE INDEX IF NOT EXISTS idx_tasks_type ON tasks(type, difficulty);
```

Plus one view that the scheduler and `orch stats` both read, so there is one definition of
"how good is this profile at this kind of task":

```sql
CREATE VIEW IF NOT EXISTS task_outcomes AS
SELECT t.id AS task_id, t.run_id, r.mode, t.type, t.difficulty, t.depth,
       acc.backend, COALESCE(acc.model_resolved, acc.model) AS model, acc.effort,
       t.status = 'done' AS done,
       COUNT(a.id) AS attempts,
       SUM(a.wall_ms) AS busy_ms,
       SUM(a.input_tokens + a.output_tokens + a.cache_read_tokens + a.cache_write_tokens) AS tokens,
       SUM(a.cost_usd) AS cost,
       COALESCE(acc.human_score, acc.reviewer_score, CASE WHEN t.status = 'done' THEN NULL ELSE 0 END) AS quality,
       acc.rework
FROM tasks t
JOIN runs r ON r.id = t.run_id
LEFT JOIN attempts a ON a.task_id = t.id AND a.role = 'worker'
LEFT JOIN attempts acc ON acc.id = (
    SELECT id FROM attempts WHERE task_id = t.id AND role = 'worker'
    ORDER BY (status = 'ok') DESC, id DESC LIMIT 1)
GROUP BY t.id;
```

The profile of a task is the accepted attempt's, or the last one tried if it failed. Tasks
that needed two different profiles are attributed to the one that finished them; the
attempt rows keep the full detail for anyone who wants per-attempt analysis instead.

## How the planner and scheduler use the data

At the start of a run:

1. The LLM planner returns tasks with type, difficulty and files.
2. Orch computes `depth`, and for every task and slot profile the predictions above, from
   `task_outcomes`.
3. It computes ranks and the predicted critical path and logs it (`run starts: predicted
   critical path 14 min through t1 → t3 → t5`).

During the run, at every dispatch, the scheduler picks the task and slot as in the
algorithm, and stores the prediction and the reason on the attempt.

At the end, orch fills `run_metrics` and `tasks.on_critical_path`. The next run's predictions
include this run's results.

In plain words, the rule the data enables is: *on the critical path, the fastest profile
that is good enough for this type and difficulty; off it, the cheapest one that is good
enough; and "good enough" and "how much time is worth" come from the mode.*

## Rollout

1. **Record** (no behaviour change). Planner tags, split scores and the migration,
   `attempt_no`/`retry_reason`/`ready_at`, `depth`, checks (record only), price table and
   `cost_source`, `run_metrics`, `orch stats --by type`, `orch show` schedule section,
   `orch rework`.
2. **Predict in shadow.** The scheduler computes its choice and predictions and stores
   them, but dispatch stays first fit. After a few dozen runs, the predicted vs actual error
   shows whether the predictions are good enough to act on.
3. **Schedule.** `--mode` and the new scheduler go live, `--require-checks`, `--max-cost`,
   file-overlap enforcement. `orch stats --by mode`.
4. **Later.** Worktrees and detected rework, `orch bench`, and optionally a learned model
   that replaces the bucket averages in the prediction step, trained from `task_outcomes`.

Each phase is one PR with tests using the fake CLIs.

## Open questions for Cri

1. **Task types.** Is the list `code`, `fix`, `refactor`, `test`, `docs`, `config`,
   `research` the right split for the work you give orch, or do you want different buckets?
2. **Where checks are configured.** A `--check` flag per run, a config file in the repo
   (for example `.orch.toml` with `checks = ["pytest -q"]`), or both? And should a failed
   check fail the attempt by default, or only with `--require-checks`?
3. **What the modes mean.** This spec treats the mode as one dial from cheap and slow to
   expensive, fast and best. Do you want time and quality as separate dials instead (for
   example "fast but cheap models")?
4. **Fixed lineup or free choice.** Should the mode only assign tasks to the slots you
   listed with `-a`, or should orch be allowed to pick any profile from a pool (for example
   "up to 10 agents from these 4 profiles") and decide the mix itself?
5. **Lost reviewer scores.** Rows you rated with `orch rate` lost their reviewer score. Is
   it fine to migrate them as human-only, or would you rather re-run the reviewer on those
   runs to recover a reviewer score?
6. **Worktrees first?** Checks after each attempt are noisy while agents share one
   directory. Do you want per-agent worktrees built before phase 1's checks, or accept the
   `concurrent_attempts` workaround for now?
7. **Benchmark set.** Do you have, or want, a fixed set of prompts and a test repo to
   compare modes and models fairly, rather than relying only on everyday runs?
