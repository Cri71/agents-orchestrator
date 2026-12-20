# Approve and run a bounded benchmark campaign

This command consumes the sealed output of
[offline campaign planning](benchmark-campaign.md). It uses the existing
hardened Codex child runner. The installed release, RECORD, Registry,
observer and Codex runtime must match the reviewed package. The current
adapter enforces its existing fixed Planner and Reviewer profiles and
eligible Worker efforts. Other candidate models can be represented in a
plan. They need a qualified runtime adapter before this runner accepts them.

## Prepare and review

Create a private, durable directory outside all task workspaces and reuse
it for every campaign in the same execution environment. It holds a
single-writer lock and permanent claims keyed by campaign assignment ID.
Keep it on a filesystem supporting POSIX locks, atomic links and directory
sync. A copy or a different root has a different claim ledger.

The private preparation request uses this format. Times are integer Unix
timestamps. Examples below use placeholders and require real reviewed inputs.

```json
{
  "plan": "/absolute/private/campaign.json",
  "assets": "/absolute/private/runtime-assets",
  "families": "/absolute/private/families.json",
  "policies": "/absolute/private/provider-policy.json",
  "catalog": null,
  "not_before": 1797680000,
  "expires_at": 1797685400,
  "account_binding": "<approved subscription account binding SHA-256>"
}
```

Use the same assets and family-directory inputs as
`python -m orch.batch_runner prepare`. The assets directory contains the
Registry, observer, validator bundle and rollback rehearsal files. The
family map names each private seed and request template. Supply a private
catalog path when the plan uses an additional published suite. The
`policies` value can also be an object keyed by assignment ID to bind a
separately reviewed provider policy to each child. One provider policy can
be shared only as long as its existing verification validity margin holds.

Prepare during an active reviewed window. The compiler input must use the
native token envelope and provide a known admission estimate for every
planned launch. The package checks that each estimate matches the runtime's
Registry quote, including the price schedule through the last approved UTC
date. It rejects unresolved qualification metadata and any holdout scope.
Preparation is call-free. It creates inert one-assignment child manifests
and separate preflight and execution cases. A bare child authority cannot
run a campaign-bound manifest through the standalone child CLI.

```sh
install -d -m 700 ./campaign-state
python -m orch.campaign_runner prepare ./campaign-state ./preparation.json
approval=./campaign-state/<campaign-digest>/approval.json
python -m orch.campaign_runner inspect "$approval"
```

Review the exact campaign approval digest, profile identities and matched
replicates, suite, provider domains, policy digests, child authority
digests, caps and expiry. Review each child authority and its referenced
case request and policy files under the assignment directory. Supply the
reviewed approval digest to the runner. The prepared package confers no
authority by itself. Scoped model checks run under the approved launch
budget before the first role launch, using the existing receipt and
validation gates.

## Execute and recover

Use the same native terminal, host HOME and explicit CODEX_HOME required
by the child runner. An operator stop can be placed at `STOP` in the
campaign directory or in the shared state root to stop all campaigns
using that root. The runner checks it between assignments and through the
existing admission boundary. Keyboard interrupts use the child runner's
existing handling. No policy or approval is renewed automatically.

```sh
python -m orch.campaign_runner run "$approval" --approve-campaign <reviewed-approval-digest>
python -m orch.campaign_runner status "$approval"
python -m orch.campaign_runner resume "$approval" --approve-campaign <same-reviewed-approval-digest>
python -m orch.campaign_runner export "$approval" ./compact-evidence.json
```

Before starting a child, the runner durably claims the assignment and
reserves its entire worst-case allowance. The original child runner
persists each launch admission before native dispatch. Campaign
accounting counts the full child allocation against the global
start, verification and admission caps, while preserving every remaining
Reviewer allocation. An unresolved reservation never becomes a confirmed
start or releases budget.

A completed functional failure retains its acceptance record and the
runner proceeds to the next eligible assignment. Other child failures
stop the campaign. Resume uses the same still-valid approval. It verifies
sealed outcomes, native evidence, launch journals, order and budget before
skipping completed work. A verified completion can repair a missing
terminal ledger record. If an assignment was durably claimed and lacks a
verified completion, the runner blocks further work for explicit review.
It does not provide an override to retry a consumed assignment.

Use `inspect`, `status` or `export` to read an existing campaign and its
evidence. Use `resume` with the existing digest when its pending work is
still eligible. For an independent run, select a new `repetition_start`
and prepare a fresh package under the same shared campaign root.
Changing the seed alone preserves the consumed assignment IDs.
Set `replicate_of` on the new planning request to link a replacement to
the exact parent campaign and approval. The runner binds this lineage in
the new approval and includes it in reports and compact exports.
The shared lock and claim ledger continue to reject previously claimed
assignments. Leave the earlier campaign, claims and diagnostics intact.

The runner reports progress and a heartbeat during dispatch. On exit it
invokes closeout and writes `report.json` beside the approval when the
package can be reconciled. The report includes confirmed versus unknown
starts, the conservative remaining budget, verdicts and available
telemetry. Use `status` for a ledger-only view during active execution or
verified reconciliation while stopped. Compact export contains the
report and verified portable observations and labels from completed
assignments. Raw partial evidence remains in the original case.
The export excludes runtime homes, provider policies, oracle files and
deployment bundles. It performs no central ingestion.

The campaign may stop when the verification window is too short to
start an assignment. The command does not provision a new policy, renew
an authority, skip an uncertain claim or run with an unqualified provider.


New case workspaces use the private disk-backed Orch cache. Keep its configured
path stable across preparation and resume. An alias plan also requires
`"allow_scoped_alias": true` in the preparation request. The resulting review
statement is time-bounded and binds the Registry, account, runtime and
reviewed provider policies. See [operational readiness](operational-readiness.md)
for cache preflight, alias cohorts and the first campaign handoff.
