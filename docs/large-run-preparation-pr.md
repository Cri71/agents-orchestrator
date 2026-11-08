# Prepare durable runtime collection and execution metrics for a large integration run

Worker completion previously recorded only part of the dispatch prediction, did not
populate new queue-wait columns, and ended makespan before checks and integration
completed. This preparation branch also incorporates the already-tested size-merge
and scoped bytecode commit fixes without duplicating their patches.

Record the complete raw prediction at dispatch: duration/tokens/cost/quality, success,
quality uncertainty, sample count, actual local-history weight and source, alongside
rank, slack and scheduling details. Keep scheduler speed correction separate. Persist
worker queue waits, retry readiness and run aggregates. Add `orch rate --run` for a
whole-deliverable rating independent of attempt scores. Preserve partial usage/model/
cost and attributable diffs during graceful interruption; terminate cancelled check
processes. Create the durable run before CLI-version probing so startup interruption
is recorded too.

Schema v3 adds explicit execution boundaries and task/attempt execution spans plus
execution makespan and execution-based average agent activity/utilization. Execution
includes applicable attempt checks, retry handling, commit/merge and release, and ends
before final run checks/review. Existing metrics keep their established meanings and
historical values; no missing execution tail is backfilled. Report labels distinguish
the legacy composite gap from scheduler waste, dependency average-parallelism bounds
from peak concurrency, and latest-finish chains from longest busy-time paths.

Prediction keys, size's non-scheduling role, model-selection policy and production
scheduling rules remain unchanged. The predictor exposes its already-computed weight
for recording only. Export format 6 remains compatible; expanded format-7 exports and
new prediction dashboards are deferred.

Add a current-status roadmap table, reproducible assignment evaluation protocol,
pending acceptance-checklist template and concrete readiness report. Whole-deliverable
acceptance is primary. Solo/fanout comparisons must use independent equivalent input
and history snapshots, fixed profiles/settings, and recorded run order/interventions.
MATLAB execution remains unverified without MATLAB and required toolboxes.

Validation on Python 3.14.4:
- Focused runtime/schema/record/size/bytecode/scheduler/topology tests: 115 passed.
- Full repository suite: 269 passed.
- Scheduling invariance: 30/30 independent pytest runs passed on final implementation.
- Changed-file Pyflakes, pip check and git diff --check: passed.
- Project interpreter/import and non-agent CLI preflight: passed; Codex CLI 0.167.0.

All integration tests use fake agents, temporary repositories and temporary databases.
No assignment, paid agents, real orch database access, push or GitHub mutation occurred.
Python 3.10/3.13 CI was not available locally; pytest emits its existing fixture-scope
warning. Agent-created bytecode commits remain intact and can conflict; hard kills can
leave unfinished telemetry; shared-directory diff sizes and unknown usage/cost remain
unavailable. Earlier easy xs/s real runs are smoke tests, not broad accuracy evidence.

The software is ready for a large integration case study once the actual inputs,
acceptance criteria, runtime, configuration and budget are frozen. Such a run cannot
establish general topology or scheduler superiority.

Review map:
- Runtime implementation: d6befa9 on prep/large-assignment.
- Inherited fixes: aab0234 and 14ed7f6 (bytecode patch equivalent to bac5133).
- docs/large-run-readiness.md
- docs/assignment-evaluation.md
- docs/assignment-acceptance-template.md
- docs/db-schema.md and docs/trainer-contract.md
