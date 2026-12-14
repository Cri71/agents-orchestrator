# Codex runtime qualification

Orch distinguishes the executable, advertised CLI arguments, reviewed runtime contract, effective local configuration, account binding, Registry eligibility and scoped request receipt. Rules still requires the existing signed, unexpired receipt for the particular requested profile and invocation. A successful local probe grants no dispatch authority.

`orch routing capabilities --backend codex --json -C PROJECT` makes bounded local version and help probes. The reviewed 0.174.0 runtime also receives a credential-free app-server `config/read` request in a disposable home and working directory. It must return the expected workspace permissions, authentication selection, safety settings and reviewed session-flag origins. Missing origins, unexpected layers or shell-environment overrides fail the local gate. `--auth subscription` additionally checks the saved file-backed account through `account/read` with refresh disabled and a read-only login mount. It can depend on the account's current state. The capability command does not start a model session or issue receipts. Check the JSON status fields even when the diagnostic itself returns successfully.

## Runtime matrix

| Codex | Local and advertised checks | Managed context and genuine status |
| --- | --- | --- |
| 0.172.0 | Historical audited v1. Supports the existing shared-edit and disposable read-only contracts. Historical Linux executable SHA-256 `ad83b94c093f0cdd8176a6bc8005a461bdf23a759863e157d40f562b8a9d664d`. The binary was unavailable for the current local audit. | Previously qualified in ordinary WSL. Historical receipts do not establish present applicability. Legacy fixtures cover both scopes. |
| 0.173.0 | Local Linux x86-64 musl binary SHA-256 `fd23df981d9e8453e0ce40dd40017ea0d171bc46d78e47dde3ce793ee31d9d63` advertises the relevant flags and responds to a sterile configuration probe. There is no reviewed execution contract. | Unsupported for Rules. No current account or genuine request result. |
| 0.174.0 | PATH in the audited installation. `codex-0.174.0-linux-musl-v1` requires SHA-256 `3ad531ae35b6619a9a6545d8d337aefb6efe9a63c7595da813a2c1e837944c1f`, the required CLI flags, local configuration agreement and subscription shared-edit scope. Fake-agent tests cover qualification and receipt-gated Rules dispatch. | Ordinary WSL passed the effective-configuration probe and confirmed a valid subscription account binding without refresh. The managed context rejected `/tmp/.git` and `/tmp/.codex` before account inspection. Genuine model execution still requires one scoped verification. |

The 0.172.0 and 0.174.0 tagged exec event definitions have the same event categories and required usage fields. The saved 0.174.0 app-server schema still advertises the fields used for subscription binding. The ordinary WSL account response passed the binding parser. The published Linux x86-64 musl archive SHA-256 is `f724403204e9c42ce4d4f7d4a3de15b1d7aadb267cd0dd86e1f8d6e6da54aca1`. Its extracted executable matches the pinned digest. [Codex 0.174.0 release](https://github.com/openai/codex/releases/tag/rust-v0.174.0) The audited 0.174.0 local configuration enables shared MCP REPL working-directory behaviour by default. Orch pins it off for this contract and checks the effective setting. Unknown outer events or invalid event ordering prevent successful shared verification. The 0.174.0 contract also rejects unreviewed item types inside recognised envelopes. Extra ordinary metadata on recognised envelopes can be ignored when it does not participate in identity, completion or usage validation. The first rejection is reported as a fixed category, event position and parser stage. The report also carries the existing proof, final reply and usage checks without event payloads or provider error text. [0.172.0 exec event definitions](https://raw.githubusercontent.com/openai/codex/rust-v0.172.0/codex-rs/exec/src/exec_events.rs) · [0.174.0 exec event definitions](https://raw.githubusercontent.com/openai/codex/rust-v0.174.0/codex-rs/exec/src/exec_events.rs)

The existing shared-edit verifier still requires a fresh disposable workspace, independently checked exact proof bytes with a regular single-link file, the last completed root assistant reply, local rollout configuration confirmation and usable completion evidence. Earlier progress messages may precede the exact final reply. A completed tool event with no valid proof file is insufficient. Historical isolated-launcher failures included missing proof or reply mismatch and invalid streams. Their retained diagnostics did not isolate a single cause.

## Maintaining the contract and Registry

For a new runtime, record the official artifact and resolved binary digest, audit the versioned event and app-server schemas, inspect effective safety-critical configuration and add positive and negative fixtures. Add a separate reviewed contract only for the inspected executable and supported contexts. Update the contract identifier, binary digest, machine, authentication and invocation scopes, shared settings and item allowlist. Reuse existing origin and rollout checks only when the versioned schemas still support their assumptions. Cover executable replacement, incompatible config and streams, then obtain a new genuine scoped receipt under separate approval. A version, contract, executable, account or workspace change invalidates a receipt bound to the old values. Review the exact registry provider, requested model/effort combination, capability evidence and pricing provenance independently. Do not promote an older quote or historical requested model name to current support. Use an explicit reviewed Registry artifact kept outside the project. If the Registry cannot supply an applicable conservative execution quote through ordinary Rules admission, stop before qualification. The verification estimate is still separately required and cannot replace a missing run quote. OpenAI’s public API catalog lists GPT-6 Luna with low and high effort and standard rates of USD 0.10 per million input tokens and USD 0.50 per million output tokens. This supports reviewing `codex:gpt-6-luna:low` and `codex:gpt-6-luna:high` as candidates. The public Codex documentation lists Luna for the CLI. Review the exact Low and High profiles for this account and workspace. Keep the candidate Registry outside the checkout and select it explicitly with `--registry`. Validate its canonical digest with `orch models validate "$REGISTRY" --json` and inspect the per-profile quote and receipt with `orch routing capabilities`. Keep unconfirmed invocation capabilities unknown until the genuine scoped proof succeeds. [Codex model guidance](https://learn.chatgpt.com/docs/models) [OpenAI GPT-6 Luna API catalog](https://developers.openai.com/api/docs/models/gpt-6-luna)

The receipt binds the requested profile, account/workspace, executable and launcher, invocation arguments, permissions, Registry facts, canonical operator workspace and expiry. For newer runtimes it includes the contract identifier. A changed component requires a new applicability check and, when separately approved, a new receipt. The preflight reports the Registry and pricing statuses independently of account and receipt status. Historical Low/High receipts are expired. Those historical requested profile names do not establish current access or provider-served identities.

## Prospective ordinary WSL qualification

Run the next steps only under fresh approval for each model-bearing stage. Use one trusted, disposable Git project at one canonical path throughout. Place Registry, execution Store, evidence Store, archive, selectors and evaluator outside that project. Keep an evaluator-controlled copy of each delivered artifact before resetting the disposable project. Preserve saved authentication and stop if any managed configuration guard rejects the context. The supported ordinary WSL context must have a trusted executable, trusted file-backed login, working Bubblewrap read-only login mount, no disallowed configuration markers, and no custom Codex arguments or tool allowances.

Set `ORCH` to the reviewed installed executable, `PROJECT` to that Git project, `REGISTRY` to the reviewed snapshot, `PRIMARY` and `ALT` to approved exact `codex:MODEL:EFFORT` profiles. Pass explicit paths for `EXEC_DB`, `EVIDENCE_DB`, and `ARCHIVE`. Use fresh paths for the following setup. [Evidence workflow](automatic-evidence-ingestion.md)

```bash
# Create the disposable evidence destinations once.
"$ORCH" models archive --archive "$ARCHIVE" init --mode observational
"$ORCH" --db "$EVIDENCE_DB" runs
"$ORCH" models evidence-db --db "$EVIDENCE_DB" inspect

# A/B. Call-free executable and runtime contract checks.
command -v codex
codex --version
sha256sum "$(readlink -f "$(command -v codex)")"
"$ORCH" routing capabilities -C "$PROJECT" --registry "$REGISTRY" --agent "$PRIMARY" --json

# C/D. Call-free account binding without refresh, Registry quote and current receipt.
env -u CODEX_API_KEY -u OPENAI_API_KEY "$ORCH" routing capabilities -C "$PROJECT" \
  --registry "$REGISTRY" --agent "$PRIMARY" --auth subscription --json
```

Require the expected contract and passed local gate, a valid binding (no private identifiers in the report), approved profile and positive approved quote. A missing current receipt is expected before E. Stop on a mismatched binary, guard failure, uncertain account binding, unapproved profile, or absent quote. A–D use zero model launches.

```bash
# E. One separately approved verification. Do not retry automatically.
env -u CODEX_API_KEY -u OPENAI_API_KEY "$ORCH" routing verify -C "$PROJECT" \
  --registry "$REGISTRY" --agent "$PRIMARY" --auth subscription --scope shared-edit \
  --qualify-runtime codex-0.174.0-linux-musl-v1 --estimate-usd "$PRIMARY_QUOTE" --confirm-model-call

# Repeat the C/D diagnostic to verify applicability before any task.
# F. First ordinary Rules run with live exploration disabled.
env -u CODEX_API_KEY -u OPENAI_API_KEY "$ORCH" --db "$EXEC_DB" run "$GOAL" -C "$PROJECT" \
  --router rules --workspace shared --permissions edit --topology fanout --scheduler shadow \
  --codex-auth subscription --registry "$REGISTRY" --agent "$PRIMARY" --planner "$PRIMARY" \
  --allow-codex-request "$PRIMARY" --max-tasks 1 --max-attempts 1 --max-cost "$RUN_LIMIT" \
  --evidence-archive "$ARCHIVE" --evidence-db "$EVIDENCE_DB" --no-tui
```

E uses one launch if it reaches dispatch. Save the sanitised diagnostics, then stop on a proof, reply, stream, usage, binding or receipt failure. F expects three launches (Planner, Worker and mandatory Reviewer), with a ceiling of four since planning can make a second attempt. Stop on unexpected outcomes or invalid measurement or identity. Quote the second Planner attempt as well as Worker and Reviewer. Reserve one full Reviewer quote inside `RUN_LIMIT`.

```bash
# G. Confirm publication and ingestion, and attach independent acceptance.
"$ORCH" models archive --archive "$ARCHIVE" verify
"$ORCH" models archive --archive "$ARCHIVE" ingestion-status --evidence-db "$EVIDENCE_DB"
"$ORCH" models archive --archive "$ARCHIVE" show "$OBSERVATION"
"$ORCH" models archive --archive "$ARCHIVE" attach "$OBSERVATION" \
  --independent --integrity-confirmed --verdict "$VERDICT" --artifact "$ARTIFACT_DIGEST" \
  --evaluator "$EVALUATOR_DIGEST" --proof "$PROOF_DIGEST" --observed-at "$OBSERVED_AT" \
  --evidence-db "$EVIDENCE_DB"
```

G uses zero launches. The evaluator independently checks the exact archived deliverable and records its verdict. Check sealed identities, locally confirmed request, observation and label linkage. Keep provider-served model and actual subscription cost unknown when unsupported. Stop on missing or duplicate ingestion, mismatched identities or a failed acceptance check.

For H, repeat C/D and E for `ALT` with its separately approved `ALT_QUOTE` only after E–G succeed. This costs one launch at most. Verify both receipts in the same context before I. For I, use the F command with these additional arguments:

```bash
--agent "$ALT" --allow-codex-request "$ALT" --exploration-live "$SELECTION"
```

Use the [controlled exploration selection and review format](controlled-live-exploration.md), one independently reviewed low-risk reversible task, two approved unpinned Worker profiles, epsilon 0.05, a single exploratory assignment and at most one full alternative reservation. Keep the same Planner and Reviewer. Use the same budget formula with the larger Worker quote. Inspect the saved Worker decision with `orch --db "$EXEC_DB" routing show "$DECISION_ID"` and `orch --db "$EXEC_DB" routing exploration coverage --live`. Check the exact proposal, actual selected and started profile, and the actual propensity or the reason it is unavailable. A prospective baseline draw leaves alternative acceptance pending. One approved run, no redraw. A separately disclosed fixed-seed demonstration can exercise the alternative path but cannot establish an unbiased experiment. Reuse G to check attribution only for actual attempts. Subsequent ordinary runs omit the exploration flag.

| Scope | Expected launches | Maximum launches | Planning envelope |
| --- | ---: | ---: | --- |
| Initial qualification through G | 4 | 5 | Up to `5 × PRIMARY_QUOTE` |
| Additional H and I | 4 | 5 | Up to `ALT_QUOTE + 3 × PRIMARY_QUOTE + max(PRIMARY_QUOTE, ALT_QUOTE)` |
| Entire staged plan | 8 | 10 | Sum of the preceding envelopes |

With the reviewed candidate’s Standard tiers and the default 100,000 input and 20,000 output envelope, Orch uses the maximum applicable context and cache-write rates for planning. The candidate quotes USD 0.065 per launch, USD 0.260 per run, a USD 0.065 Reviewer reserve, and USD 0.520 expected or USD 0.650 maximum across the full plan. The operator must approve these quotes for this acceptance run. API-equivalent estimates do not represent actual billing, provider enforcement or subscription quota. No genuine verification, run, or deployment is implied by a passing local probe.

## Phase 10B handoff

Keep the trusted installed Orch and reviewed runtime separate from the candidate checkout. The credential-bearing parent, login mount and its private invocation state must stay outside candidate write scope, as must production evidence, the active Registry and independent evaluation. Preserve the existing scoped receipt and runtime contract when evaluating a future launcher. A different trusted executable or sandbox identity requires explicit review and requalification. Reuse the prior launcher prototypes' private namespace, invocation state, read-only credential mount and the existing native tool restrictions only after independently verifying their boundaries. The event-stage and proof diagnostics can distinguish rejected streams from a missing edit or final reply when a separately approved launcher verification eventually runs.

## Linux 0.177.4 candidate

The hardened subscription route has a separate `codex-0.177.4-linux-musl-v1`
contract. Verify the selected binary and its Code Mode host, native Bubblewrap
helper and exec-server companion against the contract. The exec server stays
outside the hardened mount layout. The account plan is descriptive. No-refresh
account identity and routing scope remain mandatory. Requested model and
effort evidence does not establish the provider-served model or effort.

Set `ORCH_CODEX_BIN` to the explicit qualified binary path. For policy
inspection pass `orch routing provider-policy --runtime-contract
codex-0.177.4-linux-musl-v1` with the existing policy arguments. For the
routine case include `"runtime_contract": "codex-0.177.4-linux-musl-v1"` in
the approved request, binding it to the matching provider policy. Cases without
this field retain the 0.174.0 contract. Each contract uses its own receipt
namespace. Receipts also bind the executable, account, workspace, Registry,
policy and launcher. For 0.177.4 the binding includes the stamped Orch release.

Run the existing credential-free probes from the release archive against the
installed stamped wheel. Supply absolute paths for `$CODEX`, the approved
`$BUNDLE`, its SHA-256 `$BUNDLE_SHA256`, and the compiled `$OBSERVER`. Use
a dedicated empty home, disposable Stores and the ordinary supported Linux
namespace and ptrace context. Run once per version.

```bash
"$PYTHON" -B tests/native_codex_transport_probe.py "$CODEX" "$BUNDLE"
for outcome in 0 1 137 sig9; do
  "$PYTHON" -IB tests/native_validation_event_probe.py "$CODEX" "$BUNDLE" "$BUNDLE_SHA256" "$outcome" "$OBSERVER"
done
for role in worker routine; do
  "$PYTHON" -IB tests/native_validation_event_probe.py "$CODEX" "$BUNDLE" "$BUNDLE_SHA256" 0 "$OBSERVER" "$role"
done
"$PYTHON" -m pytest -q tests/test_codex_hardened.py tests/test_routine.py tests/test_execution_facts.py tests/test_validation_snapshot.py
```

Record the selected contract, executable and companion digests, each command's
exit status, native evidence, installed Supervisor results and compatibility
verdict. Unknown executable versions fail local support checks. Successful
offline checks still require a fresh scope-bound genuine High verification.
After separate release and launch approval, the Window A verification may supply
that receipt and must pass before Planner dispatch. The four-launch and
USD 0.260 ceilings remain in force. To use the existing runtime, choose the
explicit pinned 0.174.0 executable and a matching fresh approved case and policy.
