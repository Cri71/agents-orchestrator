# Phase 7C task-aware routing experiment

This is an opt-in observer for existing Worker decisions. Shadow records a versioned
`cold_start` section beside the original decision. Offline replay reads a recorded
decision and the original Registry. Actual dispatch uses the original policy.
The starting main commit is `f5cf6b2383ba65a8809e44c1317a849a33811602`, the merge
of PR #69.

## Existing execution and evidence path

1. The user configures profiles, execution mode, permissions, topology and
   budget. The Planner, or the tagger in Solo, provides type, expected change
   size, difficulty labels and task dependencies. Named files are available
   in the plan when supplied. The Supervisor evaluates the Worker pool after
   planning. File contents and goal text are unnecessary for this analysis.
2. `Supervisor._routing_decision` constructs `TaskRequirements` from the
   configured profiles, task metadata and invocation scope. User pins become
   explicit requirements. The Registry supplies declared capabilities and CLI
   effort support. Local scoped evidence establishes runtime eligibility.
   Hard capability, context, invocation and quality requirements all apply.
3. Each candidate goes through budget admission with required Reviewer and
   paid-verification reserves. Only affirmative evaluations for the same
   Registry snapshot can reach the ranker. An unknown cost may lead to
   insufficient admission evidence under a cap.
4. Predictor output can describe estimated latency, tokens, cost, success,
   quality, sparsity and uncertainty. A point estimate alone supplies no
   comparable routing metric. Quotes enter cost ranking only with matching
   evidence basis. A ranking dimension is omitted for the whole admitted
   set when evidence is missing, conflicting or incomparable. Exact-model
   calibration and provider identity remain separate from requested-profile
   evidence.
5. `rank_candidates` orders existing profile preference, then the selected
   policy's comparable dimensions. The policy orderings are balanced
   (capability, cost, latency, reliability), cost (cost, capability,
   reliability, latency), performance (capability, reliability, latency,
   cost), and latency (latency, capability, reliability, cost). Capability
   fit here is optional and comparable capability evidence. Canonical
   identity breaks remaining ties. Execution modes Low, Medium and High
   separately configure Scheduler preference and execution defaults.
6. Rules can use its decision for dispatch. Existing shadow captures advice
   for the already assigned slot. The new sidecar receives the same record,
   candidate set, budget and requirements. It writes through the existing
   decision persistence path with no database migration.

## Feature and policy contracts

Each feature in version 1 is a value plus source. Missing values are null.
Sources include explicit task requirements, Planner or tagger labels, existing
task metadata, verified scope, operator replay hints and deterministic
inference. The existing type/size/difficulty vocabulary is retained.
Dependency count/depth, aggregate file count, context and output limits,
capability and tool names, permission/scope and whether a quality floor
was declared are captured when available. Direct operator hints can supply
file count, reversibility, consequence and verification. Hints cannot alter
recorded requirements. Differences between explicit requirements and Planner tags
are recorded as conflicts. The representation contains no prompts, dependency IDs
or filenames. It does not guess algorithmic complexity, domain or task difficulty
from prompt length. Local rollback feasibility for an edit-sandbox worktree is a
deterministic proxy for reversibility. It says nothing about consequences
outside that worktree.

Trivial/simple requires an easy, extra-small/small fix, test or documentation
task with up to one known file and no dependencies. Hard Planner difficulty,
large changes, five or more named files, depth at least three or declared high
consequence yield complex. Conflicting metadata, including easy difficulty
with strong structural complexity signals, yields unknown. Remaining tasks
with all three primary tags are moderate. The assessment records supporting
reasons, missing values and whether evidence is incomplete, conflicting or
heuristic. Algorithmic and domain categories such as numerical methods stay
in the experiment manifest and checker specification unless they map to
existing Planner types.

The built-in experimental policy favours Low for reversible trivial/simple
balanced tasks with no explicit high-consequence flag. It favours High for
complex balanced and performance tasks. Moderate, unknown, cost and latency
have no default effort preferences. These are operator policy assumptions.
Estimates of dollars, elapsed time and correctness require measured evidence.
Configurable priorities are keyed by policy and complexity and accept one
effort per pair. Conflicts and unsupported versions are configuration errors.
A Low prior always requires known reversibility and no explicit high
consequence. Unknown complexity always falls back to the existing ranking.
The advisory prior only applies to an admitted Codex Low/High pair for the
same requested model and exact Registry binding with documented CLI support
for both settings. Mixed providers, model families or effort scales retain
canonical ordering after existing criteria. Provider-serving identity remains
unknown for a request-verified profile.

A comparable latency or reliability dimension suppresses the prior. Other
comparable criteria still outrank it. An existing or newly supplied latency
or reliability value has to pass the existing ranker's cohort comparison.
An operator prior is applied as the last non-canonical criterion. No admission
decision is rerun with the prior. A single admitted candidate, an abstention,
an effort pin or a tie that cannot be distinguished retains the existing outcome.
The sidecar records the original and experimental order, omissions, exclusions,
the audit reason, feature provenance, policy version and configuration digest.
Original v3 and adaptive v4 decision records keep their formats. Offline
cold-start replay accepts v3 Worker decisions. Existing replay handles v4.

## CLI

Use explicit disposable paths for experiments.

```sh
orch --db "$db" routing show "$id"
orch --db "$db" routing cold-start --decision-id "$id" --registry "$registry"
orch routing cold-start --decision "$decision_json" --registry "$registry" --hints "$hints"
```

A hint file can contain
`{"file_count":1,"reversibility":"reversible","verification":"independent"}`.
`consequence` permits `low` or `high`. Without a hint override, a replay of a shadow
sidecar reuses the recorded features. `--policy` overrides its saved policy.
A custom policy file can contain
`{"version":1,"preferences":{"balanced":{"simple":"low","complex":"high"}}}`.
An empty preference map disables all effort priors. Omitting `--cold-start`
disables the shadow sidecar.

To opt in during an independently authorised ordinary run or a fake-agent
experiment, preserve the original run flags and add the shadow option. This
command starts the configured Planner/Worker/Reviewer and is outside offline
analysis.

```sh
orch --db "$disposable_db" run -C "$disposable_repo" --router shadow \
  --registry "$registry" --ranking-policy balanced --cold-start default \
  --no-tui "$task"
```

The experimental run flag cannot be combined with Rules, Off, Adaptive Live
or adaptive shadow. Ordinary Codex shadow often lacks verified runtime facts;
that yields abstention for the observer. This phase does not enable the live
Rules authorization path for shadow or consume verification calls.

To compare reviewed historical estimates offline, also provide the validated
Phase 7B evidence artifact, the exact cutoff and holdout end, a reviewed report
digest, and JSON containing `implementation`, `protocol`, `environment` and
`evaluator` digests from the decision's independently frozen scope. The
remaining scope bindings come from the original decision. Review the report
and scope as a unit. A supplied scope is an operator assertion and is retained
only through the resulting comparison and report references.

```sh
orch models requested-profile report "$evidence" --cutoff "$cutoff" \
  --until "$holdout_end" --output "$report"
orch routing cold-start --decision "$decision_json" --registry "$registry" \
  --evidence "$evidence" --cutoff "$cutoff" --until "$holdout_end" \
  --scope "$scope" --reviewed-report-sha256 "$reviewed_digest"
```

The adapter recomputes the Phase 7B report and requires its canonical digest.
It matches the recorded task stratum, Registry, requested Worker profile pair,
CLI version, authentication, permission, workspace, topology, protocol,
environment, implementation and evaluator. The holdout window must have ended
by the decision time. The adapter also discards training that had become stale
at the recorded decision time. It uses the oldest eligible completion in the exact comparison
scope as a conservative expiry time. Phase 7B gates and artifact formats stay
unchanged. A ready pair can fill missing latency and independent-delivery
reliability. Previously comparable metrics retain precedence. Cost estimates
and reserves remain separate. The lookup runs only when explicitly requested
offline. A rejected artifact can leave room for a prior and supplies no calibrated
values.

### Future evidence lookup

`EvidenceLookup.lookup(record, task, baseline)` returns a labelled
`HistoricalProjection` with status, review reference, gate reasons and per-profile
metric evidence on a common compatibility basis. Routing knows the admitted pair
and requirements and neither opens an evidence Store nor queries backing tables.
The artifact adapter is the initial implementation. A future database-backed
adapter can query a frozen as-of calibration snapshot by scope and admitted
profile identity and validate its review, coverage, intervals, freshness and
provenance before exposing metrics. It can carry latency distributions,
success, cost and token statistics in the calibration artifact. Only the
dimensions and gates already accepted by the advisor may influence this version.
A different storage backend does not require another ranker, Scheduler, Predictor
or production execution path.

## Phase 7A archived replay

Use the original reviewed Registry and the three Automatic Rules Worker
decisions (#2 in `03-A-C`, `06-B-C` and `09-C-C`). The frozen tasks and
checkers provided the file counts and independent verification requirement.
Reversibility is an operator-provided description of the disposable seed
reset. Each recorded Planner task had zero dependencies at depth 1. Only the
cost dimension was comparable and it tied. Latency and reliability were both
absent. Context/output requirements, required tools, declared quality floor and
consequence were unknown.

| Task | Available Planner and fixture facts | Assessment | Archived | Advisory | Deciding reason |
| --- | --- | --- | --- | --- | --- | --- |
| A, signed rounding | fix, small, easy; 1 file | simple, incomplete | High | Low | reversible small fix, Balanced effort prior |
| B, label counts | code, medium, medium; 2 files | moderate, incomplete | High | High | no applicable prior, canonical identity |
| C, dependency ordering | fix, medium, hard; 1 file | complex, incomplete | High | High | same selection explained by Balanced complex prior |

Low for A is an unexecuted recommendation from this replay. The separately
executed Fixed Low experiment and the earlier exploratory run retain their
own provenance. The twelve controlled outcomes remain 10 independent
deliveries and 9 operational passes. The Phase 7B report has one matching
training pair per eligible stratum, zero held-out families and one missing
Worker attribution. None supplies a ready historical projection. The replay
establishes explainability and compatibility with the archived inputs. It
does not establish correctness, latency or cost changes from the hypothetical
recommendations.

## Measuring advisory overhead

Run the deterministic fixtures from a development checkout with pytest installed.

```sh
python tests/measure_cold_start.py --directory "$scratch" --samples 200
```

The harness reports median and p90 for feature extraction, assessment, prior
evaluation, ranker replay, offline advice, decision encoding and local SQLite
decision persistence. End-to-end samples alternate baseline/advisory order and
include existing Observer eligibility and admission, encoding and a Store
transaction. The persistence timing measures the existing decision-only write
path. It excludes Worker attempts and model latency. Only the two-candidate set
is a same-model pair. Larger sets measure the deliberate cross-model fallback.
These measurements describe the synthetic WSL fixture. Filesystem and scheduling
variation can affect small paired differences. No online latency or artifact-load
claim follows from this benchmark.

## Prospective policy evaluation

Use new public or synthetic fixtures and keep the Phase 7A families out of
validation. Freeze and hash the exact wheel, policy, Registry, executable,
profile pair, permission scope, eligibility inputs, task specs, seed and
checker before asking for execution approval. Freeze the first-stage preference
rules using synthetic development cases before opening held-out fixtures.

| Held-out policy family | Difficulty target | Independent acceptance | Policy order |
| --- | --- | --- | --- |
| Boundary condition in a small library | simple | Signed and unsigned boundary regressions, untouched API, allowed diff paths | canonical, advisory |
| Parser and caller regression | complex | Reproduce failure, malformed inputs, compatibility and rollback checks | advisory, canonical |
| Numerical convergence routine | complex | Reference solutions with pinned tolerances, singular inputs and deterministic convergence bounds | canonical, advisory |
| Tabular deduplication and totals | moderate | Schema contract, missing values, permutation invariance and reference totals | advisory, canonical |
| Reproducible notebook | moderate | Fresh-kernel execution with local pinned data and checked outputs | canonical, advisory |
| Larger repository compatibility fix | complex | Cross-package targets, regression tests, restricted patch scope | advisory, canonical |

Preassign order with a recorded deterministic seed before any calls. Record the
pair's agreement before dispatch. The six-family block validates the protocol.
For a powered comparison, preregister a larger independent disagreement stratum
and keep the agreement stratum in the report. Do not select families using
their execution outcomes.
Both policies require the same eligible Worker set, Reviewer reserve, Low Planner
and Reviewer, one Worker task, one Worker attempt and at most one Planner retry.
To execute the advisory arm in a future separately approved experiment, use a
reviewed disposable runner that computes both recommendations from the same
pre-dispatch inputs. It must bind the assigned choice before Worker selection
and repeat existing admission checks before executing. The shipped shadow
option measures advice and agreement. It cannot execute a policy counterfactual.
Freeze planner metadata for the paired decision comparison and record divergence
if a subsequent end-to-end run replans. Keep those measurements separate.

There are 12 proposed cells, 36 expected task CLI invocations and a cap of 48
with the configured Planner retry. At the historical 50k/10k planning envelope
these would be $1.17 and $1.56 API-equivalent. Recompute estimates against the
frozen Registry and fixture demands. Check both receipts and the exact CLI,
account, project workspace and invocation scope offline. At most two
verification calls may be separately requested if both receipts become
inapplicable. Keep their envelope, usage and cost separate. Preserve actual
order, observed cache, all launch and outcome evidence, censored timing,
token buckets with cache counted once, failures and unknown billing. Keep
the independent checker outside the candidate boundary.

This compares *policies*. The [Phase 7B fixed-profile design](requested-profile-next-benchmark.md)
separately compares assigned Low and High. Retain the benchmark acceptance and
resource envelope, controlled provenance and family fingerprints in both.
Phase 7B's pilot importer accepts frozen A/B/C/D semantics. Before a policy
trial, validate its exporter against the existing portable evidence contract.
Use distinct strategy identifiers such as `policy_canonical` and
`policy_advisory` and bind the policy version and configuration digest to the
frozen protocol. Validate the rows through the artifact builder and combine
artifacts with `orch models requested-profile merge`. The fixed A/B calibration
filters these policy rows out. Keep the existing fixed-arm ingestion path for
measuring profile performance. Each comparable stratum needs at least 20 independent matched
training and 20 holdout families, 80% overlap, 80% measured Worker latency
in each arm/window with finite DKW median bounds, Wilson interval width at most
0.40, holdout success gap at most 0.15 and fresh compatible evidence. Six
policy families do not address those count gates. A new scope starts its own
cohort. Readiness for an offline projection still requires review. Activation
requires a separately authorised decision and independent matched evidence on
delivery, operational failure, latency and resource cost, including cases where
the policies disagree and all failure consumption.
