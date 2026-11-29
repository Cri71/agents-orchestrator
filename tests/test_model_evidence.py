import asyncio
import hashlib
import json
import sqlite3
from dataclasses import replace

from orch.checks import CheckResult
from orch.cli import main
from orch.evidence import EvidenceFilters, report
from orch.execution_facts import ExecutionFacts, encode
from orch.export import rows
from orch.registry import load
from orch.store import Store
from orch.supervisor import Supervisor

MODEL = "claude-sonnet-4-5-20250929"
SECRET = "SECRET_PROMPT_TOKEN"
CHECK = f"pytest # {SECRET}"


def make_run(store, *, workspace="worktree", status="done", checks=(CHECK,),
             review=None, cli_version="1.2.3", created=100.0, **config):
    run = store.create_run(SECRET, "/" + SECRET, {
        "checks": list(checks), "review": review, "task_timeout": 10,
        "claude_args": [SECRET], **config,
    }, created_at=created, workspace=workspace, permission_profile="edit-sandbox",
        topology="fanout", mode="medium", orch_version="0.1.0", prompts_hash="abcdef",
        base_commit="abc123",
        cli_versions=json.dumps({"claude": cli_version}),
        execution_started_at=created + 1, execution_finished_at=created + 4)
    store.update_run(run, status=status, finished_at=created + 8)
    return run


def make_task(store, run, key="t", *, difficulty="easy"):
    return store.create_task(run, key, SECRET, SECRET, [], None,
                             type="code", difficulty=difficulty, size="small")


def facts(backend="claude", model=MODEL, *, cost=".01", status="ok", version=None, effort="high",
          cli_version="1.2.3", elapsed=20):
    recorded = ExecutionFacts(process_started=True, process_status=status, wall_ms=elapsed)
    if backend == "claude":
        recorded.claude({
            "type": "assistant", "message": {"model": model, "reasoning_effort": effort,
                                             "model_version": version},
        })
        recorded.claude({
            "type": "result", "usage": {"input_tokens": 101, "output_tokens": 12,
                                       "cache_read_input_tokens": 7, "cache_creation_input_tokens": 1},
            "total_cost_usd": cost,
        })
    else:
        recorded.codex({"type": "turn.completed", "model": model, "reasoning_effort": effort,
                        "usage": {"input_tokens": 100_000, "output_tokens": 10_000,
                                  "cached_input_tokens": 20_000, "cache_write_input_tokens": 0}})
    return recorded.record(backend, read_only=False, cli_version=cli_version, custom_config=False)


def make_attempt(store, run, task=None, *, role="worker", backend="claude", requested="sonnet",
                 attempt_no=1, status="ok", start=101.0, wall_ms=20, evidence=None, **fields):
    attempt = store.start_attempt(run, task, role, "agent", backend, requested, "high",
                                  attempt_no=attempt_no if task else None, ready_at=start,
                                  started_at=start)
    store.finish_attempt(attempt, status=status, finished_at=start + .02, wall_ms=wall_ms,
                         exit_code=(1 if status == "failed" else 0),
                         execution_finished_at=start + .1, execution_span_ms=100,
                         result_json=encode(evidence) if evidence is not None else None, **fields)
    return attempt


def check(store, run, attempt=None, *, passed=True, concurrent=0, cmd=CHECK, kind="test"):
    return store.add_check(run, attempt, CheckResult(cmd, kind, 0 if passed else 1, passed, 0, SECRET),
                           concurrent)


async def test_supervisor_persists_evidence_without_replacing_worker_output(cfg, store, monkeypatch):
    cfg = replace(cfg, workspace="shared", topology="solo", review=False)
    monkeypatch.setenv("FAKE_RESULT", "1")
    run = await Supervisor(cfg, store, log=lambda _: None).run(SECRET)
    worker = next(a for a in store.attempts(run) if a["role"] == "worker")
    assert json.loads(worker["result_json"])["summary"] == "did t1"
    result = report(store, EvidenceFilters(run_id=run, role="worker"), observations=True)
    obs = result["observations"][0]
    assert result["schema_version"] == 5
    assert obs["requested_and_observed"]["observed_model"] is None
    assert obs["requested_and_observed"]["cli_version"] == "9.8.7"
    assert obs["usage"]["status"] == "complete"
    assert obs["costs"]["cli_reported"]["amount"] == "0.01"
    assert obs["outcome"]["subprocess_success"] is True
    assert obs["outcome"]["task_marked_done"] is True
    assert result["runs"][0]["verification"]["verified_success"] is None
    assert SECRET not in json.dumps(result)
    assert next(iter(rows(store)))["export_format_version"] == 6


def test_cohorts_require_exact_observed_identity_and_preserve_environment_boundaries(store):
    for index, (model, effort, cli, workspace, difficulty, command) in enumerate([
        (MODEL, "high", "1.2.3", "worktree", "easy", CHECK),
        (MODEL, "high", "1.2.3", "worktree", "hard", CHECK),
        (MODEL, "high", "1.2.4", "worktree", "easy", CHECK),
        (MODEL, "high", "1.2.3", "shared", "easy", CHECK),
        (MODEL, "high", "1.2.3", "worktree", "easy", "different command"),
        (MODEL, None, "1.2.3", "worktree", "easy", CHECK),
        ("sonnet", "high", "1.2.3", "worktree", "easy", CHECK),
        (None, None, "1.2.3", "worktree", "easy", CHECK),
    ]):
        run = make_run(store, workspace=workspace, cli_version=cli, checks=(command,))
        task = make_task(store, run, difficulty=difficulty)
        make_attempt(store, run, task, evidence=facts(model=model, effort=effort, cli_version=cli),
                     start=101.0 + index)
        check(store, run, cmd=command)
    exact = report(store, EvidenceFilters(model=MODEL))
    assert exact["sample_count"] == len(exact["cohorts"]) == 6
    assert exact["report_reason_counts"]["non_comparable_execution_environments"] == 1
    broader = report(store, EvidenceFilters(model=MODEL), level="task_type")
    assert len(broader["cohorts"]) == 5
    merged = next(c for c in broader["cohorts"] if c["sample_count"] == 2)
    assert merged["relaxed_dimensions"] == ["difficulty", "size"]
    assert merged["independent_run_count"] == 2
    assert merged["suitability"]["potentially_comparative"]
    assert not any(c["suitability"]["potentially_comparative"] for c in exact["cohorts"])
    versions = report(store, EvidenceFilters(cli_version="1.2.4"))
    assert versions["sample_count"] == 1
    window = report(store, EvidenceFilters(since=102.0, until=103.0))
    assert window["sample_count"] == 1
    alias = report(store, EvidenceFilters(model="sonnet"))
    assert alias["cohorts"][0]["reason_counts"]["possible_moving_alias"] == 1
    requested = report(store, EvidenceFilters(requested_model="sonnet"))
    assert requested["sample_count"] == 8


def test_distinct_task_checks_run_verification_retries_and_review(store):
    run = make_run(store, workspace="shared", status="failed", review=True, router="rules",
                   _review_started_at=105.0, _review_finished_at=106.0,
                   _execution_boundary_complete=True)
    task = make_task(store, run)
    side = make_task(store, run, "side")
    aborted = make_attempt(store, run, task, status="timeout", evidence=facts(status="timeout", cost=None))
    latest = make_attempt(store, run, task, start=102, attempt_no=2, evidence=facts(cost=".2"))
    cancelled = make_attempt(store, run, side, status="cancelled",
                             evidence=facts(status="cancelled", cost=None))
    reviewer = make_attempt(store, run, role="reviewer", requested="review", status="failed",
                            evidence=facts(model="review", status="failed", cost=".3"))
    store.update_task(task, status="done", accepted_attempt_id=latest)
    check(store, run, latest, concurrent=1)
    check(store, run)
    result = report(store, EvidenceFilters(model=MODEL), observations=True)
    run_row = result["runs"][0]
    assert set(run_row["attempt_ids"]) == {aborted, latest, cancelled, reviewer}
    assert run_row["retry_count"] == 1
    assert run_row["retry_delays"][0]["ms"] == 900
    assert run_row["execution_makespan"]["ms"] == 3000
    assert run_row["execution_makespan"]["status"] == "measured"
    assert run_row["review"]["mandatory_failure"] is True
    assert run_row["review"]["phase_duration"]["ms"] == 1000
    assert run_row["verification"]["final_checks_passed"] is True
    assert run_row["verification"]["verified_success"] is False
    attempts = {a["attempt_id"]: a for a in result["observations"]}
    assert attempts[aborted]["timing"]["subprocess"]["status"] == "censored"
    assert attempts[cancelled]["timing"]["subprocess"]["status"] == "censored"
    assert attempts[latest]["outcome"]["attempt_checks_passed"] is None
    assert attempts[latest]["outcome"]["attempt_check_attribution"] == "uncertain"
    cohort = result["cohorts"][0]
    assert cohort["sample_count"] == 3 and cohort["independent_run_count"] == 1
    assert cohort["latency_ms"]["subprocess"]["n"] == 1
    assert cohort["reliability"]["associated_run_mandatory_review_failure"]["positive"] == 1
    costs = cohort["associated_run_cost"]["retry_and_review_inclusive"]
    assert costs["known_cost_subtotal"] == {"USD": "0.5"}
    assert costs["missing_cost_count"] == 2 and not costs["complete"]


def test_bench_repeats_keep_case_and_run_units_separate(store):
    bench = store.create_bench(suite="suite", created_at=1, grader_profile="claude:graded:high",
                               prompts_hash="prompts")
    for repeat in range(2):
        run = make_run(store, checks=())
        task = make_task(store, run)
        make_attempt(store, run, task, evidence=facts(cost=".00000001"))
        store.add_bench_result(bench_id=bench, suite="suite", case_id=SECRET, case_hash="case123",
                               hidden_hash="hidden123", config="test", repeat_no=repeat, run_id=run,
                               score=.75, passed=int(repeat == 0), created_at=102)
    data = report(store, EvidenceFilters(model=MODEL), observations=True)
    cohort, = data["cohorts"]
    assert cohort["independent_run_count"] == 2
    assert cohort["independent_benchmark_case_count"] == 1
    assert cohort["run_and_case_reason_counts"]["repeated_benchmark_cases"] == 1
    assert cohort["reliability"]["associated_run_verified"]["rate"] == .5
    assert cohort["associated_run_cost"]["cost_per_verified_success"] == {
        "known_cost_subtotal:USD": "2E-8",
    }
    assert cohort["quality"]["benchmark_scores"]["p50"] == .75
    assert SECRET not in json.dumps(data)


def test_cost_coverage_and_pinned_list_price(store):
    run = make_run(store)
    snapshot_id = store.pin_registry(run, load())
    task = make_task(store, run)
    data = facts("codex", model="gpt-5-codex")
    data["token_rate_basis"] = {
        "source": "orch_prices_effective_table", "model": "gpt-5-codex", "currency": "USD",
        "unit_tokens": 1_000_000, "input": "1.25", "output": None, "cache_read": "0.125",
        "cache_write": None, "effective_from": None,
    }
    make_attempt(store, run, task, backend="codex", requested="different", evidence=data,
                 cost_source="estimated", cost_usd=.123)
    obs, = report(store, EvidenceFilters(backend="codex"), observations=True)["observations"]
    assert obs["provenance"]["registry_snapshot_id"] == snapshot_id
    assert obs["costs"]["actual_billed"] is None
    assert obs["costs"]["legacy_token_estimate"] == "0.123"
    quote = obs["costs"]["token_estimate"]
    assert quote["components"] == {"input": "0.10", "output": None,
                                    "cache_read": "0.0025", "cache_write": "0"}
    assert quote["amount"] == "0.1025" and not quote["complete"]
    assert obs["costs"]["api_list_estimate"]["amount"] == "0.2025"


def test_legacy_schema_v4_values_are_not_backfilled_and_cli_is_read_only(tmp_path, capsys):
    db = tmp_path / "history.db"
    store = Store(db)
    run = make_run(store)
    task = make_task(store, run)
    make_attempt(store, run, task, model_resolved="sonnet", input_tokens=23, output_tokens=0,
                 cost_source="estimated", cost_usd=0.0, wall_ms=0)
    store.close()
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    argv = ["models", "evidence", "--db", str(db), "--requested-model", "sonnet",
            "--json", "--observations"]
    assert main(argv) == 0
    first = capsys.readouterr().out
    assert main(argv) == 0 and capsys.readouterr().out == first
    obs, = json.loads(first)["observations"]
    assert obs["requested_and_observed"]["legacy_reported_model"] == "sonnet"
    assert obs["requested_and_observed"]["observed_model"] is None
    assert obs["usage"]["input_tokens"] == 23 and obs["usage"]["output_tokens"] is None
    assert obs["timing"]["subprocess"]["ms"] == 0
    assert obs["costs"]["legacy_token_estimate"] == "0.0"
    assert main(["--db", str(db), "models", "stats", "--backend", "claude"]) == 0
    assert "1 attempt(s)" in capsys.readouterr().out
    assert digest == hashlib.sha256(db.read_bytes()).hexdigest()
    assert main(["models", "stats"]) == 2
    assert "--db is required" in capsys.readouterr().err
    assert main(["models", "stats", "--db", str(tmp_path / "missing")]) == 2
    assert not (tmp_path / "missing").exists()
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version=3")
    assert main(argv) == 2
    assert "requires schema 4 or 5; found 3" in capsys.readouterr().err
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (3,)


def test_capability_version_is_separate_from_cli_and_aliases(store):
    run = make_run(store)
    task = make_task(store, run)
    make_attempt(store, run, task, evidence=facts(model="special", version="revision-2"))
    make_attempt(store, run, task, evidence=facts(model="special", version="revision-1"))
    profile = report(store, EvidenceFilters(model="special", model_version="revision-2"), observations=True)
    obs, = profile["observations"]
    identity = obs["requested_and_observed"]
    assert identity["observed_model"] == "special"
    assert identity["observed_version"] == "revision-2"
    assert identity["cli_version"] == "1.2.3"
    assert identity["version_basis"] == "reported_version"


def test_isolated_failure_is_distinct_from_cli_success(store):
    run = make_run(store)
    task = make_task(store, run)
    attempt = make_attempt(store, run, task, status="check_failed", evidence=facts(elapsed=0))
    check(store, run, attempt, passed=False)
    report_data = report(store, EvidenceFilters(run_id=run), observations=True)
    obs, = report_data["observations"]
    assert obs["outcome"]["subprocess_success"] is True
    assert obs["outcome"]["attempt_checks_passed"] is False
    assert obs["timing"]["subprocess"]["ms"] == 0
    assert obs["timing"]["subprocess"]["status"] == "measured"
    assert report_data["runs"][0]["verification"]["verified_success"] is None


def test_registry_schedule_applies_observed_version_and_effective_time():
    from orch.evidence_cost import _api_rates

    def price(effective, rate):
        return {"kind": "api_list", "platform": "anthropic-api", "scope": SECRET,
                "currency": "USD", "unit_tokens": 1_000_000, "input": rate,
                "effective_from": effective}

    schedule = {
        "models": [{"provider": "anthropic", "model_id": MODEL, "version": "revision-1",
                    "pricing": [price(None, "1.11"), price("2026-01-01T00:00:00Z", "2.22")]}],
    }
    assert _api_rates(schedule, "claude", MODEL, None, 2_000_000_000) is None
    assert _api_rates(schedule, "claude", MODEL, "revision-1", 0)["input"] == "1.11"
    rates = _api_rates(schedule, "claude", MODEL, "revision-1", 2_000_000_000)
    assert rates["input"] == "2.22"
    assert rates["effective_from"] == "2026-01-01T00:00:00Z"
    assert SECRET not in json.dumps(rates)


def test_hidden_failure_overrides_final_checks_without_benchmark_result(store):
    run = make_run(store)
    task = make_task(store, run)
    make_attempt(store, run, task, evidence=facts())
    check(store, run)
    check(store, run, passed=False, kind="hidden")
    data = report(store, EvidenceFilters(run_id=run), observations=True)
    verification = data["runs"][0]["verification"]
    assert verification["final_checks_passed"] is True
    assert verification["independent_evaluation_passed"] is False
    assert verification["verified_success"] is False
    cohort, = data["cohorts"]
    assert cohort["usage_known_subtotals"]["calculated_total_tokens"] == 121
    assert cohort["usage_known_subtotals"]["reasoning_tokens"] is None


def test_timed_out_check_is_censored_and_bench_requires_evaluation(store):
    run = make_run(store)
    task = make_task(store, run)
    attempt = make_attempt(store, run, task, evidence=facts())
    for target in (attempt, None):
        store.add_check(run, target, CheckResult(CHECK, "test", None, False, 1000, "timeout"))
    data = report(store, EvidenceFilters(run_id=run), observations=True)
    assert data["runs"][0]["verification"]["verified_success"] is None
    assert data["observations"][0]["outcome"]["attempt_checks_passed"] is None
    assert data["runs"][0]["final_checks_duration"]["status"] == "censored"
    bench_id = store.create_bench(suite="suite", created_at=0)
    benchmark_run = make_run(store)
    store.update_run(benchmark_run, bench_id=bench_id)
    make_attempt(store, benchmark_run, make_task(store, benchmark_run), evidence=facts())
    check(store, benchmark_run)
    delayed = report(store, EvidenceFilters(run_id=benchmark_run), observations=True)["runs"][0]
    assert delayed["verification"]["final_checks_passed"] is True
    assert delayed["verification"]["independent_evaluation_passed"] is None
    assert delayed["verification"]["verified_success"] is None


def test_partial_quote_for_unpriced_tools_and_mixed_cache_ttls(store):
    run = make_run(store)
    task = make_task(store, run)
    evidence = facts(cost=None)
    evidence["usage"].update(tool_tokens=1, cache_write_5m_tokens=2,
                             cache_write_1h_tokens=3, cache_write_tokens=5)
    evidence["token_rate_basis"] = {
        "model": MODEL, "currency": "USD", "unit_tokens": 1_000_000,
        "input": "1", "output": "1", "cache_read": "1", "cache_write": "1",
    }
    make_attempt(store, run, task, evidence=evidence)
    data = report(store, EvidenceFilters(run_id=run), observations=True)
    cost = data["observations"][0]["costs"]["token_estimate"]
    assert cost["components"]["cache_write"] is None
    assert not cost["complete"]
    assert data["cohorts"][0]["attempt_cost"]["partial_cost_count"] == 1


def test_filter_fast_path_preserves_all_run_context(store):
    run = make_run(store, workspace="shared")
    task = make_task(store, run)
    make_attempt(store, run, task, evidence=facts())
    make_attempt(store, run, task, role="worker", evidence=facts(model="different-20261101"),
                 start=102, attempt_no=2)
    make_attempt(store, run, role="reviewer", evidence=facts(model="reviewer"), start=104)
    check(store, run)
    filters = EvidenceFilters(model=MODEL)
    detailed = report(store, filters, observations=True)
    assert detailed["runs"][0]["worker_profile_count"] == 2
    assert detailed["cohorts"][0]["reliability"]["aligned_worker_run_verified"]["known"] == 0
    assert detailed["cohorts"][0]["associated_run_cost"]["retry_and_review_inclusive"]["observations"] == 3
    del detailed["observations"]
    del detailed["runs"]
    assert report(store, filters) == detailed


async def test_concurrent_supervisor_invocations_keep_identity_local(cfg, store, monkeypatch):
    from orch import supervisor
    from orch.agents import AgentResult
    from orch.profiles import AgentProfile

    profiles = [AgentProfile("claude", model) for model in ("requested-a", "requested-b")]
    cfg = replace(cfg, profiles=profiles, profiles_explicit=True, agents=2,
                  workspace="shared", review=False)
    started = set()
    both_started = asyncio.Event()

    async def fake_agent(backend, profile, prompt, cwd, timeout, stall_timeout, on_event, read_only=False):
        if "You are the planner" in prompt:
            return AgentResult(status="ok", text=json.dumps({"tasks": [
                {"id": name, "title": name, "prompt": f"task {name}"} for name in ("a", "b")
            ]}))
        result = AgentResult(status="ok", text="finished", exit_code=0)
        result.facts = ExecutionFacts(process_started=True, process_status="ok", wall_ms=0)
        result.facts.claude({"type": "assistant", "message": {"model": f"observed-{profile.model[-1]}"}})
        started.add(profile.model)
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 2)
        on_event(result)
        return result

    monkeypatch.setattr(supervisor, "run_agent", fake_agent)
    run = await Supervisor(cfg, store, log=lambda _: None).run(SECRET)
    data = report(store, EvidenceFilters(run_id=run, role="worker"), observations=True)
    assert {obs["requested_and_observed"]["requested_model"]:
            obs["requested_and_observed"]["observed_model"] for obs in data["observations"]} == {
                "requested-a": "observed-a", "requested-b": "observed-b"}


def test_run_cost_stays_partial_until_scope_closes(store):
    run = make_run(store, status="running")
    store.update_run(run, finished_at=None)
    task = make_task(store, run)
    make_attempt(store, run, task, evidence=facts())
    filters = EvidenceFilters(run_id=run)
    live = report(store, filters, observations=True)
    assert live["cohorts"][0]["attempt_cost"]["complete"]
    run_cost = live["cohorts"][0]["associated_run_cost"]
    assert run_cost["complete_run_cost_count"] == 0
    assert not run_cost["retry_and_review_inclusive"]["complete"]
    assert not live["runs"][0]["execution_cost"]["complete"]

    store.update_run(run, status="done", finished_at=110)
    closed = report(store, filters, observations=True)
    assert closed["runs"][0]["execution_cost"]["complete"]
    assert closed["cohorts"][0]["associated_run_cost"]["complete_run_cost_count"] == 1

    make_attempt(store, run, task, start=105, status="timeout",
                 cost_source="reported", cost_usd=.2)
    interrupted = report(store, filters, observations=True)
    assert interrupted["runs"][0]["execution_cost"]["partial_cost_count"] == 1
    assert not interrupted["runs"][0]["execution_cost"]["complete"]
