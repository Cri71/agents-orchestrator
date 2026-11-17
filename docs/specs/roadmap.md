# Spec: evals, topology, context isolation, metrics and scheduling

Status: implementation roadmap, updated 2026-11-08. The original design and rollout
below are retained as historical context; the status table and schema contract describe
current behaviour.

| Status | Scope |
| --- | --- |
| Implemented | Solo/fanout/auto, per-attempt worktrees and integration merges, checks/retries, budget gate, shadow/live scheduler, modes, bundled priors, schema versioning, size/diff collection, full raw dispatch snapshots, queue waits/aggregates, whole-run ratings, separate v3 execution timing |
| Implemented, awaiting broader real-world validation | Topology heuristics, scheduling predictions, effort priors, size estimates and integration under a large assignment; earlier easy xs/s real runs are smoke tests only |
| Still planned | Format-7 prediction/run exports, richer training views and grouped prediction reporting; learned predictors, new scheduling policies and additional dashboards are deferred |
| Known limitations | One integration run cannot establish general superiority; agent-created commits retain bytecode; shared-directory diff sizes are NULL; absent runtimes remain unverified; abrupt process death can leave incomplete telemetry; legacy metrics cannot recover missing execution boundaries |

Next: freeze assignment inputs and acceptance criteria using the
[evaluation protocol](../assignment-evaluation.md), run only after separate user
authorization, review the whole deliverable, and validate collected data before drawing
performance conclusions. Do not expand scheduling policy or dashboards first.

This spec merges two earlier drafts:

- `metrics-and-scheduling.md` (d229b0d): metrics for model selection, run modes and
  scheduling.
- `context-evals-skills.md` (1c587a4, 48b08f4): single-loop baseline, context isolation,
  evals first, thin prompts and skills.

Where the two disagreed, the newer one (`context-evals-skills.md`) wins. Every such case is
listed in [Merge notes](#merge-notes).

## Goal

orch already logs one row per CLI call in `attempts` (profile, time, tokens, cost, turns,
status, a 0 to 1 score). That is enough to say "model X was cheaper than model Y", but not
enough to say "model X is the right choice for *this* task in *this* run", or whether
splitting the goal across several agents helped at all. This spec adds:

1. **A yardstick first.** `orch bench`: a fixed set of cases graded on a rubric, so every
   later change can be compared against a baseline.
2. **A solo baseline.** A topology where one agent does the whole goal, next to today's
   fan-out, and a rule for when to split.
3. **Context isolation.** Per-task git worktrees, handoff by pointers instead of pasted
   text, and a reviewer that checks the diff itself.
4. **Thin prompts and on-demand skills.** Each rule lives in one layer (code, protocol
   prompt, repo instructions or skill).
5. **The data that makes a score comparable.** What kind of task it was, whether objective
   checks passed, how much retrying it took, and who gave the score.
6. **Run modes** (`low`, `medium`, `high`) that set how much the run trades cost against time
   and quality.
7. **A scheduler** that uses the history to put the right profile on the right task, so the
   critical path is short and cheap models take the tasks that have slack.
8. **Metrics that show whether the scheduling worked.** Predicted vs actual, queue wait,
   critical path, bottleneck, utilization and parallelism, and a per-mode comparison.

Non-goal for now: training a model on the logs (the schema keeps that possible).

## Historical baseline (main at `1f03f8e`)

| Piece | Today |
| --- | --- |
| `runs` | prompt, status, workdir, `config_json`, final output, `created_at`, `finished_at` |
| `tasks` | key, title, prompt, `depends_on` (JSON), `preferred` backend, status, attempt count, output, `started_at` (first attempt), `finished_at` |
| `attempts` | role, slot, backend, model, `model_resolved`, effort, label, status, timing, tokens, `cost_usd` (Claude only), `num_turns`, `permission_denials`, `score`, `score_source` |
| Planner | one LLM call returning `{id, title, prompt, depends_on, agent}` per task |
| Scheduling | first fit: any ready task goes to the first idle slot, preferring its `agent` backend and avoiding slots it already failed on |
| Handoff | a dependent task gets each dependency's final text, cut to 4,000 characters |
| Scores | the reviewer writes one score per task on the accepted attempt; `orch rate` **overwrites** the same column with `score_source = 'human'` |
| Accepted attempt | tracked in memory (`TaskState.ok_attempt_id`) but not stored |
| Slots | fixed lineup from `-a` specs, cycled to `-n` slots |

Three gaps matter most:

- orch always splits the goal across agents and has no data on whether that helps.
- The human score replaces the reviewer's, so the two can't be compared.
- Nothing records when a task became ready, so queue wait and critical path can't be
  computed.

## Background: what carries over from the article

This spec applies Anthropic's article [Building agents: when to fold subagents into your main
agent loop](https://claude.com/resources/articles/building-agents-when-to-fold-subagents-into-your-main-agent-loop)
to orch. The article's claims, as they apply here:

1. A single agent loop with skills and tools loaded on demand often beats an orchestrator with
   subagents on quality, cost and latency (one customer saw about 2x faster runs). The
   evidence is a handful of enterprise deployments, not a controlled study of coding work.
2. Subagents pay off when the work splits **by context**: pieces that need little from each
   other, run in parallel with fresh context windows, and return a compact result. Splitting
   **by step** (one agent's output feeds the next) loses detail at every handoff.
3. Evals come first: about 10 golden end-to-end cases, graded on a rubric, each run more
   than once, and compared by which cases flipped, not only by the average.
4. The "Frankenprompt" (everyone adds a sentence, rules conflict) is avoided by a small owned
   prompt, procedures moved into skills, and hard rules moved into tools and code.
5. Skills hold procedure and judgment and are loaded only when relevant. Code should not
   retrieve context and paste it into prompts.

What is different about orch: every worker is already a full single-loop agent (`claude -p`,
`codex exec`) with its own tools, skills and subagents. So the question for orch is not
"subagents or not" but **when is running several of those loops in parallel better than one
loop doing the whole goal**.

## Part 1: evals first (`orch bench`)

The benchmark comes first, before any of the scheduler work, because every later change
(topology rule, prompts, skills, scheduler) needs a fixed yardstick, and everyday runs have
different prompts and can't be compared.

### Cases

A suite is a directory, `bench/<suite>/`, with one TOML file per case:

```toml
id = "orch-json-flag"
type = "code"            # same buckets as the planner tags
difficulty = "medium"
repo = "../agents-orchestrator"   # local path or git URL
commit = "af85ca7"                # every run starts from this exact commit
prompt = "Add a --json flag to `orch runs` that prints one JSON object per run."

# hidden from the agents; run by the grader in the result tree
checks = ["pytest -q", "pytest -q bench/hidden/test_runs_json.py"]
hidden_files = ["bench/hidden/test_runs_json.py"]   # copied in only for grading

rubric = [
  "`orch runs --json` prints valid JSON lines with id, status, cost and created_at",
  "The plain `orch runs` output is unchanged",
  "The flag is documented in --help and the README",
]

# rules the result must not break: `paths_modified` rules are checked in code,
# `text` rules by the grader
must_not = [
  { paths_modified = "tests/**", allow_added = true },   # new test files are fine
  { text = "No change to the SQLite schema" },
]

expect_skills = []   # optional: skills a good run should load (see Part 6)
```

Paths in `hidden_files` are relative to the suite directory; they are copied to the same
relative path in the result tree before grading and never exist while the agents run.

Starting set: **10 cases** taken from Cri's own past runs in `~/.orch/orch.db` (real prompts,
with a known good result to write the rubric from), mixing types and difficulties. Grow the
set when a production run goes wrong in a way the bench didn't catch.

### Running and grading

```
orch bench SUITE --config solo:claude:opus --config fanout:"claude:sonnet*4" --repeat 3
```

- Each (case, config, repeat) runs in a throwaway clone at the case's commit. The run is a
  normal orch run stored in the usual tables, tagged with `bench_id`.
- Grading, in order: hidden checks (objective pass/fail), `must_not` rules that code can
  check (paths changed, diff size), then one grader call that marks every rubric line and
  every prose `must_not` rule pass or fail, with a one-line reason. The grader is a fixed
  profile and does not see which config produced the result.
- Case score = hidden checks pass × fraction of rubric lines passed; any broken `must_not`
  rule makes it 0.
- A case **passes** when all hidden checks pass, no `must_not` rule is broken, and at least
  0.8 of the rubric lines pass. `pass rate` and `pass^k` use this definition. The threshold
  lives next to the mode table in code.
- Hidden checks use the same small check runner as Part 3 (run a command with a timeout,
  record exit code, duration and output tail). It is built in phase 0 for the bench and
  reused by per-attempt checks in phase 1.
- The grader prompt is `src/orch/prompts/grader.md` from the start (the first prompt to
  follow Part 5's rules).

### Report

`orch bench report SUITE` shows per config: mean score, pass rate, **pass^k** (passed on all
k repeats, which exposes flaky behaviour), median wall time and cost, and a **flip table**:
cases whose result differs between two configs, with each side's score per repeat. The
article's warning applies: a regression that shows up in one of two repeats is still a
regression, so the default is 3 repeats.

Results go in a `bench_results` table (case, config, repeat, run_id, results per check, per
rubric line and per rule, wall time, cost), so the report is a query.

Every bench is a row in a `benches` table that records what was measured: the suite, the orch
commit, a hash of the prompt files, the grader profile and the configs. Every run also
stores `runs.orch_commit`. Without these, a flip table from a few weeks ago can't be read,
because nobody knows which version of orch produced which side.

The bench also replaces the plan to compare run modes only from everyday runs: modes are
compared by running the same suite in each mode (see [Per mode](#per-mode)).

### The rule that uses it

Every change to orch's prompts, the topology rule, the scheduler or a shipped skill is
benched against the current baseline before it is merged, and kept only if it is not worse
on score or pass^k and no case flips from pass to fail without a reason. One change per
comparison.

Cost note: 10 cases × 2 configs × 3 repeats is 60 runs. A `--cases` filter and a
`--repeat 1` smoke mode keep day-to-day checks cheap; the full set runs before merging.

## Part 2: topology, with a solo baseline

### Two topologies

| | `solo` | `fanout` (today's behaviour) |
| --- | --- | --- |
| Planner | a cheap tag-only call (type and difficulty, no split); the agent plans inside its own loop | LLM planner splits into tasks |
| Workers | one, gets the whole goal | up to 10 in parallel |
| Checks | after the attempt (phase 1 on) | after each attempt and once at the end |
| Reviewer | yes, as a verifier (see below) | same |
| Retries | yes, with the previous error; in a fresh workspace from phase 2 (see below) | same, per task |

`orch run --topology solo|fanout|auto`, stored as `runs.topology` and
`runs.topology_reason`. The default is `fanout` (today's behaviour) until the bench has
results, then whichever the bench supports (see open question 3).

A solo run is one task (with one attempt row per try), so all the metrics tables,
`task_outcomes` and `run_metrics` work unchanged and solo vs fanout is a plain
`GROUP BY runs.topology`. The tag-only call exists so solo tasks have a type and difficulty
like fanout tasks; without it, everyday solo runs would fall out of every per-type bucket.

**Which profile a solo run uses.** With `-a`, the first profile listed. Without it, the mode
picks (Part 7): `low` the cheapest profile meeting the quality target, `medium` the one with
the best predicted score per dollar, `high` the one with the highest predicted quality.
`-n` greater than 1 with `--topology solo` prints a warning and the extra slots are unused.

**Before worktrees (phases 0 and 1).** Solo runs in the shared directory, which is accurate
for one agent:

- the reviewer gets `git diff <base_commit>` and any check results in its prompt instead of
  a read-only worktree;
- a retry continues on the current tree, as today. orch never resets the user's directory.
  Bench runs use throwaway clones, so the bench resets between retries.

Run modes (Part 7) apply to every run: reviewer tier, max attempts and the check policy
apply to solo too. Only the scheduler (Part 8), λ, the critical-path and slack rows of the
mode table, and the scheduling metrics (Part 9) are `fanout`-only.

### `auto`: when to split

The planner runs first and orch decides in code, after the plan, so the rule is cheap,
testable and logged:

1. **Merge coupled tasks.** Two tasks are merged only when one depends on the other **and**
   they share a file that is not on the ignore list. Merging repeats until nothing changes,
   with two limits so one popular file can't pull the whole plan into one task:
   - **Ignore list:** files many tasks touch for unrelated reasons never cause a merge:
     `README*`, `CHANGELOG*`, `pyproject.toml`, `package.json`, lockfiles and `__init__.py`.
     The list lives in code and a repo config can extend it.
   - **Size cap:** a merged task holds at most 3 original tasks. A merge that would exceed
     it is skipped and the pair stays a dependency.

   The merged task's prompt is the concatenation of the originals in dependency order. Its
   `type` is the type of the largest original (most files), its `difficulty` the highest of
   the originals, its `files` the union, and its `interface` the originals' interfaces
   concatenated. `tasks.merged_from` lists the original ids.
2. **Order, don't merge, independent tasks that share a file.** When two tasks share a
   non-ignored file and neither depends on the other, orch adds an ordering edge (the
   smaller task first) instead of merging. They stay separate tasks, they just don't run at
   the same time.
3. **Collapse to solo** when, after steps 1 and 2, any of these hold:
   - one task is left;
   - the plan's width (the most tasks that could run at the same time) is 1;
   - `max_parallelism` (see [Per run](#per-run)) is below **1.5**, so splitting saves little
     time but still pays for N context windows and N repo explorations. It is a ratio
     (total task time over critical path time), so the absolute scale of the durations
     cancels out, and the cold-start priors (per-difficulty default times, see
     [Predictions](#predictions)) are enough. Once phase 4's predictions exist, they replace
     the priors;
   - every task is tagged `research`.
4. Otherwise run `fanout` with the resulting plan.

`topology_reason` records which rule fired, e.g. `"collapsed: width 1 after merging t2 into
t1"`. The thresholds live in one table in code and are tuned from bench results.

### Planner output and prompt

The planner decides *what* the tasks are. Its JSON per task:

```json
{"id": "t1", "title": "...", "prompt": "...", "depends_on": [], "agent": "claude",
 "type": "code", "difficulty": "medium", "files": ["src/orch/store.py"],
 "interface": "adds `--json` to `orch runs`"}
```

- `type`, one of: `code` (new feature), `fix` (debug or bug fix), `refactor`, `test`,
  `docs`, `config` (build, CI, packaging), `research` (answer, no file changes). Unknown
  values are stored as `other`, so a bad tag never fails the plan.
- `difficulty`: `easy`, `medium` or `hard`. The prompt gives anchors: easy is one file and
  an obvious change, medium is a few files or needs some design, hard is cross-cutting or
  needs debugging.
- `files`: the files the task owns. The planner prompt already asks for this in prose;
  making it a field lets orch merge coupled tasks, detect overlap between parallel tasks
  and, later, rework.
- `interface`: if other tasks rely on this one, the functions, CLI flags, schema or API it
  adds or changes, in one or two lines.

The planner is told to split by context and to prefer fewer tasks:

- Split only into pieces that can be done by reading their own files plus a stated
  interface. If a piece needs to see another piece's work to be done well, keep them in one
  task.
- Returning a single task is a good answer when the work is coupled.

The planner does **not** estimate minutes or tokens. LLM guesses of those are poor, and orch
can predict them better from history once tasks are bucketed by type and difficulty (see
[Predictions](#predictions)). The planner's difficulty tag is the input to that prediction.

## Part 3: the five metrics

### 1. Task type and difficulty

From the planner tags above, stored as `tasks.type`, `tasks.difficulty` and `tasks.files`.

### 2. Objective checks

A check is a shell command whose exit code says pass or fail, such as `pytest -q`,
`npm run build` or `ruff check .`. Checks are configured per run:

```
orch run --check "pytest -q" --check "ruff check ." "add a --json flag to orch runs"
```

(or a `checks` list in a repo config file, see open questions).

Orch runs the checks itself, not the agent, so the result can't be talked around:

- **After each successful worker attempt**, with the attempt's own timeout, in that
  attempt's worktree. The results go in a new `checks` table linked to the attempt.
- **Once after all tasks finish**, before the reviewer, linked to the run. The reviewer
  sees the results in its prompt.

Each check row stores the command, kind (`test`, `build`, `lint`, `custom`, guessed from the
command and overridable), exit code, pass/fail, duration, and the last 2,000 characters of
output.

By default checks are only recorded. With `--require-checks`, a failed check after a worker
attempt counts as a failed attempt (status `check_failed`), and the task is retried with the
check output as the previous error, like any other failure.

#### Checks before worktrees exist (phase 1 only)

Checks land in phase 1 and worktrees in phase 2. Until then all agents share one working
directory, and a check that runs after task A can fail because task B is half-way through
an edit, which would blame A's model for B's work. For phase 1 only, orch:

- records, on each check row, how many other worker attempts were running when it ran
  (`concurrent_attempts`), so analysis can filter to clean results (`= 0`);
- treats the run-level final check as the authoritative one;
- only lets `--require-checks` fail an attempt when `concurrent_attempts = 0`. A failure
  with other agents running is recorded but not acted on.

Phase 2 removes this workaround for worktree runs (a non-git directory still runs shared and
keeps it, see open question 12): checks run in the attempt's own worktree, so a failure can
only be that attempt's.

### 3. Retries and rework

**Retries** are already visible as several attempt rows per task. This spec adds, per
attempt:

- `attempt_no`: 1 for the first try at a task, 2 for the first retry, and so on.
- `retry_reason` on the attempt that *failed*: `failed`, `timeout`, `stalled`,
  `check_failed`, `merge_conflict` (see Part 4), `cancelled`.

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
   a later task in the same run, or by a later run with a prompt that names it. Not
   specified in detail here.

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
tokens). The estimate is written into `cost_usd` itself, and a new `cost_source` column says
`reported` or `estimated`, so every `SUM(cost_usd)` includes Codex without special cases.
Claude's reported cost stays as reported. A model missing from the price table leaves
`cost_usd` NULL and `cost_source` NULL, and reports count those rows as "cost unknown"
instead of silently summing around them.

When a profile fails a task on every try, it gets a score of 0 for that task, so its
efficiency is 0 rather than missing. A task that finished but has no score (a `--no-review`
run, or the reviewer failed) has no quality; it is left out of quality averages, and reports
show how many tasks were unscored next to each average. Reports also show `n` next to every average; a bucket
with fewer than 5 tasks is shown greyed and not used for scheduling decisions.

## Part 4: context isolation

### Per-task git worktrees

When the working directory is a git repository, every worker attempt runs in its own
worktree. A directory that is not a git repo keeps today's shared mode
(`--workspace shared|worktree`, default `worktree` when possible).

- At run start orch records the base commit and creates an integration branch
  `orch/run-<id>/integration` (task branches are its siblings, since git can't have a branch
  `orch/run-<id>` and a branch under it at the same time).
- Each attempt gets `.orch/worktrees/<run>/<task>-<attempt_no>` on a branch
  `orch/run-<id>/<task>`, created from the integration branch **after its dependencies have
  been merged into it**. So a dependent task starts with the real code its dependencies
  wrote, not a summary of it.
- When an attempt succeeds and its checks pass, orch commits the worktree and merges the
  branch into the integration branch (`--no-ff`, one merge per task). Only then is the
  attempt accepted and stored as `tasks.accepted_attempt_id`. A merge conflict marks
  the attempt `merge_conflict` (a `retry_reason`), and the retry starts from the current
  integration branch with the conflicting paths in its prompt.
- Tasks whose `files` overlap (after the ignore list) are never dispatched at the same time.
  This is a single check before dispatch, so it ships with worktrees rather than waiting
  for the scheduler; it keeps merge conflicts rare instead of a retry loop.
- A retry always starts from a clean worktree. A failed attempt's half-done edits never leak
  into the next try or into another task.
- At the end the integration branch holds the result. orch does not touch the user's
  checked-out branch; `orch show RUN` prints the branch name and `git diff` stat, and
  `--apply` merges it into the current branch when the run passes its final checks. With no
  checks configured, `--apply` refuses unless `--force` is also given.
- Worktrees are removed after the run unless `--keep-worktrees`.

This removes the `concurrent_attempts` workaround from Part 3 for worktree runs (a
directory that is not a git repo still runs shared and keeps it, see open question 12).
File ownership becomes something git backs up: an agent can still edit another task's
file, but the result is a merge conflict and a retry, not a silent overwrite.

### Handoff: pointers, not pastes

Today a dependent task gets each dependency's final text, cut to 4,000 characters. That is the
lossy handoff the article warns about. It changes to:

1. The worker ends with a short structured block that orch parses (plain text before it is
   still kept as the summary):

   ```
   RESULT: {"summary": "...", "interface": "...", "open_issues": ["..."]}
   ```

2. orch adds the facts it can get itself: `files_changed` and the diff stat from git, and
   the check results.
3. A dependent task's prompt gets each dependency's `summary`, `interface`, `open_issues` and
   `files_changed`, plus one line: *"Their changes are already in your working tree; read the
   files or run `git log -p <base>..HEAD` to see them."* The code is the shared context; the
   prompt only points at it.

The `RESULT` block is part of the orch protocol (see Part 5), so it stays in the worker
prompt rather than a skill.

### The reviewer verifies, it does not read summaries

The reviewer becomes a black-box verifier with its own fresh context:

- It runs in a read-only worktree of the integration branch (Claude: no `Edit`/`Write`
  tools; Codex: read-only sandbox).
- Its prompt has the goal, each task's `RESULT` block, the diff stat, and the final check
  results. It reads the code and diff itself rather than receiving pasted 6,000-character
  outputs.
- It still writes the final answer and the `SCORES` line, with the rework flag from Part 3.

## Part 5: avoiding the Frankenprompt

Rules live in exactly one of four layers, and the layer is chosen by what the rule is:

| Layer | Holds | Owner | Loaded |
| --- | --- | --- | --- |
| **Code** (orch) | hard rules: file ownership (worktrees), checks, permissions, budgets, retries, output parsing | orch | always enforced, never in a prompt |
| **orch protocol prompts** | role, inputs, the output contract (`RESULT`, `SCORES`, plan JSON), and boundaries | orch | always, per role |
| **Repo instructions** (`CLAUDE.md`, `AGENTS.md`) | facts about the repo: layout, commands, conventions | the repo | always, by the CLI itself |
| **Skills** | procedures and judgment: how to add a migration, how to debug a flaky test, how to review | the repo or orch | on demand, by the agent |

Rules for orch's own prompts:

1. **If code can enforce it, it is not in a prompt.** "Don't edit other tasks' files" goes
   away once worktrees, merge conflicts and retries back it up. "Run the tests" becomes a
   check.
2. **Prompts are files, not f-strings.** The grader starts this way in phase 0; the other
   roles move in phase 1. Each role gets `src/orch/prompts/<role>.md`
   (planner, worker, reviewer, grader) with placeholders. A test keeps each under a size
   budget (start: 40 lines) and fails if two prompts contain the same sentence, so a rule
   can't be duplicated across roles and drift.
3. **No repo or domain knowledge in orch prompts.** That belongs in the repo's `CLAUDE.md` /
   `AGENTS.md` or a skill. orch prompts must work unchanged on any repository.
4. **Per-role differences are role prompts plus skills, not appended paragraphs.** A role
   that needs a long procedure (for example the reviewer's rubric) gets a skill, and its
   prompt says only what the role is for.
5. **Every prompt change is benched** (Part 1), and the commit message records the bench
   result. A sentence that can be removed without a score change is removed. Each prompt
   file has a short comment block at the top listing why each rule exists, so an old rule can
   be questioned instead of kept by default.
6. **No conditional rule piles.** A rule of the form "if the task is X then do Y" is a sign
   it belongs in a skill whose description says when to use it.

## Part 6: skills loaded on demand

### How the CLIs load them

- **Claude Code** reads skills from `.claude/skills/<name>/SKILL.md` in the project and
  `~/.claude/skills/`. Only each skill's `name` and `description` are in context at the
  start; the body (and any files it links) is read when the agent decides it is relevant.
  That is the progressive disclosure the article describes, and `claude -p` already does it.
- **Codex** reads `AGENTS.md`. Recent Codex versions also support skills; which directory
  and format the installed version uses needs checking against the real binary before
  relying on it. The fallback works for both CLIs: `AGENTS.md` carries a short index, one
  line per skill (`- Adding a DB migration: read .claude/skills/db-migration/SKILL.md`), and
  the agent opens the file when it needs it.

Because worktrees are checkouts of the repo, the repo's skills are present in every worker's
working tree with no copying.

### What orch does and does not do

- orch does **not** pick skills for a task and paste them into the prompt. That is the
  "retrieve and paste" pattern the article advises against, and it hides from the
  measurements whether the agent would have found the skill itself.
- orch ships a small set of its own skills in `src/orch/skills/` (start with one,
  `orch-review`, holding the review rubric and how to inspect a diff), installed into each
  worktree's `.claude/skills/` and excluded from git through `.git/info/exclude`. Before
  worktrees exist (phases 0 and 1) the rubric stays in the reviewer prompt, so orch never
  writes into the user's repo.
- Repo skills are the user's. `orch skills init` can scaffold a `SKILL.md` with a
  description written as "Use when ..." because the description is what decides whether the
  skill is loaded.
- Keep the total small. Tool choice degrades beyond roughly 30 to 50 definitions, and the
  same pressure applies to skill descriptions.

### Measuring skill use

- For Claude, the stream-json output shows each skill load as a tool call. orch records it in
  a new `attempt_skills` table (attempt_id, skill, at). For Codex, orch records reads of
  `SKILL.md` paths from its command events. (Both parsers need checking against the real CLI
  output; the fake CLIs in `tests/fakes` get matching events.)
- `orch stats --skills`: per skill, how often it was loaded, by which roles and task types,
  its size in tokens, and the mean task quality with and without it.
- A skill that is never loaded across, say, 30 runs where it applied is either badly
  described or not needed: fix the description or delete it. This is orch's version of the
  article's `/skill-doctor`.
- Bench cases can list `expect_skills`; the report shows when a run did not load one. That is
  the process eval the article recommends after folding work into one loop.

## Part 7: run modes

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

Modes apply to every run, solo included: quality target, max attempts, reviewer tier,
checks and the budget cap all apply to a solo run, and the mode picks a solo run's profile
when `-a` doesn't (Part 2). The λ row and the critical-path and slack rows only matter to
the `fanout` scheduler.

Explicit flags still win: `-a`, `--max-attempts`, `--no-review` and the rest override the
mode's defaults, and the run stores the resolved values in `config_json`.

The slot lineup stays as given by `-a`/`-n`: the mode decides which slot gets which task, it
does not create new profiles. (Whether orch should instead pick freely from a pool of
profiles is an open question.)

## Part 8: scheduling

### Who decides what

- The **LLM planner** decides *what* the tasks are: split, dependencies, type, difficulty,
  files, interface. It stays the only LLM step in planning.
- **orch code** decides the topology (Part 2) and, for `fanout` runs, the **scheduler**
  decides *who runs what, and when*, from the history and the mode. Doing this in code
  rather than in the LLM prompt makes it free, instant, testable, and easy to change when the
  data says the rule is wrong. The planner's `agent` field stays as a hint and becomes a
  small bonus in the score below, not a rule.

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

Tasks with overlapping `files` are never run at the same time. That rule already ships with
worktrees in phase 2 (Part 4); the scheduler respects it when it picks the next task. With
`auto` topology such tasks are usually merged or ordered already (Part 2).

### Logging the decision

Each dispatch stores why it happened, on the attempt: `rank_ms`, `slack_ms`, the chosen
slot's score and the runner-up's (`sched_json`, a small JSON blob). That makes it possible
to replay a run later under a different rule and ask "what would have happened".

## Part 9: scheduling metrics

### Per task and attempt

| Metric | Definition | Stored as |
| --- | --- | --- |
| Predicted vs actual time | `wall_ms / pred_ms` per attempt; reported as the median of `abs(log(actual / predicted))`, per profile and per type | `attempts.pred_ms`, existing `wall_ms` |
| Predicted vs actual tokens | same with tokens | `attempts.pred_tokens` |
| Queue wait | `started_at - ready_at` for each attempt, where `ready_at` is when the task's dependencies were all done (first attempt) or when the previous attempt failed (retries). A task's ready time is its first attempt's `ready_at`; there is no separate task column | `attempts.ready_at` |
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
| `makespan_ms` | legacy first-ready to last worker CLI finish; excludes later attempt checks/integration |
| `execution_makespan_ms` | v3 first-ready to execution-phase completion, including retries, attempt checks and integration; excludes final checks/review |
| `execution_span_ms` | v3 task and attempt spans through execution completion; tasks include elapsed time between retries |
| `critical_path_ms` | the longest dependency chain, using each task's actual busy time (the sum of its attempts' `wall_ms`, so retries count) |
| `pred_critical_path_ms` | the same chain length as predicted at plan time |
| `schedule_overhead_ms` | legacy `makespan_ms - critical_path_ms`: composite gap including non-agent work and timing effects, not direct scheduler waste |
| `retry_ms` | busy time spent on attempts that were not accepted |
| `critical_chain` | the task keys on the latest-finish chain (not necessarily the longest busy-time path), found by walking back from the last task to finish through the dependency that finished last |
| `bottleneck_task_id` | the task on the critical chain with the largest busy time, with its accepted attempt's profile |
| `utilization` | `sum of worker busy ms / (slots × makespan_ms)`, 0 to 1 |
| `parallelism` | `sum of worker busy ms / makespan_ms`, the average number of agents running at once |
| `max_parallelism` | `sum of task busy ms / critical_path_ms`, a dependency-based average-parallelism upper bound assuming fixed task weights, unlimited slots and only dependency constraints. It is not peak concurrency; a gap from observed parallelism does not prove insufficient slots |
| `tasks`, `tasks_done`, `retries`, `reworks` | counts |
| `total_cost`, `total_tokens`, `cost_estimated` | totals, and whether any cost was estimated |
| `avg_quality` | mean quality over scored tasks, failed tasks counted as 0 |
| `unscored` | tasks that finished without a reviewer or human score |
| `final_check_passed` | result of the run-level checks, NULL if none |

`orch show RUN` gains a short "Schedule" section with these numbers and the critical chain,
and the dashboard shows the predicted critical path and each slot's queue.

### Per mode

`orch stats --by mode` groups `run_metrics` by `runs.mode`: number of runs, median wall time,
median v3 execution makespan, median cost, mean task quality, check pass rate, and mean v3 execution agent utilization. Historical rows without v3 timing are omitted from those timing aggregates.

The check that matters: moving from `low` to `medium` to `high` should clearly buy a shorter
time or a better quality for the extra cost. If it doesn't, the mode table is retuned.

Different prompts make everyday runs hard to compare, so the authoritative comparison is
`orch bench` with the same suite run once per mode (Part 1). `orch stats --by mode` on
everyday runs is a secondary view, best read within the same task type and difficulty mix.

## Schema changes (historical design)

Current: explicit additive `MIGRATIONS`, user_version 3; see
[db-schema.md](../db-schema.md). Legacy metric meanings are frozen. New execution
boundaries cannot be backfilled from old agent finishes. Run wall time includes
planning, execution, final verification/review and cleanup. Per-attempt CLI time,
checks and integration can overlap; durations are not additive phases. The v3
execution ratios use CLI busy time over the full execution denominator. The legacy
critical chain follows latest finish and is distinct from the longest busy-time path.

Original migration proposal, retained for context: all additive, applied by the existing `_migrate()` mechanism (which today only covers
`attempts` and gets extended to every table). New tables are created by `SCHEMA` as usual.

Ordering matters because `Store.__init__` runs `SCHEMA` before `_migrate()`:

- `SCHEMA` may only create new tables and indexes on columns that exist in every database.
  An index on a new column of an existing table (such as `idx_tasks_type`) fails there with
  `no such column` on a database created before the column existed, so those indexes go
  in `_migrate()`, after the ALTERs. This is why `idx_attempts_profile` already lives there.
- Views are recreated on every start: `DROP VIEW IF EXISTS` then `CREATE VIEW`, also in
  `_migrate()`. `CREATE VIEW IF NOT EXISTS` would keep an old definition forever, and SQLite
  doesn't check a view's columns until it is queried.

Each phase adds only the columns it uses; the list below is the end state.

```sql
-- runs
ALTER TABLE runs ADD COLUMN orch_commit TEXT;          -- orch's own git commit, for bench comparisons
ALTER TABLE runs ADD COLUMN mode TEXT;                 -- low | medium | high
ALTER TABLE runs ADD COLUMN topology TEXT;             -- solo | fanout
ALTER TABLE runs ADD COLUMN topology_reason TEXT;
ALTER TABLE runs ADD COLUMN workspace TEXT;            -- shared | worktree
ALTER TABLE runs ADD COLUMN base_commit TEXT;
ALTER TABLE runs ADD COLUMN result_branch TEXT;
ALTER TABLE runs ADD COLUMN bench_id INTEGER;          -- set for bench runs

-- tasks
ALTER TABLE tasks ADD COLUMN type TEXT;                -- code | fix | refactor | test | docs | config | research | other
ALTER TABLE tasks ADD COLUMN difficulty TEXT;          -- easy | medium | hard
ALTER TABLE tasks ADD COLUMN files TEXT DEFAULT '[]';  -- JSON list from the planner
ALTER TABLE tasks ADD COLUMN interface TEXT;           -- from the planner
ALTER TABLE tasks ADD COLUMN merged_from TEXT;         -- JSON list of planner task ids merged into this one
ALTER TABLE tasks ADD COLUMN depth INTEGER;            -- longest dependency chain, roots = 1
ALTER TABLE tasks ADD COLUMN accepted_attempt_id INTEGER; -- the worker attempt whose result was accepted (and merged)
ALTER TABLE tasks ADD COLUMN on_critical_path INTEGER; -- set at run end

-- attempts
ALTER TABLE attempts ADD COLUMN attempt_no INTEGER;          -- 1 = first try at the task
ALTER TABLE attempts ADD COLUMN retry_reason TEXT;           -- set on a failed attempt
ALTER TABLE attempts ADD COLUMN ready_at REAL;               -- for queue wait
ALTER TABLE attempts ADD COLUMN worktree TEXT;
ALTER TABLE attempts ADD COLUMN result_json TEXT;            -- the parsed RESULT block
ALTER TABLE attempts ADD COLUMN files_changed TEXT;          -- JSON list, from git
ALTER TABLE attempts ADD COLUMN merge_status TEXT;           -- merged | conflict | skipped
ALTER TABLE attempts ADD COLUMN pred_ms INTEGER;
ALTER TABLE attempts ADD COLUMN pred_tokens INTEGER;
ALTER TABLE attempts ADD COLUMN pred_cost REAL;
ALTER TABLE attempts ADD COLUMN pred_quality REAL;
ALTER TABLE attempts ADD COLUMN rank_ms INTEGER;
ALTER TABLE attempts ADD COLUMN slack_ms INTEGER;
ALTER TABLE attempts ADD COLUMN sched_json TEXT;             -- why this slot was chosen
ALTER TABLE attempts ADD COLUMN cost_source TEXT;            -- reported | estimated (estimate stored in cost_usd)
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
    concurrent_attempts INTEGER NOT NULL DEFAULT 0,        -- other workers running at the time (shared workspace only)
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
    unscored              INTEGER,
    final_check_passed    INTEGER
);

CREATE TABLE IF NOT EXISTS attempt_skills (
    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    skill      TEXT NOT NULL,
    at         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempt_skills ON attempt_skills(attempt_id);

CREATE TABLE IF NOT EXISTS benches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    suite          TEXT NOT NULL,
    orch_commit    TEXT,           -- orch's own git commit
    prompts_hash   TEXT,           -- hash of src/orch/prompts/*
    grader_profile TEXT,
    configs_json   TEXT,           -- the configs compared
    repeats        INTEGER,
    created_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS bench_results (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bench_id    INTEGER NOT NULL REFERENCES benches(id),
    suite       TEXT NOT NULL,
    case_id     TEXT NOT NULL,
    config      TEXT NOT NULL,
    repeat_no   INTEGER NOT NULL,
    run_id      INTEGER REFERENCES runs(id),
    checks_json TEXT,      -- per hidden check: command, passed, exit code
    rubric_json TEXT,      -- per line: pass, reason
    rules_json  TEXT,      -- per must_not rule: pass, reason
    score       REAL,
    passed      INTEGER,   -- the pass definition in Part 1
    wall_ms     INTEGER,
    cost_usd    REAL,
    created_at  REAL NOT NULL
);
```

In `_migrate()`, after the ALTERs:

```sql
CREATE INDEX IF NOT EXISTS idx_tasks_type ON tasks(type, difficulty);
```

Plus one view that the scheduler and `orch stats` both read, so there is one definition of
"how good is this profile at this kind of task". Recreated by `_migrate()` on every start:

```sql
DROP VIEW IF EXISTS task_outcomes;
CREATE VIEW task_outcomes AS
SELECT t.id AS task_id, t.run_id, r.mode, r.topology, t.type, t.difficulty, t.depth,
       acc.backend, COALESCE(acc.model_resolved, acc.model) AS model, acc.effort,
       t.status = 'done' AS done,
       COUNT(a.id) AS attempts,
       SUM(a.wall_ms) AS busy_ms,
       SUM(a.input_tokens + a.output_tokens + a.cache_read_tokens + a.cache_write_tokens) AS tokens,
       SUM(a.cost_usd) AS cost,                              -- includes estimated cost (Part 3)
       SUM(a.cost_usd IS NULL) AS cost_unknown_attempts,
       CASE WHEN t.status = 'done'
            THEN COALESCE(acc.human_score, acc.reviewer_score)  -- NULL when unscored
            ELSE 0 END AS quality,
       t.status != 'done' OR COALESCE(acc.human_score, acc.reviewer_score) IS NOT NULL AS scored,
       acc.rework
FROM tasks t
JOIN runs r ON r.id = t.run_id
LEFT JOIN attempts a ON a.task_id = t.id AND a.role = 'worker'
LEFT JOIN attempts acc ON acc.id = COALESCE(
    t.accepted_attempt_id,
    (SELECT id FROM attempts WHERE task_id = t.id AND role = 'worker' ORDER BY id DESC LIMIT 1))
GROUP BY t.id;
```

The profile of a task is the accepted attempt's (`tasks.accepted_attempt_id`, written when
the attempt is accepted, and in worktree mode only after its merge succeeds), or the last
one tried if the task failed. An attempt with `status = 'ok'` is not necessarily accepted:
its merge can still conflict, which is why the view doesn't pick by status. Averages of
`quality` skip unscored tasks (`scored = 0`), and reports show their count. Tasks
that needed two different profiles are attributed to the one that finished them; the
attempt rows keep the full detail for anyone who wants per-attempt analysis instead.

## How it fits together at run time

At the start of a run:

1. The LLM planner returns tasks with type, difficulty, files and interface.
2. With `auto`, orch merges coupled tasks, orders tasks that share files, and decides `solo`
   or `fanout` (Part 2), and logs the reason.
3. For `fanout`, orch computes `depth`, and for every task and slot profile the predictions
   above, from `task_outcomes`.
4. It computes ranks and the predicted critical path and logs it (`run starts: predicted
   critical path 14 min through t1 → t3 → t5`).

During the run, at every dispatch, the scheduler picks the task and slot as in the
algorithm, and stores the prediction and the reason on the attempt. Each attempt runs in its
own worktree; on success its checks run there and its branch is merged into the integration
branch.

At the end, orch runs the final checks and the reviewer on the integration branch, fills
`run_metrics` and `tasks.on_critical_path`. The next run's predictions include this run's
results.

In plain words, the rule the data enables is: *split only when the pieces need little from
each other; on the critical path, the fastest profile that is good enough for this type and
difficulty; off it, the cheapest one that is good enough; and "good enough" and "how much
time is worth" come from the mode.*

## Original rollout (historical plan)

Each phase is one PR with tests using the fake CLIs.

0. **Yardstick.** `--topology solo|fanout` (solo with the tag-only call, its reviewer on
   `git diff <base_commit>`, retries on the current tree), the minimal check runner,
   `orch bench` with the first 10 cases, the grader as `prompts/grader.md`, the `benches`
   and `bench_results` tables and `runs.orch_commit`, the report with pass^k and flips,
   `attempt_skills` logging, and `tasks.accepted_attempt_id`. Run the first comparison: solo
   vs today's fanout on the 10 cases. The result decides how much of the rest is worth
   building.
1. **Record** (changes only the planner prompt; benched like any prompt change). Planner
   tags, split scores and the migration, `attempt_no`/`retry_reason`/`ready_at`, `depth`,
   per-attempt checks (record only, with the `concurrent_attempts` workaround, reusing
   the phase 0 runner), price table and `cost_source`, `run_metrics`, `orch stats --by type`,
   `orch show` schedule section, `orch rework`. Plus the remaining prompts moved to files
   with the size and duplication test.
2. **Isolation.** Worktrees, integration branch, merge-on-success, `--apply`, file-overlap
   enforcement at dispatch, the `RESULT` block and handoff by pointers, reviewer on a
   read-only worktree, `orch-review` skill. Drops the `concurrent_attempts` workaround for
   worktree runs.
3. **`auto` topology.** Task merging (with the ignore list and size cap), ordering of tasks
   that share files, and the collapse rule using cold-start priors, tuned on the bench.
4. **Prediction and scheduling**, only for runs that stay `fanout`. If phase 0 shows solo
   wins on most case types, this phase shrinks to the cases where fanout wins.
   1. *Predict in shadow.* The scheduler computes its choice and predictions and stores
      them, but dispatch stays first fit. After a few dozen runs, the predicted vs actual
      error shows whether the predictions are good enough to act on.
   2. *Schedule.* `--mode` and the new scheduler go live, `--require-checks`, `--max-cost`.
      Predictions replace the priors in the collapse rule. `orch stats --by mode`, and the
      per-mode bench comparison.
5. **Later.** Detected rework, and optionally a learned model that replaces the bucket
   averages in the prediction step, trained from `task_outcomes`.

## Original open questions (historical; current flags and defaults take precedence)

Phase 0:

1. **Bench cases.** Can the first 10 cases come from your past runs in `~/.orch/orch.db`, and
   is it fine to use the orch repo itself as one of the test repos? Writing hidden tests for
   each case is the main effort.
2. **Bench budget.** Is roughly 60 runs for a full comparison acceptable, or should the
   default be 2 repeats?
3. **Default topology after the bench.** Until the bench has results the default stays
   `fanout` (Part 2). Once it has them: switch to `auto`, or to whichever topology won,
   or keep `fanout` and use the others by flag?
4. **Codex skills.** Which Codex version do you run? That decides whether Codex uses native
   skills or the `AGENTS.md` index.

Phase 1:

5. **Task types.** Is the list `code`, `fix`, `refactor`, `test`, `docs`, `config`,
   `research` the right split for the work you give orch, or do you want different buckets?
6. **Where checks are configured.** A `--check` flag per run, a config file in the repo
   (for example `.orch.toml` with `checks = ["pytest -q"]`), or both? And should a failed
   check fail the attempt by default, or only with `--require-checks`?
7. **Lost reviewer scores.** Rows you rated with `orch rate` lost their reviewer score. Is
   it fine to migrate them as human-only, or would you rather re-run the reviewer on those
   runs to recover a reviewer score?

Phase 2 and later:

8. **Result delivery.** With worktrees, should a finished run leave its result on a branch
   for you to merge (proposed default), or apply it to your current branch automatically when
   the final checks pass?
9. **What the modes mean.** This spec treats the mode as one dial from cheap and slow to
   expensive, fast and best. Do you want time and quality as separate dials instead (for
   example "fast but cheap models")?
10. **Fixed lineup or free choice.** Should the mode only assign tasks to the slots you
    listed with `-a`, or should orch be allowed to pick any profile from a pool (for example
    "up to 10 agents from these 4 profiles") and decide the mix itself?

Raised by the merge:

11. ~~**Predictions for `auto`.**~~ Decided: phase 3 uses the cold-start priors.
    `max_parallelism` is a ratio, so only relative durations matter (Part 2).
12. **Checks in shared mode.** Phase 2 drops the `concurrent_attempts` workaround, but a
    directory that is not a git repo still runs in shared mode. Keep the workaround for
    shared mode only, or require git for per-attempt checks?

## Merge notes

Conflicts between the two drafts, and how they were resolved (newer draft wins):

| Topic | `metrics-and-scheduling.md` (older) | Merged result (from `context-evals-skills.md`) |
| --- | --- | --- |
| Rollout order | record → predict in shadow → schedule → later (worktrees, bench) | bench first (0), record (1), worktrees (2), `auto` topology (3), predict and schedule (4) |
| Non-goals | per-role prompts and skills, per-agent worktrees | both are in scope (Parts 4 to 6); only the learned model stays a non-goal |
| `orch bench` | "later", phase 4 | phase 0, specified in Part 1 |
| `concurrent_attempts` workaround | the long-term answer until worktrees, timing open | phase 1 only, dropped in phase 2 |
| Old open question 6 (worktrees first?) | open | answered: worktrees in phase 2, checks in phase 1 with the workaround |
| Old open question 7 (benchmark set) | open | answered by Part 1; the bench questions replace it |
| Mode comparison | everyday runs, bench "later" | bench is authoritative, everyday stats secondary |
| Reviewer input | check results added to its prompt | verifier on the diff in a read-only worktree, with check results and `RESULT` blocks |
| Planner JSON | adds `type`, `difficulty`, `files` | also `interface`, and a "prefer fewer tasks" instruction |
| `retry_reason` values | `failed`, `timeout`, `stalled`, `check_failed`, `cancelled` | adds `merge_conflict` |
| Scheduler scope | every run | only runs that stay `fanout`; modes still apply to every run |

Fixes made after reviewing the merged draft:

| Topic | Change |
| --- | --- |
| Phase 0 dependencies | solo reviewer uses `git diff <base_commit>` and solo retries stay on the current tree until worktrees; the check runner and the grader prompt file move into phase 0 |
| Bench reproducibility | new `benches` table and `runs.orch_commit` record the orch commit, prompt hash and grader profile |
| Bench details | pass threshold defined; `must_not` path rules are code-only (`paths_modified`, `allow_added`); `checks_json` instead of one integer; `hidden_files` paths are suite-relative |
| Schema ordering | indexes on new columns and the view are created in `_migrate()`; the view is dropped and recreated on start |
| Accepted attempt | `tasks.accepted_attempt_id`, set after a successful merge; the view no longer picks by status |
| Task merging | only dependent pairs that share a file; ignore list and a cap of 3; independent tasks that share a file are ordered instead; merged type, difficulty and interface defined |
| Solo tags and profile | a tag-only planner call gives solo tasks a type and difficulty; solo profile choice and `-n` with solo defined |
| Mode scope | modes apply to every run; only the scheduler parts are `fanout`-only |
| Phase 1 label | no longer "no behaviour change"; the `RESULT` block moves to phase 2 |
| File-overlap enforcement | moves from phase 4 to phase 2 |
| `tasks.ready_at` | dropped; the first attempt's `ready_at` is the task's |
| Cost and quality in `task_outcomes` | estimated cost stored in `cost_usd`; `cost_unknown_attempts`, `scored` and `topology` columns added; `run_metrics.unscored` |
| `--apply` | refuses without checks unless `--force` |
| Open questions | 3 reworded (it was answered in Part 2), 11 decided |
