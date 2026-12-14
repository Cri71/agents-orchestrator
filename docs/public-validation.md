# Public validation in hardened Codex Rules

See the [proposed routine Rules procedure](routine-rules.md) for ordinary operating windows and their separate approval limits.

Public validation is opt-in for hardened subscription Rules with an explicit shared candidate workspace, one Worker slot and a mandatory Reviewer. The Planner keeps its existing environment. Ordinary execution and hardened runs with the feature disabled use their existing tool permissions. Hardened Reviewers inspect the candidate diff inside their read-only workspace. This guide uses the installed candidate wheel in a disposable environment.

## Prepare the runtime offline

On the trusted host, provide the exact public wheels listed in `tools/public-validation-wheels.sha256`. The lock includes pytest, pytest-asyncio, and the dependency closure for representative Orch tests. The builder checks every locked digest and assembles the Linux CPython 3.14 runtime without reaching an index or installing anything into pipx.

```bash
umask 077
/usr/bin/python3 -BI tools/build-public-validation.py "$wheelhouse" "$private_bundle"
sha256sum "$private_bundle"
```

Keep the bundle in an operator-owned directory outside the candidate repository and all sandbox temporary roots. It must be a private regular file. Review and independently approve its exact digest. Use the same system interpreter for assembly and qualification. A change to the bundle or reviewed runtime requires fresh qualification.

## Approve public tests and check the native environment

Use individual existing `test_*.py` paths relative to the candidate workspace. Approval covers these paths as well as the runtime. Keep private evaluators and their fixtures outside the workspace. The pilot checks the hashes of public tests and fixtures before and after a delivery when task ownership excludes edits to them.

```bash
validation=(
  --validation-bundle "$private_bundle"
  --approve-validation-bundle "$bundle_sha256"
  --validation-test tests/test_public.py
)
"$orch" routing public-validation-check -C "$project" "${validation[@]}"
```

The check uses the pinned native Codex tool boundary and simulated credentials with no provider transport. It verifies both role permission shapes, imports, writable scratch, Python and pytest resolution, subprocesses, and asyncio. It reports runtime identity and local elapsed time.

In a validation-enabled invocation, `python` and `python3` resolve to the reviewed interpreter. Use `pytest --version` or `python -m pytest --version` to diagnose imports. Candidate source imports in an approved test are resolved after the trusted pytest bootstrap. Manual test invocations can provide supplementary feedback. To record the approved execution, invoke exactly:

```bash
/orch-public-validation/bin/orch-validate
```

This command selects the approved files, loads the explicit asyncio plugin, and bounds the test process to 120 seconds. It uses disposable temporary storage and disables pytest cache writes for the approved command. A read-only runtime mount and separate invocation-local scratch stay outside the checkout. Scratch is capped at 128 MiB per invocation and is released with the namespace. The Reviewer source and Git metadata remain read-only. Check the full delivered workspace independently, including ignored and untracked files.

## Inspect execution records

Read the local execution Store in read-only mode. Existing attempt facts contain the optional `public_validation` record. Its run, task, attempt, role, root session, workspace identity and runtime digest link the observation to the invocation.

```bash
sqlite3 -readonly "$execution_db" \
  'SELECT id, role, json_extract(result_json, "$._execution_facts.public_validation")
   FROM attempts WHERE run_id = 1 ORDER BY id;'
```

Only matched start and terminal items for the exact command from the pinned root Codex stream confirm an exit status. The observed interval measures receipt of these events. Raw output is omitted. The report records whether output was present. Missing, interrupted or unverifiable observations do not establish successful execution. An interrupted invocation retains no confirmed command exit. Codex's unavailable-exit sentinel is recorded without an exit status. The standard wrapper uses exit 124 on timeout and 125 for an unavailable approved test path. Tool or candidate code can independently return these numbers, so the CLI exit code alone does not authenticate a timeout cause. Public tests and test exits are supplementary evidence. Use a separate independent evaluation for functional and integrity acceptance.

### Optional Linux termination evidence

The standalone CLI has no trusted child-wait field in its pinned native stream.
With only those events, each new command has `termination: unknown`. Absent
fields on historical attempts also mean unknown. Terminal interruption still
clears the command exit. Never translate 124, 125, 127 or 137 into a cause.

For an instrumented run, build the host-only observer from reviewed sources
outside the candidate checkout and approve its digest separately. Keep the
binary and each new private log outside **all** sandbox mounts. The observer
is a separate operator tool and is not bundled or automatically run by Orch.

```sh
cc -O2 -Wall -Wextra -Werror tools/observe-validation.c -o "$private/observer"
sha256sum "$private/observer"
```

In the trusted operator wrapper, surround only the existing validation-enabled
Worker and Reviewer launch, once per backend, while the original launcher
context is open. Keep the same argument vector, original descriptors, receipt
checks and role gates. The integration pattern is exercised in
`tests/test_codex_hardened.py` and uses the following context.

```python
with backend.validation_events.observed_launch(
    argv, cwd, observer=binary, artifact=cwd / approved_file, log=fresh_role_log
) as traced:
    yield traced, fds
```

The Linux observer follows the launcher's child tree with ptrace. It checks
the workspace, read-only runtime, shell, wrapper and isolated Python runner
at exec. At the exit stop it reads the same parent's kernel task name,
which the parent sets from its wait, deadline or startup result. A signal to
the wrapper leaves the test child's cause unknown.

For each validation the isolated parent generates a random 256-bit receipt
after waiting for the child or diagnosing a startup failure. It seals the
receipt and invocation ID in a private memory file and emits the receipt
to the command's output. The observer checks the seals and reads the
descriptor at the parent's exit stop. A native completion must contain
exactly one matching receipt at the end of its output. Missing, truncated,
replayed, duplicated or mismatched receipts leave attribution unknown.
Candidate output alone supplies no trusted status. Codex 0.174.0 supplies
the native item ID and output association. The host verifies root session,
role, attempt, invocation, serial ordering, count and exit agreement as well.

The host log includes sequence, PID, numeric exit, file SHA-256, cause,
device, inode, ctime in nanoseconds, launch ID, receipt and snapshot fields.
The final `done` count is mandatory. Retain the private log outside all
sandbox mounts. Each invocation uses a fresh observer and log.

Use the [routine entry point](routine-rules.md) for artifact-bound validation.
It requires an exact successful Git inspection before validation and records
its item ID and output digest. For each validation the isolated parent
opens one approved regular source at the checkout root, up to 1 MiB. It
seals a copy and passes that descriptor to the test interpreter. The
interpreter changes to the frozen fixture directory, restricts filesystem
access with Landlock, and loads the module directly from sealed bytes.
The observer's file identity and digest must match the parent receipt and
the operator's independently captured baseline or delivery. Reviewer
validation checks the same delivery. A bare instrumentation context as
shown above provides termination evidence with sampled file identity only.

Routine tests must use one importable Python module and a frozen root
pytest file. Direct reads of the mutable checkout and imports by new
interpreters from that checkout are denied. The routine requires Linux
x86-64 with Landlock ABI 3 or later. A public exit is supplementary.
Independent offline evaluation determines acceptance.

Read `public_validation.commands[]` from attempt facts. Attributed commands
carry `termination_source=linux_validator_wait`, `executor_pid`, `artifact_sha256`,
`termination` and a nullable `signal`. An ordinary `exit` may be nonzero.
Other supported causes are `signal`, `timeout`, `unavailable` and `launch_failed`.
The numeric exit belongs to the wrapper, and the cause describes the test
child or the failure to start it. Missing or inconsistent observations give
`unknown`. Stop if required evidence is unknown or unverified. Keep the
operator's raw-log digest with the run because the sealed projection does
not include these optional fields.

Separately, `process.termination` and the routing usage field
`launcher_termination` describe the direct subprocess or executor intervention.
They also distinguish `cancelled` and `supervisor_terminated`. A stall is a
timeout with process status `stalled`. These fields say nothing about the
termination of nested commands. Changing validation source changes receipt
applicability. Requalify before live use.

## Genuine qualification, when separately authorised

Use a disposable standalone Git repository owned by the operator with mode 0700. Use a new execution Store, an explicitly separate genuine-run evidence destination if enabled, and an evaluator outside the candidate sandbox. Supply the approved Registry and the same validation flags to capabilities, verification, and execution. Close any stale policy or receipt window before dispatch.

```bash
provider=(--provider-policy "$policy" --approve-provider-policy "$policy_sha256")
common=(--codex-execution hardened --registry "$registry" -C "$project"
        "${provider[@]}" "${validation[@]}")
profile=codex:gpt-6-luna:high

"$orch" routing capabilities "${common[@]}" --auth subscription --agent "$profile" --json
"$orch" routing verify "${common[@]}" --auth subscription --scope shared-edit \
  --qualify-runtime codex-0.174.0-linux-musl-v1 --agent "$profile" \
  --estimate-usd 0.065 --confirm-model-call
"$orch" routing capabilities "${common[@]}" --auth subscription --agent "$profile" --json

"$orch" --db "$execution_db" run "${common[@]}" --router rules --codex-auth subscription \
  --workspace shared --topology fanout --backend codex --agent "$profile" --planner "$profile" \
  --allow-codex-request "$profile" --agents 1 --max-tasks 1 --max-attempts 1 \
  --timeout 240 --stall-timeout 180 --max-cost 0.260 --explore 0 --no-tui \
  --evidence-db "$genuine_evidence_db" --evidence-archive "$genuine_archive" "$goal"
```

These are proposed admission amounts. Refresh the reviewed Registry quote and confirm that the configured token envelope and Reviewer reserve fit the actual approval before use. Budget one verification, one Planner, one Worker, one Reviewer, and at most one Planner retry. Use the reviewed 90-minute task-scoped provider-policy procedure and require at least 67 minutes before verification and 65 minutes of effective policy and receipt validity before Planner dispatch. Stop on verification failure, incompatible receipt, expired or unapproved policy, changed scope, unavailable validation, or exceeded budget. There is no ordinary fallback or automatic repair.

Require separate root validation records from the genuine Worker and Reviewer, an independently verified functional fix, and a clean workspace. Credential-free probes and fake-agent rehearsals establish local capabilities. The genuine pilot must establish whether the pinned Code Mode emits the exact command lifecycle for the model-driven tool path.

## Troubleshooting and disable

The baseline native probe found a working `python3`, no `python` alias, a pytest entry point without an importable pytest module, and a read-only nested `/tmp`. The historical Reviewer Python failure remains unresolved because the exact command was unavailable. If the runtime check fails, inspect the bundle digest, interpreter version, explicit test paths, and the supported WSL context. Keep the isolation controls enabled.

Omit all validation flags to disable the feature. New hardened launcher revisions require a compatible signed receipt even with validation disabled. For a package rollback, use the deployed version's approved wheel and normal package rollback process. The feature adds no Store migration.
