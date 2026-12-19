from pathlib import Path

import pytest

from orch import benchmark_campaign as compiler, benchmark_pipeline as pipeline, campaign_runner as runner
from orch import evidence_scope as scope, performance_profiles, registry, routine
from orch.evidence_archive import sealed
from test_benchmark_pipeline import NOW, apply, open_counts, source, store
from test_campaign_runner import fake, fake_stage, packaged


@pytest.fixture
def alias(fake, monkeypatch):
    raw = fake.snapshot.as_dict()
    for model in raw["models"]:
        model["version"] = None
        model["published"]["identity"] = "moving_alias"
    fake.snapshot = registry.parse(raw)
    monkeypatch.setattr(routine, "REGISTRY", fake.snapshot.content_hash)
    runner.publish(Path(fake.prep["assets"]) / "registry.json", fake.snapshot.as_dict(), replace=True)
    fake.spec.update(registry_sha256=fake.snapshot.content_hash, identity_mode="scoped_alias")
    fake.plan = compiler.compile_plan(fake.spec, fake.snapshot, fake.catalog)
    runner.publish(Path(fake.prep["plan"]), fake.plan, replace=True)
    # Keep every authorization within the reviewed provider lifetime.
    fake.prep["expires_at"] = fake.now - 5 + routine.POLICY_SECONDS
    return fake


def test_alias_default_closed_and_advertisement_required(alias):
    on = compiler.effective_date(alias.snapshot)
    model = alias.spec["candidates"][0]
    strict = compiler.qualify(alias.snapshot, model, on)
    assert strict["roles"]["worker"]["unsupported"] == ["moving_alias"]
    weaker = compiler.qualify(alias.snapshot, model, on, identity_mode="scoped_alias")
    assert weaker["roles"]["worker"]["status"] == "metadata_qualified"
    assert weaker["alias_identity"]["immutable_model_revision"] is None
    assert weaker["alias_identity"]["provider_confirmed_model_id"] is None
    assert weaker["runtime_verification"]["status"] == "unverified"
    raw = alias.snapshot.as_dict()
    for item in raw["models"]:
        item["published"].pop("codex_cli_listed")
        item["published"].pop("codex_cli_efforts")
    weaker = compiler.qualify(registry.parse(raw), model, on, identity_mode="scoped_alias")
    assert "provider_alias_advertisement_unverified" in weaker["roles"]["worker"]["unknown"]


def test_alias_requires_review_and_preserves_approval_budget_and_evidence(alias, monkeypatch):
    with pytest.raises(ValueError, match="explicit allow_scoped_alias"):
        packaged(alias)
    alias.prep["allow_scoped_alias"] = True
    package, approval = packaged(alias)
    statement = package.doc["alias_qualification"]
    assert statement["account_binding"] == alias.prep["account_binding"]
    assert statement["provider_policy_sha256"] == [package.doc["children"][0]["policy_sha256"]]
    assert statement["registry_sha256"] == alias.snapshot.content_hash
    assert package.doc["limits"] == {"starts": 10, "verifications": 4, "admission_mills": 650,
                                     "reviewer_reserve_mills": 130}
    seen = fake_stage(monkeypatch)
    with pytest.raises(ValueError, match="explicit campaign approval"):
        runner.run(package, alias.plan["sha256"])
    assert not seen
    runner.run(package, approval)
    assert len(seen) == 2
    with monkeypatch.context() as patch:
        patch.setattr(runner.time, "time", lambda: alias.prep["expires_at"])
        with pytest.raises(runner.ApprovalExpired):
            runner.run(package, approval, resume=True)
        # Expiration restricts new starts and leaves verified results readable.
        evidence = source(package)
    assert len(evidence.records) == 2
    assert {row["runtime"]["alias_cohort"] for row in evidence.samples} == {statement["sha256"]}
    assert all(item["provider_confirmed"] is None for row in evidence.samples for item in row["identity_evidence"])
    with pytest.raises(ValueError, match="invalid benchmark split"):
        source(package, "holdout")
    database, target = store(alias)
    apply(database, evidence, target)
    assert open_counts(database) == (2, 2, 2, 1)
    profile_dir = alias.root / "profiles"
    profile_dir.mkdir(mode=0o700)
    revisions = performance_profiles.rebuild(database, scope.SPLITS[0], profile_dir, NOW)
    assert {row["identity"]["runtime"]["alias_cohort"] for row in revisions} == {statement["sha256"]}


@pytest.mark.parametrize("field", ["runtime", "registry_sha256", "account_binding", "provider_policy_sha256", "expires_at"])
def test_resealed_alias_evidence_cannot_widen_scope(alias, field):
    alias.prep["allow_scoped_alias"] = True
    package, _ = packaged(alias)
    statement = {**package.doc["alias_qualification"], field: None}
    statement = sealed({k: v for k, v in statement.items() if k != "sha256"})
    approved = {**package.doc, "alias_qualification": statement}
    runner.publish(package.path, sealed({k: v for k, v in approved.items() if k != "sha256"}), replace=True)
    with pytest.raises(ValueError, match="does not match the approved scope"):
        runner.Package(package.path)


def test_alias_cohorts_do_not_pool_even_with_identical_observed_identity():
    identity = {"provider": "openai", "model_id": "example", "effort": "high", "version": None}
    sample = {"profiles": {"worker": identity}, "configuration": "same-runtime-shape",
              "suite": {"version": "1.0.0"}, "observation": "stored", "family": "same",
              "label": None, "verdict": None, "provenance": "observational", "usage": [],
              "workflow_ms": None, "state": "passed", "category": "fixture", "difficulty": "easy"}
    samples = [({**sample, "assignment": tag, "runtime": {"identity_mode": mode, "alias_cohort": tag}},
                "receipt") for tag, mode in (("first", "scoped_alias"), ("second", "scoped_alias"), ("third", "immutable"))]
    assert len(performance_profiles.profiles(samples, "training", NOW)) == 3
