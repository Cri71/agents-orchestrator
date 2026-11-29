# Consolidated Phase 7 benchmarks and Phase 8 storage handoff

## Staged experiment plan

The proposed Phase 7B, 7C and 7D plans independently total 44 cells and 148
expected task CLI invocations, with 188 maximum. These numbers exclude
profile verification. Running all three as written repeats reference
workflows and consumes capacity before the export and holdout design
has itself been validated.

| Contrast | Frozen reference | Assigned change | Interpretation |
| --- | --- | --- | --- |
| A, requested profile | One Worker slot in shared Rules, fixed Planner and Reviewer | Worker effort Low versus High for the same model, or a separately registered model contrast | Profile comparison within one runtime and task stratum |
| B, cold-start | Canonical decision on the same frozen, eligible candidate set | Phase 7C heuristic decision, independent of execution outcomes | Policy assignment contrast. A disagreement stratum has its own estimand. |
| C, concurrency | Same one-slot profile reference with fixed Worker effort | Two eligible slots for genuinely decomposable work | Slot-assignment contrast. Treat an external Solo or an execution-boundary change as a whole-workflow contrast. |

Share a reference observation only with identical family, case, seed
commit, goal digest, implementation, Registry, profile settings in all
roles, topology/slots, authentication, CLI/runtime scope, budget, Planner
and retry settings, evaluator, and window assignment. Randomize assignment
order within the intended counterbalancing and reuse design before seeing
outcomes. Shared cells have the same stable ID and their correlated
contrasts require paired analysis. A shared cell contributes once to the
independent family count. Record cold-start agreements as well as
disagreements. Never use Phase 7A cases as fresh holdout.

### Suggested first real batch, pending separate approval

Two independent, preregistered training families. One numerical small
fix with one task and a protected tolerance/edge-case oracle. One
two-module scientific/data pipeline with two independent tasks, frozen
file ownership, and a protected combined invariant checker. Keep
the tested scope narrow enough to obtain a meaningful concurrent
frontier in the second family. A one-task family measures overhead and
does not establish parallel throughput.

Use two cells for the one-task family and three for the two-task family.
Each uses a shared single-slot Low reference and a single-slot High
comparison. The two-task family also runs two-slot Low. The initial
approval therefore covers **five cells**. A cold-start disagreement that maps to one of the frozen
single-slot profiles can reuse that cell with the recorded policy
assignment. No additional disagreement execution is justified solely
to fill a table.

| Batch | Families | Cells | Expected Planner | Worker | Reviewer | Direct Solo | Additional retries | Expected / maximum |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 1, profile intake and parallel feasibility | 2 training | 5 | 5 | 8 | 5 | 0 | 5 Planner | 18 / 23 |
| 2, separate held-out confirmation | 2 holdout of the same intended strict strata | 5 | 5 | 8 | 5 | 0 | 5 Planner | 18 / 23 |
| 3, optional whole-workflow comparison | 2 new families with one required Worker task, separately designated | 4 | 2 | 2 | 2 | 2 | 2 Planner | 8 / 10 |

Every Rules cell has one Worker attempt per task, one Reviewer and at
most two Planner launches. Set the capped budget for the complete
workflow in each stratum. At the historical uniform $.0325 per launch
envelope the planning proxies are $.585 / $.7475 per first or second
batch and $.260 / $.325 for the optional third. Confirm those quotes
against current Registry and complete approved runtime; Direct Solo's
historical cost evidence was incomplete, so its envelope is only a
planning assumption. Actual billing and remaining subscription quota
are unknown. Check existing exact-scope profile attestations before each
batch. Verification or renewal is additional and needs separate approval.

Before activation, add independent matched training and holdout families
per compatible stratum and meet readiness gates. Good additional families
include reversible bug fixes, multi-file debugging, new feature and
regression tests, scientific/numerical invariants, tabular duplicate or
missing-value handling, clean-kernel Jupyter notebooks, a decomposable
repository change, dependency-chain changes, and a shared-state or
integration-risk case. Freeze synthetic or sanitized code and deterministic
acceptance. Use exact seed revisions and distinct families. More cosmetic
variations or repeated attempts do not expand the independent sample.
Training windows and protected holdouts are fixed before testing.

### Freeze, execute under existing mechanisms, and restore

`orch models archive freeze-batch manifest.json` seals assignments with
ordered families, windows, reference aliases, seed revisions, and exact
role caps. `batch-status BATCH` shows unstarted, claimed-do-not-rerun and
recorded cells. `claim-cell BATCH CELL` returns a unique first claim.
A rerun or second concurrent claimant gets false. `record-cell BATCH CELL result.json`
takes `{"outcome":"failed","launches":{"planner":1,"worker":2,"reviewer":1,"solo":0},"artifact":null}`
or another scoped result. It retains unknown launch counts only for
interrupted, cancelled or invalid cells. A changed outcome cannot
replace one already recorded. An interrupted claim consumes its whole
reserved ceiling and may only be reconciled from durable evidence.
No command starts an Agent or approves usage. Aggregate count is bounded
before the manifest is accepted. The ledger checks recorded launch counts
and cannot police an external program that ignores the prelaunch claim
or actual caps.

The input envelope has `seed`, `implementation`, `registry`, `runtime`,
`max_invocations`, and `families`. Each family has `family`, `window`,
`seed_commit`, `goal`, `evaluator` and `arms`. Each arm has `name`,
`strategy` (`rules` or `direct_solo`), `planner`, `worker`, `reviewer`,
`slots`, `tasks`, `worker_attempts` and `planner_attempts`. The scope
hashes bind the remainder of the launcher, checker, permissions and
budget contract. Equivalent named references in a family share one
assignment. Cyclic order rotates within training and holdout windows.
The tests validate balance for homogeneous arms; verify exact position
coverage when prospective families have different arm sets.

Use the established Phase 7A guarded execution harness for its supported
profiles and case layout. For new families, the remaining adapter must
bind a claimed cell to the frozen goal and clean seed checkout, invoke
existing single-profile Rules with pinned slot and attempt caps, or use
the established isolated Direct Solo mechanism. Use the preapproved
entry point and verify actual launch limits during execution. A restored
checkout is validated with its exact seed revision and clean state before
each launch. External protected evaluation binds the delivered artifact
and evaluator. Record all outcomes, including missed concurrency
opportunity, abstention, measured failure and interrupted run. A study
export uses the Phase 7B portable validator and distinct controlled
strategy IDs. The fixed-profile A/B calibrator continues to select only
its own strict arms. Keep model/topology/combined outcomes distinct.

Phase 7E validates the frozen assignment/reference/cap/resume ledger
and archive bridge with deterministic fixtures. It reuses the Phase 7A
runner and existing fake-agent paths. It does not ship a universal
real-workload executor for new families. The new cases still need committed seed bundles, goals, protected checks and
an approved mapping from each frozen assignment to exact runner settings.
Validate the mapping with fake CLI agents, including actual one- and two-slot
launches, clean checkout restoration, access to only the permitted workspace,
and enforcement of the task ceiling before Worker dispatch. The established
Rules options `--max-tasks` and `--max-attempts` can bind those ceilings.
The ledger validates recorded counts and preserves launch claims. It cannot
enforce limits on an external process or verify a checker from a provided
digest alone. The historical runner binds its own fixed A/B/C case table.
A reusable trusted connection between arbitrary assignments and its protected
checkout, checker and prelaunch controls is beyond this review. The first
batch remains a protocol awaiting offline binding and separate approval.

The Phase 7A Task C Fixed Low bytecode artifact remains an integrity
failure, with unknown functional correctness. For a new protocol version,
set `PYTHONDONTWRITEBYTECODE=1` in a vetted child environment and use
`python -B` for operator checkers when supported. Validate agent/checker
inheritance with fake seeds before the first real assignment. Keep the
frozen integrity allowlist strict. Task C Direct Solo passed independent
acceptance with incomplete invocation and cost evidence. Its changed
invocation-context component was never established. Preserve the
Phase 7B sanitized categories in future compatible evidence; they do
not recover the missing historical fact.

## Phase 8 normalized storage proposal

The existing SQLite [Schema v4](db-schema.md) remains unchanged in Phase 7E.
Reuse `runs`, `tasks`, `attempts`, `checks`, `run_metrics`,
`routing_decisions`, `model_registry_snapshots`, `bench_results` and
`task_outcomes` for same-Store joins and telemetry. Request identity,
resource facts, reservation and shadows can be derived from their existing
JSON fields. Predictor observations stay under their existing training
contract. The independent archive is not a Predictor input.

The following logical entities are sufficient at the start. Select actual
table names and SQL in Phase 8.

| Entity | Identity and relationships | Durability and query pattern |
| --- | --- | --- |
| Source and scope binding | Source namespace primary key; verified import environment or manifest reference | Unique source identifier, provenance and identity level; deployment UUID remains separate from physical paths |
| Observation | Existing stable observation ID primary key, unique source/provenance/unit; nullable FK to a local run; optional case/edition/family and config scope | Immutable original version and digest; capture availability and execution cutoff independently; external/archived cells have no required local attempts |
| Independent acceptance | FK to observation and evaluated artifact digest, evaluator binding and proof digest | Append-only evaluations; unique evidence provenance key and explicit operational selection. Contradictions require review; manual and functional outcomes have different eligibility |
| Reviewed snapshot and estimates | Digest-keyed report/artifact and review; indexes on tool version, exact runtime/Registry/profile or strategy, task stratum and time window | Materialized outputs on a common comparison basis with intervals, coverage, earliest expiry and holdout readiness; no hot-path history scan |

An observation can refer to existing task features and routing decisions by
their local IDs plus Store identity. Keep a portable feature/DAG snapshot
for remote or pruned records as needed. New feedback associations can
initially be joins through observations and accepted attempts. Add
materialized joins only after measuring need. The raw archive stays
available for re-ingestion and audit. Do not copy every `attempts`
column into a second production database.

Begin by implementing an offline importer into a disposable copy of the
existing Store. Validate versions, archive digests and marker bindings, then
stage imports by identity. Use transactional unique-constraint upserts that
verify equal original digests. Handle original observation and labels
separately. Quarantine incompatible or contradictory rows with a reason.
Record import availability so late data cannot leak into previously frozen
cuts. Invoke existing independent-family rules after ingestion and hold
synthetic and observational cohorts apart. Keep null for incompatible
or unavailable attribution. A restored backup imports with the same IDs.
Direct Solo and controlled archives remain first-class records without
fictional production attempts.

Once imported counts and readiness reports match the portable baseline,
materialize a reviewed read-only snapshot per compatible cohort. The database-backed adapter implements `EvidenceLookup.snapshot()` using a
bounded indexed scope query for a single materialized candidate. Phase 7C
currently reconstructs the requested-profile report from the returned
`CalibrationSnapshot` and compares it with the independently supplied review
digest. Keep that check for the first offline implementation. Any future
prevalidated snapshot fast path must preserve the independent digest, binding,
readiness and freshness checks. Strengthen the report-type-specific validator
before accepting a future topology artifact. It needs actual strategy/concurrency,
profile and all role scopes, graph/ownership strata and integration failure
coverage, timing/usage completeness, preserved labels and paired held-out
families, freshness and confidence/coverage checks. No profile-only report
or self-declared readiness flag supplies topology rankings.

Migration sequence for future approval:

1. Backup SQLite via its backup API, save archive and reviewed digests,
   and record Schema v4 baseline counts.
2. Build additive evidence objects in a disposable copy, importing
   portable data idempotently and verifying joins and report equivalence.
3. Run offline snapshots and shadow compatibility. Keep production routing
   and Predictor approval independent.
4. For an approved migration, keep archive publication compatible until
   Store and archive reconciliation agree. Use transactional migration and
   an offline rollback rehearsal. Roll back by restoring the verified Store
   snapshot and replaying subsequent immutable archive records into a new
   candidate. Never reinterpret lost fields as observed values.

The smallest Phase 8 step is the disposable importer plus report-equivalence
check. It needs no new routing or topology activation.

## Offline verification

The preserved pilot prepared byte-identically after two imports. It contains
12 controlled observations, 10 independent delivery passes, 9 operational
passes, one missing locally confirmed Worker attribution and zero holdout
families. The separate exploratory Task A record and the original source
artifacts were preserved. Offline ranking replay reported
`projection_used: false`.

The copied Phase 7A harness completed all 12 cells through fake CLI agents,
with 30 task launches and two fake profile verifications. The installed-wheel
smoke exercise archived a fake run, attached an independently evaluated
result and verified that reconciliation kept the same observation. Synthetic
archive data was excluded from requested-profile preparation.

Python 3.10 and 3.13 each passed 890 tests in WSL with required isolation,
with zero skips. Nine dedicated Bubblewrap tests also passed. Standalone
Python 3.10 CLI smoke trials failed once in three trials on main and twice
in three trials on the feature branch. Both passed with the repository's
PIDFD watcher. The feature does not change subprocess handling. Wheel
build, clean-install CLI checks, compilation and dependency checks passed.
Ruff reported the same 95 existing findings on main and the feature branch.

Run the overhead reproduction with
`python tests/measure_evidence_collection.py --directory "$scratch"`.
At 10,000 synthetic observations on WSL2 and Python 3.13, per-run capture
took 3.40/3.98 ms median/p90, validation 0.021/0.024 ms, duplicate detection
0.055/0.062 ms and atomic publication alone 2.75/3.00 ms. Reconciliation
took 1.71/1.74 s per batch, quality reporting 0.97/1.01 s and requested-profile
preparation 1.91/1.99 s. Batch timings use five repeats and include local
filesystem effects. Capture uses an indexed single-run read and does not
scan the archive. Synthetic timings measure collection work only.

## Phase 8A implementation handoff

The reviewed Schema v4 relationships use Store-local IDs. In particular,
`runs.registry_snapshot_id` references `model_registry_snapshots.id`,
`routing_decisions.run_id` references `runs.id`, and
`attempts.routing_decision_id` is a unique nullable link.
`routing_decisions` orders decisions by its unique `(run_id, sequence_no)`
pair. The `task_outcomes` view derives internal outcomes and supplies no
independent labels. Benchmark result references carry the local benchmark
and execution IDs when present. Keep all these joins local to the Store.

1. Import into a disposable Schema v4 copy. Take one SQLite backup and
   copy the original archive, then record both inventory and digests.
   Resolve external observations without a local FK. When linking an
   observation to an existing run, require the archived source namespace,
   uid and run marker to match. A numeric run ID alone is insufficient.
2. Create logical source bindings, observations and independent labels.
   Reuse the archive observation ID as the observation primary key,
   enforce uniqueness of source, provenance and execution unit, and add
   foreign keys from labels to observations. Compare digests on conflict.
   The local run link is optional. Preserve original execution, label
   evaluation and evidence availability timestamps, plus importer receipt
   time for audit. An identical re-import must retain its first receipt
   time. Use evidence availability and the frozen cutoff for replay.
3. Verify source-count, outcome, coverage and requested-profile report
   parity, including twice-imported pilot records, overlapping run IDs,
   divergent backups, an unlabelled failed run and a late label. Quarantine
   conflicts with scoped reason codes. Keep the original and derived
   records in separate transactions or records with recoverable state.
4. Store only materialized calibration candidates and independent review
   bindings once the portable and SQL reports agree. Index the exact strategy
   or profile scope, task stratum, cutoff and closed holdout. Fetch one
   reviewed snapshot by digest and scope, then validate freshness and
   readiness. Never recompute over the full production history at dispatch.
   Keep strategy-level topology evidence ineligible until complete role
   profiles, graph/integration scope and paired concurrency evidence have
   their own validated report contract.

## Independent pre-PR review

The review verified the original Phase 7E commit against the PR #71 merge.
It corrected the Phase 7B bridge's numeric run-ID collision across independent
Stores and moved it onto the native capture's SQLite read snapshot. Archive
publication now rejects hard-linked and special files, serializes competing
publishers and makes a repeated export durable if the first process stopped
after rename. Controlled imports check source-run uniqueness under a lock.
A controlled cell needs an existing artifact/evaluator binding for a new
acceptance label. The archive filters structured secret markers and retains
allowlisted context mismatch categories. Quality now reports explicit partial
and missing resource counts, independent delivery coverage and censored
wall timing. Ledger status validates result and claim content before reporting
completion.

The full Python 3.10 and 3.13 suites each passed 898 tests in WSL with
required isolation and zero skips. The nine dedicated Bubblewrap tests
passed. Both clean wheel installs passed dependency, compilation and CLI
smoke checks. Ruff matched main at 95 existing findings. Fake Rules traces
matched with collection disabled and enabled, including role/model/effort,
task and check outcomes, routing reservations and mandatory Reviewer
failure. The historical harness passed all 12 fake cells when run with its
protected fixture path restored in the disposable copy. The synthetic
first-batch manifest independently verified five cells, 18 expected and 23
maximum launches. The first new real batch still lacks executable bindings.

Equivalent fresh standalone Python 3.10 smoke trials passed 3/3 on main
and 3/3 on the feature branch. Both also passed with the repository PIDFD
watcher. The earlier 1/3 and 2/3 failure counts remain recorded. These
limited trials do not establish equivalence or a new lifecycle regression.

Review overhead on WSL2/Python 3.13, in milliseconds. Per-run capture
includes a single Store snapshot and durable publication to a local archive.
Reconciliation measures a disk-backed Store and repeated exports. Each
batch result uses five samples. No model work is measured.

| Observations | Capture median / p90 per run | Reconciliation median / p90 per batch |
| ---: | ---: | ---: |
| 10 | 2.81 / 3.23 | 4.22 / 4.49 |
| 100 | 3.07 / 3.41 | 20.69 / 21.52 |
| 1,000 | 2.78 / 3.13 | 181.49 / 185.84 |
| 10,000 | 2.85 / 3.20 | 1846.97 / 1932.64 |
