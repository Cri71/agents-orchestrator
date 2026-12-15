# Phase 10E.2 routine Rules procedure

**Proposal for operator review. No execution approval or closure is implied.** The
Phase 10 roadmap requires repeated ordinary windows, evidence completeness,
cost and freshness tracking, recovery readiness and a signed procedure. The
two windows, task limits, profile and caps below are proposed operating choices.
The accepted diagnostic and interval repair remain separate qualifications.
Two completed ordinary windows satisfy the roadmap's repetition requirement.
Closure also requires the operating, recovery and evidence gates below.

The installed `orch.routine` module is the one-shot operator interface. It
uses the same routing CLI, Supervisor, hardened runtime, approval and evidence
paths as normal Rules dispatch. Qualification uses disposable fake agents.
No credentialed window is authorised by this procedure.

## Prospective windows

| Window | Eligible work and independent acceptance | Maximum launches | Maximum Registry admission |
| --- | --- | --- | --- |
| A | Next eligible real maintenance defect. Freeze the reported reproduction and existing regression suite. Require the defect to disappear and unrelated behaviour to remain intact. | 1 verification + 1 Planner + 1 Worker + 1 Reviewer | USD 0.260 |
| B | On a later operating occasion after A review, take the next eligible independent maintenance request. Prefer a different module or small behaviour change. Freeze examples, negative cases and regression checks before admission. | Same four role limits | USD 0.260 |

Use one existing regular source file at the root of a disposable checkout, at
most 1 MiB, with a valid importable Python module name such as `candidate.py`.
Require one frozen regular root `test_*.py` file that imports that module in
the pytest process. The validation runner loads a sealed snapshot and denies
mutable project reads. Exclude subprocess-based tests, package imports,
additional fixtures and checks requiring other checkout files. Exclude secrets,
production data, deployments, dependencies, live services, access controls,
launcher or evaluator changes and tasks requiring integration across owners.
If no eligible request arrives, leave the window pending. Record selection,
deferrals and reasons before seeing results. Never substitute a benchmark or
replace an unfavourable observation.

Both windows use only `codex:gpt-6-luna:high` with the qualified subscription
account and a 100,000 input / 20,000 output planning envelope per invocation.
The reviewed Registry content digest
`5f50e6cc54e9177b78fea909197d99d24510842116702479dd842cea03f4bbf3`
quotes USD 0.065 per launch. Per window reserve USD 0.065 for verification
and cap Supervisor admission at USD 0.195 **including** the protected USD 0.065
Reviewer reserve. Combined ceiling is eight launches and USD 0.520. Stop
on a changed quote or insufficient headroom. Suppressed launches consume no
model usage. Account for any retained reservations separately. These are
API-equivalent planning amounts. Measure actual usage separately and leave
subscription billing unknown unless directly evidenced.

## Before the first window

The release owner verifies 10A–10D prerequisite sign-offs, reproducible
archive wheels, installed RECORD, runtime identities, compatible readers and
package-only rollback rehearsal. Link the prior storage incident, recovery
parity and rollback records. Recheck if the relevant installation, storage
health or reader changes. Keep execution schema 4, evidence schema 5 and
Format 6. Require review of the Linux observer source and compiled digest,
the single-task approval wrapper and the independent stop/disable procedure.
Rehearse the actual installed CLI and Supervisor against disposable Stores,
including invalid first plan, insufficient budget, unverified termination and
read-only denial. Obtain procedure sign-off and separate bounded launch
authority. The old fixture-specific wrappers cannot be used unchanged.

## Installed entry point

After SOP sign-off, prepare a private fresh absolute `$CASE` outside temporary
roots and the checkout, with a dedicated empty `$CASE/home`, both mode 0700.
Keep the approved subscription login in a separate private `$LOGIN` directory.
Use the audited installed interpreter `$PYTHON`, pinned executable `$CODEX` and
a clean operator shell. The existing Rules CLI also requires an installed
trusted Claude executable `$CLAUDE` at preparation. Do not authorise it for
any task or fallback. Use a separate, clean, private Git clone under `/tmp`
with trusted Git metadata. Quiesce other writers and use one case per request.

The host inventories the full checkout, including Git metadata, ignored
files, symlink targets as link text, and all modes. Every path tracked at
the approved base must be present with its Git entry type. The default
aggregate regular-file budget is 256 MiB. The approved request can select a
positive integer byte limit up to 1 GiB. The installed isolation policy caps each
regular file at 128 MiB and the inventory at 4,096 entries, including
directories and the root. Large files are hashed in chunks of up to
1 MiB. The sealed scope records the effective aggregate limit and uses
it for each workspace integrity check. The separate 1 MiB limit on the
only authorised source artifact still applies.

Freeze these operator files inside the case before approving `request.json`.

* Include the reviewed `registry.json`, private `policy.json`, `bundle.zip` and
  executable `observer`. Follow the separate DNS and policy approval below.
* Include `rollback.whl` and the signed-off rehearsal result
  `rollback-report.json` containing exactly
  `{"revision":"<installed revision>","rollback":"<previous revision>","status":"passed"}`.
  The previous archive wheel must contain its source revision stamp.
* Include a standalone offline Python `runner.py`, nonempty `inputs` and exact
  nonempty `expected` stdout. The runner executes under isolated system Python
  with the approved delivery in its read-only working directory and inputs on
  stdin. Require exit 0 within 30 seconds and at most 1 MiB of stdout.
  Keep expected results outside isolation. Review oracle independence manually.

The JSON request is a single object with these required fields.

| Fields | Operator-approved values |
| --- | --- |
| `class`, `goal`, `workspace`, `base` | `defect` or `maintenance`, request text, absolute checkout path and full Git HEAD |
| `source`, `baseline_sha256`, `baseline_failure` | Root module filename, initial byte digest and Boolean requiring an observed pre-edit exit 1 |
| `test`, `test_sha256` | Frozen public test filename and byte digest |
| `checkout_max_bytes` | Optional aggregate checkout limit in bytes. Omit for 268435456 (256 MiB). The maximum is 1073741824 (1 GiB). The exact request digest covers overrides. |
| `runtime_contract` | Explicit `codex-0.177.4-linux-musl-v1` for a 0.177.4 case. Omission selects the existing `codex-0.174.0-linux-musl-v1` contract. |
| `revision`, `record_sha256` | Installed archive revision and deployed orch dist-info RECORD digest from trusted release verification |
| `policy_sha256`, `bundle_sha256`, `observer_sha256` | Canonical provider policy digest and approved bundle and observer byte digests |
| `resources` | Object mapping `rollback.whl`, `rollback-report.json`, `runner.py`, `inputs` and `expected` to their byte digests |

Unknown request fields are refused. Use lowercase hex SHA-256 throughout.
Keep an independently reviewed digest of the exact request bytes in
`$APPROVED`. For call-free checks only, omit the
final flag. A preflight-only case is consumed and cannot be resumed. The
authorised invocation repeats the call-free checks before verification.

```sh
umask 077
env -i HOME="$CASE/home" CODEX_HOME="$LOGIN" ORCH_CODEX_BIN="$CODEX" \
  ORCH_CLAUDE_BIN="$CLAUDE" PATH=/usr/bin:/bin LANG=C.UTF-8 "$PYTHON" -IB -m orch.routine \
  "$CASE/request.json" --approve-request "$APPROVED" --confirm-model-call
```

In a separate operator terminal, inspect `run/plan.json` and later
`run/review.json` with the referenced evidence. Verify the displayed digest
independently. Within ten minutes of each prompt write only the approved
hex digest into the corresponding fresh `$CASE/run/approve-plan.sha256`
or `$CASE/run/approve-review.sha256`. Never pre-create these files.
Create `$CASE/run/STOP` to refuse further admissions. Interrupt the operator
process for immediate cancellation of work in progress. Retain the entire
case including `stop.json` and stopped usage when available.

The live per-case Planner proposal and final evidence approval instructions in this document apply to ordinary maintenance and interactive comparisons. Only the separately approved, explicitly versioned bounded unattended benchmark procedure in fixed-rules-comparison.md may use prospective deterministic decisions for both gates. This exception cannot confer authority on ordinary tasks or previously frozen batches.

Only the following native tool sequence is eligible. The Worker inspects with
`/usr/bin/git show HEAD:<source>`, runs the validator if a failing baseline is
required, uses a single file update, then runs the validator. The Reviewer
inspects with `/usr/bin/git diff --no-ext-diff --no-textconv HEAD -- <source>`
and runs the validator. Use exactly `/orch-public-validation/bin/orch-validate`
for each validation. Keep inspections serial with nonempty output. Any extra
tool, overlapping action or missing trusted validation evidence stops progression.

## Each window

1. **Operator freezes scope.** Record the request, base revision, clean complete
   workspace inventory, permitted file, public commands and tests, bundle,
   expected results, evaluator and acceptance hashes. Keep the private oracle,
   credentials, observer, policy, receipts and Stores outside candidate mounts.
   Use fresh dedicated execution and observational evidence Stores and archive.
   Check production fingerprints, seal inventory, storage headroom and recent
   errors. No production writer or training ingestion is part of the window.
2. **Operator checks eligibility without a model.** Confirm the installed
   revision, reviewed Registry, no-refresh account binding, and the reviewed binary and companion digests
   for the selected [runtime contract](codex-runtime-qualification.md).
   Set `ORCH_CODEX_BIN` to the explicit binary path and match the case and
   policy contract. For 0.177.4, obtain the fresh scoped receipt in step 3.
   Run isolation and [public validation checks](public-validation.md) for
   both roles. Follow the [provider procedure](hardened-subscription.md)
   after authorisation. Corroborate fresh Windows and WSL DNS answers, verify
   numeric peer, TLS chain and hostname, and obtain separate approval of the
   canonical 90-minute task policy digest. Check capabilities, current quote,
   reserve and the full post-parse dispatch preparation with launches blocked.
   A pending receipt must be the only expected outstanding dispatch gate.
3. **Verify and admit.** Require at least 67 minutes of policy life before
   one High shared-edit hardened verification. Check its signed receipt
   against the exact workspace, account, package, runtime, Registry, policy and
   validation selection. Require at least 65 minutes of effective policy and
   receipt life before dispatch. Recheck scope and applicability before each
   launch. No automatic renewal, substitutions, fallback or retries.
4. **Supervise.** Use the reviewed operator wrapper around ordinary hardened
   subscription Rules, fanout/shared, mandatory read-only Reviewer, explicit
   validation opt-in, one allowed profile for all roles, one slot, one task,
   one attempt, exploration zero and adaptive routing off. Apply the narrower
   caps above over historical examples. Require a separate digest approval
   of the first valid dependency-free Planner proposal with exact ownership.
   Block a second Planner launch explicitly. The CLI Worker attempt limit
   alone does not enforce this. Record all process starts including failures.
5. **Check delivery before review.** Require Worker inspection and approved
   validation against the delivery. If the frozen reproduction requires a
   failing baseline, require that observed exit before the edit as well.
   Correlate each exact native start/completion with the trusted observer
   and persisted attempt, including artifact, root, role, runtime, status
   and termination. Require ordinary exit 0 on delivery. Reject scope drift,
   unknown causes or mismatches before Reviewer dispatch. The run-level
   Reviewer must independently inspect the diff and repeat validation at
   ordinary exit 0 on the identical artifact under enforced read-only mounts.
   Confirm no changes during review, including ignored and generated files.
6. **Independent evaluator and operator close the record.** Check the actual
   delivered bytes against the frozen oracle in fresh offline isolation.
   Require all mandatory checks, unchanged public fixtures and a complete
   clean inventory outside the permitted diff. Preserve the attempt Store,
   observer log, command records, delivery, approval and evaluator digests,
   sealed observation and separate independent label. Verify archive and
   Store readback and production parity. Keep a separately hashed, protected
   manifest for raw evidence outside the sealed projection. Never infer
   acceptance from a Reviewer summary or pytest text alone.

## Stops and measurement review

Stop dispatch immediately on an invalid plan, unexpected scope, isolation
failure, budget or validity breach, unknown required outcome, integrity drift
or inconsistent evidence. Preserve partial records and report to the operator.
Disable further admissions independently of the model. Quiesce writers for
storage or evidence incidents, retain coherent WAL sets and compare seals on
copies. Rehearse or use only an approved compatible package rollback under
separate authority. Never restore a database or rewrite a prior label as a
routine recovery step. Resumption needs a reviewed decision.

After a local post-execution stop, retain the case and hash its raw files
before reading Stores on coherent copies. Reconcile recorded model starts,
termination and usage independently of functional evaluation. A known model
outcome is reportable even when the routine cannot finish its evidence checks.
If the artifact and its trusted validation evidence still match the frozen
request, the operator can run the original oracle against the exact delivery
under read-only offline isolation. Keep the proof and any linked acceptance
label in a separate copy of the observation's archive with its original
source identity. Leave the stopped case, production Stores and calibration
untouched. This supplemental result does not complete the stopped window.

Record each selected request including a pre-dispatch stop. Separate admission
or configuration refusal, launch failure, timeout, cancellation, signal,
ordinary nonzero exit, functional failure, Reviewer rejection, integrity
violation and unresolved evidence. Use unknown for missing facts and mark
unlaunched roles explicitly. Preserve uncertainty and failed or interrupted
outcomes without scoring unstarted agents.

Report selected, admitted, launched, completed, independently accepted and
fully evidenced counts with denominators per window and combined. Retain role,
requested and locally confirmed effort/model, directly observed provider
identity if available, queue and wall times, input/cached/output tokens,
admission, measured API-equivalent usage and provenance, retries, fallback,
termination, Reviewer decision, functional and integrity results, receipt
life, incidents and operator disposition. Reconcile against routing usage
and lifecycle reports. Keep ordinary data separate from synthetic, diagnostic
and controlled evidence. No ranking, speedup or superiority claim follows.

A window ends after its single request or an earlier stop. Completion for
routine evidence requires one actual ordinary dispatch with a known outcome,
all applicable records reconciled, readback and parity verified, and operator
review. A fully documented functional failure counts as an observation and
remains a failure. Missing evidence, interrupted evaluation or pre-dispatch
refusal leaves the window incomplete. Record it in the denominator, pause and
seek a decision before further work. No replacement launches are included.
Review both windows and outstanding incidents before considering closure.
