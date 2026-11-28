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
| Attempts | Role, backend, requested and locally confirmed configuration, CLI version, subprocess and audited invocation outcomes, final attempt outcome, token coverage, API-equivalent cost, envelope delta, internal acceptance and reviewer score when available |
| Time and state | Start, finish, evidence availability, measured or censored duration, retry and abstention counts, execution outcome |
| Independent label | Addressed observation ID, evaluator protocol hash, evaluated artifact fingerprint, evidence hash, observation and evidence-availability timestamps, functional test and integrity states, verdict |

Execution state may be completed, task failure, infrastructure failure,
authentication failure, admission abstention, cancelled, or unknown. It is
separate from the independent verdict. Codex persists its subprocess outcome
and audited request outcome before per-attempt checks. A failed required
check can change the final attempt outcome while preserving the successful
request confirmation, measurements and estimate. A recovered run uses the
latest Worker attempt for each task and its accepted-attempt link, with the
required Reviewer and recorded execution boundary. Historical failures
retain their attempt diagnostics and resources. Cancellation, an unresolved
terminal error, a missing required review, or contradictory completion
evidence prevent operational success. Independent verdicts distinguish
functional pass, functional failure, integrity failure and unknown. An
integrity failure with no functional test run gives an unknown functional
label and a failed delivery label. An independently passing output can
coexist with failed runtime evidence. Operator-supplied timestamps and hashes
identify provenance for inspection. They do not cryptographically certify a
CI decision or prove the digest of an independently tested checkout. Keep the
checker evidence available for audit.

Each attachable observation pins the evaluated artifact and evaluator
fingerprints before attaching a verdict. Capture without both fingerprints
retains telemetry only. For the historical pilot, the artifact fingerprint
covers the recorded diff summary, including its patch fingerprint. It
does not establish unrecorded file contents. A functional claim requires
executed tests. A functional pass without known integrity remains a
functional pass with unknown delivery acceptance. A known functional
failure fails delivery. Contradictory verdicts,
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
availability time for all historical splits. A future controlled export
can retain original per-cell `available_at` and
`acceptance_available_at` timestamps, bounded by the operator's reviewed
source availability, to preserve a training/holdout split in one file.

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
whole-run usage, estimates, cost/time/tokens per verified delivery, retry frequency and planning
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
coverage, overlap, precision and holdout checks pass. To use those
estimates, pass `--reviewed-report-sha256` from an independently reviewed
`report` invocation that used the same inputs and cutoffs. The replay
recomputes the report and checks the digest. A digest originating solely
in an imported artifact conveys no approval. This is an operator review
handoff. It provides no signer authentication or proof of truthful
observations. The resulting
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

Set these paths before using the installed CLI. The workspace must be a
reviewed disposable Git checkout with applicable subscription receipts.
Start in a separate telemetry database and use the Registry explicitly.
The commands use saved ChatGPT login. They leave API key variables unset
for the Codex invocation.

```bash
LOW=codex:gpt-6-luna:low
HIGH=codex:gpt-6-luna:high
env -u OPENAI_API_KEY -u CODEX_API_KEY orch routing capabilities \
  -C "$WORKSPACE" --auth subscription --registry "$REGISTRY" \
  --agent "$LOW" --agent "$HIGH" --json
# Run only after confirming profile applicability and authorising usage.
env -u OPENAI_API_KEY -u CODEX_API_KEY orch --db "$DB" run "$GOAL" \
  -C "$WORKSPACE" --router rules --ranking-policy balanced \
  --registry "$REGISTRY" --workspace shared --permissions edit --codex-auth subscription \
  --planner "$LOW" --agent "$LOW" --agent "$HIGH" \
  --allow-codex-request "$LOW" --allow-codex-request "$HIGH" \
  --max-cost 0.15 --codex-input-tokens 50000 --codex-output-tokens 10000 --no-tui
orch --db "$DB" runs
sqlite3 -readonly "$DB" ".backup '$ARCHIVE'"
```

The operator sets `WORKSPACE`, `REGISTRY`, `DB`, `GOAL` and a new private
backup path `ARCHIVE`. Discover receipts using the call-free first command.
A missing, stale or out-of-scope receipt requires a separately authorised
verification. No capture or replay command renews a receipt. Keep the
actual run ID from the CLI. Use a stable opaque SHA-256 source namespace
per Store and an operator-reviewed environment hash. Environment scope
includes comparable machine, account/workspace group and configuration.
Keep actual account values and credentials out of hash inputs.

If the run will be independently checked, freeze the artifact and
evaluator manifests first. The artifact manifest should enumerate the
actual delivered tree and cover untracked deliverables. Preserve both
manifests and the checker log. Record their digests when capturing the
run. Omit both fingerprint flags for telemetry-only capture.

```bash
ARTIFACT_SHA=$(sha256sum "$DELIVERABLE_MANIFEST" | cut -d' ' -f1)
EVALUATOR_SHA=$(sha256sum "$EVALUATOR_MANIFEST" | cut -d' ' -f1)
orch models requested-profile capture --db "$ARCHIVE" --run-id "$RUN_ID" \
  --source "$STORE_NAMESPACE_SHA" --environment "$ENVIRONMENT_SHA" \
  --implementation "$ORCH_COMMIT" --artifact-sha256 "$ARTIFACT_SHA" \
  --evaluator-sha256 "$EVALUATOR_SHA" --output "run-$RUN_ID-unlabelled.json"
OBSERVATION_ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["rows"][0]["id"])' \
  "run-$RUN_ID-unlabelled.json")
orch models requested-profile attach "run-$RUN_ID-unlabelled.json" \
  --observation "$OBSERVATION_ID" --label "$VERDICT_JSON" --output "run-$RUN_ID-labelled.json"
orch models requested-profile merge run-42-labelled.json run-43-unlabelled.json \
  --output weekly-requested.json
orch models requested-profile report weekly-requested.json \
  --cutoff "$UTC_CUTOFF" --output weekly-report.json
```

The manual steps are freezing the deliverable and checker, recording
the CI or operator verdict JSON, keeping its provenance, and reviewing
the report. The verdict uses `observation`, `verdict`, `protocol`,
`artifact`, `evidence`, `observed_at`, `available_at`, `functional_tests` and
`integrity`. Time fields are epoch seconds. Use explicit timezones for CLI
cutoffs. An unavailable verdict can be left unattached. The capture
command accepts audited Codex Rules Store records. Other backends,
unaudited direct runs, and automatic capture of arbitrary verifier output
are outside this workflow. Controlled data enters through the importer
and stays outside weekly observational analysis. The report command
generates requested-profile estimates and readiness in one artifact.
For offline replay use the controlled-ingestion example. It can show the
baseline without a reviewed digest. To project a ready matched comparison:

```bash
orch models requested-profile report controlled.json --cutoff "$TRAIN_END" --until "$HOLDOUT_END" \
  --output matched-report.json
# Set COMPARISON and REVIEWED_REPORT_SHA only after reviewing data and report provenance.
orch models requested-profile replay controlled.json --cutoff "$TRAIN_END" --until "$HOLDOUT_END" \
  --registry "$REGISTRY" --model gpt-6-luna --quote-usd 0.0325 \
  --comparison "$COMPARISON" --reviewed-report-sha256 "$REVIEWED_REPORT_SHA" \
  --output matched-replay.json
```

Use the report digest printed by the reviewed `report` invocation. Do not
promote an imported claim solely because its self-checksum matches.

PATH Orch currently lacks this command even though its package version is
0.1.0. Use the source tree until an operator separately approves installing
the reviewed wheel. Keep the previous venv copy outside the pipx venv
directory. This rollout preserves the current entry point path.

```bash
VENV_ROOT=$(pipx environment --value PIPX_LOCAL_VENVS)
LIVE="$VENV_ROOT/orch"
BACKUP=$(mktemp -d "$HOME/scratch/orch-pipx-backup.XXXXXXXX")
WHEEL="$HOME/scratch/20261128_orch-phase7b-review/wheels/orch-0.1.0-py3-none-any.whl"
cp -a -- "$LIVE" "$BACKUP/orch"
pipx install --force --python /usr/bin/python3.14 "$WHEEL"
orch models requested-profile --help
```

Record the verified wheel SHA-256, backup path and `command -v orch` before
the upgrade. Use the same shell variables for rollback. Restore the
previous venv at its original path so existing entry point shebangs and
symlinks still resolve.

```bash
mv -- "$LIVE" "$BACKUP/failed-upgrade"
cp -a -- "$BACKUP/orch" "$LIVE"
orch --help
pipx list
```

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

See the [next benchmark protocol](requested-profile-next-benchmark.md) for
case families, order, budgets, and outstanding readiness requirements.
