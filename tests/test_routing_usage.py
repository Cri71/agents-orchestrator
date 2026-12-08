import json

import pytest

from orch.cli import main
from orch.routing_usage import _acceptance, _decision, report
from orch.store import Store


def _db(path):
    store = Store(path)
    run = store.create_run("private prompt", ".", {"_evidence_collection": {"source": "s1", "uid": "u1"}})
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
                 "identity": {"model": "served-model", "effort": "high", "model_sources": ["codex_rollout"],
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
    decision, = data["decisions"]
    assert decision["baseline_profile"] == attempt["requested"]
    assert decision["alternatives"][0]["admitted"] is True
    assert decision["alternatives"][0]["reasons"] == ["insufficient_history"]
    assert data["by_profile"][0]["profile"] == attempt["provider_served"]
    assert data["by_role"]["worker"]["resources"]["input_tokens"] == {
        "total": 0, "coverage": {"measured": 1, "missing": 0}}
    assert data["independent_acceptance"] == {"functional": None, "integrity": None}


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


def test_independent_acceptance_uses_separate_functional_and_integrity_verdicts(monkeypatch):
    from orch import evidence_db

    class Cursor:
        def fetchall(self):
            return [object()]

    class Connection:
        def execute(self, _sql, _params):
            return Cursor()

    class EvidenceStore:
        conn = Connection()

    doc = {"source": "s1", "uid": "u1", "provenance": "observational"}
    label = {"provenance": "independent_attestation", "result": {
        "verdict": "functional_pass", "functional_tests": True, "integrity": True,
        "available_at": 5, "artifact": "a"}}
    monkeypatch.setattr(evidence_db, "require_schema", lambda _conn: 5)
    monkeypatch.setattr(evidence_db, "_load_observation", lambda _row: doc)
    monkeypatch.setattr(evidence_db, "_labels", lambda _conn, _doc: [label])
    monkeypatch.setattr(evidence_db, "native_link", lambda _store, _doc: 7)
    assert _acceptance(object(), EvidenceStore(), 7, {"source": "s1", "uid": "u1"}) == {
        "functional": "pass", "integrity": "pass"}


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

    result = _decision(DecisionStore(), 3)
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

    assert _decision(DecisionStore(), 3)["actual_profile"] is None
