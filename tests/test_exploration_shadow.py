import asyncio
import json
import time
from contextlib import closing
from dataclasses import asdict, replace
from fractions import Fraction
from types import SimpleNamespace

import pytest
from test_exploration import SAFETY, baseline
from test_live_routing import enroll, live  # noqa: F401 - fixture
from test_shadow_router import A, B

from orch import (
    evidence_collection,
    evidence_ingestion,
    exploration,
    exploration_shadow,
    supervisor,
)
from orch.agents import AgentResult
from orch.calibration import digest
from orch.cli import main
from orch.evidence_archive import Archive
from orch.evidence_db import validated_records
from orch.exploration import Config
from orch.exploration_report import report
from orch.export import rows
from orch.planner import parse_plan
from orch.profiles import AgentProfile
from orch.router import _digest, encode
from orch.store import Store

GOAL = "Disposable exploration demonstration"
PLAN = json.dumps({"tasks": [
    {"id": "t1", "prompt": "first", "type": "fix", "size": "s", "difficulty": "easy"},
    {"id": "t2", "prompt": "independent", "type": "docs", "size": "s", "difficulty": "easy"},
    {"id": "t3", "prompt": "dependent", "depends_on": ["t1", "t2"], "type": "fix", "size": "s",
     "difficulty": "easy"},
]})


def settings(epsilon, cwd, safety=SAFETY, seed=42):
    reviews = {exploration_shadow.task_binding(GOAL, task, cwd): safety for task in parse_plan(PLAN, 20)}
    return exploration_shadow.Selection(Config(enabled=True, epsilon=epsilon, seed=seed,
                                               allow_profiles=(A.spec, B.spec)), reviews)


def selected(store, run_id):
    return [store.routing_decision(a["routing_decision_id"]) for a in store.attempts(run_id)]


@pytest.mark.parametrize("epsilon", [0, .05, .10, .20])
async def test_rules_dag_retries_exact_distribution_and_execution_parity(
        live, monkeypatch, tmp_path, capsys, epsilon):  # noqa: F811
    cfg, _, _ = live
    await enroll(live)
    now = time.time()
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(time=lambda: now, strftime=time.strftime))
    monkeypatch.setattr(evidence_collection, "uuid4", lambda: SimpleNamespace(hex="phase9b-test-uid"))
    from orch import store as store_module

    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: now))
    traces, outcomes = [], []
    for enable in (False, True):
        root = tmp_path / str(enable)
        root.mkdir()
        cwd = root / "work"
        cwd.mkdir()
        archive = root / "archive"
        with Archive(archive, initialize="synthetic"):
            pass
        db, evidence = root / "runs.db", root / "evidence.db"
        Store(evidence).close()
        calls, worker_prompts, started = [], [], asyncio.Event()

        async def agent(backend, profile, prompt, *args, calls=calls, worker_prompts=worker_prompts,
                        started=started, **kwargs):
            is_worker = "Your task (" in prompt
            if is_worker:
                worker_prompts.append(prompt)
            calls.append((backend.command(prompt, profile), profile))
            if "You are the planner" in prompt:
                result = PLAN
            elif "You are the reviewer" in prompt:
                result = "FINAL: complete"
            elif "Your task (t1:" in prompt and sum("Your task (t1:" in argv for argv in worker_prompts) == 1:
                await started.wait()
                result = None
            else:
                result = "disposable result"
                if "Your task (t2:" in prompt:
                    started.set()
            response = AgentResult(status="ok" if result else "failed", text=result or "", wall_ms=100,
                                   model_resolved=profile.model, cost_usd=.25, input_tokens=20,
                                   output_tokens=5, usage_reported=True)
            response.facts.process_started = True
            response.facts.process_status = response.status
            if is_worker and result is None:
                response.error = "fixture retry"
            return response

        monkeypatch.setattr(supervisor, "run_agent", agent)
        if enable:
            # Pick a fixture seed that selects the alternative for every nonzero
            # epsilon in the matrix, using the real policy's stored identity.
            original = outcomes[0]["first_worker"]
            uid = digest("phase9b-test-uid")
            seed = next(seed for seed in range(10_000)
                        if exploration.evaluate(original, settings(epsilon, cwd, seed=seed).policy,
                                                execution_uid=uid, task_safety=SAFETY)["selection_mode"]
                        == ("exploration" if epsilon else "exploitation"))
        else:
            seed = 42
        with closing(Store(db)) as store:
            active = replace(cfg, cwd=cwd, db_path=db, evidence_archive=archive, evidence_db=evidence,
                             exploration_shadow=settings(epsilon, cwd, seed=seed) if enable else None)
            sup = supervisor.Supervisor(active, store)
            run = await asyncio.wait_for(sup.run(GOAL), 10)
            assert sup.phase == "done", list(sup.logs)
            traces.append(calls)
            attempts = store.attempts(run)
            decisions = selected(store, run)
            workers = [d for d in decisions if d["role"] == "worker"]
            assert len(workers) == 4
            assert len(calls) == 6
            assert all(s.reserved == 0 for s in [*sup.slots, sup.special])
            with closing(Store(evidence, read_only=True)) as target:
                (sealed, labels), = list(validated_records(target.conn)) or pytest.fail(str(sup.logs))
                assert sealed["provenance"] == "synthetic" and not labels
                assert "exploration_shadow" not in encode(sealed)
            outcomes.append({
                "attempts": [{k: a[k] for k in ("role", "agent", "backend", "model", "effort", "status",
                                               "retry_reason", "cost_usd", "input_tokens", "output_tokens",
                                               "sched_json", "merge_status")} for a in attempts],
                "tasks": [dict(t) for t in store.tasks(run)], "archive": sealed["record"],
                "export": list(rows(store)), "spent": sup.spent, "first_worker": workers[0],
                "final": sup.final_output,
            })
            assert all(("exploration_shadow" in d) == (enable and d["role"] == "worker")
                       for d in decisions)
            if not enable:
                continue
            advices = list(map(exploration_shadow.checked_advice, workers))
            first = advices[0]
            assert first["execution_uid"] == sealed["uid"]
            assert first["baseline_authority"] == "rules_admitted_ranking"
            assert first["selected_profile"] == workers[0]["recommendation"] == asdict(B)
            assert first["actual_action_propensity"] is None
            assert first["eligibility_opportunities"] == [A.spec]
            assert first["proposal"]["distribution"]["effective_epsilon"] == str(
                Fraction(str(epsilon)))
            assert len({a["proposal"]["randomisation"]["input_sha256"] for a in advices}) == len(advices)
            assert [d["actual"]["attempt_no"] for d in workers if d["task_id"] == workers[0]["task_id"]] == [1, 2]
            assert all(d["actual"]["process_started"] for d in workers)
            actual = report(store, run_id=run, requested=["claude:missing:medium"])["overall"]
            assert (actual["worker_decisions"], actual["worker_tasks"], actual["retry_attempts"]) == (4, 3, 1)
            assert actual["abstentions"] == actual["unobserved"] == 0
            assert actual["expected_exploration_assignments"] == str(2 * Fraction(str(epsilon)))
            assert actual["sampled_hypothetical_exploration"] == int(bool(epsilon))
            assert sum(p["actual_process_starts"] for p in actual["profiles"].values()) == 4
            assert actual["missing_or_conflicting_risk"] == 0
            assert actual["profiles"]["claude:missing:medium"]["eligibility_opportunities"] == 0
            assert actual["profiles"][A.spec]["eligible_zero_exploration_probability"] >= (epsilon == 0)
            assert actual["profiles"][A.spec]["genuine_actual_observations"] == {}
            if epsilon:
                assert first["proposal"]["proposal_candidate"] == A.spec
                assert first["differs_from_selected_profile"] is True
                assert first["proposal"]["proposal_propensity"] == str(Fraction(str(epsilon)))
            inspection = ["--db", str(db), "routing", "exploration", "shadow", str(workers[0]["id"])]
            assert main(inspection) == main(inspection) == 0
            one, two = map(json.loads, capsys.readouterr().out.splitlines())
            assert one == two and one["advice"] == first
            config_path = root / "alternate.json"
            config_path.write_text(encode(asdict(settings(0, cwd, seed=99).policy)))
            assert main([*inspection, "--counterfactual-config", str(config_path)]) == 0
            counterfactual = json.loads(capsys.readouterr().out)
            assert counterfactual["advice"] == first
            assert counterfactual["counterfactual"]["counterfactual_of"] == first["proposal"]["sha256"]
            assert counterfactual["counterfactual"]["proposal_candidate"] == B.spec
            assert counterfactual["counterfactual"]["randomisation"]["input_sha256"] != (
                first["proposal"]["randomisation"]["input_sha256"])
            assert main([*inspection, "--exclude-profile", A.spec]) == 0
            restricted = json.loads(capsys.readouterr().out)
            assert restricted["advice"] == first
            assert restricted["counterfactual"]["distribution"]["probabilities"][A.spec] == "0"
    assert traces[0] == traces[1]
    for outcome in outcomes:
        del outcome["first_worker"]
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize(("case", "reason"), [
    ("unknown", "unknown_task_risk"), ("high", "high_risk_or_irreversible"),
    ("irreversible", "high_risk_or_irreversible"), ("conflicting", "conflicting_task_facts"),
    ("pin", "explicit_profile_pin"), ("one", "no_eligible_alternatives"),
    ("expired", "no_eligible_alternatives"), ("invalid_attestation", "no_eligible_alternatives"),
    ("budget", "no_eligible_alternatives"), ("capability", "no_eligible_alternatives"),
    ("scope", "invocation_scope_incompatible"), ("missing", "baseline_missing"),
])
def test_observed_context_restrictions(case, reason, cfg):
    from orch.eligibility import ProfilePin

    record = baseline(0 if case == "missing" else 1 if case == "one" else 2,
                      pin=ProfilePin(effort="medium") if case == "pin" else None,
                      scope="worktree" if case in ("scope", "conflicting") else "shared", bad=case)
    if case == "missing":
        record["context"] = {}
        del record["policy"]["budget_admission"]
        record["policy_hash"] = _digest(record["policy"])
        record["ranking"] = None
    safety = ({} if case == "unknown" else {**SAFETY, "consequence": "high"} if case == "high"
              else {**SAFETY, "reversibility": "irreversible"} if case in ("irreversible", "conflicting")
              else SAFETY)
    if case == "conflicting":
        record["context"]["requirements"].update(
            workspace={"value": "worktree", "source": "verified_environment", "mandatory": False},
            permission={"value": "edit-sandbox", "source": "explicit", "mandatory": False})
    task = parse_plan(PLAN, 20)[0]
    actual = record["recommendation"]
    identity = {k: record[k] for k in exploration_shadow.exploration.IDENTITY_KEYS}
    advice, checksum = exploration_shadow.observe(record, identity, 7 if actual else None,
                                         selection=settings(.1, cfg.cwd, safety), uid="scope-fixture",
                                         goal=GOAL, task=task, cwd=cfg.cwd, profile=AgentProfile(**actual) if actual else None,
                                         attempt_no=1)
    inspected = {**json.loads(encode(record)), "exploration_shadow": advice,
                 "exploration_shadow_sha256": checksum}
    inspected["actual"] = {**actual, "attempt_id": 7, "attempt_no": 1} if actual else None
    advice = exploration_shadow.checked_advice(inspected)
    assert advice["proposal"]["pool"]["reason"] == reason
    assert advice["proposal"]["proposal_propensity"] == ("1" if actual else None)


@pytest.mark.parametrize("failure", ["observer", "mutating_observer", "write", "cancel"])
async def test_recover_observation_without_replacing_rules(live, store, monkeypatch, failure):  # noqa: F811
    cfg, _, _ = live
    await enroll(live)
    started = asyncio.Event()

    async def agent(backend, profile, prompt, *args, **kwargs):
        if "Your task (" in prompt:
            started.set()
            if failure == "cancel":
                await asyncio.Event().wait()
        response = AgentResult(status="ok", text=PLAN if "You are the planner" in prompt else "FINAL: done",
                               model_resolved=profile.model, cost_usd=.25)
        response.facts.process_started = True
        return response

    monkeypatch.setattr(supervisor, "run_agent", agent)
    if failure == "observer":
        def fail(*args, **kwargs):
            raise RuntimeError("private detail")

        monkeypatch.setattr(exploration_shadow.exploration, "_evaluate", fail)
    elif failure == "mutating_observer":
        def corrupt(baseline, *args, **kwargs):
            baseline["recommendation"] = None
            baseline["reason"] = "private detail"
            raise RuntimeError("private detail")

        monkeypatch.setattr(exploration_shadow, "observe", corrupt)
    elif failure == "write":
        store.conn.execute("""CREATE TRIGGER refuse_advice BEFORE UPDATE ON routing_decisions
                           BEGIN SELECT RAISE(ABORT, 'private detail'); END""")
    sup = supervisor.Supervisor(replace(cfg, exploration_shadow=settings(.1, cfg.cwd)), store)
    run = asyncio.create_task(sup.run(GOAL))
    await asyncio.wait_for(started.wait(), 5)
    if failure == "cancel":
        run.cancel()
    try:
        await asyncio.wait_for(run, 5)
    except asyncio.CancelledError:
        assert failure == "cancel"
    summary = report(store, run_id=sup.run_id)["overall"]
    assert summary["worker_decisions"] > 0
    assert "private detail" not in "\n".join(sup.logs)
    if failure == "cancel":
        assert sup.phase == "cancelled"
        workers = [r for r in selected(store, sup.run_id) if r["role"] == "worker"]
        assert all(exploration_shadow.checked_advice(r)["attempt_id"] for r in workers)
        assert all(r["actual"]["status"] == "cancelled" for r in workers)
        assert summary["worker_decisions"] == summary["worker_tasks"] == len(workers)
        assert summary["unobserved"] == summary["abstentions"] == summary["retry_attempts"] == 0
    else:
        assert sup.phase == "done"
        assert summary["observer_errors" if failure == "observer" else "unobserved"] == summary["worker_decisions"]
        assert sum(p["actual_process_starts"] for p in summary["profiles"].values()) == summary["worker_decisions"]
        assert summary["allowlist_known_decisions"] == summary["worker_decisions"]
        assert all(d["recommendation"] and d["reason"] != "private detail" for d in selected(store, sup.run_id))


@pytest.mark.parametrize("tamper", ["distribution", "selection", "propensity", "attempt", "facts", "registry", "version"])
def test_cli_explicit_configuration_errors_and_record_tampering(cfg, tmp_path, capsys, tamper):
    db, path = tmp_path / "unopened.db", tmp_path / "selection.json"
    run = ["--db", str(db), "run", "--exploration-shadow", str(path)]
    valid = {"version": 1, "policy": asdict(settings(.1, cfg.cwd).policy), "task_safety": {}}
    for invalid in ({**valid, "version": True}, {**valid, "policy": {"enabled": True}},
                    {**valid, "policy": {**valid["policy"], "epsilon": .21}},
                    {**valid, "task_safety": {"wrong": SAFETY}}):
        path.write_text(encode(invalid))
        assert main([*run, "--router", "shadow", GOAL]) == 2
        assert not db.exists()
    path.write_text(encode(valid))
    assert main([*run, GOAL]) == 2
    assert main([*run, "--router", "shadow", "--adaptive-fallback", "rules", GOAL]) == 2
    assert not db.exists()
    capsys.readouterr()
    selection = exploration_shadow.Selection.read(path)
    record = baseline(2, cfg=cfg)
    with closing(Store(db)) as store:
        run_id = store.create_run(GOAL, str(tmp_path), {"exploration_shadow_enabled": True})
        task = parse_plan(PLAN, 20)[0]
        task_id = store.create_task(run_id, task.key, task.title, task.prompt, [], None)
        recommendation = AgentProfile(**record["recommendation"])
        attempt = store.start_attempt(run_id, task_id, "worker", "fixture", recommendation.backend,
                                      recommendation.model, recommendation.effort, attempt_no=1,
                                      decision_json=encode(record), decision_observer=lambda data, identity, attempt:
                                      exploration_shadow.observe(data, identity, attempt, selection=selection,
                                                                  uid="fixture", goal=GOAL, task=task, cwd=cfg.cwd,
                                                                  profile=recommendation, attempt_no=1))
        decision_id = store.attempts(run_id)[0]["routing_decision_id"]
        saved = store.routing_decision(decision_id)
        advice = exploration_shadow.checked_advice(saved)
        assert advice["attempt_id"] == attempt
        # Even with recomputed checksums the exact distribution and propensity must agree.
        proposal = advice["proposal"]
        if tamper == "distribution":
            proposal["distribution"]["probabilities"][recommendation.spec] = "1/2"
        elif tamper == "selection":
            proposal["proposal_candidate"] = "claude:unsampled:medium"
        elif tamper == "propensity":
            proposal["proposal_propensity"] = "1/2"
        elif tamper == "attempt":
            advice["attempt_id"] += 1
        elif tamper == "facts":
            proposal["frozen"]["baseline"]["context"]["attempt_no"] = 99
        elif tamper == "registry":
            saved["registry_hash"] = "a" * 64
        else:
            advice["version"] = 99
        proposal["sha256"] = _digest({k: v for k, v in proposal.items() if k != "sha256"})
        saved["exploration_shadow_sha256"] = _digest(advice)
        with store.conn:
            store.conn.execute("UPDATE routing_decisions SET decision_json=? WHERE id=?", (encode(saved), decision_id))
        with pytest.raises(ValueError):
            exploration_shadow.checked_advice(store.routing_decision(decision_id))
    assert main(["--db", str(db), "routing", "show", str(decision_id)]) == 2
    assert main(["--db", str(db), "routing", "exploration", "coverage"]) == 2


def test_coverage_counts_attempt_without_route_and_distinguishes_registry_presence(tmp_path):
    from test_shadow_router import catalog

    requested = ("claude:candidate-a", "claude:candidate-b:medium", "claude:missing:medium")
    with closing(Store(tmp_path / "run.db")) as store:
        assert report(store, requested=requested)["overall"]["worker_decisions"] == 0
        run = store.create_run("synthetic", str(tmp_path), {
            "exploration_shadow_enabled": True,
            "exploration_shadow_run": {"allow_profiles": [B.spec]},
        })
        store.pin_registry(run, catalog())
        task = store.create_task(run, "t1", "fixture", "fixture", [], None)
        first = store.start_attempt(run, task, "worker", "fixture", A.backend, A.model, attempt_no=1)
        store.update_attempt(first, result_json=encode({"_execution_facts": {"process": {"started": True}}}))
        store.start_attempt(run, task, "worker", "fixture", B.backend, B.model, B.effort, attempt_no=2)
        result = report(store, run_id=run, requested=requested)
        overall = result["overall"]
        assert overall["unobserved"] == overall["worker_decisions"] == 2
        assert overall["worker_tasks"] == overall["retry_attempts"] == 1
        assert overall["exploration_eligible"] == 0
        assert sum(s["worker_decisions"] for s in result["strata"]) == 2
        assert overall["profiles"][A.spec]["actual_process_starts"] == 1
        assert overall["profiles"][A.spec]["registry_model_present_decisions"] == 2
        assert overall["profiles"][A.spec]["approved_alternative_decisions"] == 0
        assert overall["profiles"][B.spec]["approved_alternative_decisions"] == 2
        assert overall["profiles"][B.spec]["unknown_process_starts"] == 1
        assert overall["profiles"]["claude:missing:medium"]["registry_model_present_decisions"] == 0


async def test_independent_acceptance_attributed_to_single_executed_worker(live, monkeypatch, tmp_path):  # noqa: F811
    from orch import registry

    cfg, snapshot, scope = live
    low = AgentProfile("claude", B.model, "low")
    high = AgentProfile("claude", B.model, "high")
    catalog = snapshot.as_dict()
    model = next(row for row in catalog["models"] if row["model_id"] == B.model)
    model["reasoning_efforts"] = ["low", "high"]
    snapshot = registry.parse(catalog)
    cfg.registry_path.write_text(snapshot.payload)
    cfg = replace(cfg, profiles=[low, high], planner=high, reviewer=high)
    await enroll((cfg, snapshot, scope), (low, high))
    now = time.time()
    task = json.loads(PLAN)["tasks"][0]
    plan = encode({"tasks": [task]})
    project = tmp_path / "project"
    project.mkdir()
    archive, evidence = tmp_path / "archive", tmp_path / "evidence.db"
    with Archive(archive, initialize="synthetic"):
        pass
    Store(evidence).close()
    monkeypatch.setattr(evidence_collection, "uuid4", lambda: SimpleNamespace(hex="synthetic-acceptance"))
    uid = digest("synthetic-acceptance")
    identity = {"execution_uid": uid, "run_id": 1, "sequence_no": 2, "id": 2}
    seed = next(n for n in range(10_000)
                if exploration._sample({"baseline_candidate": high.spec, "eligible_alternatives": [low.spec]},
                                       {"effective_epsilon": "1/5"}, exploration._random_input(identity, n))[1] == low.spec)

    async def agent(backend, profile, prompt, *args, **kwargs):
        result = AgentResult(status="ok", model_resolved=profile.model, cost_usd=.25, input_tokens=20,
                             output_tokens=5, wall_ms=123, usage_reported=True,
                             text=plan if "You are the planner" in prompt else "FINAL: fixture")
        result.facts.process_started = True
        result.facts.process_status = "ok"
        result.facts.claude({"type": "result", "usage": {"input_tokens": 20, "output_tokens": 5}})
        return result

    monkeypatch.setattr(supervisor, "run_agent", agent)
    selection = settings(.2, project, seed=seed)
    selection = exploration_shadow.Selection(replace(selection.policy, allow_profiles=(low.spec, high.spec)),
                                              {key: dict(value) for key, value in selection.task_safety.items()})

    original = exploration_shadow.observe

    def mutate_detached_baseline(baseline, *args, **kwargs):
        observation = original(baseline, *args, **kwargs)
        baseline["recommendation"] = None
        return observation

    monkeypatch.setattr(exploration_shadow, "observe", mutate_detached_baseline)
    active = replace(cfg, cwd=project, evidence_archive=archive, evidence_db=evidence,
                     exploration_shadow=selection)
    with closing(Store(tmp_path / "runs.db")) as store:
        run = await asyncio.wait_for(supervisor.Supervisor(active, store).run(GOAL), 5)
        worker, = [d for d in selected(store, run) if d["role"] == "worker"]
        advice = exploration_shadow.checked_advice(worker)
        assert advice["proposal"]["proposal_candidate"] == low.spec
        assert advice["selected_profile"] == asdict(high)
        assert advice["actual_action_propensity"] is None
        exported, = [row for row in rows(store) if row["role"] == "worker"]
        assert exported["effort"] == "high" and "proposal_propensity" not in exported
        with Archive(archive) as source:
            archived, = evidence_collection.observations(source)
            first = max(now, archived["record"]["finished_at"])
            label = evidence_collection.attach(source, archived["id"], "functional_pass", digest("artifact"),
                                               digest("reviewer"), digest("proof"), first, first,
                                               integrity_confirmed=True)
            evidence_ingestion.ingest(source, archived["id"], evidence)
        with closing(Store(evidence, read_only=True)) as ingested:
            (document, labels), = validated_records(ingested.conn)
            assert document["provenance"] == "synthetic" and labels == [label]
            assert label["provenance"] == "independent_attestation"
            actual, = [row for row in document["record"]["attempts"] if row["role"] == "worker"]
            assert actual["requested"] == asdict(high) and actual["accepted"]
            assert actual["tokens"]["input_tokens"] == 20
            assert actual["reported_cost_usd"] == "0.25" and actual["wall_ms"] == 123
            assert "proposal_candidate" not in encode(document)
            coverage = report(store, run_id=run, evidence=ingested.conn)["overall"]
            assert coverage["profiles"][high.spec]["actual_process_starts"] == 1
            assert coverage["profiles"][low.spec]["actual_process_starts"] == 0
            assert coverage["profiles"][low.spec]["sampled_hypothetical_exploration"] == 1


async def test_coverage_excludes_rules_preflight_but_keeps_task_abstentions(live, store, monkeypatch):  # noqa: F811
    from orch import live_routing

    cfg, _, _ = live
    config = replace(cfg, exploration_shadow=settings(0, cfg.cwd))
    plan = json.dumps({"tasks": json.loads(PLAN)["tasks"][:1]})
    phase = "startup"

    async def fake_agent(backend, profile, prompt, *args, **kwargs):
        assert phase != "startup"
        if phase == "expired" and "You are the planner" in prompt:
            monkeypatch.setattr(live_routing, "VALID_FOR", 0)
        result = AgentResult(status="ok", text=plan if "You are the planner" in prompt else "FINAL: done",
                             model_resolved=profile.model, cost_usd=.4 if phase == "budget" else .25)
        result.facts.process_started = True
        return result

    monkeypatch.setattr(supervisor, "run_agent", fake_agent)
    startup = await supervisor.Supervisor(config, store).run(GOAL)
    preflight, = store.routing_abstentions(startup)
    assert store.routing_decision(preflight)["task_id"] is None
    assert not store.tasks(startup) and not store.attempts(startup)

    def summary(run_id=None):
        result = report(store, run_id=run_id)
        overall = result["overall"]
        starts = sum(row["actual_process_starts"] for row in overall["profiles"].values())
        keys = ("worker_decisions", "worker_tasks", "abstentions", "suppressed", "unobserved")
        return (*[overall[k] for k in keys], starts, overall["expected_exploration_assignments"],
                overall["sampled_hypothetical_exploration"])

    assert summary(startup) == (0, 0, 0, 0, 0, 0, "0", 0)
    assert not report(store, run_id=startup)["strata"]
    assert summary() == summary(startup)
    await enroll(live)
    phase = "expired"
    validity = live_routing.VALID_FOR
    expired = await supervisor.Supervisor(config, store).run(GOAL)
    monkeypatch.setattr(live_routing, "VALID_FOR", validity)
    phase = "budget"
    budget = await supervisor.Supervisor(replace(config, max_cost=1), store).run(GOAL)
    phase = "normal"
    for run in (expired, budget):
        abstention, = store.routing_abstentions(run)
        observed = store.routing_decision(abstention)
        assert observed["task_id"] and observed["actual"] is None
        assert exploration_shadow.checked_advice(observed)["proposal"]["selection_mode"] == "abstention"
        assert summary(run) == (1, 1, 1, 0, 0, 0, "0", 0)

    valid = await supervisor.Supervisor(config, store).run(GOAL)
    assert summary(valid) == (1, 1, 0, 1, 0, 1, "0", 0)
    store.conn.execute("""CREATE TRIGGER refuse_advice BEFORE UPDATE ON routing_decisions
                       BEGIN SELECT RAISE(ABORT, 'disposable advice write failure'); END""")
    missing = await supervisor.Supervisor(config, store).run(GOAL)
    assert summary(missing) == (1, 1, 0, 0, 1, 1, "0", 0)
    assert summary() == (4, 4, 2, 1, 1, 2, "0", 0)
