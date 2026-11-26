"""Review, merge and publish provider facts without touching execution state."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from . import registry
from . import registry_collectors as collectors
from . import registry_sources as sources

PROVIDERS = ("openai", "anthropic")
RATES = ("input", "output", "cache_read", "cache_write")
EXIT_CODES = {
    "success": 0, "no_changes": 0, "partial_success": 3, "source_unavailable": 4,
    "parse_failed": 5, "validation_failed": 6, "conflict_detected": 7,
}


def identity(model):
    return model["provider"], model["model_id"], model["version"]


def _new_model(provider, model, version):
    return {
        "provider": provider, "model_id": model, "version": version,
        "lifecycle": dict.fromkeys(("status", "deprecated_at", "retired_at")),
        "availability": dict.fromkeys(("api", "cli")), "backends": {},
        "limits": dict.fromkeys(("context_tokens", "output_tokens")),
        "capabilities": {}, "reasoning_efforts": None, "pricing": None, "evidence": {},
    }


def _get(model, path):
    try:
        return registry._pointer(model, path)
    except registry.Invalid:
        return None


def _within(path, parent):
    return path == parent or path.startswith(parent + "/")


def _refs(model, path):
    return {sid for claim, refs in model["evidence"].items() if _within(path, claim)
            for sid in refs}


def _set_fact(model, path, value, receipts, source_map):
    """Replace one claim without re-attributing its siblings or local evidence."""
    old = _get(model, path)
    if old == value:
        return True
    evidence = model["evidence"]
    overlapping = [key for key in evidence if _within(path, key) or _within(key, path)]
    if any(source_map[sid]["kind"] == "local" for key in overlapping for sid in evidence[key]):
        return False
    for key in overlapping:
        refs = evidence.pop(key)
        if key != path and _within(path, key):
            for leaf in registry._facts(_get(model, key), key):
                if not _within(leaf, path) and not _within(path, leaf):
                    evidence.setdefault(leaf, []).extend(
                        sid for sid in refs if sid not in evidence.get(leaf, ()))
    parent = model
    *parts, field = path[1:].split("/")
    for part in parts:
        parent = parent[int(part)] if isinstance(parent, list) else parent.setdefault(part, {})
    parent[field] = value
    evidence[path] = receipts
    return True


def _source(provider, document):
    sid = "refresh-" + hashlib.sha256(
        f"{document.url}\n{document.retrieved_at}\n{document.digest}\n{collectors.PARSER_VERSION}".encode()
    ).hexdigest()
    scope = {
        sources.CODEX: "Codex source-tree model catalogue",
        sources.CLAUDE_CODE: "Claude Code with the Anthropic API backend",
        sources.CLAUDE_LIFECYCLE: "Claude API lifecycle",
        sources.OPENAI_LIFECYCLE: "OpenAI API lifecycle",
    }.get(document.url, f"{provider} API documentation")
    return {
        "id": sid, "kind": "provider", "reference": document.url, "verified_at": document.retrieved_at,
        "summary": f"Orch source parser v{collectors.PARSER_VERSION}; SHA-256 {document.digest}",
        "scope": scope,
    }


def _claims(collection, source_map):
    facts = defaultdict(lambda: defaultdict(list))
    receipts = {}
    for provider, document, claims in collection.documents:
        source = _source(provider, document)
        sid = source["id"]
        if sid in source_map and source_map[sid] != source:
            raise registry.Invalid("refresh evidence ID conflicts with reviewed source")
        source_map[sid] = source
        receipts[sid] = {
            "provider": provider, "source": document.url, "retrieved_at": document.retrieved_at,
            "verified_at": source["verified_at"], "sha256": document.digest,
            "parser_version": collectors.PARSER_VERSION, "coverage_gaps": sorted(set(claims.gaps)),
        }
        for (model, path), value in claims.facts.items():
            facts[provider, model][path].append((value, sid))
        for (model, path), values in claims.conflicts.items():
            # Include competing claims in the normal conflict gate too.
            facts[provider, model][path].extend((value, sid) for value in values)
    return facts, receipts


def _conflict(provider, model, path, entries, message="conflicting official claims"):
    category = ("identity_conflict" if path in ("/published/identity", "/published/api_alias_target")
                else "requires_manual_review")
    return {
        "provider": provider, "model_id": model, "field": path, "category": category, "message": message,
        "claims": [{"value": value, "source_id": sid} for value, sid in entries],
    }


def _resolved(provider, model, facts, conflicts):
    result = {}
    for path, entries in facts.items():
        first = entries[0][0]
        if any(value != first for value, _ in entries):
            conflicts.append(_conflict(provider, model, path, entries))
        else:
            result[path] = first, sorted({sid for _, sid in entries})
    return result


def _pricing(model, row, refs, source_map, verified):
    rows = model["pricing"] or []
    match = [i for i, old in enumerate(rows)
             if all(old[key] == row[key] for key in ("platform", "currency", "scope", "unit_tokens"))]
    if len(match) > 1:
        raise registry.Invalid("ambiguous existing pricing scope")
    if not any(row[rate] is not None for rate in RATES):
        return True
    allowed = True
    if match:
        index = match[0]
        for field in ("kind", "platform", "currency", "unit_tokens", "scope"):
            verified[f"/pricing/{index}/{field}"] = refs
        for rate in RATES:
            if row[rate] is not None:
                path = f"/pricing/{index}/{rate}"
                if _set_fact(model, path, row[rate], refs, source_map):
                    verified[path] = refs
                else:
                    allowed = False
    else:
        # A parent pointer originally covered only the retained rows.
        evidence = model["evidence"]
        if any(source_map[sid]["kind"] == "local" for sid in evidence.get("/pricing", ())):
            return False
        if old_refs := evidence.pop("/pricing", None):
            for leaf in registry._facts(rows, "/pricing"):
                if leaf != "/pricing":
                    evidence[leaf] = sorted(set(evidence.get(leaf, ())) | set(old_refs))
        index = len(rows)
        model["pricing"] = rows + [row]
        model["evidence"][f"/pricing/{index}"] = refs
        for path in registry._facts(row, f"/pricing/{index}"):
            verified[path] = refs
    return allowed


def _merge(base, collection, now):
    data = base.as_dict()
    original_sources = {item["id"]: item for item in data["sources"]}
    source_map = dict(original_sources)
    facts, receipts = _claims(collection, source_map)
    conflicts = []
    by_name = defaultdict(list)
    for record in data["models"]:
        by_name[identity(record)[:2]].append(record)
    verified = {}
    for (provider, model), claims in sorted(facts.items()):
        records = by_name[provider, model]
        facts_for_model = _resolved(provider, model, claims, conflicts)
        stability, refs = facts_for_model.get("/published/identity", (None, []))
        if (len(records) > 1 or (records and records[0]["version"] is not None
                                and (stability == "moving_alias" or records[0]["version"] != model))
                or (records and _get(records[0], "/published/identity") not in (None, stability)
                    and stability is not None)):
            conflicts.append(_conflict(provider, model, "/published/identity",
                                       [(stability, sid) for sid in refs],
                                       "published identity does not match an unambiguous reviewed identity"))
            continue
        if "/published/identity" in claims and stability is None:
            continue
        if not records:
            id_refs = facts_for_model.get("/model_id", (None, []))[1]
            if not id_refs:  # pricing never creates an identity
                continue
            record = _new_model(provider, model, model if stability == "exact" else None)
            record["evidence"] = {"/model_id": id_refs, "/provider": id_refs}
            if record["version"] is not None:
                record["evidence"]["/version"] = refs
            data["models"].append(record)
        else:
            record, = records
        observed = verified.setdefault(identity(record), {})
        if "/model_id" in facts_for_model:
            observed["/model_id"] = facts_for_model["/model_id"][1]
            observed["/provider"] = observed["/model_id"]
            if record["version"] == model and stability == "exact":
                observed["/version"] = refs
        life_status, life_refs = facts_for_model.get("/lifecycle/status", (None, []))
        life_conflict = any(path.startswith("/lifecycle/") and path not in facts_for_model
                            for path in claims if isinstance(path, str))
        if record["lifecycle"]["status"] == "retired" and life_status not in (None, "retired"):
            life_conflict = True
            conflicts.append(_conflict(provider, model, "/lifecycle/status",
                                       [(life_status, sid) for sid in life_refs],
                                       "published lifecycle would reopen a reviewed retired API identity"))
        if not life_conflict and life_status in ("active", "legacy", "deprecated", "retired"):
            facts_for_model["/availability/api"] = life_status != "retired", life_refs
        for path, (value, refs) in facts_for_model.items():
            if path == "/model_id" or (life_conflict and isinstance(path, str)
                                        and path.startswith(("/lifecycle/", "/published/api_retirement_"))):
                continue
            if isinstance(path, tuple):
                if not _pricing(record, value, refs, source_map, observed):
                    conflicts.append(_conflict(provider, model, path, [(value, sid) for sid in refs],
                                               "price update overlaps local evidence; original rates retained"))
            elif _set_fact(record, path, value, refs, source_map):
                observed[path] = refs
            else:
                conflicts.append(_conflict(provider, model, path, [(value, sid) for sid in refs],
                                           "update overlaps local evidence; original fact retained"))
    used = {sid for model in data["models"] for refs in model["evidence"].values() for sid in refs}
    data["sources"].extend(source_map[sid] for sid in receipts if sid in used and sid not in original_sources)
    if data == base.as_dict():
        return base, receipts, conflicts, verified
    data["generated_at"] = now
    return registry.parse(data), receipts, conflicts, verified


def _classify(path, old, new):
    if path.startswith("/pricing/"):
        return "material_pricing_change"
    if path.startswith(("/lifecycle/", "/published/api_retirement_")):
        return "lifecycle_warning"
    if path.startswith("/capabilities/"):
        return "capability_expansion" if new is True else "capability_restriction"
    if path.startswith("/limits/") and isinstance(old, int) and isinstance(new, int):
        return "capability_expansion" if new > old else "capability_restriction"
    if path in ("/reasoning_efforts", "/published/codex_cli_efforts"):
        before, after = set(old or ()), set(new or ())
        if before < after:
            return "capability_expansion"
        if after < before:
            return "capability_restriction"
        return "requires_manual_review"
    if path in ("/published/api_alias_target", "/published/claude_code_alias_target"):
        return "requires_manual_review"
    return "informational_update"


def _fields(model):
    values = {}
    for name, value in model.items():
        if name in ("provider", "model_id", "version", "evidence", "pricing"):
            continue
        if isinstance(value, dict):
            values.update((f"/{name}/{key}", item) for key, item in value.items())
        else:
            values[f"/{name}"] = value
    for row in model["pricing"] or []:
        label = f"{row['platform']} | {row['currency']} | {row['unit_tokens']} | {row['scope']}"
        for rate in (*RATES, "effective_from"):
            values[f"/pricing/{label}/{rate}"] = row[rate]
    return values


def diff(before, after):
    left = {identity(m): m for m in before.as_dict()["models"]}
    right = {identity(m): m for m in after.as_dict()["models"]}
    changes = []
    retained_ids = {key[:2] for key in right}
    for key in sorted(left.keys() | right.keys(), key=lambda item: (*item[:2], item[2] or "")):
        old, new = left.get(key), right.get(key)
        record = dict(zip(("provider", "model_id", "version"), key))
        if not old:
            changes.append(dict(**record, category="new_model", field="/model_id", old=None,
                                new=key[1], change="new_version" if key[2] else "new_model"))
        if not new:
            category = "identity_conflict" if key[:2] in retained_ids else "requires_manual_review"
            changes.append(dict(**record, category=category, field="/model_id",
                                old=key[1], new=None, change="record_removed"))
            continue
        old_fields, new_fields = _fields(old) if old else {}, _fields(new)
        for path in sorted(old_fields.keys() | new_fields.keys()):
            a, b = old_fields.get(path), new_fields.get(path)
            if a != b:
                changes.append(dict(**record, category=_classify(path, a, b), field=path, old=a, new=b))
    return {"base_hash": before.content_hash, "candidate_hash": after.content_hash, "changes": changes}


def freshness(snapshot, now, stale_days, providers=PROVIDERS, verified=None):
    cutoff = dt.datetime.fromisoformat(now.upper().replace("Z", "+00:00")) - dt.timedelta(days=stale_days)
    data = snapshot.as_dict()
    stamps = {s["id"]: dt.datetime.fromisoformat(s["verified_at"].upper().replace("Z", "+00:00"))
              for s in data["sources"] if s["kind"] == "provider"}
    result = []
    for model in data["models"]:
        key = identity(model)
        if key[0] not in providers:
            continue
        seen = (verified or {}).get(key, {})
        record = dict(zip(("provider", "model_id", "version"), key))
        facts = registry._facts({k: v for k, v in model.items() if k not in ("backends", "evidence")})
        paths = set(facts) | {"/limits/context_tokens", "/limits/output_tokens", "/reasoning_efforts",
                              "/pricing", "/lifecycle/status", "/availability/api", "/availability/cli",
                              "/capabilities/text_input", "/capabilities/text_output", "/capabilities/tool_calling"}
        for index, row in enumerate(model["pricing"] or []):
            paths.update(f"/pricing/{index}/{rate}" for rate in RATES if row[rate] is None)
        for path in sorted(paths):
            if any(_within(path, prefix) for prefix in seen):
                continue
            value = _get(model, path)
            if value is None:
                result.append(dict(**record, field=path, status="unknown"))
            else:
                refs = _refs(model, path)
                latest = max((stamps[sid] for sid in refs if sid in stamps), default=None)
                if latest is not None and latest < cutoff:
                    result.append(dict(**record, field=path, status="stale", verified_at=latest.isoformat()))
    return result


def refresh(base, providers, *, stale_days=30, fetch=sources.fetch):
    collection = collectors.collect(providers, fetch)
    now = sources.timestamp()
    failure = None
    try:
        candidate, receipts, conflicts, verified = _merge(base, collection, now)
    except registry.Invalid as exc:
        failure = {"outcome": "validation_failed", "message": str(exc)}
        _, receipts = _claims(collection, {})
        candidate, conflicts, verified = base, [], {}
    report = diff(base, candidate)
    if failure:
        outcome = "validation_failed"
    elif conflicts or any(e["outcome"] == "conflict_detected" for e in collection.failures):
        outcome = "conflict_detected"
    elif collection.failures:
        outcome = ("partial_success" if collection.documents else
                   "parse_failed" if any(e["outcome"] == "parse_failed" for e in collection.failures)
                   else "source_unavailable")
    else:
        outcome = "success" if candidate != base else "no_changes"
    report.update(format_version=1, outcome=outcome, refreshed_at=now, providers=list(providers),
                  stale_after_days=stale_days, sources=receipts, conflicts=conflicts,
                  source_failures=collection.failures, validation_failure=failure,
                  freshness=freshness(candidate, now, stale_days, providers, verified),
                  verified_fields=[{"provider": p, "model_id": m, "version": v, "fields": fields}
                                   for (p, m, v), fields in verified.items()])
    return candidate, report


def publish(output, candidate, report):
    """Publish immutable content first; the report is the completion record."""
    output = Path(output).expanduser().absolute()
    report = dict(report)
    if report["outcome"] in ("success", "partial_success", "conflict_detected") and (
            report["candidate_hash"] != report["base_hash"]):
        directory = output / "snapshots"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{candidate.content_hash}.json"
        registry.publish_snapshot(candidate, path, reuse=True)
        report["candidate_path"] = str(path)
    else:
        report["candidate_path"] = None
    directory = output / "reports"
    directory.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    report_path = directory / (hashlib.sha256(payload).hexdigest() + ".json")
    registry.publish_bytes(payload, report_path, reuse=True)
    return dict(report, report_path=str(report_path))
