# Phase 4A model performance evidence

Phase 4A adds read-only inspection of executions recorded by Orch. The scheduler,
predictor, ranking, budget admission and export format 6 continue to use their existing
contracts. The routing policy does not consume these reports.

## Inspect evidence

```bash
orch models stats --db PATH --model claude-sonnet-4-5-20250929 --role worker
orch models stats --db PATH --backend codex --cohort task_type --json
orch models evidence --db PATH --requested-model sonnet --json
orch models evidence --db PATH --run-id 42 --json --observations
```

Both commands require an explicit existing database path and use a SQLite read-only
connection. They accept Schema v4, including v4 databases created before Phase 4A.
Other schema versions return an error without migration. A report's queries use one
SQLite read transaction. Registry-only commands continue to work offline without a
database. Use `orch models evidence --help` for filters. `--model` selects exact
observed IDs and `--requested-model` selects configured IDs, including aliases.
`--since` is inclusive and `--until` is exclusive, in UTC Unix seconds, on
attempt start time. `--observations` adds per-invocation records and associated
run records to the JSON report.

Python callers can use `orch.evidence.report(store, EvidenceFilters(...), level="exact",
observations=False)`. The report ABI has JSON `format_version: 1`. Store queries
project evidence fields and filter rows in SQLite before building cohorts. Reports
omit prompts, commands, outputs, paths, session and account IDs, raw configuration,
rating notes and raw credentials. Check protocol and benchmark case identities use
digests. Registry and routing IDs refer to the original local records.

## Observation semantics

| Evidence | Interpretation |
| --- | --- |
| Requested profile | The requested backend, model and effort on the attempt. A null requested model or effort represents the CLI default. |
| Observed model | Claude assistant messages and positive per-model result usage, or Codex completed-turn metadata and typed records in a matching local rollout with execution evidence. Claude init and Codex thread configuration alone are insufficient to establish execution identity. Conflicting observed models are represented by null plus a conflict flag. |
| Model version and effort | Captured when an execution event carries them. Recognized date-stamped Claude and Codex IDs can identify a snapshot through the ID itself while the separate version field remains null. An unversioned ID is potentially a moving alias and belongs to a descriptive cohort. |
| Execution environment | Requested and executed backend, observed or probed CLI version and source, run and invocation workspace, role and subrole, permission profile, read-only flag, and tool or CLI override presence. Conflicting CLI versions are unknown. |
| Historical rows | Legacy resolved model stays visible as legacy evidence when the row lacks the new facts. Positive legacy token counters are partial. Historical zero token defaults cannot establish that zero was reported. Historical estimates stay visible as legacy estimates with unknown rate basis. No history is repaired from today's Registry or prices. |
| Usage | `complete` means the terminal stream establishes the backend's core token dimensions. `partial` covers incomplete results, nonterminal snapshots and incomplete invocations. `missing` means no usable counters. `ambiguous` covers conflicting or inconsistent accounting. Rollout usage carries an explicit fallback flag. |
| Token basis | Claude input excludes cache read and write tokens. Codex input already includes cache, and its reasoning tokens are an output subset. Reported and calculated totals are distinct. Optional dimensions include reasoning, tool tokens, server tool requests and cache write TTLs. Optional unknowns stay null, reported zeros stay zero, and known subtotals across incomplete turns remain separate from invocation totals. Cohort usage subtotals carry per-dimension coverage and omit ambiguous counters. |
| Event accounting | Codex cumulative snapshots replace prior snapshots. Completed turns with the same identity count once. A replay leaves unrelated pending turns open. Conflicting repeats and indistinguishable duplicate unkeyed turns are ambiguous. Claude terminal results supersede deduplicated assistant usage. Codex rollout fallback is scoped to the matching session and disabled with custom CLI arguments that may resume or alter the session. |
| CLI duration | From immediately before launch through subprocess cleanup using the existing monotonic boundary. Spawn failures have no duration. Timeouts, stalls, cancellations and signal termination have censored duration when a boundary was recorded. |
| Queue, worker span and retry | Ready-to-dispatch wait is separate from the worker span (including setup, checks, merge and release). Worker span minus CLI time is reported as an overhead measurement that includes setup. The retry gap is previous worker finish to next dispatch and includes retry queue wait. |
| Review and run duration | Review phase wall time and reviewer subprocess time are separate. Checks report subprocess duration. Run makespan is the execution phase boundary and end-to-end time is run creation through finalization. Concurrent worker spans can overlap. |
| Outcome | Subprocess completion and CLI success differ from task disposition and acceptance. Attempt checks are attributable in isolated worktrees with zero competing attempts. Shared-workspace checks stay visible with uncertain attribution. |
| Verification and ratings | Run-level verification combines terminal run status with configured final checks or an independent benchmark result. A benchmark run requires its own evaluation for a verified pass. An observed failure overrides a pass from the other source. A timed-out or signal-terminated check supplies censored timing and no verdict. Benchmark results carry case and hidden-file digests, grader profile and prompt provenance. Reviewer rework is an explicit negative review signal. Positive reviewer acceptance and human approval are unavailable in the existing contracts. Reviewer and human scores remain separate. |

## Cost coverage

Money uses Decimal and JSON strings, in the original currency. Rates record their
basis, unit, covered components and effective date when known. The CLI-reported
amount is the CLI's own execution cost measure. The token-derived estimate uses the
effective Orch table entry for the observed identity, captured at execution when
the legacy estimator loaded the table. The API list-price estimate uses a uniquely
applicable schedule from the run's pinned Registry for the observed identity and
version. Its schedule scope is referenced by digest. An unknown date remains unknown.
Provider schedules with unresolved platform, tier or version are unavailable.

Cached input is deducted from Codex input before applying fresh-input rates when
the included cache counts are known. Missing units and missing rates for nonzero
units leave null components. Estimates cover text tokens. Unpriced tool activity, unaccounted reported tokens, mixed cache-write TTLs with only a single write rate, and usage observed on an incomplete stream make a quote partial.
Historical estimated amounts may have allowed implied zeros and requested model
fallback. They appear as legacy values outside supported subtotals.

Reports keep each basis visible. For coverage and subtotals they select one amount
per attempt, preferring a complete quote and then using billed, CLI-reported,
token-derived and API list-price precedence. A partial quote contributes only its
known components. Missing, partial and complete counts accompany every subtotal.
An API-equivalent estimate is a price comparison. Actual billed cost remains null
because Orch does not have verified billing evidence. Admission with `--max-cost`
uses estimates and gives no provider billing guarantee.

Associated run cost includes all in-scope execution attempts regardless of the
invocation filter, including planner, worker retries and review. It also shows
totals excluding review. An unfinished run has incomplete run cost even when every
recorded attempt has known cost. Historical CLI amounts from interrupted attempts
contribute as partial cost. Benchmark grader calls are evaluation overhead and can be
inspected by role. Cost per verified success uses costs from all labeled runs,
including failures, divided by labeled successes. It requires complete cost
evidence on every labeled run. It describes the labeled subset in each currency
and keeps reported and estimated contributions separate.

## Cohorts and statistics

- `exact` retains backend, observed ID and version basis, requested model and
  effort, observed effort, invocation role, task type, difficulty, size,
  environment, execution prompt protocol and verification protocol.
- `task_type` relaxes difficulty and size.
- `role` also relaxes task type. Broader levels retain the model, effort,
  environment and protocol boundaries. Reports list the relaxed dimensions.

The verification protocol includes the configured checks, baseline code revision
when available, check policy, timeout, and benchmark case/evaluator provenance.
The selected time window is applied to every cohort. Each cohort reports its
observed time span. Descriptive cohorts with uncertain identity or execution
context remain visible. Comparison candidates require known execution context,
aligned worker scope and run verification provenance. A run is aligned only
when all of its workers are represented in the cohort and use one worker profile.
The associated run metrics can include other models and roles and may appear in
multiple cohorts. They cannot be added across cohorts to count unique runs.

Rates report positive, known and unknown counts. Quantiles use the nearest rank
without interpolation, including p50, p90 and p95. Timing distributions use only
measured, uncensored values and expose excluded counts. Attempt statistics use
invocations, run statistics use distinct run IDs and case counts use distinct
suite/case identities across repeats. The label `independent_run_count` means
distinct runs. Multiple workers or retries in one run and repeated cases do not
increase the count of independent run or case units. No confidence intervals or
universal quality score are computed. One observed run, or one repeatedly used
benchmark case, is sparse for comparison. Phase 4B owns calibration thresholds.

## Evidence-quality codes

Counts are reported at attempt, run/case or whole-report scope.

| Codes | What they identify |
| --- | --- |
| `missing_observed_model`, `conflicting_observed_models`, `conflicting_model_versions`, `unversioned_model_identity`, `possible_moving_alias`, `requested_observed_model_difference`, `model_identity_from_rollout`, `legacy_provenance_incomplete` | Missing, conflicting, moving or weaker identity evidence, and requested/observed differences. |
| `unknown_observed_effort`, `conflicting_observed_efforts`, `unknown_or_conflicting_cli_version`, `unknown_task_context`, `unverified_execution_environment`, `non_comparable_execution_environments` | Incomplete or differing execution conditions. |
| `tokens_missing`, `tokens_partial`, `tokens_ambiguous`, `tokens_from_fallback_logs` | Usage coverage and fallback provenance. |
| `verified_billing_unavailable`, `unknown_cost`, `estimated_cost`, `incomplete_cost_components`, `conflicting_cli_reported_cost` | Cost basis and coverage exceptions. |
| `subprocess_not_started`, `subprocess_duration_missing`, `subprocess_duration_censored`, `incomplete_run_duration` | Missing or interrupted timing boundaries. |
| `missing_independent_evaluation`, `incomplete_evaluation_provenance`, `uncertain_check_attribution`, `operator_excluded_attempt` | Outcome evidence unavailable or insufficiently attributable. |
| `insufficient_independent_samples`, `correlated_attempts_in_run`, `mixed_worker_profiles_in_run`, `repeated_benchmark_cases` | Sparse, mixed-profile or correlated observations. |

Standalone routing verification uses its existing attestation flow and does not
create an execution attempt. Model/version and effort observations remain
backend-dependent. Off and shadow executions expose the recorded CLI permission
policy and override presence; those observations do not fully attest external
CLI configuration or account conditions.

## Query latency

Reproduce with `python tests/benchmark_evidence.py --runs 500 5000 --repeats 7`.
It uses synthetic Schema v4 databases with eight attempts per run, 40 model IDs,
and legacy rows in one fifth of the runs. The timed operation builds the full
in-memory summary before JSON serialization. The selective query filters by
backend and exact observed model. One warm-up precedes seven timed samples.

Measured locally on WSL2 on a Ryzen 7 7840H with Python 3.13.18 and SQLite 3.53.1.
The comparison uses the initial implementation (`e5246e3`) and optimization commit (`42f47e4`).

| Database runs | Database attempts | Query | Matched attempts / runs | Before p50 / p90 (ms) | After p50 / p90 (ms) |
| --- | --- | --- | --- | --- | --- |
| 500 | 4,000 | All cohorts | 4,000 / 500 | 509.8 / 533.6 | 496.9 / 560.7 |
| 500 | 4,000 | Exact observed model | 72 / 72 | 74.2 / 82.9 | 61.7 / 73.2 |
| 5,000 | 40,000 | All cohorts | 40,000 / 5,000 | 6,113.8 / 6,422.8 | 5,885.6 / 5,933.3 |
| 5,000 | 40,000 | Exact observed model | 750 / 750 | 810.8 / 875.1 | 676.1 / 685.2 |

The baseline 40,000-attempt profile spent about 0.53 seconds of 6.36 seconds in
SQLite execution and row fetching. The main attempt query took about 0.49
seconds and used the existing run index. The exact-model selector used the
backend prefix of the profile index and a temporary distinct-run B-tree. Check
and benchmark rows were scanned once. In Python, observation construction
dominated, followed by cohort aggregation. The audited version normalizes
shared run context once and skips full observation construction for
filtered-out attempts. The largest gain is for exact-model queries. Unfiltered
reports still build every observation and calculate exact distributions at
their respective scopes. If all-history latency becomes a requirement,
streaming or a different aggregation plan should be evaluated separately.

Phase 4B can consume the typed filter and report API, using aligned run and
benchmark case units, explicit coverage, review-inclusive cost and censored
timing. Calibrate against independently verified data with matched cases and
protocols. Keep rate bases separate when defining total expected cost or
promotion criteria.

Phase 4B adds [offline calibration and chronological backtesting](model-calibration.md) over this evidence.
