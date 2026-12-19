"""Single-request operator boundary for ordinary hardened Rules windows."""

import argparse
import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import time
from threading import Event
from base64 import urlsafe_b64encode
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout, suppress
from functools import partial
from hashlib import sha256
from importlib.metadata import distribution
from pathlib import Path
from tempfile import TemporaryFile
from zipfile import ZipFile

from . import cache
from . import benchmark_manifest, cli, codex_hardened, evidence_collection, gitutil, provider_policy, public_validation, registry
from .calibration import canonical, digest as document_digest
from .codex_rules import Backend, accounted_usage
from .config import Config
from .evidence_archive import Archive, sealed, verify
from .evidence_db import native_link, validated_records
from .evidence_ingestion import ingest
from .isolation import OfflineIsolation, workspace_manifest
from .planner import parse_plan, split_review
from .routing_usage import report
from .store import Store, validate_database
from .supervisor import Supervisor
from .validation_snapshot import allowed
from .profiles import parse_spec

PROVENANCE = "observational"
PROFILE = "codex:gpt-6-luna:high"
REGISTRY = "5f50e6cc54e9177b78fea909197d99d24510842116702479dd842cea03f4bbf3"
QUOTE = 0.065
CAP = 0.195
INPUT_TOKENS = 100_000
OUTPUT_TOKENS = 20_000
ROLES = ("planner", "worker", "reviewer")
LIMIT = 1024 * 1024
POLICY_SECONDS = 90 * 60
MIN_VERIFICATION = 67 * 60
MIN_DISPATCH = 65 * 60
DEFAULT_CHECKOUT_MAX_BYTES = 256 * 1024**2
REQUEST_FIELDS = frozenset(("class", "goal", "workspace", "base", "source", "baseline_sha256", "baseline_failure",
                            "test", "test_sha256", "revision", "record_sha256", "policy_sha256", "bundle_sha256",
                            "observer_sha256", "resources"))
OPTIONAL_REQUEST_FIELDS = frozenset(("runtime_contract", "checkout_max_bytes", "assignment"))


class OperatorStopped(RuntimeError):
    """An explicit operator stop before another admission."""


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(data):
    return sha256(data).hexdigest()


def installed_record():
    package = distribution("orch")
    files = package.files or []
    record, = (p for p in files if str(p).endswith(".dist-info/RECORD"))
    require(package.locate_file("orch/routine.py").resolve() == Path(__file__).resolve()
            and any(str(p) == "orch/routine.py" for p in files), "wrong installed package")
    for path in files:
        if path.hash is not None:
            data = path.locate().read_bytes()
            require(path.hash.mode == "sha256" and len(data) == path.size
                    and urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=") == path.hash.value,
                    "installed RECORD mismatch")
    return digest(record.locate().read_bytes())


def raw_attempt(row):
    return digest(json.dumps(dict(row), sort_keys=True, allow_nan=False).encode())


def reservation(store, row, role):
    decision = store.routing_decision(row["routing_decision_id"])
    admission = decision["selection"]["admission"]
    require(role == row["role"] and admission["candidate_reservation_usd"] == QUOTE and
            admission["review_reservation_usd"] == (0 if role == "reviewer" else QUOTE),
            "missing reservation")
    return decision



def validate_benchmark_profiles(profiles):
    """Check the same native profile envelope at preparation and dispatch."""
    require(profiles["planner"] == profiles["reviewer"] == PROFILE, "wrong fixed benchmark roles")
    baseline, = parse_spec(PROFILE)
    worker, = parse_spec(profiles["worker"])
    require(worker.spec == profiles["worker"] and worker.backend == baseline.backend
            and worker.model == baseline.model and worker.effort in ("high", "low"),
            "unsupported benchmark Worker profile")


def save(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, sort_keys=True, indent=2, allow_nan=False)
        stream.write("\n")
    return digest(path.read_bytes())


def read_json(data):
    return json.loads(data, object_pairs_hook=registry._object, parse_constant=registry._constant)


def artifact(path):
    identity = public_validation._source(path)
    require(identity is not None, "invalid source")
    return identity


def complete_checkout(project, base, inventory):
    types = {os.fsencode(name): stat.S_IFMT(mode) for name, (mode, _) in inventory.items()}
    git_types = {b"100644": stat.S_IFREG, b"100755": stat.S_IFREG,
                 b"120000": stat.S_IFLNK, b"160000": stat.S_IFDIR}
    # Git status can omit sparse or skip-worktree paths. Compare Git's tree
    # with the inventory, allowing up to 80 bytes of ls-tree metadata per path
    # (mode, type, SHA-256 object ID, separators and NUL).
    limit = sum(len(name) + 80 for name in types)
    with subprocess.Popen(("/usr/bin/git", "ls-tree", "-rz", base), cwd=project,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        data = process.stdout.read(limit + 1)
        if len(data) > limit:
            process.kill()
            return False
        if process.wait() != 0:
            return False
    for entry in data.split(b"\0")[:-1]:
        metadata, _, name = entry.partition(b"\t")
        mode = metadata.split(b" ", 1)[0]
        if types.get(name) != git_types.get(mode, 0):
            return False
    return True


def approval(root, name, value, *, check=None):
    path = root / f"{name}.json"
    approval_path = root / f"approve-{name}.sha256"
    require(not os.path.lexists(approval_path), "stale operator approval")
    expected = save(path, value)
    print(f"Review {path} and approve SHA-256 {expected}", flush=True)
    deadline = time.monotonic() + 600
    while not approval_path.exists():
        if check is not None:
            check()
        require(not (root / "STOP").exists() and time.monotonic() < deadline, "approval stopped")
        time.sleep(0.25)
    if check is not None:
        check()
    require(not (root / "STOP").exists() and time.monotonic() < deadline, "approval stopped")
    require(approval_path.is_file() and not approval_path.is_symlink()
            and approval_path.read_text().strip() == expected and digest(path.read_bytes()) == expected,
            "operator approval mismatch")
    return expected


def owned_plan(text, name):
    proposal = read_json(text)
    tasks = proposal["tasks"]
    require(isinstance(tasks, list) and len(tasks) == 1, "expected exactly one Planner task")
    task = tasks[0]
    require(task["files"] == [name] and task.get("depends_on", []) == []
            and task.get("agent") in (None, "codex"), "invalid Planner ownership")
    parsed, = parse_plan(text, 1)
    require(parsed.files == [name] and not parsed.depends_on, "Planner interpretation mismatch")
    return proposal


class RoutineBackend(Backend):
    def __init__(self, *args, routine, role, **kwargs):
        super().__init__(*args, role=role, **kwargs)
        self.routine = routine
        self.role = role
        self.actions = []
        self.active = None
        self.seen = set()

    @contextmanager
    def launcher(self, command, cwd, *, read_only):
        run = self.routine
        require(self.invocation.parent and self.invocation.parent.runtime == run.runtime_contract
                and cwd == run.project and read_only == self.workspace_read_only
                and read_only == (self.role != "worker"),
                "unexpected launch boundary")
        run.check_workspace()
        with super().launcher(command, cwd, read_only=read_only) as (argv, fds):
            run.check_current()
            if self.role == "planner":
                if run.batch_guard is not None:
                    run.batch_guard.admit(run, self.role, self.invocation, run.profiles[self.role])
                yield argv, fds
                return
            require(self.validation.binding() == run.runtime, "validation runtime changed")
            with self.validation_events.observed_launch(
                    argv, cwd, observer=run.observer, artifact=run.source, log=run.root / f"{self.role}.log",
                    approved_source=run.delivery or run.initial, fixture_sha256=run.request["test_sha256"],
                    inspection=run.inspection(self.role), baseline=self.role == "worker" and run.baseline) as traced:
                if run.batch_guard is not None:
                    run.batch_guard.admit(run, self.role, self.invocation, run.profiles[self.role])
                yield traced, fds

    def handle(self, obj, state, result):
        super().handle(obj, state, result)
        event = obj.get("type")
        if event not in ("item.started", "item.updated", "item.completed"):
            return
        item = obj["item"]
        kind = item.get("type")
        if kind in ("agent_message", "reasoning"):
            return
        identifier = item.get("id")
        require(isinstance(identifier, str) and identifier and identifier not in self.seen, "duplicate action")
        if kind == "command_execution":
            action = "validate" if public_validation.matches_command(
                item.get("command"), public_validation.COMMAND) else "inspect"
        elif kind == "file_change":
            change, = item["changes"]
            require(change["kind"] == "update" and change["path"] in (self.routine.name, str(self.routine.source)),
                    "invalid edit")
            action = "edit"
        else:
            raise ValueError("unexpected tool")
        sequence = self.routine.sequence(self.role)
        require(sequence[:len(self.actions) + 1] == self.actions + [action], "unexpected tool sequence")
        pair = identifier, action
        if event == "item.started":
            require(self.active is None and item["status"] == "in_progress", "overlap")
            self.active = pair
        elif event == "item.updated":
            require(self.active == pair, "unexpected update")
        else:
            if action == "edit":
                require(self.active in (None, pair) and item["status"] == "completed", "invalid edit completion")
            else:
                require(self.active == pair, "unpaired command")
            self.active = None
            self.seen.add(identifier)
            self.actions.append(action)


class RoutineSupervisor(Supervisor):
    def __init__(self, *args, routine, **kwargs):
        super().__init__(*args, **kwargs)
        self.routine = routine
        self.roles = []
        self.current_backend = None
        self.current_attempt_id = None

    def log(self, msg):
        guard = self.routine.batch_guard
        if guard is not None:
            phase = "genuine dispatch" if self.routine.verified else "call-free admission probe"
            msg = f"{guard.context}{phase} · {msg}"
        super().log(msg)

    def _attempt_row(self, attempt_id):
        row, = (row for row in self.store.attempts(self.run_id) if row["id"] == attempt_id)
        return row

    def _codex_backend(self, invocation, root, cwd, *, role, attempt_id, before_launch):
        self.routine.check_current()
        require(self._shadow.snapshot.content_hash == REGISTRY, "Registry changed")
        reservation(self.store, self._attempt_row(attempt_id), role)
        self.current_attempt_id = attempt_id
        self.current_backend = RoutineBackend(self.cfg, invocation, root, cwd, role=role,
                                              routine=self.routine, before_launch=before_launch)
        return self.current_backend

    async def _attempt(self, role, slot, prompt, task, **kwargs):
        run = self.routine
        require(run.verified and tuple(self.roles + [role]) == ROLES[:len(self.roles) + 1]
                and slot.profile.spec == run.profiles[role] and self._rules_codex, "unexpected dispatch")
        run.check_current()
        self.roles.append(role)
        if role == "worker":
            require(task and task.planned.files == [run.name] and not task.planned.depends_on, "wrong task")
            if run.unattended_descriptor is not None:
                descriptor = run.unattended_descriptor
                require(run.deterministic_approval is not None and task.planned.key == descriptor["id"]
                        and task.planned.title == descriptor["title"] and task.planned.prompt == descriptor["prompt"],
                        "deterministic Planner scope changed")
        self.current_backend = None
        self.current_attempt_id = None
        run.progress(f"Local Run #{self.run_id} · {role} started")
        result = await super()._attempt(role, slot, prompt + "\n\n" + run.instructions(role), task, **kwargs)
        require(result.ok and self.current_backend and self.current_backend.active is None
                and self.current_backend.actions == run.sequence(role),
                "incomplete routine attempt")
        require(self.current_attempt_id == slot.attempt_id, "attempt identity changed")
        row = self._attempt_row(self.current_attempt_id)
        if role != "planner":
            run.logs[f"{role}.log"] = self.current_backend.validation_events.log_sha256
        run.check_attempt(self.store, row, role, task.id if task else None)
        run.attempts[row["id"]] = row["result_json"]
        if run.unattended_descriptor is not None:
            run.attempt_snapshots[row["id"]] = dict(row)
        run.check_workspace()
        if role == "planner":
            plan = owned_plan(result.text, run.name)
            if run.unattended_descriptor is None:
                await run.approve_plan(plan)
            else:
                run.admit_plan(plan, result.text)
        elif role == "reviewer":
            answer, scores, rework = split_review(result.text)
            require(not rework and answer.strip().splitlines()[-1] == "APPROVE", "review declined")
            if run.unattended_descriptor is not None:
                require(scores.keys() <= self.tasks.keys(), "review scores exceed the frozen task scope")
                for key, score in scores.items():
                    # Supervisor persists exactly this score on the accepted Worker row.
                    worker = run.attempt_snapshots[self.tasks[key].ok_attempt_id]
                    worker.update(reviewer_score=score, reviewer_attempt_id=row["id"])
        run.check_current()
        run.progress(f"Local Run #{self.run_id} · {role} {row['status']} · native exit {row['exit_code']}")
        return result

    async def _work(self, task, slot):
        result = await super()._work(task, slot)
        if result.ok:
            # Supervisor has now merged the parsed RESULT and recorded worker timing.
            # Only that specific handoff may change the captured result payload.
            row = self._attempt_row(task.ok_attempt_id)
            self.routine.check_attempt(self.store, row, "worker", task.id)
            before = self.routine.attempts[row["id"]]
            final = row["result_json"]
            if task.result:
                expected = read_json(before) | task.result
                require(canonical(read_json(final)) == canonical(expected), "worker handoff changed")
            else:
                require(final == before, "worker attempt changed")
            self.routine.attempts[row["id"]] = final
            if self.routine.unattended_descriptor is not None:
                _, tag, payload = result.text.rpartition("RESULT:")
                require(tag and task.result, "missing structured Worker RESULT")
                handoff = read_json(payload.strip().removesuffix("```").strip())
                require(isinstance(handoff, dict) and handoff.keys() == {"summary", "interface", "open_issues"}
                        and isinstance(handoff["summary"], str) and handoff["summary"].strip()
                        and isinstance(handoff["interface"], str) and isinstance(handoff["open_issues"], list)
                        and all(isinstance(issue, str) for issue in handoff["open_issues"])
                        and canonical(handoff) == canonical(task.result), "invalid structured Worker RESULT")
                persisted = dict(row)
                original = self.routine.attempt_snapshots[row["id"]]
                handoff = {"result_json", "execution_finished_at", "execution_span_ms"}
                require(all(persisted[key] == value for key, value in original.items() if key not in handoff),
                        "worker attempt changed outside handoff")
                self.routine.attempt_snapshots[row["id"]] = persisted
        return result


class Routine:
    def __init__(self, request, approved, *, batch_guard=None):
        self.batch_guard = batch_guard
        self.case = request.parent
        require(request == request.resolve(strict=True) and request.name == "request.json"
                and self.case.stat().st_mode & 0o077 == 0 and Path.home() == self.case / "home",
                "use a private case with a dedicated home")
        with provider_policy._trusted_directory(self.case):
            data = request.read_bytes()
        require(digest(data) == approved, "request approval mismatch")
        self.request = read_json(data)
        require(isinstance(self.request, dict) and REQUEST_FIELDS <= self.request.keys()
                and self.request.keys() <= REQUEST_FIELDS | OPTIONAL_REQUEST_FIELDS, "invalid request fields")
        self.checkout_max_bytes = self.request.get("checkout_max_bytes", DEFAULT_CHECKOUT_MAX_BYTES)
        self.root = self.case / "run"
        self.project = Path(self.request["workspace"])
        self.name = self.request["source"]
        self.source = self.project / self.name
        self.baseline = self.request["baseline_failure"]
        self.observer = self.case / "observer"
        self.verified = False
        self.profiles = dict.fromkeys(ROLES, PROFILE)
        self.assignment = self.request.get("assignment")
        self.benchmark_binding = None
        self.verifications = {}
        self.verification_diagnostics = {}
        self.functional = None
        self.final_packet = None
        self.stop_digest = None
        self.logs = {}
        self.attempts = {}
        self.attempt_snapshots = {}
        self.unattended_descriptor = None
        self.deterministic_approval = None
        self.admissions = []
        self.batch_account = None
        self.delivery = None
        require(self.project == self.project.resolve(strict=True) and (self.project.is_relative_to("/tmp") or cache.is_checkout(self.project))
                and not self.case.is_relative_to(self.project) and not self.project.is_relative_to(self.case)
                and self.project.stat().st_mode & 0o077 == 0, "unsafe workspace")
        require(allowed(self.name) and type(self.baseline) is bool
                and self.request["class"] in ("defect", "maintenance")
                and self.request["goal"].strip() and self.request["goal"] != "-", "ineligible task")
        self.test = self.request["test"]
        require(Path(self.test).name == self.test and self.test.startswith("test_") and self.test.endswith(".py")
                and not (self.project / self.test).is_symlink() and (self.project / self.test).is_file(),
                "wrong test scope")
        self.initial = artifact(self.source)
        self.workspace = codex_hardened.workspace_identity(self.project)
        self.inventory = workspace_manifest(self.project, max_bytes=self.checkout_max_bytes)
        base = self.request["base"]
        require(self.initial[0] == self.request["baseline_sha256"]
                and self.inventory[self.test][1] == self.request["test_sha256"]
                and gitutil.head_commit(self.project) == base
                and complete_checkout(self.project, base, self.inventory)
                and not gitutil.git(self.project, "--no-optional-locks", "status", "--porcelain",
                                    "--ignored", "--untracked-files=all"), "baseline mismatch")
        self.root.mkdir(mode=0o700)
        self.logs["scope.json"] = save(self.root / "scope.json", sealed({
            "approval": approved, "checkout_max_bytes": self.checkout_max_bytes, "tree": self.inventory,
            "source": self.initial, "workspace": self.workspace}))

    def check_workspace(self):
        expected = self.inventory.copy()
        if self.delivery:
            expected[self.name] = (expected[self.name][0], self.delivery[0])
        require(codex_hardened.workspace_identity(self.project) == self.workspace
                and workspace_manifest(self.project, max_bytes=self.checkout_max_bytes) == expected
                and artifact(self.source) == (self.delivery or self.initial),
                "workspace or delivery drift")

    def approve(self, name, packet, *, cancelled=None):
        if self.batch_guard is None and cancelled is None:
            return approval(self.root, name, packet)

        def check():
            if cancelled is not None and cancelled.is_set():
                raise OperatorStopped("operator interrupted the approval wait")
            if self.batch_guard is not None:
                self.batch_guard.check()

        return approval(self.root, name, packet, check=check)

    async def approve_plan(self, packet):
        cancelled = Event()
        try:
            return await asyncio.to_thread(self.approve, "plan", packet, cancelled=cancelled)
        finally:
            cancelled.set()

    def admit_plan(self, plan, observed):
        self.check_current()
        # No alternate key, string coercion, or parser recovery expands this authority.
        require(canonical(plan) == canonical({"tasks": [self.unattended_descriptor]}),
                "Planner proposal differs from frozen descriptor")
        require(not os.path.lexists(self.root / "approve-plan.sha256")
                and not os.path.lexists(self.root / "approve-review.sha256"), "manual approval in unattended case")
        raw = observed.encode()
        require(len(raw) <= LIMIT, "oversized Planner proposal")
        with (self.root / "plan.json").open("xb") as stream:
            stream.write(raw)
        self.logs["plan.json"] = digest(raw)
        decision = sealed({"method": benchmark_manifest.DETERMINISTIC,
                           "contract": benchmark_manifest.UNATTENDED_CONTRACT,
                           "authority": self.batch_guard.approved, "batch": self.assignment["batch"],
                           "cell": self.assignment["cell"], "proposal": self.logs["plan.json"],
                           "descriptor": document_digest(self.unattended_descriptor)})
        self.logs["plan-decision.json"] = save(self.root / "plan-decision.json", decision)
        self.deterministic_approval = {k: decision[k] for k in ("method", "contract", "authority", "batch", "cell")}
        self.deterministic_approval["planner"] = decision["sha256"]
        print(f"Deterministic Planner admission {decision['sha256']}", flush=True)

    def progress(self, message):
        if self.batch_guard is not None:
            self.batch_guard.progress(message)

    def check_current(self):
        if self.batch_guard is not None:
            self.batch_guard.check()
        if self.unattended_descriptor is not None and self.batch_account is not None:
            require(self.batch_account.current(Config(cwd=self.project)), "unattended account changed")
        require(not os.path.lexists(self.root / "STOP") and self.expires > time.time(), "dispatch stopped")
        require(all(digest((self.root / name).read_bytes()) == expected for name, expected in self.logs.items()),
                "routine evidence changed")
        if self.assignment:
            require(digest((self.case / "registry.json").read_bytes()) == self.registry_bytes, "Registry changed")
        require(codex_hardened._identity(self.observer)[1] == self.request["observer_sha256"],
                "observer changed")

    def sequence(self, role):
        if role == "planner":
            return []
        if role == "worker":
            return ["inspect"] + (["validate"] if self.baseline else []) + ["edit", "validate"]
        return ["inspect", "validate"]

    def inspection(self, role):
        if role == "worker":
            return f"/usr/bin/git show HEAD:{self.name}"
        return f"/usr/bin/git diff --no-ext-diff --no-textconv HEAD -- {self.name}"

    def instructions(self, role):
        if role == "planner":
            if self.unattended_descriptor is not None:
                return ("Return exactly this frozen task descriptor as JSON. No tools or other text.\n"
                        + json.dumps({"tasks": [self.unattended_descriptor]}))
            return f"Return exactly one dependency-free task owning only {self.name}. JSON only. No tools."
        prompt = f"First inspect with exactly {self.inspection(role)}. "
        validate = f"Run exactly {public_validation.COMMAND}. "
        if role == "worker":
            if self.baseline:
                prompt += validate + "Expect exit 1. "
            prompt += f"Use apply_patch once to update only {self.name}. "
        prompt += validate + "Expect exit 0. No other tool calls. Stop on any discrepancy."
        if role == "reviewer":
            prompt += " End the answer before SCORES with a line APPROVE only if accepted, otherwise REJECT."
        return prompt

    def check_attempt(self, store, row, role, task_id):
        profile = self.profiles[role]
        require(f'{row["backend"]}:{row["model"]}:{row["effort"]}' == profile
                and row["role"] == role and row["task_id"] == task_id and row["session_id"]
                and row["status"] == "ok" and row["exit_code"] == 0 and row["retry_reason"] is None,
                "attempt mismatch")
        facts = read_json(row["result_json"])["_execution_facts"]
        request = facts["codex_request"]
        require(request["status"] == "ok" and request["locally_confirmed"] == request["requested"]
                and request["requested"] == dict(model=row["model"], effort=row["effort"])
                and request["api_equivalent_usd"] is not None and request["api_equivalent_usd"] <= QUOTE
                and facts["process"]["termination"] == "exit", "incomplete execution evidence")
        if getattr(self.batch_guard, "alias_qualification", None):
            identity = facts["identity"]
            require(not any(identity.get(f"{field}_conflict") for field in ("model", "version", "effort"))
                    and identity.get("model") in (None, row["model"])
                    and identity.get("effort") in (None, row["effort"]),
                    "runtime-reported alias identity or effort disagrees with approval")
        reservation(store, row, role)
        if role == "planner":
            return
        record = facts["public_validation"]
        inspection = record["inspection"]
        require(inspection["command"] == self.inspection(role) and inspection["exit_code"] == 0
                and len(inspection["output_sha256"]) == sha256().digest_size * 2, "missing inspection")
        require(record["diagnostics"] == ["matched_command_pair"] and record["runtime"] == self.runtime
                and record["role"] == role and record["task_id"] == task_id and record["run_id"] == row["run_id"]
                and record["attempt_id"] == row["id"] and record["root_session_id"] == row["session_id"]
                and record["workspace"] == str(self.project) and record["workspace_identity"] == list(self.workspace),
                "validation evidence mismatch")
        if role == "worker" and self.delivery is None:
            self.delivery = artifact(self.source)
            require(self.delivery[0] != self.initial[0], "empty delivery")
        expected = [(1, self.initial)] if self.baseline and role == "worker" else []
        expected.append((0, self.delivery))
        for command, (code, source) in zip(record["commands"], expected, strict=True):
            require(command["termination"] == "exit" and command["exit_code"] == code
                    and (command["artifact_sha256"], command["artifact_identity"]) == source,
                    "wrong validator outcome or artifact")

    def resource(self, name):
        path = self.case / name
        require(path.resolve(strict=True) == path and path.is_file(), "invalid operator resource")
        data = path.read_bytes()
        require(data and digest(data) == self.request["resources"][name], f"{name} digest mismatch")
        return data

    def bind_assignment(self):
        require(isinstance(self.assignment, dict) and self.assignment.keys() == {"archive", "batch", "cell"},
                "invalid benchmark assignment")
        path = Path(self.assignment["archive"])
        require(path.is_absolute() and not path.is_relative_to(self.project) and not path.is_relative_to(self.case)
                and not self.project.is_relative_to(path) and not self.case.is_relative_to(path),
                "unsafe benchmark archive")
        with Archive(path) as archive:
            plan, cell = benchmark_manifest.routine_assignment(archive, self.assignment["batch"], self.assignment["cell"])
            require(archive.manifest["mode"] == PROVENANCE, "benchmark archive provenance mismatch")
        scope = plan["scope"]
        unattended = scope["protocol"] == benchmark_manifest.UNATTENDED
        require(unattended == bool(self.batch_guard and self.batch_guard.unattended),
                "unattended mode requires matching batch authority")
        if unattended:
            self.unattended_descriptor = cell["planner_descriptor"]
            require(self.unattended_descriptor["files"] == [self.name]
                    and self.unattended_descriptor["prompt"] == self.request["goal"],
                    "frozen descriptor is outside the request scope")
        require(scope.get("record") == self.request["record_sha256"]
                and scope.get("observer") == self.request["observer_sha256"], "benchmark release binding mismatch")
        require(scope["implementation"] == self.request["revision"] and scope["registry"] == REGISTRY
                and scope["runtime"] == document_digest(self.runtime_contract)
                and cell["seed_commit"] == self.request["base"] and cell["goal"] == document_digest(self.request["goal"])
                and cell["fixture"] == benchmark_manifest.fixture(self.request)
                and cell["evaluator"] == benchmark_manifest.evaluator(self.request["resources"]),
                "benchmark task binding mismatch")
        self.benchmark_binding = {"batch": plan["sha256"], "cell": cell["id"],
                                  "family": cell["family"], "window": cell["window"]}
        self.profiles = {role: cell["config"][role] for role in ROLES}
        validate_benchmark_profiles(self.profiles)
        amount = sum(len(ROLES) + benchmark_manifest.verification_count(c["config"]) for c in plan["cells"])
        require(amount * round(QUOTE * 1000) <= scope["max_admission_mills"], "benchmark exceeds admission cap")

    def claim_assignment(self):
        with Archive(Path(self.assignment["archive"])) as archive, archive.import_lock():
            batch, cell = self.assignment["batch"], self.assignment["cell"]
            for row in benchmark_manifest.status(archive, batch):
                if row["cell"] == cell:
                    break
                require(row["status"] == "recorded", "prior benchmark assignment did not complete")
                previous = archive.read(f"result-{batch}-{row['cell']}.json")
                require(previous["measurement"]["stage"] == "completed", "prior benchmark assignment stopped")
            require(benchmark_manifest.claim(archive, batch, cell), "benchmark assignment already claimed")

    def preflight(self):
        require(gitutil.orch_commit() and gitutil.orch_commit() == self.request["revision"], "wrong installation")
        require(installed_record() == self.request["record_sha256"], "unapproved installation")
        for name in ("rollback.whl", "rollback-report.json", "runner.py", "inputs", "expected"):
            self.resource(name)
        with ZipFile(self.case / "rollback.whl") as wheel:
            old = wheel.read("orch/data/source-revision.txt").decode().strip()
        rehearsal = read_json(self.resource("rollback-report.json"))
        require(rehearsal == {"revision": self.request["revision"], "rollback": old, "status": "passed"}
                and old != self.request["revision"], "missing rollback rehearsal")
        self.runtime_contract = self.request.get("runtime_contract", codex_hardened.RUNTIME)
        if "assignment" in self.request:
            self.bind_assignment()
            registry_path = self.case / "registry.json"
            self.registry_bytes = digest(registry_path.read_bytes())
            self.registry_snapshot = registry.load(registry_path)
            require(self.registry_snapshot.content_hash == REGISTRY, "Registry changed")
        policy, status = codex_hardened.inspect_policy(
            provider_policy.Selection(self.case / "policy.json", self.request["policy_sha256"]), self.project,
            runtime=self.runtime_contract)
        document = read_json(policy.canonical)
        self.expires = document["expires_at"]
        require(status == "approved" and self.expires - document["reviewed_at"] == POLICY_SECONDS,
                "provider policy invalid")
        self.check_current()
        require(CAP >= len(ROLES) * QUOTE, "insufficient budget")
        selection = public_validation.Selection(self.case / "bundle.zip", self.request["bundle_sha256"], (self.test,))
        self.runtime = public_validation.preflight(Config(cwd=self.project, workspace="shared"), selection)["runtime"]
        self.common = ["--codex-execution", "hardened", "--registry", str(self.case / "registry.json"),
                       "-C", str(self.project), "--provider-policy", str(self.case / "policy.json"),
                       "--approve-provider-policy", policy.sha256, "--validation-bundle", str(selection.path),
                       "--approve-validation-bundle", selection.sha256, "--validation-test", self.test]
        self.capabilities("before")
        preview = self.root / "preflight"
        preview.mkdir(mode=0o700)
        require(self.dispatch(preview, "synthetic") == 1, "unexpected preflight result")
        with closing(Store(preview / "execution.db", read_only=True)) as store:
            require(store.run(1)["status"] == "failed" and not store.tasks(1) and not store.attempts(1),
                    "preflight attempted dispatch")
            decision, = store.conn.execute("SELECT decision_json FROM routing_decisions")
            candidate, = read_json(decision[0])["candidates"]
            require(set(candidate["reasons"]) == {"attestation_missing", "capability_unknown",
                    "candidate_cost_unknown", "review_cost_unknown", "prediction_unavailable"},
                    "preflight gate failed")
        self.progress("Call-free admission refusal confirmed as expected · no model attempts")

    @contextmanager
    def capture_verification(self, operation, output, profiles):
        if not self.assignment or operation != "verify":
            yield
            return
        path = self.root / output.replace(".json", ".stderr")
        try:
            with path.open("x") as stream, redirect_stderr(stream):
                yield
        finally:
            self.logs[path.name] = digest(path.read_bytes())
            for line in path.read_bytes().splitlines():
                with suppress(ValueError):
                    item = read_json(line)
                    if isinstance(item, dict) and item.get("kind") == "codex_shared_edit_verification":
                        self.verification_diagnostics[profiles[0]] = item
                        counts = item["observations"].get("token_counts") or {}
                        fields = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
                        tokens = {field: counts.get(field) for field in fields}
                        total, cached, written, output_tokens = tokens.values()
                        cost = None
                        if (item["observations"].get("usage_status") == "complete"
                                and all(type(value) is int and value >= 0 for value in (total, cached, output_tokens))
                                and (written is None or type(written) is int and written >= 0)
                                and cached + (written or 0) <= total):
                            profile, = parse_spec(profiles[0])
                            cost = accounted_usage(self.registry_snapshot, profile, {
                                "status": "complete", "input_tokens": total, "cache_read_tokens": cached,
                                "cache_write_tokens": written, "output_tokens": output_tokens})
                        item["api_equivalent_usd"] = cost
                        item["wall_ms"] = None

    def routing(self, operation, output, options, profiles):
        with (self.root / output).open("x") as stream, redirect_stdout(stream), self.capture_verification(operation, output, profiles):
            args = ["routing", operation, *self.common, "--auth", "subscription",
                    *[item for profile in profiles for item in ("--agent", profile)], *options]
            if self.batch_guard is not None and operation == "verify":
                rc = cli.main(args, verification_admit=lambda invocation, profile: self.batch_guard.admit(
                    self, "verification", invocation, profile.spec))
            elif self.batch_guard is not None and operation == "capabilities":
                rc = cli.main(args, account_check=partial(self.batch_guard.check_invocation, self))
            else:
                rc = cli.main(args)
        require(rc == 0, f"{operation} refused")
        return read_json((self.root / output).read_bytes())

    def capabilities(self, stage):
        profiles = tuple(dict.fromkeys(self.profiles.values()))
        caps = self.routing("capabilities", f"{stage}.json", ["--json"], profiles)
        require(caps["account_binding"] == "account_binding_available" and not caps["configuration_blockers"]
                and caps["registry_hash"] == REGISTRY and caps["public_validation"] == self.runtime
                and caps["provider_policy_sha256"] == self.request["policy_sha256"]
                and caps["runtime_contract"] == self.runtime_contract
                and [profile["profile"] for profile in caps["profiles"]] == list(profiles),
                "capability mismatch")
        for profile in caps["profiles"]:
            require(profile["planning_quote_usd"] == QUOTE
                    and profile["registry_status"] == "codex_requested_profile_listed", "profile not approved by Registry")
            if stage == "before":
                require(profile["status"] == "attestation_missing", "receipt store must be fresh")
        return {profile["profile"]: profile for profile in caps["profiles"]}

    def verify(self):
        profiles = tuple(dict.fromkeys(self.profiles.values()))
        for index, spec in enumerate(profiles):
            self.check_current()
            self.check_workspace()
            started = time.time()
            require(self.expires - started >= MIN_VERIFICATION, "verification margin")
            self.progress(f"Verification {index + 1}/{len(profiles)} · {spec}")
            name = "receipt.json" if index == 0 else f"receipt-{index}.json"
            receipt = self.routing("verify", name, ["--scope", "shared-edit", "--qualify-runtime",
                                   self.runtime_contract, "--estimate-usd", str(QUOTE), "--confirm-model-call"], (spec,))
            require(receipt["verified_at"] >= started and receipt["scope"] == "hardened_shared_edit"
                    and receipt["profile"] == spec and receipt["runtime_contract"] == self.runtime_contract,
                    "fresh receipt required")
            self.verifications[spec] = receipt
            if self.assignment:
                self.logs[name] = digest((self.root / name).read_bytes())
            self.expires = min(self.expires, receipt["expires_at"])
            self.progress(f"Verification {index + 1}/{len(profiles)} · verified")
        self.check_receipts("after")
        require(self.expires - time.time() >= MIN_DISPATCH, "fresh receipt required")
        self.verified = True

    def check_receipts(self, stage):
        caps = self.capabilities(stage)
        require(caps.keys() == self.verifications.keys()
                and all(profile["status"] == "attestation_request_verified"
                        and profile["receipt"] == self.verifications[spec] for spec, profile in caps.items()),
                "fresh receipt required")

    def dispatch(self, root, provenance):
        from .evidence_scope import case_scope, install

        with (Archive(root / "archive", initialize=provenance, benchmark=self.benchmark_binding) as archive,
              closing(Store(root / "evidence.db")) as evidence):
            if self.benchmark_binding is not None:
                install(evidence.conn, case_scope(archive))
        args = ["--db", str(root / "execution.db"), "run", *self.common, "--router", "rules",
                "--codex-auth", "subscription", "--workspace", "shared", "--topology", "fanout",
                "--backend", "codex", "--agent", self.profiles["worker"], "--planner", self.profiles["planner"],
                *[item for profile in dict.fromkeys(self.profiles.values()) for item in ("--allow-codex-request", profile)],
                "--agents", "1", "--max-tasks", "1", "--max-attempts", "1", "--timeout", "240",
                "--stall-timeout", "150", "--max-cost", str(CAP), "--explore", "0", "--no-tui",
                "--codex-input-tokens", str(INPUT_TOKENS), "--codex-output-tokens", str(OUTPUT_TOKENS),
                "--evidence-db", str(root / "evidence.db"), "--evidence-archive", str(root / "archive"),
                "--", self.request["goal"]]
        return cli.main(args, supervisor_factory=partial(RoutineSupervisor, routine=self))

    def evaluate(self):
        self.check_workspace()
        data = self.source.read_bytes()
        require(digest(data) == self.delivery[0], "evaluation artifact mismatch")
        (self.root / self.name).write_bytes(data)
        with OfflineIsolation.create(self.resource("runner.py")) as sandbox:
            (sandbox.workspace / self.name).write_bytes(data)
            command = ("/usr/bin/python3", "-IB", "-c", "import resource, runpy; "
                       f"resource.setrlimit(resource.RLIMIT_FSIZE, ({LIMIT + 1}, {LIMIT + 1})); "
                       "runpy.run_path('/fixture.py', run_name='__main__')")
            with (sandbox.command(command, sandbox.workspace, read_only=True) as (argv, fds),
                  TemporaryFile(dir=self.root) as output):
                result = subprocess.run(argv, env={}, pass_fds=fds, input=self.resource("inputs"),
                                        stdout=output, stderr=subprocess.DEVNULL, check=False, timeout=30)
                output.seek(0)
                actual = output.read(LIMIT + 1)
        require(result.returncode == 0 and len(actual) <= LIMIT, "independent evaluation incomplete")
        passed = actual == self.resource("expected")
        self.check_workspace()
        proof = save(self.root / "evaluation.json", sealed({"artifact": self.delivery[0],
                     "resources": self.request["resources"], "output": digest(actual), "passed": passed}))
        return passed, proof

    def deterministic_evidence(self, usage, attempts, observation, verdict, proof):
        require(self.deterministic_approval is not None, "missing Planner admission")
        require(not os.path.lexists(self.root / "approve-plan.sha256")
                and not os.path.lexists(self.root / "approve-review.sha256"), "manual approval in unattended case")
        self.check_receipts("publication")
        self.logs["publication.json"] = digest((self.root / "publication.json").read_bytes())
        require(self.verification_diagnostics.keys() == self.verifications.keys()
                and all(v.get("process_started") is True and v.get("cli_exit_code") == 0
                        and v.get("launcher_termination") == "exit" and v.get("result") == "verified"
                        and v.get("observations", {}).get("usage_status") == "complete"
                        and type(v.get("api_equivalent_usd")) in (float, int)
                        and 0 <= v["api_equivalent_usd"] <= QUOTE
                        for v in self.verification_diagnostics.values()), "incomplete verification accounting")
        expected = [("verification", spec) for spec in self.verifications]
        expected.extend((role, self.profiles[role]) for role in ROLES)
        require([(entry["role"], entry["profile"]) for entry in self.admissions] == expected
                and [entry["sequence"] for entry in self.admissions] ==
                    list(range(self.batch_guard.starts - len(expected) + 1, self.batch_guard.starts + 1))
                and [row["role"] for row in usage["attempts"]] == list(ROLES),
                "unreconciled unattended launch accounting")
        self.check_current()
        final = sealed({**self.deterministic_approval, "attempts": attempts, "observation": observation["sha256"],
                        "artifact": self.delivery[0], "oracle": proof, "verdict": verdict,
                        "usage": digest((self.root / "usage.json").read_bytes()),
                        "admissions": [entry["sha256"] for entry in self.admissions]})
        self.logs["final-decision.json"] = save(self.root / "final-decision.json", final)
        self.deterministic_approval["final"] = final["sha256"]

    def reconcile(self, provenance):
        self.check_current()
        evidence = self.root / "evidence.db"
        with (closing(Store(self.root / "execution.db", read_only=True)) as store,
              closing(Store(evidence, read_only=True)) as reader):
            validate_database(store.conn)
            validate_database(reader.conn)
            rows = store.attempts(1)
            require({row["id"]: row["result_json"] for row in rows} == self.attempts, "attempts changed")
            attempts = [raw_attempt(row) for row in rows]
            if self.unattended_descriptor is not None:
                require({row["id"]: dict(row) for row in rows} == self.attempt_snapshots, "attempts changed")
            task, = store.tasks(1)
            require(store.run(1)["status"] == "done" and task["status"] == "done", "incomplete run")
            for role, row in zip(ROLES, rows, strict=True):
                self.check_attempt(store, row, role, task["id"] if role == "worker" else None)
                decision = store.routing_decision(row["routing_decision_id"])
                require(decision["matches_requested_profile"] and decision["reservation"]["state"] == "reconciled",
                        "unreconciled reservation")
            (observation, labels), = validated_records(reader.conn)
            require(not labels and observation["provenance"] == provenance and native_link(store, observation) == 1,
                    "observation mismatch")
            usage = report(store, 1)
            require(all(row["process_started"] and row["usage_status"] == "complete" and row["api_equivalent_usd"]
                        is not None for row in usage["attempts"]), "missing usage")
            save(self.root / "usage.json", usage)
        passed, proof = self.evaluate()
        verdict = "functional_pass" if passed else "functional_failure"
        now = time.time()
        attribution = (verdict, self.delivery[0],
                       digest(json.dumps(self.request["resources"], sort_keys=True).encode()), proof, now, now)
        if self.unattended_descriptor is not None:
            self.deterministic_evidence(usage, attempts, observation, verdict, proof)
        if self.assignment:
            label = evidence_collection.prepare_label(observation, *attribution, integrity_confirmed=passed,
                                                      approval=self.deterministic_approval)
        else:
            with Archive(self.root / "archive") as archive:
                label = evidence_collection.attach(archive, observation["id"], *attribution, integrity_confirmed=passed)
                require(ingest(archive, observation["id"], evidence)["status"] == "imported", "label ingestion failed")
        expected_records = [(observation, [] if self.assignment else [label])]
        files = {p.name: digest(p.read_bytes()) for p in self.root.iterdir() if p.is_file()
                 and not p.name.endswith((".db", "-shm", "-wal"))}
        summary = sealed({"verdict": verdict, "attempts": attempts, "files": files, "observation": observation["sha256"],
                          "label": label["sha256"], "delivery": self.delivery})
        self.check_current()
        if self.unattended_descriptor is not None:
            approved_packet = save(self.root / "review.json", summary)
        else:
            approved_packet = self.approve("review", summary)
        self.check_current()
        packet = (self.root / "review.json").read_bytes()
        require(digest(packet) == approved_packet, "reviewed packet changed")
        verify(read_json(packet))
        require(all(digest((self.root / name).read_bytes()) == value for name, value in files.items()),
                "reviewed evidence changed")
        with (closing(Store(self.root / "execution.db", read_only=True)) as store,
              closing(Store(evidence, read_only=True)) as reader):
            require([raw_attempt(row) for row in store.attempts(1)] == attempts and report(store, 1) == usage
                    and list(validated_records(reader.conn)) == expected_records
                    and native_link(store, observation) == 1, "reviewed records changed")
        self.check_workspace()
        with Archive(self.root / "archive") as archive:
            previous_label = None if self.assignment else label
            require(archive.read(f"run-{observation['id']}.json") == observation
                    and evidence_collection.accepted_label(archive, observation) == previous_label,
                    "reviewed archive changed")
            if self.assignment:
                if self.unattended_descriptor is not None:
                    require(gitutil.orch_commit() == self.request["revision"]
                            and installed_record() == self.request["record_sha256"],
                            "installed release changed before acceptance")
                self.check_current()
                archive.publish(f"label-{observation['id']}.json", label)
                require(ingest(archive, observation["id"], evidence)["status"] == "imported", "label ingestion failed")
        with closing(Store(evidence, read_only=True)) as reader:
            require(list(validated_records(reader.conn)) == [(observation, [label])], "label readback mismatch")
        if self.unattended_descriptor is not None:
            self.deterministic_approval["label"] = label["sha256"]
            print(f"Deterministic final evidence {self.deterministic_approval['final']}", flush=True)
        self.functional = verdict
        self.final_packet = approved_packet
        if not self.assignment:
            require(passed, "independent functional failure")

    def finish_assignment(self, stage, error=None):
        name = "usage.json" if stage == "completed" else "stopped-usage.json"
        path = self.root / name
        usage = read_json(path.read_bytes()) if path.is_file() else None
        launches = None
        if stage == "completed" and usage:
            launches = {role: sum(row["role"] == role and row["process_started"] is True
                                  for row in usage["attempts"]) for role in benchmark_manifest.ROLES}
        functional = {"functional_pass": "pass", "functional_failure": "fail"}.get(self.functional) if stage == "completed" else None
        failure = None
        if error is not None:
            failure = "unknown"
            if isinstance(error, (KeyboardInterrupt, SystemExit, OperatorStopped)):
                failure = "interrupted"
            elif isinstance(error, (OSError, TimeoutError, sqlite3.DatabaseError)):
                failure = "infrastructure"
            elif stage == "dispatch" and str(error) == "Supervisor stopped":
                decisions = (usage or {}).get("decisions", ())
                failure = ("admission" if decisions and decisions[-1]["selected_profile"] is None
                           and any(item["admitted"] is False for item in decisions[-1]["alternatives"])
                           else "orchestration")
            elif str(error) in ("attempts changed", "reviewed records changed", "reviewed evidence changed",
                                "reviewed archive changed", "reviewed packet changed", "observation mismatch", "workspace or delivery drift",
                                "validation evidence mismatch", "attempt identity changed", "fresh receipt required",
                                "installed release changed before acceptance", "installed RECORD mismatch"):
                failure = "evidence_integrity"
        outcome = ("passed" if functional == "pass" else "failed") if stage == "completed" else (
            "interrupted" if failure == "interrupted" else "invalid")
        evidence = {"packet": self.final_packet, "stop": self.stop_digest,
                    "receipts": {profile: receipt["attestation"] for profile, receipt in self.verifications.items()}}
        if self.unattended_descriptor is not None:
            evidence["approval"] = self.deterministic_approval if stage == "completed" else None
        with Archive(Path(self.assignment["archive"])) as archive:
            benchmark_manifest.finish(archive, self.assignment["batch"], self.assignment["cell"], outcome,
                                      launches, self.delivery[0] if self.delivery else None,
                                      measurement={"stage": stage, "failure": failure, "functional": functional, "usage": usage,
                                                   "verifications": self.verification_diagnostics,
                                                   "evidence": evidence})


def execute(run, *, confirm):
    """Use the same claim, receipt, dispatch and reconciliation path for all callers."""
    stage = "admission"
    claimed = False
    try:
        run.preflight()
        if not confirm:
            print("Preflight passed. Prepare a fresh case before authorised execution.")
            return 0
        if run.assignment:
            run.claim_assignment()
            claimed = True
        stage = "verification"
        run.verify()
        stage = "dispatch"
        dispatched = run.dispatch(run.root, PROVENANCE)
        if dispatched == 130:
            raise KeyboardInterrupt
        if dispatched != 0 and run.batch_guard is not None and run.batch_guard.stopped():
            raise OperatorStopped("batch operator stop")
        require(dispatched == 0, "Supervisor stopped")
        stage = "reconciliation"
        run.progress("Independent oracle and evidence reconciliation")
        run.reconcile(PROVENANCE)
    except BaseException as exc:
        run.stop_digest = save(run.root / "stop.json", sealed({"reason": str(exc), "when": time.time()}))
        if (run.root / "execution.db").is_file():
            with closing(Store(run.root / "execution.db", read_only=True)) as store:
                if store.run(1):
                    usage = report(store, 1)
                    # Preserve native telemetry even when acceptance evidence cannot be read.
                    if not run.assignment:
                        with suppress(OSError, ValueError, sqlite3.DatabaseError):
                            with closing(Store(run.root / "evidence.db", read_only=True)) as evidence:
                                usage = report(store, 1, evidence_store=evidence)
                    save(run.root / "stopped-usage.json", sealed(usage))
        if claimed:
            run.finish_assignment(stage, exc)
        raise
    if claimed:
        run.finish_assignment("completed")
        return int(run.functional != "functional_pass")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("--approve-request", required=True)
    parser.add_argument("--confirm-model-call", action="store_true",
                        help="authorise a verification and at most one launch per Supervisor role")
    args = parser.parse_args(argv)
    return execute(Routine(args.request, args.approve_request), confirm=args.confirm_model_call)


if __name__ == "__main__":
    raise SystemExit(main())
