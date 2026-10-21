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
orch run "..." --backend mixed         # alternate claude and codex across retries
orch run - --no-tui < goal.txt         # plain log output, prompt from stdin
orch runs                              # recent runs with tokens and cost
orch show 4                            # tasks, every agent attempt, final output
orch stats --run 4                     # per backend/role and per agent metrics
```

Agents run in the current directory (or `-C DIR`). The planner is told to give parallel
tasks disjoint files; use a git branch or a scratch copy for anything you care about.

| Option | Default | Meaning |
| --- | --- | --- |
| `-n, --agents` | 10 | parallel agents (1 to 10) |
| `-b, --backend` | claude | `claude`, `codex` or `mixed` for workers |
| `--planner` | claude | CLI used for planning and review |
| `--max-attempts` | 3 | tries per task before it is marked failed |
| `--timeout` | 900 | seconds per attempt |
| `--stall-timeout` | 300 | seconds without output before an agent is treated as stalled |
| `--max-tasks` | 20 | upper bound on planned tasks |
| `--model` | | model passed to the CLI |
| `--no-review` | | skip the final review pass |
| `--db` | `~/.orch/orch.db` | SQLite file (also `ORCH_DB`) |

Environment overrides: `ORCH_CLAUDE_BIN`, `ORCH_CODEX_BIN`, and the extra flags passed to
each CLI, `ORCH_CLAUDE_ARGS` (default `--permission-mode acceptEdits`) and
`ORCH_CODEX_ARGS` (default `--full-auto --skip-git-repo-check`). Agents can only do what
those permission flags allow; for example, with the default Claude flags they can edit
files but shell commands need approval and are refused in `-p` mode.

## How it works

1. **Plan.** One planner call returns JSON tasks with optional `depends_on` and preferred
   `agent`. Bad JSON is retried once, then the whole goal runs as a single task.
2. **Schedule.** Tasks whose dependencies are done go to idle agent slots, at most `-n` at
   a time. Dependent tasks receive their dependencies' output in their prompt.
3. **Supervise.** Each attempt has a total timeout and a stall timeout. A failed, timed-out
   or stalled attempt is retried on a *different* agent slot, rotating to the other CLI in
   `mixed` mode, with the previous error in the prompt. After `--max-attempts` the task is
   failed and its dependents are skipped.
4. **Review.** A reviewer call checks the results and writes the final answer.

## Metrics schema

- `runs`: prompt, status (`done`, `partial`, `failed`, `cancelled`), config, final output, timestamps.
- `tasks`: per planned task, status, attempts, dependencies, output, timestamps.
- `attempts`: one row per CLI call (planner, worker or reviewer) with agent slot, backend,
  status, `wall_ms`, input/output/cache tokens, `cost_usd` (Claude only), exit code,
  session id and error.

Query it directly with `sqlite3 ~/.orch/orch.db`.

## Code layout

- `src/orch/agents.py`: CLI adapters (command line and JSONL parsing) and process control
- `src/orch/planner.py`: planner, worker and reviewer prompts and plan validation
- `src/orch/supervisor.py`: scheduling, retries and reassignment, metrics recording
- `src/orch/store.py`: SQLite schema and queries
- `src/orch/tui.py`: Textual dashboard
- `src/orch/cli.py`: command line entry point

## Development

```bash
pip install -e '.[dev]' && pytest
```

The tests use fake `claude` and `codex` scripts in `tests/fakes/`, so they need no API access.
