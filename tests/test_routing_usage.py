import json

import pytest

from orch.cli import main
from orch.evidence_archive import Archive
from orch.routing_usage import _acceptance, _attempt, _decision, report
from orch.store import Store


def _db(path):
    store = Store(path)
    run = store.create_run("private prompt", ".", {"_evidence_collection": {
        "source": "s1", "mode": "observational", "uid": "u1"}})
    with store.conn:
        store.conn.execute("UPDATE runs SET status='done', finished_at=20 WHERE id=?", (run,))
        task = store.conn.execute(
            "INSERT INTO tasks(run_id,key,title,prompt,status) VALUES(?,?,?,?,?)",
            (run, "worker", "Worker task", "private task prompt", "done")).lastrowid
        store.conn.execute("""INSERT INTO attempts
            (run_id,task_id,role,agent,backend,model,effort,status,started_at,finished_at,wall_ms,
             input_tokens,output_tokens,cache_read_tokens,cost_usd,exit_code,attempt_no,result_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run, task, "worker", "agent-1", "codex", "requested-model", "low", "ok", 10, 12, 200,
             0, 0, 0, 0, 0, 1, json.dumps({"_execution_facts": {
                 "version": 1,
                 "process": {"started": True, "status": "ok"},
                 "usage": {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0},
                 "identity": {"model": "served-model", "effort": "high", "model_sources": ["codex_turn_completed"], "effort_sources": ["codex_turn_completed"],
                              "model_conflict": False, "effort_conflict": False},
             }})))
        store.conn.execute("""INSERT INTO routing_decisions
            (run_id,task_id,role,sequence_no,created_at,decision_json) VALUES(?,?,?,?,?,?)""",
            (run, task, "worker", 1, 11, json.dumps({
                "router_mode": "rules", "router_version": 1, "recommendation":
                    {"backend": "codex", "model": "requested-model", "effort": "low"},
                "selection": {"profile": {"backend": "codex", "model": "requested-model", "effort": "low"}},
                "reason": "ranked_choice", "abstained": False, "context": {},
                "candidates": [{"profile": {"backend": "codex", "model": "requested-model", "effort": "low"},
                                "eligibility": "eligible", "constraint_evaluation": {"status": "eligible"},
                                "budget_admission": {"status": "admitted"}, "reasons": ["insufficient_history"]}],
            })))
    return store, run


def test_run_report_preserves_zero_and_separates_requested_from_served(tmp_path):
    store, run = _db(tmp_path / "exec.db")
    try:
        data = report(store, run, store_path=tmp_path / "exec.db")
    finally:
        store.close()
    assert data["execution_uid"] == "u1"
    attempt, = data["attempts"]
    assert attempt["requested"] == {"backend": "codex", "model": "requested-model", "effort": "low"}
    assert attempt["provider_served"] == {"backend": "codex", "model": "served-model", "effort": "high"}
    assert attempt["actual_profile"] == attempt["provider_served"]
    assert attempt["input_tokens"] == attempt["cached_input_tokens"] == attempt["output_tokens"] == 0
    assert attempt["timing"] == "measured"
    assert attempt["launcher_termination"] == "unknown"
    decision, = data["decisions"]
    assert decision["baseline_profile"] == attempt["requested"]
    assert decision["alternatives"][0]["admitted"] is True
    assert decision["alternatives"][0]["reasons"] == ["insufficient_history"]
    assert data["by_profile"][0]["profile"] == attempt["provider_served"]
    assert data["by_role"]["worker"]["resources"]["input_tokens"] == {
        "total": 0, "coverage": {"measured": 1, "missing": 0}}
    assert data["independent_acceptance"] == {"functional": None, "integrity": None}


@pytest.mark.parametrize(("retry_reason", "api_cost", "expected_confirmed", "expected_cost"), [
    ("live_context_changed", 0.0000185, None, None),
    ("codex_invocation_context_changed", 0.0000185, None, None),
    (None, 0.0000185, {"backend": "codex", "model": "requested-model", "effort": "low"}, 0.0000185),
    (None, 0, {"backend": "codex", "model": "requested-model", "effort": "low"}, 0),
    (None, None, {"backend": "codex", "model": "requested-model", "effort": "low"}, None),
])
def test_retry_context_failure_invalidates_confirmation_and_cost_but_keeps_usage(
        retry_reason, api_cost, expected_confirmed, expected_cost):
    store, run = _db(":memory:")
    try:
        row = dict(store.attempts(run)[0])
        facts = json.loads(row["result_json"])
        facts["_execution_facts"]["context"] = {"cli_version_probe": "1.2.3"}
        facts["_execution_facts"]["usage"]["status"] = "complete"
        facts["_execution_facts"]["codex_request"] = {
            "authentication": "subscription", "status": "ok", "evidence_level": "request_verified",
            "requested": {"model": "requested-model", "effort": "low"},
            "locally_confirmed": {"model": "requested-model", "effort": "low"},
            "api_equivalent_usd": api_cost,
        }
        row["result_json"] = json.dumps(facts)
        row["retry_reason"] = retry_reason

        attempt = _attempt(row, "subscription")

        assert attempt["requested"] == {"backend": "codex", "model": "requested-model", "effort": "low"}
        assert attempt["locally_confirmed"] == expected_confirmed
        assert attempt["api_equivalent_usd"] == expected_cost
        assert attempt["input_tokens"] == attempt["cached_input_tokens"] == attempt["output_tokens"] == 0
        assert attempt["retry_reason"] == retry_reason
        assert attempt["operational_outcome"] == "ok"
        assert attempt["wall_ms"] == 200 and attempt["timing"] == "measured"
    finally:
        store.close()


def test_routing_usage_cli_is_deterministic_and_missing_run_is_clear(tmp_path, capsys):
    store, run = _db(tmp_path / "exec.db")
    store.close()
    argv = ["--db", str(tmp_path / "exec.db"), "routing", "usage", "--run-id", str(run), "--json"]
    assert main(argv) == 0
    first = capsys.readouterr().out
    assert main(argv) == 0
    assert capsys.readouterr().out == first
    assert main(["--db", str(tmp_path / "exec.db"), "routing", "usage", "--run-id", "999"]) == 2
    assert "run 999 not found" in capsys.readouterr().err


def test_report_does_not_echo_private_prompt_or_paths(tmp_path):
    store, run = _db(tmp_path / "exec.db")
    try:
        encoded = json.dumps(report(store, run, store_path=tmp_path / "exec.db"))
    finally:
        store.close()
    assert "private prompt" not in encoded
    assert "private task prompt" not in encoded
    assert str(tmp_path) not in encoded


def test_independent_acceptance_uses_imported_sealed_identity_without_local_linkage(monkeypatch):
    from orch import evidence_db
    from orch.calibration import digest

    class Cursor:
        def fetchall(self):
            return [object()]

    class Connection:
        def execute(self, sql, params):
            assert "WHERE id=?" in sql
            assert params == (digest(["observational", "s1", "u1"]),)
            return Cursor()

    class EvidenceStore:
        conn = Connection()

    doc = {"id": digest(["observational", "s1", "u1"]), "source": "s1", "uid": "u1",
           "provenance": "observational", "record": None}
    label = {"provenance": "independent_attestation", "result": {
        "verdict": "functional_pass", "functional_tests": True, "integrity": True,
        "available_at": 5, "artifact": "a"}, "sha256": "a" * 64}
    monkeypatch.setattr(evidence_db, "require_schema", lambda _conn: 5)
    monkeypatch.setattr(evidence_db, "_load_observation", lambda _row: doc)
    monkeypatch.setattr(evidence_db, "_labels", lambda _conn, _doc: [label])
    monkeypatch.setattr(evidence_db, "native_link", lambda _store, _doc: 7)
    assert _acceptance(object(), EvidenceStore(), 7, {
        "source": "s1", "mode": "observational", "uid": "u1"}) == {
        "functional": "pass", "integrity": "pass"}


def test_acceptance_rejects_colliding_or_mismatched_sealed_identity(monkeypatch):
    from orch import evidence_db
    from orch.calibration import digest

    class Cursor:
        def fetchall(self):
            return [1]

    class Connection:
        def execute(self, _sql, _params):
            return Cursor()

    class EvidenceStore:
        conn = Connection()

    doc = {"id": digest(["observational", "other-source", "u1"]), "source": "other-source",
           "uid": "u1", "provenance": "observational", "record": None}
    monkeypatch.setattr(evidence_db, "require_schema", lambda _conn: 5)
    monkeypatch.setattr(evidence_db, "_load_observation", lambda _row: doc)
    assert _acceptance(object(), EvidenceStore(), 7, {
        "source": "s1", "mode": "observational", "uid": "u1"}) == {
        "functional": None, "integrity": None}


def test_imported_label_persists_and_binds_by_sealed_identity(tmp_path):
    import time

    from test_evidence_collection import make_archive, registered

    from orch import evidence_collection, evidence_db
    from orch.calibration import digest

    execution, evidence_store = Store(tmp_path / "execution.db"), Store(tmp_path / "evidence.db")
    decoy = Store(tmp_path / "decoy.db")
    archive_path = make_archive(tmp_path)
    try:
        with Archive(archive_path) as archive:
            run = registered(execution, archive)
            marker = json.loads(execution.run(run)["config_json"])["_evidence_collection"]
            doc = evidence_collection.project_run(
                execution, run, marker["source"], marker["mode"], time.time() + 1)
            assert doc is not None
            finished = doc["record"]["finished_at"]
            label = evidence_collection.label_document(doc, {
                "verdict": "functional_pass", "artifact": digest("artifact"),
                "protocol": digest("protocol"), "evidence": digest("evidence"),
                "observed_at": finished + 1, "available_at": finished + 2,
                "functional_tests": True, "integrity": True})
        with evidence_store.conn:
            evidence_db._insert_observation(evidence_store.conn, doc, digest("origin"),
                                            time.time(), None, check_native=False)
            evidence_db._insert_label(evidence_store.conn, label, digest("origin"), time.time())
        saved = evidence_store.conn.execute(
            "SELECT local_run_id FROM evidence_observations WHERE id=?", (doc["id"],)).fetchone()
        assert saved["local_run_id"] is None
        assert _acceptance(execution, evidence_store, run, marker) == {
            "functional": "pass", "integrity": "pass"}
        decoy_run = decoy.create_run("unrelated", ".", {"_evidence_collection": {
            "source": "s2", "mode": marker["mode"], "uid": digest("other-uid")}})
        assert decoy_run == run
        assert _acceptance(decoy, evidence_store, decoy_run, marker) == {
            "functional": None, "integrity": None}
    finally:
        execution.close()
        evidence_store.close()
        decoy.close()


def test_historical_null_and_literal_zero_counters_remain_distinct():
    store, run = _db(":memory:")
    try:
        rows = store.attempts(run)
        with store.conn:
            store.conn.execute("UPDATE attempts SET result_json='{}', input_tokens=NULL, output_tokens=NULL, cache_read_tokens=NULL WHERE id=?",
                               (rows[0]["id"],))
        row = store.attempts(run)[0]
        attempt = _attempt(row)
        assert attempt["input_tokens"] is attempt["cached_input_tokens"] is attempt["output_tokens"] is None
        with store.conn:
            store.conn.execute("UPDATE attempts SET input_tokens=0, output_tokens=0, cache_read_tokens=0 WHERE id=?",
                               (rows[0]["id"],))
        attempt = _attempt(store.attempts(run)[0])
        assert attempt["input_tokens"] == attempt["cached_input_tokens"] == attempt["output_tokens"] == 0
    finally:
        store.close()


def test_unstarted_attempt_is_not_reported_as_usage_or_timing():
    store, run = _db(":memory:")
    try:
        row = store.attempts(run)[0]
        facts = json.loads(row["result_json"])
        facts["_execution_facts"]["process"]["started"] = False
        row = dict(row)
        row["result_json"] = json.dumps(facts)
        attempt = _attempt(row)
        assert attempt["provider_served"] is None
        assert attempt["input_tokens"] is attempt["cached_input_tokens"] is attempt["output_tokens"] is None
        assert attempt["wall_ms"] is None and attempt["timing"] == "missing"
    finally:
        store.close()


@pytest.mark.parametrize(("saved", "outcome", "expected_mode", "proposal", "action"), [
    ({"exploration_live": {"proposal_propensity": "1/5"}},
     {"actual_action_propensity": "4/5"}, "controlled_live", "1/5", "4/5"),
    ({"exploration_shadow": {"proposal": {"proposal_propensity": "1/10"},
                              "actual_action_propensity": None}},
     {}, "shadow", "1/10", None),
])
def test_decision_preserves_exact_exploration_propensities(
        saved, outcome, expected_mode, proposal, action):
    class DecisionStore:
        def routing_decision(self, _decision_id):
            return {"id": 3, "role": "worker", "task_id": 2, "router_mode": "rules",
                    "recommendation": {"backend": "codex", "model": "base", "effort": "low"},
                    "selection": {"profile": {"backend": "codex", "model": "choice", "effort": "high"}},
                    "reason": "ranked", "actual": {"attempt_id": 4, "backend": "codex", "model": "choice",
                                                          "effort": "high", "exploration_outcome": outcome},
                    **saved}

    result = _decision(DecisionStore(), 3, {4: {"process_started": True, "actual_profile": {
        "backend": "codex", "model": "choice", "effort": "high"}}})
    assert result["exploration_mode"] == expected_mode
    assert result["proposal_propensity"] == proposal
    assert result["actual_action_propensity"] == action
    assert result["actual_profile"] == {"backend": "codex", "model": "choice", "effort": "high"}


def test_abstained_decision_has_no_actual_profile():
    class DecisionStore:
        def routing_decision(self, _decision_id):
            return {"id": 3, "role": "worker", "task_id": 2,
                    "recommendation": {"backend": "codex", "model": "base", "effort": "low"},
                    "selection": {"profile": {"backend": "codex", "model": "base", "effort": "low"}},
                    "reason": "baseline_invalid", "abstained": True, "actual": None}

    assert _decision(DecisionStore(), 3, {})["actual_profile"] is None


@pytest.mark.parametrize(("direct", "expected"), [(False, None), (True, "provider-model")])
def test_review_provider_identity_requires_direct_event(direct, expected):
    from orch.execution_facts import KEY, ExecutionFacts

    store, run = _db(":memory:")
    try:
        facts = ExecutionFacts(process_started=True, process_status="ok")
        facts.codex({"type": "turn.started"})
        event = {"type": "turn.completed", "usage": {"input_tokens": 4, "output_tokens": 2,
                                                     "cached_input_tokens": 0}}
        if direct:
            event["model"] = "provider-model"
        facts.codex(event)
        facts.codex_log({"type": "turn_context", "payload": {
            "reasoning_effort": "high", "model": "provider-model" if direct else "requested-model"}})
        with store.conn:
            store.conn.execute("UPDATE attempts SET result_json=?", (json.dumps({
                KEY: facts.record("codex", read_only=False, cli_version="0.174.0", custom_config=False)}),))
        attempt, = report(store, run)["attempts"]
        assert attempt["provider_served"] == (
            {"backend": "codex", "model": expected, "effort": None} if expected else None)
    finally:
        store.close()


@pytest.mark.parametrize("started", [True, False, None])
def test_review_distinguishes_selection_and_actual_start(started):
    store, run = _db(":memory:")
    try:
        row = store.attempts(run)[0]
        facts = json.loads(row["result_json"])
        facts["_execution_facts"]["process"]["started"] = started
        with store.conn:
            store.conn.execute("UPDATE attempts SET result_json=?, routing_decision_id=1", (json.dumps(facts),))
        data = report(store, run)
        decision, = data["decisions"]
        assert (decision["actual_profile"] is not None) is (started is True)
        assert decision["selected_profile"] == {"backend": "codex", "model": "requested-model", "effort": "low"}
        assert decision["process_started"] is started
        assert data["attempts"][0]["process_started"] is started
    finally:
        store.close()


@pytest.mark.parametrize(("auth", "valid"), [("api-key", False), (None, False), ("subscription", True)])
def test_review_confirmation_requires_matching_run_authentication(auth, valid):
    store, run = _db(":memory:")
    try:
        row = store.attempts(run)[0]
        raw = json.loads(row["result_json"])
        facts = raw["_execution_facts"]
        facts.update(context={"cli_version_probe": "0.174.0"}, codex_request={
            "authentication": "subscription", "status": "ok", "evidence_level": "request_verified",
            "requested": {"model": row["model"], "effort": row["effort"]},
            "locally_confirmed": {"model": row["model"], "effort": row["effort"]},
            "api_equivalent_usd": 0.0000185})
        facts["usage"]["status"] = "complete"
        with store.conn:
            store.conn.execute("UPDATE runs SET config_json=?", (json.dumps({"codex_auth": auth}),))
            store.conn.execute("UPDATE attempts SET result_json=?", (json.dumps(raw),))
        attempt, = report(store, run)["attempts"]
        assert (attempt["locally_confirmed"] is not None) is valid
        assert attempt["api_equivalent_usd"] == (0.0000185 if valid else None)
        assert attempt["requested"]["model"] == row["model"] and attempt["input_tokens"] == 0
    finally:
        store.close()


@pytest.mark.parametrize(("usage", "expected"), [
    (None, (None, None, None)),
    ({"status": "partial", "input_tokens": 0, "known_partial_subtotals": {"output_tokens": 2}}, (0, None, 2)),
    ({"status": "ambiguous", "input_tokens": 17}, (None, None, None)),
])
def test_review_inflight_defaults_and_partial_usage(usage, expected):
    store, run = _db(":memory:")
    try:
        row = store.attempts(run)[0]
        attempt_id = store.start_attempt(run, row["task_id"], "worker", "agent-1", "codex")
        if usage is not None:
            facts = {"version": 1, "process": {"started": True, "status": "running"}, "usage": usage}
            with store.conn:
                store.conn.execute("UPDATE attempts SET result_json=? WHERE id=?",
                                   (json.dumps({"_execution_facts": facts}), attempt_id))
        attempt = report(store, run)["attempts"][-1]
        assert tuple(attempt[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens")) == expected
        assert attempt["timing"] == "censored"
    finally:
        store.close()


def test_review_reports_pre_v4_store_without_mutation(tmp_path, capsys):
    from test_schema import unversioned_db

    path = tmp_path / "historical.db"
    unversioned_db(path)
    before = path.read_bytes()
    assert main(["--db", str(path), "routing", "usage", "--run-id", "2", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert len(result["attempts"]) == 3
    assert all(a["routing_decision_id"] is None for a in result["attempts"])
    assert result["decisions"] == [] and path.read_bytes() == before



def test_review_unsupported_store_schema_returns_compatibility_error(tmp_path, capsys):
    path = tmp_path / "future.db"
    store, run = _db(path)
    try:
        with store.conn:
            store.conn.execute("PRAGMA user_version=99")
    finally:
        store.close()
    before = path.read_bytes()
    assert main(["--db", str(path), "routing", "usage", "--run-id", str(run), "--json"]) == 2
    assert "unsupported execution Store schema 99" in capsys.readouterr().err
    assert path.read_bytes() == before

@pytest.mark.parametrize(("cause", "code", "expected"), [
    ("signal", 137, "unknown"), ("signal", -9, "signal"), ("exit", 137, "exit"),
    ("timeout", 124, "unknown"), (None, 124, "unknown"), ("exit", -9, "unknown"),
    ("supervisor_terminated", 3, "unknown"), ("supervisor_terminated", -9, "supervisor_terminated"),
])
def test_usage_termination_needs_consistent_process_evidence(cause, code, expected):
    store, run = _db(":memory:")
    try:
        row = dict(store.attempts(run)[0])
        row["exit_code"] = code
        facts = json.loads(row["result_json"])
        facts["_execution_facts"]["process"].update(
            status="failed", source="monotonic_subprocess_boundary", termination=cause)
        row["result_json"] = json.dumps(facts)
        assert _attempt(row)["launcher_termination"] == expected
    finally:
        store.close()
