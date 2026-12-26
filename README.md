# orch

A terminal orchestrator for coding agents. You give it a prompt, a planner splits it into
tasks, and up to 10 agents work on them in parallel through your local **Claude Code**
(`claude -p`) or **Codex** (`codex exec`) CLI. A supervisor schedules tasks, retries and
reassigns failures, and a reviewer merges the results. Every agent call is recorded in
SQLite with tokens, cost, wall time and status.

Project website: [docs/index.html](docs/index.html). It can be served with GitHub Pages
by publishing the `/docs` folder of the `main` branch.

```
┌ Run #4 · running · 1:12 · tasks 3/7 done · 412,331 tokens · $0.31 ───────────────┐
│ Agents                                  │ Tasks                                   │
│ agent-1  busy  claude  t4  0:21  18,220 │ t1  Scaffold API   done     agent-1  1  │
│ agent-2  busy  codex   t5  0:09   6,104 │ t4  Auth routes    running  agent-1  1  │
│ agent-3  idle                           │ t6  Tests          pending              │
│ ...                                     │ ...                                     │
├──────────────────────────────────────────────────────────────────────────────────┤
│ 08:40:25 t2 reassigned (attempt 2) to agent-3 [codex]: Create primes.py           │
└──────────────────────────────────────────────────────────────────────────────────┘
```

## Install

Needs Python 3.10+ and at least one of the `claude` or `codex` CLIs, already signed in.

```bash
git clone <this repo> && cd agents-orchestrator
pipx install .          # or: python -m venv .venv && .venv/bin/pip install .
```

## Use

```bash
orch                                   # open the dashboard and type a prompt
orch "Add a /health endpoint with tests" -n 5
orch run "..." --backend mixed         # alternate claude and codex agents
orch "..." -a claude:opus:low*4 -a codex:gpt-5-codex:high*2   # per-agent model and effort
orch run - --no-tui < goal.txt         # plain log output, prompt from stdin
orch runs                              # recent runs with tokens and cost
orch show 4                            # tasks, every agent attempt, final output
orch stats --run 4                     # per model/effort/role and per agent metrics
orch rate 17 0.6 --note "missed X"     # your own 0-1 score for attempt #17 (reviewer's is kept)
orch apply 4                           # merge run #4's result branch into your current branch
orch rework 17 --note "redone in #9"   # mark an accepted result as needing rework
orch exclude 17 18 --reason "orch bug" # leave attempts out of predictions (--undo to revert)
orch "..." --check "pytest -q"         # run and record a check after each attempt and at the end
orch stats --by type                   # quality, cost and time per task type, difficulty and model
orch stats --by prediction             # how far predicted time and tokens were from actual
orch stats --by mode                   # runs compared by --mode
orch export --anonymized -o a.jsonl    # features and outcomes only, for orch_trainer
orch "..." --mode low --max-cost 2     # cheap models where there is slack, stay under $2
orch "..." --topology solo -a claude:opus   # one agent does the whole goal
orch bench orch --config solo:claude:opus --config fanout:claude:sonnet*4 --repeat 3
orch bench report orch                 # pass rate, pass^k and flips of the latest bench
```

Agents work on the current directory (or `-C DIR`). In a git repository each attempt
gets its own worktree and the result lands on a branch, `orch/run-N/integration`; your
checkout is not touched until you run `orch apply N`. Outside git, agents share the
directory; use a scratch copy for anything you care about. See [Workspaces](#workspaces).

| Option | Default | Meaning |
| --- | --- | --- |
| `-n, --agents` | 10, or one per `--agent` | parallel agents (1 to 10) |
| `-a, --agent` | | agent profile, repeatable; see [Agent profiles](#agent-profiles) |
| `-b, --backend` | claude | without `--agent`: `claude`, `codex` or `mixed` for all workers |
| `--model`, `--effort` | CLI default | without `--agent`: model and reasoning effort for all agents |
| `--planner` | claude | profile used for planning and review |
| `--max-attempts` | by mode (2 low, 3 otherwise) | tries per task before it is marked failed |
| `--mode` | medium | `low`, `medium` or `high`: how the run trades cost against time and quality, see [Run modes](#run-modes) |
| `--require-checks` | on in high mode | a failed `--check` after an attempt fails the attempt, which is retried with the check output |
| `--max-cost` | | hard USD budget for the run, see [Budget](#budget-max-cost); orch exits 3 when it stopped the run |
| `--scheduler` | shadow | `shadow`: first fit, the scheduler's choice only recorded; `live`: the critical-path scheduler dispatches fanout runs |
| `--predictions` | bundled file | predictions file used as the prior, or `off` for the hardcoded priors; see [Predictions](#predictions) |
| `--explore` | by mode | chance that a task with slack tries a profile with no history for it; 0 turns it off |
| `--prior-k` | from the file | debugging: override the predictions file's `k` (history weighs `n / (n + k)`) |
| `--timeout` | 900 | seconds per attempt |
| `--stall-timeout` | 300 | seconds without output before an agent is treated as stalled |
| `--max-tasks` | 20 | upper bound on planned tasks |
| `--no-review` | | skip the final review pass |
| `--workspace` | auto | `worktree`, `shared`, or `auto` (worktree inside a git repository) |
| `--keep-worktrees` | | leave `.orch/worktrees/N/` in place after the run |
| `--apply` | | worktree mode: merge the result into your branch when the final checks pass (`--force` to apply without checks) |
| `--check` | | shell command run after each successful attempt and once at the end; recorded only; repeatable |
| `--topology` | fanout | `fanout` splits the goal across agents; `solo` gives the whole goal to one agent (the first profile); `auto` decides after planning |
| `--permissions` | edit | `edit` or `commands`, see [Permissions](#permissions) |
| `--allow-tool` | | Claude tool rule agents may use without approval, repeatable |
| `--db` | `~/.orch/orch.db` | SQLite file (also `ORCH_DB`) |

Environment overrides: `ORCH_CLAUDE_BIN`, `ORCH_CODEX_BIN`, and extra flags appended to
each CLI call, `ORCH_CLAUDE_ARGS` and `ORCH_CODEX_ARGS`.

## Permissions

Agents run unattended, so nobody is there to answer a permission prompt. Whatever the CLI
would ask about is refused instead. `--permissions` decides what agents may do up front.

| Mode | Claude Code | Codex |
| --- | --- | --- |
| `edit` (default) | `--permission-mode acceptEdits` plus Claude Code's Bash sandbox (`--settings`): commands run without approval, write only in the working directory and temp, no network, no unsandboxed retry | `--sandbox workspace-write`: edits in the working directory, commands sandboxed, no network |
| `commands` | adds `--allowedTools=Bash`: may run any shell command, unsandboxed | adds `sandbox_workspace_write.network_access=true`: commands in the sandbox may use the network |

In `edit` mode both CLIs can run tests and other checks on their own work, inside a
sandbox without network, and the worker prompt says so. Claude's sandbox needs
`bubblewrap` and `socat` on Linux (`apt install bubblewrap socat`); without them Claude
exits at start rather than running commands unsandboxed. Each run records what its
permissions meant in `runs.permission_profile` (and the export): `edit-sandbox` now,
`edit-asymmetric` for `edit` runs before this change, when Claude had no shell. When an
agent is refused a tool, orch logs it and `orch show` counts it in the **Denied** column.

**Risks of `commands` mode.** Claude agents run shell commands as your user with your
environment: they can delete or overwrite files, read anything your user can read
(including credentials such as `~/.ssh` or cloud config), install packages, and reach the
network. Instructions hidden in files or web pages an agent reads could steer those
commands. Ten agents in parallel also means ten times the chance of a bad command.
Codex keeps its sandbox: writes are limited to the working directory, but it gains network
access.

To reduce the risk:

- Run it in a disposable checkout, git worktree, container or VM, not your home folder.
- Commit or stash first so `git diff` shows exactly what changed.
- Narrow Claude to the commands you need instead of all of Bash:
  `orch "..." --permissions commands --allow-tool 'Bash(npm test:*)' --allow-tool 'Bash(node:*)'`.
  `--allow-tool` also works in `edit` mode for a single extra rule.

orch has no mode that turns permission checks off entirely.

## How it works

1. **Plan.** One planner call returns JSON tasks with optional `depends_on` and preferred
   `agent`. Bad JSON is retried once, then the whole goal runs as a single task.
2. **Schedule.** Tasks whose dependencies are done go to idle agent slots, at most `-n` at
   a time. Dependent tasks receive their dependencies' `RESULT` blocks and changed files
   (see [Workspaces](#workspaces)).
3. **Supervise.** Each attempt has a total timeout and a stall timeout. A failed, timed-out
   or stalled attempt is retried on a *different* agent slot (so with mixed profiles, often
   a different CLI or model), with the previous error in the prompt. After `--max-attempts` the task is
   failed and its dependents are skipped.
4. **Check.** With `--check`, orch runs each command itself after every successful worker
   attempt and once more on the final tree. Results are recorded, not acted on. While
   agents share one directory, an attempt's check can fail because of another agent's
   half-done edit, so each check row stores how many other attempts were running
   (`concurrent_attempts`); the final run-level check is the authoritative one.
5. **Review.** A reviewer call checks the results (and sees the final check results),
   writes the final answer, and scores each task from 0 to 1, optionally flagging a result
   for rework. Each score is stored on the attempt that produced the accepted result.

The planner tags each task with a `type` (`code`, `fix`, `refactor`, `test`, `docs`,
`config`, `research`, else `other`), a `difficulty` (`easy`, `medium`, `hard`), the
`files` it owns and the `interface` other tasks rely on. orch computes each task's
dependency `depth`. When the run ends it stores per-run metrics (`run_metrics`): makespan,
busy-time critical path, latest-finish chain, legacy composite gap, utilization, parallelism and
max parallelism, retries, reworks, cost and quality. `orch show` prints them under
"Schedule".

## Workspaces

In a git repository (`--workspace auto`, the default) orch isolates every attempt:

- At run start it creates `orch/run-N/integration` from your `HEAD` (the base commit).
  Uncommitted changes are not visible to agents; orch warns when there are some.
- Each attempt runs in `.orch/worktrees/N/<task>-<try>` on branch `orch/run-N/<task>`,
  created from the integration branch after the task's dependencies were merged into
  it, so a dependent task starts with their real code. A retry always gets a fresh
  worktree; a failed try's half-done edits never leak.
- A successful attempt is committed and merged into the integration branch (`--no-ff`,
  one merge per task). Only then is it accepted. A merge conflict counts as a failed try
  (`retry_reason = 'merge_conflict'`) and the retry starts from the current integration
  branch with the conflicting paths in its prompt.
  Orch-created commits omit newly added `*.pyc` and `*.pyo`, even if the agent staged
  them, without deleting the files on disk. Existing tracked bytecode and lockfiles
  remain eligible for commits. This filter is separate from diff-size exclusions.
  Agent-created commits are merged intact: orch does not rewrite history to strip
  bytecode already committed by an agent, so those files can still cause conflicts.
  Use the repository's `.gitignore` to prevent agents from committing bytecode themselves.
- In `edit` mode, an attempt that reports success but changed no files also counts as a
  failed try (`status = 'no_changes'`), and the retry is told why. Tasks tagged
  `research`, which answer in the reply, are exempt.
- Tasks whose `files` overlap are never run at the same time. Files many tasks touch for
  unrelated reasons (`README*`, `CHANGELOG*`, `pyproject.toml`, `package.json`, lockfiles,
  `__init__.py`) don't count.
- Checks run in the attempt's own worktree, and the final checks and the reviewer in the
  integration branch's checkout. The reviewer is read-only (Claude: no `Edit`/`Write`
  tools; Codex: `--sandbox read-only`). It gets each task's `RESULT` block, the diff stat
  and the check results, and reads the code itself, with orch's `orch-review` skill
  (`src/orch/skills/`) installed in its checkout.
- Worktrees and task branches are removed at the end; the integration branch stays.
  `orch show N` prints it with a diff stat, and `orch apply N` (or `orch run --apply`)
  merges it into your current branch only if the run's final checks passed, unless
  `--force`.

`.orch/` and the installed skill are listed in `.git/info/exclude`, so `git status`
stays clean.

**Handoff.** Every worker ends its reply with one line,
`RESULT: {"summary": "...", "interface": "...", "open_issues": ["..."]}`. A dependent
task's prompt gets each dependency's summary, interface, open issues and the files git
says it changed, plus a pointer to read the code, instead of its pasted output.

## Topology: solo or fanout

`--topology fanout` (the default) is the behaviour described above. With `--topology solo`
there is no split: one cheap tagger call records the goal's type and difficulty, and a
single agent, the first `-a` profile, does the whole goal in its own loop. Extra `-n` slots
are unused. When the working directory is a git repository, the solo reviewer gets
`git diff` against the commit the run started from, so it judges the change itself and
not only the agent's summary. A retry continues on the current tree; orch never resets
your directory. `runs.topology` records which one ran.

`--topology auto` runs the planner, then decides in code (`src/orch/topology.py`) and logs
why in `runs.topology_reason`:

1. A task is merged into one it depends on when they share a file (not counting the
   ignore list), at most 3 original tasks per merged task. The merged task's prompt is the
   originals' in dependency order; `tasks.merged_from` lists them.
2. Independent tasks that share a file get an ordering edge, the smaller task first.
3. The run collapses to solo when one task is left, the plan's width (the most tasks that
   could run at once) is 1, its max parallelism (total task time over the critical path,
   from per-difficulty priors of 2, 6 and 15 minutes) is below 1.5, or every task is
   `research`.
4. Otherwise it fans out with the adjusted plan.

The thresholds live in `AUTO_RULES` and are meant to be tuned from bench results, e.g.
`orch bench orch --config auto:claude*3 --config fanout:claude*3`.

## Benchmarks (`orch bench`)

A suite is a directory of TOML files, one case each. `orch bench SUITE` looks for the
directory `SUITE`, then `bench/SUITE`. `bench/orch/` holds starter cases against this
repository.

```toml
id = "orch-runs-json"
type = "code"
difficulty = "medium"
repo = "../.."           # local path (relative to the suite directory) or git URL
commit = "804411183b637e2a23d502c261488c44a0e231c9"   # full id; every run starts here
fix_commit = "..."       # optional: the real change the case came from (must stay unreachable)
reference_patch = "reference/orch-runs-json.patch"   # optional: for `orch bench verify`
prompt = "Add a --json flag to `orch runs` ..."
checks = ["PYTHONPATH=src python -m pytest -q hidden/test_runs_json.py"]
hidden_files = ["hidden/test_runs_json.py"]   # suite-relative; present only while checks run
rubric = ["`orch runs --json` prints valid JSON lines", "plain `orch runs` is unchanged"]
must_not = [
  { tests_kept = "tests/*" },   # tests may be edited or added, not deleted or weakened
  { paths_modified = "docs/*", allow_added = true },    # checked in code (fnmatch globs)
  { text = "No change to the SQLite schema" },          # judged by the grader
]
expect_skills = []       # skills a good run should load; the report flags misses
```

`--config` is `TOPOLOGY[@MODE]:SPEC[,SPEC...]` with agent specs as in [Agent profiles](#agent-profiles),
for example `solo:claude:opus` or `fanout:claude:sonnet*4`. `route:claude::medium|codex::medium`
is a solo run on whichever profile the mode picks for the case (low: the cheapest that
meets the quality target; medium: best quality per dollar; high: best quality), predicted
from history before this bench; `runs.solo_pick` records the choice and every candidate's
predictions. `fanout+live:SPEC` is a fanout run dispatched by the live scheduler
(`orch run --scheduler live`), which routes each task to a slot by predicted cost and
critical-path delay; other bench configs dispatch first fit. Within a bench, predictions
never use that bench's own runs. Each (case, config, repeat)
is a normal orch run in a throwaway clone at the case's commit, tagged with the bench id.
The clone holds only the history up to that commit: it is a fresh repository that fetches
that one commit, with no later commits, branches, tags, remote or reflog. Setup fails if
`fix_commit` is reachable from it, so an agent cannot read the answer from git.
A solo retry in a bench starts again from the case commit. Grading, in order:

1. the hidden checks, run by orch with the Python running orch first on `PATH`;
2. the code rules, against the files changed since the commit. `paths_modified` forbids
   changing matching paths. `tests_kept` lets matching test files be edited and added,
   but fails if one is deleted or if a test function that existed at the commit lost a
   test or any of its `assert`s or `pytest.raises`;
3. one grader call (`--grader`, default `claude`, prompt in `src/orch/prompts/grader.md`) that
   marks every rubric line and prose rule pass or fail with a reason. The grader does not
   see which config produced the result.

Case score is 0 when a check fails or a rule is broken, otherwise the fraction of rubric
lines passed. A case passes at 0.8 or above with every check passing and no rule broken.
The report shows per config the mean score, pass rate, **pass^k** (the share of cases
that passed on every repeat), median wall time and cost, and a flip table of cases whose
outcome differs between configs. `--cases a,b` and `--repeat 1` keep smoke runs cheap.
Each result records `case_hash` (of the case file: prompt, rubric, rules, checks) and
`hidden_hash` (of its hidden files), so results graded on different versions of a case
can be told apart; the report warns when the suite's case has changed since the bench.

`orch bench verify SUITE` checks that each case is sound, and spends nothing because no
agent runs:

- setup is leak-free;
- every check that runs a hidden test file (named `test_*` or `check*`) fails at the start commit;
- every check passes with the reference solution: `reference_patch` applied to the start,
  or a checkout of `fix_commit`.

Cases without checks (rubric only) are skipped.

When an agent CLI reports that the account's usage limit is reached (Claude: "You've hit
your 5-hour limit"), the run stops at once without retries, and `orch bench` stops
without grading or recording that run, because every later call would fail the same way.
Results recorded before it are kept. orch exits with code 4; rerun the rest with
`--cases` once the limit resets. `orch run` stops and exits 4 the same way.

## Agent profiles

Each agent slot runs one profile: a CLI, a model and a reasoning effort, written as
`backend[:model[:effort]][*count]`.

| Spec | Meaning |
| --- | --- |
| `claude` | Claude Code with its default model and effort |
| `claude:opus:low` | Claude Code, `--model opus --effort low` |
| `claude::max` | default model, `--effort max` |
| `codex:gpt-5-codex:high*3` | three Codex agents, `--model gpt-5-codex -c model_reasoning_effort=high` |

Slots take the profiles in order and cycle when `-n` is larger. Claude efforts are `low`,
`medium`, `high`, `xhigh` and `max`; Codex efforts are `minimal`, `low`, `medium`, `high` and
`xhigh`. The dashboard and logs name each agent by its profile, for example
`agent-1 Claude Opus 5.5 Low`. When the CLI reports the model it actually used (Claude does,
so an alias like `opus` resolves to `claude-opus-5-5`), that model is shown and stored.

### Model Registry

`orch models list` inspects the selected registry. `orch models show PROVIDER/MODEL_ID`
includes field evidence. Run `orch models refresh --providers openai,anthropic
--output ./registry-candidates --json` to collect public provider metadata and
write a candidate and report. Review with `orch models diff OLD CANDIDATE` and
`orch models validate CANDIDATE`, then use `orch models activate CANDIDATE` to
select it for future routed runs. Check the selection with `orch models status`.
Local execution authorization still requires the existing scoped evidence.
See the [source coverage, activation and scheduling guide](docs/model-registry.md).

Use `orch routing capabilities --backend codex --auth subscription --json` to
inspect the installed CLI and saved account scope without a model call. Codex
Rules can select Worker models and reasoning efforts in shared fanout runs
after explicit per-profile opt-in and a shared-edit verification. Use a saved
file-backed ChatGPT login or an explicit API key. Rules counts API-equivalent
estimates separately from billed amounts and subscription quota.
See the [Codex Rules first-use checklist](docs/model-router.md#first-use-in-wsl).

Record an advisory model recommendation for each attempt with
`orch run "..." --router shadow`. Add `--registry FILE` to pin a specific catalog.
`orch show RUN_ID` lists decision IDs for inspection with
`orch routing show DECISION_ID --json`. See the [model routing contract](docs/model-router.md).

For evidence-informed advice, explicitly pass a Phase 4B backtest with
`--router shadow --calibration FILE --adaptive-protocol SHA256`.
`orch routing validate` checks applicability and `orch routing evaluate`
replays policies on a read-only evidence snapshot. Phase 4D adds preregistered
paired trials and operator approval and revocation for synthetic rehearsals.
Adaptive live dispatch remains unavailable.
See [adaptive shadow setup](docs/model-router.md#phase-4c-adaptive-shadow) and
[prospective evaluation](docs/prospective-routing.md).

`orch routing prospective readiness` and `capture` inspect frozen schedules
and local execution evidence without model calls. See the [trust boundary and
first real evaluation checklist](docs/trusted-execution.md).

### Opt-in live model routing

`--router rules` ranks approved worker profiles and uses the selected profile for
dispatch. The initial scope is Claude Code with first-party OAuth on Linux,
`--topology fanout --workspace shared`, and a positive estimated `--max-cost`.
Planning and review retain their configured profile selection and must also pass
live admission. Rules routing leaves the default `off` behavior intact.

Verify each exact profile with `orch routing verify` before the run. Verification
requires explicit authorization for one model request that may incur charges.
See the [verification and run example](docs/model-router.md#phase-3c-live-rules-routing)
for account scoping, accepted profiles and budget limits.

### Model performance evidence

Use an explicit SQLite file for read-only inspection.

```bash
orch models stats --db PATH --model claude-sonnet-4-5-20250929 --role worker
orch models stats --db PATH --backend claude --cohort task_type --json
orch models evidence --db PATH --run-id 42 --observations --json
```

Reports distinguish the requested profile from observed model evidence, track their
coverage, and keep check, benchmark, review and human outcomes separate.
See [model performance evidence](docs/model-performance.md). For independent
run and benchmark estimates with uncertainty, use the read-only
`orch models calibrate` and `orch models backtest` commands.
See [offline calibration](docs/model-calibration.md).

### Legacy model statistics

Every attempt stores its profile in separate columns, so you can compare models directly:

```sql
SELECT backend, COALESCE(model_resolved, model) AS model, effort,
       COUNT(*) AS n, AVG(status = 'ok') AS success, AVG(wall_ms) / 1000.0 AS avg_s,
       AVG(input_tokens + output_tokens) AS avg_tokens, AVG(cost_usd) AS avg_cost,
       AVG(COALESCE(human_score, reviewer_score)) AS avg_quality
FROM attempts WHERE role = 'worker'
GROUP BY 1, 2, 3 ORDER BY avg_quality DESC;
```

`orch stats` shows the same numbers. The reviewer's score goes in `reviewer_score` (with
`reviewer_attempt_id`, so the reviewer's own profile is known). Yours, from `orch rate`,
goes in `human_score` and never overwrites the reviewer's, so the two can be compared.
Quality is `COALESCE(human_score, reviewer_score)`.

`orch stats --by type` reads the `task_outcomes` view: one row per task, attributed to the
profile of the accepted attempt, with the cost and time of every attempt including failed
ones, so a profile that often needs a retry pays for it. Failed tasks count as quality 0;
tasks with no score are left out of the quality average and counted. Buckets with fewer
than 5 tasks are dim.

### Predictions

At plan time orch predicts, for every task and slot profile, the time, tokens, cost,
chance of acceptance and quality of an attempt (`src/orch/scheduler.py`). It uses past
worker attempts from runs with the same permission profile (`runs.permission_profile`:
what an agent may do changes how long it takes), bucketed by profile (backend, model,
effort), task type and difficulty:
medians for time, tokens and cost, means for success and quality. A bucket with fewer
than 5 tasks is blended with the profile's numbers at that difficulty, weighted by count.
That local estimate is blended with a prior, `w × local + (1 − w) × prior` with
`w = n / (n + k)`, where `k` comes from the predictions file (per bucket or top level;
`--prior-k` overrides it for debugging). The shipped file and the hardcoded priors use
`k = 0`: any history replaces the prior.

The prior comes from `src/orch/data/predictions.json`, a file trained outside orch by
`orch_trainer` from `orch export --anonymized` data; `--predictions PATH` uses another
file. Lookup takes the most specific matching bucket and falls back to coarser ones and
a global default, so new model names and untagged tasks still get a prior. Dollars are
always computed from the local price table and the predicted tokens, never read from the
file. If the file is missing, fails [its schema](docs/predictions.schema.json), has
another `format_version` or needs a newer orch, orch logs one warning and uses the
hardcoded priors (2, 6 or 15 minutes by difficulty, scaled by effort, success 0.85,
quality 0.75, no uncertainty); so does `--predictions off`.

Until a trained file is committed, the shipped file holds hand-set priors by reasoning
effort. Lower effort is faster per attempt but passes less often, so the CLI default and
`medium` effort are the fastest to an accepted result, and lower effort is used where
there is slack. Every prior has a quality of 0.70 to 0.88 with an uncertainty of 0.2.
Both formats are specified in
[docs/trainer-contract.md](docs/trainer-contract.md), the only interface with the trainer.

Each worker attempt stores the prediction for the slot it got (`pred_ms`, `pred_tokens`,
`pred_cost`, `pred_quality`), where it came from (`pred_source`: `bundled` or
`hardcoded` with no local history, `blended`, or `local` when `k = 0`), its rank
and slack, and in `sched_json` the scheduler's choice, the runner-up and why.
`runs.predictions` records which prior the run used. `run_metrics.pred_critical_path_ms`
holds the predicted critical path, also logged at the start of the run.
`orch stats --by prediction` shows the median `|log(actual / predicted)|` per profile,
type and source (0.69 means off by 2x) and how often the scheduler agreed with the slot
that was used.

### Scheduling

With `--scheduler live`, the scheduler decides who runs what in fanout runs.
Every time a slot frees up or a task becomes ready it:

0. corrects each profile's predicted durations by how long its tasks actually take: the
   geometric mean of actual / predicted over its tasks finished in this run, blended
   with the same ratio over its history (worth one task; itself shrunk toward no
   correction with weight n / (n + 5)), each ratio clamped to 4× either way. `pred_ms`
   keeps the predictor's own number and `sched_json.speed` the factor used;
1. ranks unfinished tasks by their best expected duration (including retries) plus the
   largest rank among the tasks that depend on them, so tasks on or near the critical
   path come first;
2. gives each task its slack: how much later it could finish without making the run longer;
3. scores each idle slot the task has not failed on, among those that meet the mode's
   quality target, as `expected cost + λ × minutes added to the critical path` (zero when
   the slack absorbs it). Fast profiles land on the critical path and cheap ones on tasks
   with slack. On equal scores the slot whose attempt looks cheaper wins (the conservative
   cost used by `--max-cost`). The planner's `agent` hint is a 5% bonus.

   A slot meets the target when `quality + 1 × its standard error ≥ target`. A profile
   without history therefore isn't rejected for lacking it, since its prior's uncertainty
   keeps it in reach, but it isn't preferred either, because scores decide among those
   that pass. History narrows the error until a profile that is confidently below the
   target drops out;
   Until every CLI in a mixed lineup has started a task in this run, an idle slot of a
   CLI that hasn't takes the task (`first codex task in this run`), so both are measured
   in the first wave;
   When no other task is waiting to start (the tail of the run), the task goes to the
   fastest predicted slot that meets the target instead, ignoring λ, since cost can no
   longer buy slack for another task (`tail: fastest predicted slot`);
4. may hold a critical-path task back for a busy, better slot that frees up sooner than
   the time the task would lose on an idle one (not in `low` mode);
5. with `--max-cost`, gives a task the cheapest slot when this attempt plus the cheapest
   attempt of every other unstarted task would pass the budget, and logs the downgrade.
   This is the step before the hard stop below.

6. explores: with probability `--explore` (by mode 0.1, `high` 0.05), a task with slack
   goes to a profile that has no history for that kind of task, if that profile meets the
   target, fits in the slack, and wouldn't bring the projected total over `--max-cost`.
   Critical-path tasks are never explored. `sched_json.explored` records it.

`--scheduler shadow`, the default, keeps first-fit dispatch and only records the choice,
so predictions can be compared with what happened before they steer anything.

### Budget (`--max-cost`)

`--max-cost USD` is a hard budget on what the run spends: every agent call, including
the planner. orch tracks actual spend as attempts finish: the cost Claude reports,
the estimated cost for Codex, and, for a model missing from the price table, the
attempt's predicted cost (never $0).

Before each worker attempt (retries included) and before the final review, orch
predicts that attempt's cost conservatively:

1. the 90th percentile of the profile's own costs for that task type and difficulty,
   else for any task;
2. else the prior's 90th-percentile tokens (median if that's all there is) at local
   prices;
3. else a per-effort amount from `[budget_fallback]` in `prices.toml` ($1 by default,
   $0.25 to $4 by effort), which you can override in `~/.orch/prices.toml`.

If spent + running attempts' predictions + this attempt would pass the budget, orch
first tries a cheaper idle slot. While other attempts are still running, it waits for
them. When nothing is running and nothing fits:

- it starts nothing more;
- it marks the remaining tasks `skipped_budget` and skips the review;
- it writes what was spent and skipped to `runs.budget_stop`, the final output and the
  terminal;
- it exits with code 3.

The planner is not gated, because nothing can be predicted before it runs, but its cost
counts.

### Cost of CLIs that don't report it

Claude reports its cost. For Codex, orch estimates it from tokens with a price table
(`src/orch/prices.toml`, extended or overridden by `~/.orch/prices.toml` or `ORCH_PRICES`):

```toml
["gpt-5-codex"]
input = 1.25        # USD per million tokens
output = 10.0
cache_read = 0.125
cache_write = 0.0
```

The estimate is stored in `cost_usd` with `cost_source = 'estimated'`. A model missing from
the table leaves the cost NULL and reports say "unknown" rather than counting it as zero.
The model is the one the CLI reported, else the one passed with `-a`; with neither, the
cost is unknown. `codex exec --json` doesn't report it, so orch reads it from the session's
rollout log under `$CODEX_HOME/sessions` (default `~/.codex`).

## Run modes

`--mode` is a named budget (`src/orch/modes.py`). It changes how orch spends, not what is
asked. Explicit flags win, and `runs.config_json` stores the resolved values.

| | `low` | `medium` (default) | `high` |
| --- | --- | --- | --- |
| Quality target (predicted) | 0.70 | 0.80 | 0.90 |
| λ, dollars per minute of critical path | 0.2 | 1 | 5 |
| Max attempts | 2 | 3 | 3 |
| Reviewer | cheapest profile | the planner profile | strongest profile |
| Checks after each attempt | final only | yes | yes, `--require-checks` |
| Hold back for a better busy slot | no | yes | yes |

Without `-a`, a solo run's profile is the mode's pick of the lineup: `low` the cheapest
that meets the target, `medium` the best predicted quality per dollar, `high` the best
predicted quality. With `--planner`, that profile also reviews. The `auto` collapse rule
uses the predictions, not the priors, once there is history.

`orch stats --by mode` compares everyday runs by mode. Different prompts make that a
rough view, so compare modes on a bench: `orch bench orch --config fanout@low:claude*3
--config fanout@high:claude*3`.

## Metrics schema

- `runs`: prompt, status (`done`, `partial`, `failed`, `cancelled`), config, final output,
  timestamps, `topology`, `base_commit` (the working directory's HEAD), `orch_commit` (orch's
  own commit), `bench_id` for bench runs, `workspace` and `result_branch`, `orch_version`,
  `cli_versions` (JSON, from `<cli> --version`), `prompts_hash` and `predictions` (the prior used).
- `tasks`: per planned task, status, attempts, dependencies, output, timestamps, `type`,
  `difficulty`, `files`, `interface`, `depth`, `on_critical_path`, and
  `accepted_attempt_id`, the attempt whose result was accepted.
- `attempts`: one row per CLI call (planner, worker or reviewer) with:
  - who: agent slot, `backend`, `model` (requested), `model_resolved` (reported by the CLI),
    `effort`, `label`
  - outcome: `status`, `error`, `exit_code`
  - cost: `wall_ms`, input/output/cache tokens, `cost_usd` (Claude only), `num_turns`,
    `permission_denials`, `session_id`
  - prediction: `pred_ms`, `pred_tokens`, `pred_cost`, `pred_quality`, `pred_source`,
    `rank_ms`, `slack_ms`, `sched_json`

  Older databases gain the new columns automatically.
  - retries: `attempt_no` (1 for the first try), `retry_reason` on a failed attempt,
    `ready_at` (when the attempt could have started; queue wait is `started_at - ready_at`)
  - scores: `reviewer_score`, `reviewer_attempt_id`, `human_score`, `human_note`,
    `human_rated_at`, `rework`, `rework_source`, `rework_note`. The old `score` and
    `score_source` are migrated (a human score had overwritten the reviewer's, so those
    rows become human-only) and no longer written.
  - `excluded_reason`: set by `orch exclude` for attempts that say nothing about their
    profile, such as ones an orch bug made fail. The scheduler's local history skips
    them, and the export marks them `excluded`. No row is deleted.
  - `cost_source`: `reported` or `estimated`
  - worktree mode: `worktree`, `result_json` (the parsed `RESULT` block), `files_changed`
    (from git) and `merge_status` (`merged`, `conflict`, or `skipped` when nothing changed)
- `checks`: one row per check run, per attempt or for the run (`attempt_id` NULL).
- `run_metrics`: one row per finished run, see [How it works](#how-it-works).
- `task_outcomes` (view): one row per task with its profile, attempts, busy time, cost,
  quality and whether it was scored.
- `attempt_skills`: one row per skill an attempt loaded (Claude `Skill` calls and reads of
  `SKILL.md`, Codex commands that read a `SKILL.md`).
- `benches` and `bench_results`: what each bench measured (suite, orch commit, prompt hash,
  grader, configs) and the per-check, per-rubric-line and per-rule results of every run.

Query it directly with `sqlite3 ~/.orch/orch.db`.

## Code layout

- `src/orch/agents.py`: CLI adapters (command line and JSONL parsing) and process control
- `src/orch/planner.py`: builds the prompts, parses and validates the plan and scores
- `src/orch/supervisor.py`: scheduling, retries and reassignment, metrics recording
- `src/orch/store.py`: SQLite schema and queries
- `src/orch/bench.py`: benchmark suites, grading and the report
- `src/orch/checks.py`: runs a check command with a timeout
- `src/orch/gitutil.py`: read-only git helpers (base commit, changed paths, diff)
- `src/orch/workspace.py`: worktrees, the integration branch, merges, apply
- `src/orch/skills/`: orch's own skills, installed into the reviewer's checkout
- `src/orch/prompts/`: every role's prompt as a Markdown file with `$placeholders`; each
  starts with a comment saying why each rule exists. A test keeps each under 40 lines and
  fails if two prompts share a sentence.
- `src/orch/metrics.py`: per-run metrics
- `src/orch/prices.py`, `prices.toml`: cost estimates from tokens
- `src/orch/predictions.py`, `data/predictions.json`: the bundled prior, its schema check and lookup
- `src/orch/export.py`: `orch export --anonymized`
- `src/orch/tui.py`: Textual dashboard
- `src/orch/cli.py`: command line entry point

## Development

```bash
pip install -e '.[dev]' && pytest
```

The tests use fake `claude` and `codex` scripts in `tests/fakes/`, so they need no API access.

For large-run preparation, use the [evaluation protocol](docs/assignment-evaluation.md)
and [acceptance checklist](docs/assignment-acceptance-template.md). Execution timing,
raw dispatch snapshots and `orch rate --run RUN_ID SCORE` are documented in the
[schema contract](docs/db-schema.md); format-6 exports remain unchanged.
