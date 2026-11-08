# Contract between orch and orch_trainer

orch records metrics, exports them, and reads a predictions file. Training happens in a
separate repository (`~/projects/orch_trainer`), which reads the export and writes the
predictions file. Neither side imports the other's code. This document is the whole
interface. A change to either format bumps its version number.

```
orch export --anonymized -o attempts.jsonl   →  orch_trainer  →  predictions.json
                                                                   ↓ committed to
                                                     src/orch/data/predictions.json
```

## Collection status (schema v3)

The local database now durably records all dispatch prediction fields, worker queue
waits (retries included), queue aggregates, original-size merge labels, attempt/task
execution spans and execution-phase boundaries. `orch rate --run RUN_ID SCORE`
records a whole-deliverable human rating independently of task scores. See
[db-schema.md](db-schema.md) for precise boundaries, NULLs and historical limitations.
Raw `pred_*` snapshots exclude the scheduler's speed correction; `pred_w` is the actual
weight returned by the predictor, not recomputed from `pred_n` after the run.

This does **not** change the export below: format 6 and its exact key set remain
compatible. Full prediction/size/queue and run-row export (proposed format 7), richer
`task_rows` training projections and grouped prediction reports remain deferred.
Execution spans and run ratings are available locally, not in format 6. Cancelled
attempts remain excluded from that legacy export even though their local rows retain
partial telemetry. No new predictions-file features or selection policy are introduced.

## 1. Export: `orch export --anonymized`

The export is JSON Lines with one object per finished attempt (planner, worker, reviewer and
grader), in attempt id order. It goes to stdout, or to a file with `-o FILE`. Running
attempts and cancelled attempts are skipped. Every row has exactly the keys below, in
this order. A value is `null` when orch did not record it, which is the case for older
runs and for planner and reviewer rows.

`export_format_version` is `6`.

- Version 2 added `explored`.
- Version 3 added `checks_source`, and fills `checks_run`/`checks_passed` from bench hidden checks.
- Version 4 added the `status` value `no_changes`.
- Version 5 added `excluded`.
- Version 6 added `permission_profile`.

| Key | Type | Meaning |
| --- | --- | --- |
| `export_format_version` | int | `6` |
| `orch_version` | string | orch version that ran the attempt (`orch.__version__`) |
| `cli_version` | string | version of the attempt's CLI from `<cli> --version`, e.g. `2.1.4` |
| `prompts_hash` | string | hash of orch's prompt files at run time (16 hex chars) |
| `run_id`, `task_id`, `attempt_id` | int | opaque local ids for grouping attempts of one task or run; not stable across machines |
| `role` | string | `planner` (also the solo tagger), `worker`, `reviewer`, or `grader` (an `orch bench` grading call, recorded with the run it graded; not part of the run's work) |
| `cli` | string | `claude` or `codex` |
| `model` | string | model requested with `--model`; `null` means the CLI default |
| `model_resolved` | string | model the CLI reported using |
| `effort` | string | reasoning effort; `null` means the CLI default |
| `task_type` | string | the planner's tag, e.g. `bugfix` or `code`; `null` when untagged |
| `difficulty` | string | `easy`, `medium` or `hard`; `null` when untagged |
| `topology` | string | `solo` or `fanout` (`auto` is resolved to one of them) |
| `mode` | string | `low`, `medium` or `high` |
| `permission_profile` | string | what `--permissions` gave the run's agents: `edit-sandbox` (both CLIs run commands sandboxed, writes only in the working directory, no network), `edit-asymmetric` (`edit` before format 6: Claude had no shell, Codex a sandboxed one), `commands` (commands with network); `null` for runs older than `--permissions`. Compare Claude and Codex only within one profile |
| `prompt_chars_bucket` | string | task prompt length: `<500`, `500-1999`, `2000-7999`, `8000+` |
| `planned_files_bucket` | string | files the planner listed for the task: `0`, `1`, `2-3`, `4-7`, `8-15`, `16+` |
| `depends_on_bucket` | string | the task's dependencies, same buckets |
| `files_changed_bucket` | string | files the attempt changed (worktree mode), same buckets |
| `status` | string | `ok`, `failed`, `timeout`, `stalled`, `check_failed`, or `no_changes` (reported ok in `edit` mode but changed no files; not for `research` tasks) |
| `attempt_no` | int | 1 for the first try at a task, 2 for its first retry, and so on |
| `retries` | int | retries the task needed in total (task attempts − 1) |
| `retry_reason` | string | why this attempt led to a retry: its status, or `merge_conflict` |
| `accepted` | bool | the attempt is the one whose result the task kept |
| `duration_ms` | int | wall time of the attempt |
| `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens` | int | as the CLI reported them. Codex counts cache reads and writes inside `input_tokens`; Claude does not, so a token total adds the cache fields for Claude only |
| `cost_usd` | number | USD, either reported by the CLI or estimated by orch |
| `cost_source` | string | `reported`, `estimated`, or `null` when unknown |
| `checks_run` | int | checks behind `checks_passed`, 0 when there are none |
| `checks_passed` | bool | all of those checks passed; `null` when there are none |
| `checks_source` | string | `orch`: the attempt's own `--check` commands. `bench_hidden`: an accepted worker attempt in an `orch bench` run, labelled with the bench's hidden checks on the run's final result. In a fanout run every accepted attempt carries the same run-level label. `null`: no checks |
| `reviewer_score` | number | 0–1 score from the reviewer agent |
| `human_score` | number | 0–1 score from `orch rate` |
| `rework` | bool | the result was later marked for rework |
| `explored` | bool | the scheduler picked this slot by its exploration rule (a profile with no history for this kind of task, tried on a task with slack) rather than by score, and the attempt ran on that slot. In shadow mode, where first fit dispatches, an exploring choice that wasn't the slot used is `false`. `null` when the attempt has no scheduler record (planner, reviewer, runs from before #11) |
| `excluded` | bool | the user ran `orch exclude` on this attempt: it says nothing about its profile, for example because an orch bug made it fail. Skip these rows when training; orch's own local history does. The reason is free text and is not exported |

### Where each predictions field comes from

Every field the predictions file can carry is computed from these columns. A test
(`test_every_predicted_field_has_export_inputs`) fails if the schema gains a field that
has no entry here.

| Predictions field | Export columns |
| --- | --- |
| `key` | `cli`, `model`, `effort`, `task_type`, `difficulty` |
| `n` | distinct `task_id` among worker rows |
| `k` | chosen by the trainer (how much a bucket should count against local history) |
| `duration_s` | `duration_ms` |
| `tokens_in`, `tokens_out` | `input_tokens`, `output_tokens` |
| `tokens_cache_read`, `tokens_cache_write` | `cache_read_tokens`, `cache_write_tokens` |
| `pass_rate` | `accepted` over worker rows |
| `rework_rate` | `rework` over accepted rows |
| `quality` | `COALESCE(human_score, reviewer_score)` over accepted rows |
| `quality_sd` | the same scores: how uncertain the bucket's `quality` is (see below) |

**Never exported:** goals, task titles and prompts, plans, agent output, `RESULT`
blocks, diffs, file paths and file names, working directories, repository and branch
names, error messages, check output, reviewer text, and the notes from `orch rate` and
`orch rework`. The export query does not select these columns. Prompts and file lists
appear only as the size buckets above. `tests/test_predictions.py::test_export_has_no_free_text`
plants a marker string in each of these places and fails if it shows up in the export.

## 2. Predictions file: `src/orch/data/predictions.json`

The file is validated against [`predictions.schema.json`](predictions.schema.json) on
load. Its `format_version` is `1`.

```json
{
  "format_version": 1,
  "generated_at": "2026-11-01T00:00:00Z",
  "trainer_commit": "<orch_trainer git commit>",
  "min_orch_version": "0.1.0",
  "k": 10,
  "features": ["cli", "model", "effort", "task_type", "difficulty"],
  "buckets": [
    {"key": {"cli": "claude", "model": "opus", "effort": "low",
             "task_type": "bugfix", "difficulty": "medium"},
     "n": 42,
     "duration_s": {"p50": 310, "p90": 900},
     "tokens_in": {"p50": 21000}, "tokens_out": {"p50": 3400},
     "tokens_cache_read": {"p50": 180000}, "tokens_cache_write": {"p50": 15000},
     "pass_rate": 0.88, "rework_rate": 0.05, "quality": 0.82}
  ],
  "fallbacks": {
    "buckets": [{"key": {"cli": "claude", "effort": "low"}, "n": 300, "...": "..."}],
    "default": {"n": 2000, "duration_s": {"p50": 360}, "pass_rate": 0.85}
  }
}
```

### Keys and lookup

- A `key` contains some of the five features. Their values mean the same as the export
  columns `cli`, `model` (the requested model, not the resolved one), `effort`,
  `task_type` and `difficulty`.
- A feature that is absent from a key, or set to `"*"`, matches anything. `null` matches
  only a missing value: the CLI default model or effort, or an untagged task.
- orch looks at `buckets` and `fallbacks.buckets` together. Among the buckets whose key
  matches, it takes the one with the most features that are not wildcards. Ties go to
  the larger `n`, then to the earlier bucket in the file. When nothing matches, it uses
  `fallbacks.default`.
- Coarser buckets (for example `cli` + `effort`, or `difficulty` alone) go in
  `fallbacks.buckets`. They let a new model name or an untagged task get a sensible
  prior.

### Stats

| Field | Required | Meaning | Used by orch as |
| --- | --- | --- | --- |
| `n` | yes | tasks behind the bucket | shown and used for tie-breaks only |
| `k` | no | this bucket's history weight, overriding the top-level `k` | see below |
| `duration_s.p50` | yes | median attempt wall time, seconds | predicted time |
| `duration_s.p90` | no | 90th percentile | not used yet |
| `tokens_in`, `tokens_out` `.p50` | no | median `input_tokens` / `output_tokens` | predicted tokens; with the cache fields, the input to orch's price table |
| `tokens_cache_read`, `tokens_cache_write` `.p50` | no | median cache tokens | added to the token count and priced |
| `pass_rate` | yes | share of worker attempts that were accepted | chance an attempt is accepted |
| `quality` | no | mean `COALESCE(human_score, reviewer_score)` of accepted attempts | predicted quality (0.75 if absent) |
| `quality_sd` | no | uncertainty (standard deviation) of `quality` for a profile with no local history | the quality target test, below (0 if absent) |
| `rework_rate` | no | share of accepted attempts later marked for rework | not used yet |

orch ignores fields it doesn't know inside a bucket, so the trainer can add fields
without bumping the version. Top-level fields and key features are fixed.

**Dollars are never read from the file.** orch prices the predicted tokens with its own
price table (`src/orch/prices.toml` plus `~/.orch/prices.toml`). Claude models are not
in that table, because Claude reports its own cost, so a bundled prior for Claude has no
cost and only local history supplies one.

### Versions and failure handling

orch logs one warning and falls back to its hardcoded priors when:

- the file is missing or is not valid JSON;
- `format_version` is not `1`;
- the file fails the schema;
- `min_orch_version` is newer than the running orch, compared as dotted integers.

### How orch combines it with local history

For a profile and task, orch takes the user's own worker attempts with the same
(cli, model, effort, task_type, difficulty), and `n` is the number of tasks among them.
Each predicted quantity is

    w × local + (1 − w) × prior,    w = n / (n + k)

`k` is the matched bucket's own `k`, or else the file's top-level `k` (required, ≥ 0).
It says how many local tasks count as much as the prior. `k = 0` means any local history
replaces the prior. The hardcoded priors always use `k = 0`. `--prior-k` overrides `k`
for debugging only.

The local estimate works as it did before bundled predictions existed. It is the exact
bucket once that has 5 tasks. A thinner one is blended with the profile's numbers at the
same difficulty, weighted by task count, and `n` counts the tasks at that difficulty.
If one side lacks a quantity, for example the prior has no tokens, the other side's
value is used. Each prediction is
stored with `attempts.pred_source`:

| `pred_source` | Meaning |
| --- | --- |
| `bundled` | no local history; the predictions file's bucket |
| `hardcoded` | no local history and no usable file (missing, invalid, or `--predictions off`) |
| `blended` | local history blended with the prior (see `runs.predictions` for which prior) |
| `local` | local history only (`k = 0`, as in the shipped file) |

`runs.predictions` records the prior each run used: `{"source": "bundled", "path",
"generated_at", "trainer_commit", "k"}` or `{"source": "hardcoded"}`.

### The quality target

A scheduler candidate meets a run mode's quality target when
`quality + 1 × se ≥ target`. `se` is the predicted quality's standard error, blended like
the means:

- With no local history, it is the prior's `quality_sd`.
- With local scores, it is their standard deviation over √(number of scores). With a
  single score, the prior's `quality_sd` stands in for the standard deviation.

So a trained bucket's `quality_sd` should say how far the true quality of a profile
the user has never run could plausibly be from `quality`. Set it to 0 and the target
compares against `quality` alone.

### The file shipped today

The shipped file's `trainer_commit` is "none: hand-set priors". It has no `buckets`,
only fallbacks keyed by `difficulty` and `effort`, and its `k` is 0, so any local
history replaces it. Durations are 2, 6 or 15 minutes by difficulty, times an effort
factor. Every bucket has `quality_sd` 0.2.

| Effort | Time factor | `pass_rate` | `quality` | Expected time with retries (factor / pass rate) |
| --- | --- | --- | --- | --- |
| minimal | 0.6 | 0.50 | 0.70 | 1.20 |
| low | 0.8 | 0.65 | 0.75 | 1.23 |
| medium, or CLI default | 1.0 | 0.90 | 0.80 | 1.11 |
| high | 1.25 | 0.95 | 0.85 | 1.32 |
| xhigh | 1.5 | 0.97 | 0.87 | 1.55 |
| max | 1.8 | 0.98 | 0.88 | 1.84 |

These numbers are judgment, not measurements. They are chosen so that:

- with no history, every profile meets every mode's target;
- the critical path goes to the profile fastest to an accepted result;
- lower effort, cheaper per the `--max-cost` fallback costs, goes to slack.

A trained file replaces them. The hardcoded priors in code, used without a usable file,
are unchanged from #11: quality 0.75 with no uncertainty, success 0.85, and the old
effort factors.
