"""Frozen assignment, launch-cap and interruption fixtures."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from orch import benchmark_manifest as manifest
from orch.calibration import digest
from orch.evidence_archive import Archive


def specification():
    arms = [
        {"name": "fixed_low", "strategy": "rules", "planner": "codex:gpt-6-luna:low",
         "worker": "codex:gpt-6-luna:low", "reviewer": "codex:gpt-6-luna:low",
         "slots": 1, "tasks": 2, "worker_attempts": 1, "planner_attempts": 2},
        {"name": "policy_baseline", "strategy": "rules", "planner": "codex:gpt-6-luna:low",
         "worker": "codex:gpt-6-luna:low", "reviewer": "codex:gpt-6-luna:low",
         "slots": 1, "tasks": 2, "worker_attempts": 1, "planner_attempts": 2},
        {"name": "two_workers", "strategy": "rules", "planner": "codex:gpt-6-luna:low",
         "worker": "codex:gpt-6-luna:low", "reviewer": "codex:gpt-6-luna:low",
         "slots": 2, "tasks": 2, "worker_attempts": 1, "planner_attempts": 2},
        {"name": "solo", "strategy": "direct_solo", "planner": None, "worker": "codex:gpt-6-luna:low",
         "reviewer": None, "slots": 1, "tasks": 1, "worker_attempts": 1, "planner_attempts": 0},
    ]
    return {"seed": 1, "implementation": "b"*40, "registry": "c"*64, "runtime": "d"*64, "max_invocations": 44,
            "families": [{"family": digest(f"case {n}"), "window": "training" if n < 3 else "holdout",
                          "seed_commit": "a"*40, "goal": digest(n), "evaluator": "f"*64,
                          "arms": deepcopy(arms)} for n in range(4)]}


def test_frozen_families_reference_reuse_and_collected_scope():
    spec = specification()
    plan = manifest.freeze(spec)
    assert len(plan["cells"]) == 12 and sum(plan["expected"].values()) == 36
    assert plan["maximum"] == {"planner": 16, "worker": 16, "reviewer": 8, "solo": 4}
    assert len({cell["id"] for cell in plan["cells"]}) == 12
    assert [cell["window"] for cell in plan["cells"]] == ["training"] * 9 + ["holdout"] * 3
    assert sum(len(cell["references"]) == 2 for cell in plan["cells"]) == 4
    assert {plan["cells"][i]["references"][0] for i in (0, 3, 6)} == {
        "fixed_low", "two_workers", "solo",
    }
    spec["families"].reverse()
    assert manifest.freeze(spec) == plan
    with pytest.raises(ValueError, match="cap"):
        manifest.freeze({**spec, "max_invocations": 43})
    holdout, training = spec["families"][:2]
    holdout["goal"] = training["goal"]
    with pytest.raises(ValueError, match="repeated seed"):
        manifest.freeze(spec)


def test_resume_never_reclaims_started_cell_and_limit_is_checked(tmp_path):
    path = tmp_path / "archive"
    with Archive(path, initialize="synthetic") as archive:
        plan = manifest.register(archive, specification())
        batch = plan["sha256"]
        cell = next(c for c in plan["cells"] if c["config"]["strategy"] == "rules")
        id_ = cell["id"]

    def claim(_):
        with Archive(path) as archive:
            return manifest.claim(archive, batch, id_)

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(claim, range(5))) == 1
    with Archive(path) as archive:
        statuses = {row["cell"]: row["status"] for row in manifest.status(archive, batch)}
        assert statuses[id_] == "claimed_do_not_rerun"
        with pytest.raises(ValueError, match="ceiling"):
            manifest.finish(archive, batch, id_, "failed", {**cell["maximum"], "worker": 20}, None)
        final = manifest.finish(archive, batch, id_, "interrupted", None, None)
        assert manifest.finish(archive, batch, id_, "interrupted", None, None) == final
        assert not manifest.claim(archive, batch, id_)
        with pytest.raises(ValueError, match="conflicting"):
            manifest.finish(archive, batch, id_, "passed", cell["expected"], "a"*64)
        assert {r["cell"]: r["status"] for r in manifest.status(archive, batch)}[id_] == "recorded"


def test_status_rejects_self_sealed_result_without_claim(tmp_path):
    from orch.evidence_archive import sealed

    with Archive(tmp_path / "archive", initialize="synthetic") as archive:
        plan = manifest.register(archive, specification())
        batch = plan["sha256"]
        cell = plan["cells"][0]
        archive.publish(f"result-{batch}-{cell['id']}.json", sealed({"outcome": "passed"}))
        with pytest.raises(ValueError, match="invalid launch claim"):
            manifest.status(archive, batch)
