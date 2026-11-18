from dataclasses import replace

import pytest

from orch import registry
from orch.eligibility import (EligibilityPolicy, Environment, LocalEvidence, LocalScope, ProfilePin,
                              Requirement, TaskRequirements, evaluate_eligibility)
from orch.profiles import AgentProfile

PROFILE = AgentProfile("claude", "claude-opus-5-5", "medium")
SCOPE = LocalScope("claude", "fixture-account", "1.2.3", "edit-sandbox", "worktree")
BASE = TaskRequirements(Requirement("worker", "task_metadata"),
                        permission=Requirement("edit-sandbox", "explicit"),
                        workspace=Requirement("worktree", "explicit"),
                        capabilities=(Requirement("text_input", "explicit"),))


@pytest.fixture
def facts():
    data = registry.load().as_dict()
    model = next(m for m in data["models"] if m["model_id"] == PROFILE.model)
    model["lifecycle"]["status"] = "active"
    model["reasoning_efforts"] = ["medium", "high"]
    source = model["evidence"]["/model_id"]
    model["evidence"].update({"/lifecycle/status": source, "/reasoning_efforts": source})
    return data, model


@pytest.fixture
def env():
    observation = LocalEvidence(("anthropic", PROFILE.model, None), SCOPE, 100, "verified-run-1",
                                available=True, capabilities=(("text_input", True),),
                                efforts=("medium",), tools=(("shell", True),),
                                context_tokens=2000, output_tokens=500)
    return Environment(10, SCOPE, "1.2.3", "edit-sandbox", "worktree", evidence=(observation,))


def evaluate(facts, env, requirements=BASE, policy=EligibilityPolicy(), profile=PROFILE):
    return evaluate_eligibility(profile, requirements, registry.parse(facts[0]), env, policy)


def test_requires_both_published_and_exact_scoped_evidence(facts, env):
    req = replace(BASE, context_tokens=Requirement(1500, "inferred"),
                  output_tokens=Requirement(500, "explicit"),
                  tools=(Requirement("shell", "explicit"),))
    result = evaluate(facts, env, req)
    assert result.status == "eligible"
    assert result == evaluate(facts, env, req)
    assert result.registry_hash == registry.parse(facts[0]).content_hash
    text = next(c for c in result.constraints if c.name == "text_input")
    assert "verified-run-1" in text.evidence and text.provenance == "explicit"
    for no_match in (replace(env, cli_version="2"), replace(env, scope=replace(SCOPE, environment="other")),
                     replace(env, workspace="shared"), replace(env, permission="commands"),
                     replace(env, read_only=True), replace(env, tool_policy_hash="other-allowlist")):
        assert evaluate(facts, no_match, req).status == "ineligible"


def test_expired_optional_unsupported_and_conflicting_evidence(facts, env):
    expired = evaluate(facts, replace(env, now=100))
    assert expired.status == "ineligible"
    assert "evidence_expired" in expired.explanation
    optional = replace(BASE, capabilities=(*BASE.capabilities, Requirement("image_input", "inferred", False)))
    result = evaluate(facts, env, optional)
    assert result.status == "eligible" and "image_input" in result.unknown_evidence
    bad = replace(env.evidence[0], reference="negative", capabilities=(("text_input", False),))
    result = evaluate(facts, replace(env, evidence=(*env.evidence, bad)))
    assert result.status == "ineligible"
    assert "evidence_conflict" in result.explanation
    facts[1]["capabilities"]["text_input"] = False
    assert evaluate(facts, env).status == "ineligible"


def test_missing_metadata_does_not_invent_identity_or_treat_unknown_as_supported(facts, env):
    result = evaluate(facts, env, profile=AgentProfile("codex", "unregistered"))
    assert result.identity is None and result.status == "ineligible"
    assert "model_not_in_registry" in result.explanation
    advisory = evaluate(facts, replace(env, evidence=()), policy=EligibilityPolicy(strict=False))
    assert advisory.status == "unknown"
    facts[1]["capabilities"]["text_input"] = None
    assert "text_input" in evaluate(facts, env).unknown_evidence


def test_backend_permission_and_user_pin_are_hard_constraints(facts, env):
    denied = replace(BASE, allowed_backends=Requirement(("codex",), "explicit"),
                     permission=Requirement("commands", "explicit"),
                     pin=Requirement(ProfilePin(model="other"), "explicit"))
    result = evaluate(facts, env, denied)
    assert {"backend_unsupported", "permission_incompatible", "user_pin_conflict"} <= {
        c.reason for c in result.constraints}
    allowed_pin = replace(BASE, pin=Requirement(ProfilePin(model=PROFILE.model), "explicit"))
    assert evaluate(facts, env, allowed_pin).status == "eligible"
    assert evaluate(facts, replace(env, evidence=()), allowed_pin).status == "ineligible"
    unavailable = replace(env.evidence[0], available=False)
    assert "model_unavailable" in evaluate(facts, replace(env, evidence=(unavailable,))).explanation


def test_effort_lifecycle_context_and_quality(facts, env):
    assert "effort_unsupported" in evaluate(
        facts, env, profile=replace(PROFILE, effort="high")).explanation
    req = replace(BASE, context_tokens=Requirement(1600, "explicit"),
                  output_tokens=Requirement(500, "explicit"))
    assert "context_insufficient" in evaluate(facts, env, req).explanation
    facts[1]["limits"]["context_tokens"] = None
    req = replace(req, context_tokens=Requirement(1000, "explicit"))
    assert "context_tokens" in evaluate(facts, env, req).unknown_evidence
    quality = replace(BASE, quality_floor=Requirement(.8, "explicit"))
    assert "quality" in evaluate(facts, env, quality).unknown_evidence
    result = evaluate_eligibility(PROFILE, quality, registry.parse(facts[0]), env,
                                  measured_quality=(.85, "controlled-evaluation"))
    assert result.status == "eligible"
    facts[1]["lifecycle"]["status"] = "deprecated"
    assert "model_deprecated" in evaluate(facts, env).explanation
    assert evaluate(facts, env, policy=EligibilityPolicy(allow_deprecated=True)).status == "eligible"
    facts[1]["lifecycle"]["status"] = "retired"
    assert "model_retired" in evaluate(facts, env,
                                       policy=EligibilityPolicy(allow_deprecated=True)).explanation
