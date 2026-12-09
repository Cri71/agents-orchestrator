# Inspect model usage for one run

Use an existing execution Store and identify the run by its local numeric ID.

```sh
orch --db ./execution.db routing usage --run-id 42
orch --db ./execution.db routing usage --run-id 42 --evidence-db ./evidence.db --json
```

The default output summarizes recorded invocations and measured resources by role. Use JSON for individual attempts, decision alternatives, model and reasoning effort, and per-profile totals. A run can have Planner, Worker and Reviewer attempts. Retries appear as separate attempts.

## Identity and measurement

The requested profile records the backend, model and reasoning effort selected for an attempt. A locally confirmed profile has supporting local execution evidence. Provider-served identity requires separate provider evidence. An unknown provider identity is normal when that evidence is unavailable. The decision lists its selected profile separately from the actual launched profile. The process-start field is true, false, or unknown. A decision preview or an eligible alternative can exist without a process launch and has no usage.

Input, cached input and output are separate counters. For Codex, cached input is included in reported input and should not be added a second time. A missing measurement is JSON `null`. A measured zero is numeric `0`. Interrupted attempts can have censored wall time. The measured totals show how many attempts contributed a value. An API-equivalent estimate uses applicable Registry pricing evidence. It does not establish a subscription charge, remaining quota, or a planning reservation.

A context-invalidated request loses local confirmation and the associated cost estimate. The report retains the requested profile and independently valid raw usage when those facts are available.

## Independent acceptance and database access

Pass `--evidence-db` to include independent functional and integrity outcomes for the exact execution. Imported evidence can match by sealed execution identity without a local numeric-run link. A missing applicable label displays as unknown. Reviewer scores do not substitute for independent acceptance.

The report opens existing Stores through SQLite read-only connections. It does not execute agents, activate routing policies, migrate databases, or ingest evidence. A WAL database on read-only media needs a coherent readable database, WAL and shared-memory set, or a verified logical SQLite snapshot. A bare copy of a live main database can omit committed transactions.

## Development provenance

Orch produced this feature through one genuine self-development delivery and two genuine repairs. Independent acceptance retained the original workspace-integrity failure, the first repair's functional failure, and the final repair's functional pass with integrity confirmed. Those runs used one admitted High profile and supply no comparative model-optimization result.

A subsequent independent code review reproduced defects involving provider identity, pre-launch decisions, in-flight counters, authentication consistency, and pre-v4 Stores. External Codex implemented those corrections in a separately attributed commit. The original independent acceptance outcomes remain attached to the genuine deliveries.
