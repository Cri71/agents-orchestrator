import hashlib
import json

import pytest
from test_model_evidence import (
    MODEL,
    SECRET,
    check,
    facts,
    make_attempt,
    make_run,
    make_task,
)

from orch.calibration import Policy, analyze, collect
from orch.calibration_artifact import build, load, save
from orch.calibration_stats import binary, cost_per_success, quantiles, wilson
from orch.cli import main
from orch.evidence import EvidenceFilters, report
from orch.store import Store

OTHER = "claude-other-4-5-20250929"
FILTERS = EvidenceFilters(role="worker")
POLICY = Policy(min_units=2, min_overlap=1, max_interval_width=1)


def add_run(store, start, *, model=MODEL, passed=True, case=None, case_hash=None, label_at=None,
            attempt_status="ok", review=False, retry=False, bench_id=None, predict=True):
    run = make_run(
        store, created=start, checks=() if case else ("pytest",), review=review,
        agents=2, resolved={"max_attempts": 2}, scheduler="shadow", reset_on_retry=False,
        max_cost=None, planner={"backend": "claude", "model": "planner"},
    )
    store.update_run(run, orch_commit="revision", bench_id=bench_id)
    task = make_task(store, run)
    attempt = make_attempt(
        store, run, task, start=start + 2, status=attempt_status,
        evidence=facts(model=model, status=attempt_status, cost=".1", elapsed=20),
    )
    accepted = attempt
    if retry:
        accepted = make_attempt(store, run, task, start=start + 3, attempt_no=2,
                                evidence=facts(model=model, cost=".1"))
    store.update_task(task, status="done" if passed else "failed",
                      accepted_attempt_id=accepted if passed else None)
    if predict:
        store.update_attempt(attempt, pred_source="bundled", pred_ms=30,
                             pred_cost=.2, pred_success=.8, pred_quality=.99)
    if review:
        make_attempt(store, run, start=start + 1, role="planner", evidence=facts(cost=".2"))
        make_attempt(store, run, start=start + 4, role="reviewer", evidence=facts(cost=".3"))
    if case:
        store.add_bench_result(
            bench_id=bench_id, suite="routine", case_id=case, config="synthetic", repeat_no=0,
            case_hash=case_hash or case, hidden_hash="hidden", run_id=run,
            passed=None if passed is None else int(passed), score=None if passed is None else int(passed),
            created_at=label_at if label_at is not None else start + 9,
        )
    elif passed is not None:
        check_id = check(store, run, passed=passed, cmd="pytest")
        store.conn.execute("UPDATE checks SET created_at=? WHERE id=?",
                           (label_at if label_at is not None else start + 7, check_id))
        store.conn.commit()
    return run


def bench(store):
    return store.create_bench(suite="routine", created_at=1, grader_profile="claude:reviewer",
                              prompts_hash="rubric-v1", orch_commit="revision")


def analyze_fixture(store, *, cutoff=1000, until=None, pool=False, policy=POLICY):
    data = collect(store, FILTERS, cutoff, until, "exact")
    return analyze(data, cutoff=cutoff, until=until, level="exact",
                   benchmark_pool=pool, policy=policy)


def test_binomial_uncertainty_and_missingness():
    assert wilson(5, 10) == pytest.approx([.23659309, .76340691])
    assert wilson(0, 10) == pytest.approx([0, .2775328])
    assert wilson(10, 10) == pytest.approx([.7224672, 1])
    assert wilson(0, 0) is None
    assert wilson(50, 100)[1] < wilson(5, 10)[1]
    estimate = binary([True, False, None, None], .95, "run")
    assert estimate["coverage"] == .5 and estimate["estimate"] == .5
    sparse = quantiles(range(20), .95, independent=True)
    assert sparse["p50"]["estimate"] == 9
    assert sparse["p95"]["interval"][1] is None
    assert quantiles([], .95, independent=True)["p50"]["estimate"] is None
    assert cost_per_success([], .95, 20)["estimate"] is None


def test_cutoff_uses_available_evidence_and_frozen_dispatch_target(store):
    add_run(store, 100, passed=True)
    add_run(store, 200, passed=False)
    add_run(store, 300, passed=None)
    add_run(store, 980, passed=True, label_at=1010)
    add_run(store, 1050, passed=True)
    add_run(store, 1070, passed=True, predict=False)
    add_run(store, 1400, passed=False, label_at=1550)
    result = analyze_fixture(store, until=1500)
    assert result["split_exclusions"]["unfinished_or_late_evidence"] == 2
    cohort, = result["cohorts"].values()
    train = cohort["training"]
    assert train["independent_success"]["estimate"] == .5
    assert train["independent_success"]["labeled"] == 2
    assert train["independent_success"]["missing"] == 1
    assert cohort["evaluation"]["verification_backtest"]["calibrated"]["brier"] == .25
    diagnostics = cohort["evaluation"]["dispatch_diagnostics"]["metrics"]
    assert diagnostics["subprocess_ms"]["frozen_predictor"]["mae"] == 10
    assert diagnostics["subprocess_ms"]["calibrated_same_rows"]["mae"] == 0
    assert diagnostics["subprocess_ms"]["missing_forecasts_on_observed"] == 1
    assert diagnostics["cli_cost_usd"]["frozen_predictor"]["mae"] == .1
    assert diagnostics["acceptance"]["frozen_predictor"]["brier"] == pytest.approx(.04)
    assert "insufficient_task_overlap" in cohort["reasons"]


def test_future_alias_bridge_cannot_refit_training_case_families(store):
    suite = bench(store)
    add_run(store, 100, case="old-a", case_hash="first", bench_id=suite)
    add_run(store, 200, case="old-b", case_hash="second", bench_id=suite, passed=False)
    add_run(store, 300, case="repeat-a", case_hash="first", bench_id=suite)
    add_run(store, 1020, case="old-a", case_hash="second", bench_id=suite)
    add_run(store, 1060, case="another-rename", case_hash="second", bench_id=suite)
    add_run(store, 1100, case="new", case_hash="third", bench_id=suite)
    backtest = analyze_fixture(store, until=2000, pool=True)
    cohort, = backtest["cohorts"].values()
    assert backtest["split_exclusions"]["case_family_seen_before_cutoff"] == 2
    assert cohort["training"]["independent_benchmark_cases"] == 2
    assert cohort["training"]["exclusions"]["repeated_case_family"] == 1
    assert cohort["evaluation"]["independent_benchmark_cases"] == 1
    training_only = analyze_fixture(store, pool=True)["cohorts"]
    assert cohort["fit"] == next(iter(training_only.values()))["fit"]


def test_matched_new_cases_can_validate_with_declared_synthetic_thresholds(store):
    suite = bench(store)
    for index, start in enumerate((100, 200, 1100, 1200)):
        add_run(store, start, case=f"case{index}", bench_id=suite)
        add_run(store, start + 20, case=f"case{index}", bench_id=suite, model=OTHER, passed=False)
    result = analyze_fixture(store, until=2000, pool=True)
    assert len(result["cohorts"]) == 2
    assert {c["readiness"] for c in result["cohorts"].values()} == {"calibration_validated"}
    pair, = result["comparisons"]
    assert pair["comparison_eligible"]
    assert pair["training"]["labeled_matched_cases"] == 2
    assert pair["evaluation"]["labeled_matched_cases"] == 2
    assert abs(pair["training"]["difference_left_minus_right"]) == 1
    interval = pair["training"]["interval"]
    assert interval[0] < 0 < interval[1]
    assert max(abs(bound) for bound in interval) == 1



def test_disjoint_cases_and_unversioned_alias_prevent_claims(store):
    suite = bench(store)
    for index in range(2):
        add_run(store, 100 + index * 100, case=f"left{index}", bench_id=suite)
        add_run(store, 120 + index * 100, case=f"right{index}", bench_id=suite, model=OTHER)
        add_run(store, 140 + index * 100, case=f"left{index}", bench_id=suite, model="sonnet")
    result = analyze_fixture(store, pool=True)
    assert result["comparisons"]
    assert not any(p["comparison_eligible"] for p in result["comparisons"])
    assert any("insufficient_task_overlap" in p["reasons"] for p in result["comparisons"])
    assert any(c["kind"] == "identity_uncertain" for c in result["cohorts"].values())


def test_finite_retry_cost_and_censored_duration_are_run_scoped(store):
    run = add_run(store, 100, review=True, retry=True, attempt_status="timeout")
    add_run(store, 200, passed=False, review=True)
    result = analyze_fixture(store)
    cohort, = result["cohorts"].values()
    train = cohort["training"]
    assert train["attempts"] == 3
    assert train["independent_runs"] == 2
    assert train["rates"]["retry"]["positive"] == 1
    assert train["rates"]["timeout"]["positive"] == 1
    assert train["latency_ms"]["attempt_distributions"]["subprocess"]["coverage"]["censored"] == 1
    assert train["latency_ms"]["whole_run"]["execution_makespan"]["p50"]["estimate"] == 3000
    assert "missing_same_basis_cost_evidence" in train["reasons"]
    assert "censored_durations" in train["reasons"]
    cost = train["cost"]["retry_and_review_inclusive"]
    assert cost["recorded_attempt_costs"]["attempts"] == 7
    assert cost["complete_runs_by_basis"]["cli_reported"]["USD"]["complete_runs"] == 1
    assert cost["complete_runs_by_basis"]["cli_reported"]["USD"]["cost_per_verified_success"] is None
    assert not train["cost"]["actual_billed_available"]

    complete = build(store, EvidenceFilters(role="worker", run_id=run), cutoff=1000, until=None)
    summary = next(iter(complete["analysis"]["cohorts"].values()))["training"]
    assert summary["cost"]["retry_and_review_inclusive"]["recorded_attempt_costs"]["attempts"] == 4


def test_unaligned_mixed_model_run_cannot_double_count_verified_success(store):
    run = add_run(store, 100)
    task = make_task(store, run, "other")
    make_attempt(store, run, task, start=104, evidence=facts(model=OTHER))
    result = analyze_fixture(store)
    assert len(result["cohorts"]) == 2
    for cohort in result["cohorts"].values():
        assert cohort["training"]["independent_success"]["labeled"] == 0
        assert cohort["training"]["exclusions"]["unaligned_worker_run"] == 1


def test_versioned_artifact_round_trip_stable_and_exclusive(store, tmp_path):
    add_run(store, 100)
    arguments = {"cutoff": 1000, "until": None, "data_kind": "synthetic"}
    before = report(store, FILTERS, observations=True)
    artifact = build(store, FILTERS, **arguments, created_at="2026-01-01T00:00:00Z")
    repeated = build(store, FILTERS, **arguments, created_at="2026-01-02T00:00:00Z")
    assert artifact["analysis_sha256"] == repeated["analysis_sha256"]
    assert SECRET not in json.dumps(artifact)
    output = tmp_path / "artifact.json"
    save(output, artifact)
    assert load(output) == artifact
    with pytest.raises(FileExistsError):
        save(output, repeated)
    assert report(store, FILTERS, observations=True) == before
    artifact["analysis"]["scoped_runs"] += 1
    output.write_text(json.dumps(artifact))
    with pytest.raises(ValueError, match="hash mismatch"):
        load(output)


def test_cli_uses_explicit_db_and_preserves_schema_and_bytes(tmp_path, capsys):
    path = tmp_path / "analysis.sqlite"
    store = Store(path)
    add_run(store, 100)
    store.close()
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    result = tmp_path / "result.json"
    arguments = ["models", "calibrate", "--db", str(path), "--cutoff", "1970-01-02",
                 "--data-kind", "synthetic", "--output", str(result)]
    assert main(arguments) == 0
    assert "insufficient" in capsys.readouterr().out
    assert main(["models", "calibration", "show", str(result), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["evidence_kind"] == "synthetic"
    assert main(arguments[:-1] + [str(path)]) == 2
    assert hashlib.sha256(path.read_bytes()).hexdigest() == checksum
    assert main(["models", "calibrate", "--cutoff", "1970-01-02", "--output", str(result)]) == 2
    older = Store(path)
    older.conn.execute("PRAGMA user_version = 3")
    older.close()
    assert main(arguments) == 2
    read_only = Store(path, read_only=True)
    assert read_only.schema_version() == 3
    read_only.close()


def test_cost_per_success_includes_labeled_failed_run_and_shared_review_once(store):
    add_run(store, 100, review=True, retry=True)
    add_run(store, 200, review=True, passed=False)
    cohort, = analyze_fixture(store)["cohorts"].values()
    cost = cohort["training"]["cost"]
    with_review = cost["retry_and_review_inclusive"]["complete_runs_by_basis"]["cli_reported"]["USD"]
    without_review = cost["retry_inclusive_excluding_review"]["complete_runs_by_basis"]["cli_reported"]["USD"]
    assert with_review["complete_runs"] == 2
    assert with_review["cost_per_verified_success"]["estimate"] == "1.3"
    assert without_review["cost_per_verified_success"]["estimate"] == "0.7"
    assert with_review["cost_per_verified_success"]["interval"] is None


def test_defaults_refuse_insufficient_matched_interval_precision(store):
    suite = bench(store)
    for index in range(20):
        add_run(store, 50 + index * 30, case=f"case{index}", bench_id=suite)
        add_run(store, 65 + index * 30, case=f"case{index}", bench_id=suite,
                model=OTHER, passed=index >= 10)
    result = analyze_fixture(store, pool=True, policy=Policy())
    pair, = result["comparisons"]
    assert "insufficient_paired_precision" in pair["reasons"]
    assert not pair["comparison_eligible"]
    assert pair["training"]["difference_left_minus_right"] is None


def test_distinct_evaluation_protocols_refuse_comparison(store):
    run = add_run(store, 100)
    add_run(store, 200, model=OTHER)
    config = json.loads(store.run(run)["config_json"])
    config["checks"] = ["another-external-check"]
    store.update_run(run, config_json=json.dumps(config))
    result = analyze_fixture(store)
    assert "evaluation_protocol_mismatch" in result["reasons"]
    assert result["comparisons"] == []


def test_done_with_unrecorded_acceptance_link_is_missing(store):
    run = add_run(store, 100)
    task = store.tasks(run)[0]
    store.update_task(task["id"], accepted_attempt_id=None)
    cohort, = analyze_fixture(store)["cohorts"].values()
    assert cohort["training"]["rates"]["acceptance"]["missing"] == 1
    error = cohort["training"]["dispatch_diagnostics"]["metrics"]["acceptance"]["frozen_predictor"]
    assert error["n"] == 0 and error["brier_interval"] is None
