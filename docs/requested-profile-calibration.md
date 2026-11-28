# Phase 7B requested-profile evidence

## Current evidence path

The work starts from merged main `fd893017cad77de5a487377043be853a2699a38e`,
including Phase 6B and the real shared-edit-v2 fix. Registry facts bind the
published request and admission quotes. `AgentProfile` describes the request.
Codex runtime checks bind the executable, local account scope, workspace and
configuration. The supervisor saves usage, identity evidence, reservations
and route decisions in the existing Store. A decision can record an abstention
without an attempt. Completion telemetry establishes what ran and what was
observed locally.

The scheduler's Predictor reads comparable worker attempts from its Store,
including their requested or resolved model, effort, task type and difficulty,
timing, tokens and conventional attempt cost. It uses the accepted-attempt
link for success and accepts a human or reviewer score as a quality input.
Running, cancelled and explicitly excluded attempts stay outside those
buckets. Current-run and same-benchmark filtering limits contamination.
These are operational proxies. The external checker provides a different
outcome. The API-equivalent estimate of a Codex Rules invocation lives in the
request and reservation records and stays outside the conventional cost
column. Direct Solo never had a Store attempt.

Phase 4B requires provider identity for exact-model cohorts. It retains
benchmark provenance, temporal splits, independent family counts and
holdout gates. Phase 4C replays pinned estimates under its existing offline
or shadow policy and enforces its own evidence contract. The new artifact
uses a distinct format and reuses the Phase 4B estimators. Strict-calibration
loaders reject the new format. Neither production routing nor the
scheduler consumes it.

## Portable evidence and independent labels

The versioned `orch_requested_profile_evidence_v1` artifact contains a digest
and a list of observations. It stores no prompts, rollout text, workspace
paths, authentication material, account identifiers, or provider-identity
claims. Observations contain:

| Part | Meaning |
| --- | --- |
| Provenance | Controlled or observational, stable source namespace, source-native unit and original run ID, digest of original evidence |
| Controlled case | Family and case fingerprints, frozen seed and case edition, assigned strategy |
| Comparable scope | Implementation, full Registry digest, protocol and environment hashes, topology, permission profile, workspace mode and authentication mode |
| Attempts | Role, backend, requested and locally confirmed configuration, CLI version, process state, token coverage, API-equivalent cost, envelope delta, internal acceptance and reviewer score when available |
| Time and state | Start, finish, evidence availability, measured or censored duration, retry and abstention counts, execution outcome |
| Independent label | Addressed observation ID, evaluator protocol hash, evaluated artifact fingerprint, evidence hash, observation and evidence-availability timestamps, functional test and integrity states, verdict |

Execution state may be completed, task failure, infrastructure failure,
authentication failure, admission abstention, cancelled, or unknown. It is
separate from the independent verdict. Independent verdicts distinguish
functional pass, functional failure, integrity failure and unknown. An
integrity failure with no functional test run gives an unknown functional
label and a failed delivery label. An independently passing output can
coexist with failed runtime evidence. Operator-supplied timestamps and hashes
identify provenance for inspection. They do not cryptographically certify a
CI decision or prove the digest of an independently tested checkout. Keep the
checker evidence available for audit.

A functional claim requires executed tests. Contradictory verdicts,
misaddressed labels, invalid checksums, and conflicting duplicate observations
are rejected. Merge is idempotent. A run may acquire a label once without
replacing the measured record. Identical labels and records deduplicate.
Independent evidence stays separate from successful process exits, reviewer
scores and internal acceptance links. Published artifacts are atomic and
use create-only output names.

Scope equality requires the same Registry snapshot, implementation, execution
protocol, operator environment, permission, workspace, auth mode and
topology. Worker attribution also requires the same locally confirmed
backend, model, effort and CLI version across the run's worker attempts.
Workload tags and role remain visible. An alias can move even while these
fields stay the same. Use the shortest useful analysis window and freeze a
new environment or protocol hash after a relevant change. The Phase 7A
adapter scopes unknown cross-batch account comparability to the frozen plan.
Future cohorts can share an environment only with independently reviewed
compatibility. The current
training window has a 30-day maximum. It is separate from existing access
receipt validity. No provider-served model, quota or bill can be inferred.

## Controlled ingestion and offline report

Use the frozen Phase 7A manifest and its reviewed Registry. The importer
checks scheduled assignments, Registry-listed profiles, scope, token/cost
totals where known, and independent verdict structure. It preserves original
case, cell and attempt references without inserting historical SQLite rows.
The pilot summary provides elapsed times, so the adapter reconstructs
lower bounds for completion times and uses the explicit conservative
availability time for all historical splits.

```bash
base=~/scratch/20261128_orch-phase7a
orch models requested-profile ingest-pilot "$base/controlled/phase7a-pilot-results.json" \
  --plan "$base/controlled/plan.json" --registry "$base/reviewed-registry.json" \
  --available-at 2026-11-28T09:10:00Z --output pilot-evidence.json
orch models requested-profile report pilot-evidence.json \
  --cutoff 2026-11-28T09:30:00Z --output pilot-report.json
orch models requested-profile replay pilot-evidence.json \
  --cutoff 2026-11-28T09:30:00Z --registry "$base/reviewed-registry.json" \
  --model gpt-6-luna --quote-usd 0.0325 --output pilot-rank-replay.json
```

A repeated import with the same timestamp and inputs produces the same
artifact. Use `merge` to collect validated artifact files. Evidence
availability and label availability are checked separately against an
exclusive UTC cutoff. Supplying `--until` adds a later holdout with an
exclusive end. Training uses the first observation per compatible family.
Repeated editions, resumed batches and case fingerprints shared across
family names cannot inflate independent counts for a cohort or leak a
training family into the holdout. Multiple controlled protocols and
observational records remain separate. Daily run independence is unverified,
so daily estimates omit independence-based confidence intervals.

The report includes functional success, independent delivery success,
end-to-end operational success, measured or censored duration, role and
whole-run usage, estimates, resource ratios, retry frequency and planning
envelope error. Failed known outcomes are included in the resource
numerators. Unknown labels or incomplete resources suppress the corresponding
ratio. Assigned-strategy cohorts retain integrity failures and invocations
whose identity was never locally confirmed. Requested-profile cohorts
require local confirmation and exclude such incomplete attribution.
The controlled matched comparison also requires both fixed arms, case
edition, execution scope, evaluator protocol, compatible profile
configuration and verified delivery labels.

The ranker replay assumes affirmative admission, uses the existing balanced
ranker and supplies the operator's equal quote. A `--comparison` reference
can supply matched latency and reliability only after offline sample,
coverage, overlap, precision and holdout checks pass. The resulting
artifacts are never live-eligible. Both the exact-model calibration and the
current tie-break remain in place.

The pilot has 12 assigned cells, 10 independent delivery passes and nine
operational passes. There is one matched pair per observed task stratum,
no independent holdout, and insufficient interval precision. Task C Fixed
Low contributes an integrity failure with unknown functional correctness.
Task C Direct Solo contributes an independent acceptance pass and an
infrastructure failure. Its locally confirmed configuration and cost are
unknown. Only the assigned-strategy view counts it as an accepted delivery.
The other 11 rows carry locally confirmed worker attribution. The replay
still picks High by `canonical_identity` because comparable latency and
reliability cannot enter the ranking. The original exploratory Task A
observation stays separate.

## Daily-use workflow

Run ordinary Codex Rules work with approved profiles and record its run ID.
Continue using an operator-controlled checker or independent CI. Snapshot
the existing Store with SQLite's backup API into a private archival path.
Use a fixed pseudonymous SHA-256 source namespace for the lifetime of that
Store, and a reviewed environment digest for the compatible machine,
account/workspace group and configuration. Keep private account values out
of the digest inputs where an operator-issued opaque identifier works.

```bash
orch models requested-profile capture --db "$ARCHIVE" --run-id "$RUN_ID" \
  --source "$STORE_NAMESPACE_SHA" --environment "$ENVIRONMENT_SHA" \
  --implementation "$ORCH_COMMIT" --output "run-$RUN_ID-unlabelled.json"
orch models requested-profile attach "run-$RUN_ID-unlabelled.json" \
  --observation "$OBSERVATION_ID" --label "$VERDICT_JSON" --output "run-$RUN_ID-labelled.json"
orch models requested-profile merge run-*-labelled.json run-*-unlabelled.json \
  --output weekly-requested.json
orch models requested-profile report weekly-requested.json \
  --cutoff "$UTC_CUTOFF" --output weekly-report.json
```

Use the observation ID in `rows[0].id`. For the label JSON, set
`observation`, `verdict`, `protocol`, `artifact`, `evidence`,
`observed_at`, `available_at`, `functional_tests`, and `integrity`.
Time fields in JSON are epoch seconds. The command's cutoff accepts ISO 8601
with an explicit timezone. An unavailable verdict can be left unattached.
Use exact configured paths for the merge inputs actually present. Keep
controlled and daily archives separate and retain the independent checker
log or CI run link in the operator's records. Review the missing evidence,
coverage and cutoff before circulating a periodic report. No timer or
background service is required.

PATH Orch currently lacks this command even though its package version is
0.1.0. For immediate use invoke the source checkout's Python environment with
`PYTHONPATH="$PWD/src" .venv/bin/python -m orch.cli ...` from the repository.
For a separately approved upgrade build the reviewed local commit into a
wheel, then run `pipx install --force --python /usr/bin/python3.14 /absolute/path/to/orch-0.1.0-py3-none-any.whl`.
Verify with `orch models requested-profile --help`. Production was left in place.

## Diagnostics and proposed benchmark

Invocation failures report category codes for the executable, credential
file state, sandbox launcher, managed or custom invocation configuration,
permission scope, CLI version and receipt bindings. Receipt comparisons can
distinguish a saved account/workspace binding from the operator checkout,
permission policy and Registry projection. Runtime checks retain the original
fail-closed behaviour and do not re-probe a paid model to identify a cause.
The original Direct Solo failure did not record component detail.

The extra Task C bytecode file has a CPython 3.14 cache basename and matching
bytecode magic. Its modification timestamp falls within the Worker interval.
A scratch import with ordinary Python 3.14 settings generates the same
kind of file. This supports normal interpreter-generated output, while the
archived evidence cannot identify the exact generating command. Its presence
was still a forbidden workspace modification under Phase 7A. A future
versioned protocol may set `PYTHONDONTWRITEBYTECODE=1` inside the tool
environment and verify propagation with a local preflight. Keep the strict
file allowlist and the original verdict.

For a separately authorised next block, prepare four new independent
families:

| Family | Frozen checker |
| --- | --- |
| Multi-file debugging | Seeded failure in a parser/caller pair. Hidden reproducer, regression test matrix and module allowlist |
| Scientific computing | Integrator or root solver. Analytic reference and fixed accuracy bounds including edge cases |
| Data analysis | Deterministic reconciliation on synthetic tables. Schema, totals, missing-value and permutation checks |
| Notebook | Fresh-kernel execution, pinned dependencies and checked numerical outputs from synthetic data |

Use Fixed Low, Fixed High, Automatic Rules and Direct Solo. Assign Williams
sequences `A B D C`, `B C A D`, `C D B A`, `D A C B` across the four families
using an operator-recorded seed before observing output. Freeze the code,
Registry, CLI, seed, prompts, checker identities, fresh Stores, budgets,
workspace permissions and retry policy. Start with Codex 0.172.0 subscription,
the reviewed Registry, `gpt-6-luna` Low and High, fixed Low Planner and Reviewer,
shared edit scope, one Worker task and attempt, up to two Planner attempts,
balanced Rules and shadow scheduling. Use the original 50,000 input and
10,000 output planning envelope and $0.15 Rules admission limit. Validate
that the new task sizes fit the envelope before preregistration. Run
serially, preserve the launch
ledger, and record cache and incomplete accounting. Plan for 16 cells,
40 task calls and at most 52 with Planner retries. At the prior envelope
those are $1.30 and $1.69 estimated. Check receipt applicability without
calls. If two new receipts are needed, seek separate approval for the two
verification calls and their $0.013 planning allowance. Ingest the frozen
results and verdicts as controlled evidence, with case-family separation.
Keep the next block outside production ranking and strict calibration.
