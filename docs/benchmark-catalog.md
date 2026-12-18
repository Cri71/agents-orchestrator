# Benchmark suite catalog and evidence isolation

The packaged catalog contains Calibration Benchmark Suite 1.0.0 and a
separate evaluation inventory. Both preserve the Round 2 family, seed,
goal, fixture, evaluator and task descriptor digests. The catalog contains
validator provenance, category, difficulty and a combined oracle digest.
Oracle programs, inputs, expected outputs and individual oracle resource
hashes stay with the private benchmark materials.

```sh
python -m orch.benchmark_catalog list
python -m orch.benchmark_catalog inspect calibration 1.0.0
python -m orch.benchmark_catalog validate ./candidate.suite.json
python -m orch.benchmark_catalog validate ./candidate.suite.json --oracle-provenance ./private-oracle-digests.json
python -m orch.benchmark_catalog --catalog ./suite-releases publish ./candidate.suite.json
```

Create the optional catalog directory before publishing. Publication is
atomic and refuses to change the bytes of an existing version. References
in inventories use exact suite SHA-256 digests. Adding families or changing
a definition requires a new suite version. A family retains its stable ID
and points to the preceding definition digest through `parent` when its
definition changes. The catalog rejects unrelated parents, multiple roots
and forks. Family IDs and exact goal digests stay in one split throughout
the catalog. Review semantic near-duplicates before publication.

The private oracle provenance input maps each family ID to the three
existing resource digests under `runner.py`, `inputs` and `expected`.
Validation recomputes the combined evaluator digest. It does not execute
the fixture or oracle.

## Closeout and split-bound stores

Use the [closeout inventory](fixed-rules-comparison.md#offline-closeout-across-batches)
with an optional top-level `catalog` path inside the input root. Add a
`suites` object to each batch with `training` or `holdout` keys and full
suite digests as values. A batch with both windows can pin a suite per
window. Closeout checks each sealed assignment against the referenced
suite and refuses known family or goal split mismatches even for legacy
inventories. A display-only `suite` value conveys no membership.

Generate a catalog-backed closeout report before provisioning a destination.
The command below creates an empty Store at a new path and seals its exact
observation, label, origin, suite and split receipts. It does not import
observations or labels.

```sh
python -m orch.benchmark_closeout --root ./private-snapshot --inventory ./inventory.json --format json > closeout.json
python -m orch.benchmark_catalog init-store ./calibration.db --closeout ./closeout.json --split training
python -m orch.benchmark_catalog init-store ./evaluation.db --closeout ./closeout.json --split holdout
```

Use the same `--catalog` directory for provisioning when the report
references additional versions. Use these Stores' quiescent snapshots
in closeout destinations to preview counts. Scoped case and benchmark Stores advertise schema 6 so older v5 evidence
readers fail closed. Ordinary Stores stay on schema 5. The scope is append-only
with respect to evidence. A new receipt inventory requires a new
Store. Closeout continues to read earlier inventories and supports
historical comparison snapshots for them. A historical preview does
not confer authority to import benchmark records into an unbound Store.

Current benchmark executions carry sealed batch, cell, family and
split identities. Their private case Stores accept evidence from the
matching archive. Exact origin and content receipts govern both
observation and label writes in a split-bound central Store. Ordinary
Stores retain the existing production ingestion path. Recognized
benchmark records cannot be imported through that path. Legacy Round 2
sources are recognized even without an acceptance label. Generic audit
queries can still inspect historical records.

Existing production preparation and model-selection readers consume
production evidence only. Classified Stores can be read by explicit
purpose for benchmark analysis. A holdout Store is never a default
source for requested-profile preparation, performance materialisation,
or exploration analysis. Holdout outcomes are for independent evaluation.

Store bindings and catalog files assume operator-controlled inputs.
Hashes provide identity and integrity. They do not attest the trust of
an operator or repair portable evidence rewritten outside the supported
pipeline. Unmarked benchmark exports from before this release outside
the known Round 2 inventory may need a separate provenance audit.
Review previously produced artifacts before using them for decisions.
