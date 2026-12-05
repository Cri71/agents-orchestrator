"""Bounded Worker selection using the existing Rules admission and Phase 9A sampler."""

import json
import os
import stat
import subprocess
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from secrets import randbits

from . import exploration, registry
from .exploration_cli import _exact_number
from .exploration_shadow import Selection as ReviewedTasks
from .profiles import AgentProfile
from .requested_evidence import fields, is_hash, number, read, require
from .router import _digest, encode

VERSION = 1
RECORD = "orch_exploration_live_v1"


def workspace_snapshot(cwd, base_commit):
    """Fingerprint the bounded source workspace without following links."""
    root = cwd.resolve()
    try:
        if base_commit is not None:
            listed = subprocess.run(
                ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=2,
            ).stdout
            files = {os.fsdecode(name) for name in listed.split(b"\0") if name}
        else:
            def walk_error(error):
                raise error

            files = set()
            scanned = 0
            for parent, directories, names in os.walk(root, onerror=walk_error, followlinks=False):
                scanned += len(directories) + len(names)
                if scanned > 4096:
                    return None
                files.update(str((Path(parent) / name).relative_to(root))
                             for name in names + directories if not (Path(parent) / name).is_dir()
                             or (Path(parent) / name).is_symlink())
        if len(files) > 4096:
            return None
        remaining = 32 * 1024 * 1024
        snapshot = {}
        for name in sorted(files):
            file = root / name
            if not file.parent.resolve().is_relative_to(root):
                return None
            try:
                mode = file.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode):
                snapshot[name] = ["link", _digest(os.readlink(file))]
            elif stat.S_ISREG(mode):
                with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size > remaining:
                        return None
                    data = stream.read(info.st_size + 1)
                    if len(data) != info.st_size:
                        return None
                remaining -= len(data)
                snapshot[name] = [mode & 0o777, sha256(data).hexdigest()]
            else:
                return None
        return snapshot
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
        return None


def plan_binding(goal, plan, cwd, base_commit=None, *, workspace=...):
    if workspace is ...:
        workspace = workspace_snapshot(cwd, base_commit)
    return _digest([str(cwd.resolve()), base_commit, goal, [asdict(task) for task in plan], _digest(workspace)])


@dataclass(frozen=True)
class Selection:
    review: ReviewedTasks
    plan_sha256: str | None
    expires_at: float
    max_assignments: int
    max_reserved_usd: float
    seed_source: str = "operator"
    interactive: bool = False

    def __post_init__(self):
        require(type(self.interactive) is bool and isinstance(self.review, ReviewedTasks)
                and (self.plan_sha256 is None and not self.review.task_safety if self.interactive
                     else is_hash(self.plan_sha256) and bool(self.review.task_safety))
                and number(self.expires_at) and self.expires_at > 0,
                "live exploration requires an expiring review of the exact plan and tasks")
        require(type(self.max_assignments) is int and 0 < self.max_assignments <= 100
                and number(self.max_reserved_usd) and self.max_reserved_usd > 0,
                "invalid live exploration limits")
        require(self.seed_source in ("operator", "system"), "invalid seed provenance")

    @classmethod
    def read(cls, path):
        doc = read(path, parse_float=_exact_number)
        doc.setdefault("interactive", False)
        fields(doc, "version policy task_safety plan_sha256 expires_at max_assignments max_reserved_usd interactive",
               "invalid live exploration selection")
        require(type(doc["version"]) is int and doc["version"] == VERSION
                and isinstance(doc["policy"], dict) and {"version", "epsilon"} <= doc["policy"].keys(),
                "policy version and epsilon must be explicit")
        settings = dict(doc.pop("policy"))
        seed_source = "operator" if settings.get("seed") is not None else "system"
        if seed_source == "system":
            settings["seed"] = randbits(64)
        review = ReviewedTasks(exploration.Config(**settings), doc.pop("task_safety"))
        del doc["version"]
        return cls(review=review, seed_source=seed_source, **doc)

    def protocol(self):
        policy = asdict(self.review.policy)
        del policy["seed"]
        return {"kind": RECORD, "policy": policy, "max_assignments": self.max_assignments,
                "max_reserved_usd": self.max_reserved_usd, "retry": "rules_only",
                "dispatch_guard": "universal_or_unknown_v2"}



async def review_plan(selection, goal, plan, cwd, base_commit):
    """Read independent task facts from the operator terminal before any Worker claim."""
    import asyncio
    import os
    import sys
    import time

    from .exploration_shadow import task_binding

    require(sys.stdin.isatty(), "interactive live approval requires a terminal")
    digest = plan_binding(goal, plan, cwd, base_commit)
    tasks = {task_binding(goal, task, cwd, base_commit): asdict(task) for task in plan}
    print(encode({"plan_sha256": digest, "goal": goal, "tasks": tasks}), file=sys.stderr)
    print("After independent review, enter one JSON line with plan_sha256 and task_safety, or press Enter to decline.",
          file=sys.stderr, flush=True)
    remaining = min(600, max(0, selection.expires_at - time.time()))
    loop = asyncio.get_running_loop()
    line = loop.create_future()
    fd = sys.stdin.fileno()

    def read_line():
        try:
            if not line.done():
                line.set_result(os.read(fd, 65537))
        except OSError as exc:
            line.set_exception(exc)
        finally:
            loop.remove_reader(fd)

    loop.add_reader(fd, read_line)
    try:
        raw = await asyncio.wait_for(line, remaining)
    except asyncio.TimeoutError:
        return selection
    finally:
        loop.remove_reader(fd)
    if not raw.strip() or not raw.endswith(b"\n") or len(raw) > 65536 or time.time() >= selection.expires_at:
        return selection
    review = json.loads(raw, object_pairs_hook=registry._object, parse_constant=registry._constant)
    fields(review, "plan_sha256 task_safety", "invalid operator review")
    require(review["plan_sha256"] == digest and isinstance(review["task_safety"], dict)
            and review["task_safety"].keys() <= tasks.keys(), "review differs from the accepted plan")
    return replace(selection, interactive=False, plan_sha256=digest,
                   review=ReviewedTasks(selection.review.policy, review["task_safety"]))

def _money(value):
    return Decimal(str(value))


def spec(profile):
    return AgentProfile(**profile).spec


def candidates(decision):
    return {spec(row["profile"]): row for row in decision["candidates"]}


def distribution(frozen, policy, protocol, state):
    """Apply run limits before the draw. Use the Phase 9A exact partition."""
    pool = exploration._filter(frozen, policy, ())
    available = _money(protocol["max_reserved_usd"]) - _money(state["reserved_usd"])
    by_spec = candidates(frozen["baseline"])
    for alternative in tuple(pool["eligible_alternatives"]):
        quote = by_spec[alternative]["budget_admission"]["candidate_reservation_usd"]
        reason = state["suppression"]
        if reason is None and state["assignments"] >= protocol["max_assignments"]:
            reason = "assignment_limit"
        if reason is None and _money(quote) > available:
            reason = "exploration_resource_limit"
        if reason is not None:
            pool["eligible_alternatives"].remove(alternative)
            pool["excluded_candidates"][alternative] = [reason]
            pool["reason"] = reason
    if pool["eligible_alternatives"]:
        pool["reason"] = "eligible_worker_and_admitted_alternatives"
    elif state["suppression"] in ("plan_review_changed_or_expired", "reviewed_workspace_changed"):
        if pool["reason"] in ("unknown_task_risk", "task_execution_restrictions_unverified"):
            pool["reason"] = state["suppression"]
    elif pool["selection_mode"] == "exploitation" and policy.epsilon:
        pool["selection_mode"] = "exploration_suppressed"
    return pool, exploration._distribution(pool, policy)


def assign(decision, identity, *, selection, uid, binding, safety, state):
    policy = selection.review.policy
    frozen = exploration.freeze({**decision, **identity}, execution_uid=uid, task_safety=safety, shadow=True)
    protocol = selection.protocol()
    pool, probabilities = distribution(frozen, policy, protocol, state)
    key = exploration._random_input(frozen["identity"], policy.seed)
    draw, proposed = exploration._sample(pool, probabilities, key)
    actual = proposed or pool["baseline_preferred"]
    explored = actual in pool["eligible_alternatives"]
    charge = (str(_money(candidates(decision)[actual]["budget_admission"]["candidate_reservation_usd"]))
              if explored else "0")
    return {
        "kind": RECORD, "frozen": frozen, "protocol": protocol, "policy_sha256": _digest(protocol),
        "binding": binding, "plan_sha256": selection.plan_sha256, "review_expires_at": selection.expires_at,
        "state_at_draw": state, "seed": policy.seed, "seed_source": selection.seed_source,
        "configured_epsilon": policy.epsilon, "pool": pool, "distribution": probabilities,
        "randomisation": {"input_sha256": key, "draw": draw}, "proposal_candidate": proposed,
        "proposal_propensity": probabilities["probabilities"].get(proposed),
        "selected_profile": actual, "exploration_assignment": explored, "reserved_usd": charge,
        "count_consumed": int(explored),
    }


def authorisation(route, check, *, same_scope, owns_reservation, stationary, approved):
    """Check selected admission and certify the complete identity mapping when possible."""
    assignment = route["exploration_live"]
    selected = assignment["selected_profile"]
    original, current = candidates(route), candidates(check)

    def applicable(profile):
        old = original[profile]["budget_admission"]
        row = current.get(profile)
        if row is None or row["eligibility"] != "eligible":
            return False
        new = row["budget_admission"]
        previous, now = route["context"], check["context"]
        return (new["status"] == "admitted"
                and new["candidate_evidence"] == old["candidate_evidence"]
                and new["required_reserves"] == old["required_reserves"]
                and now["attestations"][profile] == previous["attestations"][profile]
                and now["review_attestations"] == previous["review_attestations"])

    if not same_scope or not owns_reservation or not applicable(selected):
        return "selected_context_changed"
    probabilities = assignment["distribution"]["probabilities"]
    if assignment["distribution"]["effective_epsilon"] != "0":
        if not approved:
            return "review_changed" if assignment["exploration_assignment"] else "review_changed_baseline"
        if not stationary or any(not applicable(p) for p, mass in probabilities.items() if mass != "0"):
            return "uncertified_action_mapping"
    return "identity_mapping" if assignment["proposal_candidate"] is not None else "unqualified_baseline"


def check_run_binding(run, saved):
    identity = saved["frozen"]["identity"]
    fields = ("seed", "policy_sha256", "plan_sha256")
    require(run.get("execution_uid", identity["execution_uid"]) == identity["execution_uid"]
            and all(run.get(key, saved[key]) == saved[key] for key in fields),
            "live exploration run binding mismatch")
    if run.get("interactive") is True or saved.get("approval_mode") == "interactive":
        require(run.get("interactive") is True and saved.get("approval_mode") == "interactive"
                and run.get("execution_uid") == identity["execution_uid"]
                and all(key in run for key in fields) and run.get("seed_source") == saved["seed_source"]
                and is_hash(run.get("plan_sha256"))
                and run.get("review_expires_at") == saved["review_expires_at"],
                "live exploration interactive approval binding mismatch")
        reviews = run.get("task_reviews")
        safety = saved["frozen"]["task_safety"]
        require(isinstance(reviews, dict) and reviews
                and (not safety and saved["distribution"]["effective_epsilon"] == "0"
                     or reviews.get(saved["binding"]) == _digest(safety)),
                "live exploration task approval binding mismatch")


def checked_assignment(record):
    saved = record.get("exploration_live")
    if saved is None and "exploration_live_sha256" not in record:
        return None
    try:
        require(saved["kind"] == RECORD and _digest(saved) == record["exploration_live_sha256"],
                "invalid live exploration record digest")
        frozen = saved["frozen"]
        identity = frozen["identity"]
        require(all(identity[k] == record[k] for k in exploration.IDENTITY_KEYS),
                "live exploration decision identity mismatch")
        require(encode(exploration.freeze(record, execution_uid=identity["execution_uid"],
                                          task_safety=frozen["task_safety"], shadow=True)) == encode(frozen),
                "live exploration baseline binding mismatch")
        check_run_binding(record.get("exploration_live_run") or {}, saved)
        policy = exploration.Config(**saved["protocol"]["policy"], seed=saved["seed"])
        require(saved["protocol"]["kind"] == RECORD and saved["policy_sha256"] == _digest(saved["protocol"])
                and saved["configured_epsilon"] == policy.epsilon and saved["seed_source"] in ("operator", "system"),
                "invalid live exploration policy binding")
        pool, probabilities = distribution(frozen, policy, saved["protocol"], saved["state_at_draw"])
        key = exploration._random_input(identity, policy.seed)
        draw = saved["randomisation"]["draw"]
        exploration._validate_draw(pool, probabilities, key, draw)
        proposed = exploration._selection(pool, probabilities, draw)
        actual = proposed or pool["baseline_preferred"]
        actual_profile = record["actual"]
        explored = actual in pool["eligible_alternatives"]
        reserved = (str(_money(candidates(record)[actual]["budget_admission"]["candidate_reservation_usd"]))
                    if explored else "0")
        require(pool == saved["pool"] and probabilities == saved["distribution"]
                and key == saved["randomisation"]["input_sha256"] and proposed == saved["proposal_candidate"]
                and probabilities["probabilities"].get(proposed) == saved["proposal_propensity"]
                and saved["selected_profile"] == spec(record["selection"]["profile"]) == actual
                and (actual_profile is None or spec({k: actual_profile[k] for k in ("backend", "model", "effort")}) == actual)
                and saved["count_consumed"] == int(explored) and saved["exploration_assignment"] is explored
                and saved["reserved_usd"] == reserved,
                "inconsistent live exploration selection")
        if "support_slots" in saved:
            slots = saved["support_slots"]
            require(type(saved["ordinary_store"]) is bool
                    and set(slots) == {p for p, mass in probabilities["probabilities"].items() if mass != "0"}
                    and all(isinstance(slot, str) and slot for slot in slots.values())
                    and len(set(slots.values())) == len(slots)
                    and (actual not in slots or slots[actual] == record["selection"]["slot"]),
                    "invalid live exploration support slots")
        return saved
    except (TypeError, LookupError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("invalid live exploration record") from exc


def attribution(record, saved):
    actual = record["actual"] or {}
    journal = record.get("exploration_authorization")
    authorization = None
    if journal is not None:
        require(journal["attempt_id"] == actual.get("attempt_id")
                and journal["assignment_sha256"] == record["exploration_live_sha256"]
                and _digest(journal) == record.get("exploration_authorization_sha256"),
                "invalid live authorisation binding")
        authorization = journal["status"]
    allowed_to_launch = {"identity_mapping", "uncertified_action_mapping", "review_changed_baseline",
                         "unqualified_baseline"}
    require(actual.get("process_started") is not True or authorization in allowed_to_launch,
            "started live attempt lacks dispatch authorisation")
    require(not saved["exploration_assignment"] or authorization not in (
        "review_changed_baseline", "unqualified_baseline"), "invalid exploratory authorisation")
    computed = outcome_facts(saved, authorization, actual.get("process_started"))
    stored = actual.get("exploration_outcome")
    if stored is not None and authorization is not None:
        require(stored == computed, "invalid live action propensity facts")
    return computed


def outcome_facts(saved, authorization, started):
    # A selected action or authorization alone is not evidence of an invocation.
    reason = ("not_authorized" if authorization is None else authorization
              if authorization != "identity_mapping" else
              "process_not_started" if started is False else "process_start_unknown" if started is None else None)
    return {"actual_action_propensity": saved["proposal_propensity"] if reason is None else None,
            "propensity_status": reason or "exact_authorised_assignment",
            "process_started": started, "authorization": authorization}
