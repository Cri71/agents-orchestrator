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

Orch commits the approved plan digest, expiry, and task-review digests together before any Worker claim can use the approval. Claims and launch authorizations verify this committed binding. If Orch cannot establish that the approval write committed, it uses ordinary Rules for that run. Committed claims can be inspected before run cleanup. A crash after authorization can still leave the process start and outcome unknown.

For a known deterministic plan, omit the interactive option and use `orch routing exploration plan-review PLAN.json --cwd PROJECT --goal 'EXACT GOAL'` to calculate digests from an independently reviewed Planner JSON object using the same task limit. Put its plan digest and independently assessed task map in the selection. Both workflows bind the exact goal, canonical project directory, starting Git revision, accepted task prompts, dependencies, ownership declarations, normalized Planner facts and a source workspace fingerprint. A static manifest can be explicitly reused until expiry for the same reviewed goal, workspace and plan. Interactive approval applies to its run.

The fingerprint covers Git-tracked and non-ignored untracked files, or a bounded walk of a non-Git project. It covers bytes, permissions and link targets without following links. Unsupported project layouts, edits outside the approved scope, or a changed fingerprint suppress new exploration. An approved successful Worker that ran alone can advance the expected workspace by edits to its exact declared files. This lets a dependent task use that work. Changes from overlapping workers do not receive automatic approval. Keep selection, execution, evidence and temporary tooling files outside the reviewed project. Initial limits are 4,096 source paths and 32 MiB. The fingerprint cannot certify ignored paths, external side effects or edits by another process inside a running Worker's declared scope. Keep the disposable project free of other writers. Blank, missing or high-risk task declarations fail closed.

Daily use has four steps. Prepare an expiring selection with an unpinned pool and explicit limits. Pass that selection on the run command. Review and approve specific tasks at the accepted-DAG prompt. Inspect the saved decision, coverage and published observation. One independent approval boundary is required after planning in the interactive workflow. Keep the approved subset small enough for a terminal line, or use the static manifest workflow. Omit the flag on subsequent runs to disable exploration.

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

After Codex prepares its command and before the spawn call, the live gate revalidates the reservation, selected profile, applicability, receipts, configuration, runtime and spend. It checks every nonzero-mass profile, its original first-fit slot, the shared budget state, and the unchanged approval. A sampled alternative whose scope, receipt, admission or review has changed does not launch. A still-authorized baseline can run after review expiry with an unknown propensity. A post-claim rejection uses the existing prelaunch failure and retry policy and can therefore fail delivery even when the baseline would have worked. There is no same-attempt fallback, reservation transfer, or redraw. Codex retries preserve the existing requested-profile retry contract. An attempt link and one-time authorization must persist before an exploratory launch. A rolled-back claim write can use ordinary Rules, with its fallback separately counted. A failed attempt link or authorization prevents that attempt from launching.

| Boundary | Durable facts |
| --- | --- |
| Before claim | Frozen authorized rank, task approval and eligible distribution |
| Claim committed | Exact draw, selected profile, original baseline, count and quote, decision ID |
| Attempt attached | Native attempt ID and requested profile, unique decision link |
| Prelaunch check | Authorization state bound to claim digest and attempt ID |
| Attempt finishes | Process-start status, actual-action propensity or reason, resources and invocation outcome |
| Interrupted or restarted | Last durable record remains inspectable. A fresh run creates a fresh run identity and never adopts an earlier claim. An unlinked claim is a reservation, and a linked unfinished attempt can have unknown launch status. |

## Propensity and evidence

Epsilon, effective epsilon, full proposal distribution, proposed profile and proposal propensity remain exact. For unchanged context, let the proposal distribution be `q`. The gate certifies an identity mapping over the full support, so the mass of action `a` equals `q(a)`. A claim with nonstandard Store triggers cannot certify this mapping. An exact actual-action propensity also requires a confirmed start. Changed context, unavailable alternatives, ambiguous launch or an unqualified baseline leave the result null with a reason. This is the authorized assignment probability. It does not measure launch reliability, and conditioning the dataset on starts, acceptance or successes can bias analysis. Keep canceled and failed assignments in the audit trail. The default seed comes from system randomness and is committed before execution. Operator overrides are explicitly marked.

```bash
orch --db "$EXECUTION_DB" routing show "$DECISION_ID"
orch --db "$EXECUTION_DB" routing exploration coverage --live --run-id "$RUN_ID" \
  --profile "$LOW" --evidence-db "$EVIDENCE_DB"
```

The original decision, draws, and authorization are validated at inspection. Reopening a Store does not sample again. Coverage distinguishes offers, alternatives sampled, reservations, authorization, process starts, failures and cancellation. It shows compatible profile counts and missing-resource coverage. A trusted optional evidence Store links genuine actual invocation and independent artifact acceptance through archive source, execution UID, task stratum and attempt. The independent acceptance count measures resolved labels, including failures. Independent delivery passes require passing functional tests and confirmed integrity. Use the provenance-screened production evidence Store, excluding quarantine, for later authorized analysis. The same actual profile receives tokens, latency, resource usage and outcomes in the native and sealed evidence paths. Requested and locally confirmed identity are distinct from provider-served identity.

The live policy and stable limits are part of the execution protocol. Seed, approval and execution/task identities remain private run data. Shadow-only settings remain excluded. Repeated runs with the same actual assignment mechanism can accumulate; ordinary Rules and different live limits retain separate protocols. Archive routing records from live runs can include a version-1 assignment link, policy digest and supported actual propensity. Earlier sealed records retain their exact contents. The new reader accepts the earlier record shape, SQLite Schemas v4/v5 and format 6 stay in use, and format 6 continues to export actual attempts. Use the updated evidence reader for new live seals. Live observations are descriptive observational evidence even with a known random assignment. They do not enter matched controlled readiness gates on that basis.

## Emergency disable and prospective acceptance

Omit `--exploration-live` from future runs to return to ordinary Rules while retaining the current evidence reader. To stop an in-flight run use the existing run cancellation mechanism. Pending tasks stop, prelaunch claims retain their allowance consumption, and existing cancellation semantics govern an already running invocation. Inspect the saved attempt before interpreting an interrupted launch.

Phase 8B, 9A and 9B evidence readers reject records with the live routing extension during strict projection validation. Their native Store schema and format 6 compatibility do not make a mixed archive or evidence database readable. If the execution package must be downgraded, stop live runs and preserve consistent backups of the current execution Store, archive and evidence Store. Keep the reviewed newer wheel and use its reader to inspect, ingest and reconcile post-deployment evidence. Point older evidence tools at an isolated predeployment snapshot. Keep new evidence sealed in the newer archive and Store until the compatible reader is restored. Do not strip the extension or restore an old production backup over newer evidence.

For separately approved joint Phase 9B/9C acceptance, verify the installed revision and qualify the exact Codex executable, managed configuration, subscription/account context and applicable receipts. Deployment C blockers include Codex CLI 0.174.0 and scope revalidation. Use a disposable reversible project, one Worker task per run, two approved unpinned profiles, an explicitly approved Planner/Reviewer profile from that pool, one authorized attempt, epsilon 0.05, at most one exploratory claim and its full-attempt quote. The global ceiling must cover Planner, Worker and mandatory review plus existing reservations. Freeze the seed mechanism before outcomes are observed.

1. Run ordinary Rules and confirm request identity, approval and accounting.
2. Run controlled live selection and inspect the committed distribution, chosen action, start, actual propensity, publication and ingestion. An independent checker evaluates the delivered artifact. If the baseline is drawn, record that result and leave the actual-alternative acceptance criterion pending. Additional runs require a separately approved budget.
3. Run with deliberately withheld task-risk approval to demonstrate suppression while the qualified baseline still executes. Use offline evidence for adverse dispatch rejection.
4. Run ordinary Rules again with the live flag omitted. Confirm the reviewed package still reads the mixed archive and that Shadow remains advisory.

Four completed runs use 12 model-bearing launches, with a maximum of 12 under the one-attempt plan. Qualification can require up to two separately approved profile verification launches, for an overall maximum of 14. Preflight and independent offline checks add zero model calls. Stop on receipt, configuration, authentication, budget, evidence-attribution or unexpected propensity failures. A deliberately constructed assignment demonstration is distinct from a prospective randomised experiment and does not establish a performance improvement.

Later Phase 9D work can consume compatible task strata, eligibility, actual assignments, coverage and uncertainty from the trusted report and sealed evidence. It will need sufficient overlap, frozen prospective policies, explicit treatment of missing outcomes, freshness and run/task dependence. Phase 8E readiness, independent review and prospective evaluation gates stay in effect.
