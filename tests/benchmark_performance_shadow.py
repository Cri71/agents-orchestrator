"""Benchmark synthetic reviewed Shadow selections and real SQLite telemetry writes."""

import argparse
import json
import math
import resource
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from test_cold_start import BASE, HIGH, LOW, QUOTE, TASK
from test_materialised import document, freeze, generate, synthetic_ready
from test_performance_shadow import context, invocation, receipt
from test_requested_profile import observation

from orch import attestations, materialised
from orch.config import Config
from orch.eligibility import Requirement
from orch.performance_shadow import PerformanceShadow, Selection
from orch.profiles import AgentProfile
from orch.router import ShadowRouter, encode, replay_ranking
from orch.store import Store


def summarize(values):
    return [round(median(values), 3), round(sorted(values)[math.ceil(.9 * len(values)) - 1], 3)]


def elapsed(start):
    return (perf_counter_ns() - start) / 1000


def run(size, samples, directory):
    rows, bindings, _, snapshot = synthetic_ready()
    for row in rows:
        row["scope"]["workspace"] = "shared"
        row["attempts"][0]["cli_version"] = "9.8.7"
    frozen = freeze(*(document(row) for row in rows), *(
        document(observation(f"synthetic-{i}", reg=f"other-{i % 16}")) for i in range(size - len(rows))))
    doc = generate(frozen)
    trained = next(c for c in doc["readiness"]["profile_report"]["comparisons"]
                   if c["registry"] == snapshot.content_hash)
    review = materialised.review_binding(doc, trained["comparison_sha256"], "approve")
    path = directory / "synthetic-snapshot.json"
    review_path = directory / "synthetic-review.json"
    materialised.publish(path, doc)
    materialised.publish(review_path, review)
    selection = Selection(path, doc["sha256"], review_path, review["sha256"], "subscription", "balanced", bindings)
    del rows, frozen, doc
    load = []
    for _ in range(3):
        observer = PerformanceShadow(selection, "synthetic-benchmark")
        assert observer.status == "reviewed"
        load.append(observer.load_us)
    observer.invocation = invocation()
    attestations.shared_compatibility = receipt
    cfg = Config(router="shadow", performance_shadow=selection)
    on, off = ShadowRouter(snapshot, cfg), ShadowRouter(snapshot, replace(cfg, performance_shadow=None))
    on.performance = observer
    requirements = replace(BASE, workspace=Requirement("shared", "verified_environment"))
    result = {}
    with closing(Store(directory / "telemetry.db")) as store:
        run_id = store.create_run("synthetic", str(directory), {})
        for count in (2, 10, 50, 100):
            candidates = [LOW, HIGH, *(AgentProfile("codex", f"synthetic-{i}") for i in range(count - 2))]
            series = {k: [] for k in ("disabled_decision", "enabled_decision", "baseline_ranking", "lookup",
                                      "lookup_per_profile", "advisory_ranking", "encoding", "persistence",
                                      "incremental_decision")}
            for _ in range(samples):
                args = (candidates, TASK, None, context())
                kwargs = {"requirements": requirements, "estimates": QUOTE}
                start = perf_counter_ns()
                baseline = off.observe(*args, **kwargs)
                disabled = elapsed(start)
                start = perf_counter_ns()
                decision = on.observe(*args, **kwargs)
                enabled = elapsed(start)
                advice = decision["performance_shadow"]
                assert advice["result"]["status"] == "ready"
                assert baseline == {k: v for k, v in decision.items() if not k.startswith("performance_shadow")}
                start = perf_counter_ns()
                replay_ranking(baseline["candidates"], baseline["policy"])
                series["baseline_ranking"].append(elapsed(start))
                start = perf_counter_ns()
                payload = encode(decision)
                series["encoding"].append(elapsed(start))
                start = perf_counter_ns()
                store.start_attempt(run_id, None, "worker", "slot", "codex", LOW.model, LOW.effort,
                                    LOW.spec, decision_json=payload)
                series["persistence"].append(elapsed(start))
                lookup = advice["result"]["lookup_us"]
                series["lookup"].append(lookup)
                series["lookup_per_profile"].append(lookup / 2)
                series["advisory_ranking"].append(advice["result"]["ranking_us"])
                series["disabled_decision"].append(disabled)
                series["enabled_decision"].append(enabled)
                series["incremental_decision"].append(enabled - disabled)
            result[count] = {key: summarize(values) for key, values in series.items()}
    return {"observations": size, "snapshot_bytes": path.stat().st_size, "load_us": summarize(load),
            "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, "candidates": result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=int, choices=(100, 1000, 10000, 100000))
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(dir=args.directory, prefix="synthetic-shadow-") as work:
        print(json.dumps(run(args.observations, args.samples, Path(work)), sort_keys=True))
