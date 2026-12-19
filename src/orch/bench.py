"""`orch bench`: run a fixed suite of cases under several configs and grade the results.

A suite is a directory of TOML files, one per case (see docs/specs/roadmap.md, Part 1).
Each (case, config, repeat) is a normal orch run in a throwaway clone at the case's
commit, tagged with the bench id. Grading, in order: hidden checks, `must_not` rules that
code can check, then one grader call for the rubric and the prose rules."""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import re
import shutil
import statistics
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from . import cache, gitutil
from .agents import AgentResult, UsageLimitError, make_backend, run_agent, usage_limit_error
from .checks import run_check
from .config import TOPOLOGIES, Config
from .execution_facts import encode
from .modes import MODES
from .prices import estimate_cost, execution_rate_basis, load_prices
from .profiles import AgentProfile, parse_spec
from .prompt_files import prompts_hash, render
from .store import Store
from .supervisor import Supervisor

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

# a case passes when every hidden check passes, no must_not rule is broken and at least
# this fraction of the rubric lines pass
PASS_THRESHOLD = 0.8
GRADES_TAG = "GRADES:"
# benches.cohort: benches in one cohort compare directly. 'through-round-d' (set by the v2
# migration) is every bench before the planner's size tag changed the prompts
BENCH_COHORT = "post-round-d"


@dataclass
class Case:
    id: str
    prompt: str
    repo: str
    commit: str
    dir: Path  # the suite directory; hidden_files and a relative repo resolve against it
    type: str | None = None
    difficulty: str | None = None
    checks: list[str] = field(default_factory=list)
    hidden_files: list[str] = field(default_factory=list)
    rubric: list[str] = field(default_factory=list)
    must_not: list[dict] = field(default_factory=list)
    expect_skills: list[str] = field(default_factory=list)
    # the real change this case was made from: must not be reachable from the clone
    fix_commit: str | None = None
    # the reference solution for `orch bench verify`, a patch in the suite directory;
    # without one, verify checks out fix_commit
    reference_patch: str | None = None
    # what was graded, so a result says which version of the case it came from: the case
    # file (prompt, rubric, rules, checks) and the hidden files the checks run
    case_hash: str | None = None
    hidden_hash: str | None = None

    def repo_source(self) -> str:
        if "://" in self.repo or self.repo.startswith("git@"):
            return self.repo
        return str((self.dir / self.repo).resolve())


def load_case(path: Path) -> Case:
    data = tomllib.loads(path.read_text())
    missing = [k for k in ("id", "prompt", "repo", "commit") if not data.get(k)]
    if missing:
        raise ValueError(f"{path.name}: missing {', '.join(missing)}")
    for key in ("commit", "fix_commit"):
        if data.get(key) and not re.fullmatch(r"[0-9a-f]{40}", data[key]):
            raise ValueError(f"{path.name}: {key} must be a full 40-character commit id "
                             "(the clone fetches exactly that commit)")
    for rule in data.get("must_not", []):
        if not isinstance(rule, dict) or not (RULE_KINDS & rule.keys()):
            raise ValueError(f"{path.name}: each must_not rule needs one of "
                             f"{', '.join(sorted(RULE_KINDS))}")
    known = Case.__dataclass_fields__.keys() - {"dir", "case_hash", "hidden_hash"}
    case = Case(dir=path.parent, **{k: v for k, v in data.items() if k in known})
    case.case_hash = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    case.hidden_hash = hidden_files_hash(path.parent, case.hidden_files)
    return case


def hidden_files_hash(suite_dir: Path, rels: list[str]) -> str | None:
    """sha256 over the hidden files, by path; None when the case has none. A missing file
    hashes as empty, so verify (not this) reports it."""
    if not rels:
        return None
    h = hashlib.sha256()
    for rel in sorted(rels):
        p = suite_dir / rel
        h.update(rel.encode() + b"\0" + (p.read_bytes() if p.is_file() else b"") + b"\0")
    return h.hexdigest()[:16]


def resolve_suite(name: str, root: Path | None = None) -> Path:
    for cand in (Path(name), (root or Path.cwd()) / "bench" / name):
        if cand.is_dir():
            return cand.resolve()
    raise ValueError(f"no suite {name!r} (looked for a directory {name} and bench/{name})")


def load_suite(suite_dir: Path) -> list[Case]:
    cases = [load_case(p) for p in sorted(suite_dir.glob("*.toml"))]
    if not cases:
        raise ValueError(f"suite {suite_dir} has no *.toml cases")
    ids = [c.id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("case ids must be unique within a suite")
    return cases


@dataclass
class BenchConfig:
    name: str
    topology: str
    profiles: list[AgentProfile]
    mode: str | None = None  # None: the bench's base mode
    scheduler: str | None = None  # None: the bench's base scheduler (shadow unless set)


# bench-only topology: a fanout run whose tasks the live critical-path scheduler dispatches
# (per task, the slot with the lowest expected cost + lam * minutes added to the critical
# path), instead of first fit
FANOUT_LIVE = "fanout+live"

# bench-only topology: a solo run whose one agent the predictor picks from the listed
# profiles, by the mode's rule (Scheduler.pick_solo), from history before this bench
ROUTE = "route"


def parse_config(text: str) -> BenchConfig:
    """`topology[@mode]:spec[,spec...]`, e.g. `solo:claude:opus`, `fanout:claude:sonnet*4`
    or `fanout@low:claude*3`; `route:claude::medium|codex::medium` (`|` or `,`) for a solo
    run on the predictor's pick; `fanout+live:...` for a fanout run the live scheduler
    dispatches."""
    head, _, specs = text.partition(":")
    topology, _, mode = head.partition("@")
    allowed = (*TOPOLOGIES, ROUTE, FANOUT_LIVE)
    if topology not in allowed:
        raise ValueError(f"config {text!r} must start with one of {allowed}")
    scheduler = None
    if topology == FANOUT_LIVE:
        topology, scheduler = "fanout", "live"
    if mode and mode not in MODES:
        raise ValueError(f"config {text!r}: mode must be one of {tuple(MODES)}")
    sep = "|" if topology == ROUTE else ","
    profiles = [p for spec in (specs or "claude").replace(sep, ",").split(",")
                for p in parse_spec(spec)]
    if topology == ROUTE and len(set(profiles)) < 2:
        raise ValueError(f"config {text!r}: route needs at least two different profiles")
    if topology not in ("solo", ROUTE) and len(profiles) > 10:
        raise ValueError(f"config {text!r} has more than 10 agents")
    return BenchConfig(text, topology, profiles, mode or None, scheduler)


def grader_prompt(goal: str, rubric: list[str], rules: list[str], diff: str,
                  reply: str = "") -> str:
    lines = lambda prefix, items: "\n".join(f"{prefix}{i}: {t}" for i, t in enumerate(items, 1))
    return render(
        "grader", goal=goal, rubric=lines("R", rubric) or "(none)", rules=lines("N", rules) or "(none)",
        diff=diff or "(no changes)", reply=reply.strip() or "(none)")


def parse_grades(text: str, ids: list[str]) -> dict[str, dict] | None:
    """{id: {"pass": bool, "reason": str}} from the grader's GRADES line; None if absent
    or not JSON. An id the grader left out counts as failed."""
    idx = text.rfind(GRADES_TAG)
    if idx == -1:
        return None
    payload = text[idx + len(GRADES_TAG):].strip().removesuffix("```").strip()
    try:
        raw = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    out = {}
    for i in ids:
        v = raw.get(i)
        if isinstance(v, dict):
            out[i] = {"pass": v.get("pass") is True, "reason": str(v.get("reason") or "")}
        elif isinstance(v, bool):
            out[i] = {"pass": v, "reason": ""}
        else:
            out[i] = {"pass": False, "reason": "not graded"}
    return out


RULE_KINDS = {"paths_modified", "tests_kept", "text"}


def setup_clone(case: Case, dest: Path) -> None:
    """A clone holding only the history up to case.commit: no later commits, branches,
    tags, remote or reflog that could reach the reference fix. Raises when the fix is
    reachable anyway."""
    dest.mkdir(parents=True)
    gitutil.git(dest, "init", "--quiet")
    gitutil.git(dest, "fetch", "--quiet", "--no-tags", case.repo_source(), case.commit)
    gitutil.git(dest, "checkout", "--quiet", "-b", "bench", case.commit)
    (dest / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
    refs = gitutil.git(dest, "for-each-ref", "--format=%(refname)").split()
    if refs != ["refs/heads/bench"]:
        raise RuntimeError(f"{case.id}: clone has extra refs {refs}")
    if case.fix_commit and gitutil.git_ok(dest, "cat-file", "-e", case.fix_commit):
        raise RuntimeError(f"{case.id}: the fix commit {case.fix_commit[:12]} is reachable "
                           "from the clone; the agent could read the answer")


def check_path_rule(rule: dict, changed: list[tuple[str, str]]) -> str | None:
    """The reason a `paths_modified` rule is broken, or None. Globs use fnmatch, so `*`
    also matches `/`; `allow_added = true` lets new files match."""
    pattern = rule["paths_modified"]
    hits = [p for status, p in changed if fnmatch.fnmatch(p, pattern)
            and not (status == "A" and rule.get("allow_added"))]
    return f"modified {', '.join(hits[:5])}" if hits else None


async def run_hidden_checks(case: Case, clone: Path, timeout: float) -> list:
    """The case's checks, with the hidden files present only while they run."""
    saved: dict[Path, bytes | None] = {}
    for rel in case.hidden_files:
        dest = clone / rel
        saved[dest] = dest.read_bytes() if dest.exists() else None
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(case.dir / rel, dest)
    try:
        return [await run_check(c, clone, timeout) for c in case.checks]
    finally:
        for dest, old in saved.items():
            if old is None:
                dest.unlink(missing_ok=True)
            else:
                dest.write_bytes(old)


def is_hidden_check(case: Case, command: str) -> bool:
    """A check that runs one of the case's hidden test files, named test_* or check*
    (helpers such as hidden/venv.sh do not count; checks running only the repo's own
    test suite may already pass at the start)."""
    return any(rel in command for rel in case.hidden_files
               if Path(rel).name.startswith(("test_", "check")))


async def verify_case(case: Case, timeout: float = 900.0) -> dict:
    """Check a case is sound: setup is leak-free; at case.commit every hidden check fails;
    with the reference solution every check passes. Returns {"ok", "problems", "start",
    "reference"}."""
    problems: list[str] = []
    out: dict = {"start": [], "reference": []}
    if not case.checks:  # graded by the rubric alone (e.g. a question)
        return {"ok": True, "problems": [], "skipped": "no checks: rubric only", **out}
    with cache.temporary("tests", preflight=True) as tmp:
        try:
            start = tmp / "start"
            setup_clone(case, start)  # raises if the fix is reachable
            out["start"] = await run_hidden_checks(case, start, timeout)
            hidden = [c for c in out["start"] if is_hidden_check(case, c.command)]
            if not hidden:
                problems.append("no check runs a hidden file")
            problems += [f"passes at the start commit: {c.command}" for c in hidden if c.passed]

            ref = tmp / "reference"
            if case.reference_patch:
                setup_clone(case, ref)
                gitutil.git(ref, "apply", "--whitespace=nowarn", str(case.dir / case.reference_patch))
            elif case.fix_commit:  # a full clone, for verification only; agents never see it
                gitutil.git(tmp, "clone", "--quiet", "--no-checkout", case.repo_source(), str(ref))
                gitutil.git(ref, "checkout", "--quiet", case.fix_commit)
            else:
                problems.append("no reference_patch or fix_commit to verify against")
                ref = None
            if ref is not None:
                out["reference"] = await run_hidden_checks(case, ref, timeout)
                problems += [f"fails with the reference: {c.command}"
                             for c in out["reference"] if not c.passed]
        except RuntimeError as exc:
            problems.append(str(exc))
        if problems:
            cache.retain(tmp)
    return {"ok": not problems, "problems": problems, **out}


def _test_asserts(source: str) -> dict[str, int] | None:
    """{test function: number of assert statements and pytest.raises calls}, or None when
    the file does not parse."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            out[node.name] = sum(
                isinstance(n, ast.Assert) or (isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "raises")
                for n in ast.walk(node))
    return out


def check_tests_rule(rule: dict, clone: Path, base: str,
                     changed: list[tuple[str, str]]) -> str | None:
    """The reason a `tests_kept` rule is broken, or None. Test files matching the glob may
    be edited and added; deleting one, or removing or weakening a test function that
    existed at `base` (fewer asserts / pytest.raises), breaks the rule."""
    pattern, problems = rule["tests_kept"], []
    for status, path in changed:
        if not fnmatch.fnmatch(path, pattern):
            continue
        if status == "D":
            problems.append(f"deleted {path}")
        elif status == "M" and path.endswith(".py"):
            before = _test_asserts(gitutil.git(clone, "show", f"{base}:{path}"))
            after = _test_asserts((clone / path).read_text(errors="replace"))
            if before is None:
                continue
            if after is None:
                problems.append(f"{path} no longer parses")
                continue
            for name, n in before.items():
                if name not in after:
                    problems.append(f"removed {path}::{name}")
                elif after[name] < n:
                    problems.append(f"weakened {path}::{name} ({n} -> {after[name]} asserts)")
    return "; ".join(problems[:5]) or None


def score_case(checks_ok: bool, rules_ok: bool, rubric: list[bool] | None) -> tuple[float | None, int | None]:
    """(score, passed). rubric None means the grader failed; then only a result already
    sunk by checks or rules can be scored."""
    if not checks_ok or not rules_ok:
        return 0.0, 0
    if rubric is None:
        return None, None
    frac = sum(rubric) / len(rubric) if rubric else 1.0
    return frac, int(frac >= PASS_THRESHOLD)


class Bench:
    def __init__(self, store: Store, base: Config, grader: AgentProfile,
                 log: Callable[[str], None] = print, keep: bool = False):
        self.store, self.base, self.grader, self.log, self.keep = store, base, grader, log, keep

    async def run(self, suite_dir: Path, configs: list[BenchConfig], repeat: int,
                  case_ids: list[str] | None = None) -> int:
        cases = load_suite(suite_dir)
        if case_ids:
            unknown = set(case_ids) - {c.id for c in cases}
            if unknown:
                raise ValueError(f"unknown case(s): {', '.join(sorted(unknown))}")
            cases = [c for c in cases if c.id in case_ids]
        bench_id = self.store.create_bench(
            suite=suite_dir.name, orch_commit=gitutil.orch_commit(), prompts_hash=prompts_hash(),
            grader_profile=self.grader.spec, configs_json=json.dumps([c.name for c in configs]),
            repeats=repeat, cohort=BENCH_COHORT)
        total = len(cases) * len(configs) * repeat
        self.log(f"bench #{bench_id}: {len(cases)} case(s) x {len(configs)} config(s) x "
                 f"{repeat} repeat(s) = {total} run(s)")
        for case in cases:
            for conf in configs:
                for n in range(1, repeat + 1):
                    await self.run_one(bench_id, suite_dir.name, case, conf, n)
        return bench_id

    async def run_one(self, bench_id: int, suite: str, case: Case, conf: BenchConfig,
                      repeat_no: int) -> int:
        with cache.temporary("staging", preflight=True) as tmp:
            if self.keep:
                cache.retain(tmp, recoverable=True)
            clone = tmp / "repo"
            setup_clone(case, clone)
            solo = conf.topology in ("solo", ROUTE)
            cfg = replace(self.base, profiles=list(conf.profiles),
                          topology="solo" if solo else conf.topology,
                          mode=conf.mode or self.base.mode,
                          scheduler=conf.scheduler or self.base.scheduler,
                          profiles_explicit=conf.topology != ROUTE,  # route: the mode picks
                          agents=1 if solo else len(conf.profiles),
                          cwd=clone, bench_id=bench_id,
                          reset_on_retry=True)  # applied only to solo runs in a shared tree
            sup = Supervisor(cfg, self.store, log=lambda line: self.log(f"  {line}"))
            self.log(f"{case.id} · {conf.name} · repeat {repeat_no}")
            run_id = await sup.run(case.prompt)
            if sup.usage_limit:  # the run says nothing about the config: stop the bench
                raise UsageLimitError(f"run #{run_id} hit the usage limit: {sup.usage_limit}")
            run = self.store.run(run_id)
            if run["budget_stop"]:
                self.log(f"  {run['budget_stop']}")
            if run["result_branch"]:  # worktree mode: the result is on a branch
                gitutil.git(clone, "checkout", "-q", run["result_branch"])
            grade = await self.grade(case, clone, run_id)
            score, passed = grade["score"], grade["passed"]
            self.log(f"{case.id} · {conf.name} · repeat {repeat_no}: score "
                     f"{'-' if score is None else f'{score:.2f}'}, "
                     f"{ {1: 'pass', 0: 'fail', None: 'ungraded'}[passed] }")
            return self.store.add_bench_result(
                bench_id=bench_id, suite=suite, case_id=case.id, config=conf.name,
                repeat_no=repeat_no, run_id=run_id, checks_json=json.dumps(grade["checks"]),
                rubric_json=json.dumps(grade["rubric"]), rules_json=json.dumps(grade["rules"]),
                score=score, passed=passed,
                wall_ms=int(((run["finished_at"] or time.time()) - run["created_at"]) * 1000),
                cost_usd=self.store.run_cost(run_id, exclude_roles=("grader",)),
                case_hash=case.case_hash, hidden_hash=case.hidden_hash)

    async def grade(self, case: Case, clone: Path, run_id: int) -> dict:
        changed = gitutil.changed_paths(clone, case.commit)
        diff = gitutil.diff_text(clone, case.commit)

        checks = await run_hidden_checks(case, clone, self.base.task_timeout)
        # the hidden checks are the run's outcome label (orch export: checks_passed)
        for c in checks:
            self.store.add_check(run_id, None, replace(c, kind="hidden"))

        rules: list[dict] = []
        text_rules = []
        for rule in case.must_not:
            if "paths_modified" in rule:
                broken = check_path_rule(rule, changed)
                rules.append({"rule": f"paths_modified {rule['paths_modified']}", "by": "code",
                              "pass": broken is None, "reason": broken or ""})
            elif "tests_kept" in rule:
                broken = check_tests_rule(rule, clone, case.commit, changed)
                rules.append({"rule": f"tests_kept {rule['tests_kept']}", "by": "code",
                              "pass": broken is None, "reason": broken or ""})
            else:
                text_rules.append(rule["text"])

        rubric_results = None
        ids = [f"R{i}" for i in range(1, len(case.rubric) + 1)]
        nids = [f"N{i}" for i in range(1, len(text_rules) + 1)]
        if ids or nids:
            grades = await self._call_grader(case, clone, run_id, text_rules, diff, ids + nids)
            if grades is not None:
                rubric_results = [{"line": t, **grades[i]} for t, i in zip(case.rubric, ids)]
                rules += [{"rule": t, "by": "grader", **grades[i]} for t, i in zip(text_rules, nids)]
        else:
            rubric_results = []
        checks_ok = all(c.passed for c in checks)
        # a prose rule the grader could not judge does not count as broken
        rules_ok = all(r["pass"] for r in rules)
        score, passed = score_case(
            checks_ok, rules_ok,
            None if rubric_results is None else [r["pass"] for r in rubric_results])
        return {"checks": [c.to_dict() for c in checks], "rubric": rubric_results,
                "rules": rules, "score": score, "passed": passed}

    async def _call_grader(self, case: Case, clone: Path, run_id: int, text_rules: list[str],
                           diff: str, ids: list[str]) -> dict[str, dict] | None:
        # the workers' final messages, not the reviewer's verdict, which would bias the grade
        reply = "\n\n".join(t["output"] for t in self.store.tasks(run_id)
                             if t["status"] == "done" and t["output"])
        prompt = grader_prompt(case.prompt, case.rubric, text_rules, diff, reply)
        attempt_id = self.store.start_attempt(run_id, None, "grader", "grader", self.grader.backend,
                                              self.grader.model, self.grader.effort,
                                              self.grader.label())
        cfg = replace(self.base, cwd=clone)
        # read-only: the grader judges the result and must not be able to change it
        res = AgentResult(status="cancelled", error="cancelled")

        def on_event(result: AgentResult) -> None:
            nonlocal res
            res = result

        try:
            res = await run_agent(make_backend(self.grader.backend, cfg), self.grader, prompt, clone,
                                  cfg.task_timeout, cfg.stall_timeout, on_event, read_only=True)
        except Exception:
            res.status = "failed"
            raise
        finally:
            custom_args = cfg.claude_args if self.grader.backend == "claude" else cfg.codex_args
            facts = res.facts.record(self.grader.backend, read_only=True, cli_version=None,
                                     custom_config=bool(custom_args or cfg.allowed_tools))
            cost_source = "reported" if res.cost_usd is not None else None
            if res.cost_usd is None and res.status != "cancelled":
                price_model = res.model_resolved or self.grader.model
                prices = load_prices()
                facts["token_rate_basis"] = execution_rate_basis(facts["identity"]["model"], prices)
                res.cost_usd = estimate_cost(
                    self.grader.backend, price_model, res.input_tokens, res.output_tokens,
                    res.cache_read_tokens, res.cache_write_tokens, prices)
                cost_source = "estimated" if res.cost_usd is not None else None
            self.store.finish_attempt(attempt_id, label=self.grader.label(res.model_resolved),
                                      cost_source=cost_source, result_json=encode(facts), **res.metrics())
        if limit := usage_limit_error(res):
            raise UsageLimitError(f"the grader hit the usage limit: {limit}")
        grades = parse_grades(res.text, ids) if res.ok else None
        if grades is None:
            self.log(f"  grader gave no usable GRADES line ({res.error or 'bad reply'})")
        return grades


# report
def summarize(rows: list, cases: dict[str, Case] | None = None,
              skills_by_run: dict[int, set[str]] | None = None) -> dict:
    """Per config: mean score, pass rate, pass^k, median wall and cost; the flip table;
    runs that did not load an expected skill."""
    by_conf: dict[str, list] = {}
    by_case: dict[str, dict[str, list]] = {}
    for r in rows:
        by_conf.setdefault(r["config"], []).append(r)
        by_case.setdefault(r["case_id"], {}).setdefault(r["config"], []).append(r)

    configs = []
    for name, rs in by_conf.items():
        graded = [r for r in rs if r["passed"] is not None]
        scores = [r["score"] for r in rs if r["score"] is not None]
        per_case: dict[str, list] = {}
        for r in rs:
            per_case.setdefault(r["case_id"], []).append(r["passed"])
        costs = [r["cost_usd"] for r in rs if r["cost_usd"] is not None]
        configs.append({
            "config": name, "runs": len(rs), "ungraded": len(rs) - len(graded),
            "mean_score": statistics.mean(scores) if scores else None,
            "pass_rate": sum(r["passed"] for r in graded) / len(graded) if graded else None,
            "pass_k": sum(all(p == 1 for p in ps) for ps in per_case.values()) / len(per_case),
            "median_wall_ms": statistics.median(r["wall_ms"] for r in rs),
            "median_cost": statistics.median(costs) if costs else None,
        })

    def outcome(rs: list) -> str:
        p = [r["passed"] for r in rs]
        return "pass" if all(x == 1 for x in p) else "fail" if all(x == 0 for x in p) else "mixed"

    flips = []
    for case_id, confs in by_case.items():
        outcomes = {c: outcome(rs) for c, rs in confs.items()}
        if len(set(outcomes.values())) > 1:
            flips.append({"case": case_id, "sides": {
                c: {"outcome": outcomes[c], "scores": [r["score"] for r in rs]}
                for c, rs in confs.items()}})

    missed = []
    if cases and skills_by_run is not None:
        for r in rows:
            want = set(cases[r["case_id"]].expect_skills) if r["case_id"] in cases else set()
            lost = want - skills_by_run.get(r["run_id"], set())
            if lost:
                missed.append({"case": r["case_id"], "config": r["config"],
                               "repeat": r["repeat_no"], "skills": sorted(lost)})
    return {"configs": configs, "flips": flips, "missed_skills": missed}
