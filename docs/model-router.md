# Model Router

Opt in with `--router shadow`. Orch records a recommendation for each planner,
worker and reviewer attempt while the existing execution code chooses and runs
the actual profile. The default is `--router off`. Both scheduler settings and
all existing topologies, modes, overrides, checks and budgets work with shadow
observations.

```bash
orch --db ./runs.db run "Review the public API" --router shadow
orch --db ./runs.db run "Review the public API" --router shadow --registry ./catalog.json
orch --db ./runs.db run "Review the public API" --router shadow --ranking-policy cost
orch --db ./runs.db show 12
orch --db ./runs.db routing show 37 --json
```

Use a decision ID shown by `orch show`. Inspection always
returns JSON and opens the SQLite database read-only. Missing decisions exit 1 and
file or database errors exit 2. `--registry` and `--ranking-policy` apply to
`shadow` and `rules`. The bench CLI retains its current options.

`--registry FILE` takes precedence over the operator's active registry.
Without an explicit file, a future `shadow` or `rules` run pins the active
snapshot if set, otherwise the bundled snapshot. Routing stays lazy and
`off` keeps its existing behavior. Refresh and activation do not expand
the approved profile pool or transfer local access attestations to a new
snapshot hash. Use the archived snapshot when replaying historical decisions.
See [registry activation and rollback](model-registry.md#activation-and-rollback).

## Phase 4C adaptive shadow

Adaptive shadow uses a frozen Phase 4B backtest to advise worker selection. It
leaves actual dispatch, scheduling, retries, review and budget accounting under
the existing execution path. Use `--adaptive-policy` to set the advisory
objective. `--ranking-policy` still selects the Phase 3 policy and orders any
explicitly requested rules fallback.

```bash
orch routing validate --calibration ./backtest.json --registry ./catalog.json \
  --source-db ./archived-evidence.db

# Use a digest from supported_protocols for the applicable benchmark suite.
orch --db ./shadow.db run "Review the public API" --router shadow \
  --calibration ./backtest.json --registry ./catalog.json \
  --adaptive-protocol "$PROTOCOL_SHA256" --adaptive-policy performance \
  --workspace shared --topology fanout --max-cost 10 --explore 0

orch --db ./shadow.db routing show 37 --json
orch routing promotion-status
```

Slot count, worker lineup, planner, reviewer and other options must match the
applicable setup. This example is a run command and can invoke the configured
models. The adaptive observer can run local authentication and version probes and
read existing attestations. It makes no additional model calls.

The adaptive observer consumes only candidates that satisfy existing eligibility,
scoped account attestation and estimated budget admission, including the mandatory
review reserve. It honors explicit model and effort pins. The supported advisory
scope is first-party Claude workers with verified local access, explicit effort,
an exact dated model ID and compatible observed version, a shared edit sandbox, fanout,
zero exploration and a recorded budget. It matches the Registry snapshot,
benchmark evaluation protocol, CLI version, task type, difficulty, size, and the
recorded runtime and retry settings. A declared benchmark digest is an operator
assertion of applicability for live shadow. Inspect the actual protocol when
evaluating observed outcomes offline. Planner and reviewer recommendations stay on
the existing shadow path.

The observer pins the artifact analysis hash, source fingerprint, cutoff,
advisory policy, applicable cohort projection, and approved profile pool in
Schema v4. A run reads the calibration file once. Version 4 decisions retain
the eligible candidates, evidence intervals and accounting bases, exact cohort
IDs, relaxed dimensions, abstention reasons and the original rule ranking.
`actual` reports requested and observed fields separately. Replay uses recorded
inputs and remains compatible with versions 1–3. Keep the original artifact
and archived evidence if you also need to reproduce the Phase 4B analysis.

| Advisory policy | Priority order |
| --- | --- |
| Balanced | Verified success, cost, latency |
| Performance | Verified success, latency, cost |
| Cost | Cost, verified success, latency |
| Latency | Latency, verified success, cost |

At each available criterion the policy eliminates only candidates whose
intervals are separated from the surviving frontier. Overlap proceeds to the
next criterion and remaining ties use the canonical Registry identity and
profile order. These are advisory decisions based on observational intervals,
without a statistical superiority claim. Secondary criteria require comparable
evidence for every survivor. Missing primary evidence, missing candidate
cohorts or unvalidated pairs cause abstention. Verified success uses independent
run labels. The cost criterion uses complete retry- and review-inclusive
CLI-reported USD per verified success. Latency uses uncensored end-to-end run
wall time and a finite median interval. Predicted acceptance cannot supply
verified success evidence. Cost estimates and admission remain separate from
provider billing guarantees.

Fallback defaults to abstention. `--adaptive-fallback rules` explicitly permits
a labelled rules recommendation from the same hard-admitted candidates.
See [calibration and offline evaluation](model-calibration.md#phase-4c-applicability-and-policy-evaluation)
for statistical checks and evidence limitations.

### Live promotion gate

`--router adaptive` is reserved and fails before opening a run database.
Promotion requires a verified evaluator and runtime binding, frozen calibration
reproduced against historical evidence, and prospective policy evaluation with
independent labels, comparable task overlap, sufficient precision, preserved
mandatory review, zero hard-constraint violations, and acceptable cost and
latency bounds. Phase 4B artifacts support exploratory advice and do not
attest these policy-level outcomes.

Phase 4D implements [prospective evaluation and the operator ledger](prospective-routing.md)
for synthetic rehearsals. The ledger binds registration, evaluation, calibration,
Registry, policy, scope and expiration, with durable revocation. Inspect a
record with `orch routing promotion-status --promotion SHA256`. A rehearsal
approval cannot affect execution. The repository lacks a trusted recorder for
prospective real adaptive runs. Future live dispatch requires that recorder and
must use the existing rules revalidation and atomic reservation lifecycle.
Adaptive shadow checks eligibility and admission for advice. Live rules
retains dispatch-time revalidation.

Phase 4E adds [no-call readiness and evidence capture](trusted-execution.md).
The current executor and checker cannot authenticate prospective evidence
against candidate code running under the recorder's OS identity. Adaptive
Live and paid prospective execution remain closed.

## Snapshot storage

Before probing CLI versions or invoking the planner, a shadow or rules run loads the selected
format-1 registry or the bundled artifact. It validates the artifact, reuses the
Phase 1 canonical JSON and SHA-256, and pins those bytes in SQLite. One snapshot row
serves all runs with identical content. A different hash creates a new row. The
pinning operation compares stored bytes with the validated bytes and rejects an
attempt to change an existing pin. Later edits to the file affect only future runs.
The registry captures provider facts and scoped local evidence. Existing pricing,
budget accounting and user policy continue to come from their original sources.

[Schema v4](db-schema.md) adds `model_registry_snapshots`, `routing_decisions`,
`runs.registry_snapshot_id` and `attempts.routing_decision_id`. A unique index on
the attempt reference ensures a decision has at most one linked attempt. Historical
references stay NULL. The migration uses SQLite's backup API and a transaction.
Concurrent versioned openers serialize backup, migration and view replacement.
A previous Orch release can use its supported read-only reports on v4. To resume
writes with an older release, use a retained pre-upgrade backup in a separate file.

## Candidate pools

Workers are evaluated against the configured fanout slots or the existing solo
profile pool. Explicit solo profiles stay pinned. Planner retries and solo tagging
use the configured planner. Review uses the configured reviewer or the pool permitted
by the existing reviewer mode. A phase without a model invocation produces no
decision. Bench grader calls remain outside this observer.

## Historical advisory policy

Version 1 bound exact requested identifiers only when there was one registry match. Defaults,
ambiguous matches and unavailable evidence are recorded as unknown. An explicit
negative backend claim, retired provider API, or unsupported text modality makes
a profile ineligible for this advisory policy. A retired API is a conservative
policy exclusion and says nothing definitive about CLI access. Version 1 used documented text input and output, a positive local backend
claim and a successful CLI version probe. A positive claim is recorded alongside warnings that
its scope and account access have not been verified for the current process.
Passthrough arguments prevent a positive eligibility result. Requested effort is
recorded as unverified for CLI execution, even where provider effort is documented.
Unknown API list pricing and cost predictions remain separate from reported CLI
cost and actual bills. The bundled catalog's local backend evidence is unknown,
so abstention is expected for its default records.

In versions 1 and 2, worker ranking used existing Predictor results. Planner and
reviewer recommendations had no role-specific prediction. With multiple
eligible profiles, comparable local or blended worker estimates require at least
five exact historical tasks for each candidate, plus a cost estimate in low and
medium modes. The existing optimistic quality target test orders profiles that
reach the target first. Then low uses estimated cost with retries, medium adds the
mode's time weight, and high uses quality minus its standard error. Otherwise the
first eligible configured profile wins. Ties preserve configured order. The rank
and numeric inputs are stored for each candidate. The recommendation does not
simulate dependencies, slot occupancy, retry placement, spend admission or review
reservation. Budget figures explain the context when the recommendation was made.

## Decisions and replay

Each decision and its attempt insert share one SQLite transaction before the agent
call. A later retry records its own decision. Checks and Git integration keep the
same attempt ID. Inspection joins the decision with the attempt's status, requested
profile and reported model identity. A match compares the requested backend, model
and effort. The reported model remains NULL when the adapter could not resolve it.
A status of `running` can describe an attempt whose subprocess has yet to launch.

The following abbreviated example omits the context and candidate details:

```json
{
  "id": 37,
  "run_id": 12,
  "task_id": 19,
  "role": "worker",
  "sequence_no": 3,
  "registry_snapshot_id": 2,
  "router_version": 1,
  "router_mode": "shadow",
  "recommendation": {"backend": "claude", "model": "fixture-model-a", "effort": null},
  "reason": "configured_order",
  "abstained": false,
  "actual": {
    "attempt_id": 52,
    "agent": "agent-2",
    "backend": "claude",
    "model": "fixture-model-b",
    "effort": "low",
    "model_resolved": null,
    "status": "ok"
  },
  "matches_requested_profile": false
}
```

Full records also include the pinned registry hash, resolved advisory policy and
hash, ordered candidates, prediction source and uncertainty, and task, permission,
CLI and budget context. When an artifact contributes to the Predictor, its digest
identifies the loaded bundle's parsed contents excluding its path. Candidate
forecasts capture the Predictor's output at the decision boundary. Route records
carry profile identifiers and structured reasons, with no raw prompt, agent output,
passthrough arguments or credentials.

Replay means rerunning the ranking with the recorded candidate evaluations and
policy via `orch.router.recommend`. Version 1 replays its original eligibility
and ordering. Version 2 also filters by its captured budget verdict. For version 3,
`orch.router.replay_ranking` reconstructs the full ranking from the recorded
Phase 3A evaluations, policy, metric observations and snapshot hash. Replay uses
no current registry, budget or Predictor state. A computation failure
records `observer_error` if possible, and a prediction exception records
`prediction_error`. Those are historical abstentions. If the registry cannot be
validated or pinned, decisions record `registry_unavailable` and execution
continues. A decision write failure rolls back both inserts. Orch logs the failure
and attempts the normal attempt-only insert, which can itself fail if the database
is unavailable. An unrecorded decision leaves a NULL link.

## Historical local overhead

Fifty paired runs alternated off and shadow order in a warm Python 3.14 process.
Each used a fresh file-backed SQLite database and six deterministic in-process
agent calls: one planner, four workers and one reviewer. Times are in milliseconds.

| Measurement | Samples | p10 | p50 | p90 |
| --- | ---: | ---: | ---: | ---: |
| Registry load and validation | 50 | 0.875 | 1.156 | 1.345 |
| Snapshot persistence and run pin | 50 | 1.412 | 1.584 | 2.012 |
| Candidate evaluation and ranking | 300 | 0.023 | 0.041 | 0.300 |
| End-to-end off | 50 | 70.101 | 71.739 | 74.798 |
| End-to-end shadow | 50 | 73.557 | 77.143 | 88.831 |
| Paired shadow minus off | 50 | 0.134 | 5.619 | 15.607 |

SQLite traces counted 47 write statements and commits per off run, versus
55 write statements and 48 commits per shadow run. The eight additional
statements were six decision inserts, one snapshot insert and one run update.
Only snapshot pinning added a commit. These measurements describe local overhead
with a small catalog and empty history. Real workloads, larger catalogs, and
concurrent SQLite writers can have different costs.

## Phase 3A: strict eligibility and estimated admission

Router version 2 introduced the typed requirements,
individual constraint results, local and provider evidence references, pricing
and prediction bases, and the hypothetical admission result. Phase 2 decisions
remain readable in schema v4 and replay from their original inputs.

- `evaluate_eligibility(profile, requirements, registry_snapshot, environment, policy)`
  evaluates a configured profile. Each `Requirement` carries a value, a provenance
  (`explicit`, `task_metadata`, `verified_environment` or `inferred`), and a
  mandatory flag. Mode quality targets remain ranking preferences. An explicit
  hard quality floor needs caller-supplied measured quality evidence.
- Local observations match the exact registry identity and a typed scope containing
  backend, environment, CLI version, permission profile, workspace, read-only
  mode and tool policy. They expire at the invocation's evaluation time. Supplied
  observations cannot replace the invocation context. Provider claims and a CLI version probe
  alone leave local support unknown. Registry v1 free-text backend claims remain
  visible as evidence references and do not establish current account access.
  The runtime currently supplies no trusted account scope or local attestations,
  so existing shadow runs can abstain even when v1 would have recommended a profile.
  There is no automatic attestation collection or new CLI switch.
- Mandatory unknowns fail strict eligibility and remain distinct from negative
  evidence in the individual results. Optional unknowns remain visible. Rejection
  codes include `backend_unsupported`, `model_unavailable`, `model_retired`,
  `model_deprecated`, `effort_unsupported`, `capability_unsupported`,
  `capability_unknown`, `context_insufficient`, `permission_incompatible`,
  `user_pin_conflict`, `evidence_conflict` and `evidence_expired`. A policy can
  explicitly allow deprecated models. Pins constrain eligible results and never
  supply missing evidence. Existing profile pools and CLI overrides retain
  their execution semantics.
- `evaluate_budget_admission(state, candidate, reserves, policy)` quotes a
  hypothetical admission. It borrows the Supervisor's accounted spend and other
  active reservations. It subtracts the largest approved required reviewer quote
  and the sum of required paid verification quotes from the cap. Disabled and
  optional reviews hold zero. Shadow evaluation models enabled review as required
  before planner and worker spending. When evaluating the reviewer itself, its
  quote is the candidate cost. Shadow re-quotes each repair or retry against
  current state and does not pre-fund all possible retries.
- Quotes may include explicit future repair or retry allowances. The evaluator
  returns a result without modifying the input or claiming a reservation. For
  future live admission, dispatch must re-evaluate against current state inside
  the existing reservation boundary. Two quotes against one snapshot can both fit.
- Budget reasons include `budget_insufficient`, `candidate_cost_unknown`,
  `review_cost_unknown`, `verification_cost_unknown`, `unknown_spend`,
  `unknown_spend_estimated` and `billing_bound_unsupported`. Shadow uses the
  existing local p90 as a historical estimate when available. Legacy fallback
  and prior-token estimates with unverified rate coverage remain unknown in
  admission. Accounting can include previously charged legacy estimates when
  their presence is explicit. An uncapped run has no financial admission gate.
- Provider API list prices, execution estimates, reported CLI costs and billed
  amounts are distinct. An explicit budget basis is part of the recorded policy.
  The token quote helper accepts normalized, disjoint
  token counts and a selected USD schedule. A missing rate for nonzero usage or
  a missing count leaves the amount unknown. Current CLIs lack enforceable
  billing bounds. Strict billing requires independent enforcement evidence and
  billed accounting, and rejects the current CLI path.

An abbreviated version 2 candidate for an expensive worker:

```json
{
  "profile": {"backend": "claude", "model": "fixture-model", "effort": null},
  "eligibility": "eligible",
  "budget_admission": {
    "status": "rejected",
    "available_usd": 0.9,
    "candidate_reservation_usd": 1.0,
    "review_reservation_usd": 0.2,
    "assurance": "estimated_only",
    "reasons": ["budget_insufficient"]
  },
  "rank": null
}
```

## Phase 3B: deterministic shadow ranking

Version 3 runs the existing eligibility and budget evaluations before ranking.
`rank_candidates(candidates, policy, registry_hash)` is pure. Each
`RankingCandidate` carries a profile, resolved identity, the hash used for its
evaluation, Phase 3A verdicts and constraint references, and optional metric
observations. The ranker accepts only an explicit `eligible` and `admitted`
pair bound to the exact snapshot hash with a resolved model identity. An unknown,
unsupported or rejected mandatory requirement stays excluded. With no admitted
candidates, the result has an empty order, no recommendation and
`no_admitted_candidates`. Shadow ranking leaves actual dispatch, retries,
Scheduler ordering and accounting intact.

Policies compare evidence lexicographically, from left to right. Higher capability
fit and reliability are preferred. Lower cost and latency are preferred.

| Policy | Comparison order |
| --- | --- |
| `balanced` (default) | Capability fit, cost, latency, reliability |
| `cost` | Cost, capability fit, reliability, latency |
| `performance` | Capability fit, reliability, latency, cost |
| `latency` | Latency, capability fit, reliability, cost |

- Capability fit counts verified support for the same set of optional constraints
  across all admitted candidates. Mandatory constraints are already reflected in
  admission. If there are no optional constraints, fit is not applicable.
- Cost is an estimated USD amount. Shadow can reuse the candidate's Phase 3A
  quote when the recorded source, pricing reference and prediction reference
  establish a common basis. An explicit metric observation can carry its own
  basis and reference. The quote contributes one cost criterion, and the ranker
  never modifies or makes a reservation.
- Latency is an observed estimate in milliseconds on a comparable basis.
  Reliability is a verified success proportion from a comparable cohort.
  Callers can supply scoped observations for either. Existing Predictor outputs
  remain in diagnostics. Their provenance does not establish comparability for
  ranking, and a predicted acceptance rate does not establish verified reliability.
- All admitted candidates must have usable evidence on the same basis before a
  dimension participates. Otherwise the result records why it was omitted
  (`missing`, `conflicting` or `incomparable`) and reports reduced evidence
  confidence. Missing optional evidence keeps a candidate in the order. Confidence
  describes evidence coverage, with no statistical calibration.
- The typed policy can supply an explicit ordered profile preference before
  metric comparison. The CLI policies have no such preferences. The registry
  has no priority field. Remaining ties use ascending canonical identity
  (provider, model ID, version, backend, requested model, effort). A null identity
  component sorts as the empty string. Configured profile order and execution
  mode do not enter the v3 rank.

`routing show ID --json` includes `ranking` in v3 records. It contains the
policy and snapshot hash, ordered candidates with one-based positions, excluded
candidates with verdicts and reasons, compared and omitted dimensions, and the
recommendation and explanation. Candidate entries contain evidence references,
per-dimension states, the canonical key and the first differing criterion against
the preceding candidate (or the runner-up for the winner).

For example, with these **illustrative** observations on comparable bases and
all four candidates admitted, balanced selects A, cost selects B, performance
selects C, and latency selects D.

| Candidate | Optional capability supported | Estimated USD | Latency (ms) | Reliability |
| --- | --- | ---: | ---: | ---: |
| A | Yes | 2 | 300 | 0.70 |
| B | No | 1 | 100 | 0.80 |
| C | Yes | 3 | 200 | 0.95 |
| D | No | 4 | 50 | 0.60 |

If D has no latency observation, every policy omits the latency comparison and
D remains admitted. If B lacks a mandatory capability or fails the budget check,
no policy ranks B.

Ordinary shadow runs currently lack scoped local attestations and verified ranking
observations. They can abstain at eligibility or use canonical order when admission
succeeds and comparison evidence is sparse. Broader evidence coverage requires
scoped adapter observations and comparable execution cohorts.

## Phase 3C: live rules routing

Rules mode requires an explicit opt-in. The initial live path is shared-workspace
fanout on Linux with the existing Claude executor, first-party Claude OAuth,
`edit` permissions and a finite positive `--max-cost`. Tool overrides, CLI
passthrough, alternative providers, solo/auto topology, and worktrees are outside
this scope. Both existing scheduler settings are available.

Use a reviewed registry whose exact Anthropic model IDs have known, allowed
lifecycle and text capability evidence. An explicit effort requires corresponding
registry evidence. The bundled catalog can abstain because it leaves some of these
facts unknown. The following uses illustrative **per-invocation estimates**.
Set the shell variables to exact IDs in your reviewed catalog and use estimates
appropriate to your workload.

```bash
orch models validate ./catalog.json
orch routing verify --registry ./catalog.json -C "$PWD" --agent "claude:$PLANNER_MODEL" \
  --estimate-usd 0.50 --confirm-model-call
orch routing verify --registry ./catalog.json -C "$PWD" --agent "claude:$WORKER_MODEL" \
  --estimate-usd 0.25 --confirm-model-call

orch --db ./runs.db run "Review the public API" -C "$PWD" \
  --router rules --registry ./catalog.json --ranking-policy balanced \
  --topology fanout --workspace shared --max-cost 3 \
  --planner "claude:$PLANNER_MODEL" \
  --agent "claude:$PLANNER_MODEL" --agent "claude:$WORKER_MODEL"
orch --db ./runs.db show RUN_ID
orch --db ./runs.db routing show DECISION_ID --json
```

### Local access verification

Each `verify` command requires explicit approval for one normal model request that
can incur charges. It checks the logged-in account with the configured
`claude auth status --json`, the exact executable and CLI version, relevant local
settings, the controlled subprocess environment, the workspace and the permission
arguments. Verification succeeds only when a successful assistant event names the
exact requested model and the CLI reports a usable cost within the supplied estimate.
Orch records a 24-hour attestation under `~/.orch/routing-attestations`, outside
the workspace and the agent-writable temporary roots, with owner-only permissions.
It checks ownership and type on the attestation file handle and refuses symlinks. The exact profile,
effort, registry hash and invocation fingerprint identify the record. Account
identifiers and auth output stay out of the database. Only opaque evidence references
appear in decisions.

The trust boundary includes the logged-in OS user, the local executable, its
OAuth status report and trusted directories on `PATH`. Rules mode rejects
executables, credentials, attestation storage and `PATH` entries under the
workspace or agent-writable temporary roots. It also rejects relative `PATH`
entries. Rules invocations load user settings and disable project/local settings
and configured MCP servers. Orch refuses conflicting permission or sandbox
settings and declines managed MCP configurations. A user who can replace the executable or write the private
attestation directory already controls local execution. Orch refuses known alternate
credentials, provider overrides and unverified settings that can change the invocation.
Rules runs only perform local status/version probes and use the pinned executable and
environment for model calls. They never run enrollment or model probes automatically.
Remote entitlement can still change between the status check and the request.

### Dispatch and accounting

The configured lineup defines the worker pool. Explicit `--model` and `--effort`
restrict live worker candidates. Explicit planner and reviewer selections remain fixed.
Planner repair calls and any reviewer chosen by the existing mode must pass the same
hard gates and use their own reservation. With `--planner`, the CLI also fixes the
reviewer as before. With review enabled, admission holds the largest quote for the
existing reviewer pool. `--no-review` releases that requirement.

The live router uses the existing task metadata, workspace, permission and text
requirements. Planner output carries no structured tool or context requirement.
The existing executor enforces its sandbox. Rules ranking uses comparable declared
cost estimates and canonical ties when other ranking evidence is missing. Planner,
reviewer and task dependency ordering retain their existing policies. The Scheduler
places the selected profile on one of its compatible slots, within the existing
idle and retry constraints. Busy slots wait. A terminal eligibility or budget failure
records an abstention and launches no unverified fallback.

One Supervisor event loop owns each run's spend and worker slots. Admission and the
in-memory slot and budget claim occur without yielding. Every later claim sees the
previous claim. Live spending and active quotes use decimal addition, including
when they exactly reach the run cap. Before a model call, Orch checks the selected profile, current
budget, account and evidence again with the attempt's own reservation excluded.
The existing SQLite transaction records the decision and links the attempt before
launch. It ends before subprocess execution. Failure, cancellation and retry reconcile
or release the reservation. Checks retain the worker slot until they finish.
Rules subprocess cleanup bounds the wait for the process and inherited pipes.
Orch signals the model CLI's process group on failure to clean up. A process
that escapes its group is outside that termination guarantee.

Quotes are estimates, including the mandatory reviewer reserve. A verification call
establishes access and observed reporting for that call. It gives no upper bound
for a longer invocation. Actual CLI-reported spend can exceed an estimate.
Missing incurred cost blocks further paid admission. If a worker exceeds its
estimate and review no longer fits, review abstains and the run reports failure.
A required reviewer that fails its invocation also fails the run.
`--strict-billing` reports `billing_bound_unsupported` for the current CLIs.

### Inspection, replay and limits

Schema v4 stores live decisions alongside shadow decisions. `recommendation`
records the ranking result, `selection` records the claimed slot, profile and
admission, and `actual` comes from the linked attempt. Live rules capture observed
identity from assistant events. Conflicting models or an assistant event missing
its model invalidate an otherwise successful reply. Abstentions have no linked attempt and appear in `orch show`.
Replay uses the pinned ranking inputs and makes no calls.

The attempt ID identifies its reservation. Inspection derives reconciliation from
the attempt, including reported cost and release with unknown cost. An unfinished
attempt reads `active_or_interrupted`. After abrupt process termination no new
run inherits that process's in-memory claims. Its old record still represents
unresolved execution and possible spend. The estimated cap is per run and cannot
coordinate provider spend across independent runs.

The next extensions are scoped verification for other executors and workspace
types, calibrated cost evidence, and explicit task tool or context requirements.
A richer policy can consume comparable latency and reliability observations when
they become available.

## Phase 4B offline calibration

Model calibration and backtesting read Schema v4 execution evidence with explicit
time windows and frozen Predictor inputs. They publish versioned artifacts with
coverage, intervals and readiness. Production ranking, dispatch and budget policy
remain independent of those artifacts. See the [calibration contract](model-calibration.md).
