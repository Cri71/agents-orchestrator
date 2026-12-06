# Phase 10B.2 closed subscription parent

The implementation integrates a closed parent with the existing Codex Rules invocation. Genuine hardened subscription dispatch stays unavailable. The only exercised dispatch uses a synthetic account, a synthetic receipt and a test-injected qualification result. There is no operator flag, file or environment variable that supplies that qualification result.

## Operator interface

Ordinary execution retains its defaults and receipt scope. On supported WSL, the call-free baseline check is:

```sh
orch routing isolation-check
orch routing capabilities --backend codex --json -C "$PROJECT"
```

For a disposable project with a separate trusted executor, explicitly select `--codex-execution hardened` alongside `--codex-auth subscription --router rules --workspace shared --topology fanout --agents 1`. Use a required Reviewer and an explicit approved Codex profile. Host-side checks and exploration are excluded from this experimental scope. The current release returns `codex_hardened_transport_unqualified` for a recognized runtime, before saved account inspection or a model launch. The hardened verifier uses the same switch with `routing verify --scope shared-edit --auth subscription`. It reaches the same refusal even with consent and a valid ordinary receipt. Keep using ordinary receipts only for qualified ordinary execution.

## Boundary and recording

The trusted host owns the installed Orch, Registry, SQLite databases, archive, receipts and independent evaluator. Launch it from an operator-controlled environment with no candidate imports, shell startup or PATH entries. The candidate must have a private, disposable checkout with operator-controlled Git metadata. Keep credentials, evidence, control files and evaluation outside it. The launcher checks that its trust paths are outside the workspace and rejects unexpected workspace mounts, hardlinks and special files.

The parent runs in Bubblewrap under private mount, PID and network namespaces, with a clean environment and no provider route. It mounts the selected executable, its adjacent bundled sandbox helper, approved OS/tool dependencies, the staged workspace and a dedicated runtime. The expected login file is mounted read-only inside the runtime. No general host root or home is mounted. Git metadata is read-only, as is the entire workspace for Planner and Reviewer. Worker edits are confined to the staged workspace. Python and pytest cache controls redirect incidental artifacts to private temporary storage. External evaluation should compare the complete quiesced manifest, preserve unexpected files and bind the evidence label to the artifact and evaluator.

The model command uses the existing strict event parser, requested-profile rollout checks, Supervisor admission and Reviewer reserve, subprocess cleanup and evidence recorder. Verification uses the same parent as execution. Its separate signed receipt binds the complete Registry identity, account, scope, launcher and helper digests, policy, and workspace identity. The ordinary receipt slot is unchanged. The stable hardened policy name is recorded only when selected. Abort or cancel using the normal Supervisor mechanism. Bubblewrap ties the namespace to the launcher, and routine subprocess cleanup remains bounded. The historical Python 3.10 transport-finalisation warning remains open.

## Pinned runtime blocker

The pinned Codex 0.174.0 binary ran Git and Python without credentials in an experimental closed parent when its bundled Bubblewrap helper was mounted at its packaged relative path. Phase 10B.1's user-namespace lock prevented the required native nested namespace. The committed parent's strict no-socket filter then stopped Tokio during anonymous Unix IPC. A disposable probe allowing only anonymous Unix pairs moved the failure to the inner Bubblewrap loopback lookup. A further private IPv4 probe still failed at the same lookup. The closed parent keeps the strict filter. Simulated subprocess success does not qualify that native combination.

A provider broker and HTTPS/WebSocket compatibility are outstanding. A future reviewed policy must admit only the specific native setup IPC required inside the private namespace, retain denied host and candidate access, and verify nested credential and broker denial with the pinned runtime. A host-owned broker must carry only the approved destinations, resolve and validate public addresses before dialing, preserve end-to-end certificate validation, enforce time and concurrency bounds, and shut down with the invocation. Never inherit host proxy settings or substitute ordinary dispatch. No genuine subscription traffic was used to test this branch.

## Prospective acceptance and rollback

After the exact runtime, tool and transport boundaries pass call-free qualification, obtain separate approval for one High shared-edit verification under the hardened scope, then one disposable High-only Rules task with one Worker, mandatory Reviewer, no exploration and a frozen independent evaluator. Allow zero verification retries. Stop on missing proof, configuration mismatch, receipt rejection, unqualified transport or an integrity failure. Check functional outcome, delivered file scope and automatic sealed observation and label ingestion. At the historical quote of USD 0.065 per launch, the expected four launches are USD 0.260 and the ceiling of five (one allowed Planner retry) is USD 0.325 API-equivalent. Confirm the Registry quote at approval time. There is no executable genuine hardened acceptance command while the gate is closed.

For rollback, omit the hardened option and use the existing ordinary qualified path. Preserve database history, archives and labels. Phase 10C must wait for genuine hardened qualification. A suitable initial objective is a small deterministic argument-validation test in a separate candidate checkout, with no production installation or self-merging. Genuine Low alternative dispatch and scope-clean controlled-exploration acceptance remain outstanding.
