"""Predictions from history and the critical-path list scheduler (Part 8 of the roadmap).

For every (task, profile) the Predictor gives time, tokens, cost, the chance an attempt
is accepted and the quality of an accepted attempt, from past worker attempts bucketed
by (profile, task type, difficulty), blended with a prior (predictions.py). The Scheduler ranks tasks by how much work depends
on them (HEFT-style), finds each task's slack, and scores the idle slots:

    cost_term + lam * time_term

cost_term is the expected cost with retries (USD); time_term is how many minutes the
choice would add to the predicted critical path, 0 when the task has enough slack. So
fast profiles go on the critical path and cheap ones on tasks with slack."""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass, replace
from typing import Iterable

from .predictions import Bundle
from .prices import estimate_cost, fallback_attempt_cost
from .profiles import AgentProfile
from .store import Store, tokens_sql
from .topology import PRIOR_MINUTES

MIN_BUCKET = 5  # local tasks an exact bucket needs before it is used on its own
HARDCODED_K = 0.0  # with the hardcoded priors, any local history replaces them
# the hardcoded priors, used when there is no usable predictions file
# (src/orch/data/predictions.json encodes these same numbers)
PRIOR_QUALITY = 0.75
PRIOR_SUCCESS = 0.85
# attempt time relative to the CLI default effort
EFFORT_FACTOR = {"minimal": 0.5, "low": 0.7, "medium": 1.0, "high": 1.4, "xhigh": 1.8,
                 "max": 2.2}
CRITICAL_SLACK_MS = 1000  # a task with less slack than this is on the critical path
# speed correction: actual / predicted duration per profile, from this run's finished tasks
# (each counts 1) blended with the history's ratio (worth SPEED_RUN_K tasks), which is
# itself shrunk toward no correction with weight n / (n + SPEED_HISTORY_K)
SPEED_RUN_K = 1.0
SPEED_HISTORY_K = 5.0
SPEED_CLAMP = 4.0  # one attempt moves the ratio by at most this factor either way
# a slot meets the mode's quality target when quality + TARGET_Z * its standard error does
TARGET_Z = 1.0


@dataclass(frozen=True)
class Prediction:
    ms: float
    tokens: float | None
    cost: float | None
    success: float
    quality: float
    n: int  # local tasks in the exact bucket
    source: str  # hardcoded | bundled (prior only) | blended (history + prior) | local
    quality_se: float = 0.0  # uncertainty (standard error) of `quality`
    w: float = 0.0  # dispatch-time local-history weight; reporting only

    def meets(self, target: float) -> bool:
        """The quality target is within reach: a profile is rejected only when its
        quality is confidently below the target, so one without history is not
        rejected just for lacking it."""
        return self.quality + TARGET_Z * self.quality_se >= target

    @property
    def exp_ms(self) -> float:
        """Expected time including retries."""
        return self.ms / max(self.success, 0.05)

    @property
    def exp_cost(self) -> float | None:
        return None if self.cost is None else self.cost / max(self.success, 0.05)


def _matches(row, p: AgentProfile) -> bool:
    """A history row belongs to a profile when backend and effort agree and the model is
    the one requested, or the one the CLI resolved it to."""
    if row["backend"] != p.backend or (row["effort"] or None) != p.effort:
        return False
    if p.model is None:
        return row["model"] is None
    return p.model in (row["model"], row["model_resolved"])


@dataclass
class _Bucket:
    tasks: int
    ms: float | None
    tokens: float | None
    cost: float | None
    success: float | None
    quality: float | None
    quality_sd: float | None = None  # spread of the scores (local) or of the prior's mean
    quality_n: int = 0  # scores behind `quality` (0 for a prior)


def _bucket(rows: list) -> _Bucket:
    def med(key):
        vals = [r[key] for r in rows if r[key] is not None]
        return statistics.median(vals) if vals else None
    quality = [r["quality"] for r in rows if r["accepted"] and r["quality"] is not None]
    return _Bucket(
        tasks=len({r["task_id"] for r in rows}),
        ms=med("wall_ms"), tokens=med("tokens"), cost=med("cost_usd"),
        success=sum(bool(r["accepted"]) for r in rows) / len(rows) if rows else None,
        quality=statistics.mean(quality) if quality else None,
        quality_sd=statistics.stdev(quality) if len(quality) > 1 else None,
        quality_n=len(quality))


class Predictor:
    """Each prediction blends the profile's own history with a prior: the bundled
    predictions file's best matching bucket, or the hardcoded priors when there is no
    usable file. weight(history) = n / (n + k), n = local tasks behind the estimate.

    The local estimate is the exact (type, difficulty) bucket once it has MIN_BUCKET
    tasks; a thinner one is shrunk toward the profile's numbers at that difficulty.
    k comes from the file (per bucket, else top level); the hardcoded priors use k = 0,
    so any history replaces them. `k` given here overrides both (debugging)."""

    def __init__(self, store: Store, exclude_run: int | None = None,
                 bundle: Bundle | None = None, k: float | None = None,
                 exclude_bench: int | None = None, permission_profile: str | None = None):
        """`exclude_bench`: skip that bench's runs, so a bench run doesn't learn from the
        other configs' runs on the same case. `permission_profile`: learn only from runs
        with that profile (what an agent may do changes how long it takes and whether it
        succeeds)."""
        self.bundle = bundle
        self.k = k
        self.rows = store.conn.execute(
            f"""SELECT a.backend, a.model, a.model_resolved, a.effort, t.type, t.difficulty,
                      a.task_id, a.wall_ms, a.cost_usd, a.status, a.pred_ms,
                      {tokens_sql('a')} AS tokens,
                      a.id = t.accepted_attempt_id AS accepted,
                      COALESCE(a.human_score, a.reviewer_score) AS quality
               FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN runs r ON r.id = a.run_id
               WHERE a.role = 'worker' AND a.status NOT IN ('running', 'cancelled')
                 AND a.excluded_reason IS NULL AND a.run_id IS NOT ?
                 AND (? IS NULL OR r.bench_id IS NOT ?)
                 AND (? IS NULL OR r.permission_profile IS ?)""",
            (exclude_run, exclude_bench, exclude_bench, permission_profile,
             permission_profile)).fetchall()
        self._cache: dict[tuple, Prediction] = {}

    def speed_prior(self, profile: AgentProfile) -> tuple[float, int]:
        """(log of the profile's typical actual / predicted duration, attempts behind it):
        the geometric mean over its finished attempts that recorded a prediction, shrunk
        toward 0 (no correction) with weight n / (n + SPEED_HISTORY_K)."""
        key = ("speed", profile)
        if key in self._cache:
            return self._cache[key]
        logs = [_clamped_log(r["wall_ms"] / r["pred_ms"]) for r in self.rows
                if _matches(r, profile) and r["status"] == "ok" and r["pred_ms"]
                and r["wall_ms"]]
        self._cache[key] = (sum(logs) / (len(logs) + SPEED_HISTORY_K), len(logs))
        return self._cache[key]

    def profile_summary(self, profile: AgentProfile) -> tuple[float | None, float | None]:
        """(median cost per attempt, mean quality of accepted attempts) over all types."""
        b = _bucket([r for r in self.rows if _matches(r, profile)])
        return b.cost, b.quality

    def predict(self, profile: AgentProfile, kind: str | None, difficulty: str | None) -> Prediction:
        key = (profile, kind, difficulty)
        if key not in self._cache:
            self._cache[key] = self._predict(profile, kind, difficulty)
        return self._cache[key]

    def prior(self, profile: AgentProfile, kind: str | None,
              difficulty: str | None) -> tuple[_Bucket, str, float]:
        """The prior for a profile and task, where it came from (bundled | hardcoded) and
        its k."""
        if self.bundle is None:
            ms = (PRIOR_MINUTES.get(difficulty or "medium", PRIOR_MINUTES["medium"]) * 60000
                  * EFFORT_FACTOR.get(profile.effort or "medium", 1.0))
            return (_Bucket(0, ms, None, None, PRIOR_SUCCESS, PRIOR_QUALITY, 0.0), "hardcoded",
                    HARDCODED_K)
        s, _ = self.bundle.lookup({"cli": profile.backend, "model": profile.model,
                                   "effort": profile.effort, "task_type": kind,
                                   "difficulty": difficulty})
        tok = {f: (s.get(f"tokens_{f}") or {}).get("p50")
               for f in ("in", "out", "cache_read", "cache_write")}
        tokens = cost = None
        if tok["in"] is not None and tok["out"] is not None:
            extra = [tok["cache_read"] or 0, tok["cache_write"] or 0]
            tokens = tok["in"] + tok["out"] + sum(extra)
            # dollars always come from the local price table, never from the file
            cost = estimate_cost(profile.backend, profile.model, tok["in"], tok["out"], *extra)
        quality = s.get("quality")
        return (_Bucket(0, s["duration_s"]["p50"] * 1000, tokens, cost, s["pass_rate"],
                        PRIOR_QUALITY if quality is None else quality,
                        s.get("quality_sd") or 0.0), "bundled",
                s.get("k", self.bundle.k))

    def local(self, profile: AgentProfile, kind: str | None,
              difficulty: str | None) -> tuple[list[tuple[_Bucket, float]], int, int]:
        """(weighted local buckets, tasks behind them, tasks in the exact bucket)."""
        mine = [r for r in self.rows if _matches(r, profile)]
        exact = _bucket([r for r in mine if r["type"] == kind and r["difficulty"] == difficulty])
        if exact.tasks >= MIN_BUCKET:
            return [(exact, 1.0)], exact.tasks, exact.tasks
        wide = _bucket([r for r in mine if r["difficulty"] == difficulty])
        return [(exact, exact.tasks), (wide, wide.tasks)], wide.tasks, exact.tasks

    def budget_cost(self, profile: AgentProfile, kind: str | None,
                    difficulty: str | None) -> tuple[float, str]:
        key = ("budget", profile, kind, difficulty)
        if key not in self._cache:
            self._cache[key] = self._budget_cost(profile, kind, difficulty)
        return self._cache[key]

    def _budget_cost(self, profile: AgentProfile, kind: str | None,
                     difficulty: str | None) -> tuple[float, str]:
        """A conservative USD cost for one attempt, for --max-cost, and what it is based on:
        the p90 of the profile's local costs for this task type and difficulty (else for
        any task), else the prior's p90 tokens (p50 if no p90) at local prices, else the
        per-effort fallback from prices.toml. Never 0."""
        mine = [r for r in self.rows if _matches(r, profile) and r["cost_usd"] is not None]
        exact = [r for r in mine if r["type"] == kind and r["difficulty"] == difficulty]
        costs = sorted(r["cost_usd"] for r in (exact or mine))
        if costs and costs[-1] > 0:
            return costs[min(int(0.9 * len(costs)), len(costs) - 1)], "local p90"
        if self.bundle is not None:
            s, _ = self.bundle.lookup({"cli": profile.backend, "model": profile.model,
                                       "effort": profile.effort, "task_type": kind,
                                       "difficulty": difficulty})
            tok = {f: s.get(f"tokens_{f}") or {} for f in ("in", "out", "cache_read",
                                                            "cache_write")}
            q = {f: v.get("p90", v.get("p50")) for f, v in tok.items()}
            if q["in"] is not None and q["out"] is not None:
                cost = estimate_cost(profile.backend, profile.model, q["in"], q["out"],
                                     q["cache_read"] or 0, q["cache_write"] or 0)
                if cost:
                    return cost, "prior tokens"
        return fallback_attempt_cost(profile.effort), "fallback"

    def _predict(self, profile: AgentProfile, kind: str | None, difficulty: str | None) -> Prediction:
        parts, n, n_exact = self.local(profile, kind, difficulty)
        prior, prior_source, k = self.prior(profile, kind, difficulty)
        k = k if self.k is None else self.k
        w = n / (n + k) if n + k > 0 else 0.0
        source = prior_source if n == 0 else ("local" if w == 1 else "blended")

        def blend(attr):
            got = [(getattr(b, attr), wt) for b, wt in parts if getattr(b, attr) is not None and wt]
            mine = sum(v * wt for v, wt in got) / sum(wt for _, wt in got) if got else None
            base = getattr(prior, attr)
            if mine is None:
                return base
            if base is None:
                return mine
            return w * mine + (1 - w) * base

        return Prediction(ms=blend("ms"), tokens=blend("tokens"), cost=blend("cost"),
                          success=blend("success"), quality=blend("quality"), n=n_exact,
                          source=source, w=w, quality_se=self._quality_se(parts, prior, w))

    @staticmethod
    def _quality_se(parts: list[tuple[_Bucket, float]], prior: _Bucket, w: float) -> float:
        """Standard error of the blended quality: the local scores' (their spread, or the
        prior's when there is a single score, over sqrt(scores)) and the prior's own,
        weighted like the means."""
        prior_sd = prior.quality_sd or 0.0
        scored = [b for b, _ in parts if b.quality_n]
        if not scored or w == 0:
            return prior_sd
        b = scored[-1]  # the widest local sample
        sd = b.quality_sd if b.quality_sd is not None else prior_sd
        local_se = sd / math.sqrt(b.quality_n)
        return math.hypot(w * local_se, (1 - w) * prior_sd)


@dataclass
class TaskView:
    """What the scheduler needs to know about a task."""
    key: str
    depends_on: list[str]
    type: str | None
    difficulty: str | None
    status: str  # pending | running | done | failed | skipped
    agent_hint: str | None = None  # the planner's preferred backend
    running_profile: AgentProfile | None = None
    running_since: float | None = None


@dataclass
class SlotView:
    name: str
    profile: AgentProfile
    idle: bool
    busy_until: float | None = None  # predicted time the running attempt ends


@dataclass
class Choice:
    slot: str | None  # None means wait for a busy slot (hold back)
    prediction: Prediction | None
    rank_ms: int
    slack_ms: int
    score: float | None
    runner_up: str | None
    runner_up_score: float | None
    reason: str
    candidates: list[dict]
    explored: bool = False  # picked by the exploration rule, not by score

    def sched_json(self) -> dict:
        return {"choice": self.slot, "score": self.score, "runner_up": self.runner_up,
                "runner_up_score": self.runner_up_score, "reason": self.reason,
                "explored": self.explored, "candidates": self.candidates}


class Scheduler:
    def __init__(self, predictor: Predictor, params: dict, profiles: Iterable[AgentProfile],
                 rng: random.Random | None = None):
        self.pred = predictor
        self.params = params
        self.profiles = list(dict.fromkeys(profiles))
        self.rng = rng or random.Random()
        self.run_logs: dict[AgentProfile, list[float]] = {}  # log(actual / raw predicted)
        self.started_backends: set[str] = set()

    def speed(self, profile: AgentProfile) -> float:
        """How much longer (> 1) or shorter than predicted this profile's tasks take:
        this run's finished tasks, blended with the history's ratio."""
        prior, _ = self.pred.speed_prior(profile)
        logs = self.run_logs.get(profile, [])
        return math.exp((sum(logs) + SPEED_RUN_K * prior) / (len(logs) + SPEED_RUN_K))

    def predict(self, task: TaskView, profile: AgentProfile) -> Prediction:
        p = self.pred.predict(profile, task.type, task.difficulty)
        f = self.speed(profile)
        return p if f == 1.0 else replace(p, ms=p.ms * f)

    def observe(self, profile: AgentProfile, kind: str | None, difficulty: str | None,
                wall_ms: float) -> None:
        """A worker attempt on `profile` finished ok in `wall_ms`: correct its speed."""
        raw = self.pred.predict(profile, kind, difficulty).ms
        if raw > 0 and wall_ms > 0:
            self.run_logs.setdefault(profile, []).append(_clamped_log(wall_ms / raw))

    def dispatched(self, profile: AgentProfile) -> None:
        self.started_backends.add(profile.backend)

    def best_ms(self, task: TaskView) -> float:
        return min(self.predict(task, p).exp_ms for p in self.profiles)

    def candidates_json(self, task: TaskView, candidates: list[AgentProfile]) -> list[dict]:
        """Every candidate's prediction for a task, as recorded for a solo pick."""
        out = []
        for p in dict.fromkeys(candidates):
            x = self.predict(task, p)
            out.append({"profile": p.spec, "ms": round(x.ms), "cost": x.cost,
                        "success": x.success, "quality": x.quality,
                        "quality_se": x.quality_se, "exp_cost": x.exp_cost, "n": x.n,
                        "source": x.source})
        return out

    def pick_solo(self, task: TaskView, candidates: list[AgentProfile]) -> AgentProfile:
        """The mode's choice for a solo run (Part 2): low the cheapest profile meeting the
        quality target, medium the best predicted quality per dollar, high the best
        predicted quality. Unknown costs never win on price."""
        preds = [(p, self.predict(task, p)) for p in dict.fromkeys(candidates)]
        target = self.params["quality_target"]
        inf = float("inf")
        if self.params["critical"] == "best":
            return max(preds, key=lambda x: x[1].quality)[0]
        if self.params["critical"] == "cheapest":
            good = [x for x in preds if x[1].meets(target)] or preds
            return min(good, key=lambda x: (x[1].exp_cost if x[1].exp_cost is not None else inf,
                                            -x[1].quality))[0]
        return max(preds, key=lambda x: (x[1].quality / x[1].exp_cost if x[1].exp_cost
                                         else 0.0, x[1].quality))[0]

    def ranks(self, tasks: dict[str, TaskView], now: float) -> dict[str, float]:
        """rank = own predicted duration + the largest rank among dependents, for every
        unfinished task. A running task counts only its predicted remaining time."""
        children: dict[str, list[str]] = {k: [] for k in tasks}
        for t in tasks.values():
            for d in t.depends_on:
                children.setdefault(d, []).append(t.key)
        memo: dict[str, float] = {}

        def own(t: TaskView) -> float:
            if t.status == "running" and t.running_profile:
                elapsed = (now - (t.running_since or now)) * 1000
                return max(self.predict(t, t.running_profile).ms - elapsed, 0.0)
            return self.best_ms(t)

        def rank(k: str) -> float:
            if k not in memo:
                t = tasks[k]
                memo[k] = own(t) + max((rank(c) for c in children[k]
                                        if tasks[c].status in ("pending", "running")), default=0.0)
            return memo[k]

        return {k: rank(k) for k, t in tasks.items() if t.status in ("pending", "running")}

    def critical_path(self, tasks: dict[str, TaskView], now: float) -> tuple[float, list[str]]:
        """(predicted remaining critical path in ms, its task keys)."""
        ranks = self.ranks(tasks, now)
        if not ranks:
            return 0.0, []
        k = max(ranks, key=ranks.get)
        chain = [k]
        while True:
            nxt = [c for c, t in tasks.items() if k in t.depends_on and c in ranks]
            if not nxt:
                break
            k = max(nxt, key=ranks.get)
            chain.append(k)
        return ranks[chain[0]], chain

    def choose(self, task: TaskView, slots: list[SlotView], tried: set[str],
               tasks: dict[str, TaskView], now: float, spent: float = 0.0,
               max_cost: float | None = None) -> Choice:
        ranks = self.ranks(tasks, now)
        horizon = max(ranks.values(), default=0.0)
        rank = ranks.get(task.key, self.best_ms(task))
        slack = max(horizon - rank, 0.0)
        critical = slack < CRITICAL_SLACK_MS
        best = self.best_ms(task)
        lam = self.params["lam"]

        def score(s: SlotView, known_costs: list[float]) -> dict:
            p = self.predict(task, s.profile)
            cost = p.exp_cost if p.exp_cost is not None else max(known_costs, default=0.0)
            extend_min = max(p.exp_ms - best - slack, 0.0) / 60000
            value = cost + lam * extend_min
            if task.agent_hint and s.profile.backend == task.agent_hint:
                value *= 0.95  # the planner's hint is a small bonus, not a rule
            return {"slot": s.name, "backend": s.profile.backend,
                    "speed": round(self.speed(s.profile), 3),
                    "score": value, "exp_ms": p.exp_ms, "exp_cost": p.exp_cost,
                    "quality": p.quality, "quality_se": p.quality_se,
                    "meets": p.meets(self.params["quality_target"]),
                    "extend_min": extend_min, "source": p.source,
                    "budget_cost": self.budget_cost(task, s.profile)}

        idle = [s for s in slots if s.idle]
        fresh = [s for s in idle if s.name not in tried]
        untried_busy = [s for s in slots if not s.idle and s.name not in tried]
        pool = fresh or ([] if untried_busy else idle)  # the retry rule: untried slots first
        if not pool:
            return Choice(None, None, int(rank), int(slack), None, None, None,
                          "waiting for an untried slot", [])
        known = [c for s in slots if (c := self.predict(task, s.profile).exp_cost) is not None]
        cands = [score(s, known) for s in pool]
        target = self.params["quality_target"]
        good = [c for c in cands if c["meets"]]
        reason = "meets target"
        if good:
            # equal scores (e.g. unknown costs on a task with slack): the cheaper-looking one
            if critical and self.params["critical"] == "best":
                good.sort(key=lambda c: (round(c["extend_min"], 1), -c["quality"], c["score"],
                                         c["budget_cost"]))
            else:
                good.sort(key=lambda c: (c["score"], c["budget_cost"]))
            ranked = good
        else:
            ranked = sorted(cands, key=lambda c: -c["quality"])
            reason = "no slot meets the quality target; highest predicted quality"

        if max_cost is not None:
            # steer before the hard stop (supervisor): when this pick plus the cheapest
            # attempt of every other unstarted task would pass the budget, take the
            # cheapest slot. `spent` includes what running attempts are expected to cost.
            pick = ranked[0]
            projected = spent + pick["budget_cost"] + self._rest_cost(task, tasks)
            if projected > max_cost:
                ranked = sorted(cands, key=lambda c: c["budget_cost"])
                reason = (f"budget: predicted total ${projected:.2f} > ${max_cost:.2f}, "
                          "cheapest slot")

        # tail: nothing else is waiting to start, so cost can no longer buy slack for
        # another task; take the fastest predicted slot and ignore lambda
        tail = not any(t.status == "pending" for k, t in tasks.items() if k != task.key)
        if tail and good and not reason.startswith("budget"):
            ranked = sorted(good, key=lambda c: (c["exp_ms"], c["budget_cost"]))
            reason = "tail: fastest predicted slot"

        # measure every CLI early: until each backend in the lineup has started a task in
        # this run, an idle slot of an unstarted one takes the task, so its speed is
        # corrected from this run's tasks before most of the work is assigned
        unseen = {s.profile.backend for s in slots} - self.started_backends
        measuring = False
        if len({s.profile.backend for s in slots}) > 1 and unseen and not reason.startswith("budget"):
            first = [c for c in ranked if c["backend"] in unseen]
            if first:
                ranked = [first[0]] + [c for c in ranked if c is not first[0]]
                reason, measuring = f"first {first[0]['backend']} task in this run", True

        # hold back: wait for a busy, better slot when it frees up sooner than the time lost
        if (critical and self.params.get("hold_back") and untried_busy and not measuring
                and not reason.startswith("budget")):
            lost = ranked[0]["exp_ms"] - best
            for s in untried_busy:
                p = self.predict(task, s.profile)
                wait = max(((s.busy_until or now) - now) * 1000, 0.0)
                if (p.meets(target) and p.exp_ms + wait < ranked[0]["exp_ms"]
                        and wait < lost):
                    return Choice(None, p, int(rank), int(slack), None, ranked[0]["slot"],
                                  ranked[0]["score"], f"hold back for {s.name}", cands)

        explored = False
        if (not critical and not measuring and not tail
                and not reason.startswith("budget")):
            pick = self._explore(ranked, task, tasks, spent, max_cost)
            if pick is not None:
                ranked = [pick] + [c for c in ranked if c is not pick]
                reason, explored = f"exploring: no history for {pick['slot']}'s profile", True

        pick = ranked[0]
        runner = ranked[1] if len(ranked) > 1 else None
        return Choice(pick["slot"], self.predict(task, next(s.profile for s in pool
                                                              if s.name == pick["slot"])),
                      int(rank), int(slack), pick["score"],
                      runner["slot"] if runner else None, runner["score"] if runner else None,
                      reason + (" (critical path)" if critical else ""), cands, explored)

    def _explore(self, ranked: list[dict], task: TaskView, tasks: dict[str, TaskView],
                 spent: float, max_cost: float | None) -> dict | None:
        """With probability `explore`, a task with slack goes to a profile that has no
        history for it yet, if that profile meets the target, fits in the slack and, with
        --max-cost, would not bring the projected total over the budget."""
        eps = self.params.get("explore", 0.0)
        if ranked[0]["source"] in ("bundled", "hardcoded") or eps <= 0:
            return None  # the pick is already untried, or exploring is off
        untried = [c for c in ranked if c["source"] in ("bundled", "hardcoded")
                   and c["meets"] and c["extend_min"] == 0]
        if not untried or self.rng.random() >= eps:
            return None
        pick = untried[0]
        if max_cost is not None and (spent + pick["budget_cost"]
                                     + self._rest_cost(task, tasks)) > max_cost:
            return None  # the budget is tight: no experiments
        return pick

    def budget_cost(self, task: TaskView, profile: AgentProfile) -> float:
        return self.pred.budget_cost(profile, task.type, task.difficulty)[0]

    def _rest_cost(self, task: TaskView, tasks: dict[str, TaskView]) -> float:
        """Cheapest conservative attempt cost of every other unstarted task."""
        return sum(min((self.budget_cost(t, p) for p in self.profiles), default=0.0)
                   for t in tasks.values() if t.key != task.key and t.status == "pending")


def _clamped_log(ratio: float) -> float:
    return max(min(math.log(ratio), math.log(SPEED_CLAMP)), -math.log(SPEED_CLAMP))


def log_error(actual: float | None, predicted: float | None) -> float | None:
    """abs(log(actual / predicted)), the per-attempt prediction error."""
    if not actual or not predicted or actual <= 0 or predicted <= 0:
        return None
    return abs(math.log(actual / predicted))


