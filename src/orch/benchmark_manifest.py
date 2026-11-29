"""Frozen benchmark assignments and a resumable launch ledger. No runner or credentials."""

from __future__ import annotations

from .calibration import digest
from .evidence_archive import sealed, verify
from .evidence_collection import symbol
from .requested_evidence import COMMIT, fields, is_hash, require

KIND = "orch_benchmark_assignments_v1"
ROLES = ("planner", "worker", "reviewer", "solo")


def count(value):
    return type(value) is int and 0 <= value <= 10_000


def rotate(items, offset):
    return items[offset:] + items[:offset]


def freeze(spec):
    fields(spec, "seed implementation registry runtime families max_invocations", "invalid benchmark specification")
    require(type(spec["seed"]) is int and is_hash(spec["implementation"], COMMIT) and is_hash(spec["registry"])
            and is_hash(spec["runtime"]) and isinstance(spec["families"], list)
            and 0 < len(spec["families"]) <= 100 and count(spec["max_invocations"]), "invalid benchmark scope")
    cells, seen, cases = [], set(), set()
    content = {k: spec[k] for k in ("seed", "implementation", "registry", "runtime", "max_invocations")}
    family_counter = {"training": 0, "holdout": 0}
    for family in spec["families"]:
        fields(family, "family window seed_commit goal evaluator arms", "invalid case definition")
        require(is_hash(family["family"]) and family["window"] in family_counter, "invalid case identity")
    families = sorted(spec["families"], key=lambda f: (f["window"] == "holdout", f["family"]))
    for family in families:
        key, window = family["family"], family["window"]
        require(is_hash(key) and key not in seen and window in family_counter
                and is_hash(family["seed_commit"], COMMIT) and is_hash(family["goal"])
                and is_hash(family["evaluator"]), "invalid or repeated case family")
        seen.add(key)
        case = digest([family["seed_commit"], family["goal"], family["evaluator"]])
        require(case not in cases, "repeated seed, goal and evaluator across case families")
        cases.add(case)
        arms = family["arms"]
        require(isinstance(arms, list) and 1 < len(arms) <= 12, "invalid arm count")
        assignments = {}
        for arm in arms:
            fields(arm, "name strategy planner worker reviewer slots tasks worker_attempts planner_attempts", "invalid arm")
            require(symbol(arm["name"]) == arm["name"] and arm["name"] is not None
                    and arm["strategy"] in ("rules", "direct_solo")
                    and symbol(arm["worker"]) == arm["worker"] and arm["worker"] is not None
                    and all(count(arm[k]) and arm[k] > 0 for k in ("slots", "tasks", "worker_attempts"))
                    and arm["slots"] <= min(10, arm["tasks"]) and count(arm["planner_attempts"]), "invalid assignment")
            if arm["strategy"] == "rules":
                require(all(arm[r] is not None and symbol(arm[r]) == arm[r] for r in ("planner", "reviewer"))
                        and arm["planner_attempts"] == 2, "unsupported Rules roles or Planner attempt ceiling")
                expected = {"planner": 1, "worker": arm["tasks"], "reviewer": 1, "solo": 0}
                maximum = {**expected, "planner": arm["planner_attempts"],
                           "worker": arm["tasks"] * arm["worker_attempts"]}
            else:
                require(arm["slots"] == arm["tasks"] == arm["worker_attempts"] == 1
                        and arm["planner_attempts"] == 0 and arm["planner"] is None and arm["reviewer"] is None,
                        "unsupported Direct Solo roles")
                expected = maximum = {"planner": 0, "worker": 0, "reviewer": 0, "solo": 1}
            config = {k: v for k, v in arm.items() if k != "name"}
            identity = digest([content, key, {k: family[k] for k in ("seed_commit", "goal", "evaluator", "window")},
                               config])
            entry = assignments.setdefault(identity, {"id": identity, "config": config, "references": [],
                                                     "expected": expected, "maximum": maximum})
            require(all(arm["name"] not in cell["references"] for cell in assignments.values()),
                    "duplicate arm name")
            entry["references"].append(arm["name"])
        entries = sorted(assignments.values(), key=lambda item: sorted(item["references"]))
        offset = (spec["seed"] + family_counter[window]) % len(entries)
        family_counter[window] += 1
        for entry in rotate(entries, offset):
            cells.append({**entry, "references": sorted(entry["references"]),
                          **{k: family[k] for k in ("family", "window", "seed_commit", "goal", "evaluator")}})
    totals = {name: {role: sum(c[name][role] for c in cells) for role in ROLES} for name in ("expected", "maximum")}
    require(sum(totals["maximum"].values()) <= spec["max_invocations"], "frozen assignments exceed invocation cap")
    return sealed({"kind": KIND, "scope": content, "cells": cells, **totals})


def register(archive, spec):
    plan = freeze(spec)
    archive.publish(f"batch-{plan['sha256']}.json", plan)
    return plan


def _load(archive, batch):
    require(is_hash(batch), "invalid batch ID")
    plan = archive.read(f"batch-{batch}.json")
    require(plan["kind"] == KIND and plan["sha256"] == batch, "incorrect batch identity")
    verify(plan)
    families = {}
    for cell in plan["cells"]:
        template = {k: cell[k] for k in ("family", "window", "seed_commit", "goal", "evaluator")}
        family = families.setdefault(cell["family"], {**template, "arms": []})
        require(all(family[k] == v for k, v in template.items()), "conflicting family metadata")
        family["arms"].extend({**cell["config"], "name": role} for role in cell["references"])
    require(freeze({**plan["scope"], "families": list(families.values())}) == plan,
            "noncanonical benchmark assignment")
    return plan


def _cell(plan, id_):
    cell = next((c for c in plan["cells"] if c["id"] == id_), None)
    require(cell is not None, "unknown assigned cell")
    return cell


def claim(archive, batch, id_):
    """A caller may launch only after the unique first claim. No implicit retries."""
    plan = _load(archive, batch)
    cell = _cell(plan, id_)
    return archive.publish(f"claim-{batch}-{id_}.json", _claim_document(batch, cell))


def _claim_document(batch, cell):
    return sealed({"kind": "orch_benchmark_claim_v1", "batch": batch, "cell": cell["id"], "maximum": cell["maximum"]})


def _result(batch, cell, outcome, launches, artifact):
    require(outcome in ("passed", "failed", "interrupted", "abstained", "cancelled", "invalid")
            and (is_hash(artifact) or artifact is None and outcome != "passed"),
            "invalid cell result")
    if launches is not None:
        fields(launches, " ".join(ROLES), "invalid cell launch counts")
        require(all(count(n) and n <= cell["maximum"][role] for role, n in launches.items()),
                "cell exceeded its invocation ceiling")
    else:
        require(outcome in ("interrupted", "invalid", "cancelled"), "launch count unavailable")
    return sealed({"kind": "orch_benchmark_result_v1", "batch": batch, "cell": cell["id"],
                   "outcome": outcome, "launches": launches, "artifact": artifact})


def finish(archive, batch, id_, outcome, launches, artifact):
    cell = _cell(_load(archive, batch), id_)
    require(archive.read(f"claim-{batch}-{id_}.json") == _claim_document(batch, cell), "invalid launch claim")
    result = _result(batch, cell, outcome, launches, artifact)
    archive.publish(f"result-{batch}-{id_}.json", result)
    return result


def status(archive, batch):
    plan = _load(archive, batch)
    names = set(archive.names())
    cells = []
    for cell in plan["cells"]:
        id_ = cell["id"]
        result, claim_name = f"result-{batch}-{id_}.json", f"claim-{batch}-{id_}.json"
        state = "unstarted"
        if claim_name in names or result in names:
            require(claim_name in names and archive.read(claim_name) == _claim_document(batch, cell),
                    "invalid launch claim")
            state = "claimed_do_not_rerun"
        if result in names:
            doc = archive.read(result)
            require(doc == _result(batch, cell, doc["outcome"], doc["launches"], doc["artifact"]),
                    "invalid cell result binding")
            state = "recorded"
        cells.append({"cell": id_, "status": state})
    return cells
