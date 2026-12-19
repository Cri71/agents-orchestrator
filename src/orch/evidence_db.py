"""Offline ingestion and inspection of persistent Phase 7E evidence."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import ExitStack, closing
from itertools import chain, groupby
from pathlib import Path
from tempfile import TemporaryDirectory

from . import cache
from . import evidence_collection as collection
from . import evidence_scope, registry
from . import requested_evidence as requested
from .calibration import canonical, digest
from .evidence_archive import Archive
from .evidence_schema import SCOPED_EVIDENCE_VERSION
from .store import (
    SCHEMA_VERSION,
    Store,
    StorePathChanged,
    connect_existing,
    require_store_identity,
    validate_evidence_schema,
)

FILTERS = ("id", "source", "local_run_id", "provenance", "backend", "model", "effort", "task_category",
           "topology", "outcome")

VALIDATED_RECORDS_SQL = """SELECT o.*, a.payload_json AS label_json, a.sha256 AS label_sha256,
        a.verdict, a.available_at AS label_available_at, a.origin_sha256 AS label_origin_sha256
        FROM evidence_observations o LEFT JOIN evidence_acceptance a ON a.observation_id=o.id
        ORDER BY o.id, a.available_at, a.sha256"""


class ImportProblem(ValueError):
    def __init__(self, status, reason, identity=None):
        super().__init__(reason)
        self.status = status
        self.identity = identity


def require_schema(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    requested.require(version in (SCHEMA_VERSION, SCOPED_EVIDENCE_VERSION),
                      f"unsupported persistent evidence schema {version}")
    validate_evidence_schema(conn)
    return version


def archive_records(archive):
    names = archive.names()
    pending_labels = {name for name in names if name.startswith("label-")}
    for doc in collection.observations(archive, names=names):
        yield doc, archive.manifest["sha256"]
        name = f"label-{doc['id']}.json"
        if not doc["checkpoint"] and name in pending_labels:
            pending_labels.remove(name)
            label = archive.read(name)
            requested.require(label.get("observation") == doc["id"] and label.get("kind") in collection.LABEL_KINDS,
                              "incorrect archive acceptance binding")
            yield label, archive.manifest["sha256"]
    if pending_labels:
        raise ImportProblem("missing_observation", "archive contains a label without its finalized observation")


def records(path):
    if path.is_dir():
        with Archive(path) as archive:
            yield from archive_records(archive)
        return
    doc = requested.read(path)
    kind = doc.get("kind")
    if kind == collection.KIND:
        yield collection.validate(doc), None
    elif kind in collection.LABEL_KINDS:
        yield doc, None
    elif kind == requested.KIND:
        for row in requested.validate_artifact(doc)["rows"]:
            if row["provenance"] != "controlled":
                raise ImportProblem("unsupported", "standalone requested-profile rows need a controlled source binding")
            observation = collection.controlled_document(row)
            yield observation, doc["sha256"]
            if row["label"] is not None:
                result = {k: v for k, v in row["label"].items() if k != "observation"}
                yield collection.label_document(observation, result), doc["sha256"]
    else:
        raise ImportProblem("unsupported", "unsupported evidence artifact kind or version")


def _source_unit(doc):
    if doc["provenance"] == "controlled":
        return doc["requested"]["original_id"]
    return collection._source_run(doc["record"], doc["uid"])


def _validate_projection(row, doc):
    keys = ("id", "sha256", "source", "uid", "provenance", "available_at")
    requested.require(all(row[k] == doc[k] for k in keys)
                      and row["source_unit"] == _source_unit(doc)
                      and tuple(row[k] for k in ("backend", "model", "effort", "task_category", "topology", "outcome"))
                      == _dimensions(doc)
                      and (row["local_run_id"] is None or doc["record"] is not None
                           and row["local_run_id"] == doc["record"]["run_id"]),
                      "stored observation projection mismatch")
    requested.require(not doc["checkpoint"] and (doc["record"] or doc["requested"])["finished_at"] is not None,
                      "stored observation is provisional")


def _load_observation(row):
    doc = collection.validate(json.loads(row["payload_json"], object_pairs_hook=registry._object,
                                         parse_constant=registry._constant))
    _validate_projection(row, doc)
    return doc


def _load_label(row, doc):
    label = collection.validate_label(doc, json.loads(row["payload_json"], object_pairs_hook=registry._object,
                                         parse_constant=registry._constant))
    if (label["sha256"], label["result"]["verdict"], label["result"]["available_at"]) != (
            row["sha256"], row["verdict"], row["available_at"]):
        raise ValueError("stored acceptance identity mismatch")
    return label


def _one(values):
    values = set(values)
    return values.pop() if len(values) == 1 else None


def _dimensions(doc):
    record, row = doc["record"], doc["requested"]
    base = row or record
    profiles = [({**a["requested"], "backend": a["backend"]} if row and a["requested"] else
                 {} if row else a["requested"]) for a in base["attempts"] if a["role"] == "worker"]
    category = row["task"]["type"] if row else _one(t["features"]["category"] for t in record["tasks"])
    return (*(_one(p.get(k) for p in profiles) for k in ("backend", "model", "effort")), category,
            row["scope"]["topology"] if row else record["topology"], row["execution"] if row else record["status"])


def native_link(store, doc):
    record = doc["record"]
    if store is None or record is None:
        return None
    run_id = record["run_id"]
    run = store.run(run_id)
    if run is None:
        return None
    cfg = json.loads(run["config_json"] or "{}")
    marker = cfg.get("_evidence_collection")
    if not isinstance(marker, dict) or marker.get("source") != doc["source"]:
        return None
    # A restored clone can reuse a numeric run ID for a different execution.
    if marker.get("uid") != doc["uid"]:
        return None
    projected = collection.project_run(store, run_id, doc["source"], doc["provenance"], doc["available_at"])
    if projected is None or not collection._same_observation(doc, projected):
        raise ImportProblem("conflicting", "native marker matches but execution facts differ", doc["id"])
    return run_id


def existing_observation(conn, doc, encoded):
    id_ = doc["id"]
    old = conn.execute("SELECT * FROM evidence_observations WHERE id=?", (id_,)).fetchone()
    if old is not None:
        if old["payload_json"] != encoded or old["sha256"] != doc["sha256"]:
            raise ImportProblem("conflicting", "observation identity already has different sealed content", id_)
        _validate_projection(old, doc)
    return old


def _insert_observation(conn, doc, origin, received, native, *, check_native):
    id_ = doc["id"]
    encoded = canonical(doc).decode()
    old = existing_observation(conn, doc, encoded)
    if old is not None:
        if check_native and old["local_run_id"] != native:
            raise ImportProblem("conflicting", "observation was imported with a different local binding", id_)
        return False

    try:
        conn.execute("""INSERT INTO evidence_observations (
            id, source, uid, provenance, source_unit, local_run_id, sha256, available_at, received_at,
            origin_sha256, backend, model, effort, task_category, topology, outcome, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     (id_, doc["source"], doc["uid"], doc["provenance"], _source_unit(doc), native, doc["sha256"],
                      doc["available_at"], received, origin, *_dimensions(doc), encoded))
    except sqlite3.IntegrityError as exc:
        if str(exc).startswith("UNIQUE constraint failed"):
            raise ImportProblem("conflicting", "source unit or local run already bound", id_) from exc
        raise
    return True


def _compatible_label(left, right):
    a, b = left["result"], right["result"]
    return a["artifact"] == b["artifact"] and (
        left["provenance"] != right["provenance"]
        or all(a[key] == b[key] for key in ("verdict", "integrity", "functional_tests"))
    )


def existing_label(conn, doc, label):
    id_ = doc["id"]
    match = None
    for old in conn.execute("SELECT * FROM evidence_acceptance WHERE observation_id=?", (id_,)):
        previous = _load_label(old, doc)
        if previous["sha256"] == label["sha256"]:
            match = old
        elif not _compatible_label(previous, label):
            raise ImportProblem("conflicting", "incompatible acceptance evaluation for observation", id_)
    return match


def _insert_label(conn, label, origin, received):
    id_ = label.get("observation")
    requested.require(requested.is_hash(id_), "invalid acceptance observation identity")
    row = conn.execute("SELECT * FROM evidence_observations WHERE id=?", (id_,)).fetchone()
    if row is None:
        raise ImportProblem("missing_observation", "label references an unavailable finalized observation", id_)
    doc = _load_observation(row)
    collection.validate_label(doc, label)
    result = label["result"]
    if existing_label(conn, doc, label) is not None:
        return False
    conn.execute("""INSERT INTO evidence_acceptance (
        observation_id, sha256, verdict, available_at, received_at, origin_sha256, payload_json
    ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                 (id_, label["sha256"], result["verdict"], result["available_at"], received, origin,
                  canonical(label).decode()))
    return True


def import_evidence(path: Path, source: Path, *, dry_run=False, link_native=False):
    """Validate and apply a whole input atomically, or preview on a private SQLite copy."""
    result = import_records(path, source, lambda: records(source), dry_run=dry_run, link_native=link_native)
    result.pop("receipt_at", None)
    return result


def import_records(path, source, supplied, *, dry_run=False, link_native=False, timeout=5.0,
                   destination_identity=None):
    """Apply an input whose iterator yields validated observations and sealed labels."""
    result = {"status": "validated" if dry_run else "committed", "dry_run": dry_run,
              "database": str(path.absolute()), "input": str(source.absolute()), "schema_version": None,
              "observations": {"new": 0, "duplicate": 0}, "labels": {"new": 0, "duplicate": 0},
              "provisional": 0, "sources": [], "problem": None}
    received = time.time()
    namespaces = set()
    id_ = None
    try:
        with ExitStack() as stack:
            if destination_identity is not None:
                require_store_identity(path, destination_identity)
            reader = stack.enter_context(closing(Store(path, read_only=True))) if dry_run or link_native else None
            if dry_run:
                scratch = stack.enter_context(cache.temporary())
                directory = stack.enter_context(TemporaryDirectory(dir=scratch))
                preview = Path(directory) / "preview.db"
                connection = sqlite3.connect(preview)
            else:
                connection = connect_existing(path, read_only=False, timeout=timeout)
            conn = stack.enter_context(closing(connection))
            conn.row_factory = sqlite3.Row
            if destination_identity is not None:
                require_store_identity(path, destination_identity)
            if dry_run:
                reader.conn.execute("BEGIN")
                result["schema_version"] = reader.schema_version()
                if result["schema_version"] not in (SCHEMA_VERSION, SCOPED_EVIDENCE_VERSION):
                    raise ImportProblem("unsupported", "target must use a supported evidence schema")
                reader.conn.backup(conn)
                reader.conn.rollback()
                if link_native:
                    reader = stack.enter_context(closing(Store(preview, read_only=True)))
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                result["schema_version"] = conn.execute("PRAGMA user_version").fetchone()[0]
                if result["schema_version"] not in (SCHEMA_VERSION, SCOPED_EVIDENCE_VERSION):
                    raise ImportProblem("unsupported", "target must use a supported evidence schema")
                validate_evidence_schema(conn)
                scope = evidence_scope.store_scope(conn)
                requested.require(not scope.accumulating, "accumulating benchmark Stores require a pipeline receipt")
                if link_native:
                    reader.conn.execute("BEGIN")
                try:
                    for doc, origin in supplied():
                        id_ = doc.get("id") or doc.get("observation")
                        if doc["kind"] == collection.KIND:
                            namespaces.add(doc["source"])
                            if doc["checkpoint"] or (doc["record"] or doc["requested"])["finished_at"] is None:
                                result["provisional"] += 1
                                continue
                            scope.check(doc, origin)
                            if scope.doc is not None:
                                previous = conn.execute("SELECT origin_sha256 FROM evidence_observations WHERE id=?",
                                                        (id_,)).fetchone()
                                requested.require(previous is None or previous[0] == origin, "observation origin changed")
                            native = native_link(reader, doc) if link_native else None
                            new = _insert_observation(conn, doc, origin, received, native,
                                                      check_native=link_native)
                            group = "observations"
                        else:
                            target = conn.execute("SELECT * FROM evidence_observations WHERE id=?",
                                                  (doc["observation"],)).fetchone()
                            if target is None:
                                raise ImportProblem("missing_observation", "label references an unavailable finalized observation", id_)
                            scope.check(_load_observation(target), target["origin_sha256"], doc, label_origin=origin)
                            new = _insert_label(conn, doc, origin, received)
                            namespaces.add(target["source"])
                            group = "labels"
                        result[group]["new" if new else "duplicate"] += 1
                    if destination_identity is not None:
                        require_store_identity(path, destination_identity)
                finally:
                    # A read transaction on a rollback-journal Store blocks the write commit.
                    if reader is not None:
                        reader.conn.rollback()
    except ImportProblem as exc:
        result["problem"] = {"status": exc.status, "reason": str(exc), "identity": exc.identity}
    except (ValueError, LookupError, TypeError, AttributeError, OverflowError, RecursionError):
        result["problem"] = {"status": "rejected", "reason": "evidence or database validation failed",
                             "identity": id_ if requested.is_hash(id_) else None}
    except StorePathChanged:
        result["problem"] = {"status": "failed", "reason": "destination_changed", "identity": None}
    except (OSError, sqlite3.Error) as exc:
        code = getattr(exc, "sqlite_errorname", None)
        reason = "database_busy" if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc) else (
            code or type(exc).__name__)
        result["problem"] = {"status": "failed", "reason": reason, "identity": None}
    result["sources"] = sorted(namespaces)
    if result["problem"]:
        result["status"] = "rolled_back"
    result["committed"] = {group: result[group]["new"] if result["status"] == "committed" else 0
                           for group in ("observations", "labels")}
    if any(result["committed"].values()):
        result["receipt_at"] = received
    return result


def query(conn, *, filters=None, since=None, until=None, verdict=None, limit=100):
    """Return bounded metadata in evidence-availability order, retaining SQL NULLs."""
    require_schema(conn)
    filters = filters or {}
    requested.require(set(filters) <= set(FILTERS), "unsupported evidence filter")
    requested.require(type(limit) is int and 1 <= limit <= 10_000, "limit must be between 1 and 10000")
    requested.require(all(t is None or requested.number(t) for t in (since, until))
                      and (since is None or until is None or since < until), "invalid availability window")
    requested.require(verdict is None or verdict in collection.FORMAL | collection.MANUAL | {"unlabelled"},
                      "unsupported acceptance filter")
    conditions = [f"o.{k}=?" for k in filters]
    params = list(filters.values())
    for op, bound in ((">=", since), ("<", until)):
        if bound is not None:
            conditions.append(f"o.available_at {op} ?")
            params.append(bound)
    if verdict == "unlabelled":
        conditions.append("NOT EXISTS (SELECT 1 FROM evidence_acceptance a WHERE a.observation_id=o.id)")
    elif verdict is not None:
        conditions.append("EXISTS (SELECT 1 FROM evidence_acceptance a WHERE a.observation_id=o.id AND a.verdict=?)")
        params.append(verdict)
    where = " AND ".join(conditions) or "1"
    rows = conn.execute(f"""SELECT
        o.*, (SELECT COUNT(*) FROM evidence_acceptance a WHERE a.observation_id=o.id) AS label_count
        FROM evidence_observations o WHERE {where} ORDER BY o.available_at, o.id LIMIT ?""", (*params, limit))
    result = []
    for row in rows:
        doc = _load_observation(row)
        if verdict is not None and verdict != "unlabelled":
            requested.require(any(label["result"]["verdict"] == verdict for label in _labels(conn, doc)),
                              "stored verdict filter mismatch")
        metadata = dict(row)
        del metadata["payload_json"], metadata["source_unit"]
        result.append(metadata)
    return result


def labels(conn, observation_id):
    require_schema(conn)
    row = conn.execute("SELECT * FROM evidence_observations WHERE id=?", (observation_id,)).fetchone()
    requested.require(row is not None, "observation unavailable")
    return _labels(conn, _load_observation(row))


def _labels(conn, doc):
    return [_load_label(r, doc) for r in conn.execute(
        """SELECT * FROM evidence_acceptance WHERE observation_id=?
           ORDER BY available_at, sha256""", (doc["id"],))]


def pairs(conn, *, as_of=None, purpose="production"):
    """Read evidence for the requested purpose. Audit callers may request all records."""
    for doc, evaluations in validated_records(conn, purpose=purpose):
        yield doc, preferred_label(evaluations, as_of)


def preferred_label(evaluations, as_of=None):
    visible = (label for label in evaluations if as_of is None or label["result"]["available_at"] < as_of)
    return min(visible, key=lambda label: (label["provenance"] == "manual_operator",
                                          label["result"]["available_at"], label["sha256"]), default=None)


def validated_records(conn, *, purpose=None):
    """Read observations and all compatible evaluations from the caller's read transaction."""
    require_schema(conn)
    scope = evidence_scope.store_scope(conn)
    requested.require(purpose in (None, "production", *evidence_scope.SPLITS), "unknown evidence purpose")
    if purpose is not None and scope.purpose != purpose:
        return
    rows = conn.execute(VALIDATED_RECORDS_SQL)
    for _, group in groupby(rows, lambda r: r["id"]):
        first = next(group)
        doc = _load_observation(first)
        if scope.doc is not None:
            scope.check(doc, first["origin_sha256"])
        evaluations, by_provenance = [], {}
        for row in chain((first,), group):
            if row["label_json"] is None:
                continue
            label = _load_label({"payload_json": row["label_json"], "sha256": row["label_sha256"],
                                 "verdict": row["verdict"], "available_at": row["label_available_at"]}, doc)
            if scope.doc is not None:
                scope.check(doc, first["origin_sha256"], label, label_origin=row["label_origin_sha256"])
            for previous in by_provenance.values():
                requested.require(_compatible_label(previous, label), "stored acceptance evaluations conflict")
            by_provenance.setdefault(label["provenance"], label)
            evaluations.append(label)
        if purpose != "production" or evidence_scope.decision_input(doc, evaluations):
            yield doc, evaluations


def parity(conn, archive, *, cutoff, until):
    """Compare exact portable input and the existing quality/readiness reports."""
    from .evidence_cli import readiness_report

    archived = {doc["id"]: (doc, collection.accepted_label(archive, doc))
                for doc in collection.observations(archive) if not doc["checkpoint"]}
    stored = {doc["id"]: (doc, label) for doc, label in pairs(conn, purpose=None)}
    left, right = collection.prepared(archive), collection.prepare_pairs(stored.values())
    quality_left = collection.quality(archive, cutoff)
    quality_right = collection.quality_pairs(stored.values(), cutoff)
    # Checkpoints are deliberately outside finalized storage.
    checkpoint_count = quality_left["totals"].pop("checkpoints", 0)
    results = {
        "sealed_observations_and_labels": canonical(archived) == canonical(stored),
        "canonical_calibration_input": canonical(left) == canonical(right),
        "quality": canonical(quality_left) == canonical(quality_right),
        "readiness": canonical(readiness_report(left, cutoff, until)) == canonical(readiness_report(right, cutoff, until)),
    }
    return {"equal": all(results.values()), "comparisons": results, "archive_checkpoints_excluded": checkpoint_count,
            "archive_count": len(archived), "database_count": len(stored), "archive_sha256": left["sha256"],
            "database_sha256": right["sha256"], "quality_sha256": digest(quality_right),
            "archive_only": sorted(archived.keys() - stored.keys()), "database_only": sorted(stored.keys() - archived.keys())}
