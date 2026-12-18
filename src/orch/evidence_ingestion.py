"""Opt-in ingestion of sealed Phase 7E objects and bounded archive reconciliation."""

from __future__ import annotations

import os
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import evidence_collection as collection
from . import evidence_db as db
from . import evidence_scope
from . import requested_evidence as requested
from .calibration import canonical, digest
from .store import Store, StorePathChanged, file_identity, require_store_identity

WRITE_TIMEOUT = 0.2
INVALID = (ValueError, LookupError, TypeError, AttributeError, OverflowError, RecursionError)
EXIT_CODES = {"complete": 0, "invalid_configuration": 2, "partial": 3, "deferred": 4, "conflict": 5}


def enabled_options(parser):
    """The destination itself is the opt-in, following the archive setting."""
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--evidence-db", type=Path, default=os.environ.get("ORCH_EVIDENCE_DB") or None,
                         help="automatically ingest into this existing Schema v5 Store")
    options.add_argument("--no-evidence-ingestion", dest="evidence_db", action="store_const", const=None,
                         help="disable automatic database ingestion for this invocation")


def _problem(identity, status, reason, **details):
    return {"id": identity, "status": status, "reason": reason, **details}


def _group(archive, identity):
    """Read a single identity without a directory inventory."""
    requested.require(requested.is_hash(identity), "invalid observation identity")
    try:
        doc = collection.observation(archive, identity)
    except collection.ObservationUnavailable as exc:
        raise db.ImportProblem("missing_observation", "archive observation has not arrived", identity) from exc
    label = collection.accepted_label(archive, doc)
    if (doc["record"] or doc["requested"])["finished_at"] is None:
        return ()
    origin = archive.manifest["sha256"]
    return ((doc, origin), (label, origin)) if label is not None else ((doc, origin),)


def _destination_identity(path):
    requested.require(path.absolute() == path.resolve(), "evidence Store path must be canonical and link-free")
    return file_identity(path)


def _apply(path, archive, identity, group, destination):
    if not group:
        return {"id": identity, "status": "provisional"}
    # A publisher may have exited after renaming, before syncing the directory.
    archive.sync_publication()
    result = db.import_records(path, archive.path, lambda: iter(group), link_native=True, timeout=WRITE_TIMEOUT,
                               destination_identity=destination)
    problem = result["problem"]
    if problem:
        status = problem["status"]
        return _problem(identity, "deferred" if status == "failed" else status, problem["reason"],
                        schema_version=result["schema_version"])
    committed = result["committed"]
    return {"id": identity, "status": "imported" if any(committed.values()) else "identical",
            "committed": committed, "last_receipt": result.get("receipt_at"), "duplicates": {key: result[key]["duplicate"] for key in committed}}


def ingest(archive, identity, path):
    """The execution and attachment paths use only the published identity."""
    try:
        destination = _destination_identity(path)
        return _apply(path, archive, identity, _group(archive, identity), destination)
    except db.ImportProblem as exc:
        return _problem(identity, "pending_observation", str(exc))
    except FileNotFoundError:
        return _problem(identity, "deferred", "archive object unavailable")
    except collection.UnsupportedArchiveEvidence as exc:
        return _problem(identity, "unsupported", str(exc))
    except INVALID:
        return _problem(identity, "rejected", "archive validation failed")
    except (OSError, sqlite3.Error):
        return _problem(identity, "deferred", "archive or Store unavailable")
    except Exception:  # noqa: BLE001 - diagnostic must preserve a durable publication and omit private exception text
        return _problem(identity, "deferred", "unexpected ingestion failure")


def _inventory(archive):
    groups = {}
    for name in archive.names():
        prefix, _, suffix = name[:-5].partition("-")
        if prefix in ("run", "controlled", "label", "checkpoint"):
            key = suffix if prefix != "checkpoint" and requested.is_hash(suffix) else name
            groups.setdefault(key, []).append(name)
    return groups


def _inspect(store, identity, group, *, enforce_scope=True):
    if not group:
        return {"id": identity, "status": "provisional"}
    doc = group[0][0]
    conn = store.conn
    scope = evidence_scope.store_scope(conn) if enforce_scope else None
    if scope is not None:
        origin = group[0][1]
        label, label_origin = group[1] if len(group) == 2 else (None, None)
        scope.check(doc, origin, label, label_origin=label_origin)
    # Keep the receipt, native binding and label lookup on one read snapshot.
    with conn:
        conn.execute("BEGIN")
        obs = db.existing_observation(conn, doc, canonical(doc).decode())
        if obs is not None and scope is not None and scope.doc is not None:
            requested.require(obs["origin_sha256"] == origin, "observation origin changed")
        if (obs is not None and obs["local_run_id"] is not None
                and db.native_link(store, doc) != obs["local_run_id"]):
            raise db.ImportProblem("conflicting", "stored native execution binding no longer matches", identity)
        label = group[1][0] if len(group) == 2 else None
        found = db.existing_label(conn, doc, label) if obs is not None and label is not None else None
    receipts = [row["received_at"] for row in (obs, found) if row is not None]
    pending_label = label is not None and found is None
    return {"id": identity, "status": "identical" if obs is not None and not pending_label else "pending",
            "pending_observation": obs is None, "pending_label": pending_label,
            "duplicates": {"observations": int(obs is not None), "labels": int(found is not None)},
            "last_receipt": max(receipts, default=None)}


def _classify(archive, identity, names, store, path, apply, destination):
    try:
        require_store_identity(path, destination)
        if not requested.is_hash(identity):
            if len(names) == 1 and names[0].startswith("checkpoint-"):
                doc, = collection.observations(archive, names=names)
                requested.require(doc["checkpoint"], "non-provisional checkpoint")
                return {"id": doc["id"], "status": "provisional"}
            return _problem(identity, "rejected", "invalid archive object name")
        if sum(name.startswith(("run-", "controlled-")) for name in names) > 1:
            return _problem(identity, "conflicting", "multiple observation objects for one identity")
        group = _group(archive, identity)
        status = _inspect(store, identity, group)
        if apply and status["status"] == "pending":
            return _apply(path, archive, identity, group, destination)
        return status
    except db.ImportProblem as exc:
        status = "pending_observation" if exc.status == "missing_observation" else exc.status
        return _problem(identity, status, str(exc))
    except FileNotFoundError:
        return _problem(identity, "deferred", "archive object unavailable")
    except collection.UnsupportedArchiveEvidence as exc:
        return _problem(identity, "unsupported", str(exc))
    except INVALID:
        return _problem(identity, "rejected", "archive or stored evidence validation failed")
    except StorePathChanged:
        return _problem(identity, "deferred", "destination_changed")
    except (OSError, sqlite3.Error):
        return _problem(identity, "deferred", "archive or Store unavailable")
    except Exception:  # noqa: BLE001 - preserve earlier page receipts and sanitize unexpected failures
        return _problem(identity, "deferred", "unexpected ingestion failure")


def reconcile(archive, path, *, limit=100, after=None, identity=None, apply=False):
    """Scan one explicit inventory page. Committed records are the only acknowledgement."""
    requested.require(1 <= limit <= 1000, "ingestion limit must be between 1 and 1000")
    requested.require(identity is None or (after is None and requested.is_hash(identity)), "invalid ingestion identity")
    destination = _destination_identity(path)
    inventory = _inventory(archive) if identity is None else {identity: []}
    remaining = sorted(key for key in inventory if after is None or key > after)
    page = remaining[:limit]
    with closing(Store(path, read_only=True)) as store:
        require_store_identity(path, destination)
        store.conn.execute(f"PRAGMA busy_timeout={int(1000 * WRITE_TIMEOUT)}")
        version = db.require_schema(store.conn)
        entries = [_classify(archive, key, inventory[key], store, path, apply, destination) for key in page]
    destination_changed = False
    try:
        require_store_identity(path, destination)
    except (sqlite3.Error, ValueError):
        destination_changed = True
    counts = Counter(entry["status"] for entry in entries)
    statuses = counts.keys()
    if destination_changed:
        status = "deferred"
    elif statuses & {"rejected", "conflicting", "unsupported"}:
        status = "conflict"
    elif statuses & {"pending_observation", "deferred"}:
        status = "deferred"
    elif len(remaining) > len(page) or "pending" in statuses:
        status = "partial"
    else:
        status = "complete"
    return {"status": status, "archive": archive.manifest["source"], "archive_sha256": archive.manifest["sha256"],
            "destination": digest(str(path.absolute())), "schema_version": version,
            "destination_changed": destination_changed,
            "scope": "identity" if identity is not None else "inventory_page",
            "limit": limit, "writer_timeout_ms": int(1000 * WRITE_TIMEOUT), "counts": dict(counts),
            "next_after": page[-1] if len(remaining) > len(page) else None,
            "records": entries, "examined": len(entries),
            "duplicates": {key: sum(entry.get("duplicates", {}).get(key, 0) for entry in entries)
                           for key in ("observations", "labels")},
            "committed": {key: sum(entry.get("committed", {}).get(key, 0) for entry in entries)
                          for key in ("observations", "labels")},
            "last_known_receipt": max((entry["last_receipt"] for entry in entries
                                       if entry.get("last_receipt") is not None), default=None)}
