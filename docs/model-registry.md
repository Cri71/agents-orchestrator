# Model Registry, format 1

The bundled registry provides offline bootstrap metadata. Phase 5 can retrieve
first-party documentation and generate reviewable snapshots for future runs.
The registry provides facts for existing routing policies. Listing a model does
not add an execution profile or attest account access.

## Commands

```bash
orch models status
orch models list
orch models list --json
orch models show openai/gpt-5-codex
orch models show anthropic/claude-opus-5-5
orch models validate candidate-registry.json
orch models diff reviewed.json candidate-registry.json
orch models activate candidate-registry.json
orch models import candidate-registry.json --output snapshots/reviewed-20261117.json
orch models list --registry snapshots/reviewed-20261117.json
orch models show PROVIDER/MODEL_ID --version EXACT_VERSION --registry snapshot.json
```

Inspection defaults to the active snapshot, falling back to the bundled snapshot
when no activation has occurred. `--registry` takes precedence for that command. `list --json` prints the entire artifact;
`show` prints a model record, its referenced sources and the snapshot SHA-256.
If a provider/model ID has multiple versions, `show` requires an exact `--version`;
`list --json` can inspect every record, including those with unknown versions.
Inspection never infers an exact version from an alias or resolves aliases remotely.

`validate` reads and checks a file without writing it. `import` validates all input
before publishing a canonical JSON copy. The output's parent directory must already
exist; its filename must be new. Existing files, directories and symlinks are never
replaced, even for an identical re-import. Use a different filename for each update.
No current/default pointer is updated and no run setting is activated. Failed
validation or publication leaves existing snapshots and policy files unchanged.
Publication uses a temporary file and an exclusive hard link in the destination
directory; the filesystem must support hard links. Readers cannot see partial JSON,
and concurrent imports cannot overwrite each other. Temporary files are cleaned up.

The maintenance and inspection commands above work offline. The refresh command
below uses public HTTPS metadata. Both paths run without a database or agent calls,
including when `--db` or `ORCH_DB` is supplied.
Success exits 0; invalid metadata, missing models/files and import failures exit 2.
`models` is now a command name; use `orch run "models"` for that literal goal.

## Data contract

The [JSON Schema](model-registry.schema.json) is packaged with Orch. Runtime validation
uses `jsonschema` (now a runtime dependency), plus semantic provenance/identity checks.
The Python API is `orch.registry.load(path=None)`, `parse(data)`,
`Registry.as_dict()`, `Registry.find(identity, version=None)` and
`import_snapshot(source, destination)`. Invalid input raises `registry.Invalid`;
filesystem publication failures raise `OSError`. CLI reports both without a traceback.

| Field | Contract |
| --- | --- |
| `format_version` | Integer 1. Other versions are rejected; no silent fallback. |
| `generated_at` | Timestamp with timezone, seconds and optional fractional seconds. |
| `sources` | Unique source IDs, provider/local kind, reference, verification timestamp, review summary and optional environment scope. |
| `models` | Records unique by `(provider, model_id, version)`. Different versions can coexist. |

Model record fields:

| Field | Meaning |
| --- | --- |
| `provider`, `model_id` | Provider namespace and exact published identifier. Names are case-sensitive; no normalization into a newer ID. |
| `version` | Exact version only when evidenced; NULL for unspecified/moving identities. An alias is not an immutable snapshot. |
| `lifecycle` | Provider API status: active, legacy, deprecated, retired or NULL; optional deprecation/retirement dates. Retirement cannot precede deprecation. No deletion or automatic replacement. |
| `availability` | Provider-published API/CLI offering status, each boolean or NULL. This is not account entitlement or local access. |
| `backends` | Backend-name → locally verified support (true/false/NULL). A name with NULL is an unverified possible binding, not working adapter support. |
| `limits` | Context/output token limits: positive integers or NULL. API limits do not prove a CLI's usable session context or output behavior. |
| `capabilities` | Capability-name → provider-supported true, unsupported false, or unknown NULL. New capability names can be added in format 1. |
| `reasoning_efforts` | Provider effort names when verified, empty list for explicitly no supported efforts, NULL when unknown. No cross-provider effort equivalence. |
| `pricing` | Provider API list-price schedules or NULL when unknown. Each schedule contains platform, currency, token unit, decimal-string rates, scope and optional effective date. |
| `published` (optional) | Provider-sourced alias targets, identity stability, API replacement IDs, retirement commitments, thinking configuration and scoped CLI facts. |
| `evidence` | JSON Pointer → nonempty list of source IDs. Each known fact must be covered by an exact pointer or an ancestor pointer. |

The original format-1 model sections are required. The optional `published`
map uses the same evidence pointers. Phase 5 reads all prior format-1 files.
Use a Phase 5 or later binary to read candidates with `published` fields.
NULL means unknown, distinct from false or a documented zero price. Empty `capabilities`
or `backends` objects contain no claims; an empty `pricing`/`reasoning_efforts` list is
an explicit claim requiring evidence. Unknown numeric limits are not unlimited.
Known prices must be nonnegative decimal strings, e.g. `"1.25"` or `"0"`; numeric
floats, negative values, NaN and Infinity are rejected. Each cache rate may be NULL;
unknown cache pricing is never interpreted as free. No prices are calculated here.
Additional tool/request charges or context/cache-duration/service tiers must be
described in a schedule's scope; format 1 is not a general billing engine.

Evidence examples: `/limits` can cite the source covering both limits;
`/availability/api` can cite a separate access announcement. Arrays use pointers such
as `/pricing/0/input`. Escape `/` as `~1` and `~` as `~0` in pointer components.
Unresolved references, missing source IDs, self-referential evidence pointers,
duplicate sources, duplicate identities and duplicate JSON object keys are rejected.
Known backend claims require a `local` source with a nonempty environment/account
scope; all other known model facts require `provider` evidence. Local scopes must be
opaque descriptions, never credentials or personal account identifiers.

Provider references must be HTTPS URLs without credentials or whitespace. Timestamp
validation accepts timezone-bearing ISO/RFC3339-style timestamps with calendar-valid
dates; leap seconds are not supported. Date-only lifecycle/effective dates use
`YYYY-MM-DD`. Structural validation does not establish source authenticity or that a
cited page supports a claim. Imports require human review; URLs are never fetched by
these commands. No secrets, policy, preferences, model rankings or performance scores
belong in registry files. Unknown fields outside the extensible maps are rejected;
the optional `published` keys are validated explicitly.

## Snapshot identity and updates

`Registry` retains canonical JSON text and returns copies for inspection. Its
`content_hash` is SHA-256 of UTF-8 JSON with sorted object keys, compact separators,
ASCII escaping and finite numbers only, without a trailing newline. Array order is
preserved. The hash is computed externally rather than embedded in the artifact;
whitespace/object-key ordering do not change it, while changed facts/evidence do.
This detects content differences; it is not a signature or proof of trust.

### Refresh and review

```bash
orch models refresh --providers openai,anthropic --output ./registry-candidates --json
orch models refresh --providers anthropic --registry ./reviewed.json --dry-run
```

The base is the active registry or bundled bootstrap. `--registry` supplies a
reviewed base explicitly. By default the command writes under the registry
state directory's `candidates/` subdirectory. `--dry-run` retrieves and compares
the same sources in memory. Every persisted attempt writes an immutable
`reports/<sha256>.json`. A changed, valid candidate is published to
`snapshots/<sha256>.json` before its report. A report is the completion record.
Concurrent refreshes can both finish. They publish by exclusive hard link and
reuse an existing artifact only when the bytes match. Use a filesystem with
hard-link support, such as the Linux filesystem under WSL.

The report gives the base and candidate hashes, classified old/new field values,
per-source outcomes and coverage gaps, and field-level freshness. Every
verified field points to a receipt containing the source URL, retrieval and
verification times, SHA-256 of the response, and parser version. Updated facts
also carry source pointers in the snapshot. Unchanged facts keep their
snapshot provenance and hash, with fresh confirmations recorded in the
report. `--stale-days` defaults to 30. `status --json` reports age from the
selected immutable snapshot. The refresh report includes more recent
confirmations from that attempt. Null values remain unknown even when a
neighboring field was verified.

A source failure means a fetch or parser could not confirm the affected
claims. Missing rows, disappeared models, missing prices and uncertain values
retain earlier facts and their evidence. A confirmed change has a parsed
value and supporting receipt. Conflicting official claims or ambiguous
versions are listed for manual review, and the disputed facts are withheld
from the candidate. An incomplete attempt can still publish a valid candidate
containing the supported changes. A complete validation failure publishes a
report only. Inspect the report before activating any candidate.

| Outcome | Exit | Meaning |
| --- | ---: | --- |
| `success` | 0 | Supported changes passed validation. Review coverage gaps for omitted fields. |
| `no_changes` | 0 | Parsed correctly with no catalogue changes. New receipts are available in the report. |
| Command/file error | 2 | Invalid arguments, unreadable base or publication failure. |
| `partial_success` | 3 | At least one source parsed and at least one fetch or parser failed. |
| `source_unavailable` | 4 | All selected provider sources were unavailable. |
| `parse_failed` | 5 | No document parsed and at least one retrieved document failed parsing. |
| `validation_failed` | 6 | The merged full catalogue failed validation. |
| `conflict_detected` | 7 | Some official claims or identity mappings need review. |

This synthetic diff shows an alias move, a price increase and a retirement.

```text
requires_manual_review "openai/gpt-example" "/published/api_alias_target" "gpt-example-2026-01-02" -> "gpt-example-2026-02-03"
material_pricing_change "openai/gpt-example" "/pricing/openai-api | USD | 1000000 | Standard text tokens (untiered table)/input" "2" -> "3"
lifecycle_warning "anthropic/claude-example" "/lifecycle/status" "deprecated" -> "retired"
```

Use `orch models validate PATH` and `orch models diff OLD PATH` for offline
review. `--json` gives structured output on both commands. Correct format drift
in the corresponding source-specific parser and add an offline fixture. For
persistent source failures, retry the affected provider and retain the
previous reviewed snapshot until the failure is resolved.

### Activation and rollback

```bash
orch models status
orch models validate "$candidate"
orch models diff "$previous" "$candidate"
orch models activate "$candidate"
orch models status --json
orch models activate "$previous"    # rollback
```

Use the reviewed paths from `models status` and the refresh report for
`previous` and `candidate`. Activation validates the file, retains a canonical
copy in the registry state's `snapshots/` directory, and atomically replaces
the selection pointer. A file named by its content hash must match that hash
at activation. The retained snapshot is synced before the pointer is replaced.
The state directory defaults to
`~/.orch/model-registry`. Set `ORCH_REGISTRY_STATE` to a private directory for
an isolated run or installation. A missing selection starts at the bundled
snapshot. Inspection and refresh report an invalid selection as an error. Use
an operator-owned directory on the WSL Linux filesystem. Managed state rejects
symlink paths, linked or non-regular snapshots and pointers, and directories
writable by other users. Routed runs and account-access verification reject
implicit state inside the agent workspace or temporary write roots. Explicit registry overrides remain operator inputs and should be kept in
trusted storage. Unsandboxed commands and other processes running as the operator
can write files that this account owns.

Activating the original
bundled path or any retained copy restores that snapshot without rewriting it.

Future `shadow` and `rules` runs and `orch routing verify` resolve the active
selection when `--registry` is absent. Calibration and historical analysis
continue to use their explicit registry or original bootstrap defaults.
Existing runs retain their pinned bytes and hash. Local attestations are
keyed by snapshot hash, exact profile and invocation scope. A different hash,
even from a pricing-only update, requires an applicable attestation for that
hash before rules routing can use the profile. This affects every attestation
for the previous hash, including when the change is a price update for an unrelated
model. Re-verification requires an explicitly authorized model call and can incur
charges for each profile and invocation scope. A freshness-only report keeps the
prior hash. Moving aliases are refused by local verification. Rolling back
makes an old attestation available within its original scope and validity window.

A future compatibility design could key attestations by a versioned projection of
the exact model identity and the eligibility fields actually relied on, alongside
the existing profile and invocation scope. Keep the original snapshot hash for
run pinning and replay. Require new verification for a changed exact identity,
alias target, relevant eligibility field or scope. Existing attestations would
continue to use their original full-hash key.

### Official sources and coverage

| Provider | Public sources | Collected fields |
| --- | --- | --- |
| OpenAI API | [All models](https://developers.openai.com/api/docs/models/all.md) and its first-party model pages, [pricing](https://developers.openai.com/api/docs/pricing.md), [deprecations](https://developers.openai.com/api/docs/deprecations.md) | Explicit IDs and snapshots, default alias targets, modalities and named features, context/output limits, explicitly enumerated API efforts, Standard text rates and cache durations, scoped lifecycle and listed replacements. |
| Codex | [OpenAI's Codex repository catalogue](https://github.com/openai/codex/blob/main/codex-rs/models-manager/models.json) | Models listed in the source tree and their declared Codex efforts. Installed version, sign-in plan and access require separate evidence. A hidden or absent entry does not prove retirement. |
| Anthropic API | [Models overview](https://platform.claude.com/docs/en/models/overview.md) and its first-party model pages, [pricing](https://platform.claude.com/docs/en/about-claude/pricing.md), [deprecations](https://platform.claude.com/docs/en/about-claude/model-deprecations.md), [effort](https://platform.claude.com/docs/en/build-with-claude/effort.md) | Pinned API IDs, published API aliases, context and synchronous output limits, documented modalities, latest-line tool support, thinking modes, effort, global base prices with 5-minute/1-hour writes, lifecycle and listed replacements. |
| Claude Code | [Model configuration](https://code.claude.com/docs/en/model-config.md) | Explicit `opus`, `sonnet` and `haiku` resolutions for the Anthropic API backend when the documented model name maps unambiguously to an API ID. Other Claude Code backends can resolve differently. |

API availability is reported where the supported lifecycle evidence establishes
it. OpenAI notice dates are associated with the corresponding confirmed
shutdown announcement. Earlier tentative dates and notices for other API
surfaces remain in the linked source. A catalogue listing alone leaves API
availability unknown. Missing expiry dates, exact
versions, limits and effort lists remain unknown. A dated snapshot inherits
no specs from a moving alias. Only direct first-party API lifecycle appears
in `lifecycle`; CLI account access and third-party availability remain
independent. An exact version already reviewed under a different version
label requires manual review.

Pricing contains exact decimal USD rates per million tokens. Context and
cache-duration scopes are explicit wherever the parsed source identifies them.
Dates are unknown where the table provides no exact effective date. Some
rates, such as Batch, Flex, priority/speed variants, tool fees, regional
surcharges, and standalone modalities, are outside the implemented pricing
tables. Consult the provider source before calculating an API bill. No
registry pricing flows into `ORCH_PRICES` or the existing budget estimator.

Public fetches are credential-free and allow only fixed HTTPS endpoints and
independently checked first-party model-detail paths. Redirects are refused.
Transport and body timeouts, a two-megabyte response ceiling and up to three
attempts bound each fetch. Long rate-limit delays defer the source to a later
invocation. Provider documents are treated as data. A parser only extracts
fields it recognizes, and reports malformed response shapes.

To add a provider, add its first-party endpoints and allowed URL patterns in
`registry_sources.py`. Add deterministic parsers in `registry_collectors.py`
that emit model IDs and scoped field claims. Wire the provider into `collect`
and the CLI provider list, then add representative fixtures for parsing,
missing values and source changes. Reuse the merge and validation pipeline.

To reproduce the offline performance measurements, run
`python tests/benchmark_registry_refresh.py` from a development checkout.
It measures parsing, catalogue validation, diff and publication independently
on synthetic catalogues of 50, 250 and 1,000 records.

### Scheduling from WSL

Run refresh on demand first and review the JSON report. For a daily WSL cron
job, substitute your Linux user and the absolute path returned by
`command -v orch`.

```cron
20 3 * * * /home/USER/.local/bin/orch models refresh --output /home/USER/registry-candidates --json >> /home/USER/registry-refresh.log 2>&1
```

A systemd user timer can use `OnCalendar=*-*-* 03:20:00` and call the same
command from a one-shot service. On Windows Task Scheduler, use `wsl.exe`
with arguments like `-d Ubuntu -- /home/USER/.local/bin/orch models refresh
--output /home/USER/registry-candidates --json`. Keep state and output on
the WSL Linux filesystem. In GitHub Actions, use a scheduled job, provide
a reviewed base with `--registry`, and upload the output directory even on
failure so the report is available. Activation stays a separate operator step.

The bundled snapshot is deliberately small and was manually reviewed on 17 November
2026 against [OpenAI's GPT-5-Codex model page](https://developers.openai.com/api/docs/models/gpt-5-codex)
and [Anthropic's model overview](https://platform.claude.com/docs/en/models/overview).
It includes a retired API model to represent lifecycle history. Its old published
rates are historical metadata, not an offer of access. Claude pricing, unresolved
versions/efforts and all local backend/account access are left unknown where a complete
claim was not verified. The source timestamps and summaries are in the artifact;
no raw provider document archive is bundled. No paid access or local model capability
probe was performed. The refresh workflow can use this snapshot as its reviewed starting point.

## Cost and compatibility guarantees

API list prices, token-derived API estimates, CLI-reported cost and actual billed cost
are distinct. Registry pricing is tagged `api_list`; it is neither a CLI-reported
execution charge nor a verified bill. No registry value flows into the existing
`prices.py` estimator or budget logic. Subscription CLI costs cannot be inferred from
these rates. Existing budgets remain predicted admission controls with their existing
limits; this phase neither strengthens them nor claims a billing guarantee.

The registry and execution evidence serve distinct purposes:

- Provider facts live in model metadata with provider evidence.
- Local backend verification and account attestations require scoped evidence.
- Orch-measured performance remains in existing attempts/checks/ratings/predictions, untouched.
- User preferences and policy remain in existing CLI/configuration, untouched.

Orch loads the registry lazily for metadata commands and enabled routing. Actual dispatch, pricing, profile parsing and CLI argument
handling still follow their existing paths. Explicit overrides can use models
outside the catalog or with an advisory deprecation.

Tests cover schema validation, explicit unknowns/zero/false, evidence, lifecycle,
duplicate identities/keys, malformed updates, exclusive/concurrent imports and CLI
isolation. A compatibility test runs an explicitly named out-of-registry model through
the fake CLI with registry loading disabled and checks the stored profile/effort and
schema version. Existing execution tests provide the broader behavior baseline.

## Shadow runs

See [Shadow Model Router](model-router.md) for snapshot pinning, decision inspection
and replay under schema v4.

For Phase 6, use the selected snapshot and existing scoped attestation path
when evaluating Codex execution support. Keep catalogue visibility, CLI
version and invocation scope, local authentication and verified capabilities,
and per-task budget admission as independent inputs. Preserve replay with
the original recorded snapshot hash.
