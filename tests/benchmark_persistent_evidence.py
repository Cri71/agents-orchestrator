"""Measure validated archive-to-Store imports and offline evidence queries."""

import argparse
import json
import math
import platform
import sqlite3
import statistics
import tempfile
import time
from contextlib import closing
from pathlib import Path

from orch import evidence_collection as collection
from orch import evidence_db as evidence
from orch.calibration import canonical, digest
from orch.evidence_archive import Archive, sealed
from orch.store import Store, backup_database, connect_existing


def fixture(directory):
    with Archive(directory / "archive", initialize="synthetic") as archive, closing(Store(":memory:")) as store:
        run = store.create_run("fixture", "/", {"_evidence_collection": collection.marker(archive), "agents": 4},
                               created_at=1000, status="done", finished_at=1020, topology="fanout")
        for i in range(3):
            task = store.create_task(run, str(i), "fixture", "fixture", [], None,
                                     type="fix", difficulty="medium", size="m", status="done")
            attempt = store.start_attempt(run, task, "worker", "slot", "codex", model="example", effort="low",
                                          started_at=1010)
            store.finish_attempt(attempt, status="ok", finished_at=1011, wall_ms=1000,
                                 input_tokens=7200, output_tokens=1800, cache_read_tokens=1000, cost_usd=.12)
            store.update_task(task, accepted_attempt_id=attempt)
        return collection.project_run(store, run, archive.manifest["source"], "synthetic", 1021)


def publish(directory, template, start, stop):
    for i in range(start, stop):
        uid = digest(i)
        id_ = digest(["synthetic", template["source"], uid])
        attempt_profile = {"backend": "codex", "model": "example", "effort": ("low", "medium", "high")[i % 3]}
        attempts = [{**attempt, "requested": attempt_profile} for attempt in template["record"]["attempts"]]
        record = {**template["record"], "run_id": i + 1, "attempts": attempts}
        doc = sealed({**{k: v for k, v in template.items() if k != "sha256"}, "id": id_, "uid": uid,
                      "record": record, "available_at": 1021 + i})
        output = directory / f"run-{id_}.json"
        output.write_bytes(canonical(doc))
        output.chmod(0o600)
        if i % 4 == 0:
            label = collection.label_document(doc, {
                "verdict": "manual_pass", "artifact": digest(["artifact", i]), "protocol": digest("operator"),
                "evidence": digest(["proof", i]), "observed_at": 1021 + i, "available_at": 1022 + i,
                "functional_tests": False, "integrity": None,
            })
            output = directory / f"label-{id_}.json"
            output.write_bytes(canonical(label))
            output.chmod(0o600)


def timed(samples, key, fn):
    start = time.perf_counter()
    result = fn()
    samples.setdefault(key, []).append((time.perf_counter() - start) * 1000)
    return result


def check_import(result, new, duplicate, new_labels, duplicate_labels):
    assert result["status"] == "committed", result
    assert result["observations"] == {"new": new, "duplicate": duplicate}
    assert result["labels"] == {"new": new_labels, "duplicate": duplicate_labels}


def sample(directory, size, repeats, baseline):
    directory.mkdir(mode=0o700)
    template = fixture(directory)
    archive = directory / "archive"
    publish(archive, template, 0, size)
    samples, plans = {}, {}
    paths = []
    for repeat in range(repeats):
        path = directory / f"{repeat}.db"
        paths.append(path)
        with closing(connect_existing(baseline, read_only=True)) as src:
            backup_database(src, path)
        timed(samples, "migration_ms", lambda path=path: Store(path, existing_only=True).close())
        first = timed(samples, "initial_ms", lambda path=path: evidence.import_evidence(path, archive))
        check_import(first, size, 0, math.ceil(size / 4), 0)
        repeat_result = timed(samples, "duplicate_ms", lambda path=path: evidence.import_evidence(path, archive))
        check_import(repeat_result, 0, size, 0, math.ceil(size / 4))
        with closing(connect_existing(path, read_only=True)) as conn:
            scope = {"backend": "codex", "model": "example", "effort": "low"}
            queries = {
                "identity_ms": lambda: evidence.query(conn, filters={"id": digest(["synthetic", template["source"],
                                                                                    digest(0)])}),
                "profile_ms": lambda scope=scope: evidence.query(conn, filters=scope),
                "window_ms": lambda: evidence.query(conn, since=1021 + size // 2, until=1021 + size // 2 + 100),
                "label_ms": lambda: evidence.labels(conn, digest(["synthetic", template["source"], digest(0)])),
            }
            for name, query in queries.items():
                for _ in range(31):
                    assert timed(samples, name, query)
                if name not in plans:
                    sql = []
                    conn.set_trace_callback(sql.append)
                    query()
                    conn.set_trace_callback(None)
                    plans[name] = [tuple(p)[-1] for stmt in sql if stmt.lstrip().upper().startswith("SELECT")
                                   for p in conn.execute("EXPLAIN QUERY PLAN " + stmt)]
            def prepare():
                # Synthetic input exercises full validation and coverage without becoming calibration evidence.
                return collection.quality_pairs(evidence.pairs(conn), 1022 + size)
            assert timed(samples, "report_inputs_and_quality_ms", prepare)["observations"] == size
            assert collection.prepare_pairs(evidence.pairs(conn))["rows"] == []
            try:
                index_bytes = conn.execute(
                    "SELECT sum(pgsize) FROM dbstat WHERE name LIKE 'idx_evidence_%' "
                    "OR name LIKE 'sqlite_autoindex_evidence_%'"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                index_bytes = None
        samples.setdefault("base_database_bytes", []).append(path.stat().st_size)
        if index_bytes is not None:
            samples.setdefault("index_bytes", []).append(index_bytes)
    increment = max(1, size // 100)
    # An incremental archive contains only newly published evidence, in the same namespace.
    delta = directory / "delta"
    delta.mkdir(mode=0o700)
    manifest = delta / "archive.json"
    manifest.write_bytes((archive / "archive.json").read_bytes())
    manifest.chmod(0o600)
    publish(delta, template, size, size + increment)
    for path in paths:
        result = timed(samples, "incremental_ms", lambda path=path: evidence.import_evidence(path, delta))
        check_import(result, increment, 0, math.ceil((size + increment) / 4) - math.ceil(size / 4), 0)
    return {"size": size, "increment": increment, "label_fraction": .25, "plans": plans, "results": {
        k: {"median": statistics.median(v), "p90": sorted(v)[math.ceil(.9 * len(v)) - 1]} for k, v in samples.items()
    }}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 10_000, 100_000])
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(dir=args.directory, prefix="persistent-evidence-"))
    # Build an actual v4 Store through its original chain, for repeatable migration samples.
    from orch import store

    current = store.SCHEMA_VERSION
    try:
        store.SCHEMA_VERSION = 4
        with closing(Store(root / "v4.db")) as base:
            base.create_run("fixture", "/", {})
    finally:
        store.SCHEMA_VERSION = current
    print(json.dumps({"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                      "platform": platform.platform(), "repeats": args.repeats}), flush=True)
    for size in args.sizes:
        result = sample(root / str(size), size, args.repeats, root / "v4.db")
        print(json.dumps(result, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
