import hashlib
import json

import pytest

from orch.routing_lifecycle import report


def sha(data):
    return hashlib.sha256(data).hexdigest()


def test_verification_only_preserves_confirmed_start_and_zero_measurement(tmp_path):
    audit = {
        "id": "audit-1", "source_sha256": "a" * 64, "process_started": True,
        "outcome": "unverified", "exit_status": 1,
        "requested_profile": {"backend": "worker", "model": "example", "effort": "low"},
        "provider_served": None, "input_tokens": 0, "cached_input_tokens": 0,
        "output_tokens": 0, "wall_ms": 0, "api_equivalent_usd": 0,
        "planning_reservation_usd": 0,
    }
    encoded = json.dumps(audit, sort_keys=True, separators=(",", ":")).encode()
    (tmp_path / "audit.json").write_bytes(encoded)
    manifest = {"version": 1, "episode_id": "verification-only", "verifications": [
        {"path": "audit.json", "sha256": sha(encoded)}]}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))

    result = report(tmp_path / "manifest.json")

    assert result["deliveries"] == []
    assert result["verifications"][0]["output_tokens"] == 0
    assert result["resources"]["verification_confirmed_launches"] == 1
    assert result["quality"]["accepted_delivery_artifact"] is None


def test_manifest_rejects_duplicate_keys_and_nonfinite_numbers(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text('{"version":1,"version":1,"episode_id":"x"}')
    with pytest.raises(ValueError):
        report(path)
    path.write_text('{"version":1,"episode_id":"x","deliveries":[],"verifications":[],"milestones":[],"reviewer_assessments":[],"unused":NaN}')
    with pytest.raises(ValueError):
        report(path)


def test_verification_bytes_are_digest_bound(tmp_path):
    data = {"version": 1, "episode_id": "x", "verifications": [
        {"path": "audit.json", "sha256": "0" * 64}]}
    (tmp_path / "audit.json").write_text("{}")
    (tmp_path / "manifest.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="digest"):
        report(tmp_path / "manifest.json")
