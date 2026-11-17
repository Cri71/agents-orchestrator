# Offline Model Registry — format 1

Phase 0 establishes the compatibility contract; Phase 1 supplies offline facts,
validation, inspection and explicit snapshot import. The registry does not select
models, configure profiles, probe accounts or change execution. Being listed never
enables a model. All current `run`, `bench`, profile/override, scheduler, prediction,
price-file, database-v3 and export-format-6 behavior is retained.

## Commands

```bash
orch models list
orch models list --json
orch models show openai/gpt-5-codex
orch models show anthropic/claude-opus-5-5
orch models validate candidate-registry.json
orch models import candidate-registry.json --output snapshots/reviewed-20261117.json
orch models list --registry snapshots/reviewed-20261117.json
orch models show PROVIDER/MODEL_ID --version EXACT_VERSION --registry snapshot.json
```

The bundled snapshot is the default for inspection. `--registry` explicitly selects
another file for that command only. `list --json` prints the entire artifact;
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

These commands are offline, make no agent calls and return before `Store` is opened.
They neither create nor migrate a database, even if `--db` or `ORCH_DB` is supplied.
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
| `evidence` | JSON Pointer → nonempty list of source IDs. Each known fact must be covered by an exact pointer or an ancestor pointer. |

All defined model sections are required, so omission cannot silently invent a default.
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
future structural changes require a new supported format.

## Snapshot identity and updates

`Registry` retains canonical JSON text and returns copies for inspection. Its
`content_hash` is SHA-256 of UTF-8 JSON with sorted object keys, compact separators,
ASCII escaping and finite numbers only, without a trailing newline. Array order is
preserved. The hash is computed externally rather than embedded in the artifact;
whitespace/object-key ordering do not change it, while changed facts/evidence do.
This detects content differences; it is not a signature or proof of trust.

For an update, review authoritative sources, edit a candidate JSON file, retain source
verification timestamps, validate it, and import it to a new filename. Historical
models/snapshots should be retained. Import does not merge with the bundled catalog,
modify user files, rewrite `ORCH_PRICES`, or edit any policy. There is no scheduled
refresh, network discovery, account probe, mutable registry cache or background service.
Validation failures are errors, never silent fallback to another file.

The bundled snapshot is deliberately small and was manually reviewed on 17 November
2026 against [OpenAI's GPT-5-Codex model page](https://developers.openai.com/api/docs/models/gpt-5-codex)
and [Anthropic's model overview](https://platform.claude.com/docs/en/models/overview).
It includes a retired API model to represent lifecycle history. Its old published
rates are historical metadata, not an offer of access. Claude pricing, unresolved
versions/efforts and all local backend/account access are left unknown where a complete
claim was not verified. The source timestamps and summaries are in the artifact;
no raw provider document archive is bundled. No paid access or local model capability
probe was performed. These facts will become stale until a reviewed manual update.

## Cost and compatibility guarantees

API list prices, token-derived API estimates, CLI-reported cost and actual billed cost
are distinct. Registry pricing is tagged `api_list`; it is neither a CLI-reported
execution charge nor a verified bill. No registry value flows into the existing
`prices.py` estimator or budget logic. Subscription CLI costs cannot be inferred from
these rates. Existing budgets remain predicted admission controls with their existing
limits; this phase neither strengthens them nor claims a billing guarantee.

The four information classes remain separate:

- Provider facts live in model metadata with provider evidence.
- Local backend verification requires scoped local evidence; bootstrap values are unknown.
- Orch-measured performance remains in existing attempts/checks/ratings/predictions, untouched.
- User preferences and policy remain in existing CLI/configuration, untouched.

The registry is imported lazily only for `models` commands. Scheduler, Predictor,
Config, adapters, Supervisor, pricing, topology, Store, schema v3 and export format 6
are unchanged. Models absent from the catalog remain usable through existing explicit
CLI overrides; catalog deprecation does not block or rewrite execution. Existing
profile parsing and extra-argument behavior remain as before.

Tests cover schema validation, explicit unknowns/zero/false, evidence, lifecycle,
duplicate identities/keys, malformed updates, exclusive/concurrent imports and CLI
isolation. A compatibility test runs an explicitly named out-of-registry model through
the fake CLI with registry loading disabled and checks the stored profile/effort and
schema version. Existing execution tests provide the broader behavior baseline.

## Phase 2 integration points (not implemented)

Use the immutable payload/hash as the registry snapshot input. Add any v4 snapshot
storage and run pinning only through a separately reviewed additive migration. A
future shadow router can consume `Registry.as_dict()` alongside existing profiles and
predictor outputs without changing execution; it must distinguish hypothetical from
executed profiles. Full policy/price/prediction snapshots, routing decisions, review
reservation and stricter identity cohorts require their own contracts/tests.
Account availability observations, authoritative tiered pricing, richer backend
bindings and model-specific effort checks need more evidence before routing can rely
on them. There is no Phase 2 runtime hook or automatic policy promotion in this change.
