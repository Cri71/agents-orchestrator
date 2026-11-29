"""Offline microbenchmark. Run directly from a development checkout."""

import argparse
import json
import platform
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from test_cold_start import BASE, CONTEXT, HIGH, LOW, TASK, catalog

from orch import registry
from orch.cold_start import DEFAULT, _preferred, advise, assess, task_features
from orch.config import Config
from orch.eligibility import Environment, LocalEvidence, LocalScope
from orch.router import ShadowRouter, encode, replay_ranking
from orch.store import Store


def measure(call, count):
    values = []
    for index in range(20 + count):
        start = perf_counter_ns()
        call()
        if index >= 20:
            values.append(perf_counter_ns() - start)
    return summary(values)


def summary(values):
    return [round(value / 1000, 2) for value in (median(values), quantiles(values, n=10, method="inclusive")[8])]


def candidates(count):
    data = catalog().as_dict()
    template = data["models"][0]
    scope = LocalScope("codex", "benchmark", "test", "edit-sandbox", "worktree")
    models, profiles, evidence = [], [], []
    for index in range(count // 2):
        name = f"{HIGH.model}-fixture-{index:03}"
        models.append({**template, "model_id": name, "version": name})
        profiles.extend(replace(profile, model=name) for profile in (HIGH, LOW))
        evidence.append(LocalEvidence(("openai", name, name), scope, 100, "fixture",
                                      available=True, efforts=("high", "low")))
    data["models"] = models
    env = Environment(10, scope, scope.cli_version, scope.permission, scope.workspace, evidence=tuple(evidence))
    return registry.parse(data), profiles, {"codex": env}


def run(size, repetitions, directory):
    snapshot, profiles, env = candidates(size)
    cfg = Config(router="shadow")
    routers = [ShadowRouter(snapshot, value) for value in (cfg, replace(cfg, cold_start=DEFAULT))]

    def observe(router):
        return router.observe(profiles, TASK, None, CONTEXT, requirements=BASE, environments=env)

    base, advisory = (observe(router) for router in routers)
    assert len(base["ranking"]["ordered"]) == size
    features = task_features(base["context"], TASK)
    assessment = assess(features)
    baseline = replay_ranking(base["candidates"], base["policy"])
    payloads = [encode(record) for record in (base, advisory)]
    with TemporaryDirectory(dir=directory) as temporary, closing(Store(Path(temporary) / "run.db")) as store:
        ids = [store.create_run("", temporary, {}) for _ in routers]

        def persist(index, payload):
            return store.record_abstention(ids[index], None, "worker", payload)

        timings = {
            "extract": measure(lambda: task_features(base["context"], TASK), repetitions),
            "assess": measure(lambda: assess(features), repetitions),
            "prior_check": measure(lambda: _preferred(snapshot, baseline, assessment, features, DEFAULT,
                                                       base["context"]["requirements"]), repetitions),
            "rank": measure(lambda: replay_ranking(base["candidates"], base["policy"]), repetitions),
            "offline_advice": measure(lambda: advise(base, snapshot, DEFAULT, features), repetitions),
            "encode_baseline": measure(lambda: encode(base), repetitions),
            "encode_advisory": measure(lambda: encode(advisory), repetitions),
            "persist_baseline": measure(lambda: persist(0, payloads[0]), repetitions),
            "persist_advisory": measure(lambda: persist(1, payloads[1]), repetitions),
        }
        observed, deltas = [[], []], []
        for trial in range(20 + repetitions):
            order = (0, 1) if trial % 2 == 0 else (1, 0)
            row = [0, 0]
            for index in order:
                start = perf_counter_ns()
                persist(index, encode(observe(routers[index])))
                row[index] = perf_counter_ns() - start
            if trial >= 20:
                for values, duration in zip(observed, row):
                    values.append(duration)
                deltas.append(row[1] - row[0])
        timings.update(end_to_end_baseline=summary(observed[0]), end_to_end_advisory=summary(observed[1]),
                       paired_end_to_end_delta=summary(deltas))
    return {"timing": timings, "encoded_bytes": [len(value.encode()) for value in payloads]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=200, choices=range(20, 1001), metavar="20–1000")
    args = parser.parse_args()
    print(json.dumps({"units": "microseconds", "columns": ["median", "p90"], "samples": args.samples,
                      "python": platform.python_version(), "kernel": platform.release(), "machine": platform.machine(),
                      "candidate_counts": {size: run(size, args.samples, args.directory)
                                           for size in (2, 10, 50, 100)}}, indent=2))
