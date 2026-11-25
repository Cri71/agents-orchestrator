# Phase 4B offline calibration

Calibration reads an explicit Schema v4 database through the Phase 4A execution
evidence projection. It uses one read transaction before fitting any cohorts.
The database is opened read-only and an older schema returns an error. The
command writes a separate, new JSON artifact. Phase 4C can explicitly consume
a qualifying backtest in adaptive shadow and offline policy replay.

## Run calibration or backtesting

```bash
orch models calibrate --db PATH --cutoff 2026-11-01 --output calibration.json
orch models backtest --db PATH --cutoff 2026-11-01 --until 2026-12-01 \
  --benchmark-pool --output backtest.json
orch models calibration show backtest.json --json
```

Time arguments are UTC dates at midnight. A training run must start and have its
run finish, attempts, checks and benchmark result available strictly before the
cutoff. A holdout run starts on or after the cutoff, with the same availability
requirement strictly before `--until`. Runs outside the completion and
availability boundaries are counted as excluded. When a late event prevents
reconstruction of a run as of the cutoff, the whole run is excluded. `--since`
optionally restricts the training history. Both commands can filter by backend,
exact observed model, task type, or role. The default role is worker. Thresholds
can be changed with CLI flags. Record the policy before looking at holdout data. The empirical estimator uses one training window with fixed methods and has no tuning split. The later window supplies evaluation only.

To exercise the CLI with a **synthetic** database, use a new file in a disposable
directory.

```bash
python tests/benchmark_calibration.py --runs 500 --repeats 1 --database /tmp/orch-synthetic.db
orch models backtest --db /tmp/orch-synthetic.db --data-kind synthetic \
  --cutoff 1970-01-02 --until 1970-01-03 --output /tmp/orch-synthetic-backtest.json
orch models calibration show /tmp/orch-synthetic-backtest.json
```

The benchmark database has fabricated CLI amounts and check results for testing.
Its outputs describe that fixture only. Real data can also produce an
`insufficient_independent_samples` or `insufficient_holdout_data` result.

## Cohorts and sample units

`exact` retains Phase 4A dimensions, including observed model/version, requested
and observed effort, CLI version, invocation role, workload tags, permissions,
workspace, tool override presence and verification protocol. `task_type` relaxes
size and difficulty. `role` also relaxes task type. The artifact lists every
relaxed dimension. For run-level results, the cohort additionally holds fixed
the recorded orchestration revision, slot count, scheduler, exploration rate,
plan and retry limits, ranking configuration, budget configuration, reset
behavior, review and planner/reviewer configuration.
Unknown dimensions and moving aliases remain visible in descriptive strata.

The sample unit is one finalized run whose worker attempts all belong to the
same cohort. A mixed-model run, partially selected worker set, or fanout run
spread across multiple workload strata contributes descriptive attempt evidence.
A benchmark contributes the earliest eligible run per cohort and case family,
regardless of its outcome or whether its label is missing. Case families link
records sharing a suite/case identity or an exact case file hash transitively.
Case linkage uses benchmark metadata across models and outside the selected
training window. Training families are frozen from metadata available before
the cutoff. Metadata available before the holdout deadline can veto previously
seen families, including links learned late, while training units stay frozen. New IDs with changed content can evade
this linkage because v4 lacks an authoritative case-family ID. Operational runs
have no safe workload-family identifier.

Exact benchmark protocol includes case identity, version and evaluator code revision. The explicit
`--benchmark-pool` option holds suite, benchmark code revision, evaluator
execution, grader profile and prompt version fixed while relaxing the case
identity in the protocol. Original Phase 4A protocol counts are retained.
Pairwise analysis still requires the *same* case version, hidden-file fingerprint
and exact workload tags in both groups. Reported comparison conditions require
the same backend, effort and execution environment. Run IDs and case size are
counts of distinct units, and neither retries nor fanout tasks inflate them.

Historical routing is observational. The report warns about selection bias and
requires matched benchmark support for comparative claims. No propensity weights
are computed from routing records. Unobserved configuration and case assignment
can still confound a matched difference.

## Estimators and readiness

- **Verification probability** is the observed verified-success proportion among
  independent labeled units, with a two-sided Wilson score interval. Unlabeled
  units stay in coverage counts. Separately reported outcomes include execution,
  check passes, task acceptance, retries, timeouts and cancellations. Orch records
  reviewer rework as a negative signal and lacks a positive acceptance protocol.
- **Timing** uses nearest-rank p50, p90 and p95. Dvoretzky–Kiefer–Wolfowitz
  simultaneous CDF bands are inverted for run or case units, with null endpoints
  when the sample cannot establish a bound. Attempt distributions across all
  workers are descriptive. Censored and missing durations are counted and excluded
  from quantiles. Measured quantiles describe the measured subset. No
  censoring-adjusted tail or throughput forecast is produced.
- **Costs** are Decimal strings in their original currencies. Each report keeps
  CLI-reported, token-derived, API list and billed bases separate. Subtotals
  include known components with coverage. Complete run distributions require
  every in-scope invocation to have complete evidence for the same basis and
  currency. Workers, finite retries, planner and optionally reviewer costs are
  counted once per run. The grader is evaluation overhead. Cost per verified
  success uses total cost across all paired labeled runs, including failures,
  divided by verified successes. It is suppressed if any labeled unit lacks that
  complete basis. A delta-method interval is available with at least the
  configured minimum units and at least five successes and five failures.
  Verified billed cost has no source in Schema v4.
- **Comparisons** use the paired difference in matched case success and a
  conservative two-sided Hoeffding interval for differences in `[-1, 1]`.
  Intervals assume independent sampling units from a stable target population.
  Reports do not apply multiple-comparison correction or infer causal effects.

The default research gates are 20 labeled units, 80% label coverage, 80% matched
overlap (matched labeled families divided by the union of observed case
families), 95% confidence, and a Wilson interval at most 0.4 wide. Both matched sides must also meet the Wilson width limit. The paired
interval width is limited to twice that value because the difference has twice
the probability range. Counts alone are insufficient.

| State | Rule |
| --- | --- |
| `insufficient_evidence` | Fewer labeled training units than the declared minimum. |
| `descriptive_only` | Counts permit a description, with incomplete provenance, imprecision, or without an eligible matched comparison. |
| `comparison_eligible` | Both cohorts meet the label, provenance and precision gates, with common run conditions and adequate overlap and precision on matched cases. |
| `calibration_validated` | An eligible comparison also meets the gates on fresh prospective-in-time cases. On the matched holdout cases, the frozen training forecast's absolute frequency gap is within the declared tolerance (0.15 by default) and its Brier score is at most the fixed 0.5 baseline's Brier score. |

Readiness refers to verification forecasts and the policy in the artifact.
Time and cost retain separate coverage and uncertainty. Sensitivity to label
missingness, selection and changes over time is outside these intervals.

Statistical references are the [NIST Wilson score interval](https://www.itl.nist.gov/div898/handbook/prc/section2/prc241.htm)
and [Massart's DKW bound](https://doi.org/10.1214/aop/1176990746).

## Frozen Predictor diagnostics

The first worker attempt of each independent unit supplies the dispatch-time
prediction. Duration compares frozen `pred_ms` with measured subprocess
milliseconds. Cost compares `pred_cost` with complete CLI-reported USD amounts.
Acceptance compares `pred_success` with the final accepted-attempt link. It is
separate from the calibrated independent verification probability. The original
Predictor can use a bundled prior or local history. Its original training split
cannot be reconstructed for every historical row. The baseline is the forecast
as deployed at each dispatch. Its local history can include earlier holdout runs.
A bundle with a recorded generation date after dispatch is excluded from baseline
scoring. Unknown or invalid recorded source provenance and invalid recorded
bundle timestamps also exclude the forecast. The analysis records available
source and bundle revisions and uses the frozen values.

Report MAE, median absolute error, and signed prediction-minus-observation bias
for numeric targets. For acceptance and verification, report Brier and five
fixed equal-width reliability bins. Backtesting compares the fitted pre-cutoff
medians or acceptance prevalence with the frozen Predictor on identical rows,
and with declared fixed baselines. A completed historical task with a missing
accepted-attempt link contributes no acceptance label. Mean error intervals use a
normal approximation for at least 20 independent observations with measured
variance. Brier intervals use the bounded Hoeffding mean interval and reliability
bins include Wilson intervals. Independent verification compares the
pre-cutoff prevalence with a fixed 0.5 forecast. `pred_quality` has no comparable
independent per-attempt target in v4. Stored quality standard errors supply no
dispatch prediction interval to score.

## Artifact and future consumer

Phase 4D [prospective evaluation](prospective-routing.md) binds a frozen
Phase 4B backtest to a separate preregistered protocol. It reproduces the
backtest from a read-only archive and rejects known benchmark family or
case-content reuse. Prospective synthetic artifacts can exercise promotion
gates without supplying real deployment evidence.

The [JSON schema](calibration.schema.json) validates the versioned envelope,
cohort structure, and readiness decisions. The artifact records the analysis
window, cohort rules, thresholds, method version, Orch revision when available,
counts, estimates, intervals, provenance, and missingness. The evidence
fingerprint hashes the ordered projection of the filtered SQLite snapshot and
the model-independent benchmark-family metadata.
Canonical JSON uses sorted keys and compact UTF-8 encoding. The analysis digest
excludes the creation timestamp so reruns of the same inputs and Orch revision
have the same digest. The timestamp is recorded separately. A digest detects
changes and supplies no authentication claim. Output publication refuses to
replace an existing path.

Artifacts omit raw prompts, check commands, paths, outputs, account identifiers,
and rating notes. Historical operator exclusions are analysis-time vetoes because
Schema v4 lacks exclusion timestamps. Manual ratings are not verification
labels. Compare runs under the same filters, source snapshot and policy. Archive the evidence database
snapshot and recorded Orch revision to reproduce an analysis after its source
changes. The artifact hash identifies inputs and results without embedding
per-run evidence.

A future Phase 4C consumer can use `orch.calibration_artifact.load(path)` to
validate the version and digest and then check the exact dimensions, scope,
coverage, outcome target and `calibration_validated` state against its own
admission policy. Phase 4B leaves every production decision unchanged.

## Phase 4C applicability and policy evaluation

`orch routing validate` checks the Phase 4B artifact version and analysis
hash, statistical methods, thresholds, Registry binding, and the counts and
intervals that support an advisory comparison. It recomputes the Wilson and
paired Hoeffding intervals and checks matched holdout forecasts against the
recorded training rates and labels. For advisory use, the cutoff must be
within 30 days of a decision and the holdout must already have ended.
Moving aliases, ambiguous matches and incompatible effort, benchmark
protocol or execution scope cause abstention.

The supported cohort relaxation pools case identities within the same
benchmark suite, evaluator revision and protocol. Case families remain the
sample unit. Advisory ranking compares whole-cohort success, cost and latency.
It requires both models to share the same fully labeled case families in each
of training and holdout. A separate advisory relaxation applies between historical and
current Orch code revisions. Both candidate cohorts must share a historical
code revision. Applicability to a current shadow run checks Orch version,
prompt protocol, CLI version, and execution settings. This is an explicit
scope assumption and a blocker for live promotion.

The artifact alone supports aggregate consistency checks. With an explicit
`--source-db` containing the archived inputs, Orch can reproduce the
analysis and compare the source fingerprint. That check establishes
agreement with the supplied snapshot. A mismatch disables newly generated
adaptive advice during offline replay. Trusted origin, the independence of
unmeasured external processes and applicability to a new task require
separate evidence.

```bash
orch routing validate --calibration ./backtest.json --registry ./catalog.json \
  --source-db ./training-snapshot.db
orch routing evaluate --db ./later-runs.db --source-db ./training-snapshot.db \
  --calibration ./backtest.json --registry ./catalog.json \
  --adaptive-protocol "$PROTOCOL_SHA256" --fixed claude:MODEL_ID:high \
  --until 2026-12-15 --output ./policy-evaluation.json
```

Both commands use read-only Schema v4 inputs and leave the databases
unmigrated. Evaluation requires an explicit database and writes a new,
content-hashed JSON artifact. Use `--data-kind synthetic` for controlled
fixtures. A synthetic calibration always keeps the result synthetic.

Replay compares a fixed profile, four rules policies, four adaptive variants,
and recorded adaptive shadow where available. Decisions must follow the
calibration holdout. It groups results by recorded pool, topology, workspace,
permissions, run settings and evaluation protocol. Every worker attempt in an
attributable run must agree with the replayed choice and match actual observed
identity and effort. The report counts repeated benchmark families once and
excludes known earlier case families. Independent intervals require reproduced
source evidence and benchmark-family identity.

The evaluation reports directly observed outcomes separately from the
policy-agreement subsets. Its metrics include verified-label coverage and
success, retries, review completion, p50/p90/p95 wall time, cost coverage by
accounting basis, abstention, fallback and recorded constraint violations.
The population includes rules and shadow worker attempts and compatible worker
routing decisions, including preflight abstentions that never created an
attempt. Planner-only runs without a worker decision stay outside this scope.

`observed_routing` reports the original decisions. `stratum_routing` uses
the same units within each stratum. The recorded abstention rate uses decision
rows as its denominator, and includes shadow advice that abstained while
ordinary execution proceeded. Rejection codes are counted once per decision.
Policy replay has a separate abstention rate over the decisions evaluated for
that policy. Dispatch coverage counts distinct requests (run and task ID,
with one run-level request for decisions lacking a task ID) and distinct runs.
A linked attempt records dispatch. Subprocess evidence determines execution
and completion, with separate counts for unknown status. `selected` counts
explicitly recorded profile selections.

Observed outcome metrics use distinct runs. Attemptless runs have missing worker
verification and retry outcomes, and appear as `not_dispatched` in duration
coverage. Recorded planner and other non-grader costs remain in run cost,
with known amounts in incomplete runs reported separately by currency and
accounting basis. Agreement metrics still require matching worker attempts and
count at most one run per matched benchmark family.

Label sensitivity bounds allow every unobserved result to be either outcome.
Cost and latency regression bounds for unobserved choices remain unavailable.
There are no logged selection propensities for unbiased off-policy
evaluation. Matched results can still reflect selection bias, and an
unobserved alternative gets no assigned outcome.

Run `python tests/benchmark_adaptive.py` for generated advisory artifacts and
later evaluation runs, or `python -m pytest -q tests/test_adaptive_router.py`
for a deterministic fixture with agreement, abstention, archived source
reproduction and a benchmark-family reuse check.

### Synthetic adaptive overhead

Python 3.13, local disposable SQLite, two candidates per decision. Times are
p50 / p90 in milliseconds. The large fixture duplicates synthetic metadata
across protocol IDs to measure scaling. The shadow timing covers observation,
JSON encoding, and committing the decision and attempt. CLI startup, local
attestation probes, and model execution are outside the timing. Offline replay
includes file validation and SQLite reads, with source reproduction timed
separately by the Phase 4B benchmark below. There were 11 samples per phase
and nine per offline replay.

| Operation | 2 cohorts, 24 runs, 92 KB | 256 cohorts, 480 runs, 11.5 MB |
| --- | ---: | ---: |
| Load and validate | 1.918 / 2.124 | 213.252 / 218.694 |
| Match two candidates | 0.024 / 0.030 | 0.023 / 0.029 |
| Rank two candidates | 0.016 / 0.021 | 0.014 / 0.023 |
| Persist plain shadow | 0.057 / 0.073 | 0.036 / 0.077 |
| Persist adaptive shadow | 0.039 / 0.056 | 0.038 / 0.044 |
| Plain shadow observation through commit | 0.549 / 0.619 | 0.572 / 0.721 |
| Adaptive shadow observation through commit | 0.740 / 0.814 | 0.702 / 0.748 |
| Offline policy evaluation | 24.688 / 27.636 | 669.344 / 720.134 |

Matching uses an in-memory index of the run's frozen model and protocol
bindings. The artifact is validated once per run and scoring does not scan
SQLite history. Profiling the original 256-cohort load identified repeated JSON
Schema reference resolution and canonical fingerprint serialization as the main
validation costs. Inlining four equivalent count constraints removes repeated
reference resolution. The pre-audit 256-cohort load was 220.464 / 243.986 ms.

## Synthetic calibration query and analysis timings

Reproduce with `python tests/benchmark_calibration.py --runs 500 5000 --repeats 7`.
The fixture keeps eight attempts per run, leaves one fifth of the runs without
new execution facts, and splits the runs into fixed training and holdout
windows. Query time includes reading SQLite and normalizing the Phase 4A
projection once. Analysis includes aggregating cohorts and hashing the
artifact. File publication and JSON output are outside the timings. Each query
has one warm-up and seven timed samples on Python 3.13.18.

| Database attempts | Scope | Matched attempts / runs | Query before → after p50 / p90 (ms) | Analysis before → after p50 / p90 (ms) |
| ---: | --- | ---: | ---: | ---: |
| 4,000 | All workers | 3,000 / 500 | 156.8 / 210.7 → 167.4 / 227.4 | 166.8 / 174.6 → 151.6 / 155.2 |
| 4,000 | Exact observed model | 78 / 13 | 11.0 / 11.6 → 11.6 / 12.4 | 5.9 / 6.1 → 5.6 / 6.0 |
| 40,000 | All workers | 30,000 / 5,000 | 2,911.9 / 2,977.2 → 2,941.8 / 3,063.6 | 1,551.3 / 1,579.6 → 1,288.4 / 1,597.8 |
| 40,000 | Exact observed model | 750 / 125 | 113.1 / 114.0 → 113.1 / 119.6 | 38.7 / 41.3 → 31.8 / 33.7 |

Both revisions used the same fixture generator and Python environment. The
baseline is `c6eac7a`. The audit profiler attributed 3.20 seconds of the
4.34-second profiled collection to observation construction and 0.28 seconds
to the SQLite query layer. On the analysis side, fingerprint serialization and
repeated cohort and rate-basis hashing dominated. Grouping identical attempt
contexts within each run before hashing and aggregating repeated CLI rate labels
reduced the 40,000-attempt all-worker analysis median by 16.9%. Query time
remained close to baseline, with higher p90 in this measurement. The fixture has
no benchmark rows, so it measures execution evidence scaling separately from
cross-model family linkage. The audit adds one bounded, metadata-only family
query for correctness.
