"""Offline registry contract and safe manual updates; no model or database access."""

import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from jsonschema import Draft202012Validator

from orch import registry


@pytest.fixture
def data():
    return registry.load().as_dict()


def write_registry(tmp_path, data):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_schema_and_bootstrap():
    schema = registry._schema()
    Draft202012Validator.check_schema(schema)
    snapshot = registry.load()
    assert snapshot.as_dict()["format_version"] == registry.FORMAT_VERSION == 1
    assert len(snapshot.as_dict()["models"]) == 2
    for source in snapshot.as_dict()["sources"]:
        assert source["reference"].startswith("https://")
        assert source["kind"] == "provider"
    assert snapshot.find("openai/gpt-5-codex")["lifecycle"]["status"] == "retired"
    assert all(support is None for m in snapshot.as_dict()["models"]
               for support in m["backends"].values())


def test_unknown_zero_false_and_version_identity(data):
    model = data["models"][0]
    model["capabilities"]["audio_input"] = False
    model["capabilities"]["video_input"] = None
    model["pricing"][0]["cache_write"] = "0"
    result = registry.parse(data).as_dict()["models"][0]
    assert result["version"] is None
    assert result["availability"]["cli"] is None
    assert result["reasoning_efforts"] is None
    assert result["capabilities"]["audio_input"] is False
    assert result["capabilities"]["video_input"] is None
    assert result["pricing"][0]["cache_write"] == "0"
    assert result["pricing"][0]["effective_from"] is None


def test_snapshot_digest_and_caller_mutations(data):
    snapshot = registry.parse(data)
    digest = snapshot.content_hash
    assert len(digest) == 64
    assert registry.parse(dict(reversed(list(data.items())))).content_hash == digest
    data["models"][0]["model_id"] = "changed"
    snapshot.as_dict()["models"].clear()
    snapshot.find("openai/gpt-5-codex")["capabilities"].clear()
    assert snapshot.content_hash == digest
    assert snapshot.find("openai/gpt-5-codex")["capabilities"]


@pytest.mark.parametrize("status", [None, "active", "legacy", "deprecated", "retired"])
def test_lifecycle_statuses(data, status):
    data["models"][0]["lifecycle"]["status"] = status
    assert registry.parse(data).as_dict()["models"][0]["lifecycle"]["status"] == status


@pytest.mark.parametrize("change", [
    lambda d: d.update(format_version=2),
    lambda d: d.update(format_version=True),
    lambda d: d.update(policy={"model": "injected"}),
    lambda d: d.update(generated_at="2026-02-30T00:00:00Z"),
    lambda d: d.update(generated_at="2026-11-17T00:00:00"),
    lambda d: d.update(generated_at="2026-11-17T00:00:00+01:99"),
    lambda d: d["sources"][0].update(verified_at="not-a-date"),
    lambda d: d["sources"][0].update(reference="http://example.com"),
    lambda d: d["sources"][0].update(reference="https://secret@example.com"),
    lambda d: d["sources"][0].update(reference="https://[invalid"),
    lambda d: d["sources"][0].update(reference="https://example.com/a b"),
    lambda d: d["models"][0].update(provider=""),
    lambda d: d["models"][0].update(model_id=" "),
    lambda d: d["models"][0].update(version=""),
    lambda d: d["models"][0].pop("version"),
    lambda d: d["models"][0]["limits"].update(context_tokens=True),
    lambda d: d["models"][0]["limits"].update(output_tokens=0),
    lambda d: d["models"][0]["capabilities"].update(vision="unknown"),
    lambda d: d["models"][0].update(reasoning_efforts=["high", "high"]),
    lambda d: d["models"][0]["pricing"][0].update(input=-1),
    lambda d: d["models"][0]["pricing"][0].update(input="-1"),
    lambda d: d["models"][0]["pricing"][0].update(input="NaN"),
    lambda d: d["models"][0]["pricing"][0].update(input="Infinity"),
    lambda d: d["models"][0]["pricing"][0].update(unit_tokens=False),
    lambda d: d["models"][0]["pricing"][0].update(kind="billed"),
    lambda d: d["models"][0]["pricing"][0].update(effective_from="2026-13-01"),
    lambda d: d["models"][0]["lifecycle"].update(status="latest"),
    lambda d: d["models"][0]["lifecycle"].update(
        deprecated_at="2026-11-17", retired_at="2026-11-16"),
])
def test_reject_invalid_contract(data, change):
    change(data)
    with pytest.raises(registry.Invalid):
        registry.parse(data)


def test_duplicate_identities_and_sources(data):
    data["models"].append(copy.deepcopy(data["models"][0]))
    with pytest.raises(registry.Invalid, match="duplicate model identity"):
        registry.parse(data)
    data["models"].pop()
    data["sources"].append(copy.deepcopy(data["sources"][0]))
    with pytest.raises(registry.Invalid, match="duplicate source"):
        registry.parse(data)


def test_historical_versions_require_explicit_selection(data):
    historical = copy.deepcopy(data["models"][0])
    historical["version"] = "synthetic-test-version"
    historical["evidence"]["/version"] = [data["sources"][0]["id"]]
    data["models"].append(historical)
    snapshot = registry.parse(data)
    with pytest.raises(registry.Invalid, match="multiple versions"):
        snapshot.find("openai/gpt-5-codex")
    assert snapshot.find("openai/gpt-5-codex", "synthetic-test-version") == historical
    with pytest.raises(registry.Invalid, match="model not found"):
        snapshot.find("openai/gpt-5-codex", "missing")
    with pytest.raises(registry.Invalid, match="PROVIDER/MODEL_ID"):
        snapshot.find("gpt-5-codex")


@pytest.mark.parametrize("change, message", [
    (lambda m: m.update(evidence={}), "requires provider evidence"),
    (lambda m: m["evidence"].update({"/limits": []}), "non-empty"),
    (lambda m: m["evidence"].update({"/limits": ["missing"]}), "unknown evidence source"),
    (lambda m: m["evidence"].update({"/missing": ["openai-gpt-5-codex"]}), "missing field"),
    (lambda m: m["evidence"].update({"/evidence": ["openai-gpt-5-codex"]}), "invalid evidence"),
    (lambda m: m["evidence"].update({"/bad~2key": ["openai-gpt-5-codex"]}), "invalid evidence"),
    (lambda m: m["backends"].update(codex=True), "requires local evidence"),
])
def test_evidence_validation(data, change, message):
    change(data["models"][0])
    with pytest.raises(registry.Invalid, match=message):
        registry.parse(data)


def test_local_backend_evidence_is_scoped_and_separate(data):
    data["sources"].append({"id": "local-test", "kind": "local", "reference": "fixture-only",
                            "verified_at": data["generated_at"], "summary": "Synthetic CLI check",
                            "scope": "test account / fake CLI / edit sandbox"})
    model = data["models"][0]
    model["backends"]["codex"] = True
    model["evidence"]["/backends/codex"] = ["local-test"]
    assert registry.parse(data).as_dict()["models"][0]["backends"]["codex"] is True
    data["sources"][-1]["scope"] = None
    with pytest.raises(registry.Invalid, match="requires an environment/account scope"):
        registry.parse(data)


@pytest.mark.parametrize("raw", [
    '{"format_version":1,"format_version":1}',
    '{"nested":{"a":1,"a":2}}',
    '{"models":NaN}', '{"models":Infinity}', '{"models":-Infinity}',
    '{', '[]', 'null',
])
def test_malformed_json(tmp_path, raw):
    path = tmp_path / "bad.json"
    path.write_text(raw)
    with pytest.raises(registry.Invalid):
        registry.load(path)


def test_unreadable_and_invalid_encoding(tmp_path):
    with pytest.raises(registry.Invalid, match="No such file"):
        registry.load(tmp_path / "missing")
    path = tmp_path / "bad.json"
    path.write_bytes(b"\xff")
    with pytest.raises(registry.Invalid):
        registry.load(path)


def test_import_copies_validated_snapshot_without_activation(tmp_path, data):
    source = write_registry(tmp_path, data)
    dest = tmp_path / "snapshot.json"
    before = source.read_bytes()
    snapshot = registry.import_snapshot(source, dest)
    assert registry.load(dest).content_hash == snapshot.content_hash
    assert source.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["registry.json", "snapshot.json"]
    with pytest.raises(FileExistsError):
        registry.import_snapshot(source, dest)
    assert registry.load(dest).content_hash == snapshot.content_hash


def test_import_never_overwrites_policy_or_symlink(tmp_path, data):
    source = write_registry(tmp_path, data)
    policy = tmp_path / "policy.toml"
    policy.write_text('model = "user-selected"\n')
    link = tmp_path / "link.json"
    link.symlink_to(policy)
    for dest in (policy, link, source):
        before = dest.read_bytes()
        with pytest.raises(FileExistsError):
            registry.import_snapshot(source, dest)
        assert dest.read_bytes() == before
    assert link.is_symlink()


def test_malformed_update_creates_nothing(tmp_path, data):
    source = write_registry(tmp_path, data)
    data["models"][0]["pricing"][0]["input"] = "bad"
    source.write_text(json.dumps(data))
    with pytest.raises(registry.Invalid):
        registry.import_snapshot(source, tmp_path / "snapshot.json")
    assert list(tmp_path.iterdir()) == [source]


def test_failed_publication_preserves_files_and_cleans_temp(tmp_path, data, monkeypatch):
    source = write_registry(tmp_path, data)

    def fail(*args):
        raise OSError("publication failed")

    monkeypatch.setattr(registry.os, "link", fail)
    with pytest.raises(OSError, match="publication failed"):
        registry.import_snapshot(source, tmp_path / "snapshot.json")
    assert list(tmp_path.iterdir()) == [source]


def test_concurrent_import_is_exclusive_and_complete(tmp_path, data):
    source = write_registry(tmp_path, data)
    dest = tmp_path / "snapshot.json"

    def attempt(_):
        try:
            return registry.import_snapshot(source, dest).content_hash
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert results.count(None) == 1
    assert registry.load(dest).content_hash == next(r for r in results if r)
    assert len(list(tmp_path.iterdir())) == 2


def test_schema_packaged_path(tmp_path, monkeypatch, data):
    # Exercise the installed-wheel lookup independently of the source-doc fallback.
    schema = tmp_path / "model-registry.schema.json"
    schema.write_text(json.dumps(registry._schema()))
    monkeypatch.setattr(registry, "SCHEMA_PATHS", (schema,))
    assert registry.parse(data).as_dict() == data
