# Proposed requested-profile benchmark block

The next block is a draft for separate approval. It can test the evidence
pathway and add independent families. It cannot qualify an offline
comparison for performance projection by itself.

## Fixed execution and assignment

Use merged Orch `fd893017cad77de5a487377043be853a2699a38e`, including
shared-edit-v2, and the reviewed Registry digest
`d6abe316e16bc721eb1b6670248bff00df90b16ebc59056eafa220d091f03643`.
Use Codex CLI 0.172.0, saved ChatGPT subscription, shared edit scope,
the same launcher and permissions, and the same requested
`gpt-6-luna` profiles. Freeze executable, seed, runtime configuration and
checker digests in the manifest before any call. The next protocol version
may suppress interpreter bytecode only if the environment setting reaches
the native model tools during local preflight. Otherwise keep the strict
file allowlist and report any extra artifacts as integrity failures.

- A is Fixed Low. B is Fixed High. C is Automatic Rules. D is Direct Solo.
- Rules uses balanced ranking, shadow scheduling, fresh Stores, a Low
  Planner and Reviewer, one Worker task and attempt, and up to one Planner
  retry. Direct Solo is a single Low execution with the same edit scope.
- Retain the 50,000 input and 10,000 output planning envelopes, $0.15 Rules
  admission limit and Reviewer reserve. Confirm estimates from actual
  fixture sizes and registry rates before preregistration.

| Family | Category and intended stratum | Assignment | Arm order | Independent acceptance |
| --- | --- | --- | --- | --- |
| Parser plus callers | Multi-file debugging, medium, small | Training | A → B → D → C | Deterministic seed failure, regression matrix for error cases and preservation of a caller contract |
| Numerical solver | Scientific computing, medium, small | Training | B → C → A → D | Hand-derived reference, fixed output and convergence tolerances, singular or degenerate cases |
| Table reconciliation | Data analysis, medium, small | Held out | C → D → B → A | Fixed schema, missing-value and duplicate cases, permutation invariance and reconciled aggregate checks |
| Notebook feature | Notebook implementation, medium, small | Held out | D → A → C → B | Fresh-kernel execution, pinned data, checked outputs and deliverable integrity |

Commit fixture and checker versions before execution. Use the table's
Williams sequences, with recorded assignment seed `20261129`. The
sequences balance positions and adjacent strategy pairs across four
families. Run training families first. Freeze the exclusive UTC cutoff
after their evidence becomes available, then start held-out families.
The exporter must retain immutable `available_at` and
`acceptance_available_at` epoch timestamps on each completed cell. A
single final availability timestamp would put the training verdicts after
the cutoff and make the holdout design unusable.
Keep held-out families separate and reject overlaps through family and
case fingerprints. Keep declared difficulty and size alongside actual
Planner tags. A mismatched observed scope earns a separate stratum.

## Calls and evidence

The block has 16 cells and **40 expected task CLI invocations**, with a
**52-call ceiling**. Twelve Rules cells can each retry the
Planner once. Four Direct Solo cells make one call each. At $0.0325 per
call, the planned API-equivalent estimates are $1.30 and $1.69.
Check both receipts against the exact workspace, account, executable,
Registry and scope without calls. If both profiles require renewed
receipts, obtain separate approval for two verification invocations
and their $0.013 planning allowance. Keep verification costs separate.

Freeze the seed and use every scheduled assignment once. Preserve
failure, cancellation, abstention, reviewer and integrity evidence and
the process launch ledger. Record workload tags, measured and censored
timing, request confirmation, cached and uncached usage, and reconciled
or unknown cost. Treat quota and billed cost as unknown unless
independently established. Keep external checker evidence available
for receipt review. Run kept case data through the existing Phase 7A
controlled report envelope and frozen plan fields accepted by
`models requested-profile ingest-pilot`. Keep every scheduled row,
including unstarted markers. The adapter normalizes finished observations
automatically and does not synthesize attempts. A new manifest can use
A/B/C/D arms with distinct case IDs. Validate its export offline before
authorising model use.

## Current offline gates and outstanding data

Each gate applies to a comparable task and execution stratum. The two
fixed arms supply matched pairs. Role attempts and repeated executions
of a case family contribute at most one independent unit for each arm.

| Gate | Exact current rule | Remaining from Phase 7A |
| --- | --- | --- |
| Training and holdout counts | At least 20 matched independent families in each window | Each old stratum has one training pair and zero holdout. It is short at least 19 training and 20 holdout pairs within that scope. |
| Matched overlap | At least 80% of the union of case families in each window have both compatible, attributed and independently labelled arms | Training overlap has one valid pair per stratum. Holdout is empty. At a 20-pair minimum, compare against at most 25 union families in each window. |
| Latency coverage and bounds | At least 80% measured Worker latency for each arm in both windows, with finite 95% DKW median interval endpoints | At 20 matched families, collect at least 16 measured durations per arm per window. A singleton supplies no finite DKW interval. |
| Success interval | 95% Wilson interval width at most 0.40 for each arm in each window | Actual required count depends on outcomes. At a 50% success rate, 20 units miss the width gate and 21 suffice. |
| Holdout calibration | Absolute training-versus-holdout independent-delivery rate gap at most 0.15 for each arm | No gap can be evaluated without holdout. The observed rate determines readiness. |
| Freshness and scope | Training completion is within 30 days of both the cutoff and the holdout end. Both windows use the same compatible requested profiles, including CLI version, and evaluator | Preserve exact configuration and finish both windows while the estimates remain fresh. |

The four-family block adds at most two training and two held-out
pairs in a shared stratum. Different task tags may leave fewer.
A distinct frozen plan, Registry or runtime scope creates a distinct
cohort and contributes no credit to Phase 7A counts. Even under a single
comparable new scope, the draft falls at least 18 training and 18 held-out
pairs short after execution. To target readiness in a future larger
plan, preregister at least 20 plus 20 independent families per
intended scope, with contingency for interval precision, missing
labels, scope mismatches and censored timing. Review the artifact
separately before any offline performance projection. It cannot
authorize live routing.
