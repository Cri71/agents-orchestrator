"""Immutable benchmark suite definitions and cross-release lineage validation."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
from pathlib import Path

from . import benchmark_manifest as manifest, requested_evidence as requested
from .calibration import digest
from .evidence_archive import verify

KIND = "orch_benchmark_suite_v1"
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
DATA = Path(__file__).with_name("data") / "benchmark-suites"
SPLITS = ("training", "holdout")
IDENTITY_FIELDS = ("family", "seed_commit", "goal", "fixture", "evaluator")


def validate(suite):
    verify(suite)
    requested.fields(suite, "kind name version window protocol families sha256", "invalid suite fields")
    requested.require(suite["kind"] == KIND and NAME.fullmatch(suite["name"])
                      and VERSION.fullmatch(suite["version"]) and suite["window"] in SPLITS
                      and suite["protocol"] in manifest.ROUTINE_PROTOCOLS
                      and isinstance(suite["families"], list) and bool(suite["families"]), "invalid suite identity")
    seen = set()
    for task in suite["families"]:
        requested.fields(task, "family name parent category difficulty seed_commit goal fixture evaluator descriptor "
                         "validator oracle", "invalid task definition")
        requested.require(task["family"] not in seen and all(requested.is_hash(task[k]) for k in IDENTITY_FIELDS
                          if k != "seed_commit") and requested.is_hash(task["seed_commit"], requested.COMMIT)
                          and (task["parent"] is None or requested.is_hash(task["parent"]))
                          and requested.is_hash(task["descriptor"]) and 0 < len(task["name"]) <= 120
                          and NAME.fullmatch(task["category"]) and task["difficulty"] in ("easy", "medium", "hard"),
                          "invalid task identity")
        seen.add(task["family"])
        validator = task["validator"]
        requested.fields(validator, "class source baseline_sha256 baseline_failure test test_sha256 bundle_sha256 "
                         "checkout_max_bytes", "invalid validator definition")
        requested.require(all(isinstance(validator[k], str) and re.fullmatch(r"[A-Za-z0-9_.-]+\.py", validator[k])
                              for k in ("source", "test"))
                          and all(requested.is_hash(validator[k]) for k in
                                  ("baseline_sha256", "test_sha256", "bundle_sha256"))
                          and NAME.fullmatch(validator["class"]) and type(validator["baseline_failure"]) is bool
                          and (validator["checkout_max_bytes"] is None
                               or type(validator["checkout_max_bytes"]) is int and validator["checkout_max_bytes"] > 0)
                          and manifest.fixture(validator) == task["fixture"], "validator digest mismatch")
        oracle = task["oracle"]
        requested.fields(oracle, "scheme digest", "invalid oracle definition")
        requested.require(oracle["scheme"] == "routine-evaluator-v1" and oracle["digest"] == task["evaluator"],
                          "oracle digest mismatch")
    requested.require([task["family"] for task in suite["families"]] == sorted(seen), "unordered suite families")
    return suite


class Catalog:
    def __init__(self, suites):
        self.versions = {}
        self.digests = {}
        self.families = {}
        self.goals = {}
        revisions = {}
        for suite in suites:
            validate(suite)
            key = suite["name"], suite["version"]
            requested.require(self.versions.setdefault(key, suite) == suite, "suite version is immutable")
            self.digests[suite["sha256"]] = suite
            window = suite["window"]
            for task in suite["families"]:
                family, goal = task["family"], task["goal"]
                requested.require(self.families.setdefault(family, window) == window
                                  and self.goals.setdefault(goal, window) == window, "cross-split task family or goal")
                revisions[digest(task)] = task
        roots = {}
        children = {}
        for rev, task in revisions.items():
            parent, family = task["parent"], task["family"]
            if parent is None:
                requested.require(roots.setdefault(family, rev) == rev, "multiple roots for a task family")
            else:
                previous = revisions.get(parent)
                requested.require(previous and previous["family"] == family, "unknown or unrelated family parent")
                requested.require(children.setdefault(parent, rev) == rev, "forked task lineage")
            visited = {rev}
            while parent is not None:
                requested.require(parent in revisions and parent not in visited, "invalid family ancestry")
                visited.add(parent)
                parent = revisions[parent]["parent"]

    def check_cell(self, cell, suite_digest, protocol):
        window = cell["window"]
        requested.require(self.families.get(cell["family"], window) == window
                          and self.goals.get(cell["goal"], window) == window, "catalog split mismatch")
        if suite_digest is None:
            return
        suite = self.digests.get(suite_digest)
        requested.require(suite and suite["window"] == window and suite["protocol"] == protocol,
                          "suite digest, split or protocol mismatch")
        task = next((task for task in suite["families"] if task["family"] == cell["family"]), None)
        requested.require(task and all(task[k] == cell.get(k) for k in IDENTITY_FIELDS)
                          and (protocol != manifest.UNATTENDED or task["descriptor"] == digest(cell["planner_descriptor"])),
                          "assignment does not match suite definition")
        return task


def load(directory=None):
    suites = [requested.read(p) for p in sorted(DATA.glob("*.suite.json"))]
    if directory is not None:
        requested.require(directory.is_dir(), "catalog directory must exist")
        suites += [requested.read(p) for p in sorted(directory.glob("*.suite.json"))]
    return Catalog(suites)


def publish(directory, suite):
    validate(suite)
    requested.require(directory == directory.resolve(), "catalog directory must be canonical")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        catalog = load(directory)
        Catalog([*catalog.versions.values(), suite])
        requested.save(directory / f"{suite['name']}-{suite['version']}.suite.json", suite)
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, help="optional directory of additional frozen versions")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    inspect = commands.add_parser("inspect")
    inspect.add_argument("name")
    inspect.add_argument("version")
    validation = commands.add_parser("validate")
    validation.add_argument("suite", type=Path)
    validation.add_argument("--oracle-provenance", type=Path, help="private family-to-resource-digests mapping")
    commands.add_parser("publish").add_argument("suite", type=Path)
    scope = commands.add_parser("init-store", help="create an empty split-bound Store from catalog-backed closeout")
    scope.add_argument("database", type=Path)
    scope.add_argument("--closeout", type=Path, required=True)
    scope.add_argument("--split", choices=SPLITS, required=True)
    args = parser.parse_args(argv)
    try:
        catalog = load(args.catalog)
        if args.command == "list":
            result = [{k: suite[k] for k in ("name", "version", "window", "sha256")}
                      for _, suite in sorted(catalog.versions.items())]
        elif args.command == "inspect":
            result = catalog.versions[args.name, args.version]
        elif args.command == "init-store":
            from . import evidence_scope
            result = evidence_scope.from_closeout(requested.read(args.closeout), args.split, catalog)
            evidence_scope.initialize(args.database, result)
        else:
            suite = requested.read(args.suite)
            Catalog([*catalog.versions.values(), suite])
            if args.command == "validate" and args.oracle_provenance:
                resources = requested.read(args.oracle_provenance)
                requested.require(set(resources) == {task["family"] for task in suite["families"]},
                                  "oracle inventory does not cover this suite")
                for task in suite["families"]:
                    hashes = resources[task["family"]]
                    requested.fields(hashes, "runner.py inputs expected", "invalid private oracle provenance")
                    requested.require(all(requested.is_hash(h) for h in hashes.values())
                                      and manifest.evaluator(hashes) == task["evaluator"], "oracle provenance mismatch")
            if args.command == "publish":
                requested.require(args.catalog is not None, "publishing requires --catalog")
                publish(args.catalog.absolute(), suite)
            result = {"name": suite["name"], "version": suite["version"], "sha256": suite["sha256"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"benchmark catalog: {exc}\n")
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
