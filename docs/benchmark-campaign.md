# Offline benchmark campaign planning

The campaign compiler reads the Model Registry and the benchmark catalog.
It produces a sealed planning artifact. It does not register a benchmark
batch, request an account receipt, open a database or authorize execution.
Use a reviewed Registry snapshot and the exact suite version and hash.

```sh
python -m orch.benchmark_catalog list
python -m orch.benchmark_campaign --registry ./snapshot.json qualify openai/example-candidate --backend codex --effort medium --version revision-1
python -m orch.benchmark_campaign --registry ./snapshot.json generate ./request.json --output ./campaign.json
python -m orch.benchmark_campaign --registry ./snapshot.json preview ./campaign.json
python -m orch.benchmark_campaign --registry ./snapshot.json validate ./campaign.json
python -m orch.benchmark_campaign --registry ./snapshot.json estimate ./campaign.json
```

Use `--catalog ./suite-releases` before the subcommand for additional
published versions. The example names are synthetic. Substitute identities
from the selected local snapshot. The `qualify` command reports Registry
facts and required verification separately for Planner, Worker and Reviewer.
It accepts exact model IDs and compatible CLI effort syntax. Codex uses the
published Codex effort list. Claude uses the Registry provider effort list
as metadata and still requires a qualified runtime adapter. Null values,
retirement, unsupported capabilities, and ambiguous model versions remain
visible. An offline qualification never supplies a receipt or establishes
account entitlement.

## Campaign request format

The example uses the shipped Calibration Benchmark Suite v1.0.0 digest.
Replace the Registry digest with the content hash of the reviewed snapshot.

```json
{
  "schema": 1,
  "registry_sha256": "<snapshot content SHA-256>",
  "suite": {"name": "calibration", "version": "1.0.0", "sha256": "021475c08704b00350d7c317a5045ca8dc69c306a2ddb16aab3730e36a796ab6"},
  "classification": "training",
  "planner": {"provider": "openai", "model_id": "example-control", "version": "revision-1", "backend": "codex", "effort": "high"},
  "reviewer": {"provider": "openai", "model_id": "example-control", "version": "revision-1", "backend": "codex", "effort": "high"},
  "candidates": [
    {"provider": "openai", "model_id": "example-candidate", "version": "revision-1", "backend": "codex", "effort": "medium"},
    {"provider": "anthropic", "model_id": "example-unpriced", "version": "revision-1", "backend": "claude", "effort": "max"}
  ],
  "controls": [
    {"provider": "openai", "model_id": "example-control", "version": "revision-1", "backend": "codex", "effort": "low"}
  ],
  "repetitions": 2,
  "seed": 7,
  "as_of": "2026-12-19",
  "token_budgets": {
    "planner": {"input": 10000, "output": 1000, "cache_read": 0, "cache_write": 0},
    "worker": {"input": 10000, "output": 1000, "cache_read": 0, "cache_write": 0},
    "reviewer": {"input": 10000, "output": 1000, "cache_read": 0, "cache_write": 0},
    "verification": {"input": 10000, "output": 1000, "cache_read": 0, "cache_write": 0}
  }
}
```

Use an empty `controls` array for an unmatched campaign. Supply a null
`version` only when the provider/model has one Registry record. Two
versions using the same CLI profile cannot enter one campaign. A null
`seed` uses canonical order. A null `as_of` uses the Registry snapshot
date, without consulting the host clock. Unsupported role requirements
block generation. Incomplete metadata remains in the plan as a blocker
for future qualification. A campaign may choose distinct Planner and
Reviewer profiles, which remain fixed across all Worker arms. A different
role configuration requires a separate campaign.

Each calibration family and repetition ordinal has one matched group.
The compiler hashes the frozen comparison configuration, family ID and
ordinal to produce the replicate ID. It hashes the replicate ID and Worker
profile ID to produce the assignment ID. Candidate and matched-control
assignments share the replicate ID. The canonical campaign digest also
covers the order, qualification inputs and any lineage statement.

`repetition_start` is optional and defaults to `1`. Use `"repetition_start": 2`
with `"repetitions": 1` to select only ordinal 2 for every family. The count
selects a contiguous range starting at the specified ordinal, subject to
the assignment cap. Each ordinal must be a positive integer below 2⁶³.
Omitting the start preserves existing plans and their IDs. Changing the
seed, reordering arms or changing the price date preserves assignment
identities. Changing the suite, Registry, fixed roles or token envelope
changes the comparison identity.

For a replacement or follow-up to a specific campaign, include
`"replicate_of": {"campaign": "<campaign SHA-256>", "approval": "<approval SHA-256>"}`.
The runner verifies this against the sealed parent in the same campaign
root, checks that the comparison and Worker arms match, and requires
disjoint repetition ranges. The parent lineage does not change assignment
IDs. Select a fresh ordinal explicitly and obtain approval of the new
package before launch. See [campaign execution and recovery](benchmark-campaign-runner.md).

Only training suites using the published unattended benchmark definition
are accepted for onboarding. Evaluation suites cannot enter this command.
The plan pins each family's revision digest and includes the catalog
definitions for subsequent closeout binding. It cannot be passed to the
current batch runner as an authority or execution manifest.

## Resource accounting

The planned envelope includes one Planner, Worker and Reviewer launch per
assignment, plus one fresh verification per distinct assigned profile.
There are no retries, fallbacks or substitutions in the plan. Cross-provider
verification remains a planning requirement until every adapter contract
has been qualified. A later runtime whose verification policy requires
additional launches needs a new approved envelope.

The example has five families, two repetitions, two candidates and one
shared control. That gives 30 assignments, with 20 candidate runs and 10
control runs. All three Worker profiles differ from the shared Planner and
Reviewer profile. The plan therefore counts 60 verifications, 90 role
launches and 150 starts. Thirty Reviewer launches are protected within that
total.

Use disjoint input, cached-read, cached-write and output token counts.
Omitted counts and null counts remain unknown. An explicit zero indicates
the operator's assumption of zero tokens in that bucket. The Registry
supplies dated, unambiguous USD list schedules for API-equivalent
estimates. Tiered or ambiguous prices can remain unpriced. Existing Codex
quote rules supply projected admission mills when applicable, rounded up
per launch. A dated USD schedule that is effective on the campaign date
makes the Codex admission estimate unknown because the runtime quote
rules support only undated prices. A dated row in the future leaves the
current undated quote usable. API-equivalent estimates use the applicable
schedule independently. Other adapters lack an admission quote, even when a list
price is available. Admission quotes and API-equivalent costs are
planning estimates. They do not cap provider billing.

In the synthetic example, 130 starts have estimates and 20 starts are
unpriced. The known subtotals are 2,150 admission mills and USD 2.150
API-equivalent. The total ceiling and total API estimate are null. The
Reviewer reserve is fully estimated at 450 mills and is included in the
known admission subtotal.


Time-bounded alias planning is opt-in with `"identity_mode": "scoped_alias"`.
The resulting plan carries provider advertisement provenance and an explicitly
unknown immutable revision. It requires separate review in the consolidated
campaign package. See [operational readiness](operational-readiness.md).
