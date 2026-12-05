# Exploration Shadow operator guide

Phase 9B adds an opt-in Worker observer to the existing routing decision record. The fetched starting revision was `f082ae7b162df2bb6dfdfe153ce1449cb8f2ac09`, the merge of PR #77. PR #50's head was outside its ancestry. See [Phase 9A exploration policy](controlled-exploration.md) and [Phase 8D Performance Shadow](performance-shadow.md).

## Activation

Add `--exploration-shadow /absolute/path/selection.json` to an otherwise valid `orch run` command. Existing Rules authorizations, CLI restrictions, budget and receipt checks apply. Select a disposable execution Store for rehearsals. The selection is read once before opening the Store. The CLI has no environment or project setting for activating this observer. The optional Python run configuration field is `Config.exploration_shadow`.

| Router configuration | Baseline for the proposal | Actual selection |
| --- | --- | --- |
| Rules, Claude or explicitly authorized Codex | Original hard-admitted Rules ranking for the available slots, including the current retry tier and reserves | Existing Rules selection, reservation and dispatch-time revalidation |
| Non-adaptive Shadow | Original hypothetical ranking if it contains a valid admitted baseline | Existing Supervisor and Scheduler selection |
| Non-adaptive Shadow with Performance Shadow and optional cold start | Same original hypothetical ranking | Existing Supervisor and Scheduler selection |
| Off, Adaptive Shadow or Adaptive Live | Unsupported combination | The CLI rejects an explicit incompatible selection |

Rules supports exploration Shadow with its existing valid CLI combinations. `--performance-shadow` and `--cold-start` retain their non-adaptive Shadow restriction. Ordinary Shadow's local compatibility diagnostics and the separate Performance Shadow qualification overlay cannot grant hard admission to exploration. In current workflows ordinary Shadow generally abstains for lack of a valid admitted baseline. A reviewed performance estimate can influence Performance Shadow's own recommendation. Its snapshot reference can be recorded beside the proposal. The exploration baseline always comes from the original rank.

Example selection, with illustrative requested profile specs that must also occur in the original decision context:

```json
{
  "version": 1,
  "policy": {
    "version": 1,
    "enabled": true,
    "epsilon": 0.10,
    "seed": 42,
    "allow_profiles": ["codex:gpt-6-luna:low", "codex:gpt-6-luna:high"]
  },
  "task_safety": {}
}
```

Version, enabled policy, epsilon, unsigned 64-bit seed, and a nonempty allowlist of exact alternative profile specs are required, including for epsilon zero. The existing Phase 9A defaults apply to optional policy fields. Use `max_epsilon` to tighten the ceiling of 0.20 and `max_candidate_usd` to cap an alternative's existing quote. Unknown options, invalid safety facts, duplicate profiles, and non-round-trippable epsilon decimals in JSON are configuration errors. `--explore` still controls the existing Scheduler option.

An empty map records unknown risk for tasks without independent safety facts. To add independently reviewed facts, key each entry by the digest of the exact accepted task and its run scope. The binding uses the canonical project directory, starting Git revision if applicable, exact run goal, and normalized `PlannedTask` including dependencies, ownership declarations and planner metadata. Review the task and its effects and scope before supplying an entry. A task that the Planner changes or Auto topology rewrites may have a different binding. For a reviewed fanout plan, `orch.exploration_shadow.task_binding(goal, task, project, base_commit)` generates the key for each task returned by `orch.planner.parse_plan(plan_text, max_tasks)`. Use the exact `--cwd`, goal, accepted plan and run-start Git revision, or `None` for a project with no revision. A review can supply:

```json
{
  "consequence": "low",
  "reversibility": "reversible",
  "exact_model_required": false,
  "ownership_cleared": true,
  "requires_abstention": false
}
```

No Planner difficulty tag establishes consequence. Positive mass requires independently supported low consequence, reversible effects and explicit ownership and restriction clearance. High risk, irreversible work, unknown or conflicting facts, pins, incompatible scope and missing hard requirements suppress exploration or cause abstention. Phase 9A checks the saved ranking, Registry, capabilities, scoped receipts and authentication, current budget admission, outstanding reservations and mandatory Reviewer reserve. A missing or invalid baseline uses zero probability mass. A valid baseline with no eligible alternatives receives one. Planner and Reviewer decisions do not invoke the observer.

## Persistence, attribution and replay

The Supervisor uses the already selected Worker slot and asks the Store to attach an observation when it allocates the routing and attempt IDs. Rules can also save advice on a task-specific terminal routing abstention. The existing routing JSON contains a versioned `exploration_shadow` envelope and checksum. They bind the Phase 9A frozen inputs to the Store's decision ID, sequence, execution UID, run, task, attempt and attempt number. The Store commits the observation with the existing decision and attempt. If the advisory write fails, it rolls back the transaction and retries the existing record. An evaluation failure can persist a sanitized observer error. A missing optional observation is visible in coverage. The observer performs no receipt renewal, evidence lookup, analysis rebuild or model invocation.

The baseline gets exact probability `1 - epsilon` and each of the K applicable alternatives gets `epsilon / K`. Excluded candidates get zero. The selected proposal propensity is its entry. The record carries the configured epsilon, effective epsilon, complete distribution, requested candidate identities, exclusion and suppression reasons, task facts, risk classification, reviewed snapshot reference when applicable, policy digest, timestamp, evaluation duration through sampling, and deterministic draw provenance. The selected actual request and proposal disagreement are recorded separately. Positive epsilon uses the SHAKE-256 draw keyed by execution UID, run, routing ID, sequence and explicit seed. Each persisted retry gets its own deterministic key. Inspection and process restart return the original proposal. A new run has a fresh execution UID. The report counts eligibility at epsilon zero while preserving the Phase 9A epsilon-zero distribution.

```bash
orch --db "$EXECUTION_DB" routing show "$DECISION_ID"
orch --db "$EXECUTION_DB" routing exploration shadow "$DECISION_ID"
orch --db "$EXECUTION_DB" routing exploration shadow "$DECISION_ID" \
  --counterfactual-config "$ALTERNATE_POLICY_JSON"
orch --db "$EXECUTION_DB" routing exploration coverage --run-id "$RUN_ID" \
  --profile codex:gpt-6-luna:low --evidence-db "$TRUSTED_EVIDENCE_DB"
```

`routing show` presents baseline, cold-start and Performance Shadow recommendations, the proposal and the attempt link. Actual request, local request confirmation, reported stream model and process-start status are separate facts where present. A Worker can have a selected request and no launched process, for example when Rules detects a changed context. The historical reader checks the record checksum, row bindings, saved eligibility, probability normalization, stored draw, selected candidate and propensity. Counterfactual evaluation uses a complete explicit Phase 9A policy JSON and can vary epsilon or seed within the original saved context. It keeps the original record and returns a separately labelled proposal. Counterfactual evaluation cannot backfill task safety, admit new candidates or infer execution outcomes. Digests validate content and consistency. Receipt and Store trust still depend on provenance.

The actual-action propensity field is null. For example, a Low proposal sampled with probability `1/10` alongside an actual High request carries a Low proposal propensity of `1/10`. Phase 9B data cannot support inverse-propensity scoring or evaluation of randomly assigned actions. Actual metrics and independent acceptance follow the executed attempts and existing sealed observation IDs. Exploration advice is outside Schema v5 evidence projections and format 6 anonymized exports. Execution Schema v4 and prior decision reading remain supported.

## Coverage and rare profiles

Coverage reads the Worker decisions of explicitly enabled runs, including any task-specific abstention and attempts with missing telemetry. A taskless Rules startup check is outside the denominator. Sufficient context requires task metadata, a valid baseline, independently supported risk classification and the restriction flags required for low risk. Suppression reasons, missing or conflicting risk, optionally missing observations, and abstentions have separate counts. A run can have known risk and no eligible alternative.

The report includes exact expected assignments from summing per-profile proposal probabilities. It counts sampled baseline and alternative proposals, disagreement with the selected actual request, configured and effective epsilon frequencies, and admitted and eligible opportunities. A profile can have zero opportunities, opportunities with zero alternative probability, positive probability, sampled assignments, or a linked actual observation. These are separate counters. Use `--profile` to include a specific absent profile. Interpret per-stratum figures for category, difficulty, size, workspace, permission, topology, authentication, runtime, Registry and router mode before comparing opportunities.

The optional trusted evidence Store is read-only. The report counts only observational Worker process starts that match the recorded execution UID, attempt ID, routing decision ID, Registry and actual requested profile. It counts local confirmation separately. Use a vetted Store that excludes quarantine. Controlled calibration, synthetic fixtures and unrelated historical executions are outside these linked observation counts. Selected actual attempts and starts can be inspected independently of the evidence join. No proposal carries measured outcome, cost, latency, or resource statistics.

## Controlled live handoff

For Phase 9C, put the live boundary between Rules hard admission and the existing slot reservation and dispatch. Require explicit operator activation, an approved profile allowlist, applicable risk and ownership review, a bounded epsilon and per-run assignment limit, and a separate exploration budget. Revalidate the candidate, account, runtime, Registry, workspace, permissions, receipt and expiry, mandatory Reviewer reserve, remaining budget, and task context atomically with reservation. Require a fresh check at dispatch and define cancellation, retry inheritance and baseline fallback before activation.

Record both original proposal propensity and the final executed action probability under the complete fallback and revalidation policy. If post-sampling rejection, fallback or cancellation leaves action propensity unidentified, record it as unknown and exclude it from analyses requiring known assignment. Link independent outcomes to the actual executed attempt. Set emergency disable, reservation release and rollback controls. Require prospective independent acceptance and retain existing statistical readiness thresholds.

Deployment C compatibility, managed-configuration validation, relevant verification receipts and independent proof of the actual runtime remain separate prerequisites for live activation. Phase 9B supplies proposal coverage and runtime overhead measurements for this handoff.

## Verification and historical coverage

The production inventory was refreshed using validated, read-only database and archive inspection. All 13 observation and label identities match the approved inventory, with 12 controlled and one genuine observational Deployment C record. The active and controlled archives reconciled as one and 12 identical groups, respectively. The 18 confirmed fixture and 24 probable fixture observations remained in quarantine. The inspected execution Store was Schema v4 with zero routing decisions. The evidence Store was Schema v5. Before and after verification, the inventory fingerprint was `8e27c61f8881fd3459198e5c204be38ac668e4ec65dae3134cab4ede5e33d012`, covering the evidence identities and seals, archive objects, quarantine and execution Store contents.

Regeneration from a validated disposable evidence copy at the original cutoff reproduced calibration input `3e2648b9cc4dabd0e4ee68bd71c77c727e1afce59f86d1be1c69b6f0e57b02b8`, 12 controlled observations and independent labels, 10 delivery passes, nine operational passes, and one missing confirmed Worker attribution. Each of the three comparisons had one matched training family and zero matched holdout families. Existing readiness checks still report statistical insufficiency.

Outside the active execution Store, the retained historical run copies supplied five Worker decisions, four controlled cases and the observational Deployment C run. All five carried explicit profile pins and lacked independent task-risk facts. At epsilon 0.10 each retained its recorded baseline at probability one. The retained 200 Rules benchmark decisions also lacked task identities. These are offline re-evaluations of saved contexts with no added safety or admission evidence.

| Trusted historical stratum | High effort starts (locally confirmed) | Low effort starts (locally confirmed) |
| --- | ---: | ---: |
| Controlled fix, medium difficulty, m | 1 (1) | 1 (1) |
| Controlled fix, easy, s | 2 (2) | 1 (1) |
| Controlled fix, hard, m | 1 (1) | 0 |
| Controlled code, medium, m | 2 (2) | 1 (1) |
| Controlled, unknown task tags | 0 | 3 (2) |
| Observational fix, easy, s | 0 | 1 (1) |

These are `codex:gpt-6-luna` requested profiles under the shared subscription Registry binding of the pilot. Neither had any alternative eligibility opportunity, positive exploration probability or sampled alternative assignment in the retained historical decisions. In particular the controlled and observational observations for easy fixes remain distinct. The verified inventory cannot establish historical exploration coverage for profiles that never appear in applicable contexts.

### Disposable execution demonstrations

Paired Rules runs used four Worker attempts, two roots allowed to work concurrently, a dependent task, a forced retry, a reserved mandatory Reviewer and two requested profiles. The Planner, Worker and Reviewer invocation arguments, selected profiles, dispatch ordering, task and Scheduler placement, retry behavior, cost and token accounting, final result, sealed projection, ingestion, and export were equal across enabled and disabled runs. The retry had a new decision identity. Both fixtures dispatched each requested profile twice. At epsilon zero `claude:candidate-a` had two eligibility opportunities at zero exploration probability. At positive epsilon it received probability on those two decisions and was sampled once in a deterministic fixture that exercised disagreement. The baseline-only profile and a profile absent from the candidate pool had zero alternative opportunities. The synthetic archive produced no genuine actual observation counts.

| Epsilon | Worker decisions | Sufficient context | Eligible | Expected alternative assignments | Sampled alternative assignments | Proposal disagreements |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 4 | 4 | 2 | 0 | 0 | 0 |
| 0.05 | 4 | 4 | 2 | 1/10 | 1 | 1 |
| 0.10 | 4 | 4 | 2 | 1/5 | 1 | 1 |
| 0.20 | 4 | 4 | 2 | 2/5 | 1 | 1 |

The four-way Shadow matrix checked both observers alone, both together and both off. It included reviewed performance advice for both High and Low, lookup and persistence failures, and evidence sealing and ingestion equality. Exploration abstained in the Shadow workflow because hard admission was unavailable, with missing risk on all three Worker decisions. The installed-wheel subprocess CLI rehearsal likewise observed three Worker decisions, all missing risk and all abstentions. The Rules matrix had zero missing-risk cases. These fixture rates illustrate workflow gaps and provide no prevalence estimate for future production work.

The remaining fixtures covered a single candidate, explicit effort pins, high or irreversible risk, missing or contradictory risk, missing and expired receipts, capability and budget exclusions, cancellation, worktree merge-conflict retry, missing baseline context, observation and SQLite failures, concurrent deterministic evaluation, modified stored distributions and explicit counterfactual replay. The Phase 9A statistical suite checked exact integer buckets and 100,000 draws per positive-epsilon simulation cell. Enabled and disabled runs made the same number of model-bearing calls.

### Regression checks and isolation

- Full Python 3.10.22 and 3.13.18 suites in ordinary WSL passed 1,106 tests each, including required Bubblewrap, with zero skips.
- Focused Python 3.14.4 installed-wheel suite passed 601 tests with zero skips. Coverage included routing, probability, replay, attestation, admission, Performance Shadow, Schema compatibility, isolation, evidence capture and ingestion.
- Ruff 0.17.6 reported 95 existing diagnostics, matching fetched main. Compilation, offline wheel packaging, dependency checks and clean installed CLI smoke tests passed on all three interpreters.
- Repository fixture setup isolated home, XDG and Codex configuration, execution Store, evidence archive and database, and shell startup. External disposable canaries for inherited archive and evidence destinations remained identical. The inherited execution Store was never created. Clean-wheel CLI smoke used an explicit fake binary and a separate synthetic archive outside its project.
- Preliminary checks exposed seven required Bubblewrap failures in the outer read-only mount wrapper because system paths failed the trust check. Ordinary WSL passed the actual boundary tests. One preliminary equality check overlapped source edits and saw two fixture runs with an unversioned implementation. The clean reruns matched. The first offline Python 3.14 resolver could not find the `rpds-py` wheel in its registry cache. Installing from the local Deployment B dependency wheelhouse resolved it. The initial fresh-Store smoke expected Schema v4, and fresh Stores use v5. The final smoke explicitly constructed a disposable v4 execution Store and passed.

### Routing overhead

Measurements in milliseconds are median / p90, from 30 warm paired repetitions per pool on Python 3.13. The first table uses the existing offline benchmark to isolate policy stages. Phase 9A's historical complete medians were 0.503 ms at two candidates, 12.075 ms at 100, and 63.985 ms at 500. These isolate policy evaluation.

| Candidates | Context freeze | Eligibility filter | Exact distribution | Sample | Record and checksum | Serialization | Complete policy |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2 | 0.230 / 0.243 | 0.150 / 0.162 | 0.015 / 0.016 | 0.006 / 0.007 | 0.090 / 0.103 | 0.071 / 0.075 | 0.512 / 0.537 |
| 10 | 0.744 / 0.779 | 0.427 / 0.464 | 0.028 / 0.033 | 0.007 / 0.010 | 0.255 / 0.272 | 0.210 / 0.224 | 1.487 / 1.579 |
| 50 | 3.172 / 3.335 | 1.753 / 1.884 | 0.090 / 0.106 | 0.008 / 0.012 | 1.010 / 1.055 | 0.879 / 0.919 | 6.083 / 6.329 |
| 100 | 6.404 / 6.703 | 3.382 / 3.691 | 0.166 / 0.175 | 0.011 / 0.012 | 1.975 / 2.099 | 1.741 / 1.810 | 12.140 / 12.600 |
| 500 | 34.498 / 35.940 | 17.182 / 17.777 | 0.728 / 0.750 | 0.015 / 0.017 | 11.707 / 12.302 | 10.335 / 10.736 | 64.456 / 67.379 |

The second benchmark includes actual SQLite transactions. Incremental measurements are differences of paired runs. The Rules fixture supplies a fully admitted ranked pool. Shadow has a preloaded synthetic reviewed snapshot and fake receipt responses for two profiles. Large pools are stress cases beyond the normal CLI slot limit. The concurrent column is per-evaluation elapsed time across four threads and includes CPU contention. The normal Supervisor runs these decisions on one event loop. There are no per-decision archive scans. Performance Shadow's one-time snapshot load is outside these timings.

| Candidates | Rules baseline write | Rules disabled wrapper delta | Rules incremental observer and write | Shadow baseline total | Exploration Shadow increment | Performance Shadow increment | Combined Shadow increment | Rules concurrent evaluation |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2 | 0.052 / 0.071 | -0.016 / -0.009 | 0.809 / 0.876 | 0.352 / 0.384 | 0.685 / 0.851 | 1.729 / 1.791 | 2.971 / 3.255 | 0.882 / 8.729 |
| 10 | 0.078 / 0.100 | -0.029 / 0.014 | 2.320 / 2.451 | 0.840 / 0.926 | 1.516 / 1.640 | 2.398 / 2.604 | 4.610 / 4.868 | 9.235 / 18.411 |
| 50 | 0.375 / 0.469 | -0.309 / 0.641 | 10.239 / 12.182 | 3.079 / 3.931 | 5.779 / 6.214 | 5.785 / 7.608 | 12.787 / 13.975 | 39.928 / 63.706 |
| 100 | 0.626 / 0.705 | -0.208 / 0.059 | 22.965 / 24.659 | 5.967 / 6.511 | 11.499 / 12.055 | 9.533 / 10.322 | 22.683 / 23.885 | 72.955 / 122.490 |
| 500 | 3.993 / 4.328 | 0.090 / 0.502 | 126.730 / 132.215 | 29.407 / 32.446 | 67.689 / 75.958 | 43.956 / 62.984 | 121.459 / 138.449 | 431.185 / 558.679 |

Run `PYTHONPATH=src python tests/benchmark_exploration.py` for the isolated policy and `PYTHONPATH=src python tests/benchmark_exploration_shadow.py` for the integration. Both enter the fixture environment before measuring. The warm Rules benchmark covers persistence and proposal generation. Its results are not a guarantee of end-to-end runtime or of behavior under production I/O contention.

## Independent review

The Store now accepts an advisory envelope and its checksum from the observer and appends only those fields to the original routing JSON. Its attempt and decision still commit in one transaction. On an advisory write failure the transaction rolls back and the baseline attempt is retried without advice. An observer exception that follows mutation of its detached input leaves the original stored recommendation and candidates intact.

Native replay validates the attempt's role, run and task linkage. New runs retain the execution UID, policy digest and reviewed task-binding digests separately in run metadata. Existing registered records use the evidence registration UID. Earlier unregistered records retain their original consistency checks. The binding protects saved rows against independent accidental edits. The SQLite file and its provenance still require a trusted source. Counterfactual inspection accepts explicit configuration changes and `--exclude-profile` to remove frozen alternatives. Historical advice remains intact.

Coverage now counts actual process starts from invocation facts even when an optional routing record or advice write failed. Unknown starts are counted separately. Unique Worker tasks, retry attempts and decision-level counts each have their own denominator. Unrouted attempts appear in an unknown routing stratum. Approval is counted from the recorded exploration allowlist, including for new runs with failed observers. With `--profile`, the report counts requested model IDs present in the pinned Registry as a separate discovery measure. Registry listing, backend and effort compatibility, actual admitted candidates, and exploration approval are distinct. Linked observational evidence requires the registered archive source, run UID and number, attempt and routing IDs, Registry, a matching actual requested profile and a known process start. Unknown or unreadable advice versions fail validation before the report presents totals.

In the synthetic acceptance regression the admitted Worker executed the High-effort baseline and the proposal selected Low effort for the same model. A separately attached and ingested independent functional-pass label remained bound to the sealed observation for the one actual Worker. The actual attempt retained its measured tokens, cost and latency. The alternative had a sampled proposal and zero process starts. Replay and the format 6 export preserved those boundaries.

Explicit `--model` or `--effort` restrictions, and a single explicit Worker profile, stay binding. An approved multi-profile lineup can yield positive exploration when two or more eligible profiles are available at the same decision. Rules narrows its candidate set to available slots and the existing retry tier. That can produce a single-profile constraint even for a multi-profile lineup. Planner and Reviewer pins constrain their respective roles, while the required Reviewer budget remains a Worker eligibility restriction. The five retained pinned Worker decisions with unknown consequence and reversibility therefore provide no historical alternative opportunities. Disposable low-risk, reversible fanout fixtures with reviewed exact task bindings and compatible scoped receipts demonstrated positive probability for an available alternative.

Before Worker selection, the planner supplies task metadata and the run supplies workspace, permissions, and hard constraints. The independent facts needed here include consequences, reversibility, ownership, permission to vary the model and whether to abstain. The CLI can receive those facts for an exact task binding if the accepted plan is already known. For an unpredictable plan the smallest Phase 9C interface extension is a pre-dispatch operator review of the accepted DAG. Present its exact task bindings and scoped proposed profile pool, record review decisions and expiry, and require a match upon dispatch. Preserve unknown risk or changed bindings as grounds for abstention.

Before any genuine Phase 9C acceptance, verify Codex CLI 0.174.0 and managed-configuration behavior in a disposable, operationally representative environment. Confirm subscription binding across preflight, reservation and launch, obtain separately authorized receipts applicable to the exact profiles and scope, and record independent runtime acceptance. Context changes before launch must release the reserved exploration resource and follow the declared fallback. Effective action propensity must account for the probability of each branch that can deliver the final action, including sample rejection, reservation failure, and fallback. An unidentifiable final action probability is explicitly unknown and invalid for propensity-based evaluation.

### Evidence protocol and preflight coverage

New runs keep exploration activation, UID, policy digest and task bindings in private run configuration. Requested-profile capture already excludes private configuration from its execution protocol digest, so enabling the observer or changing its seed or epsilon preserves compatibility between otherwise equivalent executions. Each execution and sealed observation retains its own identity. Earlier public metadata remains readable for inspection and replay, and previously sealed protocol hashes are preserved.

Coverage excludes taskless Rules startup abstentions. These events remain available in routing inspection. Task-specific abstentions and attempts without advice continue to count in Worker coverage.
