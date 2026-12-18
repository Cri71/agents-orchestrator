"""Read-only, manifest-linked development episode reporting."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from contextlib import closing
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from urllib.parse import urlsplit

from . import evidence_db, evidence_scope
from .evidence_archive import MAX_BYTES
from .materialised import _directory, _read_bytes
from .registry import _constant, _object
from .routing_usage import report as run_report
from .store import Store

_HEX = set("0123456789abcdef")
_LISTS = ("deliveries", "verifications", "milestones", "reviewer_assessments")
_REVIEW = ("confirmed_detected", "confirmed_missed", "unconfirmed", "out_of_scope", "unknown")


def _hash(value, name):
    if not isinstance(value, str) or len(value) != 64 or any(c not in _HEX for c in value):
        raise ValueError(f"invalid {name}")
    return value


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite number")
    return number


def _bounded_bytes(path):
    try:
        with _directory(path) as parent:
            return _read_bytes(parent, path.name, MAX_BYTES)
    except (OSError, ValueError):
        raise ValueError(f"unavailable, unsafe or oversized JSON input: {path.name}") from None


def _money_number(text):
    _finite_float(text)
    value = Decimal(text)
    if not value:
        return Decimal(0)
    if value.adjusted() < -324:
        raise ValueError("number outside supported range")
    return value


def _decode_json(payload, name):
    try:
        return json.loads(payload.decode("utf-8"), object_pairs_hook=_object,
                          parse_constant=_constant, parse_float=_money_number)
    except (ValueError, InvalidOperation, RecursionError):
        raise ValueError(f"invalid JSON input: {name}") from None


def _record(base, ref, what):
    if not isinstance(ref, dict) or set(ref) != {"path", "sha256"}:
        raise ValueError(f"invalid {what} reference")
    if not isinstance(ref["path"], str) or not ref["path"]:
        raise ValueError(f"invalid {what} path")
    expected = _hash(ref["sha256"], f"{what} digest")
    path = (base / ref["path"]).resolve()
    payload = _bounded_bytes(path)
    if hashlib.sha256(payload).hexdigest() != expected:
        raise ValueError(f"{what} digest mismatch")
    return _decode_json(payload, path.name)


def _number(value, name, *, integer=False, nullable=True):
    if value is None and nullable:
        return None
    if integer:
        if type(value) is not int or value < 0:
            raise ValueError(f"invalid {name}")
        return value
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid {name}")
    return value


def _currency(value, name):
    if value is None:
        return None
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0:
            raise ValueError(f"invalid {name}")
        return format(value, "f")
    if isinstance(value, str):
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", value):
            raise ValueError(f"invalid {name}")
        try:
            parsed = Decimal(value)
        except InvalidOperation:
            raise ValueError(f"invalid {name}") from None
        if not parsed.is_finite() or parsed < 0:
            raise ValueError(f"invalid {name}")
        return format(parsed, "f")
    number = _number(value, name)
    return format(Decimal(str(number)), "f")


def _sum_currency(values):
    amounts = [Decimal(str(value)) for value in values]
    if not amounts:
        return "0"
    nonzero = [value for value in amounts if value]
    if nonzero:
        precision = max(value.adjusted() for value in nonzero) - min(value.as_tuple().exponent for value in amounts) + len(str(len(amounts)))
    else:
        precision = max(len(value.as_tuple().digits) for value in amounts) + 2
    with localcontext() as context:
        context.prec = max(context.prec, precision)
        total = sum(amounts, Decimal(0))
    return format(total, "f")


def _manifest(path):
    path = Path(path).resolve()
    data = _decode_json(_bounded_bytes(path), path.name)
    if not isinstance(data, dict) or data.get("version") != 1 or type(data.get("version")) is not int:
        raise ValueError("manifest must be a version 1 object")
    episode = data.get("episode_id")
    if not isinstance(episode, str) or not episode.strip():
        raise ValueError("manifest episode_id must be nonempty")
    if set(data) - {"version", "episode_id", *_LISTS}:
        raise ValueError("manifest contains unsupported fields")
    for field in _LISTS:
        if field in data and not isinstance(data[field], list):
            raise ValueError(f"manifest {field} must be a list")
    return path.parent, data



def _run_wall_ms(run):
    """Use the Store's explicit run timestamps for run wall time."""
    started, finished = run["created_at"], run["finished_at"]
    if (type(started) not in (int, float) or type(finished) not in (int, float)
            or not math.isfinite(started) or not math.isfinite(finished) or finished < started):
        return None
    return round((Decimal(str(finished)) - Decimal(str(started))) * 1000)

def _matched_reservation(raw, attempt):
    """Return the reservation only for the selected, admitted, started attempt."""
    actual = raw.get("actual") or {}
    if (actual.get("attempt_id") != attempt.get("attempt_id")
            or actual.get("process_started") is False
            or attempt.get("process_started") is not True
            or attempt.get("routing_decision_id") != raw.get("id")
            or attempt.get("role") != raw.get("role") or attempt.get("task_id") != raw.get("task_id")):
        return None
    selected = (raw.get("selection") or {}).get("profile")
    if (not isinstance(selected, dict) or selected != attempt.get("requested")
            or any(key in actual and actual[key] != value for key, value in selected.items())):
        return None
    candidates = [c for c in raw.get("candidates", ()) if c.get("profile") == selected]
    if len(candidates) != 1 or candidates[0].get("eligibility") != "eligible":
        return None
    admission = candidates[0].get("budget_admission") or {}
    if admission.get("status") != "admitted":
        return None
    reserve = admission.get("candidate_reservation_usd")
    return None if reserve is None else _currency(reserve, "planning reservation")


def _link_delivery(base, item):
    required = {"kind", "execution_db", "run_id", "execution_uid", "evidence_db", "observation_id",
                "observation_sha256", "label_sha256", "artifact_sha256"}
    if not isinstance(item, dict) or not required <= item.keys() or set(item) - required:
        raise ValueError("invalid delivery fields")
    kind = item["kind"]
    if kind not in ("original", "repair"):
        raise ValueError("delivery kind must be original or repair")
    for key in ("execution_uid",):
        if not isinstance(item[key], str) or not item[key]:
            raise ValueError(f"invalid delivery {key}")
    if type(item["run_id"]) is not int or item["run_id"] < 1:
        raise ValueError("invalid delivery run_id")
    _hash(item["observation_sha256"], "observation digest")
    _hash(item["artifact_sha256"], "artifact digest")
    if item["label_sha256"] is not None:
        _hash(item["label_sha256"], "label digest")
    execution_path = (base / item["execution_db"]).resolve()
    evidence_path = (base / item["evidence_db"]).resolve()
    with closing(Store(execution_path, read_only=True)) as execution, closing(Store(evidence_path, read_only=True)) as evidence:
        if not execution_path.is_file() or not evidence_path.is_file():
            raise ValueError("delivery Store unavailable")
        execution.conn.execute("BEGIN")
        evidence.conn.execute("BEGIN")
        evidence_db.require_schema(evidence.conn)
        run = execution.run(item["run_id"])
        if run is None:
            raise ValueError("delivery run unavailable")
        config = json.loads(run["config_json"] or "{}", object_pairs_hook=_object,
                            parse_constant=_constant, parse_float=_finite_float)
        marker = config.get("_evidence_collection")
        if (not isinstance(marker, dict) or marker.get("uid") != item["execution_uid"]
                or marker.get("mode") != "observational"):
            raise ValueError("execution UID or mode does not match indexed run identity")
        row = evidence.conn.execute("SELECT * FROM evidence_observations WHERE id=?", (item["observation_id"],)).fetchone()
        if row is None:
            raise ValueError("sealed observation unavailable")
        doc = evidence_db._load_observation(row)
        from .calibration import digest
        expected_id = digest(["observational", marker.get("source"), item["execution_uid"]])
        if (doc["id"] != expected_id or doc["sha256"] != item["observation_sha256"]
                or doc["uid"] != item["execution_uid"] or doc["source"] != marker.get("source")
                or doc["provenance"] != "observational"):
            raise ValueError("sealed observation identity mismatch")
        linked_run = evidence_db.native_link(execution, doc)
        if doc.get("record") is not None and linked_run != item["run_id"]:
            raise ValueError("sealed observation native link mismatch")
        labels = evidence_db._labels(evidence.conn, doc)
        if (evidence_scope.store_scope(evidence.conn).purpose != "production"
                or not evidence_scope.decision_input(doc, labels)):
            raise ValueError("benchmark evidence is outside the production lifecycle")
        if any(not evidence_db._compatible_label(a, b) for i, a in enumerate(labels) for b in labels[i + 1:]):
            raise ValueError("conflicting sealed labels")
        independent = [label for label in labels if label["provenance"] == "independent_attestation"]
        if item["label_sha256"] is None:
            acceptance, artifact_label = {"functional": None, "integrity": None}, None
        else:
            matches = [label for label in independent if label["sha256"] == item["label_sha256"]]
            if len(matches) != 1:
                raise ValueError("claimed independent label unavailable or mismatched")
            label = matches[0]
            if label["result"]["artifact"] != item["artifact_sha256"]:
                raise ValueError("delivery artifact does not match sealed label")
            artifact_label = label
            acceptance = _acceptance_result(label["result"])
        run_data = run_report(execution, item["run_id"], store_path=execution_path)
        attempts = run_data["attempts"]
        run_wall = _run_wall_ms(run)
        for attempt in attempts:
            decision_id = attempt["routing_decision_id"]
            raw = execution.routing_decision(decision_id) if decision_id is not None else None
            reservation = _matched_reservation(raw, attempt) if raw is not None else None
            attempt["planning_reservation_usd"] = reservation
            actual = attempt.get("api_equivalent_usd")
            if actual is None or reservation is None:
                overrun = None
            else:
                measured, reserved = Decimal(str(actual)), Decimal(str(reservation))
                precision = max(measured.adjusted(), reserved.adjusted()) - min(
                    measured.as_tuple().exponent, reserved.as_tuple().exponent) + 2
                with localcontext() as context:
                    context.prec = max(context.prec, precision)
                    gap = max(Decimal(0), measured - reserved)
                overrun = format(gap, "f")
            attempt["reservation_overrun_usd"] = overrun
            if actual is not None:
                attempt["api_equivalent_usd"] = _currency(actual, "api_equivalent_usd")
    return {"execution_uid": item["execution_uid"], "kind": kind, "artifact_sha256": item["artifact_sha256"],
            "observation_id": doc["id"], "observation_sha256": doc["sha256"],
            "label_sha256": item["label_sha256"], "independent_acceptance": acceptance,
            "artifact_linkage": "independent_sealed_label" if artifact_label else "operator_linked_unverified",
            "label_verdict": artifact_label["result"]["verdict"] if artifact_label else None,
            "wall_ms": doc["record"].get("wall_ms") if doc.get("record") else None,
            "attempts": attempts, "_run_wall_ms": run_wall}


def _acceptance_result(result):
    verdict = result.get("verdict")
    functional = "pass" if verdict == "functional_pass" else "fail" if verdict == "functional_failure" else None
    integrity_value = result.get("integrity")
    integrity = ("pass" if integrity_value is True else "fail" if integrity_value is False
                 or verdict == "integrity_failure" else None)
    return {"functional": functional, "integrity": integrity}


def _audit(base, item):
    if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
        raise ValueError("invalid verification reference")
    audit = _record(base, item, "verification")
    required = {"id", "source_sha256", "process_started", "outcome", "exit_status", "requested_profile",
                "provider_served", "input_tokens", "cached_input_tokens", "output_tokens", "wall_ms",
                "api_equivalent_usd", "planning_reservation_usd"}
    if not isinstance(audit, dict) or set(audit) != required:
        raise ValueError("invalid verification audit fields")
    if not isinstance(audit["id"], str) or not audit["id"]:
        raise ValueError("invalid verification id")
    _hash(audit["source_sha256"], "verification source digest")
    if audit["process_started"] is not None and type(audit["process_started"]) is not bool:
        raise ValueError("invalid verification process_started")
    profile = audit["requested_profile"]
    if isinstance(profile, str):
        if not re.fullmatch(r"[a-z][a-z0-9_-]*:[^:\s]+:[a-z][a-z0-9_-]*", profile):
            raise ValueError("invalid verification requested_profile")
    elif (isinstance(profile, dict) and set(profile) == {"backend", "model", "effort"}
          and all(isinstance(profile[k], str) and profile[k] for k in ("backend", "model", "effort"))):
        pass
    else:
        raise ValueError("invalid verification requested_profile")
    if audit["provider_served"] is not None:
        raise ValueError("provider_served requires separate independent support")
    if not isinstance(audit["outcome"], str) or not audit["outcome"]:
        raise ValueError("invalid verification outcome")
    for k in ("input_tokens", "cached_input_tokens", "output_tokens", "wall_ms"):
        _number(audit[k], k, integer=True)
    for k in ("api_equivalent_usd", "planning_reservation_usd"):
        audit[k] = _currency(audit[k], k)
    if audit["exit_status"] is not None and type(audit["exit_status"]) is not int:
        raise ValueError("invalid verification exit_status")
    return {**audit, "record_sha256": item["sha256"]}


_MILESTONE_IDENTITIES = {
    "independent_evaluation": ("artifact_sha256",),
    "external_review": ("findings_source_sha256",),
    "external_correction": ("correction_revision",),
    "publication": ("publication",),
    "merge": ("merge_revision",),
    "deployment": ("deployment_revision", "revision"),
}
_DELIVERY_LINKS = ("observation_id", "observation_sha256", "label_sha256")


def _artifact_identity(artifact, kind):
    # Structured identifiers use the event's explicit identity field.
    if isinstance(artifact, dict):
        aliases = {
            "independent_evaluation": ("sha256",),
            "external_review": ("sha256",),
            "external_correction": ("revision", "git_revision"),
            "publication": ("url", "pull_request_url"),
            "merge": ("revision", "git_revision"),
            "deployment": ("git_revision",),
        }
        allowed = (*_MILESTONE_IDENTITIES[kind], *aliases[kind])
        if len(artifact) != 1 or next(iter(artifact)) not in allowed:
            raise ValueError("invalid or ambiguous milestone artifact")
        artifact = next(iter(artifact.values()))
    if kind in ("external_review", "independent_evaluation"):
        return _hash(artifact, "milestone artifact digest")
    if kind == "publication" and isinstance(artifact, str) and not any(c.isspace() for c in artifact):
        url = urlsplit(artifact)
        if url.scheme in ("http", "https") and url.hostname and url.username is None and url.password is None:
            return artifact
    if kind != "publication" and isinstance(artifact, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", artifact):
        return artifact
    raise ValueError(f"invalid {kind} artifact identity")


def _validate_milestone_links(kind, identity, record, deliveries, audits):
    if "execution_uid" in record or any(key in record for key in _DELIVERY_LINKS):
        uid = record.get("execution_uid")
        delivery = deliveries.get(uid) if isinstance(uid, str) else None
        if delivery is None or any(key in record and record[key] != delivery[key] for key in _DELIVERY_LINKS):
            raise ValueError("milestone evidence does not bind a linked delivery")
        if kind == "independent_evaluation" and identity != delivery["artifact_sha256"]:
            raise ValueError("evaluation evidence does not bind the linked artifact")
    if "audit_sha256" in record and _hash(record["audit_sha256"], "milestone audit digest") not in audits:
        raise ValueError("milestone evidence does not bind a linked verification")


def _milestones(base, entries, deliveries=(), verifications=()):
    result, seen = [], set()
    measurements = {}
    by_uid = {d["execution_uid"]: d for d in deliveries}
    audit_digests = {v["record_sha256"] for v in verifications}
    for item in entries:
        if not isinstance(item, dict) or set(item) != {"kind", "artifact", "record"}:
            raise ValueError("invalid milestone fields")
        kind = item["kind"]
        if kind not in _MILESTONE_IDENTITIES:
            raise ValueError("invalid milestone kind")
        identity = _artifact_identity(item["artifact"], kind)
        key = kind, identity
        if key in seen:
            raise ValueError("duplicate milestone event")
        seen.add(key)
        record = _record(base, item["record"], "milestone record")
        if not isinstance(record, dict):
            raise TypeError("invalid milestone record")
        if "kind" in record and record["kind"] != kind:
            raise ValueError(f"contradictory {kind} evidence kind")
        fields = _MILESTONE_IDENTITIES[kind]
        claims = [record[field] for field in (*fields, "artifact_sha256") if field in record]
        if kind == "deployment":
            _hash(record.get("deployment_record_sha256"), "deployment evidence digest")
            if not claims and "merge_revision" in record:
                claims.append(record["merge_revision"])
        if any(claim != identity for claim in claims):
            raise ValueError(f"contradictory {kind} identity evidence")
        _validate_milestone_links(kind, identity, record, by_uid, audit_digests)
        if kind == "external_correction":
            for field in ("author", "author_claim"):
                if field in record:
                    author = record[field]
                    if not isinstance(author, str) or not author.strip():
                        raise ValueError("invalid external correction author")
                    if author.strip().casefold() == "orch":
                        raise ValueError("external correction cannot be attributed to Orch")
        if kind == "deployment" and not claims:
            raise ValueError("deployment requires explicit artifact evidence")
        # A shared record can attest several event identities without allocating its cost.
        other_event = any(field in record and field not in fields
                          for names in _MILESTONE_IDENTITIES.values() for field in names
                          if field != "artifact_sha256")
        scoped = bool(claims) and not other_event
        digest = item["record"]["sha256"]
        if scoped:
            measurements[digest] = (_number(record.get("wall_ms"), "wall_ms", integer=True),
                                    _currency(record.get("api_equivalent_usd"), "api_equivalent_usd"))
        result.append({"kind": kind, "artifact": identity, "record_sha256": digest,
                       "wall_ms": None, "api_equivalent_usd": None, "explicitly_scoped": False,
                       "identity_confirmed": bool(claims)})
    references = Counter(event["record_sha256"] for event in result)
    for event in result:
        digest = event["record_sha256"]
        if references[digest] == 1 and digest in measurements:
            wall, cost = measurements[digest]
            event.update(explicitly_scoped=True, wall_ms=wall, api_equivalent_usd=cost)
    return result


def _review(base, entries, deliveries):
    counts = Counter({key: 0 for key in _REVIEW})
    seen = {}
    uid_to_delivery = {d["execution_uid"]: d for d in deliveries}
    for item in entries:
        if not isinstance(item, dict) or set(item) != {"execution_uid", "defect_id", "status", "record"}:
            raise ValueError("invalid reviewer annotation")
        uid, defect, status = item["execution_uid"], item["defect_id"], item["status"]
        if not isinstance(uid, str) or not isinstance(defect, str) or status not in _REVIEW:
            raise ValueError("invalid reviewer annotation identity")
        key = uid, defect
        if key in seen:
            if seen[key] != status:
                raise ValueError("conflicting reviewer annotations")
            raise ValueError("duplicate reviewer annotation")
        seen[key] = status
        record = _record(base, item["record"], "reviewer record")
        if not isinstance(record, dict) or any(record.get(k) != v for k, v in
                (("execution_uid", uid), ("defect_id", defect), ("status", status))):
            raise ValueError("reviewer record does not bind annotation")
        if status in ("confirmed_detected", "confirmed_missed"):
            evidence_ref = record.get("independent_evidence")
            if not isinstance(evidence_ref, dict) or set(evidence_ref) != {"path", "sha256"}:
                raise ValueError("confirmed reviewer claim lacks applicable independent evidence")
            evidence = _record(base, evidence_ref, "independent reviewer evidence")
            if (not isinstance(evidence, dict) or evidence.get("execution_uid") != uid
                    or evidence.get("defect_id") != defect or evidence.get("status") != status
                    or evidence.get("provenance") not in ("independent", "independent_attestation")):
                raise ValueError("reviewer evidence does not independently bind delivery and defect")
            if uid not in uid_to_delivery:
                raise ValueError("reviewer evidence has no linked delivery")
        counts[status] += 1
    total = len(entries)
    return {"counts": dict(sorted(counts.items())), "inventory": None,
            "reviewed_annotations": total, "coverage": {"denominator": None, "reviewed": total,
            "unknown": True}, "precision": None, "recall": None, "accuracy": None}


def report(manifest):
    base, data = _manifest(manifest)
    deliveries, seen_uid, seen_obs = [], set(), set()
    for i, item in enumerate(data.get("deliveries", [])):
        delivery = _link_delivery(base, item)
        if delivery["execution_uid"] in seen_uid or delivery["observation_id"] in seen_obs:
            raise ValueError("duplicate execution UID or observation ID")
        seen_uid.add(delivery["execution_uid"]); seen_obs.add(delivery["observation_id"])
        if i == 0 and delivery["kind"] != "original" or i > 0 and delivery["kind"] != "repair":
            raise ValueError("delivery order must be original followed by repairs")
        deliveries.append(delivery)
    verifications, ids, sources, records = [], set(), set(), set()
    for item in data.get("verifications", []):
        audit = _audit(base, item)
        if audit["id"] in ids or audit["source_sha256"] in sources or audit["record_sha256"] in records:
            raise ValueError("duplicate verification identity")
        ids.add(audit["id"]); sources.add(audit["source_sha256"]); records.add(audit["record_sha256"])
        verifications.append(audit)
    milestones = _milestones(base, data.get("milestones", []), deliveries, verifications)
    reviewer = _review(base, data.get("reviewer_assessments", []), deliveries)
    development_wall, run_wall, development_cost = [], [], []
    roles, launch_count = Counter(), 0
    missing_cost = missing_wall = 0
    unknown_development_starts = 0
    development_rows = []
    for delivery in deliveries:
        if delivery.get("_run_wall_ms") is not None:
            run_wall.append(_number(delivery["_run_wall_ms"], "run wall_ms", integer=True))
        for attempt in delivery["attempts"]:
            if attempt["process_started"] is None:
                unknown_development_starts += 1
            if attempt["process_started"] is True:
                launch_count += 1
                roles[attempt["role"]] += 1
                development_rows.append(attempt)
                if attempt["api_equivalent_usd"] is None:
                    missing_cost += 1
                else:
                    development_cost.append(_currency(attempt["api_equivalent_usd"], "api_equivalent_usd"))
                if attempt["wall_ms"] is None or attempt["timing"] != "measured":
                    missing_wall += 1
                else:
                    development_wall.append(_number(attempt["wall_ms"], "invocation wall_ms", integer=True))
    verification_rows = [v for v in verifications if v["process_started"] is True]
    verification_costs = [_currency(v["api_equivalent_usd"], "api_equivalent_usd") for v in verification_rows
                          if v["api_equivalent_usd"] is not None]
    confirmed = len(verification_rows)
    unknown = sum(v["process_started"] is None for v in verifications)
    for v in verification_rows:
        roles["verification"] += 1
    milestone_costs = [_currency(m["api_equivalent_usd"], "api_equivalent_usd") for m in milestones
                       if m["explicitly_scoped"] and m["api_equivalent_usd"] is not None]
    def measured_total(rows, field):
        values = [row[field] for row in rows if row.get(field) is not None]
        return sum(values) if values else (0 if not rows else None)
    accepted = [d for d in deliveries if d["independent_acceptance"] == {"functional": "pass", "integrity": "pass"}]
    releases = [m["artifact"] for m in milestones
                if m["kind"] in ("publication", "merge", "deployment") and m["identity_confirmed"]]
    labeled_deliveries = [d for d in deliveries if d["label_sha256"] is not None]
    quality = {"observed_repairs": sum(d["kind"] == "repair" for d in deliveries),
               "initial_acceptance": deliveries[0]["independent_acceptance"] if deliveries else {"functional": None, "integrity": None},
               "latest_independent_acceptance": labeled_deliveries[-1]["independent_acceptance"] if labeled_deliveries else {"functional": None, "integrity": None},
               "accepted_delivery_artifact": accepted[-1]["artifact_sha256"] if accepted else None,
               "final_artifact": releases[-1] if releases else None, "family": None, "difficulty": None}
    ver_cost_total = _sum_currency(verification_costs) if verification_costs else ("0" if not verification_rows or all(v["api_equivalent_usd"] is not None for v in verification_rows) else None)
    known_cost_values = [*development_cost, *verification_costs, *milestone_costs]
    has_unmeasured_cost = (missing_cost > 0 or unknown_development_starts > 0 or unknown > 0
                           or any(v["api_equivalent_usd"] is None for v in verification_rows)
                           or any(not m["explicitly_scoped"] or m["api_equivalent_usd"] is None for m in milestones))
    # The manifest has no complete external-overhead ledger, so this pilot
    # can report measured subtotals but cannot certify whole-episode cost.
    complete_cost = False
    total_cost = _sum_currency(known_cost_values) if known_cost_values else (None if has_unmeasured_cost else "0")
    resources = {"confirmed_launches": launch_count + confirmed, "launches_by_role": dict(sorted(roles.items())),
                 "measured_api_equivalent_usd": total_cost,
                 "verification_api_equivalent_usd": ver_cost_total,
                 "development_invocation_wall_ms": sum(development_wall) if development_wall else (0 if missing_wall == 0 else None),
                 "development_run_wall_ms": sum(run_wall) if run_wall else (0 if not deliveries else None),
                 "development_input_tokens": measured_total(development_rows, "input_tokens"),
                 "development_cached_input_tokens": measured_total(development_rows, "cached_input_tokens"),
                 "development_output_tokens": measured_total(development_rows, "output_tokens"),
                 "verification_input_tokens": measured_total(verification_rows, "input_tokens"),
                 "verification_cached_input_tokens": measured_total(verification_rows, "cached_input_tokens"),
                 "verification_output_tokens": measured_total(verification_rows, "output_tokens"),
                 "verification_wall_ms": measured_total(verification_rows, "wall_ms"),
                 "episode_elapsed_ms": None, "complete_episode_cost": complete_cost,
                 "provider_request_count": None, "subscription_charge_usd": None,
                 "verification_confirmed_launches": confirmed, "verification_unknown_starts": unknown,
                 "development_unknown_starts": unknown_development_starts,
                 "external_cost_coverage": {"measured": len(milestone_costs), "missing_or_unscoped": len(milestones) - len(milestone_costs),
                                             "unknown_external_overhead": True},
                 "development_cost_coverage": {"measured": len(development_cost), "missing_or_censored": missing_cost,
                                                "unknown_starts": unknown_development_starts},
                 "development_wall_coverage": {"measured": len(development_wall), "missing_or_censored": missing_wall},
                 "run_wall_coverage": {"measured": len(run_wall), "missing_or_censored": len(deliveries) - len(run_wall)},
                 "verification_cost_coverage": {"measured": len(verification_costs), "missing_or_censored": sum(v["api_equivalent_usd"] is None for v in verification_rows),
                                                 "unknown_starts": unknown},
                 "development_token_coverage": {field: {"measured": sum(a.get(field) is not None for a in development_rows),
                                                        "missing_or_censored": sum(a.get(field) is None for a in development_rows)}
                                                for field in ("input_tokens", "cached_input_tokens", "output_tokens")},
                 "verification_token_coverage": {field: {"measured": sum(v.get(field) is not None for v in verification_rows),
                                                         "missing_or_censored": sum(v.get(field) is None for v in verification_rows)}
                                                 for field in ("input_tokens", "cached_input_tokens", "output_tokens")}}
    public_deliveries = [{k: v for k, v in d.items() if not k.startswith("_")} for d in deliveries]
    return {"episode_id": data["episode_id"], "deliveries": public_deliveries, "verifications": verifications,
            "milestones": milestones, "quality": quality, "reviewer": reviewer, "resources": resources}


def human(data):
    q, r = data["quality"], data["resources"]
    lines = [f"Episode {data['episode_id']}", f"Deliveries: {len(data['deliveries'])}; verifications: {len(data['verifications'])}",
             f"Repairs: {q['observed_repairs']}; initial acceptance: {q['initial_acceptance'] if q['initial_acceptance'] is not None else 'unknown'}",
             f"Latest independent acceptance: {q['latest_independent_acceptance'] if q['latest_independent_acceptance'] is not None else 'unknown'}",
             f"Confirmed launches: {r['confirmed_launches']}; development wall time: {r['development_run_wall_ms'] if r['development_run_wall_ms'] is not None else 'unknown'} ms"]
    return "\n".join(lines)
