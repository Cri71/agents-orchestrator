"""Operator-only persistent evidence commands."""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import evidence_collection as collection
from . import evidence_db as db
from . import requested_evidence as requested
from .evidence_archive import Archive
from .evidence_cli import readiness_report
from .requested_cli import timestamp
from .store import (
    SCHEMA_VERSION,
    SchemaTooNew,
    Store,
    backup_database,
    connect_existing,
    inspect_database,
)


def options(parser):
    parser.add_argument("--db", type=Path, required=True, help="explicit Store database")
    commands = parser.add_subparsers(dest="evidence_db_command", required=True)
    commands.add_parser("inspect", help="read schema version and migration preflight")
    backup = commands.add_parser("backup", help="create and verify a consistent new backup")
    backup.add_argument("destination", type=Path)
    commands.add_parser("migrate", help="explicitly upgrade an existing Store with a validated backup")
    importing = commands.add_parser("import", help="import a Phase 7E archive or portable artifact")
    importing.add_argument("source", type=Path)
    importing.add_argument("--dry-run", action="store_true")
    importing.add_argument("--link-native", action="store_true")
    query = commands.add_parser("query", help="list bounded observation metadata")
    for name in db.FILTERS:
        query.add_argument("--" + name.replace("_", "-"), type=int if name == "local_run_id" else str)
    query.add_argument("--since", type=timestamp)
    query.add_argument("--until", type=timestamp)
    query.add_argument("--verdict", choices=sorted(collection.FORMAL | collection.MANUAL | {"unlabelled"}))
    query.add_argument("--limit", type=int, default=100)
    labels = commands.add_parser("labels", help="show independent acceptance evaluations for one observation")
    labels.add_argument("observation")
    quality = commands.add_parser("quality", help="report evidence and acceptance coverage")
    quality.add_argument("--as-of", type=timestamp)
    prepare = commands.add_parser("prepare", help="write a compatible requested-profile artifact")
    prepare.add_argument("--output", type=Path, required=True)
    for name in ("readiness", "parity"):
        report = commands.add_parser(name, help=f"report database {name}")
        report.add_argument("--cutoff", type=timestamp, required=True)
        report.add_argument("--until", type=timestamp)
        if name == "parity":
            report.add_argument("archive", type=Path)
        else:
            report.add_argument("--output", type=Path)


def execute(args, result):
    path = args.db
    command = args.evidence_db_command
    if command == "import":
        result.update(db.import_evidence(path, args.source, dry_run=args.dry_run, link_native=args.link_native))
        return result["status"] != "rolled_back"
    if command == "migrate":
        with closing(Store(path, existing_only=True)) as store:
            result.update(schema_version=store.schema_version(), status="current", integrity="ok",
                          backup=str(store.migration_backup) if store.migration_backup else None)
        return True
    with closing(connect_existing(path, read_only=True)) as conn, conn:
        conn.execute("BEGIN")
        result["schema_version"] = conn.execute("PRAGMA user_version").fetchone()[0]
        if command in ("inspect", "backup"):
            result.update(inspect_database(conn))
            if command == "backup":
                backup_database(conn, args.destination)
                result.update(backup=str(args.destination.resolve()), backup_validated=True)
        else:
            db.require_schema(conn)
            if command == "query":
                filters = {key: getattr(args, key) for key in db.FILTERS if getattr(args, key) is not None}
                result["observations"] = db.query(conn, filters=filters, since=args.since, until=args.until,
                                                  verdict=args.verdict, limit=args.limit)
            elif command == "labels":
                result["labels"] = db.labels(conn, args.observation)
            elif command == "quality":
                as_of = time.time() if args.as_of is None else args.as_of
                result["quality"] = collection.quality_pairs(db.pairs(conn, as_of=as_of), as_of)
            elif command == "parity":
                with Archive(args.archive) as archive:
                    result.update(db.parity(conn, archive, cutoff=args.cutoff, until=args.until))
                result["archive"] = str(args.archive.resolve())
                return result["equal"]
            else:
                data = collection.prepare_pairs(db.pairs(conn))
                if command == "prepare":
                    requested.save(args.output, data)
                    result.update(requested_rows=len(data["rows"]), sha256=data["sha256"])
                else:
                    report = readiness_report(data, args.cutoff, args.until)
                    if args.output:
                        requested.save(args.output, report)
                    result["readiness"] = report
    return True


def run(args):
    result = {"database": str(args.db.absolute()), "target_version": SCHEMA_VERSION, "schema_version": None}
    try:
        ok = execute(args, result)
    except (SchemaTooNew, ValueError, sqlite3.Error, OSError, LookupError, TypeError, AttributeError,
            OverflowError, RecursionError) as exc:
        result.update(status="failed", error=str(exc) if isinstance(exc, (ValueError, SchemaTooNew))
                      and not isinstance(exc, (json.JSONDecodeError, UnicodeError))
                      else type(exc).__name__)
        ok = False
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0 if ok else 2
