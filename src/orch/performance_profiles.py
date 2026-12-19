"""Rebuild descriptive, versioned performance profiles from verified evidence."""

from collections import Counter, defaultdict
from contextlib import closing

from . import benchmark_closeout as closeout, benchmark_pipeline as pipeline, campaign_runner as runner
from . import evidence_collection as collection, evidence_db as db, evidence_scope as scope, registry
from .calibration import digest
from .calibration_stats import wilson
from .evidence_archive import sealed, verify
from .requested_evidence import is_hash, require
from .store import connect_existing

VERSION = "orch_performance_profile_v1"
INCOMPLETE = {"unstarted", "pending", "blocked", "claimed", "consumed", "running", "interrupted",
              "unknown_execution_state", "abstained", "cancelled", "partial"}


def verified_samples(conn, target, reference_time):
    """Cross-check each committed receipt against the validated raw Store rows."""
    portable = {doc["id"]: (doc, evaluations)
                for doc, evaluations in db.validated_records(conn, purpose=target["split"])}
    bound = scope.store_scope(conn)
    observations, samples = set(), {}
    for receipt in pipeline.receipts(conn, target):
        plan = receipt["plan"]
        entries = {entry["observation"]: entry for entry in plan["entries"]}
        require(len(entries) == len(plan["entries"]), "duplicate observation in persisted ingestion plan")
        seen = set()
        for entry in entries.values():
            ident = entry["observation"]
            doc, labels = portable[ident]
            require(entry == bound.entry(ident) and doc["sha256"] == entry["observation_sha256"]
                    and [x["sha256"] for x in labels] == ([entry["label_sha256"]] if entry["label_sha256"] else []),
                    "ingestion receipt no longer matches portable evidence")
            observations.add(ident)
        if receipt["recorded_at"] > reference_time:
            continue
        for sample in plan["assignments"]:
            ident = sample["observation"]
            if ident:
                entry = entries[ident]
                require(ident not in seen and sample["batch"] == entry["batch"] and sample["cell"] == entry["cell"]
                        and sample["family"] == entry["family"] and sample["suite"]["sha256"] == entry["suite_sha256"]
                        and sample["label"] == entry["label_sha256"], "profile sample does not match its evidence receipt")
                seen.add(ident)
            previous = samples.get(sample["assignment"])
            if previous and previous[0]["result"] and previous[0] != sample:
                earlier = previous[0]
                keys = previous[0].keys() - {"diagnostics"}
                # A verified supplemental diagnostic can enrich an existing
                # assignment without changing the execution or its verdict.
                if not sample["result"]:
                    continue
                paired = all(earlier[key] == sample[key] for key in keys)
                require(paired, "conflicting sealed assignment samples")
                if all(row in sample["diagnostics"] for row in earlier["diagnostics"]):
                    samples[sample["assignment"]] = (sample, receipt["sha256"])
            elif previous is None or previous[0] != sample:
                samples[sample["assignment"]] = (sample, receipt["sha256"])
        require(seen == entries.keys(), "receipt is missing profile samples")
    require(observations == portable.keys(), "Store contains evidence without a durable ingestion receipt")
    return list(samples.values())


def production_samples(conn, reference_time):
    """Keep observed production configurations apart from synthetic and unverified ones."""
    require(scope.store_scope(conn).purpose == "production", "expected a production Store")
    snapshots = {}
    for doc, evaluations in db.validated_records(conn, purpose="production"):
        record = doc["record"]
        if not record or doc["available_at"] > reference_time:
            continue
        ev = db.preferred_label([item for item in evaluations
                                 if item["result"]["available_at"] <= reference_time])
        registry_id = record["registry"]
        if registry_id and registry_id not in snapshots:
            row = conn.execute("SELECT payload_json FROM model_registry_snapshots WHERE content_hash=?",
                               (registry_id,)).fetchone()
            snapshot = registry.parse(runner.routine.read_json(row[0])) if row else None
            require(snapshot is None or snapshot.content_hash == registry_id, "production Registry snapshot mismatch")
            snapshots[registry_id] = snapshot
        tasks = {task["id"]: task["features"] for task in record["tasks"]}
        groups = defaultdict(list)
        for attempt in record["attempts"]:
            model = attempt["confirmed"] or attempt["requested"]
            if not model.get("backend") or not model.get("model"):
                continue
            profile = pipeline.profile_id(f"{model['backend']}:{model['model']}:{model['effort'] or ''}")
            profile["effort"] = model["effort"]
            snapshot = snapshots.get(registry_id)
            if snapshot and profile["provider"]:
                try:
                    registered = snapshot.find(f"{profile['provider']}/{profile['model_id']}")
                except registry.Invalid:
                    pass
                else:
                    if registered.get("published", {}).get("identity") != "moving_alias":
                        profile["version"] = registered["version"]
            task = tasks.get(attempt["task"], {})
            key = digest([profile, attempt["role"], task.get("category"), task.get("difficulty"),
                          attempt["identity_level"], attempt["cli_version"]])
            groups[key].append((profile, attempt, task))
        for key, group in groups.items():
            model, first, task = group[0]
            start, end = record["execution_started_at"], record["execution_finished_at"]
            events = [{"role": att["role"], "process_started": att["started"],
                       "wall_ms": att["wall_ms"] if att["timing"] == "measured" else None,
                       "input_tokens": att["tokens"]["input_tokens"], "output_tokens": att["tokens"]["output_tokens"],
                       "cached_input_tokens": att["tokens"]["cache_read_tokens"],
                       "cache_write_input_tokens": att["tokens"]["cache_write_tokens"],
                       "api_equivalent_usd": att["api_equivalent_usd"]} for _, att, _ in group]
            yield ({
                "assignment": digest([doc["id"], key]), "family": None, "suite": None,
                "category": task.get("category"), "difficulty": task.get("difficulty"),
                "profiles": {first["role"]: model},
                "runtime": {"implementation": record["implementation"], "runtime": record["runtime"],
                            "registry": registry_id, "cli_version": first["cli_version"],
                            "identity_level": first["identity_level"]},
                "configuration": record["protocol"], "state": record["status"],
                "observation": doc["id"], "label": ev["sha256"] if ev else None,
                "verdict": ev["result"]["verdict"] if ev else None, "provenance": doc["provenance"],
                "usage": events, "workflow_ms": round((end - start) * 1000) if start is not None and end is not None
                and end >= start and record["timing"] == "measured" else None,
            }, doc["sha256"])


def summarize(rows, role, split):
    by_run = {row["observation"] or row["assignment"]: row for row in rows}
    observations = [row for row in by_run.values() if row["observation"]]
    formal = [row for row in observations if row["verdict"] in collection.FORMAL]
    labeled = [row for row in formal if row["verdict"] in ("functional_pass", "functional_failure")]
    passed = sum(row["verdict"] == "functional_pass" for row in labeled)
    families = defaultdict(list)
    for row in labeled:
        if row["family"] is not None:
            families[row["family"]].append(row["verdict"] == "functional_pass")
    usage = [event for row in rows for event in row["usage"]]
    return {
        "assignments": len(rows), "observations": len(observations), "formal_labels": len(formal),
        "formal_label_coverage": len(formal) / len(observations) if observations else None,
        "outcomes": dict(Counter(row["state"] for row in by_run.values())),
        "invalid": sum(row["state"] == "invalid" for row in by_run.values()),
        "incomplete": sum(row["state"] in INCOMPLETE for row in by_run.values()),
        "functional": {"pass": passed, "fail": len(labeled) - passed, "n": len(labeled),
                       "rate": passed / len(labeled) if labeled else None,
                       "family_all_labeled_runs_passed": {"n": len(families), "confidence": .95,
                           "wilson_interval": wilson(sum(all(v) for v in families.values()), len(families))
                           if split != "production" else None}},
        "workflow_latency": closeout.resources([{"wall_ms": row["workflow_ms"]} for row in by_run.values()],
                                               ("wall_ms",), start_only=False)["wall_ms"],
        "role_resources": closeout.resources([event for event in usage if event["role"] == role]),
        "worker_latency": closeout.resources([event for event in usage if event["role"] == "worker"],
                                             ("wall_ms",))["wall_ms"],
        "verification": {"confirmed": sum(e["process_started"] is True and e["role"] == "verification" for e in usage),
                         "unknown": sum(e["process_started"] is None and e["role"] == "verification" for e in usage),
                         "resources": closeout.resources([e for e in usage if e["role"] == "verification"])},
    }


def profiles(samples, split, reference_time):
    groups = defaultdict(list)
    identities = {}
    for sample, evidence in samples:
        for role, model in sample["profiles"].items():
            identity = {**model, "role": role, "runtime": sample["runtime"], "configuration": sample["configuration"],
                        "role_profiles": sample["profiles"], "suite": sample["suite"], "dataset": split,
                        "provenance": sample["provenance"]}
            ident = digest(identity)
            identities[ident] = identity
            groups[ident].append((sample, evidence))
    result = []
    for ident, pairs in sorted(groups.items()):
        identity = identities[ident]
        role = identity["role"]
        rows = [row for row, _ in pairs]
        strata = defaultdict(list)
        for row in rows:
            strata[row["category"], row["difficulty"]].append(row)
        result.append(sealed({
            "kind": VERSION, "profile_id": ident, "identity": identity, "reference_time": reference_time,
            "last_updated_at": reference_time, "interpretation": "descriptive evidence only",
            "metrics": summarize(rows, role, split),
            "by_task": [{"category": key[0], "difficulty": key[1], "metrics": summarize(group, role, split)}
                        for key, group in sorted(strata.items(), key=lambda item: str(item[0]))],
            "evidence": sorted([{"assignment": row["assignment"], "observation": row["observation"],
                                 "label": row["label"], "provenance": row["provenance"], "receipt": proof,
                                 **({"identity_evidence": row["identity_evidence"]} if "identity_evidence" in row else {})}
                                for row, proof in pairs], key=lambda row: row["assignment"]),
        }))
    return result


def rebuild(database, split, directory, reference_time):
    require(split in (*scope.SPLITS, "production"), "explicit dataset required")
    require(type(reference_time) is int and reference_time >= 0, "explicit profile reference time required")
    runner.private_dir(directory)
    with closing(connect_existing(database, read_only=True)) as conn, conn:
        conn.execute("BEGIN")
        samples = (list(production_samples(conn, reference_time)) if split == "production" else
                   verified_samples(conn, pipeline.destination(database, conn, split), reference_time))
        revisions = profiles(samples, split, reference_time)
    for revision in revisions:
        path = directory / f"{revision['sha256']}.profile.json"
        try:
            runner.publish(path, revision)
        except FileExistsError:
            require(runner.load(path) == revision, "conflicting performance profile revision")
    return revisions


def read(directory, split, revision=None):
    runner.private_dir(directory)
    require(split in (*scope.SPLITS, "production") and (revision is None or is_hash(revision)), "invalid profile view")
    paths = sorted(directory.glob("*.profile.json")) if revision is None else [directory / f"{revision}.profile.json"]
    matches = []
    for path in paths:
        document = runner.load(path)
        verify(document)
        require(document["kind"] == VERSION and path.name == f"{document['sha256']}.profile.json"
                and document["profile_id"] == digest(document["identity"]), "invalid performance profile revision")
        if document["identity"]["dataset"] == split:
            matches.append(document)
    require(revision is None or len(matches) == 1, "profile revision outside requested dataset")
    return matches
