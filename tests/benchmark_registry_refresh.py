"""Measure the offline registry refresh stages with synthetic catalogue sizes."""

import json
import tempfile
from copy import deepcopy
from pathlib import Path
from statistics import median
from time import perf_counter

from orch import registry
from orch.registry_collectors import openai_prices
from orch.registry_refresh import diff, publish


def measure(models, output):
    data = registry.load().as_dict()
    template = data["models"][0]
    data["models"] = rows = []
    header = (
        "Prices per 1M tokens.\n\n### Standard pricing data\n\n"
        "| Model | Input | Output | Cached input |\n| --- | --- | --- | --- |\n"
    )
    for number in range(models):
        model_id = f"gpt-synthetic-{number}"
        row = deepcopy(template)
        row["model_id"] = model_id
        rows.append(row)
    before = registry.parse(data)
    for row in rows:
        row["pricing"][0]["input"] = "5.5"
    markdown = header + "".join(f"| {row['model_id']} | $5.50 | $10 | $0.1 |\n" for row in rows)
    samples = []
    for attempt in range(7):
        start = perf_counter()
        openai_prices(markdown)
        parsed = perf_counter()
        candidate = registry.parse(data)
        validated = perf_counter()
        report = diff(before, candidate)
        compared = perf_counter()
        publish(output / f"{models}-{attempt}", candidate, {**report, "outcome": "success"})
        finished = perf_counter()
        samples.append((parsed - start, validated - parsed, compared - validated, finished - compared))
    stages = ("source_parse_ms", "validation_ms", "diff_ms", "publication_ms")
    return {"models": models, "median_of": 6, **{
        name: round(1000 * median(sample[index] for sample in samples[1:]), 2)
        for index, name in enumerate(stages)
    }}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="orch-registry-benchmark-") as folder:
        for count in (50, 250, 1000):
            print(json.dumps(measure(count, Path(folder))))
