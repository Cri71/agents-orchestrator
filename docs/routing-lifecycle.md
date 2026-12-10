# Report a development lifecycle

Run the report offline against operator-prepared inputs.

```sh
orch routing lifecycle --manifest ./episode.json
orch routing lifecycle --manifest ./episode.json --json
```

The version 1 manifest is a JSON object with `version: 1` and a nonempty
`episode_id`. Its optional lists are `deliveries`, `verifications`,
`milestones` and `reviewer_assessments`. Relative paths resolve from the
manifest directory. Use disposable logical SQLite backups if the sources
are live. If using a read-only WAL database directly, keep its committed
WAL and shared-memory sidecars available together.

| List | Identifiers and evidence |
| --- | --- |
| Deliveries | Start with kind `original`, followed by ordered `repair` entries. Supply `execution_db`, `run_id`, `execution_uid`, `evidence_db`, `observation_id`, `observation_sha256`, `label_sha256` and `artifact_sha256`. Use null for an unclaimed label. |
| Verifications | Supply a `{path, sha256}` reference to a normalized audit. The audit has `id`, `source_sha256`, `process_started`, `outcome`, `exit_status`, `requested_profile`, `provider_served`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `wall_ms`, `api_equivalent_usd` and `planning_reservation_usd`. Use a name such as `codex:gpt-6-luna:high` for the requested profile. |
| Milestones | Supply a `kind`, `artifact` identity and digest-bound `record` reference. The kinds are `independent_evaluation`, `external_review`, `external_correction`, `publication`, `merge` and `deployment`. |
| Reviewer assessments | Supply `execution_uid`, `defect_id`, `status` and a digest-bound `record`. The statuses are `confirmed_detected`, `confirmed_missed`, `unconfirmed`, `out_of_scope` and `unknown`. Confirmed claims require separately bound independent evidence in the record. |

A delivery must match its existing indexed and sealed observation and exact
execution marker. Where available, native linkage is revalidated. An imported
observation can match by exact source, mode and execution UID. An independent
label must bind the same observation and evaluated artifact. Artifact and
record digests are full lowercase SHA-256. The manifest selects evidence for
inspection. Only an applicable sealed label establishes an independent result.

A milestone record can explicitly bind a findings digest
(`findings_source_sha256`), external correction commit
(`correction_revision`), exact publication URL (`publication`), or merge
commit (`merge_revision`). A deployment includes
`deployment_record_sha256` and its explicit deployed or merge revision.
Use complete lowercase Git object IDs for Git artifacts. A record may
cover several milestones. Costs from a shared record stay unknown unless
they are unambiguously scoped to a single event. A released artifact and
the latest independently accepted genuine delivery have separate fields.

The report opens existing Stores read-only and never runs agents, ingests
evidence, applies schema changes, or fetches publication URLs. The manifest
and individual referenced JSON files are limited to 32 MiB each. Use ordinary
single-link files owned by the current user, without group or public write
permission. Digest verification and parsing use the same checked bytes.
Malformed and contradictory inputs are reported as errors.

## Read totals and outcomes

- A confirmed process start counts once, including a failed verification.
  Duplicate delivery and verification identities are rejected. Cached input
  is part of reported input tokens. Check coverage fields before comparing
  measurements.
- A matched reservation requires the authoritative linked attempt, a
  confirmed start, and the selected eligible and admitted profile. It can
  remain available when the attempt fails or its measured cost is missing.
  The overrun is the positive difference between measured API-equivalent
  usage and reservation. An at-or-below-reservation measurement reports
  zero. A missing input to that calculation reports null.
- Invocation time and recorded development-run wall time are separate.
  Overlapping invocations can make their sum exceed elapsed run time.
  Lifecycle elapsed time remains unknown when its boundaries are missing.
  A known measured subtotal does not establish complete cost, actual
  subscription charges, quota use, or provider request counts.
- Functional and integrity outcomes can each be pass, fail, or unknown.
  A genuine accepted delivery and a later externally corrected release
  retain separate artifact identities. Reviewer claims are deduplicated
  by execution and defect. With incomplete inventories, denominator and
  accuracy metrics remain unknown.

The retained Phase 10C episode reconciles to 14 launches, including five
verifications and three each for Planner, Worker and Reviewer. The measured
subtotal is USD 0.31711650, including USD 0.00764058 for verification.
Recorded development-run wall time sums to 1,521.262 seconds. The original
Worker reserved USD 0.149, measured USD 0.17796825 and exceeded the reservation
by USD 0.02896825. The independent delivery outcomes remain integrity
failure, functional failure, and functional pass with integrity confirmed.
The released revision includes separately attributed external corrections.
Provider-served identity, external costs and episode elapsed time remain
unknown.

Phase 10D's initial genuine development and one genuine repair both received
independent functional-failure labels. The final corrections were made and
tested by an external operator and committed separately. The genuine episode
used eight model-bearing CLI launches, zero retries, and zero development
reservation overruns, with USD 0.19953894 measured API-equivalent usage.
