"""Classify portable evidence and enforce the purpose of benchmark Stores."""

from __future__ import annotations

import json
import os
from contextlib import closing
from functools import lru_cache
from secrets import token_hex

from . import requested_evidence as requested
from .benchmark_catalog import DATA, SPLITS
from .calibration import canonical
from .evidence_archive import sealed, verify
from .evidence_schema import SCOPED_EVIDENCE_VERSION

KIND = "orch_evidence_scope_v1"
TABLE = "orch_evidence_scope"
ACCUMULATION = "orch_benchmark_accumulation_v1"
ENTRIES = "orch_benchmark_entries"
ASSIGNMENTS = "orch_benchmark_assignments"
INGESTIONS = "orch_benchmark_ingestions"
BINDING = ("batch", "cell", "family", "window")
RECEIPT = ("observation", "observation_sha256", "origin_sha256", "label_sha256", "execution_uid",
           "provenance", "batch", "cell", "family", "suite_sha256", "window")


@lru_cache(maxsize=1)
def legacy_sources():
    doc = requested.read(DATA / "round2-sources.json")
    verify(doc)
    requested.require(doc["kind"] == "orch_legacy_benchmark_sources_v1", "invalid legacy benchmark inventory")
    return doc["sources"]


def benchmark_binding(doc):
    requested.fields(doc, " ".join(BINDING), "invalid benchmark assignment provenance")
    requested.require(doc["window"] in SPLITS and all(requested.is_hash(doc[k]) for k in BINDING[:-1]),
                      "invalid benchmark assignment provenance")
    return doc


def legacy_benchmark(source, *, uid=None, observation=None):
    old = legacy_sources().get(source)
    if old is not None:
        return old
    return next((row for row in legacy_sources().values()
                 if (uid is not None and row["uid"] == uid)
                 or (observation is not None and row["observation"] == observation)), None)


def purpose(doc, labels=()):
    binding = doc.get("benchmark") or legacy_benchmark(doc["source"], uid=doc["uid"], observation=doc["id"])
    if binding:
        return binding["window"]
    if any("approval" in label and label["approval"].get("batch") for label in labels):
        return "unclassified_benchmark"
    return "production"


def decision_row(row):
    """Check a legacy requested-profile row before fitting or replaying it."""
    original = row.get("original_id")
    return not legacy_benchmark(row.get("source"), uid=original.rsplit("/", 1)[-1] if original else row.get("unit"),
                                observation=row.get("id"))


def decision_input(doc, labels=()):
    return purpose(doc, labels) == "production"


def case_scope(archive):
    return sealed({"kind": KIND, "purpose": "case", "origin_sha256": archive.manifest["sha256"],
                   "benchmark": archive.manifest["benchmark"]})


def from_closeout(report, split, catalog):
    verify(report)
    plan = report["ingestion"]
    verify(plan)
    requested.require(split in SPLITS and plan["schema"] == 2 and plan["mode"] == "read_only",
                      "expected a catalog-backed closeout plan")
    section = plan["splits"][split]
    other = plan["splits"]["holdout" if split == "training" else "training"]
    requested.require({row["observation"] for row in section["records"]}.isdisjoint(
        row["observation"] for row in other["records"]), "closeout contains cross-split observations")
    assignments = {(a["batch"], a["cell"]): a for a in report["assignments"]}
    requested.require(not plan["findings"] and not section.get("finding"), "closeout has integrity findings")
    entries = []
    for source in section["records"]:
        a = assignments[source["batch"], source["id"]]
        suite = source["suite_sha256"]
        requested.require(suite and a["suite_sha256"] == suite and not a["findings"]
                          and source["status"] in ("unchecked", "pending", "identical")
                          and (source["label_sha256"] is None or a["acceptance_verified"]), "unverified closeout record")
        catalog.check_cell(a, suite, report["batches"][a["batch"]]["protocol"])
        entry = {key: source[key] for key in RECEIPT if key not in ("cell", "family")}
        entry.update(cell=source["id"], family=a["family"])
        requested.require(entry["window"] == split and all(entry[k] == a[k] for k in (
            "observation", "observation_sha256", "origin_sha256", "label_sha256", "execution_uid")),
            "closeout receipt mismatch")
        entries.append(entry)
    requested.require(bool(entries), "no verified evidence for this split")
    return sealed({"kind": KIND, "purpose": split, "closeout_sha256": report["sha256"],
                   "entries": sorted(entries, key=lambda x: x["observation"])})


def accumulation(split):
    requested.require(split in SPLITS, "an accumulating Store requires a benchmark split")
    return sealed({"kind": ACCUMULATION, "purpose": split, "store_id": token_hex(32)})


def validate_entry(entry, purpose):
    requested.fields(entry, " ".join(RECEIPT), "invalid evidence receipt")
    requested.require(entry["window"] == purpose
                      and entry["provenance"] in ("observational", "synthetic")
                      and all(requested.is_hash(entry[key]) for key in RECEIPT
                              if key not in ("window", "provenance", "label_sha256"))
                      and (entry["label_sha256"] is None or requested.is_hash(entry["label_sha256"])),
                      "invalid evidence receipt")


class Scope:
    def __init__(self, doc=None, conn=None):
        self.doc = doc
        self.purpose = "production" if doc is None else doc["purpose"]
        self.entries = {}
        self.conn = conn
        self.accumulating = doc is not None and doc["kind"] == ACCUMULATION
        if doc is None:
            return
        verify(doc)
        if self.accumulating:
            requested.fields(doc, "kind purpose store_id sha256", "invalid accumulating Store scope")
            requested.require(self.purpose in SPLITS and requested.is_hash(doc["store_id"]),
                              "invalid accumulating Store identity")
            return
        requested.require(doc["kind"] == KIND, "invalid Store scope")
        if self.purpose == "case":
            requested.fields(doc, "kind purpose origin_sha256 benchmark sha256", "invalid case Store scope")
            benchmark_binding(doc["benchmark"])
            requested.require(requested.is_hash(doc["origin_sha256"]), "invalid case archive digest")
        else:
            requested.fields(doc, "kind purpose closeout_sha256 entries sha256", "invalid benchmark Store scope")
            requested.require(self.purpose in SPLITS and requested.is_hash(doc["closeout_sha256"]),
                              "invalid benchmark Store purpose")
            for entry in doc["entries"]:
                validate_entry(entry, self.purpose)
                requested.require(entry["observation"] not in self.entries, "duplicate evidence receipt")
                self.entries[entry["observation"]] = entry

    def entry_record(self, identity):
        row = self.conn.execute(f"SELECT payload FROM {ENTRIES} WHERE observation=?", (identity,)).fetchone()
        if row is None:
            return None
        document = json.loads(row[0])
        verify(document)
        requested.fields(document, "entry ingestion sha256", "invalid accumulated evidence receipt")
        requested.require(document["entry"]["observation"] == identity and requested.is_hash(document["ingestion"]),
                          "stored receipt identity mismatch")
        validate_entry(document["entry"], self.purpose)
        return document

    def entry(self, identity):
        if not self.accumulating:
            return self.entries.get(identity)
        record = self.entry_record(identity)
        return record["entry"] if record else None

    def check(self, doc, origin, label=None, *, label_origin=None):
        binding = doc.get("benchmark")
        if self.purpose == "production":
            requested.require(decision_input(doc, [label] if label else []),
                              "benchmark evidence requires a split-bound destination")
            return
        if self.purpose == "case":
            requested.require(binding == self.doc["benchmark"] and origin == self.doc["origin_sha256"],
                              "evidence does not match case scope")
        else:
            entry = self.entry(doc["id"])
            legacy = legacy_benchmark(doc["source"], uid=doc["uid"], observation=doc["id"])
            requested.require(entry and doc["sha256"] == entry["observation_sha256"]
                              and doc["uid"] == entry["execution_uid"] and doc["provenance"] == entry["provenance"]
                              and origin == entry["origin_sha256"]
                              and (not binding or all(binding[key] == entry[key] for key in BINDING))
                              and (not legacy or all(legacy[key] == entry[key] for key in ("window", "batch", "cell"))),
                              "evidence does not match the split receipt")
            if label:
                requested.require(label["sha256"] == entry["label_sha256"], "label does not match the split receipt")
        if label:
            requested.require(label_origin == origin, "label archive differs from observation archive")
            approval = label.get("approval")
            expected = self.doc["benchmark"] if self.purpose == "case" else entry
            requested.require(not approval or all(approval[key] == expected[key] for key in ("batch", "cell")),
                              "label assignment does not match Store scope")


def store_scope(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (TABLE,)).fetchone()
    requested.require(bool(table) == (version == SCOPED_EVIDENCE_VERSION), "Store scope and version disagree")
    if table is None:
        return Scope()
    row, = conn.execute(f"SELECT payload FROM {TABLE} WHERE id=1")
    return Scope(json.loads(row[0]), conn)


def install(conn, doc):
    """Bind a fresh Store. Existing evidence cannot acquire a new purpose."""
    scope = Scope(doc)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        requested.require(not conn.execute("SELECT 1 FROM evidence_observations LIMIT 1").fetchone(),
                          "Store already contains evidence")
        conn.execute(f"CREATE TABLE {TABLE} (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)")
        conn.execute(f"INSERT INTO {TABLE} VALUES (1, ?)", (canonical(doc).decode(),))
        if scope.accumulating:
            conn.execute(f"CREATE TABLE {ENTRIES} (observation TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            conn.execute(f"""CREATE TABLE {ASSIGNMENTS} (
                         id TEXT PRIMARY KEY, batch TEXT NOT NULL, cell TEXT NOT NULL, payload TEXT NOT NULL,
                         UNIQUE(batch, cell))""")
            conn.execute(f"CREATE TABLE {INGESTIONS} (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        conn.execute(f"PRAGMA user_version={SCOPED_EVIDENCE_VERSION}")


def initialize(path, doc):
    from .store import Store

    requested.require(path.absolute() == path.resolve(), "database path must be canonical")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    with closing(Store(path)) as store:
        install(store.conn, doc)
