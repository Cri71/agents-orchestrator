"""Run pinning preserves canonical registry history in the existing database."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from orch import registry
from orch.store import Store
from orch.supervisor import Supervisor


def test_pin_deduplicates_and_preserves_history(store):
    snapshot = registry.load()
    run = store.create_run("g", "/", {})
    second = store.create_run("g", "/", {})
    first_id = store.pin_registry(run, snapshot)
    assert store.pin_registry(second, registry.parse(snapshot.as_dict())) == first_id
    data = snapshot.as_dict()
    data["models"][0]["lifecycle"]["status"] = "deprecated"
    changed = registry.parse(data)
    with pytest.raises(ValueError, match="already pinned"):
        store.pin_registry(run, changed)
    assert store.conn.execute("SELECT COUNT(*) FROM model_registry_snapshots").fetchone()[0] == 1
    third = store.create_run("g", "/", {})
    assert store.pin_registry(third, changed) != first_id
    row = store.conn.execute("SELECT * FROM model_registry_snapshots WHERE id = ?",
                             (first_id,)).fetchone()
    assert row["content_hash"] == snapshot.content_hash
    assert row["payload_json"] == snapshot.payload
    assert json.loads(row["payload_json"])["models"][0]["version"] is None


def test_pin_rejects_conflicting_bytes(store):
    snapshot = registry.load()
    run = store.create_run("g", "/", {})
    store.conn.execute("INSERT INTO model_registry_snapshots VALUES (1, ?, '{}', 0)",
                       (snapshot.content_hash,))
    store.conn.commit()
    with pytest.raises(ValueError, match="canonical hash"):
        store.pin_registry(run, snapshot)
    assert store.run(run)["registry_snapshot_id"] is None


def test_concurrent_pins_deduplicate(store):
    snapshot = registry.load()
    runs = [store.create_run("g", "/", {}) for _ in range(4)]
    path = store.conn.execute("PRAGMA database_list").fetchone()["file"]

    def pin(run):
        other = Store(path)
        try:
            return other.pin_registry(run, snapshot)
        finally:
            other.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(pin, runs))) == 1
    assert store.conn.execute("SELECT COUNT(*) FROM model_registry_snapshots").fetchone()[0] == 1


async def test_pin_before_planner_and_ignore_later_file_edit(cfg, store, monkeypatch):
    path = cfg.cwd / "registry.json"
    first = registry.load()
    path.write_text(first.payload)
    cfg.router, cfg.registry_path = "shadow", path
    original = Supervisor._plan

    async def plan(self):
        assert store.run(self.run_id)["registry_snapshot_id"]
        path.write_text('{"format_version": 2}')
        return await original(self)

    monkeypatch.setattr(Supervisor, "_plan", plan)
    sup = Supervisor(cfg, store)
    run = await sup.run("g")
    assert sup.phase == "done"
    snapshot_id = store.run(run)["registry_snapshot_id"]
    assert store.conn.execute("SELECT content_hash FROM model_registry_snapshots WHERE id = ?",
                              (snapshot_id,)).fetchone()[0] == first.content_hash
    monkeypatch.setattr(Supervisor, "_plan", original)
    other = Supervisor(cfg, store)
    assert store.run(await other.run("g"))["registry_snapshot_id"] is None
    assert other.phase == "done"
