"""Versioned, sanitized execution observations and the requested-profile bridge."""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from fractions import Fraction
from itertools import chain
from uuid import uuid4

from . import requested_evidence as requested
from .calibration import digest
from .evidence_archive import sealed, verify
from .execution_facts import KEY, TOKEN_KEYS, count, identifier, mapping, money
from .planner import DIFFICULTIES, SIZES, TASK_TYPES
from .store import EXECUTION_SCHEMA_VERSIONS

# The v1 portable execution projection still uses the v4 execution fields.
RECORD_SCHEMA = 4
KIND = "orch_execution_observation_v1"
LABEL = "orch_execution_acceptance_v1"
UNATTENDED_LABEL = "orch_execution_acceptance_v2"
LABEL_KINDS = (LABEL, UNATTENDED_LABEL)
FORMAL = requested.VERDICTS
MANUAL = {"manual_pass", "manual_failure"}
TERMINAL = {"done", "partial", "failed", "cancelled"}
PRIVATE = re.compile(r"^(?:sk[-_]|gh[pousr]_|github_pat_|eyJ|bearer|sess[-_]|(?:acct|account|user|org|proj)[-_]|AKIA[A-Z0-9]{16}$)", re.IGNORECASE)


def symbol(value):
    return value if identifier(value) and not PRIVATE.match(value) else None


def numeric(value):
    return value if requested.number(value) else None


def flag(value):
    return value if type(value) is bool else None


def hash_value(value):
    return value if requested.is_hash(value) else None


def amount(value):
    value = money(value)
    return str(value) if value is not None and value <= 10**12 else None



def propensity(value):
    if not isinstance(value, str) or len(value) > 350:
        return None
    try:
        mass = Fraction(value)
    except (ValueError, ZeroDivisionError):
        return None
    return value if 0 < mass <= 1 and str(mass) == value else None

def allow(value, choices):
    return value if value in choices else None


def context_category(value):
    return value if value in requested.CONTEXT_CODES else None


def optional(fn):
    return lambda v: v if v is None else project(v, fn)


def project(value, spec):
    """The same allowlist defines capture and strict validation."""
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return None
        return {k: project(value.get(k), rule) for k, rule in spec.items()}
    if isinstance(spec, list):
        return [project(v, spec[0]) for v in value] if isinstance(value, list) else None
    return spec(value)


def symbols(*names):
    return dict.fromkeys(names, symbol)


def counts(*names):
    return dict.fromkeys(names, count)


PROFILE = symbols("backend", "model", "effort")
FEATURE = {"category": lambda v: allow(v, (*TASK_TYPES, "other")),
           "size": lambda v: allow(v, SIZES), "difficulty": lambda v: allow(v, DIFFICULTIES),
           **counts("files", "depth"), "provenance": symbol}
ATTEMPT = {
    **counts("id", "task", "routing", "attempt_no", "wall_ms", "queue_ms"),
    **symbols("role", "status", "process_status", "reason", "merge_status", "identity_level", "auth", "cli_version",
              "timing", "usage_status", "reported_cost_source"),
    "started_at": numeric, "finished_at": numeric, "started": flag, "accepted": flag, "reviewer_score": numeric,
    "requested": PROFILE, "confirmed": optional(PROFILE), "stream_reported": optional(PROFILE),
    "provider_confirmed": lambda _: None,
    "tokens": counts(*TOKEN_KEYS), "recorded_tokens": counts("input_tokens", "output_tokens", "cache_read_tokens",
                                                            "cache_write_tokens"),
    "cache_in_input": flag, "partial_token_subtotals": counts(*TOKEN_KEYS),
    "api_equivalent_usd": amount, "reported_cost_usd": amount, "context_changes": [context_category],
}
ADVICE = {
    **symbols("reason", "complexity", "availability", "topology", "strategy"),
    **counts("version", "workers", "depth", "frontier", "unknown_ownership"),
    "policy": hash_value, "digest": hash_value, "overlap": flag, "conflicts": [symbol],
}
ROUTING = {
    **counts("id", "task", "version"), **symbols("role", "reason"), "policy": hash_value, "registry": hash_value,
    "selected": optional(PROFILE), "baseline": optional(PROFILE), "abstained": flag,
    "context_changes": [context_category],
    "candidates": [{"profile": PROFILE, **symbols("eligibility", "admission"), "reasons": [symbol]}],
    "reservation": {"worker_usd": amount, "reviewer_usd": amount, "state": symbol},
    "cold_start": optional(ADVICE),
    "exploration_live": optional({"version": count, "policy_sha256": hash_value,
                                  "assignment_sha256": hash_value, "explored": flag,
                                  "authorization": symbol, "propensity_status": symbol,
                                  "actual_action_propensity": propensity}),
}
RECORD = {
    "run_id": count, "schema": count, "started_at": numeric, "finished_at": numeric,
    **symbols("status", "router", "scheduler", "configured_topology", "topology", "workspace",
              "permission", "auth", "timing"),
    "registry": hash_value, "implementation": lambda v: v if requested.is_hash(v, requested.COMMIT) else None,
    "protocol": hash_value, "runtime": hash_value, "worker_limit": count, "wall_ms": count,
    "attempt_overlap": count, "actual_process_concurrency": lambda _: None, "provider_requests": lambda _: None,
    "review": flag, "required_checks": flag, "check_count": count, "budget_stopped": flag,
    "pre_plan": optional(ADVICE), "post_plan": optional(ADVICE),
    "tasks": [{"id": count, "dependencies": [count], "features": FEATURE, "status": symbol, "retries": count}],
    "attempts": [ATTEMPT], "routing": [ROUTING],
    "execution_started_at": numeric, "execution_finished_at": numeric,
    "checks": [{**counts("attempt", "wall_ms"), "kind": symbol, "passed": flag}],
}


def marker(archive):
    return {"source": archive.manifest["source"], "mode": archive.manifest["mode"], "uid": digest(uuid4().hex),
            **({"benchmark": archive.manifest["benchmark"]} if "benchmark" in archive.manifest else {})}


def _record_projection(record):
    clean = project(record, RECORD)
    # Earlier v1 records omitted mismatch categories on routing decisions.
    if clean and isinstance(record.get("routing"), list):
        for old, new in zip(record["routing"], clean["routing"]):
            if isinstance(old, dict) and "context_changes" not in old:
                new.pop("context_changes")
            if isinstance(old, dict) and "exploration_live" not in old:
                new.pop("exploration_live")
    return clean


def _source_run(record, uid):
    return f"{record['run_id']}/{uid}"


def _portable_original(doc, row):
    if row and doc["record"]:
        return {**row, "original_id": _source_run(doc["record"], doc["uid"])}
    return row


def _same_observation(a, b):
    def content(doc):
        row = _portable_original(doc, doc["requested"])
        record = doc["record"]
        if record:
            record = {**record, "routing": [{"context_changes": [], **r} for r in record["routing"]]}
        return {**{k: v for k, v in doc.items() if k not in ("available_at", "sha256")},
                "record": record, "requested": {k: v for k, v in row.items() if k != "available_at"} if row else None}
    return content(a) == content(b)


class UnsupportedArchiveEvidence(ValueError):
    """The object's sealed kind is outside the Phase 7E evidence contract."""


def validate(doc):
    verify(doc)
    if doc.get("kind") != KIND:
        raise UnsupportedArchiveEvidence("unsupported observation kind")
    requested.fields(doc, "kind source uid id provenance available_at checkpoint record requested sha256"
                     + (" benchmark" if "benchmark" in doc else ""),
                     "invalid observation fields")
    requested.require(doc["provenance"] in ("observational", "controlled", "synthetic")
                      and all(requested.is_hash(doc[k]) for k in ("source", "id"))
                      and (symbol(doc["uid"]) is not None if doc["provenance"] == "controlled"
                           else requested.is_hash(doc["uid"]))
                      and doc["id"] == digest([doc["provenance"], doc["source"], doc["uid"]])
                      and requested.number(doc["available_at"]) and type(doc["checkpoint"]) is bool,
                      "invalid observation identity")
    if "benchmark" in doc:
        from .evidence_scope import benchmark_binding
        benchmark_binding(doc["benchmark"])
        requested.require(doc["provenance"] != "controlled" and doc["requested"] is None,
                          "benchmark evidence requires the native benchmark projection")
    if doc["record"] is not None:
        record = doc["record"]
        requested.require(doc["provenance"] != "controlled" and _record_projection(record) == record
                          and record["schema"] == RECORD_SCHEMA and record["run_id"] is not None
                          and record["started_at"] is not None and record["started_at"] <= doc["available_at"]
                          and (record["finished_at"] is None) == doc["checkpoint"]
                          and (doc["checkpoint"] or record["status"] in TERMINAL
                               and record["started_at"] <= record["finished_at"] <= doc["available_at"])
                          and all(isinstance(record[k], list) for k in ("tasks", "attempts", "routing", "checks")),
                          "invalid sanitized execution record")
        task_ids = {t["id"] for t in record["tasks"]}
        attempt_ids = {a["id"] for a in record["attempts"]}
        routing_ids = {r["id"] for r in record["routing"]}
        requested.require(None not in task_ids | attempt_ids | routing_ids
                          and all(len(keys) == len(record[name]) for name, keys in (
                              ("tasks", task_ids), ("attempts", attempt_ids), ("routing", routing_ids)))
                          and all(set(t["dependencies"]) <= task_ids | {None} for t in record["tasks"])
                          and all(a["task"] in task_ids | {None} and a["routing"] in routing_ids | {None}
                                  for a in record["attempts"])
                          and all((a["confirmed"] is None) == (a["identity_level"] != "request_verified")
                                  and (a["confirmed"] is None or a["confirmed"] == a["requested"]
                                       and a["started"] is True and a["process_status"] == "ok"
                                       and a["cli_version"] and a["requested"]["backend"] == "codex"
                                       and a["auth"] in ("subscription", "api-key") and a["auth"] == record["auth"]
                                       and not a["context_changes"] and not requested.context_failure(a["reason"]))
                                  for a in record["attempts"]), "contradictory execution record")
        routed_attempts = {}
        for attempt in record["attempts"]:
            if attempt["routing"] is not None:
                routed_attempts.setdefault(attempt["routing"], []).append(attempt)
        for route in record["routing"]:
            live = route.get("exploration_live")
            if live is not None:
                linked = routed_attempts.get(route["id"], [])
                exact = live["propensity_status"] == "exact_authorised_assignment"
                requested.require(route["role"] == "worker" and route["task"] in task_ids and live["version"] == 1
                                  and live["policy_sha256"] and live["assignment_sha256"]
                                  and type(live["explored"]) is bool and len(linked) <= 1
                                  and all(a["role"] == "worker" and a["task"] == route["task"]
                                          and a["requested"]["backend"] == "codex" for a in linked)
                                  and exact == (live["actual_action_propensity"] is not None)
                                  and (not exact or (linked and linked[0]["started"] is True
                                      and live["authorization"] == "identity_mapping")),
                                  "contradictory live assignment projection")
    if doc["requested"] is not None:
        row = requested.validate_row(doc["requested"])
        requested.require(not doc["checkpoint"] and row["label"] is None and row["source"] == doc["source"]
                          and row["unit"] == doc["uid"] and row["provenance"] == doc["provenance"]
                          and row["available_at"] == doc["available_at"], "invalid requested-profile binding")
        scope = row["scope"]
        portable_symbols = chain(row["original_id"].split("/"), (row["strategy"],),
                                 row["task"].values(), (scope[k] for k in ("workspace", "permission", "topology")),
                                 (a[k] for a in row["attempts"] for k in ("id", "cli_version", "reason", "status",
                                                                          "process_status", "invocation_status")),
                                 (v for a in row["attempts"] for p in (a["requested"], a["confirmed"]) if p
                                  for v in p.values()))
        requested.require(all(v is None or symbol(v) == v for v in portable_symbols), "sensitive requested metadata")
        if doc["record"] is not None:
            requested.require(row["original_id"] in (_source_run(record, doc["uid"]), str(record["run_id"]))
                              and row["started_at"] == record["started_at"]
                              and row["finished_at"] == record["finished_at"], "incorrect run binding")
    requested.require(doc["record"] is not None or (
        doc["provenance"] == "controlled" and doc["requested"] is not None), "missing observation record")
    return doc


def _advice(payload, checksum=None):
    if not isinstance(payload, dict):
        return None
    assessment = mapping(payload.get("assessment"))
    rec = mapping(payload.get("recommendation"))
    structure = mapping(payload.get("structure"))
    return {
        "reason": payload.get("reason") or payload.get("preference_reason"),
        "complexity": assessment.get("complexity"),
        "availability": mapping(payload.get("history")).get("status"),
        "topology": rec.get("topology"), "strategy": rec.get("strategy"),
        "version": payload.get("version"), "workers": rec.get("worker_concurrency"),
        "depth": structure.get("depth"), "frontier": structure.get("frontier_width"),
        "unknown_ownership": structure.get("unknown_ownership"), "overlap": structure.get("overlapping_owners"),
        "policy": payload.get("policy_sha256"), "digest": checksum,
        "conflicts": mapping(payload.get("features")).get("conflicts", []),
    }


def _routing(row, assignment_outcome=None):
    data = mapping(json.loads(row["decision_json"]))
    reservation = mapping(data.get("reservation"))
    live = data.get("exploration_live")
    return {"id": row["id"], "task": row["task_id"], "role": row["role"],
            "version": data.get("router_version"), "policy": data.get("policy_hash"),
            "registry": data.get("registry_hash"), "reason": data.get("reason"),
            "selected": mapping(data.get("selection")).get("profile"),
            "baseline": data.get("recommendation"), "abstained": data.get("abstained"),
            "context_changes": data.get("context_changes", []),
            "candidates": [{
                "profile": c.get("profile"), "eligibility": c.get("eligibility"),
                "admission": mapping(c.get("budget_admission")).get("status"),
                "reasons": c.get("reasons"),
            } for c in data.get("candidates", [])],
            "reservation": {"worker_usd": reservation.get("estimated_usd"),
                            "reviewer_usd": reservation.get("review_estimate_usd"), "state": reservation.get("state")},
            "cold_start": _advice(data.get("cold_start"), data.get("cold_start_sha256")),
            **({"exploration_live": {"version": 1, "policy_sha256": live["policy_sha256"],
                                     "assignment_sha256": data["exploration_live_sha256"],
                                     "explored": live["exploration_assignment"],
                                     "authorization": mapping(data.get("exploration_authorization")).get("status"),
                                     "propensity_status": mapping(assignment_outcome).get("propensity_status"),
                                     "actual_action_propensity": mapping(assignment_outcome).get(
                                         "actual_action_propensity")}} if live else {})}


def _attempt(row, accepted, auth):
    facts = mapping(mapping(json.loads(row["result_json"] or "{}")).get(KEY))
    process, request, usage, identity = (mapping(facts.get(k)) for k in
                                         ("process", "codex_request", "usage", "identity"))
    asked = {"backend": row["backend"], "model": row["model"], "effort": row["effort"]}
    local = mapping(request.get("locally_confirmed"))
    cli_version = mapping(facts.get("context")).get("cli_version_probe")
    verified_request = (asked["backend"] == "codex" and auth in ("subscription", "api-key")
                        and request.get("authentication") == auth and symbol(cli_version) is not None
                        and request.get("evidence_level") == "request_verified" and request.get("status") == "ok"
                        and not requested.context_failure(row["retry_reason"])
                        and process.get("started") is True and process.get("status") == "ok"
                        and request.get("requested") == local == {"model": asked["model"], "effort": asked["effort"]}
                        and all(symbol(v) for v in local.values()) and not request.get("context_changes"))
    identity_level = "request_verified" if verified_request else "unverified"
    observed = {k: identity.get(k) if not identity.get(f"{k}_conflict") else None for k in ("model", "effort")}
    return {**dict(row), "task": row["task_id"], "routing": row["routing_decision_id"],
            "reason": row["retry_reason"], "queue_ms": row["queue_wait_ms"], "requested": asked,
            "identity_level": identity_level, "confirmed": {**local, "backend": row["backend"]} if verified_request else None,
            "stream_reported": {**observed, "backend": row["backend"]} if observed["model"] else None,
            "auth": request.get("authentication"), "cli_version": cli_version,
            "started": process.get("started"), "process_status": process.get("status"),
            "timing": ("censored" if row["finished_at"] is None or (process.get("status") or row["status"])
                       in requested.INTERRUPTED_PROCESS_STATES else "measured" if row["wall_ms"] is not None else "unknown"),
            "usage_status": usage.get("status"), "tokens": usage, "cache_in_input": usage.get("cache_in_input"),
            "partial_token_subtotals": mapping(usage.get("known_partial_subtotals")),
            "recorded_tokens": dict(row), "reported_cost_usd": row["cost_usd"],
            "reported_cost_source": row["cost_source"], "context_changes": request.get("context_changes", []),
            "api_equivalent_usd": request.get("api_equivalent_usd") if verified_request and usage.get("status") == "complete"
            else None, "accepted": row["id"] in accepted if row["role"] == "worker" else None}


def overlap(attempts):
    workers = [a for a in attempts if a["role"] == "worker" and a["started"] is not False]
    if not workers or any(a["started"] is not True or a["timing"] != "measured" or a["started_at"] is None
                          or a["finished_at"] is None or a["finished_at"] < a["started_at"] for a in workers):
        return None
    events = [(a[k], delta) for a in workers if a["finished_at"] > a["started_at"]
              for k, delta in (("started_at", 1), ("finished_at", -1))]
    active = peak = 0
    for _, delta in sorted(events):
        active += delta
        peak = max(active, peak)
    return peak


def project_run(store, run_id, source_id, mode, now, *, checkpoints=False):
    """Project a registered run inside the caller's consistent read snapshot."""
    requested.require(store.schema_version() in EXECUTION_SCHEMA_VERSIONS, "unsupported Store schema")
    run = store.run(run_id)
    requested.require(run is not None, "unknown run")
    cfg = mapping(json.loads(run["config_json"] or "{}"))
    source = cfg.get("_evidence_collection")
    requested.require(isinstance(source, dict) and source.get("source") == source_id
                      and source.get("mode") == mode and requested.is_hash(source.get("uid")),
                      "run not registered for this archive")
    requested.require(run["bench_id"] is None, "controlled runs require their benchmark adapter")
    checkpoint = run["finished_at"] is None
    if checkpoint and not checkpoints:
        return None
    uid, mode, source_id = source["uid"], source["mode"], source["source"]
    id_ = digest([mode, source_id, uid])
    available = max(now, run["created_at"], run["finished_at"] or 0)
    tasks = store.tasks(run_id)
    ids = {t["key"]: t["id"] for t in tasks}
    accepted = {t["accepted_attempt_id"] for t in tasks}
    registry = store.conn.execute("SELECT content_hash FROM model_registry_snapshots WHERE id=?",
                                  (run["registry_snapshot_id"],)).fetchone()
    stored_attempts = store.attempts(run_id)
    attempts = [project(_attempt(a, accepted, cfg.get("codex_auth")), ATTEMPT) for a in stored_attempts]
    routing = []
    for row in store.conn.execute(
            """SELECT id,task_id,role,decision_json,
                      json_type(decision_json,'$.exploration_live') AS live
               FROM routing_decisions WHERE run_id=? ORDER BY sequence_no""",
            (run_id,)):
        outcome = None
        if row["live"] is not None:
            from .exploration_live import attribution, checked_assignment

            decision = store.routing_decision(row["id"])
            assignment = checked_assignment(decision)
            requested.require(assignment is not None and assignment["protocol"] == cfg.get("exploration_live_policy"),
                              "live assignment does not match execution protocol")
            outcome = attribution(decision, assignment)
        routing.append(_routing(row, outcome))
    topology = mapping(cfg.get("topology_advice"))
    def stage(name):
        entry = mapping(topology.get(name))
        return _advice(entry.get("advice"), entry.get("sha256"))

    # Keep no paths or commands. A hash of the compatibility inputs binds scope without exposing them.
    scope = [run["prompts_hash"], cfg.get("profiles"), cfg.get("planner"), cfg.get("reviewer"),
             cfg.get("checks"), cfg.get("resolved"), cfg.get("workspace"), cfg.get("topology")]
    if "exploration_live_policy" in cfg:
        scope.append({"exploration_live_policy": cfg["exploration_live_policy"]})
    protocol = digest(scope)
    record = _record_projection({
        **dict(run), "run_id": run_id, "schema": RECORD_SCHEMA, "started_at": run["created_at"],
        "implementation": run["orch_commit"],
        "registry": registry[0] if registry else None, "router": cfg.get("router", "off"),
        "scheduler": cfg.get("scheduler"), "configured_topology": cfg.get("topology"),
        "permission": run["permission_profile"], "auth": cfg.get("codex_auth"),
        "protocol": protocol, "runtime": digest([run["cli_versions"], cfg.get("codex_auth"),
                                                 run["workspace"], run["permission_profile"]]),
        "worker_limit": cfg.get("agents"), "review": cfg.get("review"),
        "required_checks": mapping(cfg.get("resolved")).get("require_checks"), "check_count": len(cfg.get("checks") or ()),
        "budget_stopped": bool(run["budget_stop"]), "attempt_overlap": overlap(attempts),
        "wall_ms": round((run["finished_at"] - run["created_at"]) * 1000) if not checkpoint else None,
        "timing": "censored" if checkpoint or run["status"] == "cancelled" else "measured",
        "pre_plan": stage("pre_plan"), "post_plan": stage("post_plan"),
        "tasks": [{"id": t["id"], "dependencies": [ids.get(d) for d in json.loads(t["depends_on"] or "[]")],
                   "status": t["status"], "retries": max(0, t["attempts"] - 1),
                   "features": {**dict(t), "category": t["type"], "provenance": t["tags_source"],
                                "files": len(paths) if (paths := json.loads(t["files"] or "[]")) else None}}
                  for t in tasks],
        "attempts": attempts,
        "routing": routing,
        "checks": [{"attempt": c["attempt_id"], "wall_ms": c["wall_ms"], "kind": c["kind"],
                    "passed": bool(c["passed"]) if c["passed"] is not None else None} for c in store.checks(run_id)],
    })
    converted = None
    if (not checkpoint and "benchmark" not in source and mode == "observational" and record["implementation"]
            and record["router"] == "rules" and record["auth"] and record["registry"]
            and all(a["requested"]["backend"] == "codex" for a in record["attempts"])):
        try:
            row, = requested.capture(store, run_id, source_id, record["implementation"], record["runtime"],
                                     available, _legacy_projection=True)["rows"]
            normalized = {**row, "unit": uid, "original_id": _source_run(record, uid)}
            converted = {**normalized, "id": requested.identity(normalized)}
            # A portable row with unsupported or sensitive attribution stays out of calibration.
            validate(_document(mode, source_id, uid, id_, available, checkpoint, record, converted))
        except (ValueError, KeyError, TypeError, OverflowError):
            converted = None
    return validate(_document(mode, source_id, uid, id_, available, checkpoint, record, converted,
                              benchmark=source.get("benchmark")))


def capture(store, run_id, archive, *, now=None, checkpoints=False):
    store.conn.execute("BEGIN")
    try:
        doc = project_run(store, run_id, archive.manifest["source"], archive.manifest["mode"],
                          time.time() if now is None else now, checkpoints=checkpoints)
    finally:
        store.conn.rollback()
    if doc is None:
        return "pending", None
    requested.require(doc.get("benchmark") == archive.manifest.get("benchmark"), "archive benchmark binding mismatch")
    checkpoint, id_, record = (doc[k] for k in ("checkpoint", "id", "record"))
    if checkpoint:
        name = f"checkpoint-{id_}-{digest(record)}.json"
    else:
        name = f"run-{id_}.json"
    written = archive.publish(name, doc, equivalent=_same_observation)
    status = ("checkpoint" if written else "checkpoint_duplicate") if checkpoint else ("published" if written else "duplicate")
    return status, id_


def _document(mode, source, uid, id_, available, checkpoint, record, requested_row, *, benchmark=None):
    return sealed({"kind": KIND, "source": source, "uid": uid, "id": id_, "provenance": mode,
                   "available_at": available, "checkpoint": checkpoint, "record": record,
                   "requested": requested_row, **({"benchmark": benchmark} if benchmark is not None else {})})


def controlled_document(row):
    requested.require(row["provenance"] == "controlled", "controlled import requires controlled observations")
    return validate(_document("controlled", row["source"], row["unit"], row["id"], row["available_at"],
                              False, None, {**row, "label": None}))


def controlled(archive, artifact):
    requested.require(archive.manifest["mode"] == "observational", "synthetic archive cannot import controlled rows")
    with archive.import_lock():
        docs = [controlled_document(row) for row in artifact["rows"]]
        requested.artifact([_row_with_label(d, accepted_label(archive, d))
                            for d in observations(archive) if d["provenance"] == "controlled"]
                           + artifact["rows"])
        for doc, row in zip(docs, artifact["rows"]):
            archive.publish(f"controlled-{doc['id']}.json", doc, equivalent=_same_observation)
            if row["label"] is not None:
                label = row["label"]
                attach(archive, row["id"], label["verdict"], label["artifact"], label["protocol"],
                       label["evidence"], label["observed_at"], label["available_at"], imported=label)


class ObservationUnavailable(ValueError):
    """The archive has no finalized document for the supplied identity."""


def observation(archive, id_):
    requested.require(requested.is_hash(id_), "invalid observation ID")
    found = None
    for prefix in ("run", "controlled"):
        try:
            doc = validate(archive.read(f"{prefix}-{id_}.json"))
        except FileNotFoundError:
            continue
        requested.require(doc["id"] == id_ and not doc["checkpoint"]
                          and ((doc["provenance"] == "controlled") == (prefix == "controlled"))
                          and (doc["provenance"] == "controlled" or doc["source"] == archive.manifest["source"])
                          and doc.get("benchmark") == archive.manifest.get("benchmark")
                          and (doc["provenance"] == "synthetic") == (archive.manifest["mode"] == "synthetic"),
                          "incorrect archive observation binding")
        requested.require(found is None, "conflicting archive observation objects")
        found = doc
    if found is None:
        raise ObservationUnavailable("observation unavailable")
    return found


def _row_with_label(doc, label):
    if not doc["requested"]:
        return None
    row = _portable_original(doc, doc["requested"])
    if label and label["result"]["verdict"] in FORMAL:
        verdict = label["result"]
        row = {**row, "artifact": verdict["artifact"], "evaluator": verdict["protocol"],
               "label": {**verdict, "observation": row["id"]}}
    return requested.validate_row(row)


def attach(archive, id_, verdict, artifact, evaluator, proof, observed_at, available_at, *,
           imported=None, integrity_confirmed=False):
    doc = observation(archive, id_)
    label = prepare_label(doc, verdict, artifact, evaluator, proof, observed_at, available_at,
                          imported=imported, integrity_confirmed=integrity_confirmed)
    archive.publish(f"label-{id_}.json", label, equivalent=lambda a, b: (
        {**a, "sha256": None, "result": {**a["result"], "available_at": 0}}
        == {**b, "sha256": None, "result": {**b["result"], "available_at": 0}}))
    return archive.read(f"label-{id_}.json")


def prepare_label(doc, verdict, artifact, evaluator, proof, observed_at, available_at, *,
                  imported=None, integrity_confirmed=False, approval=None):
    requested.require(verdict in FORMAL | MANUAL and all(requested.is_hash(v) for v in (artifact, evaluator, proof)),
                      "invalid acceptance attribution")
    row = doc["requested"]
    record = doc["record"] or row
    requested.require(all(requested.number(v) for v in (record["finished_at"], observed_at, available_at))
                      and record["finished_at"] <= observed_at <= available_at, "invalid acceptance chronology")
    requested.require(not row or row["artifact"] is None or (
        row["artifact"] == artifact and row["evaluator"] == evaluator), "acceptance scope mismatch")
    requested.require(not integrity_confirmed or verdict == "functional_pass", "unexpected integrity attestation")
    result = {"verdict": verdict, "artifact": artifact, "protocol": evaluator, "evidence": proof,
              "observed_at": observed_at, "available_at": available_at,
              "functional_tests": verdict in ("functional_pass", "functional_failure"),
              "integrity": False if verdict == "integrity_failure" else True if integrity_confirmed else None}
    if imported is not None:
        result = {k: v for k, v in imported.items() if k != "observation"}
    return label_document(doc, result, approval=approval)


def label_document(doc, result, *, approval=None):
    label = {"kind": LABEL, "observation": doc["id"], "original": doc["sha256"], "result": result,
             "provenance": "manual_operator" if result["verdict"] in MANUAL else "independent_attestation"}
    if approval is not None:
        label.update(kind=UNATTENDED_LABEL, approval=approval)
    return validate_label(doc, sealed(label))


def validate_label(doc, label):
    verify(label)
    kind = label.get("kind")
    if kind not in LABEL_KINDS:
        raise UnsupportedArchiveEvidence("unsupported acceptance kind")
    unattended = kind == UNATTENDED_LABEL
    requested.fields(label, "kind observation original result provenance sha256" + (" approval" if unattended else ""),
                     "invalid acceptance record")
    r = label["result"]
    if unattended:
        from .benchmark_manifest import decision_identity

        approval = label["approval"]
        requested.fields(approval, "method contract authority batch cell planner final", "invalid acceptance approval")
        decision_identity({k: v for k, v in approval.items() if k != "final"})
        requested.require(requested.is_hash(approval["final"]) and r["verdict"] in ("functional_pass", "functional_failure")
                          and doc["provenance"] in ("synthetic", "observational"), "invalid unattended acceptance")
    requested.fields(r, "verdict artifact protocol evidence observed_at available_at functional_tests integrity",
                     "invalid acceptance facts")
    base = doc["record"] or doc["requested"]
    requested.require(label["observation"] == doc["id"]
                      and label["original"] == doc["sha256"] and not doc["checkpoint"]
                      and all(requested.number(v) for v in (base["finished_at"], r["observed_at"], r["available_at"]))
                      and base["finished_at"] <= r["observed_at"] <= r["available_at"]
                      and all(requested.is_hash(r[k]) for k in ("artifact", "protocol", "evidence")),
                      "incompatible acceptance record")
    requested.require(doc["provenance"] != "controlled" or doc["requested"]["artifact"] is not None,
                      "controlled observation has no recorded delivery binding")
    if doc["requested"] and doc["requested"]["artifact"] is not None:
        requested.require(r["artifact"] == doc["requested"]["artifact"]
                          and r["protocol"] == doc["requested"]["evaluator"], "acceptance scope mismatch")
    if r["verdict"] in MANUAL:
        requested.require(label["provenance"] == "manual_operator" and r["functional_tests"] is False
                          and r["integrity"] is None, "manual acceptance cannot establish correctness")
    else:
        requested.require(label["provenance"] == "independent_attestation", "invalid independent provenance")
        requested.validate_label({**r, "observation": doc["id"]}, {
            **base, "id": doc["id"], "artifact": r["artifact"], "evaluator": r["protocol"],
        })
        _row_with_label(doc, label)
    return label


def accepted_label(archive, doc):
    try:
        return validate_label(doc, archive.read(f"label-{doc['id']}.json"))
    except FileNotFoundError:
        return None


def observations(archive, *, names=None):
    controlled_units = {}
    for name in archive.names() if names is None else names:
        if name.startswith(("run-", "controlled-", "checkpoint-")):
            doc = validate(archive.read(name))
            if doc["checkpoint"]:
                expected = f"checkpoint-{doc['id']}-{digest(doc['record'])}.json"
            else:
                prefix = "controlled" if doc["provenance"] == "controlled" else "run"
                expected = f"{prefix}-{doc['id']}.json"
            requested.require(name == expected and doc.get("benchmark") == archive.manifest.get("benchmark")
                              and (doc["provenance"] == "synthetic")
                              == (archive.manifest["mode"] == "synthetic"), "archive identity mismatch")
            requested.require(doc["provenance"] == "controlled" or doc["source"] == archive.manifest["source"],
                              "observation belongs to a different archive")
            if doc["provenance"] == "controlled":
                key = (doc["source"], doc["requested"]["original_id"])
                requested.require(controlled_units.setdefault(key, doc["uid"]) == doc["uid"],
                                  "conflicting controlled run identity")
            yield doc


def prepared(archive):
    requested.require(archive.manifest["mode"] != "synthetic", "synthetic evidence is not calibration input")
    return prepare_pairs((doc, accepted_label(archive, doc))
                         for doc in observations(archive) if doc["requested"])


def prepare_pairs(pairs):
    from .evidence_scope import decision_input
    return requested.artifact(_row_with_label(doc, label) for doc, label in pairs
                              if doc["provenance"] != "synthetic" and doc["requested"] and not doc["checkpoint"]
                              and decision_input(doc, [label] if label else []))


def quality(archive, as_of):
    return quality_pairs(((doc, accepted_label(archive, doc) if not doc["checkpoint"] else None)
                          for doc in observations(archive)), as_of)


def quality_pairs(pairs, as_of):
    from .requested_calibration import _resources, compatible_profile

    dims = {k: Counter() for k in ("provenance", "source", "backend", "model", "effort", "task_category",
                                   "topology", "cli_version", "outcome", "compatibility")}
    reasons, totals = Counter(), Counter()
    coverage = Counter(dict.fromkeys(("independent_acceptance", "independent_delivery", "functional_label",
                                      "worker_attribution", "tokens", "api_equivalent_cost", "latency",
                                      "structural_metadata", "manual_acceptance"), 0))
    resource_states = {k: Counter(dict.fromkeys(("complete", "partial", "missing"), 0))
                       for k in ("tokens", "api_equivalent_cost")}
    families, seen = set(), set()
    for doc, label in pairs:
        if doc["checkpoint"]:
            totals["checkpoints"] += 1
            continue
        if doc["available_at"] >= as_of:
            totals["after_cutoff"] += 1
            continue
        if doc["id"] in seen:
            totals["duplicate_observations"] += 1
            continue
        seen.add(doc["id"])
        row, record = doc["requested"], doc["record"]
        result = label["result"] if label and label["result"]["available_at"] < as_of else {}
        verdict = result.get("verdict")
        dims["provenance"][doc["provenance"]] += 1
        dims["source"][doc["source"]] += 1
        scope = row["scope"] if row else record
        dims["topology"][scope["topology"] or "unknown"] += 1
        dims["outcome"][row["execution"] if row else record["status"] or "unknown"] += 1
        if row and row["family"]:
            families.add(row["family"])
        if row:
            dimensions = {row["task"]["type"] or "unknown"}
        else:
            dimensions = {t["features"]["category"] or "unknown" for t in record["tasks"]} or {"unknown"}
        dims["task_category"].update(dimensions)
        worker = [a for a in (row or record)["attempts"] if a["role"] == "worker" and a["started"] is not False]
        for key in ("backend", "model", "effort", "cli_version"):
            dims[key].update({(a[key] if key == "cli_version" or key == "backend" and row
                               else mapping(a["requested"]).get(key)) or "unknown" for a in worker} or {"unknown"})
        accounted = _resources(row) if row else None
        attempts = record["attempts"] if record else []
        invoked = [a for a in attempts if a["started"] is not False]
        flags = {
            "independent_acceptance": verdict in FORMAL - {"unknown"},
            "functional_label": verdict in ("functional_pass", "functional_failure"),
            "independent_delivery": verdict in ("functional_failure", "integrity_failure")
            or verdict == "functional_pass" and result["integrity"] is True,
            "manual_acceptance": verdict in MANUAL,
            "worker_attribution": compatible_profile(row) is not None if row else
            bool(worker) and all(a["confirmed"] for a in worker),
            "tokens": accounted["total_tokens"] is not None if row else
            bool(invoked) and all(a["started"] is True and a["usage_status"] == "complete"
                                  and a["tokens"]["input_tokens"] is not None and a["tokens"]["output_tokens"] is not None
                                  for a in invoked),
            "api_equivalent_cost": accounted["api_equivalent_usd"] is not None if row else
            bool(invoked) and all(a["api_equivalent_usd"] is not None for a in invoked),
            "latency": (row or record)["timing"] == "measured",
            "structural_metadata": bool(record and record["post_plan"] and record["post_plan"]["frontier"] is not None),
        }
        if row:
            portable_attempts = [a for a in row["attempts"] if a["started"] is not False]
            known_tokens = any(a["usage"] and any(a["usage"][k] is not None for k in requested.USAGE)
                               for a in portable_attempts)
            known_cost = any(a["cost_usd"] is not None for a in portable_attempts)
        else:
            known_tokens = any(any(v is not None for v in (*a["tokens"].values(), *a["partial_token_subtotals"].values()))
                               for a in invoked)
            known_cost = any(a["api_equivalent_usd"] is not None for a in invoked)
        for key, known in (("tokens", known_tokens), ("api_equivalent_cost", known_cost)):
            state = "complete" if flags[key] else "partial" if known else "missing"
            resource_states[key][state] += 1
        totals["censored_wall_time"] += (row or record)["timing"] == "censored"
        for k, present in flags.items():
            coverage[k] += bool(present)
            if not present:
                reasons[f"missing_{k}"] += 1
        totals["retries"] += ((row["retries"] or 0) if row else
                              sum(t["retries"] or 0 for t in record["tasks"])
                              + max(0, sum(a["role"] == "planner" for a in attempts) - 1))
        totals["abstentions"] += (row["abstentions"] or 0) if row else sum(d["abstained"] is True for d in record["routing"])
        totals["cancelled"] += (row or record).get("execution", (record or {}).get("status")) == "cancelled"
        totals["failed_or_partial"] += ((row["execution"] not in ("completed", "cancelled", "unknown")) if row
                                          else record["status"] in ("failed", "partial"))
        ended = (row or record)["finished_at"]
        if ended is not None and ended < as_of - 30 * 86400:
            totals["older_than_30_days"] += 1
        if row:
            dims["compatibility"][digest(row["scope"])] += 1
        else:
            reasons["no_compatible_requested_projection"] += 1
    return {"kind": "orch_evidence_quality_v1", "as_of": as_of, "observations": len(seen), "distinct_runs": len(seen),
            "distinct_declared_families": len(families), "groups": {k: dict(v) for k, v in dims.items()},
            "coverage": {k: {"known": v, "denominator": len(seen)} for k, v in coverage.items()}, "totals": dict(totals),
            "resource_coverage": {k: {**dict(states), "denominator": len(seen)} for k, states in resource_states.items()},
            "exclusion_reasons": dict(reasons), "conflicts": "validation_fails_closed",
            "holdout": "see readiness for a declared cutoff and window"}
