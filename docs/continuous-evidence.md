# Phase 7E continuous evidence

Phase 8B can also [ingest the published evidence automatically](automatic-evidence-ingestion.md) into an explicitly selected Schema v5 Store.

Phase 7E starts from `78a584971519a0c0318b3ecd9318ed818303e5e3`, the PR #71
merge. Its sole automatic side effect is publishing evidence after a registered
run has written its final execution outcome. The archive adds no SQLite table.

## Daily-use quick start

Choose paths outside all agent workspaces, on a filesystem supporting private
directories, advisory locks, atomic rename and fsync. Keep the archive and database between package
upgrades. The examples use a new local directory and an explicit Store.

```sh
export ORCH_EVIDENCE_ARCHIVE="$HOME/orch-evidence"
export ORCH_DB="$HOME/orch-daily.sqlite"
orch models archive init
orch --db "$ORCH_DB" run --no-tui 'The task to execute'
orch models archive quality
orch models archive show "$observation_id"
```

Set the archive environment variable in your usual shell, or pass
`--evidence-archive PATH` for a single run. Preserve your ordinary profile,
permissions and review options. These run commands start the selected agents
only when executed by the operator. The archive has no startup service, model
probe or network exporter. Use `init --mode synthetic` for fake fixtures.
Synthetic archives cannot prepare requested-profile calibration input.

Save the observation ID emitted in the run log or obtain it through reconciliation.
For an independently executed checker, preserve the evaluated artifact, evaluator
and result evidence as separate protected files. Compute their SHA-256 hashes
with `sha256sum`, and use the time of evaluation in ISO 8601 with a timezone.
Attach only from a trusted operator or runner whose evaluator and independent
expected results were inaccessible to the candidate execution.

```sh
orch models archive attach "$observation_id" --verdict functional_pass \
  --artifact "$artifact_sha" --evaluator "$checker_sha" --proof "$result_sha" \
  --observed-at "$evaluated_at" --independent --integrity-confirmed
orch models archive quality --json
orch models archive verify
```

Omit `--integrity-confirmed` when only functional tests ran. Independent
delivery stays unknown until a valid integrity attestation is available in
the accepted label. The current archive accepts one immutable label per
observation, so wait for all parts of a result before attaching it if you
need a single derivable delivery verdict. `functional_failure` requires
executed functional tests. `integrity_failure` represents integrity failure
before functional tests. `manual_pass` and `manual_failure` record an operator
decision and omit both independence flags. They never provide test correctness
or delivery labels to calibration. CLI success, internal attempt acceptance,
Reviewer scores, checks performed inside the run, and operational completion
remain separate. With no independent outcome, correctness remains unknown.

### Recover an export

```sh
orch models archive reconcile --db "$ORCH_DB" --after-run 0 --limit 100 --checkpoints
orch models archive reconcile --db "$ORCH_DB" --run-id "$unpublished_id" --checkpoints
```

Use `next_after_run` for the next page and retain `retry_run_ids` for earlier
pending/checkpoint/failed items. It is safe to restart at zero. Registered runs
are captured after the existing Store commits the final outcome. A failed
publication logs a sanitized message and leaves the execution verdict intact.
Recovery reads a single committed snapshot per run. An unfinished run has
an explicitly censored, provisional checkpoint. The collector cannot prove
whether it is still active or was killed. Checkpoints are uncounted and
a later finalized observation is published independently. A failure before
archive registration leaves no marker. Configure a valid archive for future
runs and use the older Phase 7B manual adapter when applicable. Automatic
historical backfill of unregistered runs is unsupported.

### Report and review

```sh
orch models archive quality --as-of "$cutoff" --json
orch models archive prepare --output new-profile-evidence.json
orch models archive readiness --cutoff "$cutoff" --until "$holdout_end" \
  --output new-readiness.json
orch models requested-profile report new-profile-evidence.json --cutoff "$cutoff" \
  --until "$holdout_end" --output new-calibration.json
orch models requested-profile replay new-profile-evidence.json --cutoff "$cutoff" \
  --registry "$registry" --model "$model" --quote-usd "$quote" --output replay.json
```

Supply both the holdout end and the reviewed report digest for an eligible
offline projection. See the existing [cold-start replay contract](task-aware-cold-start-ranking.md)
for scope and digest arguments. To inspect topology evidence, pass that same
artifact, temporal bounds and reviewed digest to `orch routing topology`
with its normal manifest or run input. Phase 7B reports remain profile
reports. The archive exposes topology observations for future calibration
and never uses them as topology performance ranking values.

## Inventory and lifecycle audit

| Step | Existing authority and storage | Phase 7E treatment |
| --- | --- | --- |
| Goal and runtime configuration | `cli.py`, `config.py`, `supervisor.py`, SQLite `runs` and `runs.config_json` | Goal, settings text and paths stay in their original Store. Capture emits selected topology/workspace/limits and compatibility digests. One opt-in registration marker is stored in config JSON. |
| Planner, classification and accepted DAG | `planner.py`, `topology.py`, `tasks` columns for tags, source, depth, dependencies, files and merge provenance | Archive projects normalized labels, opaque task IDs and edges and file counts. No prompts, titles, ownership paths or file contents. Unknown dependencies stay null. The accepted task graph is distinct from pre-auto advice. |
| Pre-plan and post-plan topology advice | `topology_advisor.py`, `topology_cli.py`, digested entries in `runs.config_json.topology_advice` | Keep stage-specific digest, structural frontier/depth and risk, policy and reason when available. The complete original advice remains readable with `orch routing topology`. |
| Eligibility, admission and ranking | `eligibility.py`, `admission.py`, `ranking.py`, `router.py`, SQLite `routing_decisions`, `model_registry_snapshots` | Capture candidate profiles, outcomes/reasons, baseline, selected profile, abstention and reservation summary. Store retains complete policy JSON. `orch routing show` reads that original decision. |
| Cold-start advice | `cold_start.py`, sidecar in `routing_decisions.decision_json` | Keep policy and advice digests, reason, complexity, conflicts and evidence status. Existing offline replay remains authoritative for the full explanation. |
| Actual dispatch, checks, retries, integration, Reviewer | `supervisor.py`, `scheduler.py`, `attempts`, `tasks`, `checks`, `run_metrics` and the `task_outcomes` view | Preserve actual role/profile, attempt status, retry and merge status, check results without commands, queue time and observed attempt windows. Complete elapsed execution bounds are read directly from `runs`. Delayed derived run metrics are excluded from the immutable observation so recovery cannot race their write. |
| Invocation evidence | `execution_facts.py`, `attempts.result_json._execution_facts`; budget facts alongside routing decisions | Preserve process status, local Codex request attribution, stream-reported model separately, token provenance, partial subtotals, cost class, and sanitized invocation mismatch categories. No provider identity is inferred. Legacy recorded token counters remain a separate field. |
| Final execution | `runs.status`, `finished_at` and execution boundary markers | Immutable finalized status, or a provisional unfinished snapshot. Automatic export performs one indexed run lookup and indexed child reads after execution. It does not inspect the archive population or run calibration. |
| Requested-profile capture | `requested_evidence.py`, `requested_cli.py`; `orch models requested-profile capture`, `ingest-pilot`, `merge`, `attach` | Reuse existing strict capture for supported finalized Codex Rules observations with implementation and reviewed Registry binding. Ordinary Off, Shadow, other backends, malformed/incomplete scope, and checkpoints may have valid operational archives with no portable requested-profile projection. |
| Independent acceptance | Phase 7A protected checker and Phase 7B portable labels; no independent verdict in ordinary `checks` or `task_outcomes` | Operator or authorized separate evaluator supplies artifact, evaluator, result digest and time. Original evidence hash and observation ID bind a separate immutable attestation. |
| Calibration and replay | `requested_calibration.py`, `calibration_stats.py`, `cold_start_evidence.py`; report JSON and `EvidenceLookup.snapshot()` | Produce compatible Phase 7B artifacts directly. Strict provider-confirmed calibration and Predictor inputs are unchanged. No automatic promotion. |

The default Store is resolved by `config.default_db_path()`, normally
`~/.orch/orch.db`. Specify `--db` to avoid ambiguity. Existing physical
schema and columns are described in [db-schema.md](db-schema.md). Archive
location is operator supplied. It remains independent of the installation.
The archive stores a portable allowlisted view plus an optional validated
Phase 7B projection. They are two representations of a single identity.

Attempt windows bound time spent in Orch's Worker-attempt lifecycle. Their
overlap is recorded only when every Worker invocation has usable windows and
launch evidence. Subprocess start/end instants cannot be reconstructed from
elapsed process wall time, so actual process concurrency is null. Configured
slots, structural frontier, recommended Workers and attempt overlap are
different fields. CLI launch evidence and internal provider requests are
different observations. Missing or censored intervals stay unknown. Parallel
role time cannot be subtracted from elapsed time to derive integration cost.
Store does not separately time all admission, integration, merge or framing
phases. `api_equivalent_usd` requires complete attested estimate evidence.
`reported_cost_usd` is the existing attempt-reported value with its original
source, and actual billing and quota remain unknown.

## Portable contract and archive integrity

`orch_execution_observation_v1` carries source, uid, id, provenance,
availability, checkpoint flag, sanitized record, optional Phase 7B row and
content SHA-256. A private `archive.json` holds the random namespace, schema
and mode. Each registered execution gets a fresh random uid before it runs.
The identity is the digest of provenance, source and uid. Numeric run IDs can
repeat across Stores. The observational Phase 7B bridge carries a
`run_id/uid` source-run key, while the native record keeps the numeric
Store ID for local lookup. Restored backups retain the execution marker, and
new identical prompts remain distinct runs. Divergent finalized copies of
one registered run conflict under the same identity. Older native archive
rows with numeric bridge keys are normalized on preparation without changing
the stored original or its acceptance binding. Use a separate archive for each daily
data source when source-level monitoring is important. Controlled cells keep
their Phase 7B source, unit and identity, including cells that never had a
production attempt. Declare case families separately from attempt identities.

`run-<id>.json` and `controlled-<id>.json` are immutable. Checkpoint names bind
the record digest. `label-<id>.json` has its own version, provenance and original
observation checksum. Duplicate publication returns the original document; it
never changes the availability of existing facts. A distinct finalized record
for an existing identity or a contradictory label is rejected. The current
one-label policy records one authoritative independent evaluation per observation.
Additional evaluations can be retained externally with their proofs. They do
not count as independent runs; a future label store may record them without
choosing a winner automatically.

Publication locks the private archive directory, checks the destination,
writes and fsyncs a staged inode, atomically renames it, and fsyncs the
directory. Concurrent exporters use the same lock. A repeated export syncs
the directory again, including after a process stopped just after rename.
Controlled imports serialize source-run uniqueness validation and publication.
A stopped import can be retried with the same manifest. A stopped publication
can leave an ignored `.stage-*` file. Verify or export only committed names.
Directory components are opened without following symlinks. Readers reject
symlinks, multiply linked files, nonregular objects, unsafe owner or mode,
wrong schema, digest, identity, and invalid embedded projections. Use
ordinary copies for backups. The archive trusts the local OS account
and uses cooperative locks. A digest checks integrity against known bytes
and cannot authenticate a source or protect against same-account forgery. Run acceptance outside the
candidate's write scope. The archive is rejected inside the run checkout.
For a new label on a controlled cell, the original cell must already carry
its artifact and evaluator binding. An observational attestation with no
prior delivery binding relies on the trusted operator to match the externally
evaluated artifact to the run. If the selected backend or permission mode can write outside that checkout,
use a separately protected evaluator/archive context and a separate OS account
where independent adversarial isolation is required. There is no new trusted
online execution mechanism.

The projection retains only allowed fields. No prompt, raw source, raw account
identifier, private rollout, subprocess output, path or credential is copied
from run data. Model/effort values are constrained identifiers with common
credential forms filtered. Compatibility hashes are not secret protection for
low-entropy inputs. Do not expose the archive to untrusted readers. Controlled
imports require operator-reviewed Phase 7B input. The format cannot establish
that a dishonest same-account uploader generated a real run.

### Backup and restore

Back up the private archive directory and a SQLite backup of the Store
together. Archive and Store are independently durable. Quiesce writers for a
consistent point-in-time backup. Preserve ownership and modes; copy committed
files and `archive.json`. A SQLite backup includes committed WAL state.

```sh
umask 077
cp -a -- "$ORCH_EVIDENCE_ARCHIVE" "$backup/archive"
python - "$ORCH_DB" "$backup/runs.sqlite" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
with closing(sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True)) as src:
    with closing(sqlite3.connect(sys.argv[2])) as dst:
        src.backup(dst)
PY
orch models archive --archive "$backup/archive" verify
```

Restore into a new location with no concurrent writers. Keep the namespace
manifest with its records, use `verify`, and reconcile against the restored
Store. Compare counts and resulting calibration digests before handover.
Unreferenced staged files may be removed after checking that publishers are
stopped. Repair a corrupt committed item by restoring the known original,
rather than overwriting it with a different observation.

## Periodic operation

Use a fixed archive and Store, retain reconciliation cursors and revisit
pending IDs, then write time-stamped quality/readiness reports. Run Registry
candidate refresh separately and review its diff before any activation.
Calibration and weekly summaries run offline, apart from normal dispatch.

```sh
orch models archive reconcile --db "$ORCH_DB" --after-run "$cursor" --limit 100
orch models archive quality --json
orch models refresh --output "$review_dir"
```

For WSL cron, a possible reviewed entry is
`23 2 * * * /absolute/path/evidence-reconcile.sh`. A user systemd timer can
set `OnCalendar=daily` and `Persistent=true` with a one-shot service invoking
that same script. Windows Task Scheduler can launch
`wsl.exe -d Ubuntu -- /absolute/path/evidence-reconcile.sh`, using the selected
distribution and explicit environment values inside the script. Put absolute
CLI, archive and Store paths in the script, retain stdout and stderr locally,
and serialize backup with writers. No schedules or notifications are installed.

## Eligibility and reporting

Quality denominators are distinct finalized observations visible before
`--as-of`. Controlled family counts are declared identities. Worker-profile
group counts are nonexclusive when work used multiple profiles. Checkpoints,
retries and cancellations are separate counts. Malformed or conflicting data
fails validation before reporting. Incompatible profile groups are separated
by scope digest. The Phase 7B report gives eligible strata, cutoffs and
holdout windows. Freshness estimates use recorded timestamps.

The actual [Phase 7B gates](requested-profile-calibration.md) remain enforced
by its report, including 20 matched training and 20 matched holdout units,
80% overlap and Worker timing coverage, 95% Wilson width at most .40,
finite 95% DKW median bounds, holdout rate gap at most .15, matching profiles
and training freshness within 30 days. The archive readiness wrapper reports
count deficits and impending expiry. The count deficits do not promise
interval precision, overlap, acceptable holdout performance or reviewed
approval. See [consolidated experiments and Phase 8 design](phase7e-benchmarks-and-migration.md).
