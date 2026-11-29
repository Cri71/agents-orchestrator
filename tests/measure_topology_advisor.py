"""Measure the local topology advisor with synthetic Planner-shaped inputs."""

import argparse
import json
import platform
from contextlib import closing
from itertools import cycle
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from orch.cold_start import assess, task_features
from orch.config import Config
from orch.planner import PlannedTask
from orch.router import _digest, encode
from orch.store import Store
from orch.topology_advisor import (
    Admission,
    TopologyLimits,
    TopologyPolicy,
    choose,
    dependency_structure,
    eligible_candidates,
    planned_nodes,
    shadow_advice,
)


def summary(values):
    return [round(value / 1000, 2) for value in (median(values), quantiles(values, n=10, method="inclusive")[8])]


def measure(call, samples):
    times = []
    for i in range(samples + 15):
        start = perf_counter_ns()
        call()
        if i >= 15:
            times.append(perf_counter_ns() - start)
    return summary(times)


def timed_case(size, shape, samples, directory):
    plan = [PlannedTask(str(i), "", "", files=[f"file-{i}.py"],
                        depends_on=([str(i - 1)] if shape == "deep" and i else
                                    [str(i - 3)] if shape == "mixed" and i >= 3 and i % 4 else [])) for i in range(size)]
    policy = TopologyPolicy()
    cfg = Config(agents=10, max_tasks=1000, topology_advice=policy)
    limits = TopologyLimits("fanout", 10, "worktree", max_tasks=1000)
    admission = Admission(10, reviewer=True, reference="a" * 64, topologies=("fanout",),
                          workspace="worktree", permission="edit-sandbox")
    facts = task_features({})
    assessment = assess(facts)
    nodes = planned_nodes(plan)
    structure = dependency_structure(nodes)
    candidates = eligible_candidates("post_plan", limits, admission, structure, "unknown")
    advice = shadow_advice(cfg, "worktree", "post_plan", plan)

    def snapshot(advice):
        return {"advice": advice, "sha256": _digest(advice)}

    payload = snapshot(advice)
    writes = cycle(encode({"sample": sample, "topology_advice": {"post_plan": payload}}) for sample in (0, 1))
    with TemporaryDirectory(dir=directory) as root, closing(Store(Path(root) / "run.db")) as store:
        run = store.create_run("", root, {})
        stages = {
            "feature_extraction_and_plan_freeze": measure(lambda: (task_features({}), planned_nodes(plan)), samples),
            "dependency_analysis": measure(lambda: dependency_structure(nodes), samples),
            "eligibility_and_concurrency": measure(
                lambda: eligible_candidates("post_plan", limits, admission, structure, "unknown"), samples),
            "topology_ranking": measure(
                lambda: choose("post_plan", assessment, facts, policy, structure, candidates), samples),
            "decision_encoding_and_digest": measure(lambda: encode(snapshot(advice)), samples),
            "config_persistence": measure(lambda: store.update_run(run, config_json=next(writes)), samples),
        }

        def baseline(sample):
            store.update_run(run, config_json=encode({"sample": sample}))

        def observed(sample):
            saved = {}
            for stage, tasks in (("pre_plan", None), ("post_plan", plan)):
                saved[stage] = snapshot(shadow_advice(cfg, "worktree", stage, tasks))
            store.update_run(run, config_json=encode({"sample": sample, "topology_advice": saved}))

        timings = [[], []]
        differences = []
        for i in range(samples + 15):
            row = [0, 0]
            for index in ((0, 1) if i % 2 == 0 else (1, 0)):
                start = perf_counter_ns()
                (baseline, observed)[index](i)
                row[index] = perf_counter_ns() - start
            if i >= 15:
                for output, value in zip(timings, row):
                    output.append(value)
                differences.append(row[1] - row[0])
        stages.update(baseline_write=summary(timings[0]), end_to_end_shadow=summary(timings[1]),
                      paired_shadow_delta=summary(differences))
    return stages


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    if args.samples < 10:
        parser.error("at least ten samples are required")
    print(json.dumps({
        "units": "microseconds", "columns": ["median", "p90"], "samples": args.samples,
        "python": platform.python_version(), "kernel": platform.release(), "machine": platform.machine(),
        "cases": {f"{shape}-{size}": timed_case(size, shape, args.samples, args.directory)
                  for shape in ("wide", "deep", "mixed") for size in (1, 10, 50, 100, 1000)},
    }, indent=2))
