"""Disposable CPU and SQLite timings for the live selection handoff."""

import argparse
import atexit
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from fixture_environment import isolate_fixture_environment
from test_exploration import SAFETY, UID, baseline, config

from orch import exploration, exploration_live, exploration_shadow
from orch.router import _digest, encode
from orch.store import Store


def run(directory, size, repetitions):
    project = directory / f"project-{size}"
    project.mkdir()
    for index in range(16):
        (project / f"fixture-{index}.py").write_text("value = 1\n" * 64)
    decision = baseline(size)
    decision["context"]["review_attestations"] = {}
    policy = config(decision, .10)
    safety = {"a" * 64: SAFETY}
    selection = exploration_live.Selection(exploration_shadow.Selection(policy, safety), "b" * 64,
                                          4_000_000_000, 100, 1000)
    state = {"assignments": 0, "reserved_usd": "0", "suppression": None, "generation": 1, "attempt_no": 1}
    series = defaultdict(list)

    def measure(name, operation, *args, **kwargs):
        start = perf_counter_ns()
        output = operation(*args, **kwargs)
        series[name].append((perf_counter_ns() - start) / 1000)
        return output

    with closing(Store(directory / f"pool-{size}.db")) as store:
        run_id = store.create_run("fixture", str(directory), {})
        task = store.create_task(run_id, "t1", "Fixture", "Synthetic", [], None)
        baseline_profile = decision["recommendation"]
        payload = encode(decision)

        def selection_for(identity):
            return exploration_live.assign(decision, identity, selection=selection, uid=UID,
                                           binding="a" * 64, safety=SAFETY, state=state)

        for index in range(repetitions + 3):
            identity = {"run_id": run_id, "task_id": task, "role": "worker",
                        "id": index + 1, "sequence_no": index + 1, "created_at": 100}
            frozen = measure("freeze", exploration.freeze, {**decision, **identity}, execution_uid=UID,
                             task_safety=SAFETY, shadow=True)
            pool, dist = measure("eligibility_and_probability", exploration_live.distribution, frozen, policy,
                                 selection.protocol(), state)
            measure("sample", exploration._sample, pool, dist,
                    exploration._random_input(frozen["identity"], policy.seed))
            measure("disabled_attempt", store.start_attempt, run_id, task, "worker", "slot",
                    **baseline_profile, decision_json=payload)
            start = perf_counter_ns()
            workspace = measure("workspace_binding", exploration_live.workspace_snapshot, project, None)

            route = {}

            def build(identity, route=route):
                assignment = selection_for(identity)
                assignment["ordinary_store"] = store.live_claim_uses_standard_writes()
                assignment["support_slots"] = {
                    p: "slot" if p == assignment["selected_profile"] else p
                    for p, mass in assignment["distribution"]["probabilities"].items() if mass != "0"
                }
                profile = exploration_live.candidates(decision)[assignment["selected_profile"]]["profile"]
                route.update(decision, exploration_live=assignment, exploration_live_sha256=_digest(assignment),
                             selection={"profile": profile, "slot": "slot"})
                return measure("serialisation", encode, route)

            claim = measure("claim_including_persistence", store.record_live_claim, run_id, task, build)
            attempt = measure("attempt_link", store.start_attempt, run_id, task, "worker", "slot",
                              **route["selection"]["profile"], decision_id=claim)
            unchanged = measure("workspace_revalidation", exploration_live.workspace_snapshot, project, None) == workspace
            status = measure("frozen_revalidation", exploration_live.authorisation, route, decision,
                             same_scope=True, owns_reservation=True,
                             stationary=store.live_claim_uses_standard_writes(), approved=unchanged)
            measure("authorization_write", store.authorise_live_claim, claim, attempt,
                    route["exploration_live_sha256"], status, "fixture", [])
            series["live_total"].append((perf_counter_ns() - start) / 1000)

        def concurrent(index):
            return selection_for({"run_id": run_id, "task_id": task, "role": "worker",
                                  "id": index + 1, "sequence_no": index + 1, "created_at": 100})

        start = perf_counter_ns()
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(concurrent, range(repetitions)))
        assert len({r["randomisation"]["input_sha256"] for r in results}) == repetitions
        rate = repetitions * 1e9 / (perf_counter_ns() - start)
    return {"candidates": size, "concurrent_evaluations_per_second": round(rate, 2),
            "median_p90_us": {stage: [round(median(values[3:]), 3),
                                     round(quantiles(values[3:], n=10, method="inclusive")[-1], 3)]
                              for stage, values in series.items()}}


if __name__ == "__main__":
    isolate_fixture_environment(atexit.register)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, default=30)
    parser.add_argument("pools", nargs="*", type=int, default=[2, 10, 50, 100, 500])
    args = parser.parse_args()
    with TemporaryDirectory(prefix="orch-benchmark-live-") as root:
        for size in args.pools:
            print(json.dumps(run(Path(root), size, args.repetitions)), flush=True)
