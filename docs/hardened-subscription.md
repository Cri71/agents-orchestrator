# Hardened subscription execution

See the [proposed routine Rules procedure](routine-rules.md) for ordinary operating windows and their separate approval limits.

The closed parent integrates with the existing Codex Rules invocation. The disposable
Supervisor rehearsal and credential-free native probe establish the local boundary.
Genuine subscription transport, hardened receipt issuance and production dispatch
still require separate acceptance.

## Operator interface

Ordinary execution retains its defaults and receipt scope. On supported WSL, the call-free baseline check is:

```sh
orch routing isolation-check
orch routing capabilities --backend codex --json -C "$PROJECT"
```

For a disposable project with a separate trusted executor, select
`--codex-execution hardened` alongside `--codex-auth subscription --router rules
--workspace shared --topology fanout --agents 1`. Use mandatory Reviewer and an
explicit approved Codex profile. Host-side checks and exploration are excluded.
Hardened execution has no default network policy and never falls back to ordinary
execution. An ordinary receipt has no hardened scope.

### Prepare and approve a provider policy

1. From trusted ordinary WSL, run `orch routing provider-policy` to display the
   current runtime contract, broker SHA-256 and TLS bundle SHA-256. Use those
   fields in a version 1 JSON document. Add integer UTC Unix seconds
   `reviewed_at` and `expires_at`, and a `destinations` array. Each entry
   requires `authority` (a reviewed hostname), `port` (443), `address`
   (one public numeric address per authority), and `provenance` (reviewed
   resolver, time and source information). Select only the required authority
   or authorities. The current runtime accepts `chatgpt.com` and recognises
   `us.chatgpt.com` for accounts with that validated regional origin.
2. Use a private operator-owned directory outside the project and sandbox
   temporary roots, such as `~/.config/orch/provider-policies` with mode 0700.
   Publish an owner-only regular file (mode 0600) using atomic rename from the
   same directory. Symlinks, hard links, unsafe ancestry and project-local
   policies are refused. The host does not mount this file in the parent.
3. Inspect it with `orch routing provider-policy "$POLICY" -C "$PROJECT"`.
   Review the displayed document and SHA-256 before supplying
   `--approve-provider-policy "$APPROVED_DIGEST"` as a separate trusted CLI
   argument. The digest covers all fields in canonical JSON (sorted keys,
   compact separators, ASCII escaped Unicode and no trailing newline).
   Capture the approved digest in a trusted runbook or operator record. The
   digest verifies the selected content. Authorisation comes from the operator
   who reviewed it and supplied that digest on a trusted command line.
   Do not derive the approval from the live file inside a launch command.
   Project configuration and environment variables cannot grant this authority.
4. Check status by running the same inspection with the approved digest. Renew
   unreachable or expired pins by obtaining fresh public DNS observations,
   reviewing their source and lifetime, publishing a new file atomically, and
   approving its new digest. Never reuse the previous approval or receipt.
   No package rebuild or unrelated configuration change is needed. Keep draft
   files and the last reviewed copy for audit; existing tunnels keep their
   normal bounds. The broker checks expiry before dialing and again before
   returning success, so an upstream dial that finishes after expiry is refused.


For an explicitly bounded unattended benchmark under the comparative SOP, a single prospectively approved batch authorization may approve the exact per-case policy and request digests and their genuine launch ceilings. This is a digest-specific approval of reviewed policy bytes. A new provider, pin change, policy renewal, receipt without genuine scoped verification, or broader sandbox privilege requires separate authority. The first hardened qualification and ordinary maintenance approvals remain separately governed.

## Boundary and recording

The trusted host owns the installed Orch, Registry, SQLite databases, archive, receipts and independent evaluator. Launch it from an operator-controlled environment with no candidate imports, shell startup or PATH entries. The candidate must have a private, disposable checkout with operator-controlled Git metadata. Keep credentials, evidence, control files and evaluation outside it. The launcher checks that its trust paths are outside the workspace and rejects unexpected workspace mounts, hardlinks and special files.

The parent runs in Bubblewrap under private mount, PID and network namespaces, with a clean environment and private IPv4 loopback. Its only upstream route is the dedicated broker. It mounts the selected executable, its adjacent bundled sandbox helper, approved OS/tool dependencies, the staged workspace and a dedicated runtime. The expected login file is mounted read-only inside the runtime. No general host root or home is mounted. Git metadata is read-only, as is the entire workspace for Planner and Reviewer. Worker edits are confined to the staged workspace. Python and pytest cache controls redirect incidental artifacts to private temporary storage. External evaluation should compare the complete quiesced manifest, preserve unexpected files and bind the evidence label to the artifact and evaluator.

The Linux Codex 0.174.0 package includes a sibling `codex-code-mode-host`.
Hardened execution verifies the companion against the reviewed release digest,
mounts a sealed copy of those bytes read-only in the closed parent, and binds
its digest to the hardened receipt. Neither the companion path nor the snapshot
descriptor is available to nested tools.
Without it, Codex can emit a pre-turn Code Mode warning and fail closed for
tools even when the model completes a text reply. The verification parser
still rejects out-of-order events.

Verification diagnostics retain allowlisted event and item types, parser position,
explicit root attribution when available, and fixed tool failure categories.
An observed command or file-change event is provisional. Verification still
requires a completed valid turn and the exact challenge bytes at the host path.
The report omits provider messages, commands, session IDs and challenge bytes.

The model command uses the existing strict event parser, requested-profile rollout checks, Supervisor admission and Reviewer reserve, subprocess cleanup and evidence recorder. Verification uses the same parent as execution. Its separate signed receipt binds the complete Registry identity, account, scope, launcher and helper digests, policy, and workspace identity. The ordinary receipt slot is unchanged. The stable hardened policy name is recorded only when selected. Abort or cancel using the normal Supervisor mechanism. Bubblewrap ties the namespace to the launcher, and routine subprocess cleanup remains bounded. The historical Python 3.10 transport-finalisation warning remains open.

## Native runtime and transport

The pinned Codex 0.174.0 binary uses an anonymous Unix socket pair during Tokio signal setup. With that available, the bundled Bubblewrap must find the private `lo` interface and use a `NETLINK_ROUTE` socket to initialise it. The previous deny-all socket policy prevented those operations. A controlled probe without route netlink reached a distinct failure at that socket creation. The reviewed native policy keeps Unix and IPv4 sockets inside a private network namespace and admits only route netlink for namespace setup. It still rejects other socket families, non-Unix pairs and io_uring. The Phase 10B.1 offline evaluator keeps the deny-all policy.

Each approved transport uses an exact authority-to-public-IP policy for HTTPS port 443. The trusted host binds a private Unix broker socket inside the denied runtime. A trusted bootstrap exposes its byte relay only on the parent's private loopback. The broker accepts exact CONNECT authorities, dials the approved numeric address directly and leaves TLS certificate and hostname checks to the client. It performs no runtime DNS or TLS interception. Each release policy must review the current DNS resolution and account-specific requirements before pinning an address. The reviewed runtime names `chatgpt.com` as the default subscription authority. Existing account binding also recognises the reviewed regional authority, which does not establish the full destination set for the current account. Version 0.174.0's WebSocket client supports an HTTP CONNECT tunnel. [Versioned default provider](https://raw.githubusercontent.com/openai/codex/rust-v0.174.0/codex-rs/model-provider-info/src/lib.rs) · [Versioned WebSocket dialer](https://raw.githubusercontent.com/openai/codex/rust-v0.174.0/codex-rs/websocket-client/src/dialer.rs) · [Bubblewrap loopback setup](https://github.com/containers/bubblewrap/blob/main/network.c)

The CONNECT boundary enforces the approved authority and numeric peer before the tunnel opens. It cannot authenticate the encrypted HTTP authority, request path or WebSocket frames. On a shared address, the peer can serve multiple TLS identities. The trusted pinned client must verify the expected certificate and hostname and use the intended subscription endpoint. A new connection after a redirect is checked against the same allowlist. The broker does not decrypt TLS, inspect SNI or treat a successful fixture TLS handshake as genuine Codex subscription qualification.

The immutable approved address set drives the broker. Launch revalidates the
selected file and installed identities before broker startup. Policy traversal
opens each checked directory by descriptor and refuses symlinks. Bubblewrap
mounts the CA bytes checked at launch rather than reopening the mutable host
path. An atomic
replacement cannot switch the in-memory policy behind an admitted invocation.
Changes to pins, expiry, provenance, runtime, broker or TLS trust bundle
invalidate incompatible receipts. No network resolution occurs during launch.
The CLI reports policy origin, approval, runtime, TLS, account-origin and receipt
failures without logging credentials or provider events.


Initialisation and failure keep the broker under the invocation lifecycle. Denied and failed CONNECT requests return fixed statuses without recording payloads. The broker bounds connection count, request headers, connect time, idle time and tunnel lifetime. It interrupts active clients and joins its worker threads at shutdown. Bubblewrap owns the isolated parent and relay process lifetime. Nested tools inherit neither proxy environment settings nor the parent network. The native tool config supplies only the reviewed cache and Git environment settings. The hardened receipt binds the launcher sources, both workspace permission scopes, the IP policy and its expiry, the TLS trust bundle, and the executable and helper digests. Qualification and launch recheck the executable and implementation snapshots. The operator must keep trusted installation paths and the checkout free from concurrent same-UID replacement during an invocation.

The disposable transport fixtures verify HTTPS, the secure WebSocket upgrade and payload, certificate hostname rejection, denied authorities and shutdown. A separate call-free probe checks parent TLS, then execs the pinned binary in the same closed parent. The Worker and read-only Reviewer use the native sandbox with the fixture login and both broker endpoints active. Run from a disposable WSL test environment with pytest and the reviewed source or installed wheel:

```sh
python tests/native_codex_transport_probe.py "$PINNED_CODEX"
```

Real account routing and authenticated transport remain to be verified. A fixture dialer and TLS certificate establish local transport behaviour only.

## Prospective acceptance and rollback

After the reviewed production address policy and account binding pass call-free qualification, obtain separate approval for one High shared-edit verification under the hardened scope. The verifier requires an explicit model-call confirmation and a planning estimate at or above the current Registry quote, and can issue the first hardened receipt. A separate approval is required for one disposable High-only Rules task with one Worker, mandatory Reviewer, no exploration and a frozen independent evaluator. Allow zero verification retries. Stop on missing proof, configuration mismatch, receipt rejection, unqualified transport or an integrity failure. Check functional outcome, delivered file scope and automatic sealed observation and label ingestion. At the historical quote of USD 0.065 per launch, the expected four launches are USD 0.260 and the ceiling of five (one allowed Planner retry) is USD 0.325 API-equivalent. Confirm the Registry quote at approval time.

For rollback, omit the hardened option and use the existing ordinary qualified path. Preserve database history, archives and labels. Phase 10C must wait for genuine hardened qualification. A suitable initial objective is a small deterministic argument-validation test in a separate candidate checkout, with no production installation or self-merging. Genuine Low alternative dispatch and scope-clean controlled-exploration acceptance remain outstanding.

### Commands staged for separate approvals

Set `PROJECT` to the disposable checkout, `REGISTRY` to the reviewed candidate Registry,
and `EXEC_DB`, `ARCHIVE` and `EVIDENCE_DB` to disposable run destinations.
Prepare the independent exact-content and workspace-integrity evaluator outside the candidate
workspace before review. Use the installed, reviewed `orch` and the pinned Codex from trusted PATH.

```sh
orch routing isolation-check
python tests/native_codex_transport_probe.py "$PINNED_CODEX"
orch models validate "$REGISTRY" --json
orch routing provider-policy "$POLICY" -C "$PROJECT" --approve-provider-policy "$APPROVED_DIGEST"

PROFILE=codex:gpt-6-luna:high
# Call-free account binding. The account probe explicitly disables refresh.
orch routing capabilities --auth subscription --codex-execution hardened \
  --provider-policy "$POLICY" --approve-provider-policy "$APPROVED_DIGEST" \
  --registry "$REGISTRY" -C "$PROJECT" --agent "$PROFILE" --json

# Run only once the production transport and account context are qualified,
# with explicit approval for this one model-bearing verification.
orch routing verify --codex-execution hardened --scope shared-edit --auth subscription \
  --provider-policy "$POLICY" --approve-provider-policy "$APPROVED_DIGEST" \
  --qualify-runtime codex-0.174.0-linux-musl-v1 --registry "$REGISTRY" -C "$PROJECT" \
  --agent "$PROFILE" --estimate-usd 0.065 --confirm-model-call

# Requires an applicable hardened receipt and separate task approval.
orch --db "$EXEC_DB" run --router rules --workspace shared --topology fanout \
  --codex-execution hardened --codex-auth subscription --registry "$REGISTRY" \
  --provider-policy "$POLICY" --approve-provider-policy "$APPROVED_DIGEST" \
  --agent "$PROFILE" --planner "$PROFILE" --allow-codex-request "$PROFILE" \
  --agents 1 --max-tasks 1 --max-attempts 1 --max-cost 0.260 --no-tui \
  --evidence-archive "$ARCHIVE" --evidence-db "$EVIDENCE_DB" -C "$PROJECT" "$TASK"
```

Run the frozen evaluator in a separate authenticated-by-operator offline environment.
Attach its acceptance label through the existing evidence interface after checking automatic
observation publication and ingestion. Archive preparation and label attachment use the same
commands as [ordinary runtime qualification](codex-runtime-qualification.md). Stop on unsupported
or changed runtime, account, destination or receipt. Repeat the call-free capabilities command
after verification and require `attestation_request_verified` for the exact workspace.
