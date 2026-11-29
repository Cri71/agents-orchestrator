"""Cold-start recommendations respect recorded hard admission and evidence boundaries."""

import json
from contextlib import closing
from dataclasses import asdict, replace

import pytest
from test_codex_attestation import PROFILE as HIGH
from test_codex_attestation import catalog
from test_requested_profile import observation
from test_shadow_router import A, verified_environment
from test_shadow_router import catalog as claude_catalog

from orch import registry
from orch.admission import BudgetState, CostEvidence, RequiredReserves
from orch.calibration import digest
from orch.cli import main
from orch.cold_start import (
    DEFAULT,
    CalibrationSnapshot,
    ColdStartPolicy,
    HistoricalProjection,
    TaskHints,
    advise,
    apply_hints,
    assess,
    replay_features,
    task_features,
)
from orch.config import Config
from orch.eligibility import (
    Environment,
    LocalEvidence,
    LocalScope,
    ProfilePin,
    Requirement,
    TaskRequirements,
)
from orch.planner import PlannedTask
from orch.ranking import MetricEvidence, RankingEvidence
from orch.requested_calibration import FRESHNESS_SECONDS, report
from orch.requested_evidence import artifact
from orch.router import ShadowRouter, _digest, encode
from orch.store import Store

LOW = replace(HIGH, effort="low")
IDENTITY = ("openai", HIGH.model, HIGH.model)
CANDIDATES = (HIGH, LOW)
CONTEXT = {"subrole": "worker", "workspace": "worktree", "permission_profile": "edit-sandbox",
           "task": {"type": "fix", "difficulty": "easy", "size": "s", "depth": 1, "depends_on": [],
                    "tags_source": "planner"}}
TASK = PlannedTask("t", "private prompt", "private title", files=["private.py"],
                   type="fix", difficulty="easy", size="s", tags_source="planner")
ROLE = Requirement("worker", "task_metadata")
BASE = TaskRequirements(ROLE, difficulty=Requirement("easy", "explicit"), workspace=Requirement("worktree", "verified_environment"),
                        permission=Requirement("edit-sandbox", "verified_environment"))
UNLIMITED = BudgetState(None, 0, 0)
NO_RESERVES = RequiredReserves()
QUOTE = {p: CostEvidence(.03, "estimate", "fixture", "price", "prediction") for p in CANDIDATES}


def fixture_decision(*, policy=DEFAULT, ranking="balanced", requirements=BASE, candidates=CANDIDATES,
                     budget=UNLIMITED, reserves=NO_RESERVES, quotes=QUOTE,
                     expired=False, metrics=None, context=None, task=TASK):
    snapshot = catalog()
    extras = {}
    if A in candidates:
        combined = snapshot.as_dict()
        other = claude_catalog().as_dict()
        combined["models"].append(next(m for m in other["models"] if m["model_id"] == A.model))
        combined["sources"].append(next(source for source in other["sources"] if source["id"] == "fake-local"))
        snapshot = registry.parse(combined)
        original = verified_environment()["claude"]
        claude_scope = replace(original.scope, workspace="worktree")
        extras["claude"] = replace(original, scope=claude_scope, workspace="worktree",
                                   evidence=(replace(original.evidence[0], scope=claude_scope),))
    cfg = Config(router="shadow", ranking_policy=ranking, cold_start=policy)
    scope = LocalScope("codex", "test", "0.172.0", "edit-sandbox", "worktree")
    evidence = LocalEvidence(IDENTITY, scope, 5 if expired else 30, "fixture", available=True,
                             efforts=("low", "high"), context_tokens=5, capabilities=(("image_input", False),))
    env = Environment(10, scope, "0.172.0", "edit-sandbox", "worktree", evidence=(evidence,))
    record = ShadowRouter(snapshot, cfg).observe(
        candidates, task, None, context or CONTEXT, requirements=requirements,
        environments={**extras, "codex": env}, budget=budget,
        estimates=quotes, ranking_evidence=metrics, reserves=reserves,
    )
    return snapshot, record


@pytest.mark.parametrize(("type_", "difficulty", "size", "files", "depth", "want"), [
    ("fix", "easy", "xs", 1, 1, "trivial"),
    ("fix", "easy", "s", 1, 1, "simple"),
    ("docs", "easy", "s", 1, 1, "simple"),
    ("fix", "hard", "m", 3, 3, "complex"),
    ("code", "medium", "m", 6, 1, "complex"),
    ("research", "medium", "m", 2, 1, "moderate"),
    ("code", "hard", "m", 2, 1, "complex"),
    ("docs", "easy", "l", 1, 1, "unknown"),
    (None, None, None, 0, 1, "unknown"),
])
def test_metadata_assessment(type_, difficulty, size, files, depth, want):
    task = replace(TASK, type=type_, difficulty=difficulty, size=size, depth=depth,
                   files=[f"private{i}.py" for i in range(files)])
    features = task_features(CONTEXT, task, TaskHints(verification="deterministic", difficulty=difficulty))
    assert features.category.source == ("planner" if type_ else "unknown")
    assert features.verification.source == "operator"
    assert assess(features).complexity == want
    assert "private" not in json.dumps(asdict(features))


def test_conflicting_metadata_is_unknown():
    context = {**CONTEXT, "requirements": asdict(replace(BASE, size=Requirement("l", "explicit")))}
    features = task_features(context, TASK, TaskHints(file_count=3, consequence="high"))
    assert features.size.source == "explicit"
    assert set(features.conflicts) == {"size", "file_count"}
    assert assess(features).uncertainty == "conflicting"


def test_cold_start_shadow_and_offline_replay(tmp_path, capsys):
    snapshot, old = fixture_decision(policy=None)
    _, record = fixture_decision(candidates=(LOW, HIGH))
    advice = record.pop("cold_start")
    assert record["recommendation"] == old["recommendation"] == asdict(HIGH)
    assert record["ranking"] == old["ranking"]
    assert advice == fixture_decision()[1]["cold_start"]
    assert advice["experimental"]["recommended"] == asdict(LOW)
    assert advice["experimental"]["reason"] == "cold_start_effort_preference"
    assert advice["baseline"]["reason"] == "canonical_identity"
    assert advice["dispatch_changed"] is False
    reg, path = tmp_path / "registry.json", tmp_path / "decision.json"
    reg.write_text(snapshot.payload)
    path.write_text(json.dumps({**record, "cold_start": advice}))
    assert main(["routing", "cold-start", "--decision", str(path), "--registry", str(reg)]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed.pop("recorded") == {"recommendation": asdict(HIGH), "reason": "canonical_identity"}
    assert parsed.pop("replay") == "recorded"
    assert parsed.pop("cold_start_sha256") == record["cold_start_sha256"]
    assert parsed == json.loads(json.dumps(advice))
    assert main(["routing", "cold-start", "--decision-id", "1", "--registry", str(reg)]) == 2
    db = tmp_path / "forbidden.db"
    assert main(["--db", str(db), "run", "--router", "rules", "--cold-start", "default", "x"]) == 2
    assert not db.exists()
    with pytest.raises(ValueError):
        Config(router="rules", cold_start=DEFAULT)


@pytest.mark.parametrize("claim", [
    {"pin": Requirement(ProfilePin(model="unknown"), "explicit")},
    {"pin": Requirement(ProfilePin(effort="high"), "explicit")},
    {"context_tokens": Requirement(10**8, "explicit")},
    {"capabilities": (Requirement("image_input", "explicit"),)},
    {"tools": (Requirement("shell", "explicit"),)},
    {"quality_floor": Requirement(.9, "explicit")},
])
def test_aggressive_preference_preserves_hard_constraints(claim):
    _, record = fixture_decision(requirements=replace(BASE, **claim))
    experimental = record["cold_start"]["experimental"]
    assert experimental["recommended"] != asdict(LOW)
    assert experimental["excluded"] == record["ranking"]["excluded"]


def test_budget_and_attestation_facts_remain_binding():
    _, expired = fixture_decision(expired=True)
    assert expired["abstained"] and "evidence_expired" in expired["candidates"][0]["reasons"]
    assert expired["cold_start"]["experimental"]["recommended"] is None
    _, invalid = fixture_decision(candidates=(HIGH, replace(LOW, effort="xhigh")))
    assert invalid["cold_start"]["experimental"]["recommended"] == asdict(HIGH)
    _, reserved = fixture_decision(
        budget=BudgetState(.05, 0, 0),
        reserves=RequiredReserves("required", (CostEvidence(.02, "estimate", "review"),)),
        quotes={**QUOTE, LOW: CostEvidence(.031, "estimate", "worker")},
    )
    assert reserved["cold_start"]["experimental"]["recommended"] == asdict(HIGH)
    assert reserved["candidates"][1]["budget_admission"]["status"] == "rejected"
    _, unknown = fixture_decision(budget=BudgetState(.1, 0, 0), quotes={HIGH: QUOTE[HIGH]})
    assert unknown["cold_start"]["experimental"]["recommended"] == asdict(HIGH)


def test_preferences_do_not_override_existing_ranking_or_cross_families():
    for ranking in ("cost", "latency", "performance"):
        _, record = fixture_decision(ranking=ranking)
        assert record["cold_start"]["experimental"]["reason"] == "canonical_identity"
    for name in ("latency_ms", "reliability"):
        measured = {p: RankingEvidence(**{name: (MetricEvidence(.5, "same basis", "ref"),)}) for p in CANDIDATES}
        _, record = fixture_decision(metrics=measured)
        assert record["cold_start"]["preference_reason"] == "comparable_performance_available"
    _, priced = fixture_decision(quotes={**QUOTE, LOW: replace(QUOTE[LOW], usd=.04)})
    assert priced["cold_start"]["experimental"]["recommended"] == asdict(HIGH)
    assert priced["cold_start"]["experimental"]["reason"] == "cost_usd"
    _, disabled = fixture_decision(policy=ColdStartPolicy(()))
    assert disabled["cold_start"]["experimental"]["reason"] == "canonical_identity"
    with pytest.raises(ValueError):
        ColdStartPolicy((("balanced", "simple", "low"), ("balanced", "simple", "high")))
    with pytest.raises(ValueError):
        ColdStartPolicy((), version=2)
    _, custom = fixture_decision(policy=ColdStartPolicy((("cost", "simple", "low"),)), ranking="cost")
    assert custom["cold_start"]["experimental"]["recommended"] == asdict(LOW)
    _, mixed = fixture_decision(candidates=(HIGH, LOW, A))
    assert len(mixed["ranking"]["ordered"]) == 3
    assert mixed["cold_start"]["preference_reason"] == "incomparable_effort_settings"
    assert mixed["cold_start"]["experimental"]["recommended"] == mixed["recommendation"]


def test_artifact_readiness_digest_scope_and_time():
    snapshot, record = fixture_decision()
    rows = []
    for phase, start in enumerate((1000, 2300)):
        for idx in range(24):
            family = f"{phase}-{idx}"
            for p, latency in ((LOW, 200), (HIGH, 50)):
                row = observation(f"{family}-{p.effort}", family=family, case=family, effort=p.effort,
                                  start=start + idx)
                row["scope"].update(registry=snapshot.content_hash, workspace="worktree", permission="edit-sandbox")
                invocation = row["attempts"][0]
                invocation.update(requested={"model": p.model, "effort": p.effort},
                                  confirmed={"model": p.model, "effort": p.effort}, wall_ms=latency)
                rows.append(row)
    data = artifact(rows)
    bindings = {key: rows[0]["scope"][key] for key in ("implementation", "protocol", "environment")}
    bindings["evaluator"] = rows[0]["evaluator"]
    cutoff, until = 2000, 3000
    ref = digest(report(data, cutoff=cutoff, until=until))
    lookup = Source(CalibrationSnapshot(data, cutoff, until))
    context = {**record["context"], "identity_policy": "request_verified", "authentication": "subscription",
               "cli_versions": {"codex": "0.172.0"}, "topology": "fanout", "evaluated_at": until + 1}
    features = task_features(context, TASK, TaskHints(reversibility="reversible"))
    for updates, expected in [
        ({}, "ready"),
        ({"identity_policy": "provider_confirmed"}, "incompatible_identity_scope"),
        ({"subrole": "reviewer"}, "incompatible_identity_scope"),
        ({"evaluated_at": until - 1}, "unavailable_at_decision_time"),
        ({"evaluated_at": 1500 + FRESHNESS_SECONDS}, "stale_training"),
        ({"cli_versions": {"codex": "0.173.0"}}, "incompatible_candidate_scope"),
        ({"authentication": "api-key"}, "incompatible_comparison_scope"),
    ]:
        result = advise({**record, "context": {**context, **updates}}, snapshot, DEFAULT, features, lookup=lookup, reviewed_digest=ref, scope_bindings=bindings)
        assert result["history"]["status"] == expected
        assert result["history"]["projected_dimensions"] == (("latency_ms", "reliability") if expected == "ready" else ())
        assert result["experimental"]["recommended"] == asdict(HIGH if expected == "ready" else LOW)
    mismatch = advise({**record, "context": context}, registry.load(), DEFAULT, features,
                      lookup=lookup, reviewed_digest=ref, scope_bindings=bindings)
    assert mismatch["history"]["status"] == "incompatible_registry"
    assert mismatch["history"]["projected_dimensions"] == ()
    existing = {p: RankingEvidence(reliability=(MetricEvidence(1 if p == LOW else 0, "recorded", "ref"),))
                for p in CANDIDATES}
    _, recorded_score = fixture_decision(metrics=existing)
    result = advise({**recorded_score, "context": context}, snapshot, DEFAULT, features,
                    lookup=lookup, reviewed_digest=ref, scope_bindings=bindings)
    assert result["history"]["status"] == "ready"
    assert result["history"]["review"]["comparison"]["matched_training"] == 24
    assert result["history"]["projected_dimensions"] == ()
    assert result["experimental"]["recommended"] == asdict(LOW)
    assert result["experimental"]["reason"] == "reliability"
    sparse = artifact(rows[:2])
    lookup = Source(CalibrationSnapshot(sparse, cutoff, until))
    ref = digest(report(sparse, cutoff=cutoff, until=until))
    result = advise({**record, "context": context}, snapshot, DEFAULT, features, lookup=lookup, reviewed_digest=ref, scope_bindings=bindings)
    assert result["history"]["status"] == "insufficient_comparable_evidence"
    assert result["historical_ranking"] is None


class Source:
    def __init__(self, value):
        self.value = value

    def snapshot(self):
        return self.value


@pytest.mark.parametrize(("data", "approved", "reason"), [
    (HistoricalProjection("ready", ((LOW, RankingEvidence(latency_ms=(MetricEvidence(1, "fake", "ref"),))),)),
     "1" * 64, "invalid_or_unreviewed_snapshot"),
    (CalibrationSnapshot({"rows": [], "sha256": "1" * 64}, 2000, 3000), "1" * 64,
     "invalid_or_unreviewed_snapshot"),
    (CalibrationSnapshot(artifact([]), 2000, 3000), "1" * 64, "invalid_or_unreviewed_snapshot"),
    (CalibrationSnapshot(artifact([]), 2000, 3000), None, "review_required"),
])
def test_evidence_source_cannot_self_authorize(data, approved, reason):
    snapshot, record = fixture_decision()
    result = advise(record, snapshot, DEFAULT, task_features(record["context"], TASK),
                    lookup=Source(data), reviewed_digest=approved, scope_bindings={
                        "implementation": "1" * 40, "protocol": "2" * 64,
                        "environment": "3" * 64, "evaluator": "4" * 64,
                    })
    assert result["history"]["status"] == reason
    assert result["historical_ranking"] is None
    assert result["experimental"]["recommended"] == asdict(LOW)


def test_unconfirmed_or_conflicting_small_task_cannot_get_low():
    _, record = fixture_decision(requirements=replace(BASE, difficulty=None))
    advice = record["cold_start"]
    assert advice["assessment"]["reasons"] == ("unconfirmed_small_change",)
    assert advice["experimental"]["recommended"] == asdict(HIGH)
    task = task_features(record["context"], TASK, TaskHints(difficulty="hard"))
    assert (task.difficulty.value, task.difficulty.source) == ("easy", "planner")
    assert assess(task).uncertainty == "conflicting"
    task = task_features(record["context"], replace(TASK, depth=None), TaskHints(difficulty="easy"))
    assert assess(task).complexity == "unknown"


def test_advisory_failure_keeps_baseline(monkeypatch):
    from orch import cold_start

    snapshot, baseline = fixture_decision(policy=None)

    def broken(*args, **kwargs):
        raise RuntimeError("sensitive details")

    monkeypatch.setattr(cold_start, "advise", broken)
    _, decision = fixture_decision()
    assert decision.pop("cold_start") == {"version": cold_start.VERSION, "status": "observer_error",
                                          "dispatch_changed": False}
    decision.pop("cold_start_sha256")
    assert decision == baseline
    assert baseline["registry_hash"] == snapshot.content_hash


def test_replay_does_not_rewrite_saved_advice(tmp_path, capsys):
    snapshot, record = fixture_decision()
    reg, saved = tmp_path / "registry.json", tmp_path / "decision.json"
    hints = tmp_path / "hints.json"
    reg.write_text(snapshot.payload)
    hints.write_text('{"difficulty":"hard"}')
    command = ["routing", "cold-start", "--decision", str(saved), "--registry", str(reg)]
    saved.write_text(json.dumps(record))
    assert main([*command, "--hints", str(hints)]) == 0
    changed = json.loads(capsys.readouterr().out)
    assert changed["replay"] == "counterfactual"
    assert changed["experimental"]["recommended"] == asdict(HIGH)
    assert changed["recorded_advice"]["experimental"]["recommended"] == asdict(LOW)
    different = registry.load().as_dict()
    reg.write_text(registry.parse(different).payload)
    assert main(command) == 2
    reg.write_text(snapshot.payload)
    record["cold_start"]["preference_reason"] = "edited"
    saved.write_text(json.dumps(record))
    assert main(command) == 2
    record["cold_start"]["version"] = 1
    saved.write_text(json.dumps(record))
    assert main(command) == 2
    record["cold_start"]["features"]["version"] = 1
    record.pop("cold_start_sha256")
    saved.write_text(json.dumps(record))
    assert main(command) == 0
    legacy = json.loads(capsys.readouterr().out)
    assert legacy["replay"] == "recorded"
    assert legacy["version"] == 1


@pytest.mark.parametrize(("files", "hints", "complexity", "effort", "conflict"), [
    (1, {"verification": "independent"}, "simple", "low", None),
    (5, {"file_count": 1}, "unknown", "high", "file_count"),
    (1, {"file_count": 1, "difficulty": "easy"}, "simple", "low", None),
    (1, {"verification": "unknown", "file_count": None, "difficulty": None}, "simple", "low", None),
    (1, {"dependency_count": 1}, "unknown", "high", "dependency_count"),
    (1, {"dependency_depth": 2}, "unknown", "high", "dependency_depth"),
])
def test_saved_replay_hints_preserve_facts(tmp_path, capsys, files, hints, complexity, effort, conflict):
    task = replace(TASK, files=[f"f{i}.py" for i in range(files)])
    snapshot, record = fixture_decision(task=task)
    reg, hints_path, db = (tmp_path / p for p in ("registry.json", "hints.json", "run.db"))
    reg.write_text(snapshot.payload)
    hints_path.write_text(json.dumps(hints))
    with closing(Store(db)) as store:
        run = store.create_run("synthetic", str(tmp_path), {})
        decision = store.record_abstention(run, None, "worker", encode(record))
    initial = db.read_bytes()
    argv = ["--db", str(db), "routing", "cold-start", "--decision-id", str(decision), "--registry", str(reg)]
    assert main(argv) == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["replay"] == "recorded"
    assert recorded["cold_start_sha256"] == record["cold_start_sha256"]
    for _ in range(2):
        assert main([*argv, "--hints", str(hints_path)]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["replay"] == "counterfactual"
        assert result.pop("recorded_advice") == json.loads(encode(record["cold_start"]))
        assert result.pop("recorded_advice_sha256") == record["cold_start_sha256"]
        assert result["experimental"]["recommended"]["effort"] == effort
        assert result["assessment"]["complexity"] == complexity
        assert result["features"]["file_count"] == {"value": files, "source": "planner"}
        assert result["features"]["difficulty"] == {"value": "easy", "source": "explicit"}
        assert result["features"]["conflicts"] == ([conflict] if conflict else [])
        assert result["hints"] == hints
        if hints.get("verification") == "independent":
            assert result["features"]["verification"] == {"value": "independent", "source": "operator"}
        assert result["version"] == record["cold_start"]["version"]
        expected = advise(record, snapshot, DEFAULT, task_features(record["context"], task, TaskHints(**hints)))
        assert result.pop("recorded") == recorded["recorded"]
        result.pop("replay")
        checksum = result.pop("cold_start_sha256")
        assert checksum == _digest(result)
        result.pop("hints")
        assert result == json.loads(encode(expected))
    assert db.read_bytes() == initial


def test_hints_corroborate_and_supplement_unknowns_without_erasing_conflicts():
    task = replace(TASK, files=[], depends_on=None, depth=None)
    ctx = {**CONTEXT, "requirements": asdict(replace(BASE, difficulty=None))}
    saved = task_features(ctx, task)
    hints = TaskHints(file_count=1, dependency_count=0, dependency_depth=1, difficulty="easy")
    merged = apply_hints(saved, hints)
    assert merged == task_features(ctx, task, hints)
    assert merged.difficulty == saved.difficulty
    assert merged.difficulty_corroborated_by == "operator"
    for name in ("file_count", "dependency_count", "dependency_depth"):
        assert getattr(merged, name).source == "operator"
    assert assess(merged).complexity == "simple"
    conflict = apply_hints(merged, TaskHints(dependency_depth=2))
    preserved = apply_hints(conflict, TaskHints(dependency_depth=1, verification="manual"))
    assert preserved.conflicts == ("dependency_depth",)
    assert preserved.dependency_depth == merged.dependency_depth
    assert assess(preserved).uncertainty == "conflicting"


@pytest.mark.parametrize(("hint_json", "malformed_snapshot"), [
    ('{"file_count":true}', False),
    ('{"dependency_depth":-1}', False),
    ('{"verification":"unverified-value"}', False),
    ('{"unknown_key":1}', False),
    ('{"file_count":1}', True),
    (None, True),
])
def test_replay_rejects_malformed_hints_and_features(tmp_path, capsys, hint_json, malformed_snapshot):
    snapshot, record = fixture_decision()
    reg, decision, hints = (tmp_path / p for p in ("registry.json", "decision.json", "hints.json"))
    reg.write_text(snapshot.payload)
    if malformed_snapshot:
        record["cold_start"]["features"]["file_count"]["value"] = True
        record["cold_start_sha256"] = _digest(record["cold_start"])
    decision.write_text(encode(record))
    argv = ["routing", "cold-start", "--decision", str(decision), "--registry", str(reg)]
    if hint_json is not None:
        hints.write_text(hint_json)
        argv += ["--hints", str(hints)]
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "invalid decision" in captured.err


def test_legacy_replay_preserves_unknown_scope_and_measured_ranking(tmp_path, capsys):
    metrics = {p: RankingEvidence(latency_ms=(MetricEvidence(i, "recorded", "ref"),))
               for i, p in enumerate((HIGH, LOW), start=1)}
    snapshot, record = fixture_decision(policy=None, metrics=metrics)
    reg, decision, hints = (tmp_path / p for p in ("registry.json", "decision.json", "hints.json"))
    reg.write_text(snapshot.payload)
    decision.write_text(encode(record))
    argv = ["routing", "cold-start", "--decision", str(decision), "--registry", str(reg)]
    assert main(argv) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["features"]["file_count"] == {"value": None, "source": "unknown"}
    hints.write_text('{"file_count":1}')
    assert main([*argv, "--hints", str(hints)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["assessment"]["complexity"] == "simple"
    assert result["preference_reason"] == "comparable_performance_available"
    assert result["experimental"]["recommended"] == asdict(HIGH)
    assert replay_features(result["features"]).file_count.source == "operator"


@pytest.mark.parametrize("options", [
    {"requirements": replace(BASE, pin=Requirement(ProfilePin(effort="high"), "explicit"))},
    {"requirements": replace(BASE, pin=Requirement(ProfilePin(model="unknown"), "explicit"))},
    {"requirements": replace(BASE, tools=(Requirement("shell", "explicit"),))},
    {"expired": True},
    {"budget": BudgetState(.05, 0, 0),
     "reserves": RequiredReserves("required", (CostEvidence(.02, "estimate", "review"),)),
     "quotes": {**QUOTE, LOW: CostEvidence(.031, "estimate", "worker")}},
])
def test_replay_hint_cannot_readmit_excluded_profiles(tmp_path, capsys, options):
    snapshot, record = fixture_decision(**options)
    reg, decision, hints = (tmp_path / p for p in ("registry.json", "decision.json", "hints.json"))
    reg.write_text(snapshot.payload)
    decision.write_text(encode(record))
    hints.write_text('{"file_count":1,"difficulty":"easy","verification":"independent"}')
    assert main(["routing", "cold-start", "--decision", str(decision), "--registry", str(reg),
                 "--hints", str(hints)]) == 0
    replayed = json.loads(capsys.readouterr().out)
    assert replayed["experimental"]["recommended"] != asdict(LOW)
    assert replayed["experimental"]["excluded"] == replayed["recorded_advice"]["experimental"]["excluded"]
