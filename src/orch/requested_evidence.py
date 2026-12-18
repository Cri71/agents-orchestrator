"""Portable, independently labelled evidence for operational Codex requests."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import registry
from .calibration import canonical, digest
from .execution_facts import KEY, count, identifier, mapping, money

KIND = "orch_requested_profile_evidence_v1"
SHA = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
VERDICTS = {"functional_pass", "functional_failure", "integrity_failure", "unknown"}
STATES = {"completed", "task_failure", "infrastructure_failure", "authentication_failure",
          "admission_abstention", "cancelled", "unknown"}
ROLES = {"planner", "worker", "reviewer"}
USAGE = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")
SCOPES = ("implementation", "registry", "protocol", "environment", "workspace", "permission", "topology", "auth")
INTERRUPTED_PROCESS_STATES = {"timeout", "stalled", "cancelled", "running"}
CONTEXT_CODES = {"account_or_workspace_binding", "credential_state", "executable_identity",
                 "cli_version", "invocation_configuration", "permission_scope",
                 "workspace_scope", "sandbox_launcher", "registry_facts", "managed_configuration"}


def read(path: Path, *, parse_float=None) -> dict:
    limit = 32 * 1024 * 1024
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, "unsupported requested-profile input")
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, "requested-profile input is too large")
    value = json.loads(raw, object_pairs_hook=registry._object, parse_constant=registry._constant,
                       parse_float=parse_float)
    require(isinstance(value, dict), "expected a JSON object")
    return value


def require(condition, message):
    if not condition:
        raise ValueError(message)


def fields(obj, keys, message):
    require(isinstance(obj, dict) and set(obj) == set(keys.split()), message)


def is_hash(value, pattern=SHA):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def number(value):
    return type(value) in (int, float) and 0 <= value <= 10**12 and math.isfinite(value)


def profile(value):
    if value is None:
        return None
    fields(value, "model effort", "invalid requested configuration")
    require(all(identifier(v) is not None for v in value.values()), "invalid requested model or effort")
    return value


def validate_label(label, row):
    fields(label, "observation verdict protocol artifact evidence observed_at available_at functional_tests integrity", "invalid independent label")
    require(label["observation"] == row["id"] and label["verdict"] in VERDICTS,
            "invalid independent verdict attribution")
    require(label["artifact"] == row["artifact"] and label["protocol"] == row["evaluator"],
            "independent verdict does not match the recorded artifact and evaluator")
    tested, integrity, verdict = label["functional_tests"], label["integrity"], label["verdict"]
    require((tested is None or type(tested) is bool) and (integrity is None or type(integrity) is bool),
            "invalid independent test or integrity state")
    if verdict in ("functional_pass", "functional_failure"):
        require(tested is True and integrity is not False, "functional verdict requires executed tests")
    if verdict == "integrity_failure":
        require(tested is not True and integrity is False, "integrity label contradicts test evidence")
    require(all(is_hash(label[k]) for k in ("protocol", "artifact", "evidence")),
            "independent label requires protocol, evaluated artifact and evidence hashes")
    started, finished, available = row["started_at"], row["finished_at"], label["available_at"]
    require(all(number(t) for t in (started, finished, label["observed_at"], available))
            and started <= finished <= label["observed_at"] <= available, "invalid independent label chronology")


def validate_attempt(a):
    fields(a, "id backend role requested confirmed cli_version status invocation_status process_status started "
           "wall_ms timing usage cost_usd "
           "envelope_error accepted reviewer_score reason context_changes", "invalid attempt fields")
    require(identifier(a["id"]) is not None and a["backend"] == "codex" and a["role"] in ROLES,
            "invalid request attempt identity")
    require(identifier(a["status"]) is not None and (a["reason"] is None or identifier(a["reason"]) is not None)
            and isinstance(a["context_changes"], list) and all(x in CONTEXT_CODES for x in a["context_changes"])
            and (a["cli_version"] is None or identifier(a["cli_version"]) is not None), "invalid request metadata")
    profile(a["requested"])
    profile(a["confirmed"])
    require(a["started"] is None or type(a["started"]) is bool, "invalid process state")
    require(all(a[k] is None or identifier(a[k]) for k in ("invocation_status", "process_status")),
            "invalid invocation outcome")
    require(a["invocation_status"] != "ok" or a["started"] is True and a["process_status"] == "ok",
            "successful invocation lacks successful subprocess evidence")
    require(a["confirmed"] is None or (
        a["confirmed"] == a["requested"] and a["invocation_status"] == "ok" and a["cli_version"]
        and not a["context_changes"] and not context_failure(a["reason"])), "contradictory locally confirmed request")
    require(a["timing"] in ("measured", "censored", "unknown")
            and (a["wall_ms"] is None or count(a["wall_ms"]) is not None)
            and (a["timing"] != "measured" or a["wall_ms"] is not None and a["started"] is True
                 and (a["process_status"] or a["status"]) not in INTERRUPTED_PROCESS_STATES), "invalid attempt timing")
    if a["usage"] is not None:
        u = a["usage"]
        fields(u, "status " + " ".join(USAGE), "invalid usage fields")
        require(u["status"] in ("complete", "partial", "missing", "ambiguous")
                and all(u[k] is None or count(u[k]) is not None for k in USAGE), "invalid token usage")
        if u["status"] == "complete":
            i, o, c, w, r = (u[k] for k in USAGE)
            require(a["started"] is True and a["process_status"] == "ok" and None not in (i, o, c)
                    and c + (w or 0) <= i and (r or 0) <= o,
                    "contradictory token usage")
    require(a["cost_usd"] is None or (money(a["cost_usd"]) is not None and a["confirmed"] is not None
                                      and a["usage"] is not None and a["usage"]["status"] == "complete"),
            "invalid or unsupported API-equivalent cost")
    if a["envelope_error"] is not None:
        fields(a["envelope_error"], "input output", "invalid planning envelope error")
        require(all(type(x) is int for x in a["envelope_error"].values()), "invalid planning envelope error")
    require(a["accepted"] is None or type(a["accepted"]) is bool, "invalid attempt acceptance")
    require(a["reviewer_score"] is None or number(a["reviewer_score"]) and a["reviewer_score"] <= 1,
            "invalid reviewer score")


def identity(row):
    return digest([row["provenance"], row["source"], row["unit"]])


def validate_row(row):
    fields(row, "id provenance source unit original_id family case edition evidence strategy scope task "
           "started_at finished_at available_at execution wall_ms timing label artifact evaluator "
           "attempts unresolved_invocations retries abstentions",
           "invalid requested-profile observation")
    require(row["provenance"] in ("controlled", "observational") and is_hash(row["source"])
            and identifier(row["unit"]) and isinstance(row["original_id"], str)
            and all(identifier(part) for part in row["original_id"].split("/"))
            and is_hash(row["evidence"]) and row["id"] == identity(row), "invalid observation provenance")
    require(all(row[k] is None or is_hash(row[k]) for k in ("family", "case", "edition")), "invalid case identity")
    require(row["provenance"] != "controlled" or all(row[k] for k in ("family", "case", "edition", "strategy")),
            "controlled rows require case family, case edition and strategy")
    require(row["provenance"] != "observational" or all(row[k] is None
            for k in ("family", "case", "edition", "strategy")), "observational rows cannot claim a controlled family")
    require(row["strategy"] is None or identifier(row["strategy"]) is not None, "invalid strategy")
    require((row["artifact"] is None and row["evaluator"] is None)
            or all(is_hash(row[k]) for k in ("artifact", "evaluator")), "invalid delivery binding")
    scope = row["scope"]
    fields(scope, " ".join(SCOPES), "invalid request scope")
    require(is_hash(scope["implementation"], COMMIT)
            and all(is_hash(scope[k]) for k in ("registry", "protocol", "environment"))
            and all(identifier(scope[k]) for k in ("workspace", "permission", "topology"))
            and scope["auth"] in ("subscription", "api-key"), "invalid request scope")
    fields(row["task"], "type size difficulty", "invalid task dimensions")
    require(all(v is None or identifier(v) is not None for v in row["task"].values()), "invalid task dimension")
    start, end, available = (row[k] for k in ("started_at", "finished_at", "available_at"))
    require(all(number(t) for t in (start, available)) and start <= available
            and (end is None or number(end) and start <= end <= available)
            and row["execution"] in STATES, "invalid observation chronology or state")
    require(row["timing"] in ("measured", "censored", "unknown")
            and (row["wall_ms"] is None or count(row["wall_ms"]) is not None)
            and (row["timing"] != "measured" or end is not None and row["wall_ms"] is not None
                 and row["execution"] != "cancelled"),
            "invalid wall timing")
    require(all(row[k] is None or count(row[k]) is not None for k in ("retries", "abstentions")),
            "invalid retry or abstention count")
    require(count(row["unresolved_invocations"]) is not None, "invalid unresolved invocation count")
    if row["label"] is not None:
        validate_label(row["label"], row)
    require(isinstance(row["attempts"], list), "attempts must be an array")
    for a in row["attempts"]:
        validate_attempt(a)
    require(len({a["id"] for a in row["attempts"]}) == len(row["attempts"]), "duplicate request attempt")
    return row


def artifact(rows):
    by_id, source_units = {}, {}
    for row in rows:
        validate_row(row)
        original = (row["provenance"], row["source"], row["original_id"])
        require(source_units.setdefault(original, row["id"]) == row["id"], "duplicate source run identity")
        old = by_id.get(row["id"])
        if old is not None:
            # The same immutable observation can acquire one independent verdict.
            keys = set(row) - {"label", "available_at"}
            require(all(old[k] == row[k] for k in keys), "conflicting duplicate observation")
            require(old["label"] is None or row["label"] is None or old["label"] == row["label"],
                    "contradictory independent labels")
            row = {**old, "label": old["label"] or row["label"],
                   "available_at": min(old["available_at"], row["available_at"])}
        by_id[row["id"]] = row
    data = {"kind": KIND, "rows": sorted(by_id.values(), key=lambda r: r["id"])}
    return {**data, "sha256": digest(data)}


def validate_artifact(doc):
    fields(doc, "kind rows sha256", "invalid requested-profile artifact")
    require(doc["kind"] == KIND and isinstance(doc["rows"], list) and artifact(doc["rows"]) == doc,
            "requested-profile artifact digest or rows are invalid")
    from .evidence_scope import legacy_benchmark
    require(all(not legacy_benchmark(row["source"], uid=row["original_id"].rsplit("/", 1)[-1],
                                     observation=row["id"]) for row in doc["rows"]),
            "legacy benchmark evidence cannot enter a requested-profile artifact")
    return doc


def load(path):
    return validate_artifact(read(path))


def save(path, data):
    payload = canonical(data) + b"\n"
    with NamedTemporaryFile(dir=path.parent, prefix=".orch-requested-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                require(read(path) == data, "destination already contains different evidence")
        finally:
            temporary.unlink()


def attempt(source, process, usage, *, id_, evidence, invocation_status, envelope=None, accepted=None):
    status = source["status"]
    started, wall, subprocess_status = (process.get(k) for k in ("started", "wall_ms", "status"))
    timing = ("censored" if (subprocess_status or status) in INTERRUPTED_PROCESS_STATES else
              "measured" if started is True and wall is not None else "unknown")
    provider = source.get("provider_observed")
    require(provider is None or isinstance(provider, dict) and set(provider) <= {"model", "version", "effort"}
            and all(v is None for v in provider.values()), "provider identity is outside this contract")
    confirmed = profile(source.get("locally_confirmed"))
    require(confirmed is None or evidence == "request_verified", "local confirmation lacks request evidence")
    return {
        "id": str(id_), "backend": "codex", "role": source["role"],
        "requested": profile(source.get("requested")),
        "confirmed": confirmed,
        "cli_version": source.get("cli_version"), "status": status, "started": started, "wall_ms": wall,
        "invocation_status": invocation_status, "process_status": subprocess_status,
        "timing": timing, "usage": ({"status": usage.get("status"), **{k: usage.get(k) for k in USAGE}}
                                    if usage else None),
        "cost_usd": source.get("api_equivalent_usd"), "envelope_error": envelope,
        "accepted": accepted, "reviewer_score": source.get("reviewer_score"),
        "reason": source.get("retry_reason"), "context_changes": source.get("context_changes", []),
    }


def context_failure(reason):
    return (reason or "").startswith(("codex_", "live_context_changed"))


def terminal_success(a):
    return a["status"] == "ok" and a["confirmed"] is not None and a["reason"] is None


def execution(status, abstentions, terminal_attempts, *, success, completed, cli_exit=None):
    reasons = [status]
    for a in terminal_attempts:
        reasons.extend((a["status"], a["reason"] or ""))
    if status == "cancelled" or cli_exit == 130:
        return "cancelled"
    if any("authentication" in r or "subscription_login" in r for r in reasons):
        return "authentication_failure"
    if abstentions:
        return "admission_abstention"
    if cli_exit not in (None, 0) or any(context_failure(r) or r == "required_review_failed" for r in reasons):
        return "infrastructure_failure"
    if "cancelled" in reasons:
        return "cancelled"
    if any(a["role"] == "reviewer" and not terminal_success(a) for a in terminal_attempts):
        return "infrastructure_failure"
    if status in success:
        return "completed" if completed and all(terminal_success(a) for a in terminal_attempts) else (
            "infrastructure_failure")
    return "task_failure" if status == "failed" else "unknown"


def controlled_execution(cell, arm, attempts):
    # Phase 7A records a single Worker task. Its legacy export retained
    # final attempt and subprocess states, without acceptance links.
    terminal = {a["role"]: a for a in attempts}
    workers = cell.get("tasks") or []
    reviewer = mapping(cell.get("review"))
    complete = (cell["launch_attempts"] == cell["invocations"] and "worker" in terminal and (arm == "D" or (
        len(workers) == 1 and workers[0]["status"] == "done" and "reviewer" in terminal
        and reviewer.get("mandatory_failure") is not True)))
    return execution("cancelled" if cell.get("cancelled") else cell["status"],
                     cell.get("abstentions"), [a for role, a in terminal.items()
                                              if role != "planner" or "worker" not in terminal],
                     success=("ok", "done"), completed=complete, cli_exit=cell.get("cli_exit"))


def pilot_verdict(acceptance):
    if acceptance is None:
        return None
    status, passed = acceptance["status"], acceptance["passed"]
    known = {"passed": ("functional_pass", True, True, 0),
             "tests_failed": ("functional_failure", False, True, 1),
             "deliverable_integrity_failed": ("integrity_failure", False, False, None)}
    if status not in known:
        require(status in ("inconclusive", "checker_unavailable") and passed is None, "contradictory acceptance")
        return "unknown"
    verdict, expected, integrity, exit_code = known[status]
    require(passed is expected and acceptance["integrity"] is integrity
            and acceptance["exit_code"] == exit_code, "contradictory acceptance verdict")
    tests = acceptance["tests"]
    require(isinstance(tests, dict) and (status != "passed" or tests and all(v == "ok" for v in tests.values()))
            and (status != "tests_failed" or any(v in ("FAIL", "ERROR") for v in tests.values()))
            and (status != "deliverable_integrity_failed" or not tests), "contradictory independent test results")
    return verdict


def ingest_pilot(doc, plan, snapshot, available):
    """Adapt the Phase 7A controlled report without creating historical Store rows."""
    plan_digest = digest_document(plan)
    require(doc["evidence_kind"] == "controlled_phase7a_pilot" and doc["plan_sha256"] == plan_digest
            and doc["order_seed"] == plan["order_seed"] and snapshot.content_hash == plan["registry_hash"],
            "controlled report, frozen plan and Registry do not match")
    schedule = plan["scheduled_order"]
    require(isinstance(doc["cells"], list) and len(schedule) == len(doc["cells"]),
            "controlled report must retain every scheduled cell")
    protocols = {k: plan[k] for k in ("protocol", "rules", "rules_planner", "rules_reviewer", "arms",
                                       "input_envelope_tokens", "output_envelope_tokens", "timeout_seconds",
                                       "stall_timeout_seconds", "acceptance_sha256")}
    listed = {(m["model_id"], effort) for m in snapshot.as_dict()["models"]
              if m["provider"] == "openai" and m.get("published", {}).get("codex_cli_listed")
              for effort in m["published"].get("codex_cli_efforts") or ()}
    rows, families = [], {}
    require(len({tuple(s) for s in schedule}) == len(schedule), "duplicate pilot assignment")
    for index, (cell, scheduled) in enumerate(zip(doc["cells"], schedule), 1):
        task, arm = scheduled
        require([cell["task"], cell["arm"]] == [task, arm] and count(cell["position"]) == index,
                "controlled cell does not match its scheduled position")
        require(families.setdefault(task, cell["case_family"]) == cell["case_family"],
                "controlled case family differs across arms")
        require(cell["task_spec_sha256"] == plan["goal_hashes"][task]
                and cell["initial_commit"] == plan["seed_commit"]
                and cell["implementation_commit"] == plan["implementation_commit"]
                and cell["acceptance_sha256"] == plan["acceptance_sha256"]
                and cell["registry_hash"] == snapshot.content_hash, "controlled cell scope differs from plan")
        attempts = [attempt(a, mapping(a.get("process")), a.get("usage"), id_=a.get("id", i),
                            evidence=a.get("evidence_level"), envelope=a.get("planning_envelope_error_tokens"),
                            # The legacy export can establish an unchanged successful attempt.
                            # A later failed check requires a separately recorded invocation outcome.
                            invocation_status=a.get("invocation_status", "ok" if a["status"] == "ok" else None))
                    for i, a in enumerate(cell.get("attempts", []), 1)]
        for a in attempts:
            req, role = a["requested"], a["role"]
            possible = plan["arms"][arm] if role == "worker" else [] if arm == "D" else [plan[f"rules_{role}"]]
            require(req is not None and (req["model"], req["effort"]) in listed
                    and f"codex:{req['model']}:{req['effort']}" in possible
                    and (not a["confirmed"] or a["cli_version"] == plan["expected_codex_cli_version"]),
                    "controlled request differs from frozen profiles")
        started_calls = sum(a["started"] is True for a in attempts)
        launches = count(cell["launch_attempts"])
        require(started_calls == count(cell["invocations"]) and launches is not None and launches >= started_calls,
                "controlled invocation count does not match attempts")
        totals = cell.get("tokens", {})
        if totals.get("complete"):
            launched = [a for a in attempts if a["started"]]
            require(launches == started_calls and not any(a["started"] is None for a in attempts)
                    and all(a["usage"] is not None and a["usage"]["status"] == "complete" for a in launched)
                    and all(totals[k] == sum(a["usage"][u] for a in launched) for k, u in (
                        ("input", "input_tokens"), ("output", "output_tokens"), ("cache_read", "cache_read_tokens")))
                    and totals["total"] == totals["input"] + totals["output"]
                    and totals["uncached_input"] == totals["input"] - totals["cache_read"]
                    - sum(a["usage"]["cache_write_tokens"] or 0 for a in launched), "controlled usage totals disagree")
        if cell.get("cost_complete"):
            costs = [money(a["cost_usd"]) for a in attempts if a["started"]]
            require(launches == started_calls and None not in costs and sum(costs) == money(cell["api_equivalent_usd"]),
                    "controlled cost total disagrees")
        if cell["status"] == "unstarted":
            require(not attempts and not cell.get("acceptance"), "unstarted cell has execution evidence")
            continue
        spec = cell["task_spec_sha256"]
        started = cell.get("started_at", cell.get("started"))
        wall = cell.get("wall_ms")
        require(number(started), "started cell needs an evidence timestamp")
        require(wall is None or count(wall) is not None, "invalid controlled wall duration")
        finished = started + wall / 1000 if wall is not None else None
        ev = cell.get("acceptance")
        verdict = pilot_verdict(ev)
        cell_available = cell.get("available_at", available)
        label_available = cell.get("acceptance_available_at", cell_available)
        require(all(number(t) and t <= available for t in (cell_available, label_available)),
                "cell availability exceeds the reviewed source availability")
        diff = cell.get("diff")
        delivered = digest(diff) if isinstance(diff, dict) else None
        label = None if verdict is None else {
            "verdict": verdict, "protocol": plan["acceptance_sha256"],
            "artifact": delivered, "evidence": digest(ev),
            "observed_at": finished + ev.get("wall_ms", 0) / 1000, "available_at": label_available,
            "functional_tests": None if verdict == "unknown" else verdict != "integrity_failure",
            "integrity": ev["integrity"],
        }
        require(cell["topology"] == ("solo" if arm == "D" else "fanout"), "controlled topology differs from plan")
        for key, expected in (("authentication", plan["auth"]), ("workspace", plan["workspace"]),
                              ("permission_profile", plan["permission_profile"])):
            require(cell.get(key) in (expected, None) and (not attempts or cell.get(key) == expected),
                    "controlled invocation scope differs from plan")
        tags = cell.get("tasks") or []
        outcome = controlled_execution(cell, arm, attempts)
        row = {
            "provenance": "controlled", "source": plan_digest, "unit": str(index),
            "original_id": cell.get("run_identity") or f"position-{index}",
            "family": digest(cell["case_family"]), "case": spec,
            "edition": digest([spec, plan["seed_commit"]]), "evidence": digest(cell), "strategy": arm,
            "scope": {"implementation": plan["implementation_commit"], "registry": snapshot.content_hash,
                      "protocol": digest(protocols), "environment": digest([plan_digest, plan["codex_binary_sha256"]]),
                      "workspace": plan["workspace"], "permission": plan["permission_profile"],
                      "topology": cell["topology"], "auth": plan["auth"]},
            "task": {k: tags[0].get(k) if len(tags) == 1 else None for k in ("type", "size", "difficulty")},
            "started_at": started, "finished_at": finished, "available_at": cell_available,
            "execution": outcome,
            "wall_ms": wall, "timing": ("censored" if outcome == "cancelled" else
                                       "measured" if wall is not None else "unknown"),
            "label": label, "artifact": delivered, "evaluator": plan["acceptance_sha256"] if delivered else None,
            "attempts": attempts, "unresolved_invocations": launches - started_calls,
            "abstentions": cell.get("abstentions"),
            "retries": ((cell["worker_retries"] + cell["planner_retries"])
                        if cell.get("worker_retries") is not None and cell.get("planner_retries") is not None else None),
        }
        row["id"] = identity(row)
        if label is not None:
            label["observation"] = row["id"]
        rows.append(row)
    return artifact(rows)


def digest_document(plan):
    # The Phase 7A manifest was sealed as sorted, indented JSON with a newline.
    payload = (json.dumps(plan, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    return hashlib.sha256(payload).hexdigest()


def execution_protocol(run, cfg):
    """Hash execution settings without per-run identities or private telemetry."""
    return digest({"prompts": run["prompts_hash"], "prior": run["predictions"], "run_configuration": {
        k: v for k, v in cfg.items()
        if k not in ("cwd", "db_path", "registry_path", "bench_id") and not k.startswith("_")
    }})


def capture(store, run_id, source, implementation, environment, available, *, deliverable=None, evaluator=None, _legacy_projection=False):
    """Read one real run with its pinned Registry and Codex request facts."""
    from .store import EXECUTION_SCHEMA_VERSIONS

    require(store.schema_version() in EXECUTION_SCHEMA_VERSIONS, "capture requires the current Store schema")
    owns_snapshot = not store.conn.in_transaction
    if owns_snapshot:
        store.conn.execute("BEGIN")
    try:
        run = store.run(run_id)
        require(run is not None and run["finished_at"] is not None, "capture requires a finalized run")
        cfg = mapping(json.loads(run["config_json"] or "{}"))
        from .evidence_scope import legacy_benchmark
        marker = mapping(cfg.get("_evidence_collection"))
        require("benchmark" not in marker and (_legacy_projection or not legacy_benchmark(
            marker.get("source"), uid=marker.get("uid"))),
                "benchmark observations require the benchmark evidence reader")
        require(run["bench_id"] is None, "controlled observations require the benchmark adapter")
        require(cfg.get("router") == "rules" and cfg.get("codex_auth") in ("subscription", "api-key"),
                "capture requires a Codex Rules run")
        require(run["orch_commit"] in (None, implementation), "run implementation differs from supplied identity")
        snapshot = store.conn.execute("SELECT content_hash,payload_json FROM model_registry_snapshots WHERE id=?",
                                      (run["registry_snapshot_id"],)).fetchone()
        require(snapshot is not None, "run has no pinned Registry")
        require(registry.parse(json.loads(snapshot["payload_json"])).content_hash == snapshot["content_hash"],
                "invalid pinned Registry")
        tasks = store.tasks(run_id)
        accepted = {row["accepted_attempt_id"] for row in tasks if row["accepted_attempt_id"] is not None}
        attempts, workers, special = [], {}, {}
        for row in store.attempts(run_id):
            require(row["backend"] == "codex", "mixed backends require a separate evidence scope")
            facts = mapping(mapping(json.loads(row["result_json"] or "{}")).get(KEY))
            request = mapping(facts.get("codex_request"))
            requested = {"model": row["model"], "effort": row["effort"]}
            require(not request or (request.get("authentication") == cfg["codex_auth"]
                                    and request.get("requested") == requested),
                    "stored request differs from execution authentication or profile")
            usage = mapping(facts.get("usage"))
            envelope = None
            if usage.get("status") == "complete" and all(
                    count(cfg.get(f"codex_{k}_tokens")) is not None for k in ("input", "output")):
                envelope = {k: usage[f"{k}_tokens"] - cfg[f"codex_{k}_tokens"] for k in ("input", "output")}
            normalized = attempt({**request, "role": row["role"], "status": row["status"],
                                     "requested": requested,
                                     "cli_version": mapping(facts.get("context")).get("cli_version_probe"),
                                     "retry_reason": identifier(row["retry_reason"]),
                                     "reviewer_score": row["reviewer_score"]},
                                    mapping(facts.get("process")), usage, id_=row["id"],
                                    evidence=request.get("evidence_level"), envelope=envelope,
                                    invocation_status=request.get("status"),
                                    accepted=(row["id"] in accepted) if row["role"] == "worker" else None)
            attempts.append(normalized)
            if row["role"] == "worker":
                workers[row["task_id"]] = normalized
            else:
                special[row["role"]] = normalized
        abstentions = len(store.routing_abstentions(run_id))
    finally:
        if owns_snapshot:
            store.conn.rollback()
    # Store attempts are in ID order. Only the latest attempt of each
    # task can explain unresolved execution failure.
    terminal = list(workers.values())
    if "reviewer" in special:
        terminal.append(special["reviewer"])
    elif not terminal and "planner" in special:
        terminal.append(special["planner"])
    completed = (cfg.get("_execution_boundary_complete") is True and bool(tasks)
                 and not run["budget_stop"] and workers.keys() == {t["id"] for t in tasks}
                 and all(t["status"] == "done" and workers[t["id"]]["id"] == str(t["accepted_attempt_id"])
                         for t in tasks)
                 and (not cfg.get("review") or ("reviewer" in special and cfg.get("_review_finished_at") is not None)))
    protocol = execution_protocol(run, cfg)
    outcome = execution(run["status"], abstentions, terminal, success=("done",), completed=completed)
    row = {
        "provenance": "observational", "source": source, "unit": str(run_id), "original_id": str(run_id),
        "family": None, "case": None, "edition": None, "strategy": None,
        "scope": {"implementation": implementation, "registry": snapshot["content_hash"], "protocol": protocol,
                  "environment": environment, "workspace": run["workspace"], "permission": run["permission_profile"],
                  "topology": run["topology"] or cfg.get("topology"), "auth": cfg["codex_auth"]},
        "task": {k: tasks[0][k] if len(tasks) == 1 else None for k in ("type", "size", "difficulty")},
        "started_at": run["created_at"], "finished_at": run["finished_at"], "available_at": available,
        "execution": outcome,
        "wall_ms": round((run["finished_at"] - run["created_at"]) * 1000),
        "timing": "censored" if outcome == "cancelled" else "measured", "label": None, "attempts": attempts,
        "retries": sum(max(0, task["attempts"] - 1) for task in tasks)
        + max(0, sum(a["role"] == "planner" for a in attempts) - 1),
        "abstentions": abstentions, "unresolved_invocations": 0, "artifact": deliverable, "evaluator": evaluator,
    }
    return artifact([{**row, "id": identity(row), "evidence": digest({k: v for k, v in row.items() if k != "available_at"})}])


def attach(doc, observation, label):
    rows = doc["rows"]
    require(any(r["id"] == observation for r in rows), "independent label does not reference an observation")
    for row in rows:
        if row["id"] == observation:
            require(row["label"] is None or row["label"] == label, "contradictory independent labels")
    return artifact([{**r, "label": label} if r["id"] == observation else r for r in rows])
