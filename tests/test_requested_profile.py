"""Deterministic operational evidence, with no credentials or provider calls."""

from copy import deepcopy
from dataclasses import replace

import pytest

from orch import cli, codex_account, codex_capability
from orch import requested_calibration as analysis
from orch import requested_evidence as evidence
from orch.calibration import digest
from orch.codex_rules import Invocation
from orch.config import Config
from orch.live_routing import InvocationContextChanged


def invocation(effort="low", *, confirmed=True, status="ok", complete=True):
    profile = {"model": "gpt-moving-alias", "effort": effort}
    return {"id": "1", "backend": "codex", "role": "worker", "requested": profile,
            "confirmed": profile if confirmed else None, "cli_version": "0.172.0", "status": status,
            "started": True, "wall_ms": 50, "timing": "measured",
            "process_status": "ok", "invocation_status": "ok" if confirmed else "failed",
            "usage": {"status": "complete" if complete else "partial", "input_tokens": 100,
                      "output_tokens": 10, "cache_read_tokens": 30, "cache_write_tokens": 4,
                      "reasoning_tokens": None},
            "cost_usd": ".04" if confirmed and complete else None, "envelope_error": {"input": 10, "output": -2},
            "accepted": True, "reviewer_score": 1.0, "reason": None, "context_changes": []}


def observation(name="one", *, effort="low", start=1000, family=None, case=None, controlled=True,
                verdict="functional_pass", reg="registry"):
    row = {"provenance": "controlled" if controlled else "observational",
           "source": digest("batch"), "unit": name, "original_id": f"fixture/{name}",
           "family": digest(family or name) if controlled else None,
           "case": digest(case or name) if controlled else None, "edition": digest(case or name) if controlled else None,
           "evidence": digest(name), "strategy": ("A" if effort == "low" else "B") if controlled else None,
           "scope": {"implementation": "a" * 40, "registry": digest(reg), "protocol": digest("test-protocol"),
                     "environment": digest("operator environment"), "workspace": "shared", "permission": "edit",
                     "topology": "fanout", "auth": "subscription"},
           "task": {"type": "fix", "size": "s", "difficulty": "easy"},
           "started_at": start, "finished_at": start + 10, "available_at": start + 20,
           "execution": "completed", "wall_ms": 10_000, "timing": "measured",
           "attempts": [invocation(effort)], "retries": 0, "abstentions": 0, "unresolved_invocations": 0,
           "artifact": digest("tested revision"), "evaluator": digest("checker")}
    row["id"] = evidence.identity(row)
    row["label"] = ({"observation": row["id"], "verdict": verdict, "protocol": digest("checker"),
                     "artifact": digest("tested revision"), "evidence": digest("CI proof"),
                     "observed_at": start + 11, "available_at": start + 20,
                     "functional_tests": verdict.startswith("functional_"), "integrity": verdict != "integrity_failure"}
                    if verdict else None)
    return row


def assigned(report):
    return [c for c in report["cohorts"] if c["key"]["group"] == "assigned_strategy"]


def test_independent_and_operational_outcomes_are_distinct():
    a = observation(verdict="integrity_failure")
    b = observation("b")
    b["attempts"] = [invocation(confirmed=False, status="codex_invocation_context_changed")]
    b["execution"] = "infrastructure_failure"
    assert analysis.labels(a, 1100) == (None, False, False)
    assert analysis.labels(b, 1100) == (True, True, False)
    assert analysis.compatible_profile(b) is None
    r = assigned(analysis.report(evidence.artifact([a, b]), cutoff=1100))[0]
    assert r["functional_success"]["labeled"] == 1
    assert r["independently_verified_success"]["positive"] == 1
    assert r["operational_success"]["positive"] == 0
    assert r["cost_per_verified_success"]["estimate"] is None
    assert r["time_ms_per_verified_success"]["estimate"] == "20000"


def test_attribution_duplicates_and_contradictions(tmp_path):
    base = observation(verdict=None)
    labelled = observation()
    one = evidence.artifact([base])
    stored = evidence.attach(one, base["id"], labelled["label"])
    assert stored == evidence.artifact([labelled, base, deepcopy(labelled)])
    path = tmp_path / "evidence.json"
    evidence.save(path, stored)
    evidence.save(path, stored)
    assert evidence.load(path) == stored
    for label in (observation(verdict="functional_failure")["label"],
                  {**labelled["label"], "observation": digest("other run")},
                  {**labelled["label"], "functional_tests": False},
                  {**labelled["label"], "artifact": digest("wrong artifact")},
                  {**labelled["label"], "protocol": digest("wrong evaluator")}):
        with pytest.raises(ValueError):
            evidence.attach(stored if label["functional_tests"] else one, base["id"], label)
    with pytest.raises(ValueError, match="conflicting duplicate"):
        evidence.artifact([base, {**base, "wall_ms": 7}])
    with pytest.raises(ValueError):
        evidence.save(path, one)


def test_missing_independent_labels_and_censored_timing_stay_unknown():
    a = observation(verdict=None)
    assert analysis.labels(a, 1200) == (None, None, None)  # Reviewer score and attempt acceptance are present.
    b = observation("other", verdict="functional_failure")
    b["timing"] = "censored"
    b["attempts"][0].update(timing="censored")
    r = assigned(analysis.report(evidence.artifact([a, b]), cutoff=1200))[0]
    assert r["censored_wall"] == r["censored_execution"] == 1
    assert r["wall_ms"]["n"] == 1
    assert r["resources"]["uncached_input_tokens"]["p50"]["estimate"] == 66
    assert not r["time_ms_per_verified_success"]["complete"]
    assert r["independently_verified_success"]["missing"] == 1


def test_family_dedup_and_future_labels_do_not_leak():
    a = observation(family="one", case="duplicate")
    a["label"]["available_at"] = 1250
    b = observation("renamed", start=1030, family="renamed-family", case="duplicate")
    c = observation("later", start=1120, family="new-family", case="duplicate")
    d = observation("held", start=1150, family="held-family", case="held")
    r = analysis.report(evidence.artifact([a, b, c, d]), cutoff=1100, until=1300)
    assert r["training_rows"] == 2
    assert r["holdout_rows"] == r["holdout_excluded_rows"] == 1
    s, = assigned(r)
    assert s["units"] == 1 and s["duplicates_within_family"] == 1
    assert s["independently_verified_success"]["labeled"] == 0
    assert s["observations"] == 2
    assert r["readiness"] == "insufficient_comparable_evidence"
    early = analysis.report(evidence.artifact([a]), cutoff=a["available_at"])
    assert early["training_rows"] == early["holdout_rows"] == 0


def test_alias_and_configuration_changes_split_cohorts():
    a = observation("one")
    b = observation("two", reg="changed alias target")
    c = observation("three")
    c["attempts"][0]["cli_version"] = "0.173.0"
    d = observation("four", controlled=False)
    r = analysis.report(evidence.artifact([a, b, c, d]), cutoff=1200)
    profiles = [x for x in r["cohorts"] if x["key"]["group"] == "requested_profile"]
    assert len(profiles) == 4
    assert {x["key"]["provenance"] for x in profiles} == {"observational", "controlled"}
    assert all("observed_model" not in x["key"]["profile"] for x in profiles)
    assert r["live_eligible"] is False
    a["attempts"].append({**invocation("high"), "id": "second"})
    assert analysis.compatible_profile(a) is None


def test_strict_artifact_and_offline_cli_separation(tmp_path):
    from orch.calibration_artifact import load

    file = tmp_path / "observations.json"
    evidence.save(file, evidence.artifact([observation()]))
    with pytest.raises(ValueError):
        load(file)
    out = tmp_path / "report.json"
    assert cli.main(["models", "requested-profile", "report", str(file), "--cutoff", "1970-01-01T01:00:00Z",
                     "--output", str(out)]) == 0
    assert evidence.read(out)["kind"] == analysis.KIND
    evidence.save(tmp_path / "malformed.json", {"kind": evidence.KIND, "rows": [], "sha256": "bad"})
    assert cli.main(["models", "requested-profile", "report", str(tmp_path / "malformed.json"),
                     "--cutoff", "1970-01-01T01:00:00Z", "--output", str(out)]) == 2
    assert cli.main(["run", "--router", "adaptive", "fixture", "--no-tui"]) == 2


def test_context_diagnostics_are_category_only(tmp_path, monkeypatch):
    binary = tmp_path / "private-codex-binary"
    cap = codex_capability.Capability(True, binary, (1,), "0.172.0", reason="supported")
    cfg = Config(cwd=tmp_path)
    monkeypatch.setattr(codex_capability, "_configuration_blockers", lambda: ())
    monkeypatch.setattr(codex_capability, "_binary", lambda _: (binary, (1,)))
    monkeypatch.setenv("CODEX_API_KEY", "private-new-key")
    account = codex_account.Account("api-key", "private-binding", "private-key")
    current = Invocation(cap, account)
    with pytest.raises(InvocationContextChanged) as caught:
        current.require_current(cfg)
    assert caught.value.changes == ("credential_state",)
    assert caught.value.configuration_blockers == ()
    assert "private" not in str(caught.value)
    assert current.context_changes(replace(cfg, permissions="commands")) == ("permission_scope",)
    assert current.context_changes(replace(cfg, codex_args=["private-override"])) == ("invocation_configuration",)
    monkeypatch.setattr(codex_capability, "_binary", lambda _: (binary, (2,)))
    assert current.context_changes(cfg) == ("executable_identity",)
    assert codex_capability.context_changes(cfg, replace(cap, reason="codex_verification_version_unsupported")) == (
        "cli_version",)


def test_frozen_pilot_ingestion_preserves_direct_without_fabricated_store_attempts(tmp_path):
    from test_codex_attestation import catalog

    snapshot = catalog()
    p = observation(verdict="functional_pass")
    model = snapshot.as_dict()["models"][0]["model_id"]
    plan = {"protocol": "test", "rules": {}, "rules_planner": f"codex:{model}:low",
            "rules_reviewer": f"codex:{model}:low", "arms": {"D": [f"codex:{model}:low"]},
            "input_envelope_tokens": 90, "output_envelope_tokens": 12, "timeout_seconds": 80,
            "stall_timeout_seconds": 30, "acceptance_sha256": digest("checker"),
            "codex_binary_sha256": p["scope"]["environment"], "registry_hash": snapshot.content_hash,
            "workspace": "shared", "permission_profile": "edit", "auth": "subscription",
            "implementation_commit": "a" * 40, "seed_commit": "b" * 40,
            "goal_hashes": {"C": digest("goal C")}, "expected_codex_cli_version": "0.172.0",
            "scheduled_order": [["C", "D"]], "order_seed": "example"}
    cell = {"position": 1, "task": "C", "arm": "D", "task_spec_sha256": plan["goal_hashes"]["C"],
            "case_family": "case C", "initial_commit": plan["seed_commit"],
            "implementation_commit": plan["implementation_commit"], "registry_hash": snapshot.content_hash,
            "acceptance_sha256": plan["acceptance_sha256"], "topology": "solo", "workspace": "shared",
            "permission_profile": "edit", "authentication": "subscription", "wall_ms": 10_000,
            "run_identity": "controlled/C-D", "status": "codex_invocation_context_changed",
            "started_at": 1000, "invocations": 1, "launch_attempts": 1, "cli_exit": 1,
            "worker_retries": 0, "planner_retries": 0,
            "acceptance": {"passed": True, "status": "passed", "integrity": True, "exit_code": 0,
                           "tests": {"dependencies": "ok"}, "wall_ms": 3}, "diff": {},
            "attempts": [{"role": "worker", "status": "codex_invocation_context_changed",
                          "requested": {"model": model, "effort": "low"}, "locally_confirmed": None,
                          "cli_version": "0.172.0", "evidence_level": None,
                          "process": {"started": True, "status": "ok", "wall_ms": 9900}, "usage": invocation()["usage"]}]}
    doc = {"evidence_kind": "controlled_phase7a_pilot", "plan_sha256": evidence.digest_document(plan),
           "order_seed": plan["order_seed"], "cells": [cell]}
    original = evidence.ingest_pilot(doc, plan, snapshot, 1100)
    row, = original["rows"]
    assert row["original_id"] == cell["run_identity"] and row["scope"]["topology"] == "solo"
    assert analysis.labels(row, 1200) == (True, True, False)
    assert row["attempts"][0]["cost_usd"] is None
    path = tmp_path / "pilot.json"
    evidence.save(path, original)
    evidence.save(path, evidence.ingest_pilot(doc, plan, snapshot, 1100))
    cell.update(available_at=1012, acceptance_available_at=1020)
    split = evidence.ingest_pilot(doc, plan, snapshot, 1100)
    observation_, = split["rows"]
    assert observation_["available_at"] == 1012
    assert analysis.labels(observation_, 1019) == (None, None, False)
    assert analysis.labels(observation_, 1021) == (True, True, False)
    cell["attempts"][0]["provider_observed"] = {"model": "unverified-provider-claim"}
    with pytest.raises(ValueError, match="provider identity"):
        evidence.ingest_pilot(doc, plan, snapshot, 1100)
    del cell["attempts"][0]["provider_observed"]
    cell["acceptance"]["passed"] = False
    with pytest.raises(ValueError, match="contradictory acceptance"):
        evidence.ingest_pilot(doc, plan, snapshot, 1100)


def test_offline_ranking_only_projects_fresh_matched_evidence():
    from test_codex_attestation import catalog

    snapshot = catalog()
    model = snapshot.as_dict()["models"][0]["model_id"]
    rows = []
    for phase, start in (("train", 1000), ("test", 2500)):
        for i in range(24):
            family = f"{phase}-{i}"
            for effort, duration in (("low", 30), ("high", 60)):
                row = observation(f"{family}-{effort}", effort=effort, start=start + i,
                                  family=family, case=family)
                row["scope"]["registry"] = snapshot.content_hash
                row["attempts"][0]["requested"]["model"] = model
                row["attempts"][0]["wall_ms"] = duration
                rows.append(row)
    data = evidence.artifact(rows)
    sparse = analysis.report(data, cutoff=1021)
    baseline = analysis.demonstrate(sparse, snapshot, model, .03)
    assert baseline["ranking"]["reason"] == "canonical_identity"
    assert baseline["ranking"]["recommended"]["effort"] == "high"
    calibrated = analysis.report(data, cutoff=2000, until=3000)
    comparison, = calibrated["comparisons"]
    assert comparison["ready_for_offline_projection"]
    ref = comparison["comparison_sha256"]
    unreviewed = analysis.demonstrate(calibrated, snapshot, model, .03, ref)
    assert unreviewed["ranking"]["reason"] == "canonical_identity"
    assert unreviewed["projection_used"] is False
    with pytest.raises(ValueError, match="reviewed report digest"):
        analysis.demonstrate(calibrated, snapshot, model, .03, ref, reviewed_report=digest(sparse))
    result = analysis.demonstrate(calibrated, snapshot, model, .03, ref, reviewed_report=digest(calibrated))
    assert result["ranking"]["reason"] == "latency_ms"
    assert result["ranking"]["recommended"]["effort"] == "low"
    assert result["live_eligible"] is False
    assert analysis.report(data, cutoff=2000, freshness_seconds=30)["training_rows"] == 0

    # Reviewing a sparse or stale report cannot override its evidence gates.
    stale = analysis.report(data, cutoff=2000, until=1000 + analysis.FRESHNESS_SECONDS + 100)
    stale_pair, = stale["comparisons"]
    assert "training_stale_at_holdout_end" in stale_pair["reasons"]
    replay = analysis.demonstrate(stale, snapshot, model, .03, stale_pair["comparison_sha256"],
                                  reviewed_report=digest(stale))
    assert replay["projection_used"] is False
    shifted = deepcopy(rows)
    for row in shifted:
        if row["started_at"] >= 2500:
            row["attempts"][0]["cli_version"] = "0.173.0"
    incompatible = analysis.report(evidence.artifact(shifted), cutoff=2000, until=3000)
    changed, = incompatible["comparisons"]
    assert "incompatible_profiles_across_windows" in changed["reasons"]
    for row in rows:
        if row["started_at"] >= 2500:
            row["attempts"][0]["timing"] = "censored"
    censored = analysis.report(evidence.artifact(rows), cutoff=2000, until=3000)
    pair, = censored["comparisons"]
    assert "insufficient_latency_coverage_or_precision" in pair["reasons"]


def test_complete_failed_run_resources_and_missing_launches():
    first, second = observation(), observation("second", verdict="functional_failure")
    second["attempts"][0]["cost_usd"] = ".07"
    summary, = assigned(analysis.report(evidence.artifact([first, second]), cutoff=1100))
    assert summary["cost_per_verified_success"]["estimate"] == "0.11"
    assert summary["time_ms_per_verified_success"]["estimate"] == "20000"
    assert summary["tokens_per_verified_success"]["estimate"] == "220"
    second["unresolved_invocations"] = 1
    missing, = assigned(analysis.report(evidence.artifact([first, second]), cutoff=1100))
    assert missing["tokens_per_verified_success"]["estimate"] is None
    assert missing["cost_per_verified_success"]["estimate"] is None
    assert analysis.compatible_profile(second) is None


@pytest.mark.parametrize("change", [
    lambda row: row["attempts"][0].update(started=False),
    lambda row: row["attempts"][0].update(status="timeout", process_status="timeout", confirmed=None, cost_usd=None),
    lambda row: row["attempts"][0].update(provider_model="false-provider-claim"),
    lambda row: row["attempts"][0].update(context_changes=["Bearer private-header"]),
    lambda row: row["attempts"][0]["usage"].update(cache_read_tokens=101),
    lambda row: row.update(unresolved_invocations=-1),
    lambda row: row.update(execution="cancelled"),
    lambda row: row.update(artifact=digest("wrong-artifact")),
    lambda row: row.update(evaluator=digest("wrong-evaluator")),
])
def test_resealed_malformed_artifact_refused(tmp_path, change):
    row = observation()
    change(row)
    forged = {"kind": evidence.KIND, "rows": [row]}
    path = tmp_path / "forged.json"
    evidence.save(path, {**forged, "sha256": digest(forged)})
    with pytest.raises(ValueError):
        evidence.load(path)


def test_conflicting_source_run_and_old_label_replays():
    base = observation("source")
    renamed = deepcopy(base)
    renamed["unit"] = "new-unit"
    renamed["id"] = evidence.identity(renamed)
    renamed["label"]["observation"] = renamed["id"]
    with pytest.raises(ValueError, match="duplicate source run"):
        evidence.artifact([base, renamed])
    other = observation("elsewhere")
    with pytest.raises(ValueError, match="attribution"):
        evidence.attach(evidence.artifact([{**other, "label": None}]), other["id"], base["label"])


def test_failure_labels_never_supply_missing_integrity_evidence():
    passed = observation()
    passed["label"]["integrity"] = None
    assert analysis.labels(passed, 1100) == (True, None, None)
    failed = observation(verdict="functional_failure")
    failed["label"]["integrity"] = None
    assert analysis.labels(failed, 1100) == (False, False, False)
