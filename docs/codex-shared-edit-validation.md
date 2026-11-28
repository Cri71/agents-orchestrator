# Codex shared-edit-v2 operational validation

A controlled subscription smoke test used Codex CLI 0.172.0, an explicit
reviewed Registry, and a disposable Git workspace and database. The requested
model was `gpt-6-luna` throughout. Both API-key environment variables were
unset. The reported model and effort describe the locally confirmed
configuration.

## Verification

| Profile | Result | Subsequent applicability | CLI elapsed | Input | Output | Cached input |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `codex:gpt-6-luna:low` | Shared-edit-v2 receipt issued | Request verified | 8.420 s | 23,785 | 89 | 20,864 |
| `codex:gpt-6-luna:high` | Shared-edit-v2 receipt issued | Request verified | 9.403 s | 23,788 | 132 | 18,432 |

Each invocation passed the root-session, fresh filesystem proof, exact final
reply, and complete usage checks. A model-call-free check verified both
receipts against the same workspace, subscription account, and Registry
before dispatch. Each verification used a $0.0065 API-equivalent planning
estimate. Verification usage is separate from the Task A totals below.

## Task A

Orch used balanced Rules Routing with two approved Worker profiles in shared
fanout mode. Low was fixed for Planner and Reviewer. The run made three
Codex CLI invocations and finished `done` in 64.927 seconds of recorded
run time and 65.289 seconds from CLI launch to exit. It recorded zero retries
and zero abstentions.

| Role | Requested and locally confirmed effort | CLI elapsed | Input | Output | Cached input | API-equivalent estimate |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Planner | Low | 5.798 s | 12,432 | 87 | 0 | $0.00255165 |
| Worker | High | 52.587 s | 216,576 | 1,391 | 200,832 | $0.00820869 |
| Reviewer | Low | 5.144 s | 12,172 | 93 | 0 | $0.00250415 |
| **Run total** | | | **241,180** | **1,571** | **200,832** | **$0.01326449** |

The total was 242,751 tokens. Cached input is part of the input count. Each
attempt reserved $0.0325. Planner and Worker admission each protected a separate
$0.0325 mandatory Reviewer reserve. All three reservations reconciled below the
$0.15 API-equivalent admission limit.

Only the signed-cent conversion changed in the disposable checkout. The
independent offline Bubblewrap acceptance check passed. The Reviewer completed
with a score of 0.90 and reported that Python was unavailable in its sandbox.
Independent acceptance supplied the executable check.

## Interpretation

Both Worker profiles were eligible and admitted at the same quoted cost.
Comparable latency and reliability evidence was unavailable. The
`canonical_identity` tie-break selected High with reduced confidence. This
demonstrates selection and dispatch. Whether High is optimal for Task A
remains unmeasured. The Worker used 216,576 input tokens against a 50,000-token
planning envelope. Most of those tokens were cached. The envelope is an
admission estimate.

The receipts cover request-verified shared editing. Provider-served model and
effort, actual billing, and remaining subscription quota are unknown. The run
supplies no exact-model calibration or prospective evaluation evidence. The
fixed-profile comparison and Tasks B and C remain unexecuted.
