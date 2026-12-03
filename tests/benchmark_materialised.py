"""Call-free scaling benchmark. Run one size per process for comparable peak RSS."""

import argparse
import json
import math
import resource
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from statistics import median
from tempfile import TemporaryDirectory

from test_materialised import CUTOFF, END, IMPLEMENTATION, document, synthetic_ready
from test_requested_profile import observation

from orch import evidence_db, materialised
from orch.cold_start import task_features
from orch.router import replay_ranking
from orch.store import Store, connect_existing


def benchmark(size, samples, directory):
    ready, bindings, record, _ = synthetic_ready()
    timings = defaultdict(list)

    def timed(key, operation, *args, **kwargs):
        start = time.perf_counter_ns()
        result = operation(*args, **kwargs)
        timings[key].append((time.perf_counter_ns() - start) / 1e6)
        return result

    def supply():
        for i in range(size):
            if i < len(ready):
                row = ready[i]
            else:
                row = observation(f"bench-{i}", effort="high" if i % 2 else "low",
                                  family=f"bench-{i // 2}", start=1000 if i % 4 < 2 else 2300,
                                  reg=f"secondary-stratum-{(i // 4) % 16}")
            doc, labels = document(row)
            yield doc, doc["source"]
            for label in labels:
                yield label, doc["source"]

    database = directory / "evidence.db"
    Store(database).close()
    imported = evidence_db.import_records(database, database, supply)
    assert imported["committed"] == {"observations": size, "labels": size}, imported
    with closing(connect_existing(database, read_only=True)) as conn:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + evidence_db.VALIDATED_RECORDS_SQL)]
    baseline = replay_ranking(record["candidates"], record["policy"])
    task = task_features(record["context"])
    for i in range(samples):
        frozen = timed("prepare", materialised.prepare, database, END)
        doc = timed("calibrate_and_materialise", materialised.generate, frozen,
                    implementation=IMPLEMENTATION, cutoff=CUTOFF, until=END)
        payload = timed("encode", materialised.encode, doc)
        size_bytes = len(payload)
        del payload, frozen
        path = directory / f"performance-{i}.json"
        timed("encode_and_publish", materialised.publish, path, doc)
        ref = doc["sha256"]
        comparison = next(c for c in doc["readiness"]["profile_report"]["comparisons"]
                          if c["registry"] == record["registry_hash"])
        review = materialised.review_binding(doc, comparison["comparison_sha256"], "approve")
        del doc
        lookup = timed("validate_and_load", materialised.MaterialisedLookup, path, ref, bindings,
                       review=review, trusted_review=review["sha256"])
        assert timed("first_indexed_lookup", lookup.lookup, record, task, baseline).status == "ready"
        for _ in range(1000):
            assert timed("repeated_indexed_lookup", lookup.lookup, record, task, baseline).status == "ready"
        del lookup
        path.unlink()
    return {"observations": size, "samples": samples,
            "median_p90_ms": {k: [round(median(v), 6), round(sorted(v)[math.ceil(.9 * len(v)) - 1], 6)]
                              for k, v in timings.items()},
            "prepare_query_plan": plan, "lookup_index": "comparison SHA-256 dictionary key",
            "sqlite_version": sqlite3.sqlite_version, "database_bytes": database.stat().st_size,
            "snapshot_bytes": size_bytes, "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}


if __name__ == "__main__":
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("size", type=int, choices=(100, 1000, 10_000, 100_000))
    parser.add_argument("--samples", type=int, choices=range(1, 101), default=3)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(dir=args.directory, prefix="performance-benchmark-") as directory:
        print(json.dumps(benchmark(args.size, args.samples, Path(directory)), sort_keys=True))
