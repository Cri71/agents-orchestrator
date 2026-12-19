"""Frozen benchmark assignments and a resumable launch ledger. No runner or credentials."""

from __future__ import annotations

from .calibration import digest
from .evidence_archive import sealed, verify
from .evidence_collection import symbol
from .requested_evidence import COMMIT, fields, is_hash, require

KIND = "orch_benchmark_assignments_v1"
ROLES = ("planner", "worker", "reviewer", "solo")
FAMILY_FIELDS = ("family", "window", "seed_commit", "goal", "evaluator")
ROUTINE = "hardened-fixed-rules-v1"
UNATTENDED = "hardened-fixed-rules-unattended-v2"
ROUTINE_PROTOCOLS = (ROUTINE, UNATTENDED)
UNATTENDED_CONTRACT = "43b44d3397a08478ff1b3bd316ea9ae701df1dbf775c7480a76d445d3f851d83"
DETERMINISTIC = "prospective_deterministic"


def decision_identity(value):
    fields(value, "method contract authority batch cell planner", "invalid deterministic decision")
    require(value["method"] == DETERMINISTIC and value["contract"] == UNATTENDED_CONTRACT
            and all(is_hash(value[k]) for k in ("authority", "batch", "cell", "planner")),
            "invalid deterministic decision identity")



def verification_count(config):
    return len({config[role] for role in ("planner", "worker", "reviewer")})


def fixture(request):
    return digest({key: request[key] for key in ("class", "source", "baseline_sha256", "baseline_failure",
                                                 "test", "test_sha256", "bundle_sha256")} |
                  {"checkout_max_bytes": request.get("checkout_max_bytes")})


def evaluator(resources):
    return digest({key: resources[key] for key in ("runner.py", "inputs", "expected")})


def count(value):
    return type(value) is int and 0 <= value <= 10_000


def rotate(items, offset):
    return items[offset:] + items[:offset]


def freeze(spec):
    unattended = spec.get("protocol") == UNATTENDED
    routine = spec.get("protocol") in ROUTINE_PROTOCOLS
    campaign = spec.get("campaign_assignment")
    campaign_fields = (" campaign_assignment" if "campaign_assignment" in spec else "")
    require(not campaign_fields or (unattended and is_hash(campaign)), "invalid campaign assignment binding")
    release_fields = ("record", "observer") if routine and {"record", "observer"} & spec.keys() else ()
    fields(spec, "seed implementation registry runtime families max_invocations" +
           (" protocol max_admission_mills" if routine else "") + "".join(f" {key}" for key in release_fields)
           + (" unattended_contract" if unattended else "") + campaign_fields,
           "invalid benchmark specification")
    require(all(is_hash(spec[key]) for key in release_fields), "invalid benchmark release binding")
    if routine:
        require(count(spec["max_admission_mills"]) and spec["max_admission_mills"] > 0,
                "invalid benchmark admission cap")
    family_fields = (*FAMILY_FIELDS, "fixture") if routine else FAMILY_FIELDS
    if unattended:
        require(spec["unattended_contract"] == UNATTENDED_CONTRACT and len(release_fields) == 2,
                "unapproved unattended contract or missing release binding")
        family_fields += ("planner_descriptor",)
    require(type(spec["seed"]) is int and is_hash(spec["implementation"], COMMIT) and is_hash(spec["registry"])
            and is_hash(spec["runtime"]) and isinstance(spec["families"], list)
            and 0 < len(spec["families"]) <= 100 and count(spec["max_invocations"]), "invalid benchmark scope")
    cells, seen, cases = [], set(), set()
    content = {k: spec[k] for k in ("seed", "implementation", "registry", "runtime", "max_invocations")}
    if routine:
        content.update(protocol=spec["protocol"], max_admission_mills=spec["max_admission_mills"])
        if unattended:
            content["unattended_contract"] = UNATTENDED_CONTRACT
        content.update({key: spec[key] for key in release_fields})
    if campaign_fields:
        require(len(spec["families"]) == 1, "a campaign child must contain one family")
        content["campaign_assignment"] = campaign
    family_counter = {"training": 0, "holdout": 0}
    for family in spec["families"]:
        fields(family, " ".join((*family_fields, "arms")), "invalid case definition")
        require(not routine or is_hash(family["fixture"]), "invalid frozen fixture")
        require(is_hash(family["family"]) and family["window"] in family_counter, "invalid case identity")
    families = sorted(spec["families"], key=lambda f: (f["window"] == "holdout", f["family"]))
    for family in families:
        if unattended:
            descriptor = family["planner_descriptor"]
            fields(descriptor, "id title prompt files depends_on", "invalid frozen Planner descriptor")
            require(descriptor["id"] == "t1" and isinstance(descriptor["title"], str)
                    and 0 < len(descriptor["title"].strip()) <= 120 and len(descriptor["title"]) <= 120
                    and isinstance(descriptor["prompt"], str) and descriptor["prompt"].strip()
                    and digest(descriptor["prompt"]) == family["goal"] and descriptor["depends_on"] == []
                    and isinstance(descriptor["files"], list) and len(descriptor["files"]) == 1
                    and isinstance(descriptor["files"][0], str), "invalid frozen Planner task")
        key, window = family["family"], family["window"]
        require(is_hash(key) and key not in seen and window in family_counter
                and is_hash(family["seed_commit"], COMMIT) and is_hash(family["goal"])
                and is_hash(family["evaluator"]), "invalid or repeated case family")
        seen.add(key)
        case = digest([family["seed_commit"], family["goal"], family["evaluator"]])
        require(case not in cases, "repeated seed, goal and evaluator across case families")
        cases.add(case)
        arms = family["arms"]
        require(isinstance(arms, list) and (len(arms) == 1 if campaign_fields else 1 < len(arms) <= 12), "invalid arm count")
        assignments = {}
        for arm in arms:
            fields(arm, "name strategy planner worker reviewer slots tasks worker_attempts planner_attempts", "invalid arm")
            require(symbol(arm["name"]) == arm["name"] and arm["name"] is not None
                    and arm["strategy"] in ("rules", "direct_solo")
                    and symbol(arm["worker"]) == arm["worker"] and arm["worker"] is not None
                    and all(count(arm[k]) and arm[k] > 0 for k in ("slots", "tasks", "worker_attempts"))
                    and arm["slots"] <= min(10, arm["tasks"]) and count(arm["planner_attempts"]), "invalid assignment")
            if routine:
                require(arm["strategy"] == "rules" and arm["planner"] == arm["reviewer"]
                        and all(arm[key] == 1 for key in ("slots", "tasks", "worker_attempts", "planner_attempts")),
                        "invalid hardened Rules execution envelope")
            if arm["strategy"] == "rules":
                require(all(arm[r] is not None and symbol(arm[r]) == arm[r] for r in ("planner", "reviewer"))
                        and arm["planner_attempts"] == (1 if routine else 2), "unsupported Rules roles or Planner attempt ceiling")
                expected = {"planner": 1, "worker": arm["tasks"], "reviewer": 1, "solo": 0}
                maximum = {**expected, "planner": arm["planner_attempts"],
                           "worker": arm["tasks"] * arm["worker_attempts"]}
            else:
                require(arm["slots"] == arm["tasks"] == arm["worker_attempts"] == 1
                        and arm["planner_attempts"] == 0 and arm["planner"] is None and arm["reviewer"] is None,
                        "unsupported Direct Solo roles")
                expected = maximum = {"planner": 0, "worker": 0, "reviewer": 0, "solo": 1}
            config = {k: v for k, v in arm.items() if k != "name"}
            identity = digest([content, key, {k: family[k] for k in family_fields if k != "family"}, config])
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
                          **{k: family[k] for k in family_fields}})
    totals = {name: {role: sum(c[name][role] for c in cells) for role in ROLES} for name in ("expected", "maximum")}
    verifications = sum(verification_count(c["config"]) for c in cells) if routine else 0
    require(sum(totals["maximum"].values()) + verifications <= spec["max_invocations"],
            "frozen assignments exceed invocation cap")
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
        protocol = plan["scope"].get("protocol")
        keys = (*FAMILY_FIELDS, "fixture") if protocol in ROUTINE_PROTOCOLS else FAMILY_FIELDS
        if protocol == UNATTENDED:
            keys += ("planner_descriptor",)
        template = {k: cell[k] for k in keys}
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


def routine_assignment(archive, batch, id_):
    plan = _load(archive, batch)
    require(plan["scope"].get("protocol") in ROUTINE_PROTOCOLS, "not a hardened routine batch")
    return plan, _cell(plan, id_)


def claim(archive, batch, id_):
    """A caller may launch only after the unique first claim. No implicit retries."""
    plan = _load(archive, batch)
    cell = _cell(plan, id_)
    return archive.publish(f"claim-{batch}-{id_}.json", _claim_document(batch, cell))


def _claim_document(batch, cell):
    return sealed({"kind": "orch_benchmark_claim_v1", "batch": batch, "cell": cell["id"], "maximum": cell["maximum"]})


def _result(batch, cell, outcome, launches, artifact, measurement=None):
    require(outcome in ("passed", "failed", "interrupted", "abstained", "cancelled", "invalid")
            and (is_hash(artifact) or artifact is None and outcome != "passed"),
            "invalid cell result")
    if launches is not None:
        fields(launches, " ".join(ROLES), "invalid cell launch counts")
        require(all(count(n) and n <= cell["maximum"][role] for role, n in launches.items()),
                "cell exceeded its invocation ceiling")
    else:
        require(outcome in ("interrupted", "invalid", "cancelled"), "launch count unavailable")
    result = {"kind": "orch_benchmark_result_v1", "batch": batch, "cell": cell["id"],
              "outcome": outcome, "launches": launches, "artifact": artifact}
    if "fixture" in cell:
        fields(measurement, "stage failure functional usage verifications evidence", "invalid routine measurement")
        unattended = "planner_descriptor" in cell
        fields(measurement["evidence"], "packet stop receipts" + (" approval" if unattended else ""),
               "invalid routine evidence references")
        refs = measurement["evidence"]
        require(all(value is None or is_hash(value) for value in (refs["packet"], refs["stop"]))
                and isinstance(refs["receipts"], dict)
                and all(is_hash(value) for value in refs["receipts"].values()), "invalid routine evidence references")
        require(measurement["stage"] in ("verification", "dispatch", "reconciliation", "completed")
                and measurement["failure"] in (None, "interrupted", "admission", "infrastructure",
                                                "evidence_integrity", "orchestration", "unknown")
                and measurement["functional"] in (None, "pass", "fail")
                and (measurement["usage"] is None or isinstance(measurement["usage"], dict))
                and isinstance(measurement["verifications"], dict)
                and measurement["verifications"].keys() <= {cell["config"][r] for r in ("planner", "worker", "reviewer")},
                "invalid routine measurement")
        if unattended:
            approval = refs["approval"]
            if measurement["stage"] == "completed":
                fields(approval, "method contract authority batch cell planner final label", "missing unattended approval")
                decision_identity({k: v for k, v in approval.items() if k not in ("final", "label")})
                require(approval["batch"] == batch and approval["cell"] == cell["id"]
                        and all(is_hash(approval[k]) for k in ("final", "label")), "unbound unattended acceptance")
            else:
                require(approval is None, "unexpected unattended acceptance")
        if measurement["stage"] == "completed":
            require(refs["packet"] is not None and refs["stop"] is None and measurement["failure"] is None
                    and launches == cell["expected"]
                    and refs["receipts"].keys() == {cell["config"][r] for r in ("planner", "worker", "reviewer")}
                    and is_hash(artifact) and (outcome, measurement["functional"]) in (("passed", "pass"), ("failed", "fail")),
                    "incomplete final benchmark binding")
        else:
            require(refs["stop"] is not None and outcome in ("invalid", "interrupted")
                    and measurement["failure"] is not None, "missing routine stop evidence")
        result["measurement"] = measurement
    else:
        require(measurement is None, "unexpected routine measurement")
    return sealed(result)


def finish(archive, batch, id_, outcome, launches, artifact, *, measurement=None):
    cell = _cell(_load(archive, batch), id_)
    require(archive.read(f"claim-{batch}-{id_}.json") == _claim_document(batch, cell), "invalid launch claim")
    result = _result(batch, cell, outcome, launches, artifact, measurement)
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
            require(doc == _result(batch, cell, doc["outcome"], doc["launches"], doc["artifact"], doc.get("measurement")),
                    "invalid cell result binding")
            state = "recorded"
        cells.append({"cell": id_, "status": state})
    return cells


def main(argv=None):
    """Register an offline batch or read its existing evidence without dispatching."""
    import argparse
    import json
    from pathlib import Path

    from .benchmark_report import report
    from .evidence_archive import Archive
    from .registry import _constant, _object

    parser = argparse.ArgumentParser(description=main.__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("register", "report"):
        command = commands.add_parser(action)
        command.add_argument("archive", type=Path)
        command.add_argument("input")
    args = parser.parse_args(argv)
    if args.action == "register":
        with Path(args.input).open("rb") as stream:
            spec = json.load(stream, object_pairs_hook=_object, parse_constant=_constant)
        with Archive(args.archive, initialize="observational") as archive:
            result = register(archive, spec)
    else:
        with Archive(args.archive) as archive:
            result = report(archive, args.input)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
