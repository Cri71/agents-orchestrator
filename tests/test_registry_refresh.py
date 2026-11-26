"""Offline regression coverage for provider registry maintenance."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from orch import cli, registry
from orch import registry_collectors as parsers
from orch import registry_refresh as refresh
from orch import registry_sources as source

FIXTURES = Path(__file__).parent / "data" / "registry-refresh"
STAMP = "2026-11-26T01:20:00Z"
OA_DETAIL = source.OPENAI + "/models/gpt-example.md"
AN_DETAIL = source.ANTHROPIC + "/models/opus-8/overview.md"


@pytest.fixture
def docs():
    paths = {
        source.OPENAI_MODELS: "openai-index.md", OA_DETAIL: "openai-model.md",
        source.OPENAI_PRICES: "openai-pricing.md", source.OPENAI_LIFECYCLE: "openai-lifecycle.md",
        source.CODEX: "codex.json", source.CLAUDE_MODELS: "claude-overview.md",
        AN_DETAIL: "claude-model.md", source.CLAUDE_PRICES: "claude-pricing.md",
        source.CLAUDE_LIFECYCLE: "claude-lifecycle.md", source.CLAUDE_EFFORT: "claude-effort.md",
        source.CLAUDE_CODE: "claude-code.md",
    }
    return {url: (FIXTURES / file).read_bytes() for url, file in paths.items()}


def fixture_fetch(docs, stamp=STAMP):
    def get(url):
        if url not in docs:
            raise source.SourceError("fixture unavailable")
        return source.Document(url, docs[url], stamp)
    return get


def test_both_collectors_and_scoped_pricing(docs):
    base = registry.load()
    candidate, report = refresh.refresh(base, refresh.PROVIDERS, fetch=fixture_fetch(docs))
    assert report["outcome"] == "success"
    assert not report["source_failures"]
    assert registry.parse(candidate.as_dict()) == candidate
    gpt = candidate.find("openai/gpt-example")
    exact = candidate.find("openai/gpt-example-2026-01-02")
    assert gpt["version"] is None
    assert exact["version"] == exact["model_id"]
    legacy = candidate.find("openai/gpt-example-0314")
    assert legacy["version"] == legacy["model_id"]
    assert legacy["lifecycle"]["status"] == "retired"
    assert exact["limits"]["context_tokens"] is None
    assert gpt["published"]["api_alias_target"] == exact["model_id"]
    assert gpt["published"]["codex_cli_listed"] is True
    assert gpt["published"]["codex_cli_efforts"] == ["high", "low"]
    assert gpt["reasoning_efforts"] == ["high", "low", "medium", "xhigh"]
    assert gpt["availability"]["cli"] is None
    assert gpt["backends"] == {}
    assert gpt["capabilities"]["tool_calling"] is True
    assert gpt["limits"]["output_tokens"] == 100_000
    assert len(gpt["pricing"]) == 4
    assert {row["input"] for row in gpt["pricing"]} == {"2", "4"}
    assert {row["cache_write"] for row in gpt["pricing"]} == {"2.5", "5", "10", None}
    assert all("context" in row["scope"] for row in gpt["pricing"])
    assert "evil.invalid" not in candidate.payload
    assert "gpt-hidden" not in candidate.payload

    claude = candidate.find("anthropic/claude-opus-8")
    assert claude["version"] == "claude-opus-8"
    assert claude["published"]["api_retirement_not_before"] == "2027-11-09"
    assert claude["lifecycle"]["retired_at"] is None
    assert claude["limits"] == {"context_tokens": 1_000_000, "output_tokens": 128_000}
    assert claude["published"]["api_thinking"] == "adaptive"
    assert claude["reasoning_efforts"] == ["high", "low", "max", "medium", "xhigh"]
    assert len(claude["pricing"]) == 4
    assert {row["cache_read"] for row in claude["pricing"]} == {"0.1", None}
    assert all("100,000 tokens" in row["scope"] for row in claude["pricing"])
    assert candidate.find("anthropic/opus")["published"]["claude_code_alias_target"] == "claude-opus-8"
    retired = candidate.find("anthropic/claude-sonnet-4-20250514")
    assert retired["lifecycle"] == {"status": "retired", "deprecated_at": "2026-04-14",
                                    "retired_at": "2026-06-15"}
    assert retired["availability"] == {"api": False, "cli": None}
    assert retired["published"]["api_replacements"] == ["claude-opus-8"]
    assert candidate.find("openai/gpt-soon")["lifecycle"]["status"] == "deprecated"
    assert candidate.find("openai/gpt-past")["lifecycle"]["status"] == "retired"
    assert not any(s["retrieved_at"] != STAMP for s in report["sources"].values())
    assert all(len(s["sha256"]) == 64 and s["parser_version"] for s in report["sources"].values())
    assert candidate.find("openai/gpt-5-codex") == base.find("openai/gpt-5-codex")


def test_stable_snapshot_on_unchanged_facts_and_partial_failure(docs, monkeypatch):
    base, _ = refresh.refresh(registry.load(), refresh.PROVIDERS, fetch=fixture_fetch(docs))
    monkeypatch.setattr(source, "timestamp", lambda: "2027-02-01T01:20:00Z")
    fetch = fixture_fetch(docs, "2027-02-01T01:19:00Z")
    same, report = refresh.refresh(base, refresh.PROVIDERS, fetch=fetch)
    assert same is base
    assert report["outcome"] == "no_changes"
    assert not report["changes"]
    assert not any(f["status"] == "stale" and f["model_id"] == "gpt-example"
                   for f in report["freshness"])
    del docs[OA_DETAIL]
    docs[source.CLAUDE_PRICES] = b"# Changed\n"
    still_same, partial = refresh.refresh(base, refresh.PROVIDERS, fetch=fetch)
    assert still_same is base
    assert partial["outcome"] == "partial_success"
    assert {f["outcome"] for f in partial["source_failures"]} == {"source_unavailable", "parse_failed"}
    stale = {(f["model_id"], f["field"]) for f in partial["freshness"] if f["status"] == "stale"}
    assert ("gpt-example", "/reasoning_efforts/0") in stale
    assert ("claude-opus-8", "/pricing/0/input") in stale
    assert ("gpt-example", "/pricing/0/input") not in stale
    assert all(source.CLAUDE_PRICES != receipt["source"] for receipt in partial["sources"].values())


def test_alias_move_price_diff_and_unknown_rate_retention(docs):
    base, _ = refresh.refresh(registry.load(), refresh.PROVIDERS, fetch=fixture_fetch(docs))
    docs[OA_DETAIL] = docs[OA_DETAIL].replace(b"2026-01-02", b"2026-02-03")
    docs[source.OPENAI_PRICES] = docs[source.OPENAI_PRICES].replace(
        b"$2.00 | $10.00 | $0.10 | $2.50", b"$3.00 | $12.00 | - | $2.00")
    candidate, report = refresh.refresh(base, refresh.PROVIDERS, fetch=fixture_fetch(docs))
    assert report["outcome"] == "success"
    model = candidate.find("openai/gpt-example")
    assert model["pricing"][0]["input"] == "3"
    assert model["pricing"][0]["cache_read"] == "0.1"
    assert model["version"] is None
    assert candidate.find("openai/gpt-example-2026-01-02") == base.find("openai/gpt-example-2026-01-02")
    assert candidate.find("openai/gpt-example-2026-02-03")["version"] == "gpt-example-2026-02-03"
    changes = report["changes"]
    assert any(c["field"] == "/published/api_alias_target" and c["old"].endswith("01-02")
               and c["new"].endswith("02-03") and c["category"] == "requires_manual_review" for c in changes)
    assert {c["field"].rsplit("/", 1)[-1] for c in changes if c["category"] == "material_pricing_change"} == {
        "input", "output", "cache_write"}
    previous = base.find("openai/gpt-example")["evidence"]["/pricing/0"]
    assert model["evidence"]["/pricing/0/cache_read"] == previous
    assert model["evidence"]["/pricing/0/input"] != previous


def test_conflicts_leave_prior_provider_and_local_facts_intact(docs):
    data = registry.load().as_dict()
    data["sources"].append({"id": "local-test", "kind": "local", "reference": "local://verified",
                                "verified_at": STAMP, "summary": "test", "scope": "account A"})
    old = data["models"][1]
    old["model_id"] = "claude-opus-8"
    old["backends"]["claude"] = True
    old["availability"]["cli"] = True
    old["evidence"]["/backends/claude"] = ["local-test"]
    old["evidence"]["/availability/cli"] = ["anthropic-overview", "local-test"]
    old["evidence"]["/limits/output_tokens"] = ["local-test"]
    base = registry.parse(data)
    docs[AN_DETAIL] = docs[AN_DETAIL].replace(b"1M tokens", b"900K tokens").replace(b"128K", b"96K")
    docs[source.CLAUDE_MODELS] = docs[source.CLAUDE_MODELS].replace(b"128K", b"96K")
    candidate, report = refresh.refresh(base, refresh.PROVIDERS, fetch=fixture_fetch(docs))
    assert report["outcome"] == "conflict_detected"
    model = candidate.find("anthropic/claude-opus-8")
    assert model["version"] is None
    assert model["limits"] == old["limits"]
    assert model["backends"] == old["backends"]
    assert model["availability"]["cli"] is True
    assert model["evidence"]["/limits/output_tokens"] == ["local-test"]
    assert {c["field"] for c in report["conflicts"]} == {"/limits/context_tokens", "/limits/output_tokens"}
    assert candidate.find("openai/gpt-example")
    assert base.as_dict() == data


def test_identity_conflict_does_not_reinterpret_reviewed_version(docs):
    data = registry.load().as_dict()
    old = data["models"][0]
    old["model_id"] = "gpt-example"
    old["version"] = "old-reviewed-version"
    old["evidence"]["/version"] = old["evidence"]["/model_id"]
    base = registry.parse(data)
    candidate, report = refresh.refresh(base, ("openai",), fetch=fixture_fetch(docs))
    assert report["outcome"] == "conflict_detected"
    assert report["conflicts"][0]["category"] == "identity_conflict"
    assert candidate.find("openai/gpt-example") == old


@pytest.mark.parametrize(("docs", "expected"), [
    ({}, "source_unavailable"),
    ({source.CODEX: b'{"models":[],"models":[]}'}, "parse_failed"),
])
def test_complete_failure_retains_base_and_publishes_only_report(docs, expected, tmp_path):
    base = registry.load()
    candidate, report = refresh.refresh(base, ("openai",), fetch=fixture_fetch(docs))
    assert candidate is base
    assert report["outcome"] == expected
    output = refresh.publish(tmp_path, candidate, report)
    assert not (tmp_path / "snapshots").exists()
    assert Path(output["report_path"]).is_file()


def test_failed_full_validation_publishes_no_candidate(docs, tmp_path):
    base = registry.load()
    docs[OA_DETAIL] = docs[OA_DETAIL].replace(b"400,000", b"0")
    candidate, report = refresh.refresh(base, ("openai",), fetch=fixture_fetch(docs))
    assert candidate is base
    assert report["outcome"] == "validation_failed"
    assert "minimum" in report["validation_failure"]["message"] or "less than" in report["validation_failure"]["message"]
    assert refresh.publish(tmp_path, candidate, report)["candidate_path"] is None


@pytest.mark.parametrize(("parser", "text"), [
    (parsers.openai_index, "# All models\n- changed link format"),
    (parsers.openai_detail, "# Model\nModel ID: `gpt-example`\n## Changed heading\n"),
    (parsers.openai_prices, "Prices per 1M tokens.\n### Standard pricing data\n| x | y |\n| - | - |\n| x | y |\n"),
    (parsers.claude_overview, "# Models overview\n## Latest models\n## All models\n"),
    (parsers.claude_lifecycle, "# Model deprecations\n## Model status\n"),
])
def test_missing_or_changed_structure_is_reported(parser, text):
    with pytest.raises(source.ParseError):
        parser(text)


def test_duplicate_model_id_and_conditional_price_fail_closed(docs):
    index = docs[source.OPENAI_MODELS].decode()
    with pytest.raises(source.ParseError, match="duplicate model"):
        parsers.openai_index(index + "\n" + index)
    codex = json.loads(docs[source.CODEX])
    codex["models"].append(codex["models"][0])
    with pytest.raises(source.ParseError, match="duplicate"):
        parsers.codex_models(codex)
    with pytest.raises(source.ParseError, match="conditional price"):
        parsers.openai_prices(docs[source.OPENAI_PRICES].decode().replace("$2.00", "From $2.00"))


def test_concurrent_publication_activation_rollback_and_explicit_override(docs, tmp_path, monkeypatch):
    state = tmp_path / "state"
    db = tmp_path / "production.db"
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(state))
    monkeypatch.setenv("ORCH_DB", str(db))
    monkeypatch.setenv("ORCH_PRICES", str(tmp_path / "prices.toml"))
    prices = tmp_path / "prices.toml"
    prices.write_bytes(b"[budget_fallback]\ndefault = 2.50\n")
    base = registry.load()
    candidate, report = refresh.refresh(base, refresh.PROVIDERS, fetch=fixture_fetch(docs))
    with ThreadPoolExecutor(max_workers=8) as executor:
        outputs = list(executor.map(lambda _: refresh.publish(tmp_path / "candidates", candidate, report), range(12)))
    assert outputs == [outputs[0]] * 12
    output = outputs[0]
    path = Path(output["candidate_path"])
    assert registry.load(path) == candidate
    assert registry.selection()[0] == base
    assert not state.exists()
    saved = path.read_bytes()
    wrong = path.with_name("invalid.json")
    wrong.write_bytes(b"{}")
    assert cli.main(["models", "activate", str(wrong)]) == 2
    assert registry.selection()[0] == base
    assert cli.main(["models", "activate", str(path), "--json"]) == 0
    active, active_path, origin = registry.selection()
    assert origin == "active" and active == candidate
    assert registry.selection(registry.SHIPPED)[0] == base
    assert cli.main(["models", "activate", str(registry.SHIPPED)]) == 0
    assert registry.selection()[0] == base
    assert registry.load(active_path) == candidate
    assert path.read_bytes() == saved
    assert prices.read_bytes() == b"[budget_fallback]\ndefault = 2.50\n"
    assert not db.exists()


def test_cli_refresh_dry_run_diff_and_status(docs, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(cli, "Store", lambda *a, **k: pytest.fail("opened a database"))
    run = refresh.refresh
    monkeypatch.setattr(refresh, "refresh", lambda *a, **k: run(*a, **k, fetch=fixture_fetch(docs)))
    output = tmp_path / "candidate"
    args = ["models", "refresh", "--output", str(output), "--providers", "openai", "--json"]
    assert cli.main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["changes"]
    assert not output.exists()
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    candidate = report["candidate_path"]
    assert cli.main(["models", "diff", str(registry.SHIPPED), candidate, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changes"] == report["changes"]
    assert cli.main(["models", "validate", candidate, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"]
    assert cli.main(["models", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["selection"] == "bundled"
    assert cli.main(["models", "list", "--registry", candidate, "--json"]) == 0
    assert any(r["model_id"] == "gpt-example" for r in json.loads(capsys.readouterr().out)["models"])


async def test_activation_changes_only_future_pins_and_keeps_profiles(docs, cfg, store, monkeypatch, tmp_path):
    from orch import live_routing
    from orch.supervisor import Supervisor

    # Keep the test's disposable parent separate from the simulated write roots.
    monkeypatch.setattr(live_routing, "SANDBOX_TEMP_ROOTS", (tmp_path / "worker-tmp",))
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(tmp_path / "state"))
    cfg.cwd = tmp_path / "workspace"
    cfg.cwd.mkdir()
    cfg.router = "shadow"
    first = registry.load()
    updated, report = refresh.refresh(first, refresh.PROVIDERS, fetch=fixture_fetch(docs))
    path = Path(refresh.publish(tmp_path / "candidates", updated, report)["candidate_path"])
    original = Supervisor._plan

    async def plan(self):
        assert self._shadow.snapshot == first
        registry.activate(path)
        assert self._shadow.snapshot == first
        return await original(self)

    monkeypatch.setattr(Supervisor, "_plan", plan)
    sup = Supervisor(cfg, store)
    first_run = await sup.run("synthetic registry activation")
    assert sup.phase == "done"
    monkeypatch.setattr(Supervisor, "_plan", original)
    later = Supervisor(cfg, store)
    second_run = await later.run("synthetic later run")
    assert later.phase == "done"
    assert later._shadow.snapshot == updated
    assert [slot.profile for slot in later.slots] == [slot.profile for slot in sup.slots]
    pinned = store.conn.execute("SELECT content_hash, payload_json FROM model_registry_snapshots ORDER BY id").fetchall()
    assert [tuple(row) for row in pinned] == [(first.content_hash, first.payload), (updated.content_hash, updated.payload)]
    assert store.run(first_run)["registry_snapshot_id"] != store.run(second_run)["registry_snapshot_id"]


async def test_rules_attestation_remains_bound_to_reviewed_snapshot(tmp_path, monkeypatch):
    from time import time

    from test_shadow_router import A, B, catalog

    from orch import live_routing
    from orch.agents import AgentResult
    from orch.config import Config

    base = catalog()
    path = tmp_path / "base.json"
    path.write_text(base.payload)
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(live_routing, "_directory", lambda: tmp_path / "attestations")
    scope = live_routing.Invocation("/fake/claude", {}, "9.8.7", "fixture-context")
    monkeypatch.setattr(live_routing, "invocation", lambda _: scope)

    async def verify_agent(backend, profile, *args, **kwargs):
        return AgentResult(status="ok", model_resolved=profile.model, cost_usd=0.125)

    monkeypatch.setattr(live_routing, "run_agent", verify_agent)
    cfg = Config(cwd=tmp_path, workspace="shared")
    refs = {profile: await live_routing.verify(cfg, base, profile, 0.25) for profile in (A, B)}
    data = base.as_dict()
    unrelated = next(model for model in data["models"] if model["provider"] == "openai")
    unrelated["pricing"][0]["input"] = "2"
    candidate = registry.parse(data)
    changed = tmp_path / "changed.json"
    changed.write_text(candidate.payload)
    registry.activate(changed)
    selected = registry.selection()[0]
    assert selected == candidate
    for profile in refs:
        assert live_routing.evidence(selected, profile, scope, time())[1].source == "attestation_missing"
    registry.activate(path)
    for profile, ref in refs.items():
        observed, _ = live_routing.evidence(registry.selection()[0], profile, scope, time())
        assert observed.evidence[0].reference == ref


def test_publication_collision_retains_existing_artifacts(docs, tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(tmp_path / "reviewed"))
    base, _ = registry.activate(registry.SHIPPED)
    candidate, report = refresh.refresh(base, refresh.PROVIDERS, fetch=fixture_fetch(docs))
    output = tmp_path / "output"
    directory = output / "snapshots"
    directory.mkdir(parents=True)
    collision = directory / f"{candidate.content_hash}.json"
    collision.write_bytes(b"reviewed file")
    with pytest.raises(FileExistsError):
        refresh.publish(output, candidate, report)
    assert collision.read_bytes() == b"reviewed file"
    assert list(directory.iterdir()) == [collision]
    assert not (output / "reports").exists()
    assert registry.selection()[0] == base


def test_invalid_pointer_never_overrides_explicit_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(tmp_path))
    (tmp_path / "active").write_text("invalid")
    with pytest.raises(registry.Invalid, match="invalid active registry pointer"):
        registry.selection()
    snapshot, path, selection = registry.selection(registry.SHIPPED)
    assert snapshot == registry.load()
    assert path == registry.SHIPPED
    assert selection == "explicit"


@pytest.mark.parametrize(("metadata", "message"), [
    ({"identity": "moving_alias"}, "moving alias cannot declare an exact version"),
    ({"api_alias_target": "gpt-5-codex"}, "alias cannot target itself"),
])
def test_validate_rejects_inconsistent_alias_identity(metadata, message):
    data = registry.load().as_dict()
    model = data["models"][0]
    refs = model["evidence"]["/model_id"]
    model["version"] = model["model_id"]
    model["evidence"]["/version"] = refs
    model["published"] = metadata
    model["evidence"]["/published"] = refs
    with pytest.raises(registry.Invalid, match=message):
        registry.parse(data)


def test_final_scoped_lifecycle_and_explicit_historical_aliases(docs):
    claims = parsers.openai_lifecycle(docs[source.OPENAI_LIFECYCLE].decode())
    assert not claims.conflicts
    for model, announced, shutdown, replacement in (
        ("gpt-historical", "2025-09-26", "2026-03-26", "gpt-example"),
        ("code-example", "2023-07-06", "2024-01-04", "gpt-example"),
    ):
        assert claims.facts[model, "/lifecycle/deprecated_at"] == announced
        assert claims.facts[model, "/lifecycle/retired_at"] == shutdown
        assert claims.facts[model, "/published/api_replacements"] == [replacement]
    assert claims.facts["gpt-preview", "/published/api_alias_target"] == "gpt-example-0125-preview"
    assert claims.facts["gpt-preview-completions", "/published/identity"] == "moving_alias"
    assert claims.facts["gpt-example-0125-preview", "/published/identity"] == "exact"


def test_document_examples_and_unknown_values_do_not_confirm_facts(docs):
    example = b"```markdown\nModel ID: `gpt-example-in-code`\n```\n"
    docs[OA_DETAIL] = example + docs[OA_DETAIL].replace(b"text, image", b"text,image")
    base = registry.load()
    candidate, report = refresh.refresh(base, ("openai",), fetch=fixture_fetch(docs))
    assert report["outcome"] == "success"
    model = candidate.find("openai/gpt-example")
    assert model["capabilities"]["text_input"] is model["capabilities"]["image_input"] is True
    assert "gpt-example-in-code" not in candidate.payload
    docs[OA_DETAIL] = docs[OA_DETAIL].replace(b"text,image", b"text, newmedia")
    candidate, report = refresh.refresh(base, ("openai",), fetch=fixture_fetch(docs))
    assert report["outcome"] == "success"
    model = candidate.find("openai/gpt-example")
    assert model["capabilities"]["text_input"] is True
    assert "image_input" not in model["capabilities"]
    assert not report["conflicts"]


def test_conditional_price_annotation_leaves_rate_unknown(docs):
    docs[source.CLAUDE_PRICES] = docs[source.CLAUDE_PRICES].replace(
        b"$1 / MTok", b"$1 / MTok<sup>4</sup>")
    candidate, _ = refresh.refresh(registry.load(), ("anthropic",), fetch=fixture_fetch(docs))
    pricing = candidate.find("anthropic/claude-opus-8")["pricing"]
    assert pricing[0]["input"] is None
    assert pricing[0]["cache_read"] == "0.1"
    assert pricing[0]["output"] == "5"


def test_source_dispute_cannot_confirm_fact_through_activation(docs, tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(tmp_path / "state"))
    reviewed, _ = registry.activate(registry.SHIPPED)
    docs[OA_DETAIL] = docs[OA_DETAIL].replace(b"text, image", b"text")
    docs[OA_DETAIL] = docs[OA_DETAIL].replace(b"- streaming", b"- streaming\n- image_input")
    candidate, report = refresh.refresh(reviewed, ("openai",), fetch=fixture_fetch(docs))
    assert report["outcome"] == "conflict_detected"
    assert report["conflicts"][0]["field"] == "/capabilities/image_input"
    assert "image_input" not in candidate.find("openai/gpt-example")["capabilities"]
    path = refresh.publish(tmp_path / "candidates", candidate, report)["candidate_path"]
    assert registry.selection()[0] == reviewed
    registry.activate(Path(path))
    assert "image_input" not in registry.selection()[0].find("openai/gpt-example")["capabilities"]


@pytest.mark.parametrize(("target", "kind"), [
    ("active", "symlink"), ("active", "hardlink"), ("active", "fifo"),
    ("snapshot", "symlink"), ("snapshot", "hardlink"), ("snapshot", "fifo"),
    ("snapshots", "symlink"), ("state", "symlink"),
])
def test_active_storage_rejects_unsafe_files_and_directories(tmp_path, monkeypatch, target, kind):
    import os

    state = tmp_path / "state"
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(state))
    _, snapshot = registry.activate(registry.SHIPPED)
    path = {"active": state / "active", "snapshot": snapshot, "snapshots": snapshot.parent,
            "state": state}[target]
    moved = path.with_name(path.name + "-original")
    path.rename(moved)
    if kind == "symlink":
        path.symlink_to(moved)
    elif kind == "hardlink":
        os.link(moved, path)
    else:
        os.mkfifo(path)
    with pytest.raises((registry.Invalid, OSError)):
        registry.selection()
    assert registry.selection(registry.SHIPPED)[0] == registry.load()


def test_interrupted_activation_and_hash_mismatch_preserve_selection(docs, tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(tmp_path / "state"))
    previous, _ = registry.activate(registry.SHIPPED)
    fifo = tmp_path / "candidate-fifo"
    os.mkfifo(fifo)
    with pytest.raises(registry.Invalid, match="candidate registry must be a regular file"):
        registry.activate(fifo)
    candidate, report = refresh.refresh(previous, ("openai",), fetch=fixture_fetch(docs))
    path = Path(refresh.publish(tmp_path / "candidates", candidate, report)["candidate_path"])
    wrong = path.with_name(f"{'0' * 64}.json")
    wrong.write_bytes(path.read_bytes())
    with pytest.raises(registry.Invalid, match="filename does not match"):
        registry.activate(wrong)
    publish = registry.publish_bytes

    def interrupt(payload, destination, **kwargs):
        if kwargs.get("replace"):
            raise OSError("synthetic interruption before pointer replacement")
        publish(payload, destination, **kwargs)

    monkeypatch.setattr(registry, "publish_bytes", interrupt)
    with pytest.raises(OSError, match="synthetic interruption"):
        registry.activate(path)
    assert registry.selection()[0] == previous


def test_implicit_registry_rejects_workspace_and_explicit_override_wins(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(workspace / "state"))
    registry.activate(registry.SHIPPED)
    with pytest.raises(registry.Invalid, match="agent write scope"):
        registry.selection(write_roots=(workspace,))
    with pytest.raises(registry.Invalid, match="agent write scope"):
        registry.selection(write_roots=(workspace / "state" / "snapshots",))
    selected, _, mode = registry.selection(registry.SHIPPED, write_roots=(workspace,))
    assert selected == registry.load() and mode == "explicit"


async def test_known_moving_alias_cannot_be_attested(tmp_path, monkeypatch):
    from test_shadow_router import A, catalog

    from orch import live_routing
    from orch.config import Config

    data = catalog().as_dict()
    model = next(m for m in data["models"] if m["model_id"] == A.model)
    model["version"] = None
    model["evidence"].pop("/version", None)
    model["published"] = {"identity": "moving_alias", "api_alias_target": "claude-exact"}
    model["evidence"]["/published"] = model["evidence"]["/model_id"]
    snapshot = registry.parse(data)

    def forbidden(*args, **kwargs):
        pytest.fail("a known moving alias reached verification")

    monkeypatch.setattr(live_routing, "invocation", forbidden)
    monkeypatch.setattr(live_routing, "run_agent", forbidden)
    with pytest.raises(live_routing.RoutingUnavailable, match="exact_registered_anthropic_model_required"):
        await live_routing.verify(Config(cwd=tmp_path, workspace="shared"), snapshot, A, 0.25)


def test_group_writable_state_parent_is_rejected(tmp_path, monkeypatch):
    parent = tmp_path / "untrusted"
    parent.mkdir()
    parent.chmod(0o770)
    state = parent / "state"
    monkeypatch.setenv("ORCH_REGISTRY_STATE", str(state))
    with pytest.raises(registry.Invalid, match="untrusted parent directory"):
        registry.activate(registry.SHIPPED)
    assert not (state / "active").exists()
