# Prospective routing evaluation and operator rehearsal

Phase 4D implements protocol registration, paired evaluation, and a protected
operator ledger for synthetic rehearsals. Production adaptive routing remains
disabled. Orch currently has no independent, trusted source of prospective
adaptive execution and evaluator receipts. Historical replay and synthetic
results cannot authorize deployment.

For no-call schedule and archive inspection, see
[prospective execution readiness](trusted-execution.md).

## Register an experiment

Prepare the protocol draft before collecting observations. The input fields
are defined below. Collect source artifacts in a disposable directory. The
test suite generates an example with fake profiles, a read-only historical
archive, and controlled timestamps:

```bash
python -m pytest -q tests/test_prospective_routing.py
python tests/benchmark_promotion.py
orch routing prospective freeze --spec synthetic-spec.json \
  --calibration synthetic-backtest.json --registry synthetic-registry.json \
  --source-db synthetic-archive.db --output protocol.json
orch routing prospective show protocol.json
```

The protocol stores an immutable analysis contract under its canonical
`protocol_sha256`. Publication requires a new file. A modified draft needs a
new registration and hash. Root authorization binds that exact hash before
either arm starts. The optional operator exercise uses a dedicated Linux
administrator and a fixed ledger at `/var/lib/orch/routing-promotion`. The
administrator provisions the directory and its ancestors with root ownership
and without group or other write access. Worker processes must run without
root privileges or authority to invoke the administrative commands through
sudo. Use a trusted administrator-owned Orch installation and Python search
paths for administrative commands. The normal test suite uses a protected
temporary directory.

```bash
sudo orch routing prospective authorize --protocol protocol.json \
  --confirm-protocol "$PROTOCOL_SHA256" --budget-usd 256 \
  --acknowledge-estimates --valid-seconds 7200
```

Budget confirmation must equal the protocol's declared estimated budget. The
protocol hash also confirms the exact approved profile pool. This authorization
is for a synthetic evaluation and cannot invoke or pay a model. A future paid
runner must use separate approval, measured execution provenance, and the
existing budget reservation and dispatch checks. CLI estimates do not enforce
a provider billing cap.

The design uses Rules and Adaptive on each frozen case. The seed deterministically
orders distinct case families. Arms alternate first position in that ordering,
with imbalance of at most one pair. Observations follow this serial schedule
and preserve failed, timed-out, cancelled and abstained runs. Each case has one
run per arm. Retries remain within the run. The suite rejects duplicate case
identities, content prefixes, and families or case content found in the verified
calibration archive. Novelty is relative to that archive. Environment and
cache-policy hashes, CLI version, evaluator and rubric must stay aligned.
Duration scopes distinguish wall time, worker makespan, queue wait and review
delay. The initial implementation uses two arms.

## Assess the results

Supply synthetic receipts matching the registered schedule, including the
recorded routing decision for each worker dispatch. Orch recomputes the
adaptive recommendation against the frozen calibration, replays the rules
policy, and checks the recorded mode and policy hash, profile and effort,
pins, eligibility and attestation evidence, budget admission and review
reserve. Duplicate dispatch receipts are refused. A run's estimated spend
must cover all reproduced worker admission quotes. These checks
validate the supplied evidence structure and consistency. They do not
authenticate a claim about a real execution or account. The archived
calibration input must be a standalone, closed SQLite snapshot without
WAL, SHM or rollback-journal sidecars. Orch reads a private copy to keep
SQLite side effects out of the source directory.

```bash
orch routing prospective evaluate --protocol protocol.json \
  --observations synthetic-receipts.json --calibration synthetic-backtest.json \
  --registry synthetic-registry.json --source-db synthetic-archive.db \
  --output evaluation.json
orch routing prospective show evaluation.json
```

Verified correctness, severe error, deterministic checks, deliverable integrity
and quality are separate outcomes. Attemptless abstentions have no worker
label or worker duration. Recorded planning cost can still contribute to run
cost. Unknown or mixed-basis charges reduce completeness. Cost per verified
success is whole-run cost divided by independently verified successes. Missing
labels or costs prevent a complete ratio. Timeouts and cancellations are
censored and contribute to missing-duration coverage for the wall and
auxiliary timing summaries.

The gate estimates paired mean loss in verified success, paired increases in
severe errors, complete run costs and wall time, and the difference in cost per
verified success. Hoeffding intervals use predeclared bounded endpoints and
a Bonferroni familywise adjustment over 12 means. Observed costs or durations
above the analysis caps are rejected. The caps only bound analysis endpoints.
Both observed labels and uncertainty matter. Missing paired binary outcomes
widen the bounds across all registered families. Ratio bounds require complete
cost and correctness data and positive lower bounds for success in both arms.
The report marks a statistically supported regression as rejected. Inadequate
coverage, families, precision or non-inferiority evidence yields insufficient
evidence. This method assumes independent families and equivalent execution
conditions. Tail and auxiliary timing quantiles are descriptive.

### Format 1 fields

| Document | Run-time contract |
| --- | --- |
| Protocol draft | `evaluation_id`, `registry_sha256`, `calibration_sha256`, `policy`, `baseline`, `profiles`, `runtime`, `verification_protocol_sha256`, `evaluator_sha256`, `rubric_sha256`, `dataset_sha256`, `cases`, `seed`, `cost_basis`, `estimated_budget_usd`, `cost_bound_usd`, `wall_bound_ms`, `thresholds` |
| Profiles and cases | Each profile has `backend`, `model`, and `effort`. Each case has `family_sha256` and `case_sha256`. Dataset hash is the canonical SHA-256 of the case array. |
| Runtime | `backend`, `cli_version`, `environment_sha256`, `cache_policy_sha256`, `topology`, `workspace`, `permission_profile`, `scheduler`, `slots`, `retry_limit` (maximum attempts), `review`, `run_budget_usd` |
| Thresholds | `min_families`, `confidence`, `max_normalized_width`, coverage thresholds `labels`, `execution`, and `max_abstention`, and absolute margins `success_loss`, `severe_increase`, `cost_usd`, `cost_per_success_usd`, and `wall_ms` |
| Sealed protocol | The draft plus schedule, registration timestamp, evidence kind, exact router and method versions, source fingerprint and `protocol_sha256` |
| Receipts | `protocol_sha256`, `evidence_kind: synthetic`, and `runs`. A run carries its family and case hashes, arm, start and end timestamps, run state, runtime/evaluator/rubric hashes, independent labels, cost amount/basis/currency/completeness, estimated spend, timing, worker dispatch receipts, abstentions, and retries. |
| Evaluation | Kind, format and software version, creation time, registered schedule and independent family count, hashes of protocol/calibration/registry/observations/policies, by-arm outcomes, paired intervals, margins and gate reasons, and `evaluation_sha256` |
| Operator record | Purpose, operator UID, approval and expiration times, exact hashes of the protocol and assessment plus Registry and calibration, policy and scope, estimated budget, fallback, stable promotion ID and record hash. A separate immutable revocation record carries the ID, reason code, UID and time. |

Canonical serialization uses sorted JSON keys, without insignificant whitespace
or non-finite numbers. Evaluation artifacts exclude raw receipt bodies and are
permanently stamped `synthetic` and `deployment_eligible: false`. A valid artifact
hash is an integrity check. The operator workflow reproduces the assessment
against its receipts and archived source before considering approval.

## Approve or stop a rehearsal

These commands apply only to a statistically eligible synthetic rehearsal:

```bash
sudo orch routing promote --rehearsal --protocol protocol.json \
  --evaluation evaluation.json --observations synthetic-receipts.json \
  --calibration synthetic-backtest.json --registry synthetic-registry.json \
  --source-db synthetic-archive.db --authorization "$AUTHORIZATION_ID" \
  --confirm-evaluation "$EVALUATION_SHA256" --valid-seconds 300
orch routing promotion-status --promotion "$PROMOTION_ID"
sudo orch routing revoke --promotion "$PROMOTION_ID" \
  --confirm-revocation --reason operator_stop
```

The root-owned path is opened component by component with symlinks disabled.
Files are checked for trusted ownership, regular-file type, unsafe write
permissions and hard links. Record publication uses a lock, atomic rename
and file and directory synchronization. Revocation and approval serialization
prevent a revoked authorization from publishing a new approval during
assessment reproduction. The final authorization and expiration check uses
the time after acquiring the write lock. Revocation still records a stop if
the wall clock moves backward. Status reads both protected records on each lookup.
The stable ID prevents reopening a revoked artifact under the same identity.
There is no cached authority. Synthetic exercise approval expires after the
declared period, with a hard maximum of one day.

`--router adaptive` always returns `adaptive_live_unavailable` before it opens
a database. Supplying `--promotion SHA256` adds a protected record status to
the refusal. Neither rehearsal approval nor default registry state can launch
workers. No adaptive work is in flight in this release. Existing Rules runs
remain available through explicit selection. A future live release needs an
authenticated prospective recorder, trustworthy runtime and evaluator scope,
and a dispatch boundary that serializes revocation with the existing actor's
slot/budget ownership. Stop must block new adaptive dispatches and preserve
telemetry for calls already in flight.

Schema v4, export 6, existing policy replay and prediction artifacts stay
compatible. Promotion records are operator files, independent of the execution
database. No paid runs are performed by these commands.

## Synthetic benchmark

Local Python 3.13 timings are p50 / p90 in milliseconds. Reproduction used
seven samples and includes source reads and replay. The other operations used
51 samples. Status timings read the protected record through an already opened
directory descriptor. Ranking, single-attempt admission with a reviewer
reserve, and SQLite commit use the existing implementations in isolation.
These timings do not measure live adaptive dispatch.

| Operation | 8 families, 16 runs | 64 families, 128 runs |
| --- | ---: | ---: |
| Assessment validation and reproduction | 56.126 / 63.559 | 103.606 / 107.142 |
| Approval status lookup | 0.035 / 0.041 | 0.035 / 0.040 |
| Revoked status lookup | 0.045 / 0.047 | 0.045 / 0.089 |
| Rank two candidates | 0.015 / 0.018 | 0.014 / 0.017 |
| Single admission with a reviewer reserve | 0.003 / 0.003 | 0.003 / 0.004 |
| Persist a decision and linked attempt | 0.051 / 0.058 | 0.052 / 0.063 |
