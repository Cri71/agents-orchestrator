# Controlled live Worker exploration

Phase 9C starts at `021d0a1d50024ce11e370855329ce66c020e779e`, the merge of PR #78 with both review fixes. The ordinary Rules ranking remains the exploitation baseline. Codex Rules supplies the admitted requested profiles and current account, CLI, Registry, receipt and budget evidence. The Supervisor inserts the selection after the first-attempt ranking and before claiming a Worker slot. It reuses the Phase 9A exact sampler, existing first-fit placement, shared reservations, and the Rules launch path. Phase 7C, 7D and Performance Shadow remain advisory.

## Activation and independent approval

An operator must pass `--exploration-live SELECTION.json` for each run. Supported runs use Codex Rules, explicit Worker profiles, approved Codex requests, mandatory review, `--workspace shared --topology fanout --permissions edit`, and `--scheduler shadow` (the existing first-fit placement). Rules preflight and receipt checks still apply. Use at least two approved Worker profiles for a nonzero alternative probability. Compatible profiles must appear in both the existing executed lineup and the live alternative allowlist. Keep Planner and Reviewer explicitly configured. A Worker model/effort pin continues to constrain Worker admission. There is no mixing live and exploration Shadow in one run. Ordinary Shadow, Performance Shadow, Off and Adaptive Live cannot select live exploratory actions.

An example selection uses an expiry timestamp specified by the operator. The model and effort strings below are illustrative.

```json
{
  "version": 1,
  "policy": {
    "version": 1,
    "enabled": true,
    "epsilon": 0.05,
    "allow_profiles": ["codex:APPROVED-MODEL:low"]
  },
  "max_assignments": 1,
  "max_reserved_usd": 0.25,
  "expires_at": 1893456000,
  "interactive": true,
  "plan_sha256": null,
  "task_safety": {}
}
```

With `interactive: true` and `--no-tui` on a terminal, Orch presents the accepted DAG and its task digests after the Planner finishes, before any Worker claim. Review the full goal, task contents, dependencies and ownership independently. Respond with one JSON line containing the presented `plan_sha256` and `task_safety` map keyed by the reviewed task digests. Decline using a blank line. Invalid submissions, an expired review, or a review timeout (at most ten minutes) leave ordinary Rules selection in force. The review prompt is terminal output and can contain private task text. Treat the accepted plan as material to be reviewed by the operator.

For a known deterministic plan, omit the interactive option and use `orch routing exploration plan-review PLAN.json --cwd PROJECT --goal 'EXACT GOAL'` to calculate digests from an independently reviewed Planner JSON object using the same task limit. Put its plan digest and independently assessed task map in the selection. Both workflows bind the exact goal, canonical project directory, starting Git revision, accepted task prompts, dependencies, ownership declarations and normalized Planner facts. A changed digest or revision suppresses exploration. This binding cannot inventory arbitrary external side effects or attest to all uncommitted workspace contents. Verify the disposable shared project and its ownership before approval. Blank, missing or high-risk task declarations fail closed.

Each positively reviewed task must explicitly establish the Phase 9A low-reversible contract:

```json
{
  "consequence": "low",
  "reversibility": "reversible",
  "exact_model_required": false,
  "ownership_cleared": true,
  "requires_abstention": false
}
```

An example run shape, for a separately authorized and qualified environment:

```bash
orch --db "$EXECUTION_DB" run --router rules --workspace shared --topology fanout \
  --permissions edit --scheduler shadow --no-tui --max-cost "$RUN_CEILING" \
  --codex-auth subscription --registry "$REGISTRY" \
  --agent "$HIGH" --agent "$LOW" --planner "$HIGH" \
  --allow-codex-request "$HIGH" --allow-codex-request "$LOW" \
  --exploration-live "$SELECTION" --evidence-archive "$ARCHIVE" --evidence-db "$EVIDENCE_DB" \
  --cwd "$PROJECT" "$GOAL"
```

## Selection and accounting

The live filter starts with genuinely admitted idle Worker candidates, removes profiles that fail Phase 9A evidence or scope checks, and then removes unaffordable alternatives using their existing full-attempt admission quote. The alternative count and resource ceilings are independent of the global run budget. Required Reviewer reserves and active Worker reservations have already been checked by Rules. Exact mass is `1 - epsilon` on the baseline and `epsilon / K` on each remaining alternative. When exploration is suppressed, a qualified baseline gets probability one. The existing Rules fallback path remains available when there is no qualified Phase 9A proposal.

Store allocation of the decision ID, sampling, proposal and reservation record commit occur synchronously in the single Supervisor event-loop turn. The existing slot claim uses that exact chosen profile and admission. Another Worker cannot interleave a last-count claim or consume the same reservation. The Store verifies the chosen slot and requested profile when linking the unique actual attempt. An alternative consumes one count and its entire quote once the claim commits. These allowances are never recycled, including for unlaunched, failed or cancelled assignments. Global reservations still reconcile on the existing attempt path. Unknown measured usage or usage above the explored quote stops subsequent random exploration. This is a conservative internal API-equivalent reservation ceiling. Provider billing and subscription consumption are separate and may be unknown.

Before model dispatch the existing Rules path revalidates the reservation, selected profile, applicability, receipts, configuration, runtime and spend. The live path also checks all nonzero-mass profiles and the unchanged approval. A sampled alternative whose scope, receipt, admission or review has changed does not launch. A still-authorized baseline can run after review expiry with an unknown propensity. A failed alternative claim follows the existing Rules prelaunch failure and retry policy. There is no same-attempt fallback, transfer of a reservation, or redraw. Codex retries preserve the existing requested-profile retry contract and do not randomize again. An attempt link, then a one-time authorization journal for that same attempt, must persist before an exploratory launch. A failed claim transaction can use ordinary Rules. A failure to link or authorize the recorded claim prevents that attempt from launching.

| Boundary | Durable facts |
| --- | --- |
| Before claim | Frozen authorized rank, task approval and eligible distribution |
| Claim committed | Exact draw, selected profile, original baseline, count and quote, decision ID |
| Attempt attached | Native attempt ID and requested profile, unique decision link |
| Prelaunch check | Authorization state bound to claim digest and attempt ID |
| Attempt finishes | Process-start status, actual-action propensity or reason, resources and invocation outcome |
| Interrupted or restarted | Last durable record remains inspectable. A fresh run creates a fresh run identity and never adopts an earlier claim. An unlinked claim is a reservation, and a linked unfinished attempt can have unknown launch status. |

## Propensity and evidence

Epsilon, effective epsilon, full proposal distribution, proposed profile and proposal propensity remain exact. An exact actual-action propensity is recorded only for an identity mapping through the prelaunch gate and a confirmed process start. The gate certifies every positive-mass action and unchanged budget/reservation state. A changed context, unavailable alternative, ambiguous launch or unqualified baseline leaves the final propensity null with a reason. Propensity is an assignment probability. Conditioning on starts, acceptance, or successes can still bias an analysis. Cancelled and failed assignments remain inspectable with their actual outcome status. The default seed is generated using system randomness and committed before execution. An explicit seed is separately marked as an operator override. Do not choose or discard seeds based on observed outcomes in prospective experiments.

```bash
orch --db "$EXECUTION_DB" routing show "$DECISION_ID"
orch --db "$EXECUTION_DB" routing exploration coverage --live --run-id "$RUN_ID" \
  --profile "$LOW" --evidence-db "$EVIDENCE_DB"
```

The original decision, draws, and authorization are validated at inspection. Reopening a Store does not sample again. Coverage distinguishes offers, alternatives sampled, reservations, authorization, process starts, failures and cancellation. It shows compatible profile counts and missing-resource coverage. A trusted optional evidence Store links genuine actual invocation and independent artifact acceptance through archive source, execution UID, task stratum and attempt. The independent acceptance count measures resolved labels, including failures. Independent delivery passes require passing functional tests and confirmed integrity. Use the provenance-screened production evidence Store, excluding quarantine, for later authorized analysis. The same actual profile receives tokens, latency, resource usage and outcomes in the native and sealed evidence paths. Requested and locally confirmed identity are distinct from provider-served identity.

The live policy and stable limits are part of the execution protocol. Seed, approval and execution/task identities remain private run data. Shadow-only settings remain excluded. Repeated runs with the same actual assignment mechanism can accumulate; ordinary Rules and different live limits retain separate protocols. Archive routing records from live runs can include a version-1 assignment link, policy digest and supported actual propensity. Earlier sealed records retain their exact contents. The new reader accepts the earlier record shape, SQLite Schemas v4/v5 and format 6 stay in use, and format 6 continues to export actual attempts. Use the updated evidence reader for new live seals. Live observations are descriptive observational evidence even with a known random assignment. They do not enter matched controlled readiness gates on that basis.

## Emergency disable and prospective acceptance

Omit `--exploration-live` from future runs to return to ordinary Rules. The initial implementation has no dynamic kill switch. To stop an in-flight run use the existing run cancellation mechanism. Pending tasks stop, durable prelaunch claims retain their allowance consumption, and existing cancellation semantics govern an already running invocation. Inspect the saved attempt before interpreting an interrupted launch. Package rollback is to reinstall the previous reviewed wheel while keeping Stores and archives; consult the newer reader for live audit extensions written since rollback.

Before any future live test, verify the installed revision and qualify the exact Codex executable, managed configuration, subscription/account context and applicable receipts. The existing Deployment C blockers include Codex CLI 0.174.0 and scope revalidation. Use a disposable, reversible project, one independently reviewed Worker task, two approved unpinned profiles, one explicitly approved Planner/Reviewer profile also in the Worker lineup, max one attempt, epsilon 0.05, max one exploratory claim and a covered full-attempt quote. Freeze the selection and seed mechanism before outcomes are observed. Have a separate checker validate the delivered artifact and attach independent acceptance after checking launch, identity and attribution. Preflight probes are not model launches. With applicable receipts, a completed run has three model-bearing launches (Planner, Worker, Reviewer) and a maximum of three under this plan. A separately approved verification phase for two distinct profiles can require up to two additional model-bearing launches; budget it separately and stop on any failure. A hand-picked demonstration seed exercises an alternative path and supplies no randomized experimental result. An individual successful run does not establish a performance improvement.

Later Phase 9D work can consume compatible task strata, eligibility, actual assignments, coverage and uncertainty from the trusted report and sealed evidence. It will need sufficient overlap, frozen prospective policies, explicit treatment of missing outcomes, freshness and run/task dependence. Phase 8E readiness, independent review and prospective evaluation gates stay in effect.
