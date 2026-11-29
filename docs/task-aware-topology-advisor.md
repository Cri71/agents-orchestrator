# Phase 7D topology advisor

Starting main is `536b07fd1378ac55e06aa904edd3268860edb141`. It includes PR #70
and the replay-feature preservation fix `47e1f866e428abb4e16f388fe6c472347ef8d748`.

## Architecture and supported configurations

1. `Config` resolves slot count and cyclic profile assignment, Planner and Reviewer,
   mode, Scheduler policy, verification and workspace settings. The Supervisor creates
   a run, pins routing inputs where enabled, checks supported runtimes and sets up a
   workspace. User goals and repository contents are unnecessary for the advisor.
2. `fanout` asks the existing Planner to split work. Its parser normalizes labels,
   limits tasks, fills keys, drops self/unknown dependencies and validates cycles.
   A stored post-plan graph is the accepted Planner graph. Its source reply and
   discarded edges are unavailable for this analysis. Explicit offline edges are
   checked strictly, with unresolved references rejected.
3. `solo` makes a tagging call, assigns one Worker to the whole goal and can run
   the Reviewer and checks. It uses the first profile. `auto` incurs planning first
   and calls existing `topology.decide`, which can merge coupled tasks, insert
   ordering edges and collapse to Solo. That is the existing production heuristic.
   The new advisor observes the accepted graph before that transformation.
4. Slots and the Scheduler operate on ready tasks. Shadow scheduling records a
   placement recommendation while dispatch uses first fit. Live scheduling can use
   the critical path and Predictor. Model Rules use Registry and invocation proof,
   then admission and ranking, for each dispatch. A topology recommendation does
   not supply a model, change a slot assignment or reserve money.
5. Shared workspace exposes one working tree. Worktree mode uses isolated attempts
   and integrates Git changes. Integration may conflict even when Planner ownership
   appears disjoint. Existing checks, retries, integration, final checks and review
   determine delivery. Rules supports shared fanout with a positive estimated cap,
   edit permissions and scoped runtime configurations. Existing Reviewer reserves
   and attempt accounting apply at dispatch. Ordinary review can still be skipped by
   existing budget or run-state logic.

| Advisor strategy | Supported execution mapping | Role structure |
| --- | --- | --- |
| Orch Solo | `--topology solo`, one active Worker | Tagger, Worker, configured Reviewer |
| Single-worker orchestrated | `--topology fanout --agents 1` | Planner, serial ready Workers, configured Reviewer |
| Parallel fanout | Existing `fanout`, more than one active slot | Planner, independent ready Workers, configured Reviewer |
| Staged fanout | Existing `fanout` with dependencies | Planner, graph-gated ready Workers, configured Reviewer |
| External Direct Solo | External benchmark arm | External Codex execution and independent benchmark checker |

Staged fanout is an advice label. Workspace, Scheduler mode and topology are separate
settings. A recommended concurrency is a useful number of simultaneously active
Workers, bounded by configured slots and supplied preflight. It does not set
`--agents`, infer CLI launches from role count, or infer requests inside a CLI.
External Direct Solo remains unavailable to the Orch advisor.

## Decision and evidence contracts

The version 1 envelope stores Phase 7C task features and their provenance, constraints,
policy and its digest, graph and assessment, candidate rejection reasons, selected
advice, and the complete advice digest. Heuristic classification and priors stay
separate from measured observations. The shared-state fact is independently supplied
or unknown. File count supplies no evidence for independence.

- **Pre-plan.** Use explicit task metadata and configuration. No graph, depth,
  ready set, dependencies between generated tasks or measured critical path exists.
  Known Planner-derived facts and graph-bound admission proofs are rejected at
  this boundary. An independently supplied dependency fact can describe the
  goal, while a generated graph remains unavailable. A corroborated one-file,
  root, reversible Simple or Trivial task can receive the
  minimal prior if role, security and budget requirements are satisfied. With other
  inputs the advisor can abstain. It never infers difficulty from prompt text.
- **Post-plan.** A bounded iterative frontier traversal checks reference integrity,
  duplicates and cycles and reports root ready width, maximum breadth of
  topological levels, a longest dependency path in task units, and weakly connected
  groups. Maximum level breadth is a realizable structural frontier. The
  `n - depth + 1` field is an upper bound on maximum antichain width. The advisor
  avoids full transitive closure and schedule enumeration. Tie choices are stable.
  Scope caps are 1,000 tasks and 100,000 edges. A live plan beyond the capture bounds skips the post-plan snapshot while its existing execution proceeds.
- **Parallel safety.** Overlapping or unknown ownership limits advice to sequential
  execution. Shared workspace also requires a declared isolated shared-state scope
  for parallel advice. Worktrees isolate writes; they do not certify absence of
  integrations or external shared state. Declared shared state, unrestricted commands
  and contradictory task facts prevent parallel advice. Ownership keys are digests
  of normalized, relative file paths. They document declared ownership and do not
  validate actual writes or symlink resolution.
- **Feasibility.** The operator supplies a scoped preflight reference, verified
  Worker slot count, supported topologies, role/check availability, workspace
  and permissions. Post-plan preflight must bind the exact saved graph digest.
  Run the structural analysis first to obtain `plan_sha256` and bind it after
  checking that the approved profiles cover every task. The advisor validates
  these bindings and treats profile/role approval as an operator assertion.
  It does not authenticate offline approval or grant runtime access.
- **Cumulative admission.** For capped advice, supply the cap in
  `limits.budget_cap_usd` and the complete `workflow_budget` below. The existing
  budget evaluator tests accounted spend, unrelated active reservations, the
  per-Worker-attempt quote ceiling multiplied by all tasks and permitted
  attempts, remaining Planner costs, mandatory Reviewer reserve and paid
  verification. Pre-plan uses the configured task ceiling. A slot-count
  assertion cannot pass this gate. Missing or insufficient evidence leaves
  structural opportunities visible and the executable recommendation empty.
  The check is conservative and produces no reservation or billing guarantee.
- **Production observation.** The observer runs twice only when opted in and saves
  both snapshots in existing run configuration JSON at finalization. It sends no
  agent calls, runs no profile probes and makes no new reservations or database
  scans. The normal run still independently performs every check. Shadow can show
  structural opportunity and why a candidate is blocked. It currently lacks a
  frozen, graph-wide feasibility preflight, so it leaves the strict recommendation
  null. Solo's tagger does not supply a decomposed DAG. Post-plan never removes the
  Planner or revises elapsed planning overhead.
- **Priors.** Default policy enables minimal, parallel and staged choices. Any of the
  three may be disabled using the version 1 policy JSON. Dependencies favour staged
  if parallel readiness is defensible. Wide independent graphs favour fanout.
  Otherwise a serial Worker may retain the plan. Candidate feasibility is evaluated
  first. The priors have no probabilities, speedup or monetary estimates.

The advisor sits after known user restrictions and accepts only bounds already
established by the existing eligibility and admission path or supplied in an offline
fixture. Existing model ranking then resolves one profile per actual dispatch, and
the Scheduler places it. A future caller could first bound candidate workflows
with the cheapest eligible and fully reserved arrangement, then reassess actual
chosen profiles once before dispatch. This phase does neither operation for live runs.

## Exact CLI commands

Analyze a new manifest, inspect pre-plan facts, and inspect a separately recorded graph.

```sh
orch routing topology --input pre.json --stage pre_plan
orch routing topology --input plan.json --stage post_plan
orch routing topology --input plan.json --policy priors.json --hints additional-facts.json
```

An illustrative offline graph. The reference is a fixture identifier.

```json
{
  "version": 1,
  "limits": {"topology": "fanout", "agents": 3, "workspace": "worktree"},
  "task": {"category": "code", "size": "m", "difficulty": "medium"},
  "shared_state": "isolated",
  "admission": {
    "worker_slots": 3,
    "reviewer": true,
    "topologies": ["fanout"],
    "workspace": "worktree",
    "permission": "edit-sandbox",
    "reference": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "plan_sha256": "c5e11e360856fc25c343b5ec1b70b91ab72f5972e056fde068dde29f0ec852f1"
  },
  "plan": [
    {"id": "t1", "depends_on": [], "files": ["a.py"]},
    {"id": "t2", "depends_on": [], "files": ["b.py"]},
    {"id": "t3", "depends_on": ["t1", "t2"], "files": ["c.py"]}
  ]
}
```

Use null or omit dependency or ownership evidence where unknown. Use an empty
array for an affirmative claim of no dependencies or no owned files. Pre-plan
manifest omits `plan` and can use independently supplied difficulty, file count,
dependency count/depth, reversibility, consequence and verification. Set
`checks_required` plus `checks_configured` for mandatory existing checks.
Independent verification is separately expressed by `independent_required` and
the scoped `admission.independent_check`, so a normal shell check does not imply
independent acceptance. For a capped manifest, set both `capped` and `budget_cap_usd` in `limits`.
Provide `workflow_budget` fields `accounted_usd`, `active_reservations_usd`,
`worker_attempt_ceiling_usd`, `remaining_planner_usd`, `reviewer_usd`,
`paid_verification_usd`, and `unknown_cost_attempts`. Use explicit zero for a
known absent cost, and leave the whole proof out when it cannot be established.
`reviewer_usd` can be null when review is disabled. An optional
`admission.budget_slots` can further restrict the concurrency after the
cumulative quote passes. Pre-plan also requires `admission.planner` for the
tagger or Planner.
A policy file can contain `{"version":1,"minimal":true,"parallel":false,"staged":true}`.

The first command below opts in during an already authorized run, using whatever
ordinary routing and execution options the operator has chosen. Use fake agents
for experiments in this phase.

```sh
orch --db "$db" run -C "$checkout" --topology-advice default --no-tui "$goal"
orch --db "$db" routing topology --run-id "$id" --stage pre_plan
orch --db "$db" routing topology --run-id "$id" --stage post_plan
orch --db "$db" routing topology --run-id "$id" --stage post_plan --hints supplemental.json
```

Offline read returns saved advice exactly after digest verification. Explicit policy,
hint or evidence overrides produce a newly hashed counterfactual alongside the
original. Hints preserve the saved facts, add provenance for missing values and
record conflicts. Post-plan replay first fills missing file count, edge count
and depth from the frozen graph when known. A contradictory hint preserves the
observed fact and suppresses parallel advice. Attempts to change concurrency,
ownership, dependencies, shared state or admission are rejected with
`topology_hint_targets_frozen_structure`. Archived runs without an advisor snapshot have no saved topology
advice. Use explicit offline inputs with available plan metadata. The existing
routing decision replay still reads older profile-routing decisions.

## Measurements and Phase 8 boundary

Existing Store metrics contain Planner and Reviewer CLI wall time, Worker attempt
wall time, queue wait, execution makespan, check times and total run wall time.
Retries and failed invocations belong in resource totals. Queue and parallel role
durations can overlap. The legacy `schedule_overhead_ms` is a critical-path
residual and cannot identify integration, admission, reservation, or merge handling
as individually observed phases. These intervals and separate prompt framing work
are unavailable unless independently instrumented. Timing uses distinct summed
execution and elapsed fields. No complement of overlapping durations is assigned
to an unobserved phase.

For independent benchmark observations the advisor's descriptive view uses the
Phase 7B outcome labels and strict attempt resource accounting. Cached input is
included once. Partial invocation, censored timing and unknown usage remain
explicit. Resource summaries may be broken out by Planner, Worker and Reviewer.
Actual pay, internal model requests and subscription quota remain unknown.
See `orch models requested-profile report` for existing cohort reports.

The advisor reuses `EvidenceLookup.snapshot()` plus the existing validated,
reviewed Phase 7B report path. Evidence may be inspected offline with
`--evidence`, `--cutoff`, `--until` and `--reviewed-report-sha256` together.
Supply a frozen `as_of` epoch in the manifest. Stale, premature, malformed and
unreviewed reports are distinguished. A fresh requested-profile report still
does not represent a controlled topology contrast and cannot supply ranking values.

A future evidence source can use the same snapshot interface with topology-specific
observations and a separately reviewed report kind. A report should key on
normalized goal stratum, task graph and plan hash, strategy and concurrency,
profiles for Planner/tagger, Workers and Reviewer, prompt and checks contract,
workspace, authentication, executable/CLI version and runtime scope. It should
retain independent delivery and operational outcomes, integration failures,
elapsed and role duration, retries, tokens, costs and per-verified-delivery
ratios along with coverage, provenance, intervals, windows and review digest.
Phase 8 can read existing records. Preserve their IDs in the evidence so a
new training snapshot can join facts without duplicating execution telemetry.

| Existing record | Evidence already available | Logical evidence to attach |
| --- | --- | --- |
| Runs and tasks | Configuration, actual topology, elapsed boundaries, accepted DAG, declared ownership | Frozen pre-auto graph, normalized workload stratum, policy assignment and compatibility identity |
| Attempts and routing decisions | Role/profile, requests, placement, timing, retries, merge status, admission/reserves | Whole-workflow preflight proof, launch ledger completeness and independently timed missing phases |
| Invocation facts | Local confirmation and usage evidence where supported | Explicit coverage/uncertainty and complete runtime binding for matched comparisons |
| Acceptance labels | Independent verdict with provenance | Matched topology-arm identity, protected checker identity and family split |
 Physical
SQLite layout stays outside this interface. No new engine or Scheduler is needed.
Profile readiness thresholds remain in Phase 7B. A topology report additionally
needs matched strategy assignments, comparable complete runtime and checker
contracts, execution- and integration-failure coverage, no leakage between
families, and uncertainty for cost/time per verified delivery before it can
influence advice.

## Phase 7A descriptive comparison

The archived fixed and automatic Rules cells used shared fanout, a Low Planner
and Reviewer, and a single generated Worker task. Fixed Low and High assigned
the indicated Worker effort. Automatic Rules selected High. The external Direct
Solo arm used a Low Worker and the independent benchmark checker. It had no
Orch Planner or Reviewer. No counterfactual in this section was executed.

| Strategy | Independent delivery | Operational | Total reported tokens | Median wall (s) | API-equivalent cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| Fixed High | 3/3 | 3/3 | 660,522 | 56.066 | $0.03236140 |
| Direct Solo | 3/3 | 2/3 | 505,907 | 45.296 | Incomplete, two cells with complete cost |
| Automatic Rules | 3/3 | 3/3 | 494,396 | 60.822 | $0.02441030 |
| Fixed Low | 1/3 | 1/3 | 599,523 | 51.722 | $0.03676009 |

The Automatic Rules Worker graphs have one root with no task dependencies. In
each, the recorded Worker dispatch and Reviewer reservation support a
descriptive conditional concurrency of one for that workflow. Pre-plan
eligibility of alternative workflows cannot be reconstructed from that record.

| Case | Available Planner facts | Post-plan advice | Missing evidence |
| --- | --- | --- | --- |
| A, signed rounding | fix/s/easy, one declared file, single Worker task | Single-worker fanout, concurrency 1, keep Reviewer and checker | Independent necessity of decomposition or review and counterfactual cost |
| B, label counts | code/m/medium, two declared files, single Worker task | Single-worker fanout, concurrency 1, keep Reviewer and checker | Whether implementation and tests could be decomposed independently |
| C, dependency ordering | fix/m/hard, one declared file, single Worker task | Single-worker fanout, concurrency 1, keep Reviewer and checker | Whether solving the algorithm could be decomposed, and missing Direct Solo invocation evidence |

Task C's graph algorithm is distinct from the execution DAG. Task C Fixed Low
failed integrity before functional verification. Its functional correctness
remains unknown. Task C Direct Solo passed independent acceptance with
incomplete invocation evidence. Three matched families with one observation
per strategy and mixed role configurations cannot establish causal topology
benefits. The exploratory Task A result stays separate.

## Prospective benchmarks

Freeze the implementation, wheel, Registry, preflight scope, exact backend
profiles, task goal and initial commit, constraints, checker digest, Planner
prompt and attempt policy before approval. Reset the workspace per cell and
record seed/order. The protected evaluator runs outside the agent workspace;
retain failures, cancellations, abstentions, integration trouble and all
incurred resources. Document any planning differences and missing measurements.

**A — concurrency within the same topology.** Compare one versus two Worker
slots under existing shared Rules fanout, fixing Worker model and effort and
keeping Planner, Reviewer, Checker, quotes and candidate budget policy equivalent.
A two-slot pool can repeat the same approved profile. Use matching topology
and task input, document independent-test results and profile choices. Freeze
the same sufficient workflow budget within each stratum, including every
Worker task and attempt, Reviewer and any paid checker. For a
substudy holding the generated DAG fixed, preregister a reviewed offline
plan fixture before the trial and keep any end-to-end replanning estimand
separate. The shipped CLI replans at run time. For each decomposable family, a frozen
design must demonstrate a frontier of at least two independent tasks with
disjoint declared ownership and a compatible shared-state scope. The wide
families exercise separate modules, independently verifiable data partitions,
or work gated after a common prerequisite. Record the actual widest admitted
frontier and overlap. Retain plans that fail to expose two ready Workers as
assignment outcomes. Report that coverage and keep the one-task overhead
controls separate from the parallel-opportunity stratum.

| Task family | Scope target | Window |
| --- | --- | --- |
| Small fix with rollback assertions | 1 Worker task | Training |
| Numerical edge-case implementation | 1 | Training |
| Notebook repair with clean-kernel reference | 1 | Holdout |
| Scientific-computing invariant check | 1 | Holdout |
| Multi-file debugging and integration | Up to 4 | Training |
| Data-analysis partitions and merge check | Up to 4 | Training |
| Larger decomposable library implementation | Up to 4 | Holdout |
| Dependency-heavy repository change | Up to 4 | Holdout |

Run two arms per distinct family, alternating slot order within training/holdout
and strata. Freeze a cutoff before opening holdout. These 16 cells reserve **72
expected model CLI invocations** if the plan meets each scope target, with
**88 maximum** using one additional Planner retry per cell. Both use one Worker
attempt per task and one Reviewer. At the old pilot envelope of $0.0325 per
launch, the planning proxy is $2.34 expected or $2.86 maximum. Recompute using
the actual approved Registry and task scope. Checker process launches and
profile verification are accounted for separately. Scope and attestations are
checked offline first. Real verification renewals need separate approval.

**B — whole execution strategy.** Reuse the six-family Phase 7C frozen policy
experiment where appropriate. Add external Direct Solo versus Orch Rules
or different effort policy only when the question concerns the combined
workflow. A paired six-family three-role Rules comparison uses 36 task CLI
invocations, with 48 maximum before verification, as in the Phase 7C plan.
Replacing one arm with external Direct Solo yields 24 expected task CLI
invocations, with 30 maximum, and changes the estimand. This assumes one
launch per external Solo cell and one optional Planner retry per Rules cell.
Hold Worker settings fixed wherever runtime scope permits. Track all changes
to topology, roles, prompts, workspace and effort explicitly. No isolated
topology effect follows from changing several factors together.

Export portable controlled observations using distinct strategy identifiers.
Use reviewed Phase 7B validation/merge; these topology rows must stay outside
the fixed-profile A/B calibration comparison. Freeze family identities shared
by matched arms and keep holdout independent. The small proposed trial is a
protocol check. For deployment consideration, target at least 20 independently
matched training and 20 matched holdout families per compatibility stratum
where those Phase 7B gates apply, plus controlled evidence on integration
risk, reviewer and failure coverage, and narrow enough uncertainty to support
preregistered correctness noninferiority and efficiency thresholds. Study
simple, highly coupled and truly parallel graphs separately. No production
promotion is part of Phase 7D.

### Consolidated Phase 7B–7D planning

Reuse one protected fixture, launch-ledger and portable-export pipeline.
Start with a fake pilot that exercises the genuinely parallel families.
For separately approved real data, share a preregistered fixed-profile,
one-slot Rules reference arm only when family, acceptance rubric, runtime,
Planner and Reviewer scope, and role settings match exactly. A Phase 7B
effort pair changes only Worker effort. A Phase 7D concurrency pair changes
only the slot assignment and requires eligible parallel opportunity. The
Phase 7C recommendation contrast can reuse compatible assigned-profile
cells with their original provenance and a frozen policy assignment. If
several dimensions vary, label it as a strategy comparison.

Count a shared reference arm once, preserve distinct contrast and coverage
ledgers, and keep family splits common across analyses. Do not recycle a
held-out observation into training for another contrast. Add external
Direct Solo or a worktree-vs-shared comparison only when the question is
about the complete workflow, since Rules cannot currently hold those
runtime modes constant. The Phase 7A single-Worker archive is a baseline
for measurement and replay, with no evidence of parallel throughput.

## Measuring advisor overhead

```sh
python tests/measure_topology_advisor.py --directory "$scratch" --samples 100
```

The synthetic wide, deep and mixed graphs contain 1, 10, 50, 100 and 1,000 tasks.
Report median and p90 for task-feature and graph freezing, iterative dependency
analysis, eligibility/concurrency, ranking, encoding/digest, and the existing
SQLite run-config write. Paired shadow time includes both Advisor boundaries
and the final config update. The benchmark omits Planner, Scheduler, models
and actual integration. Its durations do not establish execution speedup.
