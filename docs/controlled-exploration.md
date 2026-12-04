# Controlled exploration, Phase 9A

Phase 9A produces an offline proposal from an existing baseline route. It has no execution entry point, database writer, environment configuration or run option. A proposal carries the probability of the hypothetical selection. Dispatch authorization, actual requested profile, actual attempt, and independent outcome belong to the execution and evidence systems.

## Architecture

The branch starts from merged main `2f6bdd32601e5e24e3b13dfd166b1b0a5d6d69a8` (PR #76), including the Phase 8D review corrections in `a327bb2`. It adds the policy at the routing record boundary. [Phase 8D operator guide and handoff](performance-shadow.md)

| Existing component | Role at the boundary |
| --- | --- |
| Registry, AgentProfile, eligibility and attestation | Provide the pinned Registry content binding, requested model and effort, mandatory constraint results and applicable scoped receipt references. The live receipt verification and account/configuration checks stay with the existing adapters. |
| Rules, Predictor and ranker | The saved version 3 baseline recommendation and ordered admitted set supply the only preference and initial candidate pool. The Predictor's source and counts remain in the saved inputs for inspection. |
| Cost admission, Scheduler and Reviewer reserves | Reuse recorded admission, quote, spend, other active reservations and mandatory Reviewer options. The existing admission function checks consistency against the frozen state. The Scheduler retains slot ownership, reservation and retry behavior. |
| Phase 7C cold start and Phase 7D topology | Reuse the Phase 7C facts and conflict/provenance model. Topology advice and cold-start recommendations stay at their existing boundaries. |
| Phase 8C materialisation, EvidenceLookup and Phase 8D performance Shadow | Retain applicable evidence snapshot and review digests after verifying the saved advisory binding. Performance qualifications, estimates and recommendations supply no admission. The exploration filter makes no evidence lookup or database query. |
| Store and replay | Consume the read-only `routing show` JSON for non-adaptive version 3 Rules and Shadow. Write portable proposal JSON to standard output. Execution Schema v4, evidence Schema v5 and export format 6 retain their existing contracts. |
| Evidence collection, acceptance and ingestion | Continue to publish and import sealed observations from actual execution, with independent labels joined by observation identity. Proposals stay outside the observation and acceptance schemas. |

## Offline operation

Save the routing decision with supported read-only inspection, or use an existing saved JSON file. Use a stable execution UID from the run's `_evidence_collection.uid` if available. A saved Phase 8D advisory can supply its `execution_uid`, including the observer-scoped UID for an unregistered run. For historical runs without either, retain a unique, stable offline namespace for that run across copies and inspections. Local numeric IDs alone are scoped to a Store.

```bash
orch --db /path/to/copy.db routing show 17 > decision.json
orch routing exploration config
orch routing exploration config --config exploration.json
orch routing exploration evaluate decision.json --execution-uid retained-run-uid \
  --config exploration.json --task-safety task-safety.json > proposal.json
orch routing exploration replay proposal.json
orch routing exploration counterfactual proposal.json --config alternate.json \
  --exclude-profile codex:gpt-6-luna:high > hypothetical.json
```

The CLI emits JSON. `evaluate` includes the full distribution and the sampled proposal. Omit `--execution-uid` when checked saved advice supplies it. Use `replay` for validation and inspection of the original record. Counterfactual evaluation uses a complete alternate configuration, or retains the original one. It can restrict the saved pool by excluding profiles. Removing the baseline yields abstention. To study another admitted pool, evaluate its separately frozen baseline decision. Exclusions cannot grant admission to candidates outside the saved pool.

Example configuration for a disposable analysis:

```json
{
  "version": 1,
  "enabled": true,
  "epsilon": 0.10,
  "max_epsilon": 0.20,
  "seed": 42,
  "randomisation": "shake256_integer_rejection_v1",
  "allow_profiles": ["codex:gpt-6-luna:low", "codex:gpt-6-luna:high"],
  "task_risk": "low_reversible_only",
  "max_candidate_usd": 1.0
}
```

All fields are optional with defaults `version=1`, `enabled=false`, `epsilon=0`, `max_epsilon=0.20`, `seed=null`, `randomisation="shake256_integer_rejection_v1"`, `allow_profiles=[]`, `task_risk="low_reversible_only"` and `max_candidate_usd=null`. Positive enabled sampling requires an explicit unsigned 64-bit seed and a nonempty allowlist of canonical requested profile specs. The ceiling can be tightened within 0 to 0.20. Finite nonnegative cost limits cap the alternative's existing per-decision estimate. The CLI rejects decimal input that would lose precision during JSON number conversion. The illustrative epsilon range of 0.05 to 0.10 and the absolute ceiling are operator defaults. There is no cumulative budget or per-run exploration limit in the offline proposal interface.

The allowlist applies to alternatives. Baseline selection continues to use the frozen preference and its recorded hard admission. The positive exploration profile pool requires one compatible shared-edit invocation scope, a common backend, and matching receipt references, CLI version, Registry, requested profile, and where recorded, authentication mode. A receipt reference identifies the original checked account/runtime binding without exposing credentials. For Codex the frozen evaluation must have the operator-authorized request-verification result. Legacy, advisory-only, invalid and expired qualifications cannot supply alternative eligibility. The offline evaluator checks recorded facts at the recorded time. Current revalidation requires the live invocation and receipt infrastructure.

For this decision only, supply operator-reviewed safety facts using `--task-safety`:

```json
{
  "consequence": "low",
  "reversibility": "reversible",
  "exact_model_required": false,
  "ownership_cleared": true,
  "requires_abstention": false
}
```

Consequence accepts `low`, `high` or unknown. Reversibility accepts `reversible`, `irreversible` or unknown. Missing values remain unknown unless an existing fact supplies them. Hints fill missing facts and flag conflicts. Positive exploration requires independently supported low consequence and established reversibility. The operator must confirm execution ownership, permission to vary the exact requested model, and that the risk policy permits consideration of alternatives. A stated risk-policy abstention suppresses exploration. The saved baseline may still be shown with probability one when the exploration-specific gate suppresses it. Invalid or missing baselines yield no proposal or propensity.

## Record, probability and replay

The `orch_exploration_decision_v1` record includes original run, task, execution UID, decision ID and sequence, the decision timestamp, baseline ranking and policy, Registry binding, requested profile specs, frozen eligibility and admission, risk facts and their provenance, optional reviewed evidence references, policy configuration and digest, admitted and excluded candidates with reasons, draw provenance, and the proposal propensity. Candidate specs are unique within the frozen invocation pool. Their full identities include the backend, requested model, effort, Registry binding, shared invocation context, and scoped receipt references. Identical requested specs in different runtime bindings remain distinguishable across decision records. Duplicate specs within a decision are rejected.

With K eligible alternatives the preferred candidate receives `1 - epsilon` and each eligible alternative receives `epsilon / K`. Other candidates receive zero. With no eligible alternative the valid baseline receives one. With no valid baseline the distribution has zero mass. Config numbers use their shortest round-trippable decimal representation as exact rationals. Probability strings use reduced fractions or integers, so epsilon 0.10 and three alternatives yield `9/10` and three entries of `1/30`. The selected proposal propensity is its exact entry. The top-level mode is `disabled`, `exploitation`, `exploration`, `exploration_suppressed` or `abstention`. The `pool` records the decision to permit or suppress exploration before sampling.

The encoding uses existing canonical routing JSON and SHA-256. The draw key includes policy record kind, sampler version, execution UID, run ID, sequence number, routing decision ID and seed. The candidate list is sorted by canonical requested spec, independent of its input order. With epsilon a/b and K alternatives, the sampler draws a uniform integer in `[0,b*K)` by rejecting out-of-range SHAKE-256 bit strings. The baseline interval has `(b-a)*K` integers. In canonical order each alternative has `a` integers. The record stores the input digest, accepted integer, modulus and rejection counter. A repeated evaluation of frozen inputs yields the same distribution and sampled proposal. Timing is measured through sampling and varies between evaluations. It participates in the record checksum, so a second evaluation can have a different checksum. Persist and replay the original when record identity matters.

Replay verifies the digest, reconstructs the eligibility and distribution checks from saved inputs, verifies the recorded draw and its mapping, and returns the original record. The CLI rejects imprecise decimal edits before replay validation. Explicit counterfactuals are labelled and link to the original checksum. They use the same draw key when only epsilon or the eligible set changes, and a different key when the seed changes. Distinct recorded retry decisions retain distinct randomisation keys. Retrying an inspection keeps the saved selection. The seed is reproducibility data. A content digest detects edits and supplies no proof of operator, receipt or evaluator authority.

## Evidence and later evaluation

Associate future dispatch metadata with the existing stable execution UID and actual attempt ID. Continue to use the stable observation ID and independent acceptance label. Keep the actual requested and locally confirmed profile, measured resources, missing or censored measurements, and unknown provider-served identity under their current contracts. A Shadow or offline proposal has no execution outcome. The baseline outcome belongs to the baseline only when it actually ran. Daily exploratory work remains observational unless it independently meets the applicable controlled protocol and acceptance requirements.

IPS would weight a correctly attributed observed action by the ratio of target to logged action propensity, conditional on the logged decision context. OPE requires support and overlap for the target policy on the task and profile strata it studies. Low propensity produces high variance. Collecting target outcomes where logged propensity is zero needs a different prospective design. Doubly robust estimation adds an outcome model and requires compatible task context, outcomes, and action attribution. Record time-varying policy versions, eligible sets and context to prevent mixing incompatible policies. Address selection bias, missing or censored outcomes and cancellation explicitly. Related tasks, retries and repeated task families can induce dependence and require task-family or run-level uncertainty analysis. Preserve the existing Phase 7B readiness gates, including matched families, holdout, coverage, precision, freshness and independent review. Phase 8E remains separately gated. Exploratory daily-use data can grow observational coverage while independent controlled benchmarks accumulate. Adaptive Live remains disabled.

A future policy can prioritize under-observed task/profile strata on the eligible pool with versioned, comparable evidence counts or uncertainty. A revised policy would state its weights, probability construction and version explicitly before sampling. Contextual Bandit learning would also require stated features, a decision-time reward definition, outcome and censoring policy, dependence-aware prospective evaluation, and sufficient support. V1's existing Predictor counts and snapshot references are descriptive and never affect uniform mass.

## Historical verification

The pre-verification production Schema v5 copy contained 13 observations and independent labels. The validated historical copy reproduced the Phase 7A input at the declared cutoff of `2026-12-03T07:24:59Z`. Its digest was `3e2648b9cc4dabd0e4ee68bd71c77c727e1afce59f86d1be1c69b6f0e57b02b8`. The cohort reproduced 12 controlled observations and independent labels, 10 independent delivery passes, nine operational passes, and one missing confirmed Worker attribution. Deployment C remained a separate observational delivery and operational pass. Each of the three controlled comparisons had one matched training family and zero matched holdout families. The existing readiness report found insufficient family counts, overlap, latency coverage or precision, and holdout calibration.

The production execution copy contained no saved routing decisions. Disposable copies of the historical cohort's pinned High and Low Worker decisions and Deployment C suppressed exploration and retained their saved profile with probability one. The Rules benchmark's taskless two-candidate Worker record kept the preferred profile at one and the alternative at zero. An earlier Shadow smoke record abstained because its recorded candidate had no hard-admitted baseline. The positive-mass demonstration uses deterministic synthetic fixtures.

During preliminary concurrent verification, a test process inherited `ORCH_EVIDENCE_ARCHIVE` and `ORCH_EVIDENCE_DB`. Existing ordinary run tests published and ingested fixture records. Read-only comparison found 42 added observational rows with no labels, bringing the production count to 55 (12 controlled and 43 observational). Eighteen matched disposable run UIDs. The other 24 carried local Phase 9A implementation revisions. The 13 original observations retained byte-identical payloads, and their labels remained present. Keep the added rows outside evaluation. The affected verification was stopped and the retained IDs were recorded for operator review.

Repository pytest sessions now clear inherited evidence destinations and shell startup overrides before collecting tests. They use a disposable home, default execution Store and configuration roots. The standalone exploration benchmark uses the same setup. Evidence tests opt in with explicit disposable paths. These controls belong to the test harness. The application continues to honour an operator's configured evidence destinations. Place WSL execution fixtures under the system temporary directory so configuration ancestry and filesystem boundaries match the isolation tests.

## Incident investigation and review follow-up

Read-only inspection found 55 observations and 13 independent labels. The active archive had 43 matching groups, and the historical archive had 12 matching groups. Both had zero pending or conflicting groups. The Store passed integrity and foreign-key checks. Comparison with the containment copy found no later evidence changes. Eighteen records matched disposable run registrations, and 24 remain probable fixture records without an individual run-registration match. Their runtime and resource patterns corroborate the test origin.

The 42 additions changed observational coverage and native topology descriptions. None had a requested-profile projection or an independent label. Rebuilding from disposable copies reproduced the same requested-profile input and estimates, controlled comparisons, and readiness output. The historical cutoff yielded identical snapshot content before and after the incident. No contaminated saved materialisation was found in the inspected local artifacts. The production execution Store contained no saved Shadow decisions.

The approved production replacement retained 13 trusted observations and 13 independent labels. The 18 confirmed fixture observations and 24 probable observations with unresolved individual provenance remain sealed in separate quarantine groups outside the active Store and archive. Repeated reconciliation produced no inserts, and the active archive could not supply quarantined IDs. Restoration requires individual operator clearance and explicit ingestion of the original sealed object.

On Linux, moving a write-fenced directory across parents requires permission to update its parent entry. The replacement used hidden sibling paths under the evidence root so the archive could remain non-writable and locked during every rename. SQLite was checkpointed under quiescence and protected during the switch. The disposable rehearsal verified fault recovery at all five boundaries, including abrupt interruption, an explicit one-record restoration, and preservation of a later-arriving genuine observation and its receipts. The production acceptance checks verified exact retained identities, digests, labels and archive correspondence, with no pending groups or conflicts. Observational coverage and native topology descriptions now include only the genuine Deployment C result. The controlled historical comparison and readiness results retain their original values.

The policy review found that a saved optional negative check could contradict support for a mandatory capability without excluding the candidate. The follow-up rejects malformed or unsupported eligibility checks and prevents contradictory mandatory facts, candidate-only pins and explicit scope conflicts from granting probability. Valid baseline selections and proposal-only semantics are preserved. Exact enumeration checked all integer buckets in 35 distributions, including rejection and final-bucket boundaries. The seeded frequency matrix, concurrent calls, and replay checks also passed.

The isolated WSL reruns passed 1,084 tests each on Python 3.10 and 3.13 and 507 installed-wheel tests on Python 3.14, with zero skips. Production inventories and inherited canaries matched before and after the suites and benchmark. Local Ruff retained 95 pre-existing diagnostics. For 2, 10, 50, 100 and 500 candidates, the complete rerun medians were 0.503, 1.462, 5.999, 12.075 and 63.985 ms. Corresponding p90 times were 0.537, 1.546, 6.420, 12.794 and 66.583 ms.

## Simulation and regression verification

The seeded simulation covered epsilon 0, 0.01, 0.05, 0.10 and 0.20 on pools of 2, 3, 5, 10, 50 and 100 candidates. It used 100,000 draws per positive-epsilon cell and 1,000 per zero-epsilon cell. All checks passed for baseline mass, alternative uniformity, zero-mass exclusions, canonical candidate order, and sampled propensity. The test uses a union-bounded Bernstein tolerance for individual frequencies and a separate conditional uniformity check across alternatives. At epsilon 0.10 with 100 candidates, the baseline was chosen 90,038 times and the 99 alternatives were chosen 74 to 132 times each.

The benchmark used 80 timed repetitions after five warmups on Python 3.13 in WSL. Median / p90 are in milliseconds. Complete evaluation includes the freeze and record digest. Replay measures validation of the decoded record.

| Candidates | Freeze | Filter | Probabilities | Sample | Record | JSON | Replay | Complete |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2 | 0.238 / 0.275 | 0.149 / 0.193 | 0.017 / 0.022 | 0.007 / 0.010 | 0.094 / 0.110 | 0.072 / 0.078 | 0.391 / 0.474 | 0.539 / 0.622 |
| 10 | 0.738 / 0.966 | 0.404 / 0.457 | 0.030 / 0.036 | 0.008 / 0.010 | 0.257 / 0.309 | 0.214 / 0.278 | 0.992 / 1.269 | 1.492 / 1.752 |
| 50 | 3.203 / 3.549 | 1.600 / 1.865 | 0.096 / 0.111 | 0.010 / 0.014 | 1.048 / 1.153 | 0.906 / 1.034 | 3.875 / 4.435 | 6.125 / 6.750 |
| 100 | 7.073 / 8.509 | 3.353 / 4.197 | 0.187 / 0.225 | 0.015 / 0.018 | 2.389 / 2.967 | 2.011 / 2.580 | 8.562 / 10.343 | 13.595 / 16.604 |
| 500 | 40.922 / 52.223 | 20.021 / 25.802 | 0.800 / 1.161 | 0.018 / 0.025 | 14.096 / 19.036 | 12.711 / 16.974 | 53.482 / 62.767 | 79.356 / 97.040 |

Reproduce the measurement with `PYTHONPATH=src python tests/benchmark_exploration.py`. Freezing sorts candidates once and copies the recorded decision. Filtering, probability construction and encoding scale with the saved inputs. The evaluator issues no Store or evidence queries.

The full Python 3.10 and 3.13 suites each passed 1,076 tests in ordinary WSL. The installed Python 3.14 wheel passed 320 focused tests and 179 additional routing, topology and evidence tests. These runs included the required Bubblewrap fixtures and had zero skips. The CLI sentinel checks that Off, Shadow and Rules reach the run boundary without loading the exploration policy. Existing differential fake-agent tests exercise dispatch, retry, Reviewer, budget, archive and ingestion parity. Compilation, wheel build, clean-install dependency checks and CLI smoke tests passed on all three interpreters. Ruff reported the same 95 diagnostics as merged main.

Preliminary runs in the managed sandbox encountered Bubblewrap trust errors. Temporary test directories below the real home directory picked up project configuration and failed existing Claude and Codex scope checks. Runs overlapping source edits failed existing tests that require a known implementation revision for evidence projection. The final WSL reruns used system temporary directories and disposable evidence settings. Post-verification read-only comparisons confirmed identical production execution Store contents and no further changes to the archive or evidence database after containment.

## Phase 9B and 9C

**9B Shadow.** Use the execution UID and stable decision identity allocated at persistence, with the actual baseline inputs after hard eligibility, admission and rank. Expose an explicit opt-in, and retain hypothetical probabilities, proposal propensity, eligible-pool size and suppression reasons to measure coverage. When existing Shadow has advisory-only qualifications or lacks a hard-admitted pool, report that limitation. Keep actual dispatch and evidence attribution independent of the proposal. Follow Phase 8D's transaction and advisory-failure recovery boundaries.

**9C live.** Require explicit operator activation, an approved profile pool and risk policy, exploration budget and per-run limits, and current scoped receipts. Revalidate ownership, capabilities, account, authentication, Registry, runtime context and expiry immediately before dispatch. Reserve available budget and mandatory Reviewer costs atomically with authorization. Define cancellation, retry inheritance and fallback before activation. Record proposal probability separately from the final action probability, including the probability mass transferred through fallback, revalidation, and cancellation where applicable. If the induced action propensity cannot be computed and validated, log it as unknown and exclude it from analyses requiring a known propensity. Link actual execution and independent acceptance to the executed attempt. Provide emergency disable, rollback, and prospective independent evaluation. Offline simulations verify the sampler and provide no live safety or benefit estimate.
