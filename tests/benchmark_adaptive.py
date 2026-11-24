"""Measure Phase 4C with disposable synthetic records and no executable agents."""

import argparse
import copy
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from test_adaptive_router import (
    CUTOFF,
    END,
    A,
    B,
    append_benchmark,
    observe,
    routing_config,
    write_artifact,
)

from orch.adaptive import load_frozen, match, rank
from orch.adaptive_evaluation import evaluate
from orch.calibration import digest
from orch.calibration_artifact import load, save
from orch.router import ShadowRouter, encode, replay_ranking
from orch.store import Store


def expanded_artifact(original, output, extra_protocols):
    artifact = load(original)
    analysis = artifact["analysis"]
    cohorts = dict(analysis["cohorts"])
    pair, = analysis["comparisons"]
    for i in range(extra_protocols):
        keys = {}
        for key, cohort in cohorts.items():
            clone = copy.deepcopy(cohort)
            clone["dimensions"]["verification_protocol"] = digest(["synthetic-extra-protocol", i])
            keys[key] = digest(clone["dimensions"])
            analysis["cohorts"][keys[key]] = clone
        analysis["comparisons"].append({**pair, **{side: keys[pair[side]] for side in ("left_cohort", "right_cohort")}})
    artifact["analysis_sha256"] = digest({key: value for key, value in artifact.items()
                                          if key not in ("analysis_sha256", "created_at")})
    save(output, artifact)


def timing(fn, samples):
    values = []
    for _ in range(samples):
        before = perf_counter()
        fn()
        values.append((perf_counter() - before) * 1000)
    values.sort()
    return {f"p{p}": round(values[math.ceil(p / 100 * samples) - 1], 3) for p in (50, 90)}


def benchmark(directory, *, extra_protocols, n_runs, samples):
    snapshot, catalog, source, path, protocol = write_artifact(directory)
    if extra_protocols:
        larger = directory / "expanded.json"
        expanded_artifact(path, larger, extra_protocols)
        path = larger
    package = snapshot, catalog, source, path, protocol
    cfg = routing_config(catalog)
    observer = ShadowRouter(snapshot, routing_config(catalog, calibration_path=path, adaptive_protocol=protocol))
    rules = ShadowRouter(snapshot, cfg)
    v3, v4 = (observe(package, router=router) for router in (rules, observer))
    assert v4["adaptive_ranking"]["status"] == "adaptive_supported"
    baseline = replay_ranking(v4["candidates"], v4["policy"])
    store = Store(directory / "evaluation.db")
    try:
        bench = store.create_bench(suite="synthetic", orch_commit="fixture-revision",
                                   created_at=END, prompts_hash="fixture-rubric")
        for i in range(n_runs):
            start = END + 20 * i + 1
            decision = {**v4, "context": {**v4["context"], "evaluated_at": start + 2}}
            append_benchmark(store, snapshot, cfg, bench, start, "new", i, (A, B)[i % 2], i % 4 > 0,
                             decision=decision)
        persist_run = store.create_run("synthetic", "", {}, created_at=CUTOFF)

        def persist(payload):
            store.start_attempt(persist_run, None, "worker", "synthetic", "claude",
                                decision_json=payload)

        v3_payload, v4_payload = encode(v3), encode(v4)
        readonly = Store(directory / "evaluation.db", read_only=True)
        try:
            return {
                "cohorts": 2 * (extra_protocols + 1), "evaluation_runs": n_runs, "artifact_bytes": path.stat().st_size,
                "load_validate": timing(lambda: load_frozen(path, snapshot), samples),
                "match_two": timing(lambda: [match(observer.frozen, v4["policy"]["adaptive"], candidate, v4["context"])
                                             for candidate in v4["candidates"]], samples),
                "rank_two": timing(lambda: rank(v4["candidates"], v4["policy"]["adaptive"], baseline), samples),
                "persist_v3": timing(lambda: persist(v3_payload), samples),
                "persist_v4": timing(lambda: persist(v4_payload), samples),
                "observe_encode_persist_v3": timing(lambda: persist(encode(observe(package, router=rules))), samples),
                "observe_encode_persist_v4": timing(lambda: persist(encode(observe(package, router=observer))), samples),
                "offline_evaluate": timing(lambda: evaluate(readonly, path, snapshot, protocol=protocol,
                                                            until=END + 20 * n_runs + 10, fixed=A,
                                                            data_kind="synthetic"), min(samples, 9)),
            }
        finally:
            readonly.close()
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", default=11, type=int)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    with TemporaryDirectory(prefix="orch-adaptive-benchmark-") as temp:
        for protocols, runs in ((0, 24), (127, 480)):
            directory = Path(temp) / str(runs)
            directory.mkdir()
            print(json.dumps(benchmark(directory, extra_protocols=protocols, n_runs=runs,
                                       samples=args.samples)), flush=True)
