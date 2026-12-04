"""Measure offline policy stages with frozen synthetic baseline decisions."""

import argparse
import atexit
import json
import math
from collections import defaultdict
from statistics import median
from time import perf_counter_ns

from fixture_environment import isolate_fixture_environment
from test_exploration import SAFETY, UID, baseline, config

from orch import exploration as policy
from orch.router import encode


def measure(size, repetitions):
    source = baseline(size)
    settings = config(source)
    times = defaultdict(list)

    def timed(stage, operation, *args, **kwargs):
        start = perf_counter_ns()
        result = operation(*args, **kwargs)
        times[stage].append((perf_counter_ns() - start) / 1000)
        return result

    for position in range(1, repetitions + 6):
        source["sequence_no"] = position
        frozen = timed("freeze", policy.freeze, source, execution_uid=UID, task_safety=SAFETY)
        pool = timed("filter", policy._filter, frozen, settings, ())
        distribution = timed("distribution", policy._distribution, pool, settings)
        key = policy._random_input(frozen["identity"], settings.seed)
        draw, selected = timed("sample", policy._sample, pool, distribution, key)
        record = timed("record", policy._assemble, frozen, settings, pool, distribution, key, draw,
                       selected, (), None, 0)
        payload = timed("serialise", encode, record)
        timed("replay", policy.replay, json.loads(payload))
        timed("total", policy.evaluate, source, settings, execution_uid=UID, task_safety=SAFETY)
    return {stage: {"median_us": median(values[5:]),
                    "p90_us": sorted(values[5:])[math.ceil(.90 * repetitions) - 1]}
            for stage, values in times.items()}


if __name__ == "__main__":
    isolate_fixture_environment(atexit.register)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, default=80)
    parser.add_argument("pools", nargs="*", type=int, default=[2, 10, 50, 100, 500])
    args = parser.parse_args()
    for size in args.pools:
        print(json.dumps({"candidates": size, **measure(size, args.repetitions)}), flush=True)
