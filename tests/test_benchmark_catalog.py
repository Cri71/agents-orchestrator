"""Suite immutability and split enforcement without launching a model."""

from contextlib import closing
from copy import deepcopy

import pytest

from orch import benchmark_catalog as catalog, evidence_collection as collection
from orch import evidence_db, evidence_ingestion, evidence_scope, materialised, requested_calibration, requested_evidence
from orch.calibration import digest
from orch.evidence_archive import Archive, sealed
from orch.store import SchemaTooNew, Store, inspect_database


def reseal(document, **changes):
    return sealed({**{key: value for key, value in document.items() if key != "sha256"}, **changes})


def test_catalog_cli_and_immutable_publication(tmp_path, capsys):
    installed = catalog.load()
    suite = installed.versions["calibration", "1.0.0"]
    assert {t["name"] for t in suite["families"]} == {
        "Stable Unique", "Merge Intervals", "Masked Fields", "Route Hop Count", "Rank Scores",
    }
    assert catalog.main(["list"]) == 0
    assert catalog.main(["inspect", "calibration", "1.0.0"]) == 0
    assert suite["sha256"] in capsys.readouterr().out
    changed = deepcopy(suite["families"])
    first = changed[0]
    parent = digest(first)
    first.update(parent=parent, category="maintenance")
    revised = reseal(suite, version="1.1.0", families=changed)
    assert revised["sha256"] == reseal(dict(reversed(list(revised.items()))))["sha256"]
    catalog.publish(tmp_path, revised)
    published, = tmp_path.glob("*.suite.json")
    before = published.read_bytes()
    catalog.publish(tmp_path, revised)
    assert catalog.main(["--catalog", str(tmp_path), "validate", str(published)]) == 0
    with pytest.raises(ValueError, match="immutable"):
        catalog.publish(tmp_path, reseal(revised, name=revised["name"], version=revised["version"], families=suite["families"]))
    assert published.read_bytes() == before
    assert catalog.load(tmp_path).versions["calibration", "1.0.0"] == suite


def test_catalog_rejects_tampering_lineage_and_split():
    suites = catalog.load()
    suite = suites.versions["calibration", "1.0.0"]
    task = deepcopy(suite["families"][0])
    task["validator"]["test_sha256"] = "a" * 64
    with pytest.raises(ValueError, match="digest"):
        catalog.validate({**suite, "families": [task]})
    with pytest.raises(ValueError, match="validator digest"):
        catalog.validate(reseal(suite, families=[task]))
    task = suite["families"][0]
    with pytest.raises(ValueError, match="multiple roots"):
        catalog.Catalog([suite, reseal(suite, version="2.0.0", families=[{**task, "name": "Changed"}])])
    with pytest.raises(ValueError, match="unrelated family parent"):
        catalog.Catalog([suite, reseal(suite, version="2.0.0",
                                       families=[{**task, "parent": digest(suite["families"][1])}])])
    other = {**task, "family": "f" * 64}
    with pytest.raises(ValueError, match="cross-split"):
        catalog.Catalog([suite, reseal(suite, name="shadow", window="holdout", families=[other])])
    binding = suite["sha256"]
    cell = {**task, "window": "training"}
    with pytest.raises(ValueError, match="assignment does not match"):
        suites.check_cell({**cell, "goal": "a" * 64}, binding, suite["protocol"])


def make_observation(tmp_path, name, binding=None, legacy_source=None):
    path = tmp_path / name
    with Archive(path, initialize="observational", benchmark=binding):
        pass
    # Restore the identity of a historical archive while constructing a synthetic execution.
    if legacy_source:
        manifest = requested_evidence.read(path / "archive.json")
        (path / "archive.json").write_bytes(evidence_scope.canonical(reseal(manifest, source=legacy_source)))
    with Archive(path) as archive, closing(Store(tmp_path / f"{name}.db")) as store:
        run = store.create_run("fixture", ".", {"_evidence_collection": collection.marker(archive)}, created_at=1)
        store.update_run(run, status="done", finished_at=2)
        _, identity = collection.capture(store, run, archive, now=3)
        return path, collection.observation(archive, identity), archive.manifest["sha256"]


def test_ingestion_and_selection_boundaries(tmp_path):
    binding = {"batch": "a" * 64, "cell": "b" * 64, "family": "c" * 64, "window": "holdout"}
    path, doc, _ = make_observation(tmp_path, "held", binding)
    production = tmp_path / "production.db"
    with closing(Store(production)):
        pass
    legacy_source = next(source for source, row in evidence_scope.legacy_sources().items()
                         if row["window"] == "holdout")
    with pytest.raises(ValueError, match="benchmark evidence"):
        requested_calibration.split({"rows": [{"source": legacy_source}]}, 4, None, 1)
    old_path, old_doc, old_origin = make_observation(tmp_path, "legacy", legacy_source=legacy_source)
    for input_path in (path, old_path):
        assert evidence_db.import_evidence(production, input_path)["status"] == "rolled_back"
    with Archive(path) as archive:
        assert evidence_ingestion.reconcile(archive, production, identity=doc["id"])["records"][0]["status"] == "rejected"
    safe_path, safe_doc, _ = make_observation(tmp_path, "production")
    assert evidence_db.import_evidence(production, safe_path)["status"] == "committed"
    # Simulate an unbound database written before purpose enforcement.
    with closing(Store(production)) as store, store.conn:
        assert evidence_db._insert_observation(store.conn, old_doc, old_origin, 4, None, check_native=False)
        assert len(list(evidence_db.validated_records(store.conn))) == 2
        assert [d for d, _ in evidence_db.pairs(store.conn)] == [safe_doc]
        assert list(evidence_db.validated_records(store.conn, purpose="training")) == []
    assert [d for d, _ in materialised.prepare(production, 5)["records"]] == [safe_doc]
    with pytest.raises(ValueError, match="benchmark evidence"):
        materialised.generate(sealed({"kind": materialised.INPUT, "as_of": 5, "records": [[old_doc, []]]}),
                              implementation="a" * 40, cutoff=4)
    # A new case's receipt survives transport but cannot authorize a different split.
    with Archive(path) as archive:
        scope = evidence_scope.case_scope(archive)
        case = tmp_path / "case.db"
        evidence_scope.initialize(case, scope)
        assert evidence_ingestion.ingest(archive, doc["id"], case)["status"] == "imported"
    with pytest.raises(SchemaTooNew):
        Store(case)
    with closing(Store(case, read_only=True)) as store:
        assert inspect_database(store.conn)["schema_version"] == 6
        assert list(evidence_db.validated_records(store.conn, purpose="production")) == []
        assert [d for d, _ in evidence_db.validated_records(store.conn)] == [doc]
    assert materialised.prepare(case, 5)["records"] == []
