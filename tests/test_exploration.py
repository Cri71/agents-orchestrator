"""Offline proposals use the same frozen eligibility, budget and ranking as Rules."""

import json
import math
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, replace
from fractions import Fraction

import pytest
from test_shadow_router import A, B, catalog

from orch import exploration as policy
from orch.admission import BudgetState, CostEvidence, RequiredReserves
from orch.cli import main
from orch.config import Config
from orch.eligibility import (
    Environment,
    LocalEvidence,
    LocalScope,
    ProfilePin,
    Requirement,
    TaskRequirements,
)
from orch.profiles import AgentProfile
from orch.router import ShadowRouter, _digest, encode

UID = "phase9-test-run"
SAFETY = {"consequence": "low", "reversibility": "reversible",
          "exact_model_required": False, "ownership_cleared": True, "requires_abstention": False}


def baseline(size=4, *, role="worker", pin=None, scope="shared", bad=None, cfg=None):
    # Use distinct requested profiles on identical Registry binding where possible.
    profiles = [A, B][:size]
    profiles += [AgentProfile("claude", f"candidate-{i:04}", "medium") for i in range(2, size)]
    source = catalog()
    if size > 2:
        from orch import registry

        data = source.as_dict()
        for profile in profiles[2:]:
            model = source.find("anthropic/candidate-b")
            data["models"].append({**model, "model_id": profile.model})
        source = registry.parse(data)
    cfg = replace(cfg or Config(), router="rules", review=True, topology="fanout", workspace="shared", max_cost=10)
    local_scope = LocalScope("claude", "runtime-fixture", "9.8.7", "edit-sandbox", scope)
    environments, attestations = {}, {}
    for profile in profiles:
        ref = _digest(profile.spec)
        expires = 5 if profile == B and bad == "expired" else 30
        facts = LocalEvidence(("anthropic", profile.model, None), local_scope, expires, ref,
                              available=True, capabilities=(("text_input", True),
                                                            ("text_output", not (profile == B and bad == "capability"))),
                              efforts=("medium",))
        environments[profile] = Environment(
            10, local_scope, "9.8.7", "edit-sandbox", scope,
            evidence=() if profile == B and bad == "invalid_attestation" else (facts,))
        attestations[profile.spec] = [ref]
    req = TaskRequirements(Requirement(role, "task_metadata"),
                           capabilities=(Requirement("text_input", "inferred"),
                                         Requirement("text_output", "inferred")),
                           pin=Requirement(pin, "explicit") if pin else None)
    estimates = {p: CostEvidence(8 if p == B and bad == "budget" else 1, "estimate", "fixture")
                 for p in profiles}
    reserve = RequiredReserves("required", (CostEvidence(3, "estimate", "fixture"),))
    record = ShadowRouter(source, cfg).observe(
        profiles, None, None, {"subrole": role, "workspace": scope, "permission_profile": "edit-sandbox",
                               "read_only": False, "cli_versions": {"claude": "9.8.7"},
                               "evaluated_at": 10, "attestations": attestations},
        requirements=req, environments=environments, budget=BudgetState(10, 0, 1),
        reserves=reserve if role != "reviewer" else RequiredReserves(), estimates=estimates)
    record.update(id=1, run_id=1, task_id=1 if role == "worker" else None,
                  sequence_no=1, role=role, created_at=11)
    return record


def config(record, epsilon=.10, **options):
    return policy.Config(**{"enabled": True, "epsilon": epsilon, "seed": 42,
                            "allow_profiles": tuple(AgentProfile(**c["profile"]).spec
                                                    for c in record["candidates"]), **options})


def evaluate(record, *, safety=SAFETY, settings=None):
    return policy.evaluate(record, settings or config(record), execution_uid=UID, task_safety=safety)


@pytest.mark.parametrize("damage", ["contradictory", "malformed", "candidate_pin", "unknown_version"])
def test_inconsistent_saved_eligibility_cannot_gain_probability(damage):
    record = baseline(2)
    alternative = next(c for c in record["candidates"] if c["profile"] != record["recommendation"])
    spec = AgentProfile(**alternative["profile"]).spec
    eligibility = alternative["constraint_evaluation"]
    check = next(c for c in eligibility["constraints"] if c["name"] == "text_input")
    if damage == "contradictory":
        eligibility["constraints"] += ({**check, "status": "unsupported", "mandatory": False},)
    elif damage == "malformed":
        check["mandatory"] = None
    elif damage == "candidate_pin":
        eligibility["constraints"] += ({**check, "name": "pin"},)
    else:
        eligibility["policy_version"] = True
    proposal = evaluate(record)
    assert proposal["selection_mode"] == "exploration_suppressed"
    assert proposal["distribution"]["probabilities"][spec] == "0"
    assert proposal["proposal_propensity"] == "1"


def test_conflicting_explicit_invocation_requirements_suppress_exploration():
    record = baseline(2)
    record["context"]["requirements"]["workspace"] = asdict(Requirement("worktree", "explicit", False))
    proposal = evaluate(record)
    assert proposal["pool"]["reason"] == "invocation_scope_incompatible"
    assert proposal["proposal_propensity"] == "1"


def test_disabled_and_zero():
    record = baseline()
    for cfg, mode, reason in ((policy.Config(), "disabled", "policy_disabled"),
                              (config(record, 0), "exploitation", "epsilon_zero")):
        result = evaluate(record, settings=cfg)
        assert (result["selection_mode"], result["pool"]["reason"]) == (mode, reason)
        assert result["proposal_propensity"] == "1"
        assert result["randomisation"]["draw"] is None
        assert set(result["distribution"]["probabilities"].values()) == {"0", "1"}


@pytest.mark.parametrize("options", [
    {"epsilon": -1}, {"epsilon": float("nan")}, {"epsilon": float("inf")},
    {"epsilon": float("-inf")}, {"epsilon": .21}, {"max_epsilon": .21},
    {"epsilon": .1, "max_epsilon": .05}, {"version": True}, {"version": 2},
    {"enabled": 1}, {"seed": -1}, {"seed": 2**64}, {"seed": True},
    {"allow_profiles": ["claude"]}, {"allow_profiles": [B.spec, B.spec]},
    {"randomisation": "other"}, {"max_candidate_usd": float("inf")},
    {"task_risk": "all"}, {"enabled": True, "epsilon": .10},
])
def test_invalid_config(options):
    with pytest.raises(ValueError):
        policy.Config(**options)


@pytest.mark.parametrize("size", [2, 4])
@pytest.mark.parametrize("epsilon", [.10, .20, 5e-324])
def test_exact_distribution_and_propensity(size, epsilon):
    record = baseline(size)
    before = encode(record)
    result = evaluate(record, settings=config(record, epsilon))
    probabilities = {k: Fraction(v) for k, v in result["distribution"]["probabilities"].items()}
    preferred = result["pool"]["baseline_preferred"]
    eps = Fraction(str(epsilon))
    assert sum(probabilities.values()) == 1
    assert probabilities.pop(preferred) == 1 - eps
    assert list(probabilities.values()) == [eps / (size - 1)] * (size - 1)
    assert result["proposal_propensity"] == result["distribution"]["probabilities"][result["proposal_candidate"]]
    assert encode(record) == before


def test_empty_missing_and_single_baseline():
    empty = policy.evaluate(baseline(0), execution_uid=UID)
    assert empty["selection_mode"] == "abstention" and empty["distribution"]["probabilities"] == {}
    assert empty["proposal_candidate"] is empty["proposal_propensity"] is None
    missed = baseline(2, pin=ProfilePin(model="absent"))
    assert evaluate(missed)["distribution"]["probabilities"] == dict.fromkeys((A.spec, B.spec), "0")
    single = evaluate(baseline(1))
    assert single["selection_mode"] == "exploration_suppressed"
    assert single["pool"]["reason"] == "no_eligible_alternatives"
    assert single["proposal_propensity"] == "1"


@pytest.mark.parametrize(("settings", "safety", "reason"), [
    ({"pin": ProfilePin(effort="medium")}, SAFETY, "explicit_profile_pin"),
    ({}, {**SAFETY, "consequence": "high"}, "high_risk_or_irreversible"),
    ({}, {**SAFETY, "reversibility": "irreversible"}, "high_risk_or_irreversible"),
    ({}, {}, "unknown_task_risk"),
    ({}, {**SAFETY, "ownership_cleared": False}, "task_execution_restrictions_unverified"),
    ({}, {k: v for k, v in SAFETY.items() if k != "requires_abstention"}, "task_execution_restrictions_unverified"),
    ({}, {**SAFETY, "exact_model_required": True}, "exact_model_required"),
    ({}, {**SAFETY, "requires_abstention": True}, "task_risk_policy_abstention"),
    ({"scope": "worktree"}, SAFETY, "invocation_scope_incompatible"),
    ({"role": "planner"}, SAFETY, "worker_only"),
    ({"role": "reviewer"}, SAFETY, "worker_only"),
])
def test_task_suppression(settings, safety, reason):
    result = evaluate(baseline(**settings), safety=safety)
    assert result["pool"]["reason"] == reason
    assert result["selection_mode"] == "exploration_suppressed" and result["proposal_propensity"] == "1"


def test_saved_conflicting_task_facts_are_preserved():
    record = baseline(2)
    first = policy.freeze(record, execution_uid=UID, task_safety={**SAFETY, "consequence": "high"})
    record["cold_start"] = {"features": first["task_facts"]}
    record["cold_start_sha256"] = _digest(record["cold_start"])
    result = evaluate(record)
    assert result["pool"]["reason"] == "conflicting_task_facts"
    assert result["frozen"]["task_facts"]["consequence"] == {"value": "high", "source": "operator"}


@pytest.mark.parametrize(("bad", "reason"), [
    ("expired", "evidence_expired"), ("invalid_attestation", "capability_unknown"),
    ("capability", "capability_unsupported"), ("budget", "budget_insufficient"),
])
def test_hard_exclusions_have_zero_mass(bad, reason):
    record = baseline(bad=bad)
    result = evaluate(record)
    assert reason in result["pool"]["excluded_candidates"][B.spec]
    assert result["distribution"]["probabilities"][B.spec] == "0"
    assert len(result["pool"]["eligible_alternatives"]) == 2


def test_mandatory_reserve_and_active_costs_are_revalidated():
    record = json.loads(encode(baseline()))
    alternative = next(c for c in record["candidates"] if c["profile"] == asdict(B))
    alternative["budget_admission"]["required_reserves"]["review"] = "disabled"
    assert "mandatory_reviewer_reserve_unverified" in evaluate(record)["pool"]["excluded_candidates"][B.spec]
    record["context"]["budget_state"]["active_reservations"] = 9
    result = evaluate(record)
    assert result["selection_mode"] == "abstention"
    assert set(result["distribution"]["probabilities"].values()) == {"0"}


def test_attestation_reference_and_exploration_cost_limit():
    record = baseline()
    record["context"]["attestations"][B.spec] = [_digest("unrelated receipt")]
    result = evaluate(record, settings=config(record, max_candidate_usd=.5))
    assert result["pool"]["excluded_candidates"][B.spec] == ["applicable_attestation_unverified"]
    assert any(reasons == ["exploration_cost_limit"] for reasons in result["pool"]["excluded_candidates"].values())
    assert result["proposal_propensity"] == "1"


def test_seed_identity_and_concurrent_container_order():
    record = baseline()
    original = evaluate(record)
    reversed_record = {**record, "candidates": list(reversed(record["candidates"]))}
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda r: evaluate(r), [record, reversed_record] * 16))
    for result in results:
        for key in ("frozen", "pool", "randomisation", "distribution", "proposal_candidate"):
            assert result[key] == original[key]
    changed = evaluate({**record, "sequence_no": 2})
    assert changed["randomisation"]["input_sha256"] != original["randomisation"]["input_sha256"]
    another_run = policy.evaluate(record, config(record), execution_uid="other-run", task_safety=SAFETY)
    assert another_run["randomisation"]["input_sha256"] != original["randomisation"]["input_sha256"]
    duplicated = {**record, "candidates": record["candidates"] * 2}
    with pytest.raises(ValueError, match="duplicate candidate"):
        evaluate(duplicated, settings=config(record))


def test_replay_counterfactual_and_tampering(monkeypatch):
    record = baseline()
    original = json.loads(encode(evaluate(record)))
    before = encode(original)
    with monkeypatch.context() as mp:
        mp.setattr(policy, "_sample", lambda *_: pytest.fail("replay sampled again"))
        assert policy.replay(original) is original
    alt = original["pool"]["eligible_alternatives"][0]
    change = policy.counterfactual(original, config(record, .20, seed=99), exclude_profiles=[alt])
    assert change["proposal_kind"] == "counterfactual" and change["counterfactual_of"] == original["sha256"]
    assert change["distribution"]["probabilities"][alt] == "0"
    assert policy.replay(change) is change and encode(original) == before
    removed = policy.counterfactual(original, exclude_profiles=[original["pool"]["baseline_preferred"]])
    assert removed["selection_mode"] == "abstention" and removed["proposal_propensity"] is None
    with pytest.raises(ValueError, match="outside frozen candidates"):
        policy.counterfactual(original, exclude_profiles=["claude:unseen"])
    for key, value in (("proposal_propensity", "1/123"), ("proposal_candidate", "unseen"),
                       ("distribution", {"probabilities": {alt: "1"}, "effective_epsilon": "1/10"}),
                       ("randomisation", {"draw": None})):
        tampered = {**deepcopy(original), key: value}
        with pytest.raises(ValueError, match="digest"):
            policy.replay(tampered)
        tampered["sha256"] = _digest({k: v for k, v in tampered.items() if k != "sha256"})
        with pytest.raises(ValueError):
            policy.replay(tampered)


def test_cli_file_only_and_no_outcome(tmp_path, capsys):
    source, settings, safety, saved = [tmp_path / f"{name}.json" for name in ("decision", "config", "safety", "saved")]
    record = {**baseline(), "actual": {"attempt_id": 5}, "selection": {"slot": "worker-1"},
              "reservation": {"state": "reconciled"}}
    source.write_text(encode(record))
    settings.write_text(encode(asdict(config(record))))
    safety.write_text(encode(SAFETY))
    absent = tmp_path / "never-created.db"
    args = ["--db", str(absent), "routing", "exploration"]
    assert main([*args, "config"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False
    assert main([*args, "evaluate", str(source), "--config", str(settings), "--task-safety", str(safety),
                 "--execution-uid", UID]) == 0
    saved.write_text(capsys.readouterr().out)
    result = json.loads(saved.read_text())
    assert set(result["frozen"]["baseline"]).isdisjoint({"actual", "selection", "reservation"})
    assert main([*args, "replay", str(saved)]) == 0
    assert capsys.readouterr().out == saved.read_text()
    assert main([*args, "counterfactual", str(saved), "--exclude-profile", B.spec]) == 0
    assert json.loads(capsys.readouterr().out)["proposal_kind"] == "counterfactual"
    assert main([*args, "evaluate", str(source)]) == 2  # explicit stable identity required
    assert "execution UID" in capsys.readouterr().err
    assert not absent.exists()


@pytest.mark.parametrize("route", ["off", "shadow", "rules"])
def test_ordinary_entrance_never_loads_policy(route, tmp_path, monkeypatch):
    from orch import cli

    # The CLI parses its ordinary run and opens only the explicit disposable Store.
    # Dispatch is covered by the existing Supervisor differential fake-agent suites.
    def capture(args, _store):
        assert args.router == route
        return 0

    monkeypatch.setattr(cli, "cmd_run", capture)
    monkeypatch.setitem(sys.modules, "orch.exploration", None)
    assert main(["--db", str(tmp_path / "run.db"), "run", "--router", route, "fixture"]) == 0


@pytest.mark.parametrize("size", [2, 3, 5, 10, 50, 100])
def test_seeded_frequency_matrix(size, capsys):
    record = baseline(size)
    frozen = policy.freeze(record, execution_uid=UID, task_safety=SAFETY)
    reordered = policy.freeze({**record, "candidates": list(reversed(record["candidates"]))},
                              execution_uid=UID, task_safety=SAFETY)
    # Use the production distribution and sampler, without duplicating the large
    # decision bundle for every draw. Deliberately keep one zero-mass candidate.
    excluded = ("claude:suppressed",)
    for eps in (0, .01, .05, .10, .20):
        cfg = config(record, eps)
        pool = policy._filter(frozen, cfg, ())
        assert pool == policy._filter(reordered, cfg, ())
        pool["excluded_candidates"].update({key: ["synthetic_exclusion"] for key in excluded})
        distribution = policy._distribution(pool, cfg)
        identity = frozen["identity"]
        samples = 100_000 if eps else 1_000
        counts = Counter()
        for position in range(samples):
            key = policy._random_input({**identity, "sequence_no": position + 1}, cfg.seed)
            _, selected = policy._sample(pool, distribution, key)
            propensity = policy._outcome(pool, distribution, selected)["proposal_propensity"]
            assert propensity == distribution["probabilities"][selected]
            counts[selected] += 1
        assert counts[excluded[0]] == 0
        base = counts[pool["baseline_preferred"]]
        if not eps:
            assert base == samples
            disabled = replace(cfg, enabled=False)
            disabled_pool = policy._filter(frozen, disabled, ())
            assert policy._sample(disabled_pool, policy._distribution(disabled_pool, disabled), key)[1] == (
                pool["baseline_preferred"])
            continue
        # Bernstein's bound for a sum of Bernoulli trials, with a union bound
        # over every action in the matrix (also works for the rarest alternatives).
        log_tail = math.log(2 * 2400 / 1e-6)
        for name, chance in distribution["probabilities"].items():
            p = float(Fraction(chance))
            margin = math.sqrt(2 * samples * p * (1 - p) * log_tail) + 2 * log_tail / 3
            assert abs(counts[name] - samples * p) <= margin
        alternatives = [counts[name] for name in pool["eligible_alternatives"]]
        expected = (samples - base) / len(alternatives)
        chi_square = sum((n - expected) ** 2 / expected for n in alternatives)
        df = len(alternatives) - 1
        assert chi_square <= df + 8 * math.sqrt(2 * df) + 32
        with capsys.disabled():
            print(f"simulation pool={size:3} epsilon={eps:.2f} baseline={base:6}/{samples} "
                  f"alternative min/max={min(alternatives)}/{max(alternatives)} chi-square={chi_square:.2f}")


def test_codex_effort_identity_and_attestation_binding():
    from types import SimpleNamespace

    from test_cold_start import HIGH as high
    from test_cold_start import LOW as low
    from test_cold_start import catalog as codex_catalog

    from orch import attestations

    source = codex_catalog()
    cfg = Config(router="shadow", workspace="shared", review=False)
    req = TaskRequirements(Requirement("worker", "task_metadata"),
                           capabilities=(Requirement("text_input", "inferred"),
                                         Requirement("text_output", "inferred")))
    attested = {p.spec: [_digest(p.spec)] for p in (low, high)}
    cli = SimpleNamespace(version="0.172.0")
    env = {p: attestations._shared_environment(
        source, p, cli, 10, {"attestation": attested[p.spec][0], "binding_digest": _digest(["scope", p.spec]),
                            "expires_at": 30}) for p in (low, high)}
    context = {"subrole": "worker", "workspace": "shared", "permission_profile": "edit-sandbox",
               "read_only": False, "cli_versions": {"codex": cli.version}, "evaluated_at": 10,
               "attestations": attested, "authentication": "subscription", "identity_policy": "request_verified"}
    record = ShadowRouter(source, cfg).observe(
        [low, high], None, None, context, requirements=req, environments=env,
        budget=BudgetState(10, 0, 0), estimates={p: CostEvidence(1, "estimate", "fixture") for p in env})
    record.update(id=1, run_id=1, task_id=1, sequence_no=1, role="worker", created_at=11)
    result = evaluate(record)
    assert set(result["distribution"]["probabilities"]) == {low.spec, high.spec}
    assert result["distribution"]["probabilities"][low.spec] == "1/10"
    denied = deepcopy(record)
    alternative = next(c for c in denied["candidates"] if c["profile"]["effort"] == low.effort)
    checks = alternative["constraint_evaluation"]["constraints"]
    invocation = next(c for c in checks if c["name"] == "invocation")
    alternative["constraint_evaluation"]["constraints"] = (*checks, {
        **invocation, "mandatory": False, "status": "unsupported", "reason": "attestation_revoked",
    })
    assert evaluate(denied)["distribution"]["probabilities"][low.spec] == "0"
    record["context"]["authentication"] = "unsupported"
    assert evaluate(record)["pool"]["reason"] == "codex_invocation_binding_unverified"
    record["context"]["authentication"] = "subscription"
    for c in record["candidates"]:
        for check in c["constraint_evaluation"]["constraints"]:
            if check["name"] == "invocation":
                check["reason"] = "codex_request_verified_for_shadow_comparison"
    assert evaluate(record)["pool"]["reason"] == "codex_invocation_binding_unverified"


def test_config_cli_rejects_silent_rounding(tmp_path, capsys):
    source = tmp_path / "epsilon.json"
    source.write_text('{"epsilon":0.20000000000000001}')
    assert main(["routing", "exploration", "config", "--config", str(source)]) == 2
    assert "round-trip" in capsys.readouterr().err
    original = encode(evaluate(baseline(2)))
    modified = original.replace('"configured_epsilon":0.1', '"configured_epsilon":0.10000000000000001')
    assert modified != original
    source.write_text(modified)
    assert main(["routing", "exploration", "replay", str(source)]) == 2
    assert "round-trip" in capsys.readouterr().err
