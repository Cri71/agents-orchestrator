# Collect campaign evidence and build performance profiles

The pipeline accepts verified benchmark closeout evidence into a dedicated
accumulating SQLite Store for one split. The Store keeps portable observations
and formal labels separate from assignment summaries, receipts and profile
revisions. Production continues to use the ordinary Orch evidence archive and
Store. Holdout is available only through its explicitly selected view.

## Prepare once and approve once

Install the release in the reviewed runner environment. Provision a private
destination once, then reuse it for campaigns in the same split.

```sh
install -d -m 700 ./evidence ./campaign-state
python -m orch.benchmark_pipeline init-store ./evidence/calibration.db training
```

Add `collection` to the Phase 11.4 preparation request.

```json
{
  "database": "/absolute/private/evidence/calibration.db",
  "ntfy_url_sha256": null
}
```

The approval binds the Store's scope, logical identity, canonical path hash and
filesystem identity. Inspect and approve it through the existing runner. The
runner rechecks native execution authority as before. Its exit hook collects
eligible evidence under that same digest, rebuilds profiles and writes a compact
status summary. It can collect already sealed evidence after expiry. It cannot
extend launch authority. Successful execution followed by a collection error
returns status 3 and leaves the execution results intact.

```sh
python -m orch.campaign_runner prepare ./campaign-state ./preparation.json
python -m orch.campaign_runner inspect "$approval"
python -m orch.campaign_runner run "$approval" --approve-campaign "$approved_digest"
python -m orch.campaign_runner status "$approval"
python -m orch.benchmark_pipeline report-export "$approval" ./campaign-report.json
```

Set `approval` to the emitted `approval.json` path and `approved_digest` to the
reviewed SHA-256. If the process stops after execution or after the SQLite
commit, replay only postprocessing with the same approved scope.

```sh
python -m orch.benchmark_pipeline collect "$approval" --approve-campaign "$approved_digest"
```

Campaign profile revisions are stored in the package's private `profiles/`
directory. Conflicts and deferred ingestion are recorded in `collection.json`.
A Store restored to a different inode or path requires a newly reviewed
destination and historical receipts stay bound to their original identity.

## Preview and apply explicitly

Use `--campaign "$approval"` for a stopped campaign, or replace it with
`--inventory ./inventory.json` for catalog-backed historical evidence. The
inventory lives at the evidence root and maps each batch split to its exact
suite digest. Omit destination snapshots from this source inventory.

```sh
python -m orch.benchmark_pipeline preview ./evidence/calibration.db training --campaign "$approval"
python -m orch.benchmark_pipeline apply ./evidence/calibration.db training --campaign "$approval" --approve-ingestion "$ingestion_digest"
python -m orch.benchmark_pipeline receipts ./evidence/calibration.db training --ingestion "$ingestion_digest"
```

Set `ingestion_digest` to the preview's `plan.sha256`. Preview reads the Store
without modifying it. Applying the exact plan writes assignment bindings,
eligible observations and labels, and a durable receipt in one SQLite
transaction. A mismatched identity, changed source, or conflicting record
aborts the entire transaction. Identical replay returns the original receipt
and zero new records. Invalid observations retain their missing labels and any
verified supplemental diagnostics. Unverifiable evidence is blocked or retained
as an incomplete assignment when its execution state can be reconciled.

## Rebuild and inspect profiles

Use an explicit Unix UTC reference time for reproducible reprocessing. One
private output directory may hold multiple revisions and dataset views.
Benchmark metrics group by pinned suite and execution configuration, including
the other roles used in the comparison. Production rows retain observed
runtime identity and provenance, with unknown model revisions marked null.
Estimates are descriptive. The family-level interval uses the number of
distinct labeled task families, so repetitions do not increase that sample
size.

```sh
install -d -m 700 ./profiles
python -m orch.benchmark_pipeline rebuild-profiles ./evidence/calibration.db training ./profiles --as-of "$reference_time"
python -m orch.benchmark_pipeline list-profiles ./profiles training
python -m orch.benchmark_pipeline inspect-profile ./profiles training "$revision_digest"
```

For holdout, provision a different Store with `init-store ... holdout` and
select `holdout` explicitly in all commands. For ordinary Orch usage, use an
existing production Store and the current `--evidence-archive` and
`--evidence-db` options, or their `ORCH_EVIDENCE_ARCHIVE` and `ORCH_EVIDENCE_DB`
environment variables. Rebuild that view with
`rebuild-profiles ./evidence/production.db production ./profiles --as-of "$reference_time"`.
The pipeline does not feed any of these profile revisions into routing.

## Optional notifications

Set `ORCH_CAMPAIGN_NTFY_URL` in the unattended process environment to a private
HTTPS ntfy topic. Bind the digest of that exact URL in the preparation request
as `ntfy_url_sha256`. Only the digest goes into the reviewed package. The URL
must use HTTPS without credentials, query arguments, fragments or redirects.

```sh
python -c 'import os; from orch.calibration import digest; print(digest(os.environ["ORCH_CAMPAIGN_NTFY_URL"]))'
python -m orch.benchmark_pipeline notification-status "$approval"
```

Events carry a fixed status message. Each event has one durable delivery claim.
A lost acknowledgement or interrupted send is reported as uncertain and is not
automatically retried, since ntfy delivery and the local claim cannot commit in
one transaction. Notification errors leave execution and ingestion intact.
