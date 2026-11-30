# Phase 8A persistent evidence

Starting main was `cc6fd0fa9381f67e37827817130ae4e3ba65a135`, the merge of
PR #72. Phase 8A adds a manual SQLite import and reporting workflow. The live
Router, Predictor, Scheduler, acceptance checks, budgets, retry and review
policies keep their previous inputs.

## Schema v4 audit

| Existing object | Key and relationships | Role |
| --- | --- | --- |
| `runs` | Autoincrement integer PK. Nullable Registry FK. Legacy `bench_id` is an application link. | Run configuration, lifecycle, topology, execution boundaries, prediction provenance and Phase 7E marker |
| `tasks` | Autoincrement integer PK, run FK and unique `(run_id, key)`. `accepted_attempt_id` is an application link. | Dependencies, task features, settlement, accepted worker and retry count |
| `attempts` | Autoincrement integer PK. Run FK, nullable task and routing FKs. Unique non-NULL `routing_decision_id`. | Requested and observed identity, role, process status, request/usage evidence, predictions, integration and retry facts |
| `checks` | Autoincrement integer PK. Run FK and nullable attempt FK. Index by attempt. | Execution-time checks, including run-level and benchmark checks |
| `run_metrics` | Run PK/FK and nullable task FK for bottleneck. | Run-level cost, timing, retries and utilization |
| `routing_decisions` | Integer PK, run FK, optional task FK and unique `(run_id, sequence_no)`. | Dispatch and abstention, requested candidates and reserves |
| `model_registry_snapshots` | Integer PK and unique content hash. | Pinned Registry metadata used by routing and execution evidence |
| `bench_results` | Autoincrement integer PK. Required bench FK and nullable run FK. | Local benchmark outcomes, case and grader bindings |
| `benches`, `attempt_skills` | Bench integer PK. Skills index/FK by attempt, with no separate skill row PK. | Benchmark scope and attempt skill use |
| `task_outcomes`, `task_rows` | Derived views joined on existing task and attempt IDs. | Predictor and stats inputs, and format 6 export |

Run and attempt IDs are Store-local. The run starts in planning. Attempts
and task state commit incrementally, and a terminal run update records the
final outcome and timestamp. Metrics are written separately. Phase 7E registers
`runs.config_json._evidence_collection` with archive source namespace, mode
and a random execution UID at run creation. The capture then reads one
committed SQLite snapshot. The legacy tables stay the source for detailed local
telemetry and existing reports. They cannot independently establish portable
source identity, external evaluations, or the facts of a Direct Solo execution.

Store uses Python's SQLite connections with WAL for ordinary runtime opens,
SQLite's default five-second busy timeout, row results and short per-operation
commits. Registry pinning and routing decision/attempt insertion each use a
writer transaction. v4 declared FKs but ordinary runtime connections did not
globally enforce them. The importer and v5 Store connections enable FK
enforcement. Migration and backup validate all declared FKs. The v5 upgrade
keeps the existing tables, keys, indexes and views and does no evidence
backfill. Format 6 export and the strict provider-confirmed calibration
projection retain their prior contract. Native v1 portable records keep
`record.schema=4`, the unchanged execution projection, across v4 and v5.

## Physical schema and identity

The exact DDL is in [evidence_schema.py](../src/orch/evidence_schema.py) and
every column is listed in [db-schema.md](db-schema.md). Two tables suffice.

- `evidence_observations` stores each finalized sanitized portable document and
  its original seal. The PK is the existing SHA-256 identity over
  `[provenance, source, uid]`. Unique `(source, provenance, uid)` and
  `(source, provenance, source_unit)` protect the execution and original
  controlled source-unit bindings. A native source unit is `run_id/uid`.
  The namespace is stored inline. Phase 7E binds it in every artifact and gives
  it no independent attributes that require a separate table.
- `evidence_acceptance` stores sealed evaluations with a composite
  `(observation_id, sha256)` PK and observation FK. It preserves the exact
  artifact, evaluator protocol digest, proof, verdict, evaluation and
  availability times, manual/independent provenance, test execution and
  integrity flags. Functional correctness can remain unknown. A successful
  process exit, an accepted attempt and a Reviewer score have no authority to
  create an independent evaluation.
- First receipt time and the optional source-envelope digest are recorded on
  each row. The envelope is the managed archive manifest or the original
  controlled requested-profile artifact. A standalone sealed object has no
  outer envelope. Replay uses the original evidence availability. To freeze a
  new report, save its canonical input digest and record the receipt boundary
  used to construct it.

The nullable unique `local_run_id` FK is set only on an explicit
`--link-native` import. The Store run must carry the same source, mode and
execution UID and reproduce the same normalized Phase 7E facts. An absent
matching marker leaves the link NULL, including when an unrelated execution
has the same numeric run ID. A matching marker with contradictory facts
rejects the import. A backup or moved file keeps the same markers and
observation IDs. Forks that allocate new execution UIDs stay distinct.
Conflicting facts for the same UID fail closed. Choose native linkage on the
first import into a Store. A later request that would change an established
binding is an explicit conflict.

Timestamp range, required fields, allowed cohort and result values, foreign
keys and uniqueness are enforced in SQLite. The importer and report adapter
also apply the existing versioned allowlist, chronology, evaluator,
artifact-binding, identity and digest checks. Report consumers and returned query rows check the extracted source and
inspection dimensions against the validated seal. Inspection and import
also verify the required v5 table and index definitions. The sealed JSON
carries the complex task, invocation, model identity, dependency and topology data,
retries, latency, token/cost provenance and explicit missing fields. It avoids
flattening per-attempt data or copying the local raw telemetry schema.
Only the identities, relations and common inspection dimensions have typed
columns. Worker profile filters match unanimous recorded requested dimensions.
Mixed or missing Worker values remain SQL NULL in those dimensions. Exact process
concurrency stays unknown when unavailable, even if attempt overlap exists.
Provider-confirmed attribution remains subject to its separate evidence
contract.

## Transaction and trust contract

Each file or complete visible archive inventory is one atomic import. Import
captures the committed archive names once. An archive publication that happens
later is eligible on the next attempt. The importer serializes competing
writers with `BEGIN IMMEDIATE`. Each success counts new records and exact
duplicates. The first unsupported, conflicting, rejected or missing-reference
record aborts the input and identifies its category. A failure can report the
validated prefix, with committed counts explicitly zero. The input file or
archive remains available to diagnose and retry the rejected evidence.
A dry run copies the Store through SQLite to a private disk-backed snapshot in
the system temporary directory. It releases the source snapshot before
validation and consumes temporary disk space proportional to the Store.
Large imports hold the target writer lock through validation and commit.
A competing writer can hit SQLite's busy timeout. WAL readers retain their
own snapshots. Use bounded inputs on a disposable offline database.

Exact repeats preserve the first receipt and provenance and perform no
row changes. A different seal under the same observation ID is rejected.
Provisional checkpoints and incomplete controlled rows are counted in the
import response and kept in the archive. The registered UID is kept across provisional and terminal states.
After the execution commits, Phase 7E reconciliation can publish the final
sealed `run-<observation-id>.json` if the original export was interrupted.
Import that final document and any later bound label. An old checkpoint
for the same ID still registers only as provisional and cannot alter the final row.

Additional compatible evaluations are kept as distinct sealed labels.
Incompatible label verdicts, integrity or functional-test flags within the
same provenance, and evaluations of a different deliverable, cause an
explicit conflict. A manual opinion and an independent result can coexist
for the same deliverable. Reports choose the earliest available independent
evaluation, with a digest tie-break, and quality can show the earliest
manual opinion when independent evidence is unavailable at the cutoff.
Requested-profile calibration excludes manual opinions automatically.
The v1 format has no supersession directive. Keep contradictory or explicitly
superseded evaluations with their original proofs outside the eligible input
until the evaluator and archive publish a reviewed resolution under a
supported contract. Importers do not replace the first evaluation.

Controlled, observational and synthetic cohorts retain their original
provenance. Synthetic rows can appear in diagnostic quality totals and cannot
enter real calibration or readiness. An observational row cannot declare a
controlled case family. Requested-profile analysis uses local request
verification under the Phase 7B rules. It stays separate from provider
identity calibration. The sanitized format carries no private prompts,
credentials, headers, raw account IDs, raw rollout contents, raw source code
or paths from execution telemetry. Use private DB and backup directories.
A digest checks integrity against known bytes. The publisher, operator and
evaluator remain in the same-OS-account trust boundary unless independently
isolated. A same-account writer can forge or replace SQLite files and archive
objects. There is no producer authentication in these artifacts.

## Operator workflow

Commands always require an explicit Store path and write JSON to stdout.
The source can be a managed Phase 7E archive, a sealed v1 observation,
a sealed v1 acceptance label, or a validated Phase 7B controlled artifact.
Legacy standalone observational artifacts with numeric source IDs need the
Phase 7E archive binding first. Exit status 2 reports validation, migration,
import or parity failure.

```sh
umask 077
orch models evidence-db --db "$source" inspect
orch models evidence-db --db "$source" backup "$backup"
orch models evidence-db --db "$backup" inspect
orch models evidence-db --db "$backup" backup "$candidate"
orch models evidence-db --db "$candidate" migrate
orch models evidence-db --db "$candidate" inspect
orch models evidence-db --db "$candidate" import "$archive" --dry-run
orch models evidence-db --db "$candidate" import "$archive"
orch models evidence-db --db "$candidate" import "$archive"
orch models evidence-db --db "$candidate" query --provenance controlled --limit 12
orch models evidence-db --db "$candidate" labels "$observation_id"
orch models evidence-db --db "$candidate" quality --as-of "$cutoff"
orch models evidence-db --db "$candidate" prepare --output "$prepared"
orch models evidence-db --db "$candidate" readiness --cutoff "$cutoff" --output "$readiness"
orch models evidence-db --db "$candidate" parity "$archive" --cutoff "$cutoff"
```

Use UTC or another explicitly zoned ISO 8601 timestamp. Readiness and parity
accept `--until` for an exclusive holdout end. Query also accepts `--id`,
`--source`, `--local-run-id`, `--backend`, `--model`, `--effort`,
`--task-category`, `--topology`, `--outcome`, `--since`, `--until` and
`--verdict`, including `unlabelled`. Evidence time uses an inclusive start
and exclusive end. Results are ordered by availability and ID. Use a
dedicated candidate for exact parity with a single archive. A candidate with
additional observations or labels is expected to differ.

Inspect opens SQLite in read-only mode and checks schema, integrity and
foreign keys. Backup uses SQLite's backup API, so it includes committed
WAL contents and excludes uncommitted writes. It validates the output,
syncs a private staged database and publishes it without overwriting the
destination. An interrupted backup can leave a private `.orch-backup-*`
staging file. If interrupted between publishing and removing the staged name,
the named image can still have two links and is rejected as an aliased Store.
Take a fresh backup at a separate path in that case. Inspect the named
destination before using it. Never copy only the main file of an active WAL
database. Offline Store files must be regular and unaliased. Backup target
directories must be canonical and existing target names are never followed
or overwritten.

Migration acquires SQLite's writer reservation before validation, backup
and DDL. It validates the result and commits the new schema and
`user_version` together. A lock timeout, permission error, disk-full error
or interruption rolls back the unfinished transaction. Backup storage must
have space for a full SQLite image as well as the database's journal or WAL.
SQLite handles rollback or WAL recovery on the next normal open. Integrity
or FK failures require restoration or separate repair. Each attempt takes
a fresh recovery snapshot under the same writer lock as the upgrade.
A prior backup is kept and an occupied name is skipped with a numeric suffix.
Use the backup name emitted by the successful migration, since earlier
attempts may predate later writes to v4. The explicit migration preserves
the selected database's journal mode. Normal v4 CLI runs stay on v4. Fresh Stores are v5.

For any future approved production cutover, stop Orch writers and old
processes before taking the final backup and keep them stopped through
validation. Concurrent SQLite readers in WAL mode can retain their old
snapshot. Legacy processes already holding a writable connection must exit
before upgrade. A v4 binary opened after v5 rejects writers, and its
documented read-only views remain readable. The reverse schema migration is
unsupported. To recover, keep the upgraded DB and any SQLite sidecars
together or take another verified backup of the upgraded state. Restore the
verified pre-upgrade backup via the backup command to a **new path**, inspect
the result, and select that path explicitly. Restore before v5 begins
accepting new execution writes if lossless rollback is required. Restoring
an older SQLite snapshot after further writes omits those writes. Archive
re-import can recover portable evidence on a new v5 candidate, but cannot
restore arbitrary post-backup execution state. Do not move or delete live
WAL/SHM files individually.

## Historical verification

The original Phase 7A archive was copied byte-for-byte. An archived Schema
v4 controlled-run Store (`09-C-C/run.db`) was backed up via SQLite, then a
copy was migrated and used for the imports. At the archived cutoff
`2026-11-28T09:30:00Z`, dry-run predicted 12 observations and 12 labels.
The first import committed those counts. The second found 12 exact
duplicates in each table and committed zero. All controlled rows had NULL
local linkage. The exploratory Task A provenance remains in the original
Phase 7A records and outside the 12 controlled cells.

Exact equality covered the sealed observations and labels, the canonical
Phase 7B artifact, quality, and readiness. This includes IDs and source
digests, requested and locally confirmed profiles, task strata, all original
resource and timing evidence, failure/exclusion reasons, family assignments
and eligibility. The CLI wrapper adds database metadata. The prepared,
readiness and offline ranking replay files were byte-identical to the
previous Phase 7E artifacts. A mixed disposable Store with another 100
synthetic observations and 25 manual labels produced the same prepared and
readiness files.
The sealed canonical evidence digest was
`e00be3402c0e4373379d5acc4445c74c409afb4e18656211bc1c4edd2113049e`.
The prepared file SHA-256 was
`284b0ad532085bf7085f630077ea80cd8232ed23f57b3f0d93a62e85a85b8f12`.
The readiness file SHA-256 was
`05a8b6ea8b08bad3b6583f5de0ae94fd1f4af1ea08284df3e83400d598f8aeec`.

There were 10 independent delivery passes and 9 operational passes, with
11 of 12 locally confirmed Worker attributions and zero held-out families.
Fixed Low Task A remains a functional failure. Fixed Low Task C remains an
integrity failure with unknown correctness because tests did not execute.
Direct Solo Task C retains its independent pass and incomplete invocation
attribution. All 12 cells had recorded token totals (2,260,348 overall).
Eleven had complete API-equivalent cost (USD 0.11039662 summed across those
11). The remaining cost is incomplete at cohort level and unavailable for
the affected cell. The database preserves partial resource records in other
imports as well.

Each of the three comparable strata reproduced 1 matched training family
and 0 matched holdout families. With the existing pair still fresh and
compatible, each stratum needs at least 19 additional matched training
families, 20 matched holdout families and 78 additional observations across
the two arms. Count is one gate. Freshness, matched overlap, outcome and
latency coverage, statistical precision, holdout agreement and independent
review still apply. No measured projection was used.

A legacy format 6 export from main against the v4 snapshot and one from
Phase 8A against its migrated copy were byte-identical, with SHA-256
`f2c95f5a819fcfa13d3d0a68b3eae4adaf3aa3c55a63999d764e4762d313464d`.
Strict provider-calibration artifacts matched after removing creation time,
including analysis digest
`8574a0f18e27266a23b6c5407bc7b740a6af2d637f6efbebd2680a34a9cdc32c`.

## Query plans and measurements

Observed `EXPLAIN QUERY PLAN` access paths:

| Query | SQLite plan |
| --- | --- |
| Observation ID | PK autoindex search by `id` |
| Source namespace or unit | Unique source binding indexes start with `source`. An availability sort may still be needed |
| Local run binding | Nullable unique index on `local_run_id` |
| Full requested Worker profile | `idx_evidence_observations_profile(backend, model, effort, available_at, id)` equality prefix, then ordered range |
| Availability window | Range search on `idx_evidence_observations_time(available_at, id)` |
| Acceptance by observation | `evidence_acceptance` primary-key search with a sort confined to that observation's labels |
| Provenance, task category, outcome or topology alone | Residual predicates during an availability-ordered scan |
| Entire offline calibration input | Full observation traversal with indexed label joins and evidence validation |

There are no secondary label, outcome, or task category indexes. These
dimensions are inspected offline, and the profile and time indexes already
bound the most common selective requests. The Router has no path to these queries.

The benchmark used WSL2 Linux 6.18.33 on an AMD Ryzen 7 7840H, Python
3.13.18 and SQLite 3.54.1, on the Linux filesystem. Each dataset had three
sanitized Worker attempts per run, a median 5,560-byte observation and a
25% manual-label rate with a median 655-byte label. Each batch had three
samples, so its p90 is the largest of three. Indexed queries ran 31 times
per copy using a warm connection. Initial, duplicate and incremental
measurements include real archive reads, validation and Store transactions.
Incremental batches add 1%. Migration includes preflight, validated backup
and post-upgrade validation on a small v4 fixture. Report-input timing
includes full payload validation and quality aggregation. These synthetic
rows are intentionally ineligible for calibration.

| Observations | Migrate ms | Initial ms | Duplicate ms | Increment ms | Observations/sec | DB bytes | Index bytes |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 13.94 / 15.35 | 56.70 / 59.29 | 54.06 / 54.75 | 5.73 / 6.88 | 1,764 | 856,064 | 90,112 |
| 1,000 | 13.66 / 13.86 | 510.38 / 517.18 | 545.89 / 546.36 | 13.41 / 16.19 | 1,959 | 7,196,672 | 667,648 |
| 10,000 | 15.05 / 15.19 | 5,315.77 / 5,595.28 | 5,816.84 / 5,907.31 | 74.47 / 78.61 | 1,881 | 70,762,496 | 6,586,368 |
| 100,000 | 13.57 / 13.68 | 57,836.11 / 58,906.97 | 56,268.84 / 57,751.94 | 658.47 / 797.30 | 1,729 | 706,306,048 | 65,658,880 |

| Observations | Observation lookup ms | Profile query ms | Time window ms | Label lookup ms | Report inputs and quality ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 0.023 / 0.029 | 0.099 / 0.172 | 0.138 / 0.156 | 0.159 / 0.203 | 14.89 / 15.37 |
| 1,000 | 0.022 / 0.028 | 0.277 / 0.336 | 0.275 / 0.297 | 0.163 / 0.305 | 144.33 / 144.87 |
| 10,000 | 0.023 / 0.040 | 0.292 / 0.358 | 0.294 / 0.354 | 0.168 / 0.211 | 1,566.69 / 1,636.65 |
| 100,000 | 0.021 / 0.027 | 0.593 / 0.776 | 0.581 / 0.701 | 0.163 / 0.247 | 15,262.25 / 15,294.83 |

Times are median / p90. Profile and window queries return at most 100
metadata rows. Index sizes come from SQLite `dbstat` and include the
observation uniqueness and secondary indexes. The acceptance primary tree
contains label rows and is included in the database size. Reproduce with
`PYTHONPATH=src python tests/benchmark_persistent_evidence.py --directory "$scratch"`.

## Regression and runtime compatibility

Python 3.10.22 and Python 3.13.18 each passed 916 tests with zero failures
or skips in ordinary WSL with `ORCH_REQUIRE_ISOLATION=1`. Nine dedicated
Bubblewrap tests also passed. The first runs inside the Codex sandbox
failed seven namespace tests per interpreter with
`isolation_system_path_untrusted`. Those runs also exposed a legacy
unversioned score fixture compatibility issue, which was fixed, and
errors in the new migration test fixture, which were corrected.

Paired fake-agent workloads across v4 and upgraded v5 Stores matched
execution, request and check outcomes, retries, fixed Planner/Worker/Reviewer
profiles, predictions, topology advice and Rules reservations. Rules runs
covered mandatory Reviewer failure. The full suite also covered default
selection, scheduling, cold-start and topology replay, budget admission,
workspace and export behavior. Standalone Python 3.10 CLI runs passed 3/3
on current main and 3/3 on the installed v5 wheel. The historical WSL
subprocess timeout did not recur in those trials.

Ruff passed on the new code. Its full-repo result matched main's 67
existing diagnostics with the installed Ruff configuration. Compilation,
wheel building, clean installs, dependency checks and installed CLI
backup, migration, import and parity passed under both Python versions.
The actual production DB, Registry, installation and authentication were
left untouched. Adaptive Live remains disabled.

## Phase 8B and 8C handoff

Phase 8B can add automatic ingestion through the same importer contract.
The terminal execution update commits before metrics and Phase 7E capture.
Phase 7E publishes the sealed artifact atomically after taking a Store
snapshot. Keep these commits independent. Reconcile registered runs to
recover missing exports, then import committed archive objects to recover
a missing database write. A crash during publication may leave a staging
file or an observation awaiting its label. Once the observation and label
are durably published, retry them by their sealed IDs. A crash during import
rolls back the incomplete batch. Concurrent retries serialize and become
duplicates. When the evidence DB is unavailable, retain the archive and
resume ingestion later. Late acceptance remains separate evidence and
does not alter the execution record. This recovery works without another
schema redesign or a live-dispatch write.

Phase 8C can read validated observations and labels to build immutable
reviewed estimates for requested-profile, operational and independently
verified delivery success, latency, token and cost distributions, and
cost per verified successful delivery. Bind the snapshot to evidence
digests, scope, cutoff, holdout, policy and independent review. Include
uncertainty, coverage and freshness. `EvidenceLookup.snapshot()` should
retrieve one reviewed candidate through a bounded scope-and-digest index
and retain the independent binding, validation and review checks.
Topology estimates require their own strategy-specific contract for actual
role profiles, Worker capacity and overlap, graph and ownership strata,
integration outcomes, measurement completeness and paired held-out families.
Profile-only reports cannot authorize topology decisions.

Before evidence-driven routing, gather eligible fresh families, pass the
existing statistical, precision, coverage and holdout gates, obtain
independent review of the frozen artifact, and separately verify the
materialized lookup and offline/Shadow behavior. Production migration and
any subsequent routing promotion require their own approval and rollback
rehearsal.

## Independent pre-PR review

The review started from implementation commit
`2f0e780d661c95a39556828c123cdb5dd59cf633` with PR #72 merged on main.

- **High — stale recovery snapshot.** A retry could reuse a valid v4 backup
  that predated later commits. Each migration now publishes a fresh snapshot
  under its writer lock and reports the selected backup path. A regression
  test verifies that a new run committed between attempts reaches the new
  backup and that the first backup is byte-identical.
- **High — incomplete v5 could pass preflight.** Inspection, imports and
  report readers check both evidence tables and their exact index definitions.
  Migration validates the required evidence objects before publishing v5.
  Injected errors, commit refusal, lock contention, backup permission
  failure, SQLite's page limit and process interruption leave v4 intact.
- **Medium — extracted metadata could drift from the seal.** Inspection of
  returned observations and report preparation now verify source-unit and
  indexed dimensions against the sealed document. Verdict queries check
  their matching labels. Runtime v5 and evidence connections enforce foreign
  keys. A filtered query validates returned rows, while whole-input report
  preparation checks every observation.
- **Medium — dry-run memory and redundant validation.** Preview uses a
  private disk-backed SQLite copy. Duplicate import still validates the
  supplied document and matches the stored canonical bytes and indexed
  projection. It no longer parses and validates the same observation a
  second time on that duplicate path.
- **Medium — sensitive attempt identifiers.** The portable allowlist now
  applies to requested-profile attempt IDs. Synthetic secret, resealed
  provenance-mismatch and observational case-family fixtures are rejected.
  These checks do not authenticate a publisher with access to the same OS
  account.

The installed baseline v4 wheel successfully ran `runs`, `show`, `stats`,
`bench report`, `routing show` and anonymized export against v5. The export
matched its v4 counterpart byte-for-byte. The old model-evidence report
rejected v5. Old `rate`, `exclude` and new-run commands, including a Shadow
run that would write Registry and routing records, rejected v5 before
mutation. The v5 file hash stayed identical. Fresh old-wheel initialization
created v4. On v6, both binaries allowed legacy `runs` inspection and
rejected updates. The v5 migration command also rejected v6.

A new disposable migration reproduced the original 12 observations and
12 acceptance labels. Repeat import committed zero. Sealed evidence,
quality, readiness, canonical calibration input and offline replay matched
the archived results. The additional 100 synthetic observations and 25
manual labels again left real calibration and readiness byte-identical.

The review repeated the 100,000-observation benchmark on WSL2 with Python
3.13.18 and SQLite 3.54.1. Three initial batches measured 47.45 s median
and 90.35 s p90. Three duplicate batches measured 36.21 s median and
36.73 s p90. The first initial sample ran during other verification. The
database and index allocation were unchanged at 706,306,048 and 65,658,880
bytes. A validated identity lookup measured 0.173 / 0.208 ms median / p90,
and 100-row profile and time-window queries measured 14.20 / 14.85 ms
and 14.27 / 15.56 ms. Label lookup measured 0.191 / 0.222 ms. The same
indexes serve these queries. Payload validation now dominates the bounded
metadata reads.

On a profiled 1,000-observation repeat, observation validation calls fell
from 3,250 to 1,250 and digest verification calls from 5,251 to 3,001.
After the fix, archive iteration cumulated 0.57 s of a 0.79 s profiled run.
Overlapping component times included 0.49 s for observation validation,
0.17 s for archive reads, 0.13 s for canonical serialization, 0.11 s for
digest verification, 0.07 s for JSON parsing and 0.013 s inside SQLite
execute calls. Duplicate import uses indexed lookups only for input IDs and
avoids row writes and index maintenance. The extra initial-import time
includes inserts, index updates and commit I/O. Those costs were not
separately instrumented. A 12-observation dry run against the 706 MB Store
used 40,924 KiB peak RSS, down from 779,980 KiB. The temporary filesystem
still needs room for the snapshot and its transaction journal.

The final full suites each passed 930 tests in ordinary WSL with required
isolation and zero skips. All nine dedicated Bubblewrap tests passed. The
first review runs failed one missing-database CLI test per interpreter
because the new file-identity check changed the error type. The fix
restored the CLI exit behavior. Standalone Python 3.10 fake runs passed
3/3 on baseline and 3/3 on v5. The historical subprocess timeout did not
recur. Ruff matched the main baseline at 67 findings. Both clean wheel
installs passed dependency, compilation and offline CLI checks.
