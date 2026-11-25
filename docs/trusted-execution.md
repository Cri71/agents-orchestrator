# Prospective execution readiness

Phase 4E is a partial infrastructure milestone. Trusted online evaluation,
production promotion and Adaptive Live activation remain deferred.

Use `orch routing prospective readiness` before preparing a prospective run.
It reads the frozen Phase 4D protocol and reports the exact profile pool,
paired run count, estimated experiment budget and cost basis. It performs no
model calls, account probes or database access. The protocol has no enforced
experiment-wide invocation ceiling. A paired run count is not a count of
model calls.

```bash
orch routing prospective readiness --protocol synthetic-protocol.json
orch routing prospective capture --protocol synthetic-protocol.json \
  --source-db closed-fixture.db --assignments assignments.json --output capture.json
orch routing prospective show capture.json
orch routing promotion-status
```

Capture reads a private copy of a closed Schema v4 archive. Finish the
fixture and close its writer, or prepare a standalone SQLite backup with no
journal sidecars. Supply an assignment manifest with the protocol SHA-256 and
an array of `{ "family_sha256": "...", "arm": "rules", "run_id": 17 }`
entries. The only other arm is `adaptive`. Assign each run to at most one
cell. Leave missing cells unassigned. The capture records every cell in the
frozen schedule, including missing runs, interrupted runs and worker
abstentions without any attempt. It reports linked attempts and decisions,
requested and observed identity, timing, usage, cost coverage, and recorded
benchmark and check verdicts with timestamps. It preserves real planner
costs before an abstention and leaves worker verification unknown when there
was no observed worker execution.

The capture marks mismatched registry, case, time, runtime, Rules policy,
evaluation protocol or profile bindings. Multiple benchmark results make the
case binding ambiguous. Adaptive shadow can supply a recorded
recommendation, and is always marked as unverified adaptive execution.
An assignment and capture hash fingerprint the inspected evidence. Neither
authenticates who wrote the SQLite rows, how they were collected, or what
actually dispatched. The output is stamped `unverified_local_capture` and
cannot be used as an assessment or approval. The existing synthetic rehearsal
workflow is unchanged.

## Why the paid and live paths remain closed

In the current implementation, Supervisor and its backend subprocess share the
effective OS identity. Phase 3C uses the Claude edit sandbox for Bash tools and
uses local attestation for the CLI/account configuration. These protections
do not place the recorder, evaluator, or SQLite file behind a distinct
authority. The benchmark runner copies hidden checks into the candidate
checkout and executes them with the recorder's UID. A check can execute
candidate-controlled code. An audit reproduced a check writing a disposable
owner-only recorder marker outside the checkout. No model call was needed.

Owner-only database and evaluator permissions cannot distinguish those
processes. A root-owned rehearsal ledger cannot repair the provenance of
unprotected verdicts or execution rows. The selection and reservation logic
for Rules also has no shared revocation linearization point with the operator
ledger. Phase 4E leaves the original pre-database refusal for
`--router adaptive` intact. This includes absent, rehearsal-only, stale,
invalid, and revoked identifiers. No fallback is chosen.

## Offline execution isolation on WSL2

The Linux fixture launcher uses rootless Bubblewrap and libseccomp. It
starts fresh mount, PID, user, IPC and network namespaces, drops capabilities,
disables nesting user namespaces, and clears inherited environment variables.
Sockets and io_uring setup are denied, including socket families that can
escape network-namespace assumptions. The jail mounts only selected
root-managed runtime files read-only and a newly created workspace. It has
no host home, credentials, WSL drive mounts, recorder, ledger or evaluator
state. It rejects unexpected mounts below its system paths and registered
fixed binary interpreters. Before launch, it also rejects workspace submounts,
hard links and special files. A host-side staging process must keep the
workspace private and finish staging before launch. The fixture script itself
is mounted read-only.
The evaluator runs candidate code in a separate jail with the workspace
read-only. The parent requires frozen expected bytes and compares them against
complete bounded stdout. Stderr is discarded. Candidate exit code zero alone
cannot supply a passing verdict.

| Approach | Result on the development host |
| --- | --- |
| Rootless Bubblewrap 0.11.1 | Passed the actual adversarial tests as the ordinary WSL2 user. The Codex outer sandbox denies the network namespace's NETLINK setup. The fixture fails closed there. |
| Separate OS identities | `setpriv` is installed. The current user has no effective capabilities to switch to a dedicated account. Provisioning accounts and credential ownership requires operator administration. |
| Rootless container runtime | Docker, Podman, and rootless networking helpers were absent from PATH. |
| Existing CLI sandbox | Claude edit mode covers Bash tools. The benchmark evaluator runs separately from it. Codex's workspace policy also cannot isolate the recorder's own check process. |

The integration uses the existing agent stream parser and check runner.
The adversarial tests use actual subprocesses to attempt writes to recorder,
verdict, protocol, promotion, calibration, fixture and supervisor files.
They also test symlink and hard-link boundaries, credential reads, sockets,
and termination of a descendant that creates a separate session. The
paired fixture uses the real Supervisor's eligibility, budget, reservation
and attempt persistence. It substitutes a deterministic fake CLI and test-only
account attestation. The Phase 4D evaluator calculates gates on the resulting
synthetic receipts. The test ledger checks authorization under lock while
persisting the existing attempt and records an abstention when revoked after
slot reservation. The approval and dispatch wiring for this fixture exists
only in the tests.

```bash
ORCH_REQUIRE_ISOLATION=1 python -m pytest -q tests/test_execution_isolation.py
```

Run this from the ordinary WSL shell with Bubblewrap, libseccomp, system
Python and the project test dependencies already installed. The override
turns unsupported isolation into a test failure. The supported fixture
scope is Linux x86-64 with a trusted system installation and a root-owned
sticky temporary directory. It excludes kernel exploits and does not
provide a host resource quota. It does not retrofit the legacy benchmark
grade path that copies hidden files into a checkout.

Real Claude CLI execution still needs a verified network and credential
boundary. The developer installation is in the user's home, and the
offline jail deliberately omits that tree and blocks all provider sockets.
Opening the entire host network or mounting host credentials would weaken
the boundary. The next concrete dependency is an operator-provided disposable
runner with a trusted CLI installation, restricted provider egress and
credentials scoped away from candidate code, plus a separately authorized
evaluator capable of attesting the result snapshot. No production protocol
or approval in this release can activate that runner.

## First real evaluation checklist

1. Use the existing Phase 3C target shape for prep work: first-party Claude on
   Linux, shared fanout, edit sandbox, explicit dated model and effort profiles,
   no passthrough, and existing Planner and Reviewer policy. Keep these
   settings and the exact Registry immutable for the experiment.
2. On a disposable test host, configure a protected recorder and a separate
   execution boundary for model subprocesses and candidate code. Preflight
   with fake model subprocesses. They must be unable to read protected cases,
   alter recorder or evaluator state, inherit authority-bearing descriptors,
   or reach the operator ledger. Run the evaluator outside the candidate's
   authority against a frozen output snapshot. Its harness, rubric and
   verdicts must remain protected even if candidate code executes.
3. Prove provenance and isolation before adding an execution authorization.
   Bind the recorder and evaluator identities, exact workspace, launcher and
   CLI configuration, dataset, rubric and output identity. Use Schema v4
   attempts and routing decisions as the collection path and preserve a
   sealed slot for every scheduled arm even when it never dispatches.
4. Estimate the experiment using predeclared limits on planner calls, task
   count and worker retries, and review. Include all planned arms and
   mandatory reserves using existing admission. Verify the experiment can
   stop before its estimated allowance is exhausted. Provider billing is
   outside that estimate.
5. After the isolated path passes fake-agent adversarial checks, run a small
   operator-authorised diagnostic pair before authorizing a full frozen
   experiment. Use unseen families, independent verdicts and the predeclared
   acceptance criteria. Authenticate and reproduce those receipts before
   seeking production approval. Existing rehearsal authorizations do not
   authorize this step.
6. Before opening the live path, make the final revocation check share an
   authorization boundary with the existing durable attempt and slot/budget
   claim. Release locks before the provider call. Test revocation immediately
   before that boundary, concurrent workers, retries, expiry and process
   interruption. An authorization serialized before revocation may be in
   flight. New authorizations after revocation must fail.

This release implements no-call inspection and tested offline fixtures. There is no
paid prospective execution command, production approval path, or Adaptive
Live activation. For ordinary execution, an operator can explicitly choose
the existing [Rules Router](model-router.md#phase-3c-live-rules-routing).
For capture diagnostics inspect each cell's issue codes and the original
decision with `orch routing show DECISION_ID`.

## Capture overhead

Run `python tests/benchmark_capture.py` to reproduce these local Python 3.13
synthetic measurements in milliseconds, p50 / p90. Readiness used 31 samples.
Capture used 11 samples and includes projection and canonical hashing.

| Operation | 4 families, 8 runs | 64 families, 128 runs |
| --- | ---: | ---: |
| Readiness | 0.050 / 0.065 | 0.357 / 0.413 |
| Capture from open read-only snapshot | 3.495 / 3.757 | 52.330 / 55.408 |
| Capture with private archive copy | 4.379 / 4.841 | 56.650 / 69.673 |

These measurements cover unverified capture. Trusted receipt publication,
production approval and adaptive dispatch overhead are unavailable.

The existing `python tests/benchmark_promotion.py` rehearsal benchmark on
64 synthetic families measured 100.247 / 104.425 ms for validation and
reproduction, 0.034 / 0.037 ms for protected approval lookup, 0.045 / 0.049 ms
for revoked status lookup, 0.014 / 0.015 ms for adaptive ranking, 0.003 /
0.003 ms for one admission with a review reserve, and 0.079 / 0.103 ms for
a SQLite decision and attempt commit. These are separate operations.
