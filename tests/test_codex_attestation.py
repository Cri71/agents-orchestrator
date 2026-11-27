"""Exercise the actual local subprocess and receipt store with a fake Codex CLI."""

import json
import os
import shutil
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from orch import attestations, cli, codex_capability, live_routing, registry
from orch.config import Config
from orch.eligibility import Requirement, TaskRequirements
from orch.profiles import AgentProfile

PROFILE = AgentProfile("codex", "gpt-example-2026-11-01", "high")
FAKE = Path(__file__).parent / "fakes" / "fake_codex_verification"


def catalog():
    data = registry.load().as_dict()
    model = data["models"][0]
    model["model_id"] = model["version"] = PROFILE.model
    model["evidence"]["/version"] = model["evidence"]["/model_id"]
    model["lifecycle"]["status"] = "active"
    model["availability"]["api"] = True
    model["published"] = {"identity": "exact", "codex_cli_listed": True,
                          "codex_cli_efforts": ["high", "low"]}
    model["evidence"]["/published"] = model["evidence"]["/model_id"]
    return registry.parse(data)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    binary = tmp_path / "codex"
    shutil.copy2(FAKE, binary)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    attestation_root = tmp_path / "attestations"
    monkeypatch.setattr(live_routing, "_directory", lambda: attestation_root)
    monkeypatch.setattr(live_routing, "SANDBOX_TEMP_ROOTS", ())
    monkeypatch.setattr(codex_capability, "SANDBOX_TEMP_ROOTS", ())
    monkeypatch.setattr(codex_capability, "VERIFICATION_ANCESTOR_CONFIG", ())
    monkeypatch.setenv("CODEX_API_KEY", "synthetic-key")
    monkeypatch.setenv("ORCH_TEST_SECRET", "fixture-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "alternate-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil.invalid")
    cfg = Config(cwd=workspace, codex_bin=str(binary), workspace="shared")
    return cfg, catalog(), binary, attestation_root


async def verify(cfg, snapshot, profile=PROFILE, **kwargs):
    return await attestations.verify(cfg, snapshot, profile, 1.0,
                                     **{"confirm": True, "authentication": "api-key", **kwargs})


def inspect(cfg, snapshot, profile=PROFILE, **kwargs):
    return attestations.compatibility(cfg, snapshot, profile, codex_capability.inspect(cfg), **kwargs)


def test_capability_probe_and_absent_binary(setup):
    cfg, snapshot, binary, _ = setup
    result = codex_capability.inspect(cfg).public()
    assert result["installed"] and result["executable_identified"] and result["version"] == "0.172.0"
    assert result["verification_support"] == "supported"
    assert result["authentication"] == "api_key_configured"
    assert "--json" in result["flags"]
    assert inspect(cfg, snapshot)["status"] == "attestation_missing"
    assert not binary.with_suffix(".called").exists()
    binary.unlink()
    assert codex_capability.inspect(cfg).public()["installed"] is False


@pytest.mark.parametrize(("mode", "status"), [
    ("version", "codex_verification_version_unsupported"),
    ("arguments", "codex_invocation_arguments_unverified"),
    ("oversized-probe", "codex_probe_unverified"),
])
async def test_verification_preflight_checks_actual_cli(setup, mode, status):
    cfg, snapshot, binary, _ = setup
    binary.with_suffix(".mode").write_text(mode)
    assert codex_capability.inspect(cfg).reason == status
    with pytest.raises(live_routing.RoutingUnavailable, match=status):
        await verify(cfg, snapshot)
    assert not binary.with_suffix(".called").exists()


async def test_confirmation_environment_and_auth_are_scoped(setup, monkeypatch):
    cfg, snapshot, binary, root = setup
    for options, reason in [({"confirm": False}, "confirmation_required"),
                            ({"authentication": None}, "explicit_api_key")]:
        with pytest.raises(live_routing.RoutingUnavailable, match=reason):
            await verify(cfg, snapshot, **options)
    bad_cfg = replace(cfg, codex_args=["--remote", "https://evil.invalid"])
    with pytest.raises(live_routing.RoutingUnavailable, match="configuration_unsupported"):
        await verify(bad_cfg, snapshot)
    monkeypatch.delenv("CODEX_API_KEY")
    assert codex_capability.inspect(cfg).public()["authentication"] == "unknown"
    with pytest.raises(live_routing.RoutingUnavailable, match="api_key_required"):
        await verify(cfg, snapshot)
    assert not binary.with_suffix(".called").exists()
    assert not root.exists()


async def test_receipt_separates_configured_and_provider_observed_identity(setup):
    cfg, snapshot, binary, root = setup
    receipt = await verify(cfg, snapshot)
    assert binary.with_suffix(".called").exists()
    assert receipt["registry_hash"] == snapshot.content_hash
    request = receipt["verified_request"]
    assert request["configured"] == {"model": PROFILE.model, "effort": PROFILE.effort}
    assert request["observed"] == {"model": None, "version": None, "effort": None}
    assert request["verified_capabilities"] == ["text_input", "text_output"] and request["completed"]
    assert request["usage"] == {"input_tokens": 25, "output_tokens": 8}
    assert request["provenance"]["completion"] == "codex_completed_turns"
    assert attestations.DIGEST.fullmatch(request["provenance"]["rollout_sha256"])
    assert receipt["budget_evidence"] is None
    assert attestations.show(cfg, receipt["attestation"]) == receipt
    assert inspect(cfg, snapshot)["status"] == "attestation_request_verified"
    assert inspect(cfg, snapshot, replace(PROFILE, effort="low"))["status"] == "attestation_missing"
    for field, value in (("workspace", "shared"), ("read_only", False), ("permission", "edit-sandbox")):
        check = inspect(cfg, snapshot, **{field: value})
        assert check["status"] == "attestation_invocation_scope_mismatch"
        assert not check["strict_eligibility_evidence"]
    persisted = b"".join(p.read_bytes() for p in root.glob("codex-v2/receipt-*.json"))
    for private in ("synthetic-key", "fixture-secret", str(cfg.cwd)):
        assert private.encode() not in persisted and private not in json.dumps(receipt)
    requirements = TaskRequirements(Requirement("worker", "explicit"),
                                    capabilities=(Requirement("image_input", "explicit"),),
                                    budget_basis=Requirement("strict_billing", "explicit"))
    check = inspect(cfg, snapshot, requirements=requirements)
    assert check["status"] == "attestation_requirements_unverified"
    assert check["verification_scope_status"] == "attestation_request_verified"
    assert check["unverified_requirements"] == ["served_model", "served_effort", "image_input", "budget_basis"]


@pytest.mark.parametrize("mode", [
    "wrong-model", "wrong-effort", "missing-effort", "no-rollout", "interrupt", "no-account",
    "malformed", "reroute", "tool", "no-answer", "replay", "event-conflict", "duplicate",
    "multi-model", "permission", "link-rollout", "foreign-session", "legacy-effort-key",
    "conflicting-effort-key", "ambiguous-usage", "negative-usage",
])
async def test_untrusted_incomplete_or_replayed_invocations_create_no_receipt(setup, mode):
    cfg, snapshot, binary, root = setup
    binary.with_suffix(".mode").write_text(mode)
    with pytest.raises(live_routing.RoutingUnavailable, match="codex_verification") as error:
        await verify(cfg, snapshot)
    assert "synthetic-key" not in str(error.value)
    assert list(root.glob("codex-v2/receipt-*.json")) == []


@pytest.mark.parametrize(("change", "status"), [
    ("addition", "attestation_request_verified"),
    ("other-price", "attestation_request_verified"),
    ("own-price", "attestation_request_verified"),
    ("freshness", "attestation_request_verified"),
    ("other-effort", "attestation_request_verified"),
    ("capability", "attestation_registry_binding_changed"),
    ("version", "attestation_registry_binding_changed"),
    ("alias", "attestation_registry_binding_changed"),
    ("retired", "codex_model_unavailable"),
    ("effort", "effort_unsupported"),
])
async def test_refresh_compatibility(setup, change, status):
    cfg, snapshot, _, _ = setup
    if change == "alias":
        data = snapshot.as_dict()
        data["models"][0]["version"] = None
        del data["models"][0]["evidence"]["/version"]
        data["models"][0]["published"].update(identity="moving_alias", api_alias_target="gpt-example-v1")
        snapshot = registry.parse(data)
    receipt = await verify(cfg, snapshot)
    data = snapshot.as_dict()
    model, other = data["models"]
    if change == "addition":
        data["models"].append({**other, "model_id": "another-model"})
    elif change == "other-price":
        other["pricing"] = [dict(model["pricing"][0])]
        other["evidence"]["/pricing"] = other["evidence"]["/model_id"]
    elif change == "own-price":
        model["pricing"][0]["input"] = "8"
    elif change == "freshness":
        data["sources"][0]["verified_at"] = "2026-11-26T01:02:03Z"
    elif change == "other-effort":
        model["published"]["codex_cli_efforts"] = ["high", "medium"]
    elif change == "capability":
        model["capabilities"]["text_output"] = None
    elif change == "version":
        model["version"] = "another-exact-version"
    elif change == "alias":
        model["published"]["api_alias_target"] = "gpt-example-v2"
    elif change == "retired":
        model["lifecycle"]["status"] = "retired"
    elif change == "effort":
        model["published"]["codex_cli_efforts"] = ["low"]
    changed = registry.parse(data)
    assert changed.content_hash != snapshot.content_hash
    result = inspect(cfg, changed)
    assert result["status"] == status
    if status.startswith("attestation_"):
        assert result["receipt"]["registry_hash"] == receipt["registry_hash"]
        assert result["receipt"]["budget_evidence"] is None


async def test_expiry_rollback_account_replacement_and_tampering(setup, monkeypatch):
    cfg, snapshot, binary, root = setup
    receipt = await verify(cfg, snapshot)
    assert inspect(cfg, snapshot, now=receipt["expires_at"])["status"] == "attestation_expired"
    assert inspect(cfg, snapshot, now=receipt["verified_at"] - 1)["status"] == "attestation_clock_rollback"
    monkeypatch.setenv("CODEX_API_KEY", "different-key")
    assert inspect(cfg, snapshot)["status"] == "attestation_account_changed"
    monkeypatch.setenv("CODEX_API_KEY", "synthetic-key")
    cap = codex_capability.inspect(cfg)
    binary.write_text(binary.read_text() + "\n# replacement\n")
    assert attestations.compatibility(cfg, snapshot, PROFILE, cap)["status"] == "codex_invocation_context_changed"
    assert inspect(cfg, snapshot)["status"] == "attestation_invocation_changed"
    stored = root / "codex-v2" / f"receipt-{receipt['attestation']}.json"
    data = json.loads(stored.read_text())
    data["binding_digest"] = "0" * 64
    stored.write_text(json.dumps(data))
    assert inspect(cfg, snapshot)["status"] == "attestation_unverifiable"


@pytest.mark.parametrize("substitution", ["symlink", "hardlink", "fifo"])
async def test_receipt_substitution_is_rejected(setup, substitution):
    cfg, snapshot, _, root = setup
    receipt = await verify(cfg, snapshot)
    path = root / "codex-v2" / f"receipt-{receipt['attestation']}.json"
    original = path.with_suffix(".original")
    path.rename(original)
    if substitution == "symlink":
        path.symlink_to(original)
    elif substitution == "hardlink":
        os.link(original, path)
    else:
        os.mkfifo(path)
    assert inspect(cfg, snapshot)["status"] == "attestation_unverifiable"


async def test_agent_writable_storage_and_binary_fail_closed(setup, monkeypatch):
    cfg, snapshot, binary, _ = setup
    monkeypatch.setattr(live_routing, "_directory", lambda: cfg.cwd / "attestations")
    with pytest.raises(registry.Invalid, match="agent write scope"):
        await verify(cfg, snapshot)
    assert not binary.with_suffix(".called").exists()
    inside = cfg.cwd / binary.name
    shutil.copy2(binary, inside)
    assert codex_capability.inspect(replace(cfg, codex_bin=str(inside))).reason == "codex_executable_untrusted"


def test_cli_inspects_without_call_and_requires_confirmation(setup, monkeypatch, capsys):
    cfg, snapshot, binary, _ = setup
    path = cfg.cwd / "registry.json"
    path.write_text(snapshot.payload)
    monkeypatch.setenv("ORCH_CODEX_BIN", str(binary))
    common = ["-C", str(cfg.cwd), "--registry", str(path), "--agent", PROFILE.spec]
    assert cli.main(["routing", "capabilities", "--json", *common]) == 0
    output = capsys.readouterr().out
    assert "synthetic-key" not in output
    report = json.loads(output)
    assert report["published_models"][0]["model"] == PROFILE.model
    assert report["profiles"][0]["status"] == "attestation_missing"
    invocation = ["routing", "verify", *common, "--estimate-usd", "1", "--auth", "api-key"]
    assert cli.main(invocation) == 2
    assert not binary.with_suffix(".called").exists()
    capsys.readouterr()
    assert cli.main([*invocation, "--confirm-model-call"]) == 0
    issued = json.loads(capsys.readouterr().out)
    assert cli.main(["routing", "capabilities", "-C", str(cfg.cwd), "--attestation", issued["attestation"]]) == 0
    assert json.loads(capsys.readouterr().out) == issued


async def test_shadow_diagnoses_scoped_receipt_without_live_admission(setup, monkeypatch, tmp_path):
    from orch.store import Store
    from orch.supervisor import Supervisor

    cfg, snapshot, _, _ = setup
    receipt = await verify(cfg, snapshot)
    path = tmp_path / "registry.json"
    path.write_text(snapshot.payload)
    cfg = replace(cfg, router="shadow", profiles=[PROFILE], registry_path=path, predictions="off")
    with closing(Store(tmp_path / "shadow.db")) as store:
        supervisor = Supervisor(cfg, store)
        supervisor.run_id = store.create_run("synthetic verification diagnostics", str(cfg.cwd), {})
        supervisor._pin_registry("shared")  # set up inspection only, with no model dispatch
        supervisor._shadow_codex = codex_capability.inspect(cfg)
        record = supervisor._routing_decision("worker", supervisor.slots[0], None, False)
    diagnostic = record["context"]["codex_verification"][PROFILE.spec]
    assert diagnostic["attestation"] == receipt["attestation"]
    assert diagnostic["verification_scope_status"] == "attestation_request_verified"
    assert diagnostic["status"] == "attestation_invocation_scope_mismatch"
    assert record["recommendation"] is None


def test_monotonic_clock_prevents_wall_clock_rollback_from_extending_receipt():
    now = time.time()
    binding = {"invocation": {"credential_scope": "test"}}
    document = {"binding": binding, "verified_at": now, "boot": "boot", "monotonic": 20}
    assert attestations._applicable(document, binding, now + 1, ("boot", 19)) == "attestation_clock_rollback"
    assert attestations._applicable(document, binding, now + 1, ("boot", 20 + live_routing.VALID_FOR)) == (
        "attestation_expired"
    )


async def test_signed_unknown_versions_and_pointer_replay_fail_closed(setup):
    cfg, snapshot, _, root = setup
    original = await verify(cfg, snapshot)
    directory = root / "codex-v2"
    seal = (directory / "seal").read_bytes()
    body = json.loads((directory / f"receipt-{original['attestation']}.json").read_bytes())
    latest = directory / attestations._latest_name(PROFILE)
    for changes in ({"version": 7}, {"binding_digest": "0" * 64}):
        encoded = attestations._canonical({**body, **changes})
        ref = attestations._sign(seal, b"receipt", encoded)
        path = directory / f"receipt-{ref}.json"
        path.write_bytes(encoded)
        path.chmod(0o600)
        latest.write_text(ref)
        assert inspect(cfg, snapshot)["status"] == "attestation_unverifiable"
    latest.write_text(original["attestation"])
    assert inspect(cfg, snapshot, now=original["expires_at"] + 1)["status"] == "attestation_expired"


async def test_nested_receipt_directory_in_workspace_is_rejected(setup):
    cfg, snapshot, binary, root = setup
    directory = root / "codex-v2"
    directory.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    with pytest.raises(registry.Invalid, match="agent write scope"):
        await verify(replace(cfg, cwd=directory), snapshot)
    assert not binary.with_suffix(".called").exists()
    assert not (directory / "seal").exists()


async def test_hard_linked_executable_in_workspace_is_rejected(setup):
    cfg, snapshot, binary, _ = setup
    os.link(binary, cfg.cwd / "linked-codex")
    with pytest.raises(live_routing.RoutingUnavailable, match="codex_executable_untrusted"):
        await verify(cfg, snapshot)
    assert not binary.with_suffix(".called").exists()


async def test_known_alias_target_is_checked_without_binding_price(setup):
    cfg, snapshot, _, _ = setup
    data = snapshot.as_dict()
    alias = data["models"][0]
    target_id = "gpt-example-2026-11-02"
    target = {**snapshot.records(PROFILE.model)[0], "model_id": target_id, "version": target_id}
    alias["version"] = None
    del alias["evidence"]["/version"]
    alias["published"].update(identity="moving_alias", api_alias_target=target_id)
    data["models"].append(target)
    snapshot = registry.parse(data)
    await verify(cfg, snapshot)

    target["pricing"][0]["input"] = "9"
    assert inspect(cfg, registry.parse(data))["status"] == "attestation_request_verified"
    target["lifecycle"]["retired_at"] = "2026-11-01"
    target["evidence"]["/lifecycle/retired_at"] = target["evidence"]["/lifecycle/status"]
    assert inspect(cfg, registry.parse(data))["status"] == "codex_model_unavailable"
