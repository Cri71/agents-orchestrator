# Spec: single-loop baseline, context isolation, evals first, thin prompts and skills

Status: superseded by [roadmap.md](roadmap.md), which merges this spec with the other draft. Kept for history.

This spec applies Anthropic's article [Building agents: when to fold subagents into your main
agent loop](https://claude.com/resources/articles/building-agents-when-to-fold-subagents-into-your-main-agent-loop)
to orch. It sits next to [metrics-and-scheduling.md](metrics-and-scheduling.md) and changes
that spec's rollout order (see [Rollout](#rollout)).

## What the article says, and what carries over

The article's claims, as they apply here:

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
loop doing the whole goal**. Today orch always splits and has no data on whether that helps.

## Part 1: topology, with a solo baseline

### Two topologies

| | `solo` | `fanout` (today's behaviour) |
| --- | --- | --- |
| Planner | none; the agent plans inside its own loop | LLM planner splits into tasks |
| Workers | one, gets the whole goal | up to 10 in parallel |
| Checks | after the attempt | after each attempt and once at the end |
| Reviewer | yes, as a verifier on the diff and check results (see Part 2) | same |
| Retries | yes, in a fresh workspace with the previous error | same, per task |

`orch run --topology solo|fanout|auto` (default `auto` once Part 3's bench shows which is
better; `fanout` until then), stored as `runs.topology` and `runs.topology_reason`.

A solo run is still one task and one attempt row, so all of the metrics spec's tables,
`task_outcomes` and `run_metrics` work unchanged and solo vs fanout is a plain
`GROUP BY runs.topology`.

### `auto`: when to split

The planner runs first and orch decides in code, after the plan, so the rule is cheap,
testable and logged:

1. **Merge coupled tasks.** Two tasks are merged when one depends on the other **and** they
   share a file, or when they share a file and neither depends on the other (they could not
   run in parallel anyway). Merging repeats until nothing changes. The merged task's prompt is
   the concatenation of the originals, in dependency order.
2. **Collapse to solo** when, after merging, any of these hold:
   - one task is left;
   - the plan's width (the most tasks that could run at the same time) is 1;
   - `max_parallelism` from the metrics spec, computed with predicted durations, is below
     **1.5**, so splitting saves little time but still pays for N context windows and N repo
     explorations;
   - the goal is tagged `research` and the tasks would all read the same material.
3. Otherwise run `fanout` with the merged plan.

`topology_reason` records which rule fired, e.g. `"collapsed: width 1 after merging t2 into
t1"`. The thresholds live in one table in code and are tuned from bench results.

### Planner prompt changes

The planner is told to split by context and to prefer fewer tasks:

- Split only into pieces that can be done by reading their own files plus a stated
  interface. If a piece needs to see another piece's work to be done well, keep them in one
  task.
- Each task names its `files` and, if other tasks rely on it, its `interface` (the
  functions, CLI flags, schema or API it adds or changes), in one or two lines.
- Returning a single task is a good answer when the work is coupled.

## Part 2: context isolation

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
  branch into the integration branch (`--no-ff`, one merge per task). A merge conflict marks
  the attempt `merge_conflict` (a new `retry_reason`), and the retry starts from the current
  integration branch with the conflicting paths in its prompt.
- A retry always starts from a clean worktree. A failed attempt's half-done edits never leak
  into the next try or into another task.
- At the end the integration branch holds the result. orch does not touch the user's
  checked-out branch; `orch show RUN` prints the branch name and `git diff` stat, and
  `--apply` merges it into the current branch when the run passes its final checks.
- Worktrees are removed after the run unless `--keep-worktrees`.

This removes the `concurrent_attempts` workaround in the metrics spec: checks run in the
attempt's own worktree, so a failure can only be that attempt's. It also turns the file
ownership rule into something git enforces.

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

The `RESULT` block is part of the orch protocol (see Part 4), so it stays in the worker
prompt rather than a skill.

### The reviewer verifies, it does not read summaries

The reviewer becomes a black-box verifier with its own fresh context:

- It runs in a read-only worktree of the integration branch (Claude: no `Edit`/`Write`
  tools; Codex: read-only sandbox).
- Its prompt has the goal, each task's `RESULT` block, the diff stat, and the final check
  results. It reads the code and diff itself rather than receiving pasted 6,000-character
  outputs.
- It still writes the final answer and the `SCORES` line, now with the rework flag from the
  metrics spec.

## Part 3: evals first (`orch bench`)

The metrics spec put the benchmark in phase 4. It moves to phase 0, before any of the
scheduler work, because every later change (topology rule, prompts, skills, scheduler) needs
a fixed yardstick, and everyday runs have different prompts and can't be compared.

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

# rules the result must not break; checked in code where possible
must_not = [
  { paths_changed = "tests/**", unless = "adding new tests" },
  { text = "No change to the SQLite schema" },
]

expect_skills = []   # optional: skills a good run should load (see Part 5)
```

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

### Report

`orch bench report SUITE` shows per config: mean score, pass rate, **pass^k** (passed on all
k repeats, which exposes flaky behaviour), median wall time and cost, and a **flip table**:
cases whose result differs between two configs, with each side's score per repeat. The
article's warning applies: a regression that shows up in one of two repeats is still a
regression, so the default is 3 repeats.

Results go in a `bench_results` table (case, config, repeat, run_id, scores per check, per
rubric line and per rule, wall time, cost), so the report is a query.

### The rule that uses it

Every change to orch's prompts, the topology rule, the scheduler or a shipped skill is
benched against the current baseline before it is merged, and kept only if it is not worse
on score or pass^k and no case flips from pass to fail without a reason. One change per
comparison.

Cost note: 10 cases × 2 configs × 3 repeats is 60 runs. A `--cases` filter and a
`--repeat 1` smoke mode keep day-to-day checks cheap; the full set runs before merging.

## Part 4: avoiding the Frankenprompt

Rules live in exactly one of four layers, and the layer is chosen by what the rule is:

| Layer | Holds | Owner | Loaded |
| --- | --- | --- | --- |
| **Code** (orch) | hard rules: file ownership (worktrees), checks, permissions, budgets, retries, output parsing | orch | always enforced, never in a prompt |
| **orch protocol prompts** | role, inputs, the output contract (`RESULT`, `SCORES`, plan JSON), and boundaries | orch | always, per role |
| **Repo instructions** (`CLAUDE.md`, `AGENTS.md`) | facts about the repo: layout, commands, conventions | the repo | always, by the CLI itself |
| **Skills** | procedures and judgment: how to add a migration, how to debug a flaky test, how to review | the repo or orch | on demand, by the agent |

Rules for orch's own prompts:

1. **If code can enforce it, it is not in a prompt.** "Don't edit other tasks' files" goes
   away once worktrees and merges enforce it. "Run the tests" becomes a check.
2. **Prompts are files, not f-strings.** Each role gets `src/orch/prompts/<role>.md`
   (planner, worker, reviewer, grader) with placeholders. A test keeps each under a size
   budget (start: 40 lines) and fails if two prompts contain the same sentence, so a rule
   can't be duplicated across roles and drift.
3. **No repo or domain knowledge in orch prompts.** That belongs in the repo's `CLAUDE.md` /
   `AGENTS.md` or a skill. orch prompts must work unchanged on any repository.
4. **Per-role differences are role prompts plus skills, not appended paragraphs.** When you
   add per-role prompts later, a role that needs a long procedure (for example the
   reviewer's rubric) gets a skill, and its prompt says only what the role is for.
5. **Every prompt change is benched** (Part 3), and the commit message records the bench
   result. A sentence that can be removed without a score change is removed. Each prompt
   file has a short comment block at the top listing why each rule exists, so an old rule can
   be questioned instead of kept by default.
6. **No conditional rule piles.** A rule of the form "if the task is X then do Y" is a sign
   it belongs in a skill whose description says when to use it.

## Part 5: skills loaded on demand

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
  worktree's `.claude/skills/` and excluded from git through `.git/info/exclude`.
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

## Schema changes

Additive, through the existing `_migrate()`:

```sql
ALTER TABLE runs ADD COLUMN topology TEXT;          -- solo | fanout
ALTER TABLE runs ADD COLUMN topology_reason TEXT;
ALTER TABLE runs ADD COLUMN workspace TEXT;         -- shared | worktree
ALTER TABLE runs ADD COLUMN base_commit TEXT;
ALTER TABLE runs ADD COLUMN result_branch TEXT;
ALTER TABLE runs ADD COLUMN bench_id INTEGER;       -- set for bench runs

ALTER TABLE tasks ADD COLUMN interface TEXT;        -- from the planner
ALTER TABLE tasks ADD COLUMN merged_from TEXT;      -- JSON list of planner task ids merged into this one

ALTER TABLE attempts ADD COLUMN worktree TEXT;
ALTER TABLE attempts ADD COLUMN result_json TEXT;   -- the parsed RESULT block
ALTER TABLE attempts ADD COLUMN files_changed TEXT; -- JSON list, from git
ALTER TABLE attempts ADD COLUMN merge_status TEXT;  -- merged | conflict | skipped

CREATE TABLE IF NOT EXISTS attempt_skills (
    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    skill      TEXT NOT NULL,
    at         REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS bench_results (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bench_id    INTEGER NOT NULL,
    suite       TEXT NOT NULL,
    case_id     TEXT NOT NULL,
    config      TEXT NOT NULL,
    repeat_no   INTEGER NOT NULL,
    run_id      INTEGER REFERENCES runs(id),
    checks_passed INTEGER,
    rubric_json TEXT,      -- per line: pass, reason
    rules_json  TEXT,      -- per must_not rule: pass, reason
    score       REAL,
    wall_ms     INTEGER,
    cost_usd    REAL,
    created_at  REAL NOT NULL
);
```

## Rollout

This reorders the metrics spec. Each phase is one PR with tests using the fake CLIs.

0. **Yardstick.** `--topology solo|fanout`, `orch bench` with the first 10 cases, the
   grader, the report with pass^k and flips, `attempt_skills` logging. Run the first
   comparison: solo vs today's fanout on the 10 cases. The result decides how much of the rest
   is worth building.
1. **Record** (the metrics spec's phase 1), plus prompts moved to files with the size and
   duplication test, and the `RESULT` block.
2. **Isolation.** Worktrees, integration branch, merge-on-success, `--apply`, reviewer on the
   diff, handoff by pointers. Drops the `concurrent_attempts` workaround.
3. **`auto` topology.** Task merging and the collapse rule, tuned on the bench.
4. **Prediction and scheduling** (the metrics spec's phases 2 and 3), only for runs that stay
   `fanout`. If phase 0 shows solo wins on most case types, this phase shrinks to the cases
   where fanout wins.

## Open questions for Cri

1. **Result delivery.** With worktrees, should a finished run leave its result on a branch
   for you to merge (proposed default), or apply it to your current branch automatically when
   the final checks pass?
2. **Bench cases.** Can the first 10 cases come from your past runs in `~/.orch/orch.db`, and
   is it fine to use the orch repo itself as one of the test repos? Writing hidden tests for
   each case is the main effort.
3. **Bench budget.** Is roughly 60 runs for a full comparison acceptable, or should the
   default be 2 repeats?
4. **Default topology.** Until the bench has results, should the default stay `fanout`
   (today's behaviour) or switch to `solo`?
5. **Codex skills.** Which Codex version do you run? That decides whether Codex uses native
   skills or the `AGENTS.md` index.
