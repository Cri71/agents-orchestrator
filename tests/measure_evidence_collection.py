"""Measure collection and offline scan costs using disposable synthetic records."""

import argparse
import platform
from contextlib import closing
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter_ns, time
from types import SimpleNamespace

from test_requested_profile import observation

from orch import evidence_collection as evidence
from orch import requested_evidence as requested
from orch.evidence_archive import Archive
from orch.evidence_cli import reconcile
from orch.store import Store


def summary(values):
    return [round(n / 1_000_000, 4) for n in (median(values), quantiles(values, n=10, method="inclusive")[8])]


def elapsed(fn, *args):
    start = perf_counter_ns()
    fn(*args)
    return perf_counter_ns() - start


def samples(fn, *args, n=5):
    return summary([elapsed(fn, *args) for _ in range(n)])


def measure(directory, sizes):
    output = {}
    with TemporaryDirectory(dir=directory) as temporary:
        root = Path(temporary)
        with (Archive(root / "run-archive", initialize="synthetic") as archive,
              Archive(root / "calibration-fixtures", initialize="observational") as calibration,
              Archive(root / "publication", initialize="synthetic") as publication,
              closing(Store(":memory:")) as store):
            backup = root / "runs.db"
            registered = evidence.marker
            lower = 0
            for size in sizes:
                times = []
                for index in range(lower, size):
                    rid = store.create_run("", ".", {"_evidence_collection": registered(archive)})
                    store.update_run(rid, status="failed", finished_at=time())
                    times.append(elapsed(evidence.capture, store, rid, archive))
                # Synthetic Phase 7B contract rows are confined to this temporary benchmark.
                subset = requested.artifact(observation(f"case-{i}", verdict=None) for i in range(lower, size))
                evidence.controlled(calibration, subset)
                with closing(Store(backup)) as on_disk:
                    store.conn.backup(on_disk.conn)
                args = SimpleNamespace(db=backup, after_run=0, limit=size, run_id=None, checkpoints=True)
                docs = list(evidence.observations(archive))[:100]
                prefix = size.to_bytes(4, "big").hex()
                output[str(size)] = {
                    "incremental_capture_per_run": summary(times),
                    "validation_per_document": summary([elapsed(evidence.validate, doc) for doc in docs]),
                    "deduplication_per_document": summary([
                        elapsed(archive.publish, f"run-{doc['id']}.json", doc) for doc in docs
                    ]),
                    "atomic_publication_per_document": summary([
                        elapsed(publication.publish, f"checkpoint-{prefix}-{doc['id']}.json", doc)
                        for doc in docs
                    ]),
                    "reconciliation_batch": samples(reconcile, archive, args),
                    "quality_report_batch": samples(lambda: evidence.quality(archive, time())),
                    "calibration_preparation_batch": samples(lambda: evidence.prepared(calibration)),
                }
                lower = size
    return output


if __name__ == "__main__":
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--max", type=int, choices=(10, 100, 1000, 10_000), default=10_000)
    args = parser.parse_args()
    print(json.dumps({"units": "ms", "columns": ["median", "p90"], "batch_samples": 5,
                      "python": platform.python_version(), "kernel": platform.release(),
                      "sizes": measure(args.directory, [n for n in (10, 100, 1000, 10_000) if n <= args.max])},
                     indent=2))
