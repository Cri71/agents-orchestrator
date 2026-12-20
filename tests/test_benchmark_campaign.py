"""Call-free profile and matched assignment compilation."""

from copy import deepcopy
from datetime import date
import socket
import subprocess

import pytest

from orch import benchmark_campaign as campaign, benchmark_catalog, benchmark_manifest, codex_rules, registry
from orch.evidence_archive import sealed
from orch.requested_evidence import read, save

AS_OF = "2026-12-19"


def profile(model, effort, *, backend="codex", version=None):
    return {"provider": campaign.PROVIDERS[backend], "model_id": model, "version": version,
            "backend": backend, "effort": effort}


def synthetic_registry():
    """Synthetic pricing and capability facts for reproducible planning examples."""
    source = {"id": "fictional-example", "kind": "provider", "reference": "https://example.invalid/models",
              "verified_at": AS_OF + "T00:00:00Z", "summary": "Synthetic test fixture", "scope": None}
    standard = {"kind": "api_list", "platform": "openai-api", "currency": "USD", "unit_tokens": 1000000,
                "input": "1", "output": "5", "cache_read": "0.1", "cache_write": "1",
                "scope": codex_rules.STANDARD, "effective_from": None}
    models = []
    for name, backend, efforts, pricing in (
        ("example-control", "codex", ["low", "high"], standard),
        ("example-candidate", "codex", ["medium", "high"], {**standard, "input": "2", "cache_write": "2"}),
        ("example-unpriced", "claude", ["low", "max"], None),
    ):
        model = {"provider": campaign.PROVIDERS[backend], "model_id": name, "version": "revision-1",
                 "lifecycle": {"status": "active", "deprecated_at": None, "retired_at": None},
                 "availability": {"api": True, "cli": True}, "backends": {backend: None},
                 "limits": {"context_tokens": 200000, "output_tokens": 40000},
                 "capabilities": {"text_input": True, "text_output": True, "tool_calling": True},
                 "reasoning_efforts": efforts, "pricing": [pricing] if pricing else None}
        if backend == "codex":
            model["published"] = {"identity": "exact", "codex_cli_listed": True, "codex_cli_efforts": efforts}
        model["evidence"] = {f"/{key}": [source["id"]] for key, value in model.items()
                             if key != "backends" and value is not None}
        models.append(model)
    return registry.parse({"format_version": 1, "generated_at": AS_OF + "T00:00:00Z",
                           "models": models, "sources": [source]})


def spec_for(snapshot, catalog):
    suite = catalog.versions["calibration", "1.0.0"]
    return {
        "schema": 1, "registry_sha256": snapshot.content_hash,
        "suite": {k: suite[k] for k in ("name", "version", "sha256")},
        "classification": "training",
        "candidates": [profile("example-candidate", "medium"), profile("example-unpriced", "max", backend="claude")],
        "controls": [profile("example-control", "low")],
        "planner": profile("example-control", "high"), "reviewer": profile("example-control", "high"),
        "repetitions": 2, "seed": 7, "as_of": AS_OF,
        "token_budgets": {role: {"input": 10000, "output": 1000, "cache_read": 0, "cache_write": 0}
                          for role in campaign.LAUNCH_ROLES},
    }


def forbidden(*args, **kwargs):
    pytest.fail("offline compiler attempted to launch, access the network, or register a batch")


@pytest.fixture
def inputs():
    snapshot = synthetic_registry()
    catalog = benchmark_catalog.load()
    return snapshot, catalog, spec_for(snapshot, catalog)


def test_multi_provider_matched_budget_and_call_free_cli(inputs, tmp_path, monkeypatch, capsys):
    snapshot, catalog, spec = inputs
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(benchmark_manifest, "register", forbidden)
    plan = campaign.compile_plan(spec, snapshot, catalog)
    assert campaign.validate_plan(plan, snapshot, catalog) == plan
    b = plan["budget"]
    assert (b["assignments"], b["candidate_runs"], b["control_runs"]) == (30, 20, 10)
    assert b["starts_by_role"] == {"planner": 30, "worker": 30, "reviewer": 30, "verification": 60}
    assert b["scoped_verifications"] == 60 and b["max_model_starts"] == 150
    assert b["registry_admission_ceiling_mills"] is None
    assert b["protected_reviewer_starts"] == 30 and b["protected_reviewer_reserve_mills"] == 450
    assert b["coverage"]["registry_admission_mills"] == {"known_subtotal": 2150, "estimated_starts": 130,
                                                         "unknown_starts": 20}
    assert b["api_equivalent_estimate_usd"] is None
    assert b["coverage"]["api_equivalent_usd"] == {"known_subtotal": "2.150", "estimated_starts": 130,
                                                  "unknown_starts": 20}
    assert {q["runtime_verification"]["status"] for q in plan["profiles"]} == {"unverified"}
    assert all(q["runtime_verification"]["receipt"] is None for q in plan["profiles"])
    lookup = {a["id"]: a for a in plan["assignments"]}
    assert len(lookup) == 30
    assert len({a["replicate_id"] for a in lookup.values()}) == 10
    replicates = {r["id"]: r for r in plan["replicates"]}
    for assignment in lookup.values():
        assert assignment["profiles"]["planner"] == assignment["profiles"]["reviewer"]
        if assignment["arm"] == "candidate":
            control, = [lookup[key] for key in replicates[assignment["replicate_id"]]["matched_controls"]]
            assert control["arm"] == "control" and control["replicate_id"] == assignment["replicate_id"]
            assert control["family"] == assignment["family"]

    registry_path, request, output = (tmp_path / name for name in ("registry.json", "request.json", "campaign.json"))
    save(registry_path, snapshot.as_dict())
    save(request, spec)
    prefix = ["--registry", str(registry_path)]
    assert campaign.main([*prefix, "qualify", "anthropic/example-unpriced", "--backend", "claude",
                          "--effort", "max"]) == 0
    assert '"receipt": null' in capsys.readouterr().out
    assert campaign.main([*prefix, "generate", str(request), "--output", str(output)]) == 0
    assert read(output) == plan
    capsys.readouterr()
    assert campaign.main([*prefix, "validate", str(output)]) == 0
    assert campaign.main([*prefix, "preview", str(output)]) == 0
    assert "30 assignments" in capsys.readouterr().out
    assert campaign.main([*prefix, "estimate", str(output)]) == 0
    assert '"max_model_starts": 150' in capsys.readouterr().out


def test_determinism_repetitions_and_assignment_identity(inputs):
    snapshot, catalog, spec = inputs
    plan = campaign.compile_plan(spec, snapshot, catalog)
    reordered = {**spec, "candidates": spec["candidates"][::-1]}
    assert campaign.compile_plan(reordered, snapshot, catalog) == plan
    changed_order = campaign.compile_plan({**spec, "seed": 42}, snapshot, catalog)
    assert changed_order["assignments"] != plan["assignments"]
    assert {a["id"] for a in changed_order["assignments"]} == {a["id"] for a in plan["assignments"]}
    expanded = campaign.compile_plan({**spec, "repetitions": 3}, snapshot, catalog)
    assert {a["id"] for a in plan["assignments"]} < {a["id"] for a in expanded["assignments"]}
    without_controls = campaign.compile_plan({**spec, "controls": []}, snapshot, catalog)
    assert without_controls["budget"]["control_runs"] == 0
    assert all(not r["matched_controls"] for r in without_controls["replicates"])
    forged = deepcopy(plan)
    forged["budget"]["max_model_starts"] -= 1
    with pytest.raises(ValueError, match="pinned inputs"):
        campaign.validate_plan(sealed({k: v for k, v in forged.items() if k != "sha256"}), snapshot, catalog)
    assert plan == campaign.compile_plan(plan["request"], snapshot, catalog)


def test_explicit_repetition_ranges_preserve_legacy_identity(inputs):
    snapshot, catalog, spec = inputs
    spec = {**spec, "candidates": spec["candidates"][:1], "repetitions": 1}
    legacy = campaign.compile_plan(spec, snapshot, catalog)
    first = campaign.compile_plan({**spec, "repetition_start": 1}, snapshot, catalog)
    request = {**spec, "repetition_start": 2}
    second = campaign.compile_plan(request, snapshot, catalog)
    reseeded = campaign.compile_plan({**request, "seed": 42}, snapshot, catalog)
    expanded = campaign.compile_plan({**spec, "repetitions": 2}, snapshot, catalog)
    selected = campaign.compile_plan({**spec, "repetition_start": 4, "repetitions": 2}, snapshot, catalog)

    assert "repetition_start" not in legacy["request"]
    assert campaign.validate_plan(legacy, snapshot, catalog) == legacy
    assert first["assignments"] == legacy["assignments"]
    assert second == campaign.compile_plan(request, snapshot, catalog)
    assert len(second["families"]) == 5 and len(second["assignments"]) == 10
    ids = {row["id"] for row in second["assignments"]}
    assert ids == {row["id"] for row in reseeded["assignments"]}
    assert ids == {row["id"] for row in expanded["assignments"] if row["repetition"] == 2}
    assert ids.isdisjoint(row["id"] for row in legacy["assignments"])
    assert {row["repetition"] for row in selected["assignments"]} == {4, 5}
    assert len(selected["assignments"]) == 20
    for rep in second["replicates"]:
        rows = [row for row in second["assignments"] if row["replicate_id"] == rep["id"]]
        assert rep["repetition"] == 2 and {row["arm"] for row in rows} == {"candidate", "control"}
        assert {row["family"] for row in rows} == {rep["family"]}
        assert rep["matched_controls"] == [row["id"] for row in rows if row["arm"] == "control"]


@pytest.mark.parametrize("start", [None, True, -1, 0, 1.5, 2**63 - 1])
def test_reject_invalid_repetition_ranges(inputs, start):
    snapshot, catalog, spec = inputs
    with pytest.raises(ValueError, match="invalid repetition ordinal range"):
        campaign.compile_plan({**spec, "repetition_start": start}, snapshot, catalog)


@pytest.mark.parametrize("case", ["duplicates", "overlap", "suite", "holdout", "registry", "effort", "limit", "ambiguous"])
def test_reject_invalid_campaigns(inputs, case):
    snapshot, catalog, spec = inputs
    if case == "duplicates":
        spec["candidates"] *= 2
    if case == "overlap":
        spec["controls"] = spec["candidates"][:1]
    if case == "suite":
        spec["suite"]["sha256"] = "a" * 64
    if case == "holdout":
        spec["suite"] = {k: catalog.versions["evaluation", "1.0.0"][k] for k in spec["suite"]}
        spec["classification"] = "holdout"
    if case == "registry":
        spec["registry_sha256"] = "a" * 64
    if case == "effort":
        spec["candidates"] = [profile("example-candidate", "low")]
    if case == "limit":
        spec["token_budgets"]["worker"]["output"] = 100000
    if case == "ambiguous":
        data = snapshot.as_dict()
        model = deepcopy(data["models"][1])
        model["version"] = "revision-2"
        data["models"].append(model)
        snapshot = registry.parse(data)
        spec["registry_sha256"] = snapshot.content_hash
        spec["candidates"] = [profile("example-candidate", "medium", version="revision-1"),
                              profile("example-candidate", "medium", version="revision-2")]
    with pytest.raises(ValueError):
        campaign.compile_plan(spec, snapshot, catalog)


def test_roles_and_unknown_estimates(inputs):
    snapshot, catalog, spec = inputs
    facts = snapshot.as_dict()
    facts["models"][1]["capabilities"]["tool_calling"] = False
    restricted = registry.parse(facts)
    q = campaign.qualify(restricted, spec["candidates"][0], date.fromisoformat(AS_OF))
    assert q["roles"]["planner"]["status"] == "metadata_qualified"
    assert q["roles"]["reviewer"]["status"] == q["roles"]["worker"]["status"] == "unsupported"
    with pytest.raises(ValueError, match="tool_calling_unsupported"):
        campaign.compile_plan({**spec, "registry_sha256": restricted.content_hash}, restricted, catalog)
    facts["models"][1]["capabilities"]["tool_calling"] = None
    incomplete = registry.parse(facts)
    plan = campaign.compile_plan({**spec, "registry_sha256": incomplete.content_hash, "token_budgets": {}},
                                 incomplete, catalog)
    assert len(plan["qualification_blockers"]) == 1
    assert plan["budget"]["coverage"]["registry_admission_mills"]["known_subtotal"] is None
    assert plan["budget"]["coverage"]["registry_admission_mills"]["unknown_starts"] == 150
    assert plan["execution_authority"] is None


def test_legacy_registry_snapshot_remains_readable():
    snapshot = registry.load()
    result = campaign.qualify(snapshot, profile("gpt-5-codex", "high"), date.fromisoformat(AS_OF))
    assert "lifecycle_unavailable" in result["roles"]["worker"]["unsupported"]


def test_known_budget_two_efforts_and_shared_verifications(inputs):
    snapshot, catalog, spec = inputs
    spec["candidates"] = [profile("example-candidate", effort) for effort in ("medium", "high")]
    plan = campaign.compile_plan(spec, snapshot, catalog)
    assert plan["budget"]["registry_admission_ceiling_mills"] == 2650
    assert plan["budget"]["api_equivalent_estimate_usd"] == "2.650"
    assert plan["budget"]["protected_reviewer_reserve_mills"] == 450
    assert plan["budget"]["max_model_starts"] == 150

    # The planned envelope charges only one scoped verification when the
    # exact same profile is used for all roles in a comparison arm.
    spec["controls"] = [spec["planner"]]
    shared = campaign.compile_plan(spec, snapshot, catalog)
    assert shared["budget"]["scoped_verifications"] == 50
    assert shared["budget"]["max_model_starts"] == 140
    assert shared["budget"]["registry_admission_ceiling_mills"] == 2500
    assert len({a["id"] for a in shared["assignments"]}) == 30


def test_registry_admission_rounds_up_with_exact_rates(inputs):
    snapshot, catalog, spec = inputs
    facts = snapshot.as_dict()
    facts["models"][0]["pricing"][0]["input"] = "1.000000000000000000001"
    snapshot = registry.parse(facts)
    plan = campaign.compile_plan({
        **spec, "registry_sha256": snapshot.content_hash,
        "token_budgets": {role: {"input": 1000, "output": 0, "cache_read": 0, "cache_write": 0}
                          for role in campaign.LAUNCH_ROLES},
    }, snapshot, catalog)
    assert plan["budget"]["protected_reviewer_reserve_mills"] == 60


@pytest.mark.parametrize(("updated_input", "api_total"), [("4", "4.100"), ("0.5", "1.300")])
def test_effective_dated_rates_block_stale_admission(inputs, updated_input, api_total):
    snapshot, catalog, spec = inputs
    facts = snapshot.as_dict()
    prices = facts["models"][0]["pricing"]
    prices.append({**prices[0], "effective_from": "2026-12-20", "input": updated_input})
    snapshot = registry.parse(facts)
    request = {**spec, "registry_sha256": snapshot.content_hash, "candidates": spec["candidates"][:1]}
    before = campaign.compile_plan(request, snapshot, catalog)
    assert before["budget"]["registry_admission_ceiling_mills"] == 1700
    assert before["budget"]["protected_reviewer_reserve_mills"] == 300
    assert before["budget"]["api_equivalent_estimate_usd"] == "1.700"

    for day in ("2026-12-20", "2026-12-21"):
        after = campaign.compile_plan({**request, "as_of": day}, snapshot, catalog)
        budget = after["budget"]
        assert budget["registry_admission_ceiling_mills"] is None
        assert budget["protected_reviewer_reserve_mills"] is None
        assert budget["coverage"]["registry_admission_mills"] == {
            "known_subtotal": 500, "estimated_starts": 20, "unknown_starts": 80,
        }
        assert budget["coverage"]["reviewer_reserve_mills"] == {
            "known_subtotal": None, "estimated_starts": 0, "unknown_starts": 20,
        }
        assert budget["api_equivalent_estimate_usd"] == api_total
        assert budget["unknowns"]["registry_admission_applicable_dated_rates"] == 80
        assert campaign.validate_plan(after, snapshot, catalog) == after
        assert {a["id"] for a in before["assignments"]} == {a["id"] for a in after["assignments"]}


@pytest.mark.parametrize(("scenario", "reason"), [
    ("ambiguous-undated", "registry_admission_schedule_unknown_or_ambiguous"),
    ("conflicting-dated", "registry_admission_applicable_dated_rates"),
    ("incomplete-dated", "registry_admission_applicable_dated_rates"),
    ("incomplete-undated", "registry_admission_rates_incomplete"),
])
def test_unusable_admission_schedules_stay_unknown(inputs, scenario, reason):
    snapshot, catalog, spec = inputs
    facts = snapshot.as_dict()
    prices = facts["models"][0]["pricing"]
    if scenario == "ambiguous-undated":
        prices.append({**prices[0], "scope": "Unresolved alternative", "input": "2"})
    elif scenario == "conflicting-dated":
        prices.extend({**prices[0], "effective_from": AS_OF, "input": rate} for rate in ("2", "3"))
    elif scenario == "incomplete-dated":
        prices.append({**prices[0], "effective_from": AS_OF, "output": None})
    else:
        prices[0]["output"] = None
    snapshot = registry.parse(facts)
    request = {**spec, "registry_sha256": snapshot.content_hash, "candidates": spec["candidates"][:1]}
    budget = campaign.compile_plan(request, snapshot, catalog)["budget"]
    assert budget["registry_admission_ceiling_mills"] is None
    assert budget["protected_reviewer_reserve_mills"] is None
    assert budget["api_equivalent_estimate_usd"] is None
    assert budget["unknowns"][reason] == 80
    assert budget["coverage"]["registry_admission_mills"]["known_subtotal"] == 500


def test_undated_tiers_remain_usable_until_dated_tier_takes_effect(inputs):
    snapshot, catalog, spec = inputs
    facts = snapshot.as_dict()
    original = facts["models"][0]["pricing"][0]
    tiers = [{**original, "scope": f"Standard text tokens; {context} context; {duration} cache writes",
              "cache_write": str(rate)}
             for rate, (context, duration) in enumerate(
                 ((context, duration) for context in ("short", "long") for duration in ("30m", "12h")), 1)]
    facts["models"][0]["pricing"] = [*tiers, {**tiers[-1], "effective_from": "2026-12-20", "cache_write": "5"}]
    snapshot = registry.parse(facts)
    request = {**spec, "registry_sha256": snapshot.content_hash, "candidates": spec["candidates"][:1]}
    plan = campaign.compile_plan(request, snapshot, catalog)
    budget = plan["budget"]
    assert budget["registry_admission_ceiling_mills"] == 4100
    assert budget["protected_reviewer_reserve_mills"] == 900
    assert budget["api_equivalent_estimate_usd"] is None
    assert campaign.validate_plan(plan, snapshot, catalog) == plan

    after = campaign.compile_plan({**request, "as_of": "2026-12-20"}, snapshot, catalog)["budget"]
    assert after["registry_admission_ceiling_mills"] is None
    assert after["protected_reviewer_reserve_mills"] is None
    assert after["unknowns"]["registry_admission_applicable_dated_rates"] == 80
