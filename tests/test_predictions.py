"""Bundled predictions (the prior from orch_trainer) and the anonymized export."""

import json
from pathlib import Path

import pytest

from orch import predictions
from orch.profiles import AgentProfile
from orch.scheduler import EFFORT_FACTOR, Predictor
from orch.supervisor import Supervisor
from test_scheduler import add_history

FIXTURE = Path(__file__).parent / "data" / "predictions.json"
CODEX_LOW = AgentProfile("codex", "gpt-5-codex", "low")


@pytest.fixture(autouse=True)
def fresh_cache():
    predictions._load.cache_clear()
    predictions._warned.clear()
    yield
    predictions._load.cache_clear()
    predictions._warned.clear()


def bundle(path=FIXTURE):
    b, warning = predictions.load(str(path))
    assert warning is None
    return b


def q(cli="claude", model="opus", effort="low", task_type="bugfix", difficulty="medium"):
    return {"cli": cli, "model": model, "effort": effort, "task_type": task_type,
            "difficulty": difficulty}


def test_lookup_falls_back_from_specific_to_default():
    b = bundle()
    stats, key = b.lookup(q("codex", "gpt-5-codex"))
    assert key["model"] == "gpt-5-codex" and stats["duration_s"]["p50"] == 100
    # a model the trainer never saw: the cli + effort bucket
    stats, key = b.lookup(q("codex", "gpt-9-new"))
    assert key == {"cli": "codex", "effort": "low"} and stats["duration_s"]["p50"] == 150
    # untagged task: null in a key matches only an untagged value; "*" matches anything
    stats, key = b.lookup(q(task_type=None, difficulty=None))
    assert key["task_type"] is None and stats["duration_s"]["p50"] == 50
    stats, _ = b.lookup(q(effort="high", task_type="docs", difficulty="hard"))
    assert stats["duration_s"]["p50"] == 400  # {cli: claude}
    stats, key = b.lookup(q(cli="gemini", model=None, effort=None))
    assert key is None and stats["duration_s"]["p50"] == 360  # the global default


def write(tmp_path, data):
    p = tmp_path / "p.json"
    p.write_text(data if isinstance(data, str) else json.dumps(data))
    return p


def fixture_data(**changes):
    data = json.loads(FIXTURE.read_text())
    data.update(changes)
    return data


@pytest.mark.parametrize("content, reason", [
    (None, "file not found"),
    ("{not json", "unreadable"),
    (fixture_data(format_version=2), "unsupported format_version 2"),
    (fixture_data(min_orch_version="99.0.0"), "needs orch 99.0.0"),
    (fixture_data(buckets=[{"key": {"cli": "claude"}, "n": 1, "pass_rate": 0.5}]),
     "missing 'duration_s'"),
    (fixture_data(buckets=[{"key": {"gpu": "a100"}, "n": 1, "duration_s": {"p50": 1},
                            "pass_rate": 0.5}]), "unknown field 'gpu'"),
    (fixture_data(fallbacks={"buckets": []}), "missing 'default'"),
    (fixture_data(min_orch_version="next"), "unreadable version"),
    (fixture_data(k=-1), "$.k: below 0"),
    ({k: v for k, v in fixture_data().items() if k != "k"}, "missing 'k'"),
])
def test_unusable_file_warns_once_and_uses_hardcoded_priors(tmp_path, store, content, reason):
    path = tmp_path / "missing.json" if content is None else write(tmp_path, content)
    b, warning = predictions.load(str(path))
    assert b is None and reason in warning and "hardcoded priors" in warning
    assert predictions.load(str(path)) == (None, None)  # one warning per process
    p = Predictor(store, bundle=b).predict(AgentProfile("claude"), None, "hard")
    assert p.source == "hardcoded" and p.ms == 15 * 60000


def test_off_means_hardcoded_without_a_warning():
    assert predictions.load("off") == (None, None)


def test_bundled_prior_blends_with_local_history_by_count(store):
    b = bundle()
    pred = Predictor(store, bundle=b)
    p = pred.predict(CODEX_LOW, "bugfix", "medium")
    assert (p.source, p.n, p.ms, p.success, p.quality) == ("bundled", 0, 100_000, 0.9, 0.85)
    # dollars from the local price table x predicted tokens, never the file's cost_usd:
    # (20000 - 10000 cached) * 1.25 + 2000 * 10 + 10000 * 0.125 per million
    assert p.cost == pytest.approx(0.03375) and p.tokens == 32000
    assert pred.predict(AgentProfile("claude", "opus", "low"), "bugfix", "medium").cost is None

    add_history(store, CODEX_LOW, "bugfix", "medium", 5, 40_000, 0.01, quality=0.6)
    for k in (None, 2.5):  # the file's k (10), then the --prior-k override
        p = Predictor(store, bundle=b, k=k).predict(CODEX_LOW, "bugfix", "medium")
        w = 5 / (5 + (k or 10))
        assert (p.source, p.n) == ("blended", 5)
        assert p.ms == pytest.approx(w * 40_000 + (1 - w) * 100_000)
        assert p.success == pytest.approx(w * 1.0 + (1 - w) * 0.9)
        assert p.quality == pytest.approx(w * 0.6 + (1 - w) * 0.85)
        assert p.cost == pytest.approx(w * 0.01 + (1 - w) * 0.03375)
    p = Predictor(store, bundle=b, k=0).predict(CODEX_LOW, "bugfix", "medium")
    assert (p.source, p.ms) == ("local", 40_000)
    # a bucket's own k wins over the top-level one: the opus bucket has k = 2
    opus = AgentProfile("claude", "opus", "low")
    add_history(store, opus, "bugfix", "medium", 6, 20_000, 0.01)
    p = Predictor(store, bundle=b).predict(opus, "bugfix", "medium")
    assert p.ms == pytest.approx(6 / 8 * 20_000 + 2 / 8 * 200_000)


@pytest.mark.parametrize("effort", [None, *EFFORT_FACTOR])
@pytest.mark.parametrize("difficulty", [None, "easy", "medium", "hard", "unheard-of"])
def test_shipped_file_encodes_the_hardcoded_priors(store, effort, difficulty):
    shipped = bundle(predictions.SHIPPED)
    # profiles reject unknown efforts, so every effort orch accepts is covered here
    profile = (AgentProfile("codex", "gpt-5-codex", effort) if effort != "max"
               else AgentProfile("claude", "opus", effort))
    a = Predictor(store, bundle=shipped).predict(profile, "code", difficulty)
    h = Predictor(store).predict(profile, "code", difficulty)
    assert (a.source, h.source) == ("bundled", "hardcoded")
    assert (a.ms, a.tokens, a.cost, a.success, a.quality) == pytest.approx(
        (h.ms, h.tokens, h.cost, h.success, h.quality))


def test_schema_agrees_with_jsonschema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(predictions.SCHEMA_PATHS[1].read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    for path in (FIXTURE, predictions.SHIPPED):
        jsonschema.validate(json.loads(path.read_text()), schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(fixture_data(format_version="1"), schema)


async def test_run_records_the_prior_source(cfg, store, tmp_path):
    cfg.predictions = str(tmp_path / "nope.json")
    sup = Supervisor(cfg, store)
    run_id = await sup.run("x")
    assert sum("nope.json not used (file not found)" in line for line in sup.logs) == 1
    assert json.loads(store.run(run_id)["predictions"]) == {"source": "hardcoded"}
    workers = [a for a in store.attempts(run_id) if a["role"] == "worker"]
    assert workers and all(a["pred_source"] == "hardcoded" for a in workers)
    cfg.predictions = str(FIXTURE)
    run_id = await Supervisor(cfg, store).run("x")
    meta = json.loads(store.run(run_id)["predictions"])
    assert meta["source"] == "bundled" and meta["trainer_commit"] == "fixture"
    assert cfg.scheduler == "shadow"  # the default


# the export
SECRET = "zqx-secret"


async def test_export_has_no_free_text(cfg, store, tmp_path, monkeypatch, capsys):
    from orch.cli import main
    from orch.export import FIELDS

    repo = tmp_path / f"{SECRET}-repo"
    repo.mkdir()
    cfg.cwd = repo
    cfg.checks = [f"echo {SECRET}-check-output"]
    monkeypatch.setenv("FAKE_PLAN", json.dumps({"tasks": [
        {"id": "t1", "title": f"{SECRET} title", "prompt": f"{SECRET} prompt " * 100,
         "files": [f"src/{SECRET}.py"]},
        {"id": "t2", "title": "b", "prompt": "b", "depends_on": ["t1"]}]}))
    run_id = await Supervisor(cfg, store).run(f"{SECRET} goal")
    attempt = next(a for a in store.attempts(run_id) if a["role"] == "worker")
    store.set_human_score(attempt["id"], 0.4, f"{SECRET} human note")
    store.set_rework(attempt["id"], "human", f"{SECRET} rework note")
    store.update_attempt(attempt["id"], files_changed=json.dumps([f"{SECRET}/a.py"]),
                         error=f"{SECRET} error", result_json=json.dumps({"s": SECRET}))
    out = tmp_path / "export.jsonl"
    assert main(["--db", str(cfg.db_path), "export", "--anonymized", "-o", str(out)]) == 0

    text = out.read_text()
    assert SECRET not in text and str(tmp_path) not in text
    rows = [json.loads(line) for line in text.splitlines()]
    assert len(rows) == len(store.attempts(run_id))
    for row in rows:
        assert tuple(row) == FIELDS
        for k, v in row.items():  # strings are short identifiers, never prose
            assert v is None or isinstance(v, (bool, int, float)) or (
                isinstance(v, str) and len(v) <= 64 and " " not in v), (k, v)
    worker = next(r for r in rows if r["attempt_id"] == attempt["id"])
    assert worker["rework"] is True and worker["human_score"] == 0.4
    assert worker["files_changed_bucket"] == "1" and worker["planned_files_bucket"] == "1"
    assert worker["prompt_chars_bucket"] == "500-1999" and worker["checks_run"] == 1
    assert worker["checks_passed"] is True and worker["cost_source"] == "reported"
    assert worker["orch_version"] == "0.1.0" and worker["cli_version"] == "9.8.7"
    assert worker["prompts_hash"] and worker["export_format_version"] == 1

    assert main(["--db", str(cfg.db_path), "export"]) == 2  # --anonymized is required
    assert main(["--db", str(cfg.db_path), "export", "--anonymized"]) == 0
    assert len(capsys.readouterr().out.strip().splitlines()) >= len(rows)


def test_every_predicted_field_has_export_inputs():
    """orch_trainer must be able to learn every field predictions.json can carry; this
    map is the table in docs/trainer-contract.md."""
    from orch.export import FIELDS

    inputs = {
        "key": ["cli", "model", "effort", "task_type", "difficulty"], "n": ["task_id"],
        "k": [], "duration_s": ["duration_ms"], "tokens_in": ["input_tokens"],
        "tokens_out": ["output_tokens"], "tokens_cache_read": ["cache_read_tokens"],
        "tokens_cache_write": ["cache_write_tokens"], "pass_rate": ["accepted", "role"],
        "rework_rate": ["rework", "accepted"],
        "quality": ["human_score", "reviewer_score", "accepted"],
    }
    schema = json.loads(predictions.SCHEMA_PATHS[1].read_text())
    assert set(schema["$defs"]["stats"]["properties"]) == set(inputs)
    assert {c for cols in inputs.values() for c in cols} <= set(FIELDS)
    contract = (predictions.SCHEMA_PATHS[1].parent / "trainer-contract.md").read_text()
    table = contract.split("### Where each predictions field comes from")[1].split("**Never")[0]
    assert all(f"`{field}`" in table for field in inputs)


def test_size_buckets():
    from orch.export import COUNT_EDGES, PROMPT_CHAR_EDGES, size_bucket

    assert [size_bucket(n, COUNT_EDGES) for n in (0, 1, 2, 3, 4, 15, 16, 99)] == \
        ["0", "1", "2-3", "2-3", "4-7", "8-15", "16+", "16+"]
    assert [size_bucket(n, PROMPT_CHAR_EDGES) for n in (10, 500, 7999, 8000)] == \
        ["<500", "500-1999", "2000-7999", "8000+"]
    assert size_bucket(None, COUNT_EDGES) is None
