# Phase 11.5.1 operational readiness

## Host temporary storage

On the inspected WSL host, `/tmp` is a 7.7 GiB tmpfs at 100%. The root
filesystem had roughly 870 GiB free and the tmpfs had free inodes. Allocated
directory blocks accounted for the mount usage. Most space was in retained
Orch test roots, synthetic fixture workspaces and historical validation
checkouts. See [the read-only cleanup audit](tmpfs-cleanup-audit.md).

Orch host scratch defaults to `$XDG_CACHE_HOME/orch` or `~/.cache/orch`.
Set `ORCH_CACHE_DIR` to a dedicated absolute, canonical, user-owned private
directory to override it. A shared, symlinked, or memory-backed cache is
rejected. Keep the same cache path during preparation, dispatch and recovery.
Campaign checkouts under `staging/` are durable recovery inputs. Their
SQLite evidence, receipts and claims live in the reviewed case and campaign
directories.

```sh
orch cache status
orch cache clean --dry-run
orch cache clean
orch cache run builds -- python -m pip wheel --no-deps --wheel-dir "$release_dir" .
orch cache run tests -- python -m pytest -vv --durations=20 -o faulthandler_timeout=30
```

`cache run` sets TMPDIR, TMP and TEMP for its child only. Keep required
outputs in a separate durable directory. A shell or host-wide TMPDIR change
is unnecessary. CI retains the regular pytest command and scopes TMPDIR to
its disk-backed runner workspace. Same-directory atomic publishing files
remain alongside their destination. Native sandbox mounts and in-sandbox
temporary path contracts remain private and unchanged.

| Variable | Default |
| --- | ---: |
| `ORCH_CACHE_WARNING_BYTES` | 15 GiB |
| `ORCH_CACHE_SOFT_LIMIT_BYTES` | 20 GiB |
| `ORCH_CACHE_MIN_FREE_BYTES` | 5 GiB |
| `ORCH_CACHE_FAILED_RETENTION_DAYS` | 7 |

The soft limit is informational. Heavy checkout creation, campaign
preparation/dispatch and explicit cache commands running builds or tests
check available disk capacity. Lightweight inspection has no minimum
capacity requirement. Each artifact has a unique ID, private ownership
marker and exclusive operation lease. Clean completion permits immediate
disposal of eligible scratch. Failed disposable scratch is retained for
the configured period. A killed operation retains its active marker and
is treated as recoverable after its lease disappears. Held leases,
recoverable workspaces, unknown trees and protected content are excluded.
A partial cleanup leaves a separate tombstone that requires review.
Unmanaged systems and older `/tmp` artifacts have no cache ownership marker
and stay outside automatic cleanup.

## Model identity and approvals

Routine qualification remains strict by default. A benchmark plan can opt
into `"identity_mode": "scoped_alias"`. Alias metadata eligibility requires
an unversioned model identity and a provider-sourced CLI advertisement for
the requested identifier, role and reasoning effort under the ordinary
Registry eligibility checks. The planner records that immutable revision,
locally confirmed identity, runtime-reported identity and provider-confirmed
identity are initially unknown. Its output is a draft plan.

Preparing an alias campaign also requires `"allow_scoped_alias": true` in
the preparation request. The resulting qualification statement is tied to
the campaign and includes a reviewed time window, Registry, runtime,
account and provider-policy bindings. The operator reviews it and supplies
the exact consolidated approval digest. Provider-policy, account,
budget, Reviewer reserve and claim-before-launch checks remain in the native
runner. Each assignment still obtains fresh scoped verification before
dispatch. Runtime-reported alias or effort conflicts invalidate the
attempt at the native review boundary.

Alias-qualified evidence carries its approved cohort digest and preserves
what was requested, confirmed locally, reported in the stream and confirmed
by the provider as separate fields. A missing revision remains null. A cohort
cannot establish stable provider weights or detect unobservable alias drift.
Profile revisions keep different cohorts and strict immutable profiles
separate. Expiry blocks new work and leaves completed records readable.
Calibration collection and profile generation use the training Store.
Production model selection and routing stay outside this qualification path.

## Deployment and first campaign

Run rehearsal from a revision-stamped wheel in an isolated environment
before cutover. Validate the new and prior wheel, installed RECORDs,
backup manifests and schema compatibility on disposable Store copies.
Retain the rollback wheel and rehearsal report outside the cache. A
cutover should start with quiescent writers and read-only source
fingerprints, take verified WAL-aware backups, change the Orch package
only, and compare the source fingerprints afterward. Keep Codex CLI
0.177.4 for this contract.

Once the staged wheel has passed these checks and the final revision has been
reviewed, the following package-only cutover keeps pipx and runtime
dependencies intact. Set the reviewed artifact paths and revision values
to their verified deployment artifacts.

```sh
orch_py="$HOME/.local/share/pipx/venvs/orch/bin/python"
sha256sum -c "$wheel_manifest"
# Operator-approved maintenance window, quiescent writers and verified backups
"$orch_py" -m pip --isolated install --no-index --no-deps --force-reinstall "$reviewed_wheel"
"$orch_py" -m pip --isolated check
"$orch_py" -c 'from orch.gitutil import orch_commit; print(orch_commit())'
"$orch_py" -m orch.campaign_runner --help
```

Use the rehearsed prior wheel with the same package-only install command if
a cutover check fails. Database rollback is a different operation and must
account for any intervening writes.

For this campaign, choose Luna Low Worker against the matched Luna High
Worker, with High Planner and Reviewer, once across Calibration v1.0.0.
On the existing Registry and 0.177.4 quote envelope this gives 10 assignments,
15 scoped verifications, 45 maximum starts, a USD 2.925 Registry admission
ceiling and a USD 0.650 included Reviewer reserve. API-equivalent cost is
unknown. Recompute from the exact registered candidate and runtime before
approval, and retain admission accounting as a safety cap.

Use the fixed training SQLite destination in the collection scope and leave
`ntfy_url_sha256` null. A fresh reviewed provider policy, account binding,
validity window and the final reviewed installed release are required to
create the real approval package. Preparation remains call-free. After
explicit genuine-execution approval, the single unattended launch is:

```sh
"$orch_py" -m orch.campaign_runner run "$approval_json" --approve-campaign "$reviewed_campaign_sha256"
```

Use the same digest for `resume`. The runner persists claims and performs
closeout; the benchmark pipeline handles training-only collection and
profile revisions. See [campaign operation](benchmark-campaign-runner.md)
and [evidence collection](benchmark-pipeline.md) for status, postprocessing
recovery and compact report export.

### Call-free campaign preparation

Use the reviewed training collection specification and a fresh request seed.
Rebuild the rollback rehearsal statement for the exact release being prepared.
The prior rehearsal statement is tied to its prior release. The preparation
request follows the runner's documented format with these additional fields.

```json
{
  "allow_scoped_alias": true,
  "collection": {
    "database": "/absolute/private/training.db",
    "ntfy_url_sha256": null
  }
}
```

Use an absolute campaign state directory separate from the cache and review the
complete preparation JSON, including the current account binding and policy
digest. Pin the same cache location in the operator's shell for prepare, run and
resume.

```sh
"$orch_py" -m orch.benchmark_campaign --registry "$registry" generate "$request" --output "$plan"
"$orch_py" -m orch.benchmark_campaign --registry "$registry" validate "$plan"
"$orch_py" -m orch.campaign_runner prepare "$campaign_root" "$preparation_json"
"$orch_py" -m orch.campaign_runner inspect "$approval_json"
"$orch_py" -m orch.campaign_runner status "$approval_json"
"$orch_py" -m orch.campaign_runner resume "$approval_json" --approve-campaign "$reviewed_campaign_sha256"
"$orch_py" -m orch.campaign_runner export "$approval_json" "$report_json"
```

Preparation and inspection are call-free. Run and resume require the same
explicit genuine-execution approval and a still-valid scope. A functional
failure keeps its evidence. An ambiguous consumed claim requires review.
