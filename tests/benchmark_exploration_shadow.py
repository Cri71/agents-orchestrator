"""Measure warm Phase 9B observation and SQLite telemetry on disposable routing decisions."""

import argparse
import atexit
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from benchmark_performance_shadow import summarize
from fixture_environment import isolate_fixture_environment
from pytest import MonkeyPatch
from test_exploration import SAFETY, UID, baseline, config
from test_exploration_shadow import GOAL, PLAN
from test_performance_shadow import (
    BASE,
    HIGH,
    LOW,
    QUOTE,
    TASK,
    configured,
    context,
    fixture,
)

from orch import exploration_shadow
from orch.config import Config
from orch.eligibility import Requirement
from orch.planner import parse_plan
from orch.profiles import AgentProfile
from orch.router import ShadowRouter, encode
from orch.store import Store
from orch.supervisor import Supervisor


def time_us(operation):
    start = perf_counter_ns()
    result = operation()
    return result, (perf_counter_ns() - start) / 1000


def run(directory, pools, repetitions, monkeypatch):
    snapshot, selection, _ = fixture(directory)
    cfg = Config(cwd=directory, router="shadow")
    perf = configured(cfg, snapshot, selection, monkeypatch)
    plain = ShadowRouter(snapshot, cfg)
    task = parse_plan(PLAN, 20)[0]
    safety = {exploration_shadow.task_binding(GOAL, task, directory): SAFETY}
    req = replace(BASE, workspace=Requirement("shared", "verified_environment"))
    with closing(Store(directory / "routing.db")) as store:
        supervisor = Supervisor(cfg, store)
        for size in pools:
            rules = baseline(size)
            rules_policy = exploration_shadow.Selection(config(rules), safety)
            selected = AgentProfile(**rules["recommendation"])
            shadow_policy = exploration_shadow.Selection(replace(rules_policy.policy,
                                                                 allow_profiles=(LOW.spec, HIGH.spec)), safety)
            run_id = store.create_run(GOAL, str(directory), {})
            task_id = store.create_task(run_id, task.key, task.title, task.prompt, [], None)
            profiles = [LOW, HIGH, *(AgentProfile("codex", f"fixture-{i}") for i in range(size - 2))]
            times = defaultdict(list)

            def record(route, policy, profile, uid, run_id=run_id, task_id=task_id):
                payload, serialise = time_us(lambda: encode(route))

                def observe(base, identity, attempt):
                    return exploration_shadow.observe(base, identity, attempt, selection=policy, uid=uid,
                                                      goal=GOAL, task=task, cwd=directory, profile=profile, attempt_no=1)

                def persist():
                    args = (run_id, task_id, "worker", "fixture", profile.backend, profile.model, profile.effort)
                    if policy is None:
                        return store.start_attempt(*args, attempt_no=1, decision_json=payload)
                    observation = {"decision_observer": observe} if policy else {}
                    return supervisor._write_observed_route(store.start_attempt, args, payload, observation,
                                                            attempt_no=1)

                attempt, storage = time_us(persist)
                if policy:
                    decision_id = store.conn.execute("SELECT routing_decision_id FROM attempts WHERE id=?",
                                                     (attempt,)).fetchone()[0]
                    decision = store.routing_decision(decision_id)
                    assert decision["exploration_shadow"]["status"] == "recorded"
                return serialise + storage, storage

            def shadow(router, profiles=profiles):
                return router.observe(profiles, TASK, None, context(), requirements=req, estimates=QUOTE)

            for iteration in range(repetitions + 5):
                off_rules, plain_write = record(rules, None, selected, UID)
                disabled_rules, _ = record(rules, False, selected, UID)
                on_rules, observer_write = record(rules, rules_policy, selected, UID)
                normal, baseline_us = time_us(lambda: shadow(plain))
                performance, perf_us = time_us(lambda: shadow(perf))
                assert performance["performance_shadow"]["result"]["status"] == "ready"
                off_shadow, _ = record(normal, None, HIGH, UID)
                exploration, _ = record(normal, shadow_policy, HIGH, UID)
                performance_only, _ = record(performance, None, HIGH, perf.performance.run_uid)
                both, _ = record(performance, shadow_policy, HIGH, perf.performance.run_uid)
                if iteration >= 5:
                    for name, value in {
                        "rules_disabled_write": plain_write,
                        "rules_disabled_incremental": disabled_rules - off_rules,
                        "rules_enabled_write_and_observe": observer_write,
                        "rules_incremental_observation": on_rules - off_rules,
                        "shadow_disabled_total": baseline_us + off_shadow,
                        "shadow_exploration_incremental": exploration - off_shadow,
                        "shadow_performance_incremental": perf_us + performance_only - baseline_us - off_shadow,
                        "shadow_combined_incremental": perf_us + both - baseline_us - off_shadow,
                        "shadow_exploration_over_performance": both - performance_only,
                    }.items():
                        times[name].append(value)

            def concurrent(sequence, rules=rules, rules_policy=rules_policy, selected=selected):
                identity = {**{key: rules[key] for key in exploration_shadow.exploration.IDENTITY_KEYS},
                            "id": sequence + 1, "sequence_no": sequence + 1}
                payload, duration = time_us(lambda: exploration_shadow.observe(
                    rules, identity, sequence + 1, selection=rules_policy, uid=UID,
                    goal=GOAL, task=task, cwd=directory, profile=selected, attempt_no=1))
                advice = json.loads(payload)["exploration_shadow"]
                return duration, advice["proposal"]["randomisation"]["input_sha256"]

            with ThreadPoolExecutor(max_workers=4) as threads:
                results = list(threads.map(concurrent, range(repetitions)))
            assert len({key for _, key in results}) == repetitions
            times["rules_concurrent_observer"] = [time for time, _ in results]
            yield {"candidates": size, "median_p90_us": {k: summarize(v) for k, v in times.items()}}


if __name__ == "__main__":
    isolate_fixture_environment(atexit.register)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, default=30)
    parser.add_argument("pools", nargs="*", type=int, default=[2, 10, 50, 100, 500])
    args = parser.parse_args()
    with TemporaryDirectory(prefix="orch-exploration-shadow-") as work, MonkeyPatch.context() as patch:
        for measurement in run(Path(work), args.pools, args.repetitions, patch):
            print(json.dumps(measurement), flush=True)
