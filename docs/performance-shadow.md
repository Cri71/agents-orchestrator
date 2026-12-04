# Database-driven Shadow advice

Phase 8D starts at merged main `06b82e9c437fc515476f125cd13dcf96ae3f381e`, including the Phase 8C review and Worker censoring fix. The observer is an explicit opt-in to non-adaptive Shadow. The existing Scheduler and dispatch path continue to choose the Planner, Workers, and Reviewer.

## Select and inspect

Create a reviewed Phase 8C snapshot with `orch models performance prepare`, `generate`, `readiness`, and `review`. Use an independent operator channel to obtain the review digest. The selection file names the review and snapshot and pins their exact digests. Paths are relative to the selection file or absolute. Materialisation path validation applies. Replace placeholders in this example with independently verified values.

```json
{
  "kind": "orch_performance_shadow_selection_v1",
  "snapshot": "SNAPSHOT_SHA256.json",
  "snapshot_sha256": "SNAPSHOT_SHA256",
  "review": "review.json",
  "review_sha256": "TRUSTED_REVIEW_SHA256",
  "authentication": "subscription",
  "ranking_policy": "balanced",
  "bindings": {
    "implementation": "HISTORICAL_IMPLEMENTATION_REVISION",
    "protocol": "COMPARABLE_EXECUTION_PROTOCOL_SHA256",
    "environment": "COMPARABLE_ENVIRONMENT_SHA256",
    "evaluator": "EVALUATOR_SHA256"
  }
}
```

The operator declares the compatibility of the historical protocol and environment with the evaluated invocation. Identity scope describes a **hypothetical verified request**, separate from the credentials or model identity of the ordinary dispatched CLI. The registry, task, topology, workspace, permission, CLI version, authentication, current receipt, ranking policy and bound evidence windows are also checked. A matching digest alone cannot establish reviewer or calibration authority.

```bash
orch --db "$DISPOSABLE_EXECUTION_DB" run --router shadow \
  --performance-shadow "$SELECTION" --registry "$REGISTRY" \
  --workspace shared --permissions edit --topology fanout \
  --agent codex:MODEL:low --agent codex:MODEL:high --no-tui "$GOAL"
orch --db "$DISPOSABLE_EXECUTION_DB" routing show "$DECISION_ID"
orch --db "$DISPOSABLE_EXECUTION_DB" routing performance "$DECISION_ID"
orch --db "$DISPOSABLE_EXECUTION_DB" routing performance "$DECISION_ID" \
  --selection "$ALTERNATE_SELECTION" --registry "$ORIGINAL_REGISTRY"
orch models performance readiness "$SNAPSHOT" --sha256 "$SNAPSHOT_SHA256"
```

A run command executes its ordinary agents. All Phase 8D verification uses fake agents and disposable Stores. The optional `--cold-start default` also saves the existing stand-alone cold-start observer record. The performance observer uses that advice if available and otherwise computes the default prior for comparison only.

The read-only performance command returns the recorded decision and actual attempt link. The counterfactual form uses saved task facts, timestamp, baseline candidates, and qualified receipts recorded then. It requires the original Registry and runtime bindings, and an independently reviewed alternate selection. Optional `--hints` are applied through Phase 7C's conflict-aware merge. Replay results are explicitly labelled and preserve the saved original. Checksums detect edited saved records and do not authenticate an exported SQLite file or receipt claim from an untrusted source.

## Lifecycle and boundaries

The CLI parses and pins the explicit selection before opening the execution Store. The Supervisor validates the Phase 8C source and builds the index once during enabled run preparation. Failed loading supplies an advisory status. The observer does no snapshot I/O, decoding, or statistical regeneration during Worker decisions. Any fresh run can choose a different snapshot explicitly. The currently validated files may be moved after loading without changing the selected in-memory evidence. Old receipts are checked for current context and expiration on use. Account inspection uses the existing model-call-free capability and account-reading paths. Real verification and receipt publication are separate operator workflows.

The original Shadow rank is generated first and retained. A detached comparison may fill missing local invocation evidence for the selected pair using current shared-edit receipts and the existing eligibility evaluator. It preserves every mandatory negative constraint, profile pin, and original budget admission. Candidates outside the pair retain their original eligibility. The indexed adapter abstains if the resulting admitted set does not match the reviewed pair. The current local receipt check covers supported Codex shared-edit profiles only. Old receipts, other scopes, aliases with changed Registry or invocation identity, and configurations with passthrough overrides can yield baseline-only decisions.

Phase 7C's supplemental projection uses the existing ranker and only fills genuinely missing comparable dimensions. Phase 7B's reviewed comparison supplies independent delivery reliability and comparable Worker latency. Detached compatible descriptive cohort telemetry includes resource, Worker-specific censoring, and operational measures when available. Descriptive totals do not participate in ranking. Current budget quotes and Reviewer reserves come from existing admission. Historical API-equivalent estimates are planning measures and do not represent subscription charges. The cold-start recommendation remains an operator prior and the evidence recommendation is absent when its gates fail.

## Persistence and fallback

The observation sits in the existing decision JSON, under `performance_shadow` and its checksum. Policy, task facts, requested profiles, eligibility, admission and baseline rank are in the original decision. The advisory section records execution UID, decision time, cutoff, reviewed comparison and report, readiness, coverage, statistical bounds, descriptive cohorts, projected criteria, disagreement and fallback. The Store joins the original decision ID, run and task IDs, and actual attempt profile. It never uses the advisory recommendation for outcome attribution. Timing fields are microseconds and distinguish one-time load, lookup, advisory ranking, encoding and observer time through encoding. The final advisory checksum and Store write cost are outside that recorded duration. Store write cost is measured independently in the benchmark.

Phase 7E through 8B continue to publish and ingest the same sealed execution projection. They retain baseline decision linkage and actual Worker measurements. Counterfactual results remain in the execution Store's decision JSON and are outside the sealed performance-observation schema. There is no migration, export version change, or new source identity. Phase 7D topology advice remains structural. The performance snapshot's topology status is shown separately and the program does not estimate speedup from profile evidence.

Malformed selection syntax is a configuration error. Missing, corrupt, unreviewed, incompatible, stale, insufficient, or failed optional evidence falls back to existing cold-start or baseline advice. A failed observer produces a sanitized status and retains the original routing decision. This implementation preloads before planning, so very large validated inputs add the Phase 8C cold loading time and working memory to the enabled run. Use an operator-controlled private directory and size the machine for validation. The existing 1 GiB file bound limits encoded size, while peak decoded memory can be much higher.

## Activation and exploration handoff

Technical Shadow integration and the genuine pilot's statistical readiness are separate milestones. The pilot still has only one matched training family in each of its three comparisons and zero holdout families. Preserve at least 20 independent matched training and holdout families per compatible comparison, minimum overlap and latency coverage, finite DKW median bounds, Wilson precision, holdout agreement, freshness, and independent review under the Phase 7B contract.

Before Phase 8E, inspect recorded disagreements by stratum and collect prospective independent delivery evaluations for actually dispatched profiles. Review candidate risk, task applicability, lag, censoring, precision and budget effects. Any future activation needs explicit opt-in, dispatch-time revalidation of current receipts and costs, hard eligibility and reserves, a bounded rollout, and a tested rollback to the prior routing path.

Phase 9A can insert a constrained selection policy after hard eligibility, budget admission and ranking with optional reviewed evidence, then revalidate actual dispatch. Append selection mode, preferred and actual profiles, candidate probabilities, selection propensity, policy and randomisation provenance to the decision record when that policy is implemented. Attribute independent outcomes to actual execution only. No exploration policy or speculative database fields are introduced here.


## Disposable benchmark

Python 3.13 in WSL. Three cold validations per snapshot, followed by 30 paired enabled and disabled decisions per pool size. The fixture contains one synthetic ready reviewed pair. Extra candidates lack affirmative eligibility. The measurement substitutes deterministic receipt responses and uses actual SQLite persistence, so it excludes real receipt filesystem and account-check costs. Secondary estimates remain loaded only for the reviewed comparison.

| Observations | One-time validation and load (s), median / p90 | Peak process RSS (MiB) | Snapshot (MiB) |
| ---: | ---: | ---: | ---: |
| 100 | 0.036 / 0.037 | 52.7 | 0.45 |
| 1,000 | 0.334 / 0.341 | 63.1 | 3.45 |
| 10,000 | 3.355 / 3.378 | 198.4 | 30.54 |
| 100,000 | 38.867 / 39.418 | 1,594.0 | 301.68 |

At 100,000 observations, measurements in milliseconds follow. Lookup evaluates the reviewed pair in one indexed operation. Per-profile attribution divides the measured pair operation between the two profiles.

| Pool | Disabled decision | Enabled decision | Incremental | Pair lookup | Lookup per profile |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 2 | 0.423 / 0.474 | 1.768 / 2.096 | 1.343 / 1.654 | 0.126 / 0.229 | 0.063 / 0.115 |
| 10 | 0.935 / 1.058 | 2.552 / 3.144 | 1.618 / 2.137 | 0.135 / 0.239 | 0.068 / 0.120 |
| 50 | 3.060 / 3.486 | 7.076 / 7.819 | 4.153 / 4.963 | 0.147 / 0.155 | 0.073 / 0.078 |
| 100 | 5.323 / 6.283 | 13.348 / 13.969 | 8.027 / 9.028 | 0.160 / 0.182 | 0.080 / 0.091 |

| Pool | Baseline ranking | Advisory ranking | Telemetry encoding | SQLite attempt and decision write |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 0.059 / 0.064 | 0.127 / 0.265 | 0.274 / 0.367 | 1.823 / 2.215 |
| 10 | 0.087 / 0.096 | 0.270 / 0.461 | 0.303 / 0.314 | 1.747 / 2.016 |
| 50 | 0.371 / 0.386 | 0.895 / 0.950 | 0.794 / 0.861 | 2.017 / 2.703 |
| 100 | 0.740 / 0.835 | 1.794 / 2.160 | 1.385 / 1.507 | 2.622 / 5.296 |

The 1,000-observation instrumentation split reported median / p90 milliseconds of 20.80 / 21.11 for read and decode, 297.27 / 297.42 for integrity and semantic rebuild, 7.44 / 8.37 for comparison index, review, and descriptive metadata. The warm benchmark reused one index for all decisions. Tests also exercised concurrent access with snapshot reads disabled after initial validation.

```bash
PYTHONPATH=src python tests/benchmark_performance_shadow.py 100000 --directory "$SCRATCH"
```

## Verification

Read-only production inspection found 13 observations, with 12 controlled and one observational. The scoped automation inventory page contained one identical group and no pending items or conflicts. The production execution Store is Schema v4 and the performance Store is Schema v5.

The validated disposable cohort reproduced 12 independent controlled labels, 10 independent delivery passes, 9 operational passes, one missing confirmed Worker attribution, and zero holdout families. The canonical input digest matched Phase 8C. Removing Deployment C left all controlled comparisons identical. All three comparisons reported insufficient evidence through the new observer, even with disposable approval fixtures. The original Task C outcomes and separate exploratory Task A provenance stay in their original evidence sets.

The differential test exercises opt-in and ordinary Shadow through the Supervisor, including a failed Worker retry, dependent tasks, the Reviewer, budget and resource accounting, decision linkage, sealed archive publication, and automatic persistent ingestion. It compares invocation traces, stored outcomes, and complete sanitized execution records. It verifies that an actual High-effort attempt remains linked to that profile when reviewed advice recommends Low. The ready fixtures also exercise agreement, disagreement, task strata, ineligible and pinned candidates, existing comparable metrics, scope and Registry drift, replacement after load, and recorded versus explicit counterfactual replay.

| Verification | Result |
| --- | --- |
| Python 3.10 full suite, ordinary WSL | 1,013 passed |
| Python 3.13 full suite, ordinary WSL | 1,013 passed |
| Focused Shadow, evidence, topology, and Bubblewrap in ordinary WSL | 281 passed |
| Python 3.14 installed wheel focused suite, ordinary WSL | 182 passed |
| Compile, wheel, clean install, dependency and CLI smoke | Passed on Python 3.10, 3.13, and 3.14 |
| Ruff | 95 existing diagnostics, identical to the baseline |

The final full and focused runs had no skips. Preliminary differential runs exposed inconsistencies in the fixture's clocks and task-history field. Those fixtures were corrected, and managed-sandbox stalls did not reproduce in ordinary WSL. Production evidence and execution settings were inspected read-only throughout.

## Independent review and joint Phase 8C/8D deployment plan

The reviewed overlay rechecks project-local Codex configuration before testing receipt applicability. This closes the interval after preload in which a new project configuration could invalidate the hypothetical invocation. The receipt's integrity, account, executable, version, expiry and Registry checks use the existing shared-edit contract. The Shadow eligibility reason identifies an observational comparison, and the actual Rules authorization reason and dispatch-time revalidation remain on the existing dispatch path.

An evidence recommendation requires a projected dimension to decide the ranking. The saved ranking can still explain ties and decisions made by existing criteria. Receipt or lookup errors preserve the baseline. Advice checks reject a missing advisory payload with a retained checksum. Observer inputs and returned evidence summaries are detached from mutable execution configuration and the pinned index. If the advisory write fails, the Supervisor retries the original baseline decision before using the existing attempt-only recovery. The existing transaction rolls back the failed combined write.

Read-only inspection found the installed production revision `e53af9ad5fd3583ee91251e32819abd253618e89` (Phase 8B). The following is a **proposed joint rollout**. These steps were not applied during Phase 8D development or review.

1. After PR acceptance and merge, pin the exact merged-main revision and record its hash. Build from `git archive "$REVIEWED_MAIN"` in a fresh scratch directory. Verify the included `src/orch/data/source-revision.txt` and the corresponding wheel entry against that revision. Retain the wheel digest and the accepted Phase 8B wheel and pipx environment for rollback. Follow the revision-stamped packaging procedure in [Phase 8B deployment](automatic-evidence-ingestion.md).
2. Rehearse from a fresh Python 3.14 environment with the pinned wheel, validated backups of Schema v4 execution and Schema v5 evidence Stores, and a disposable archive. Use `orch models evidence-db --db "$DB" inspect` to confirm compatibility. Protect a consistent production backup and the original archive before separately authorized deployment. The rollout requires no schema migration. Keep configured Registry, authentication, defaults, and production Store paths under operator control.
3. In the rehearsal, import or reconcile the disposable archive, stage a snapshot with explicit cutoff, and inspect readiness and validation. Use the existing independent reviewer channel for any selected comparison and retain the review record and trusted digest separately. Leave performance Shadow disabled for ordinary runs until an operator selects a specific snapshot. The genuine pilot should continue to abstain from measured advice because it lacks matched holdout evidence.
4. Exercise the opt-in command above with fake agents in rehearsal. Compare actual Planner, Worker and Reviewer attempts, admission, retries and sealed observations with ordinary Shadow. Inspect saved advice and its actual attempt linkage. Check disposable automatic publication and ingestion coverage, duplicate replay and late labels. Rehearse a rejected or stale snapshot and a failed advisory write, and check that the baseline execution is still recorded.
5. For any later approved install, verify the installed pipx interpreter's version and package source-revision entry before use. Verify normal execution with no performance selection first. On optional evidence failures, remove `--performance-shadow` or select a separately reviewed replacement after validating its scope and freshness. If the package itself must be rolled back, reinstall the retained Phase 8B wheel or restore the backed-up pipx environment, verify its revision, and keep the original Stores and archive in place.

Phase 9A should read the preferred and advised profiles as separate inputs to a future exploration decision. Restrict exploration to the applicable admitted set, then record probabilities, the selected profile, version and randomisation provenance before dispatch. Revalidate the chosen profile against current receipt, Registry, configuration, budget and reserves at dispatch. Link eventual acceptance and resources to the actual attempt through the existing evidence capture path.
