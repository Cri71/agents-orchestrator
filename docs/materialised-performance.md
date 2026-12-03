# Materialised performance estimates

Phase 8C produces immutable offline evidence for an explicitly selected comparison. The default execution Store remains Schema v4. The evidence Store stays Schema v5 and export format 6 is unchanged. Off, Shadow, Rules and Adaptive Live retain their existing behavior. There is no dispatch integration or active-snapshot pointer.

## Data path and architecture audit

- Phase 7E seals sanitized observations and independently bound evaluations. Phase 8A validates both the payload and its SQLite projections. Phase 8B ingests the archive into the evidence Store. Preparation uses the same payload validators and compatibility checks inside one read-only transaction. It checks for orphaned acceptance and retains all visible evaluations in canonical order.
- Observation and acceptance availability use strict upper bounds. SQLite receipt dates describe import, so historical windows use the sealed evidence availability dates. Training and holdout preserve Phase 7B family linkage, representative selection, freshness, and temporal exclusion. A case fingerprint reused under another family still links the families. Manual evaluations remain reviewable source records and never become independent correctness.
- Phase 7B supplies requested-profile preparation, execution and independent acceptance semantics, resource accounting, Wilson intervals, DKW bounds, split and comparison rules. Its report and digest retain their original format. The snapshot adds descriptive coverage and state, population counts, and window assignments. The report exposes all failed gates and count gaps for each available controlled comparison. An empty report has no controlled comparison to review.
- Phase 7C supplies the projection contract. The bounded offline adapter reuses its comparison and freshness index and returns a `HistoricalProjection`. The existing `EvidenceLookup` accepts either a portable Phase 7B evidence source or an indexed reviewed projection. The materialised adapter exposes only the indexed path, so a trusted Phase 7B report digest cannot substitute for a review of the selected snapshot. Historical CLI replay reconstructs the saved baseline with the existing ranking implementation and returns projection status and metrics.
- Phase 7D describes configured capacity, potential DAG concurrency and observed attempt overlap separately. The snapshot keeps supported native run measurements, execution boundaries, outcomes, acceptance, and recorded retry or integration overhead under a distinct topology section. Native records without a compatible requested profile remain available for run-level inspection and coverage. Known structural width cannot measure speedup. Topology calibration needs its own versioned matching contract, compatible arms and runtime, counterbalanced independent families, measured overlap and elapsed time, matched correctness, resource coverage, holdout validation and independent review. See [the topology evidence contract](task-aware-topology-advisor.md).

## Statistical and compatibility contract

Controlled requested-profile summaries use family representatives. Observational summaries are descriptive run measurements, with no independent-family intervals. Synthetic records remain visible in the sealed source and coverage inventory and are excluded from comparisons and estimates. The assigned-strategy cohorts provide the original Phase 7B intent-to-treat diagnostic across task tags and attributable or unattributable runs. Requested-profile strata additionally bind task category, size and difficulty, backend, model, effort, role and CLI version. Both carry the established Registry, implementation, protocol, environment, workspace, permission, authentication and topology scope. The Phase 7B matched comparison requires compatible arm configurations, family, edition, source and label protocol. A changed scope or configuration calls for fresh compatible evidence.

Readiness retains the existing 20 matched training and 20 matched holdout family minimums, 80% matched overlap and latency coverage, finite 95% DKW median bounds, 95% Wilson intervals no wider than 0.4, a holdout calibration gap of at most 0.15, and the 30-day freshness window. Inspect the report for the exact reasons on each stratum. Even during offline replay, lookup requires the declared evidence freeze and closed holdout to have elapsed, and training must still be fresh.

Functional acceptance, independently verified integrity and delivery, and operational execution are separate outcomes. Reviewer scores and internal checks remain raw facts. Wall latency and summed executed attempt latency measure different quantities. Quantiles use available measured samples. Worker execution summaries remain measured when complete samples exist. If at least one representative has a censored Worker attempt, the summary carries a `censored` count of those representatives and reports censored availability when complete samples are absent. Attempts known never to have started and Planner or Reviewer attempts are outside that count. Missing and coverage still account for all representatives. The optional field preserves unaffected snapshot content. Regenerate and independently review any affected snapshot that used the earlier output. Phase 7B report content and readiness gates retain their existing contract. Efficiency uses complete paired run resource and delivery measurements, including complete resource consumption of failed runs. The known numerator subtotal reports the measured portion if full coverage is missing. No verified delivery makes a complete ratio undefined. A point estimate can still have insufficient evidence for an interval. The sealed sources retain partial usage and known per-attempt values when a run total cannot be determined.

Historical API-equivalent amounts are frozen planning measures. Actual subscription charges and current prices require separate evidence. Current prices are never substituted into the historical samples. The existing Registry hash remains an exact compatibility binding, including if a new Registry differs only in pricing. The local requested-profile evidence cannot demonstrate a provider-confirmed exact-model revision or detect an unannounced provider alias remap. Strict exact-model calibration remains unavailable from this sealed contract.

## Storage and review

The portable JSON input and versioned snapshot carry sealed sources, artifact and evaluator bindings, the materialiser implementation revision, freeze and calibration cutoffs, source and calibration digests, assignments, a policy digest, report and stratum indexes. The snapshot digest is its identity. There is no schema extension. Publication uses an fsynced temporary file and a no-replace hard link, followed by directory sync. Identical concurrent publication is idempotent. Publication and reads pin the parent directory with a file descriptor and serialize through a directory lock. Symlinks, file hard-link aliases, and externally writable files are rejected. A stage left by interruption is recovered on retry under the same lock. A destination containing different bytes is an error. Keep the files in an operator-controlled directory.

The selected snapshot starts as a candidate. Validation checks its digest and rebuilds the estimation content from its embedded sealed sources once. It compares the derived fields canonically without serializing the same source payload again. A recomputed external checksum cannot make different readiness flags or a different index valid. The adapter drops the raw sources and retains the reviewed comparison and expiry index and looks up a key built from compatible scope, task and evaluator. It does no database or snapshot I/O and does not recalibrate during lookup. Storage and load are linear in retained source volume, with a 1 GiB portable object cap. The CLI validates on each process invocation. A long-running offline caller loads the adapter once.

After independent inspection, bind `approve` or `reject` to the exact snapshot, report, policy and comparison. Deliver its digest separately through the operator's existing trusted review channel. Creating a review file records a decision, while trusting its digest is a separate operator action. The digest alone proves no reviewer identity or authority. An approval cannot override a failed gate. Lookup distinguishes review required, rejection, missing evidence, incompatible scope, future evidence, insufficient evidence and stale training. Invalid or conflicting input fails validation and supplies no estimates. Preserve old snapshots and review records for audit and select a new digest when the applicable evidence or scope changes.

## CLI walkthrough

Use a private disposable Schema v5 backup and a private snapshot directory. The prepared `AS_OF` is a timezone-bearing ISO 8601 timestamp. `TRAIN_END` is at or before it, with optional `HOLDOUT_END` strictly after training and at or before the freeze. Record the actual materialiser source revision as `REV`.

```bash
orch models evidence-db --db "$SOURCE_DB" backup "$DISPOSABLE_DB"
orch models performance prepare --db "$DISPOSABLE_DB" --as-of "$AS_OF" --output "$FROZEN"
orch models performance generate "$FROZEN" --input-sha256 "$INPUT_SHA" \
  --implementation "$REV" --cutoff "$TRAIN_END" --until "$HOLDOUT_END" --directory "$SNAPSHOTS"
orch models performance inspect "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA"
orch models performance readiness "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA"
orch models performance validate "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA"
orch models performance lookup "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA" --stratum "$STRATUM_SHA"
orch models performance compare "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA" \
  "$OTHER" --other-sha256 "$OTHER_SHA"
orch models performance review "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA" \
  --comparison "$COMPARISON_SHA" --verdict approve --output "$REVIEW"
orch models performance replay "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA" \
  --decision "$DECISION" --registry "$ORIGINAL_REGISTRY" --scope "$SCOPE" \
  --review "$REVIEW" --trusted-review-sha256 "$TRUSTED_REVIEW_SHA"
```

Commands emit JSON. Prepare returns `INPUT_SHA`. Generate returns the snapshot path and digest. Inspect lists stratum digests and descriptive data. Lookup returns a descriptive stratum, whereas replay applies review and eligibility to a saved Worker decision. Replay scope is the Phase 7C JSON containing `implementation`, `protocol`, `environment` and `evaluator`. Use trusted recorded runtime bindings. A replay without a trusted review can diagnose review-required status. Replays are counterfactual availability checks against archived decision context.

For the Phase 7A parity checkpoint, take a validated backup of the shared Store, set `AS_OF` and `TRAIN_END` to `2026-12-03T07:24:59Z`, omit `--until`, and run prepare through readiness. Inspect should report 12 controlled observations and independent labels, 10 delivery passes, 9 operational passes, one unattributed Worker and one separate observational Deployment C pass. The closed holdout count is zero and the controlled snapshot remains insufficient. To compare the canonical input with Phase 8A, run `orch models evidence-db --db "$DISPOSABLE_DB" prepare --output "$PORTABLE"` and check its digest against the snapshot's `calibration_input_sha256` for the same visible evidence. If the backup contains newer records, compare with a backup that represents the declared cutoff.

## Phase 8D handoff

Select the snapshot digest and independently trusted review digest explicitly in operator-controlled Shadow configuration. Use a dedicated preflight or background loader outside the decision loop and ordinary CLI startup. Validate once per selected snapshot, review, and compatible runtime binding set. Install the resulting immutable in-memory adapter as one unit and reuse it across decisions within the process. A new selection, review revocation or compatibility change invalidates the cached adapter. Publish a replacement index only after validation. For short-lived consumers, avoid loading a large snapshot in the request path and keep Shadow evidence unavailable until a warm index exists.

Use the existing `EvidenceLookup` and ranker. Run each lookup against current decision time and current applicability inputs. Set an initial acceptance budget of at most 1 ms p90 per indexed evidence lookup, including compatibility and freshness gates, with zero historical database or artifact I/O in the decision path. Bound any preload with an operator-configured memory and time allowance and preserve the normal path while it runs. Check schema and policy versions, Registry binding, invocation and authentication scope, task facts, CLI version, and freshness. Apply the bounded lookup only after ordinary admission, budgets and Reviewer reserves have been resolved. Preserve existing comparable metrics. For absent, incompatible, stale, conflicting or insufficient history, emit the reason and leave existing cold-start and baseline advice in effect. Keep topology advice separate until its own matched evidence is reviewed.

Shadow telemetry should record selected snapshot, review, report and compatibility digests, cutoff, age, selected stratum, gate reasons, basis and coverage of any supplemental metric, and the difference between baseline and counterfactual advice. Keep the actual dispatch attribution independent. Confirm prospective correctness, holdout readiness and coverage per applicable task stratum before treating resulting comparisons as routing evidence. Independently review new snapshots explicitly.

A later exploration protocol can bind selection-mode and policy identity, candidate probabilities and propensities to the recorded decision and observation provenance. Task-context counts already have compatible scope and family boundaries here. Observational selections need their own eligibility treatment before they can support causal matched comparisons.

## Deferred Launcher Hardening

The direct implementation began from merged PR #74 at `e53af9ad5fd3583ee91251e32819abd253618e89`. The independent launcher experiments are preserved in the sibling scratch workspaces `20261203_orch-phase8c-isolation`, `20261203_orch-phase8c-transport` and `20261203_orch-phase8c-verification-debug`. Start with their `REPORT.md`, `RESULT.md`, checksum manifests and sanitized stderr. The original `orch-codex-isolated`, revised `orch-codex-isolated-v2`, restricted broker, filesystem and network isolation fixtures, and prepared scripts remain there. The isolated fixture diagnosed the missing WSL coreutils runtime and verified the read-only mount correction. The revised preflight also hit the managed-configuration guard. This recorded prelaunch failure had no CLI exit or token use.

| Subscription Low verification | Input tokens | Cached input | Output tokens | Elapsed | API-equivalent planning estimate |
| --- | ---: | ---: | ---: | ---: | ---: |
| Original transport | 35,675 | 20,736 | 156 | 13,400 ms | USD 0.14 |
| Revised resume | 23,729 | 11,648 | 137 | 10,354 ms | USD 0.14 |
| Total | 59,404 | 32,384 | 293 | 23,754 ms | USD 0.28 |

Both model-bearing launches exited the verifier with status 2. The original recorded missing edit, reply mismatch and invalid structured stream. The revised run matched the final reply and still recorded missing edit and invalid structured stream. Neither issued a receipt or established a development observation. Exact stream rejection details were unavailable. Launcher Hardening can separately investigate sanitized rejection categories and prove the full shared-edit contract under its own approval and accounting.

## Verification on the Phase 8C branch

Read-only production inspection found 13 observations and 13 independent evaluations, with 12 controlled, one observational and zero synthetic. The active automatic-ingestion archive page was complete, with one identical run/label group, zero pending records and zero conflicts. The active execution Store reported Schema v4 and the shared Store reported Schema v5, both with integrity `ok`. The shared Store backup passed its integrity check. The historical calibration input matched the pre-existing portable export digest `3e2648b9cc4dabd0e4ee68bd71c77c727e1afce59f86d1be1c69b6f0e57b02b8`. The independent-delivery and operational counts matched the historical cohort. Removing the Deployment C observation reproduced all three controlled comparisons byte for byte, each with one matched training family and zero holdout families. The report retained the count, overlap, latency, Wilson precision and holdout agreement failures.

| Verification | Result |
| --- | --- |
| Full Python 3.10 suite in ordinary WSL | 977 passed |
| Full Python 3.13 suite in ordinary WSL | 977 passed |
| Focused calibration, evidence, cold-start and topology | 186 passed |
| Focused strict calibration, model evidence, ingestion and snapshots | 137 passed |
| Ordinary WSL offline Bubblewrap, Rules, ingestion and snapshots | 161 passed |
| Python 3.14 installed-wheel focused regression | 100 passed |
| Compilation | Python 3.10, 3.13 and 3.14 passed |
| Wheel and dependency checks | Clean installs and dependency checks passed on all three versions |
| CLI smoke | All three installs generated and validated the same historical candidate digest |
| Ruff | New modules and tests passed. Repository and merged baseline each reported the same 95 existing diagnostics |

The clean full suites and offline isolation run had no failures or skips. An initial run from dirty source reported five failures on each interpreter and seven isolation skips in the managed sandbox. The failures were missing `orch_commit` in the solo-run test, unknown implementation context in calibration, missing requested-profile capture in one Rules test and missing requested projections in two Rules/ingestion parity cases. The implementation identity intentionally requires a clean source revision. The clean checkout and ordinary WSL resolved those failures and isolation skips. The initial Python 3.14 offline resolver lacked a compatible `rpds-py` in its index cache. The preserved local wheelhouse supplied the dependency. Baseline Ruff counts by rule were B008 2, B023 6, BLE001 3, C408 3, FURB167 6, I001 22, ISC004 1, PLR0402 1, PLW1510 18, RUF007 2, RUF012 2, RUF015 3, RUF059 6, RUF100 6, SIM102 2, SIM118 1, UP033 3, UP035 7, and UP037 1.

## Scaling benchmark

Python 3.13 and SQLite 3.54.1 on WSL, using disposable controlled-shaped fixtures with one acceptance per observation, a ready primary comparison and up to 16 additional Registry strata. Fixture construction and SQLite import are outside the phase timings. Each size has three complete trials in one process, with 1,000 repeated lookups per trial. Times below are median / nearest-rank p90 in milliseconds. Peak RSS covers the whole benchmark process, including setup and validation.

| Observations | Prepare | Calibrate and materialise | Encode | Encode and publish | Validate and load |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 15.46 / 15.59 | 29.83 / 30.44 | 2.27 / 2.62 | 6.92 / 11.02 | 38.12 / 39.32 |
| 1,000 | 163.81 / 184.67 | 332.44 / 336.09 | 22.47 / 23.35 | 36.86 / 43.74 | 366.04 / 400.08 |
| 10,000 | 1,527.94 / 1,533.28 | 3,121.88 / 3,144.85 | 171.57 / 172.75 | 203.49 / 204.72 | 3,346.84 / 3,373.72 |
| 100,000 | 16,964.66 / 17,586.56 | 35,629.62 / 37,170.63 | 1,910.37 / 2,025.84 | 1,990.22 / 2,118.14 | 39,045.14 / 42,486.91 |

| Observations | First indexed lookup (ms) | Repeated indexed lookup (ms) | DB (MiB) | Additional snapshot (MiB) | Peak RSS (MiB) |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 0.176 / 0.266 | 0.104 / 0.121 | 0.70 | 0.40 | 47.12 |
| 1,000 | 0.224 / 0.234 | 0.105 / 0.183 | 5.70 | 3.79 | 70.32 |
| 10,000 | 0.249 / 0.253 | 0.099 / 0.115 | 55.83 | 30.78 | 261.97 |
| 100,000 | 0.265 / 0.272 | 0.102 / 0.135 | 557.89 | 300.94 | 2,071.21 |

SQLite prepares the frozen evidence by scanning observations in identity-index order, looking up labels by the acceptance primary-key prefix `observation_id`, and using a temporary B-tree for the final two order terms. The estimate lookup uses an in-memory comparison-digest key and issues no SQL. Validation retains the full integrity rebuild and is paid once per load. Large snapshots are suitable for offline validation, with multi-gigabyte peak memory at 100,000 observations in this benchmark.

Run with the repository's test dependencies and a disposable scratch directory.

```bash
PYTHONPATH=src python tests/benchmark_materialised.py 100000 --samples 3 --directory "$SCRATCH"
```
