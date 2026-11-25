"""Benchmark evidence capture on disposable, synthetic Schema v4 snapshots."""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from benchmark_adaptive import timing
from test_adaptive_router import (
    END,
    A,
    append_benchmark,
    observe,
    routing_config,
    write_artifact,
)
from test_prospective_capture import _assign
from test_prospective_routing import freeze_trial, spec_for

from orch.prospective import open_archive
from orch.prospective_capture import capture, readiness
from orch.store import Store


def benchmark(directory, families):
    package = write_artifact(directory)
    snapshot, catalog, _, _, _ = package
    protocol = freeze_trial(package, spec_for(package, families))
    decision = observe(package)
    path = directory / "capture-fixture.db"
    config = routing_config(catalog)
    entries = []
    with closing(Store(path)) as writer:
        bench = writer.create_bench(suite="synthetic", orch_commit="fixture-revision",
                                    created_at=END, prompts_hash="fixture-rubric")
        for case in protocol["schedule"]:
            for arm in case["order"]:
                index = len(entries)
                run_id = append_benchmark(writer, snapshot, config, bench, END + 100 + 20 * index,
                                          "capture", index, A, True, decision=decision)
                entries.append((case["family_sha256"], arm, run_id))
    manifest = _assign(protocol, entries)

    def from_archive():
        with open_archive(path) as reader:
            return capture(reader, protocol, manifest)

    with open_archive(path) as reader:
        assert capture(reader, protocol, manifest)["coverage"] == {"recorded": len(entries)}
        return {"families": families, "runs": len(entries),
                "readiness": timing(lambda: readiness(protocol), 31),
                "capture_and_hash": timing(lambda: capture(reader, protocol, manifest), 11),
                "capture_with_private_archive_copy": timing(from_archive, 11)}


if __name__ == "__main__":
    with TemporaryDirectory(prefix="orch-synthetic-capture-") as temp:
        for size in (4, 64):
            root = Path(temp) / str(size)
            root.mkdir()
            print(json.dumps(benchmark(root, size)), flush=True)
