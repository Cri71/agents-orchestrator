"""Run a campaign through the real CLI and native runner with a fake Codex binary."""

from datetime import datetime, timezone
import json
from pathlib import Path
from queue import Queue
import shutil
import threading
from types import SimpleNamespace

import pytest

from orch import benchmark_campaign, benchmark_catalog, benchmark_manifest as manifest
from orch import campaign_runner as runner, codex_account, evidence_scope, live_routing
from orch import performance_profiles, registry, routine
from orch.calibration import digest
from orch.evidence_archive import sealed, verify
from test_benchmark_pipeline import open_counts
from test_routine import (  # noqa: F401
    candidate_policy, case_files, codex_setup, fake_operator, observer,
    prepare_fake, public_test_bundle, rules, saved_login,
)


@pytest.mark.parametrize("fake_operator", ["0.177.4"], indirect=True)
def test_unattended_cli_preserves_json_during_heartbeat_and_resume(case_files, tmp_path, monkeypatch, capsys):
    binary, request, _ = case_files
    prepare_fake(binary, "unattended", monkeypatch, "0.177.4")
    assets = request.parent
    template = json.loads(request.read_text())
    raw = registry.load(assets / "registry.json").as_dict()
    model = raw["models"][0]
    model["capabilities"]["tool_calling"] = True
    snapshot = registry.parse(raw)
    runner.publish(assets / "registry.json", snapshot.as_dict(), replace=True)
    monkeypatch.setattr(routine, "REGISTRY", snapshot.content_hash)
    monkeypatch.setattr(live_routing, "_directory", lambda: Path.home() / ".orch/routing-attestations")

    family = tmp_path / "family"
    family.mkdir(mode=0o700)
    shutil.copytree(template["workspace"], family / "seed")
    for name in ("runner.py", "inputs", "expected"):
        shutil.copyfile(assets / name, family / name).chmod(0o600)
    family_id = digest("native campaign family")
    runner.publish(family / "request-template.json", template)
    families = tmp_path / "families.json"
    runner.publish(families, {family_id: str(family)})
    validator = {k: template.get(k) for k in (
        "class", "source", "baseline_sha256", "baseline_failure", "test", "test_sha256",
        "bundle_sha256", "checkout_max_bytes")}
    descriptor = {"id": "t1", "title": "Native fixture", "prompt": template["goal"],
                  "files": [template["source"]], "depends_on": []}
    evaluator = manifest.evaluator(template["resources"])
    suite = sealed({"kind": benchmark_catalog.KIND, "name": "native-fixture", "version": "1.0.0",
                    "window": "training", "protocol": manifest.UNATTENDED, "families": [{
                        "family": family_id, "name": descriptor["title"], "parent": None,
                        "category": "maintenance", "difficulty": "easy", "seed_commit": template["base"],
                        "goal": digest(template["goal"]), "fixture": manifest.fixture(validator),
                        "evaluator": evaluator, "descriptor": digest(descriptor), "validator": validator,
                        "oracle": {"scheme": "routine-evaluator-v1", "digest": evaluator}}]})
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir(mode=0o700)
    benchmark_catalog.publish(catalog_dir, suite)

    high = {"provider": "openai", "backend": "codex", "model_id": model["model_id"],
            "version": model["version"], "effort": "high"}
    policy_path = assets / "policy.json"
    policy = json.loads(policy_path.read_text())
    plan = benchmark_campaign.compile_plan({
        "schema": 1, "registry_sha256": snapshot.content_hash, "classification": "training",
        "suite": {k: suite[k] for k in ("name", "version", "sha256")},
        "candidates": [{**high, "effort": "low"}], "controls": [high], "planner": high, "reviewer": high,
        "repetitions": 1, "seed": None,
        "as_of": datetime.fromtimestamp(policy["reviewed_at"], timezone.utc).date().isoformat(),
        "token_budgets": {role: {"input": routine.INPUT_TOKENS, "output": routine.OUTPUT_TOKENS,
                                "cache_read": 0, "cache_write": 0} for role in benchmark_campaign.LAUNCH_ROLES},
    }, snapshot, benchmark_catalog.load(catalog_dir))
    runner.publish(tmp_path / "plan.json", plan)
    account = codex_account._account_scope({
        "account": {"type": "chatgpt"}, "userId": "private-fake-user",
        "workspaceRouting": {"chatgptAccountId": "private-fake-workspace",
                             "backendOrigin": "https://chatgpt.com", "accountRoutingOverride": "NO_CONSTRAINT"},
    })
    root = tmp_path / "campaigns"
    root.mkdir(mode=0o700)
    database = tmp_path / "training.db"
    evidence_scope.initialize(database, evidence_scope.accumulation("training"))
    preparation = tmp_path / "preparation.json"
    runner.publish(preparation, {
        "plan": str(tmp_path / "plan.json"), "assets": str(assets), "families": str(families),
        "catalog": str(catalog_dir), "policies": str(policy_path), "account_binding": account,
        "not_before": policy["reviewed_at"], "expires_at": policy["expires_at"],
        "collection": {"database": str(database), "ntfy_url_sha256": None},
    })
    assert runner.main(["prepare", str(root), str(preparation)]) == 0
    prepared = json.loads(capsys.readouterr().out)
    path = prepared["approval"]
    package = runner.Package(Path(path))
    approved = [path, "--approve-campaign", prepared["sha256"]]

    # Drive the real heartbeat thread while capabilities capture stdout and verify captures both streams.
    class Ticks:
        def __init__(self):
            self.requests = Queue()
            self.delivered = threading.Event()
            self.sent = False
            ticks.append(self)

        def wait(self, timeout):
            if self.sent:
                self.delivered.set()
            self.sent = self.requests.get()
            return not self.sent

        def set(self):
            self.requests.put(False)

        def tick(self):
            self.delivered.clear()
            self.requests.put(True)
            assert self.delivered.wait(5)

    ticks = []
    cli_main = routine.cli.main

    def child_cli(args, **kwargs):
        if args[:2] in (["routing", "capabilities"], ["routing", "verify"]):
            ticks[-1].tick()
        return cli_main(args, **kwargs)

    monkeypatch.setattr(runner, "threading", SimpleNamespace(Event=Ticks, Thread=threading.Thread))
    monkeypatch.setattr(routine.cli, "main", child_cli)
    closeout = runner.closeout_rows

    def interrupt_after_first_child(package, assignments=None):
        if assignments:
            raise KeyboardInterrupt
        return closeout(package, assignments)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "closeout_rows", interrupt_after_first_child)
        assert runner.main(["run", *approved]) == 130, capsys.readouterr().err
    interrupted = capsys.readouterr()
    assert "Campaign heartbeat" in interrupted.out
    assert open_counts(database) == (1, 1, 1, 1)

    first = plan["assignments"][0]["id"]
    assert set(package.ledger(first)) == {"claim", "running"}
    assert runner.main(["resume", *approved]) == 0
    finished = capsys.readouterr()
    assert "Campaign heartbeat" in finished.out
    assert "Independent functional verdict passed" in finished.out
    assert open_counts(database)[:3] == (2, 2, 2)
    counts = open_counts(database)

    assert runner.main(["resume", *approved]) == 0
    assert "Campaign heartbeat" not in capsys.readouterr().out
    assert open_counts(database) == counts
    assert runner.main(["status", path]) == 0
    report = json.loads(capsys.readouterr().out)
    verify(report)
    assert report["progress"] == {"passed": 2}
    assert report["telemetry"]["confirmed_starts"] == prepared["limits"]["starts"]

    output = tmp_path / "compact.json"
    assert runner.main(["export", path, str(output)]) == 0
    exported = runner.load(output)
    verify(exported)
    assert len(exported["records"]) == 2
    profiles = performance_profiles.read(package.folder / "profiles", "training")
    assert {p["identity"]["provenance"] for p in profiles} == {"synthetic"}

    for ident, (_, folder, cases) in package.items.items():
        assert set(package.ledger(ident)) == {"claim", "running", "terminal"}
        run = Path(cases["execution"]["directory"]) / "run"
        assert runner.load(run / "before.json")["account_binding"] == "account_binding_available"
        assert runner.load(run / "after.json")["account_binding"] == "account_binding_available"
        assert runner.load(run / "receipt.json")["scope"] == "hardened_shared_edit"
        diagnostics = (run / "receipt.stderr").read_text().splitlines()
        assert all("Campaign heartbeat" not in line for line in diagnostics)
        assert any(json.loads(line).get("kind") == "codex_shared_edit_verification" for line in diagnostics)
        assert runner.load(run / "review.json")
        summary, = folder.glob("results-*/batch-summary.json")
        assert runner.load(summary)["stop"] is None
