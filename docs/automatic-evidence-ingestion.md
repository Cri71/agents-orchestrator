# Phase 8B automatic evidence ingestion

Starting main was `adccca636eb2665804d5fc311fe76c31e0349b6e`, the merge of
PR #73. Phase 8B keeps SQLite Schema v5 and export format 6.

## Execution and durability boundaries

The CLI resolves the independent execution Store from `--db`, `ORCH_DB`, or
`~/.orch/orch.db` in that order. It does not infer a Store from the checkout.
`Supervisor` registers the configured archive namespace and an execution UID
at run creation. The Planner writes the accepted task graph to `tasks`.
Scheduler placement, dispatch, attempts, checks, retry settlement and workspace
integration commit through the existing Store. Reviewer and final checks then
feed the existing execution verdict. `Supervisor.run` commits terminal status
and `finished_at`, then writes metrics before requesting Phase 7E capture.

`evidence_collection.capture` reads the execution in a SQLite snapshot.
`Archive.publish` validates and atomically publishes the sealed portable
observation with its stable ID. The new handoff reads that identity and its
optional label directly from the archive. It can recover a previous publication
whose outcome was already a duplicate. `evidence_db.import_records` then uses
the Phase 8A insertion, identity, native binding, label validation and conflict
checks. Its SQLite commit is the durable acknowledgement. An ingestion result
or log is emitted only after commit returns. The original archive is retained.

Ordinary publication and ingestion occur after terminal persistence. Ingestion
does not run before dispatch, in the Scheduler, or inside a worker retry.
It records terminal successful, failed, cancelled and partial runs, including
failed checks and recovered retries, exactly as Phase 7E observed them. One
failed check can coexist with a terminal `done` verdict under existing
execution policy. Reviewer assessment and a successful invocation do not
create an independent delivery label. Sudden process disappearance alone
cannot establish an outcome. A run with no committed terminal record stays
unfinished and may be exported as a provisional checkpoint.

## Daily use and effective configuration

Both features are off by default. Persist these settings in a trusted shell
profile or a per-project launcher. Keep the archive and evidence destination
outside project checkouts. Relative paths are interpreted from the invoking
directory, regardless of `orch run -C`. Use canonical paths with no symlinks.
An empty environment value leaves the corresponding feature disabled.

```sh
export ORCH_EVIDENCE_ARCHIVE="/absolute/private/archive"
export ORCH_EVIDENCE_DB="/absolute/private/evidence.db"
orch models archive init
orch models evidence-db --db "$ORCH_EVIDENCE_DB" inspect
orch models archive ingestion-status
orch run --no-tui "Your ordinary task"
orch models archive ingestion-status --observation "$observation_id"
orch models evidence-db --db "$ORCH_EVIDENCE_DB" query --id "$observation_id"
```

Use `orch models archive init` once for a new archive. Preserve `archive.json`
and committed files if relocating it. The evidence DB must already exist and
be v5. Automatic ingestion never creates or migrates it. To provision a
separate, empty Store deliberately at a confirmed unused path, run
`orch --db "$destination" runs`, then verify it with
`orch models evidence-db --db "$destination" inspect`.
Selecting the same file for both settings uses the normal execution Store. When the execution
CLI is told to use a new path, ordinary execution Store initialization still
applies. A separate destination can aggregate several archives and independent
source Stores. Native linkage requires the original run marker and facts in the
destination. An unrelated run with the same local numeric ID is left unlinked.

Per-run `--evidence-archive PATH` and `--evidence-db PATH` override the shell.
`--no-evidence-ingestion` disables persistence alone. To disable both for one
run, pass `--no-evidence-collection --no-evidence-ingestion`. To disable
automatic ingestion persistently, unset `ORCH_EVIDENCE_DB` and remove it from
the launcher or shell profile. The archive remains usable. Change database or
archive selection explicitly and run reconciliation from the start. There is
no shared progress file that can carry authority to a different database.

A run reports an evidence ID and an independent ingestion status. A missing,
busy, incompatible or unwritable destination leaves the sealed evidence
available for retry. The SQLite writer busy timeout is 200 ms per busy
operation on this path. There is no internal retry loop. Phase 8A explicit
manual import retains its own timeout and whole-input atomicity.

### Late acceptance and reports

An operator still performs independent evaluation outside the candidate's
write scope. Attach the result with hashes from the evaluator, the evaluated
artifact, and its proof. With ingestion enabled, attachment ingests the
sealed observation and label together. It emits the unchanged sealed label
as JSON on stdout and its ingestion diagnostic as structured JSON on stderr.
An ingestion failure leaves the published label available for reconciliation.

```sh
orch models archive attach "$observation_id" --verdict functional_pass \
  --artifact "$artifact_sha256" --evaluator "$evaluator_sha256" \
  --proof "$proof_sha256" --observed-at "$evaluated_at" \
  --independent --integrity-confirmed
orch models evidence-db --db "$ORCH_EVIDENCE_DB" labels "$observation_id"
orch models evidence-db --db "$ORCH_EVIDENCE_DB" quality --as-of "$cutoff"
orch models evidence-db --db "$ORCH_EVIDENCE_DB" prepare --output "$prepared"
orch models evidence-db --db "$ORCH_EVIDENCE_DB" readiness --cutoff "$cutoff" --output "$readiness"
```

Use `models archive show` for the sealed topology, complexity, attempt,
Worker, integration and resource details of one observation. The existing
quality reports group recorded model, effort, backend, task category,
topology, provenance and outcomes. They expose acceptance, local attribution,
timing and resource coverage with their existing denominators. They preserve
unknown values and censored observations. Performance materialisation and
reviewed calibration approval remain separate.

## Recovery, limits and status

Recover a missing export first from the registered execution Store, then
ingest by observation ID or page. Reconciliation executes no models.

```sh
orch models archive reconcile --db "$execution_db" --run-id "$run_id" --checkpoints
orch models archive ingest --observation "$observation_id"
orch models archive ingestion-status --observation "$observation_id"
orch models archive ingest --limit 100
orch models archive ingest --limit 100 --after "$next_after"
```

The Phase 7E capture command also supports batches with `--after-run` and
`--limit`. A run started without a valid archive registration has no stable
marker for that archive. Review those cases against the existing native
or controlled adapter contracts. Never invent the missing marker,
measurements or an evaluator. Use the existing controlled adapter for
historic benchmark and Direct Solo records. A Phase 8A single sealed artifact
or controlled bundle can still be imported using `models evidence-db import`.

- Exact targeted ingestion reads only the two possible observation filenames
  and the acceptance filename. It performs no directory inventory.
- An explicit reconciliation page lists the committed managed filenames,
  groups observation and label by stable identity, then validates the selected
  objects. It reads at most 1,000 groups per invocation. A pending observation
  and its currently available label share one writer transaction. Each group
  commits independently. A conflict cannot roll back earlier committed groups.
  Before writing, recovery syncs the archive directory to finish a publication
  whose process may have stopped just after rename. It checks destination
  identity across inspection and commit. Use the maintenance window when moving
  or replacing a Store, including its SQLite sidecars.
  Known sealed duplicates are verified through indexed reads without a writer
  reservation and the same read snapshot checks their existing native bindings.
  No full historical validation runs under the writer lock.
- The page cursor is a lexicographic scan position, never evidence of commit.
  Store progress is the matching committed observation and label identity and
  digest, with their original receipt timestamp. This naturally scopes
  progress to the actual destination data and seal contract. A restored Store
  is checked against its own surviving rows. Start fresh sweeps with no cursor
  to find older IDs or late labels published behind an earlier cursor.
- Before publishing, retry Phase 7E export from a finalised registered run.
  After publishing, retry ingestion by ID. A crash before commit leaves no
  half-group. A crash after commit but before the result is observed becomes
  an exact duplicate on replay. A label discovered before its observation is
  reported pending until the observation arrives.
- Retry transient unavailability and contention explicitly. A sealed conflict,
  corrupt record or unsupported version is reported against its ID and kept in
  the archive for operator review. Repeated ordinary runs never queue retries
  for unrelated conflicts. Provisional checkpoints are diagnostically counted
  and never write a final row.

Status is read-only. The JSON exposes whether the options are enabled,
archive namespace and manifest digest, a digest of the selected destination
path, schema version, selected scope, first committed receipt coverage,
duplicates, pending observations/labels, conflicts, provisional objects and
the result of the current page. The path digest identifies the selected
location, not a database incarnation. A new database at that path is assessed
by its own committed rows. A page result never claims global synchronisation,
including when continuing a cursor. The last known receipt covers the entries
examined by that command. Reconciliation reports new committed counts.
Exit values are 0 for a completed page, 2 for invalid configuration, 3 for
partial observation or pagination, 4 for a deferred dependency or destination,
and 5 for validation rejection or conflict. An exit 4 or 5 can still report
earlier committed groups. `attach` exits 4 for deferral, 5 for validation or
conflict, and 2 for an unsupported destination after publishing its label.

Independent acceptance and native execution facts remain separately preserved.
Import trusts the local OS account that can write the archive and Store.
Seals detect changed content and carry provenance. They do not authenticate
the producer. Keep managed directories private and publish independent
acceptance from a protected evaluator context. User prompts, credentials,
account identifiers and raw execution output are outside the portable
allowlist.

### Optional WSL maintenance

A local periodic script can call the read-only source reconciliation and a
bounded database sweep, following `next_after_run` and `next_after` until the
chosen window ends. Record output in a private directory and alert on exits 4
and 5. Start each periodic full sweep from the beginning. Where only a few IDs
are known to be missing, target those explicitly to avoid listing the archive.
For example, after creating a private script with the explicit settings, a
future WSL crontab can contain `15 2 * * * /usr/bin/flock -n /absolute/private/orch-maintenance.lock /bin/bash /absolute/private/orch-reconcile.sh`.
Include `models evidence-db inspect` and WAL-aware `backup` for periodic
integrity checks and snapshots. This phase installs no service or schedule.

For a complete pass, start with no cursor, page to the end, and retain all
deferred or conflicting results. A second pass with publishers quiesced
verifies each eligible archive identity and label against the selected Store.
For multiple archives, run one sweep for each namespace. The optional
maintenance job can use the same bounded loop. The following Bash commands
use the configured archive and destination.

```bash
after=()
unresolved=0
while :; do
  status=0
  page=$(orch models archive ingest --limit 100 "${after[@]}") || status=$?
  printf '%s\n' "$page"
  case "$status" in
    0|3) ;;
    4|5) unresolved=1 ;;
    *) exit "$status" ;;
  esac
  cursor=$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("next_after") or "")' <<<"$page")
  if [[ -z "$cursor" ]]; then break; fi
  after=(--after "$cursor")
done
test "$unresolved" -eq 0
```

A successful pass covers the selected archive objects, including their
digests, and does not imply that the Store contains no additional evidence.
Check `orch models archive verify` and
`orch models evidence-db --db "$ORCH_EVIDENCE_DB" inspect` independently.
Use `ingestion-status --observation "$id"` and `ingest --observation "$id"`
for specific pending observations or acceptance labels. Run
`models evidence-db quality` and `readiness --cutoff "$cutoff"` against
the same explicit Store.

## Separately approved production deployment

1. Inventory the executable and installed package with `command -v orch`,
   `pipx list` and `pipx runpip orch show orch`. Record the installed artifact
   or its source commit and SHA-256 for rollback. Inventory the resolved
   execution Store and archive paths, and inspect each Store with
   `orch models evidence-db --db "$file" inspect`. Confirm the selected Registry
   snapshot, authentication mode and active Orch writers without printing
   credentials. An old executable may lack the evidence-db command. Use the
   reviewed candidate wheel in a disposable environment for preflight.
2. Build from the intended reviewed, merged commit. Exporting the commit with
   Git embeds its revision via `export-subst`. A wheel built directly from a
   plain checkout without that export stamp still collects operational
   evidence, but compatible Rules observations may lack implementation
   attribution for the requested-profile projection. Build and verify the
   pinned artifact before installing it. Editable source reports the
   commit only when the packaged source and build declarations are clean.
   A revision stamp identifies the exported Git source. It is not a
   signature or an attestation that someone did not modify an extracted tree.
   Build immediately from a newly created private export and retain the wheel
   digest with the reviewed commit.

   ```sh
   set -o pipefail
   build_dir=$(mktemp -d)
   git archive "$reviewed_commit" | tar -x -C "$build_dir"
   test "$(cat "$build_dir/src/orch/data/source-revision.txt")" = "$reviewed_commit"
   (cd "$build_dir" && uv build --wheel --out-dir "$wheel_dir")
   sha256sum "$wheel"
   python3 -c 'import sys, zipfile; print(zipfile.ZipFile(sys.argv[1]).read("orch/data/source-revision.txt").decode().strip())' "$wheel"
   # After deployment approval, with an absolute wheel path
   pipx install --force "$wheel"
   command -v orch
   pipx runpip orch show orch
   orch models archive ingestion-status --help
   ```
3. Quiesce old writers. Take a fresh validated SQLite backup, back it up to
   a disposable candidate path, migrate the candidate and verify inspection
   and preserved execution reports. After approval, explicitly run migration
   against the intended Store and save the fresh locked backup path emitted
   by the command.

   ```sh
   orch models evidence-db --db "$store" inspect
   orch models evidence-db --db "$store" backup "$backup"
   orch models evidence-db --db "$backup" inspect
   orch models evidence-db --db "$backup" backup "$candidate"
   orch models evidence-db --db "$candidate" migrate
   orch models evidence-db --db "$candidate" inspect
   # Only in the approved, quiesced cutover
   orch models evidence-db --db "$store" migrate
   orch models evidence-db --db "$store" inspect
   ```
4. Validate the original pilot and import the historical evidence before
   other sources when checking exact parity. This step uses the original
   managed archive without altering its contents. Expect 12 observations
   and 12 labels, then zero new rows.

   ```sh
   orch models archive --archive "$pilot_archive" verify
   orch models archive --archive "$pilot_archive" ingest --evidence-db "$destination"
   orch models archive --archive "$pilot_archive" ingest --evidence-db "$destination"
   orch models evidence-db --db "$destination" parity "$pilot_archive" --cutoff 2026-11-28T09:30:00Z
   ```
5. Configure the intended daily archive and v5 evidence destination using the
   daily-use commands. Keep existing profile, topology, checks and routing
   arguments. Inspect effective settings. For the separately approved first
   real run, use a small non-production repository with a deterministic
   checker, such as adding a known text fixture. Run with the operator's
   already approved arguments and check the execution, archive and DB by the
   emitted ID. Obtain independent acceptance externally, attach it, and repeat
   targeted ingestion to verify idempotency. Check metrics and report coverage.
   A solo fixture with one Worker attempt and Reviewer enabled plans three task
   CLI launches on success: one tagger, one Worker, and one Reviewer. Budget
   refusal or failure can reduce that count. CLI version probes are separate.
   Confirm that the subscription can cover those three launches, or sum
   `(input_tokens × input_rate + output_tokens × output_rate) / 1,000,000`
   for each role using the pinned Registry's USD-per-million rates. Use the
   approved role-specific token allowances for a conservative planning estimate
   and count no cache discount up front. Reconcile actual usage afterward.
   This estimate is not a bill or a provider-enforced cap. Record the actual
   profiles, allowances and total before requesting execution approval.
   Profile verification, if needed, requires separate approval.

   ```bash
   # Bash array approved_profile_args contains the existing explicit profile,
   # authentication and routing options for this acceptance exercise.
   orch --db "$execution_db" run -C "$fixture" --no-tui --topology solo \
     --max-attempts 1 --check "$checker" "${approved_profile_args[@]}" "$fixture_prompt"
   orch --db "$execution_db" show "$run_id"
   orch models archive show "$observation_id"
   orch models archive ingestion-status --observation "$observation_id"
   orch models evidence-db --db "$ORCH_EVIDENCE_DB" query --id "$observation_id"
   orch models archive ingest --observation "$observation_id"
   ```
   Attach independent acceptance as above and verify the persisted label.
6. To roll back collection, disable ingestion first and retain the archive.
   To roll back the package, reinstall the saved pinned prior wheel with
   `pipx install --force "$previous_wheel"`. A v4 executable refuses writes to
   v5. Keep the upgraded Store and take a consistent backup before recovery.
   Restore the verified prior v4 image to a **new path** with the reviewed
   backup command and select that path explicitly. This omits post-snapshot
   execution writes. Preserve the upgraded Store for separate recovery of
   those writes, and replay sealed archive records into a compatible v5
   candidate. See [the migration rollback contract](persistent-evidence.md).

## Offline results and performance

The disposable workflow exercised native publication and automatic ingestion
on migrated v5 Stores with fake agents. It covered success, failed checks,
retry recovery and exhaustion, mandatory Reviewer failure, actual
cancellation, preflight abstention, late independent acceptance, provisional
exclusion, crash before and after commit, restoration, archive relocation,
unavailable and unwritable destinations, contention and disk-full rollback.
Differential Off, Shadow and Rules workloads kept their task plans, role
profiles, retries, checks, topology, predictor data and execution outcomes.
Rules comparisons also preserved reservations and mandatory review outcomes.

An independent replay imported the original controlled archive as 12
observations and 12 labels and added zero on repeat. The canonical prepared
artifact, readiness and offline replay remained byte-identical to Phase 8A.
All sealed evidence and quality results passed parity. The independent
delivery, operational, missing Worker attribution and holdout counts remain
10, 9, 1 and 0. The Fixed Low A and Fixed Low C failure distinctions, exploratory
Task A provenance, Direct Solo C acceptance, and incomplete invocation and cost
evidence were retained. Adding 100 synthetic rows and 25 labels left readiness
byte-identical. Each comparable stratum still requires at least 19 more
matched training families and 20 matched holdout families, or 78 additional
two-arm observations when its earlier pair remains fresh and compatible.
No measured projection was used.

WSL2, Python 3.13.18 and SQLite 3.54.1 were used for the benchmark. Existing
synthetic archives and matching v5 Stores were copied to disposable paths.
New observations contained three attempts and were captured into the populated
archives. There were 31 direct samples per size and seven sweep/recovery samples.
All times in the table are median / p90 milliseconds. The transaction metric
spans SQLite's `BEGIN IMMEDIATE` and `COMMIT` trace events, and excludes final
commit/fsync latency. Direct wall time includes commit and validation.

| Historical observations | Phase 7E capture | New direct import | Duplicate direct import | Late label | Explicit inventory | Reconcile 20 known |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 3.54 / 3.89 | 5.48 / 5.82 | 1.33 / 1.63 | 5.24 / 5.92 | 0.22 / 0.24 | 7.13 / 8.13 |
| 1,000 | 3.47 / 3.91 | 5.20 / 5.69 | 1.35 / 1.55 | 5.14 / 5.51 | 1.53 / 2.12 | 8.60 / 9.82 |
| 10,000 | 3.49 / 3.87 | 5.25 / 5.74 | 1.36 / 1.60 | 5.25 / 6.04 | 14.91 / 16.26 | 22.98 / 24.16 |
| 100,000 | 3.63 / 3.95 | 5.43 / 5.89 | 1.31 / 1.64 | 5.28 / 6.17 | 229.79 / 246.28 | 242.10 / 292.90 |

At 100,000, 20 targeted pending groups took 119.61 / 125.54 ms, about
167 committed groups per second at the median. Writer intervals were
0.82 / 1.16 ms on direct groups and 1.21 / 1.44 ms on targeted pending
groups. Targeted replay after commit took 1.14 / 1.46 ms. Explicit inventory
cost and memory grow with archive size. Ordinary capture, attachment and
ingestion use direct file lookup and indexed SQLite access. They create no
temporary Store copy. Separate CLI processes against that fixture used
36,428 KiB peak RSS for one targeted reconciliation and 77,976 KiB for an
inventory page of 20. The Phase 8A manual dry-run copy remains available.

Python 3.10.22 and 3.13.18 each passed 953 tests with zero skips in ordinary
WSL with isolation required. All nine dedicated Bubblewrap tests passed.
The first focused run had one test-fixture failure. It incorrectly expected
a non-mandatory final check failure to change the existing terminal verdict.
The test now checks both facts separately. Ruff matched main at 67 existing
diagnostics and the new ingestion files passed lint. Clean wheel installs,
compilation, dependency checks and fake-agent CLI smoke tests passed on
both Python versions. An initial standalone 3.10 run inside the outer
sandbox hit the previously observed subprocess timeout and still archived
and imported its failed execution. In ordinary WSL the paired standalone
probe passed 3/3 on main and 3/3 on Phase 8B. The installed 3.10 smoke also
passed with the repository PIDFD watcher setup.

## Phase 8C handoff

Consume `evidence-db query` for indexed observations and `labels` for
independent attestations. `prepare` revalidates application bindings and
produces the existing requested-profile input with original availability
times and source/case-family identity. A frozen scope includes a cutoff,
holdout, report digest, policy, data provenance and compatibility. Preserve
missing, censored, incomplete, retry and failed-run resource measurements.
Synthetic evidence is excluded from real calibration and observational
evidence stays outside controlled comparisons. Future topology estimates
need their own compatible actual role profiles, configured concurrency,
dependency and ownership strata, integration outcomes and timing coverage.
The future routing hot path should retrieve one immutable reviewed snapshot
through a bounded indexed scope and digest lookup. Phase 8B does not add a
read from persistent evidence to production dispatch.

## Independent pre-PR review

The review independently verified PR #73's merge at
`adccca636eb2665804d5fc311fe76c31e0349b6e` and the original Phase 8B
implementation at `f3d46ef8f90cc5f01240d26b0e01028640c1caee`.

- Recovery now syncs the archive directory before starting an ingest
  transaction. A publisher interrupted immediately after rename can leave a
  visible object whose directory entry is not yet durable. Deterministic
  subprocess tests cover interruption before terminal execution commit,
  after execution commit, while the file was staged, and immediately after
  rename. The existing subprocess tests also cover interruption inside
  SQLite and after import commit but before acknowledgement.
- Automatic and paged imports bind to the selected Store file identity.
  A replacement during a page cannot redirect its writes. Previously linked
  rows also revalidate their native execution marker and facts on duplicate
  inspection. Conflicting label rows are checked even when an identical
  receipt was found first.
- Unexpected group failures preserve earlier page receipts and report a
  sanitized deferral. Empty environment settings no longer enable collection
  or ingestion. Tests check relative CLI settings and read-only status, a
  restored database missing a late label, overlapping run IDs in separate
  repositories, and both successful and unsuccessful worktree integration.
- Dirty packaged source in an editable checkout reports unknown commit
  provenance. The private Git archive build remains the reviewed artifact
  path. A source stamp does not certify a modified extraction.

The independent benchmark used the previously generated synthetic archive
files and fresh disposable SQLite backups. It used WSL2, Python 3.13.18 and
SQLite 3.54.1 with WAL and full synchronous commits. There were 31 direct
samples and seven page samples per size. Writer-lock timing starts after
successful `BEGIN IMMEDIATE` and ends when the SQLite connection context
returns after COMMIT, including commit I/O. It excludes lock acquisition
wait and connection setup. Times are median / p90 milliseconds.

| Historical observations | New | Duplicate | Late label | Writer lock through commit | Page of 20 known | Page of 20 pending |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 6.41 / 6.92 | 1.52 / 3.05 | 6.67 / 7.16 | 2.65 / 3.95 | 7.65 / 8.04 | 91.22 / 95.14 |
| 1,000 | 6.58 / 6.94 | 2.00 / 3.23 | 6.94 / 7.25 | 2.89 / 4.00 | 8.79 / 9.51 | 96.17 / 120.25 |
| 10,000 | 6.46 / 6.99 | 1.44 / 2.71 | 7.19 / 7.61 | 2.34 / 4.00 | 22.50 / 26.37 | 98.90 / 102.06 |
| 100,000 | 6.24 / 6.87 | 1.48 / 2.89 | 7.33 / 7.72 | 2.44 / 3.80 | 232.49 / 258.04 | 311.12 / 379.70 |

At 100,000 observations, targeted replay after commit was 1.54 / 2.06 ms.
A held writer produced a deferred result in 207.60 / 209.97 ms. The full
benchmark process peaked at 95,652 KiB RSS, including its archive inventory
and fixtures. Per-run ingestion avoids that inventory. Explicit sweeps still
list the archive once per page and have memory and time proportional to the
inventory size. SQLite's 200 ms busy timeout bounds lock waiting, not device
I/O or total request time.
