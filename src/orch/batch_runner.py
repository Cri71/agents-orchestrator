"""Run frozen comparative assignments in order under exact prospective authority."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from contextlib import contextmanager, suppress
from pathlib import Path
import subprocess
import sys
import time

from . import cache
from . import benchmark_export, benchmark_manifest as manifest, benchmark_report, provider_policy, public_validation, registry, routine
from .calibration import digest
from .evidence_archive import Archive, sealed, verify
from .live_routing import RoutingUnavailable, _private
from .requested_evidence import fields, is_hash

KIND = "orch_fixed_rules_batch_authority_v1"
UNATTENDED_KIND = "orch_fixed_rules_batch_authority_v2"
RUNTIME_CONTRACT = "codex-0.177.4-linux-musl-v1"
LIMITS = "max_starts max_admission_mills reviewer_reserve_mills retries fallbacks exploration"


def private_bytes(path, *, limit=routine.LIMIT):
    with provider_policy._trusted_directory(path.parent) as fd, registry._state_file(path.name, fd) as stream:
        _private(os.fstat(stream.fileno()))
        data = stream.read(limit + 1)
    routine.require(len(data) <= limit, "oversized batch input")
    return data


@contextmanager
def case_home(case):
    before = os.environ["HOME"]
    previous_cache = os.environ.get("ORCH_CACHE_DIR")
    os.environ["ORCH_CACHE_DIR"] = str(cache.root())
    os.environ["HOME"] = str(case / "home")
    try:
        yield
    finally:
        os.environ["HOME"] = before
        if previous_cache is None:
            del os.environ["ORCH_CACHE_DIR"]
        else:
            os.environ["ORCH_CACHE_DIR"] = previous_cache


@contextmanager
def batch_lock(archive, batch):
    with provider_policy._trusted_directory(archive) as directory:
        fd = os.open(f".runner-{batch}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "r+b") as lock:
            _private(os.fstat(fd))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield


class Authority:
    def __init__(self, path, approved, *, unattended=False):
        self.path, self.approved = path, approved
        self.output = sys.stdout
        self.context = ""
        self.events = []
        self.stop_type = None
        raw = private_bytes(path)
        routine.require(routine.digest(raw) == approved, "batch authority digest mismatch")
        self.document = data = routine.read_json(raw)
        self.unattended = unattended
        fields(data, "kind archive batch release record registry runtime_contract account_binding provider_authorities "
               "not_before expires_at cases " + LIMITS + (" unattended_contract" if unattended else ""),
               "invalid batch authority")
        routine.require(data["kind"] == (UNATTENDED_KIND if unattended else KIND)
                        and (not unattended or data["unattended_contract"] == manifest.UNATTENDED_CONTRACT)
                        and all(is_hash(data[k]) for k in ("batch", "record", "registry", "account_binding"))
                        and data["release"] == routine.gitutil.orch_commit()
                        and data["record"] == routine.installed_record()
                        and data["registry"] == routine.REGISTRY
                        and data["runtime_contract"] == RUNTIME_CONTRACT, "batch installation, runtime or Registry mismatch")
        routine.require(all(manifest.count(data[k]) for k in LIMITS.split())
                        and data["retries"] == data["fallbacks"] == data["exploration"] == 0,
                        "invalid batch limits")
        routine.require(type(data["not_before"]) is type(data["expires_at"]) is int
                        and isinstance(data["provider_authorities"], list)
                        and data["provider_authorities"] == sorted(set(data["provider_authorities"]))
                        and bool(data["provider_authorities"])
                        and set(data["provider_authorities"]) <= set(provider_policy.AUTHORITIES),
                        "invalid batch validity or provider authorities")
        self.archive = Path(data["archive"])
        routine.require(self.archive.is_absolute() and self.archive.resolve(strict=True) == self.archive,
                        "unsafe batch archive")
        routine.require(isinstance(data["cases"], dict) and data["cases"], "no approved cases")
        self.quote = round(routine.QUOTE * 1000)
        self.starts = 0
        self.reviewers = 0
        self.campaign_assignment = None
        self.check()

    def progress(self, message):
        text = f"{self.context}{message}"
        self.events.append(f"{time.strftime('%H:%M:%S')} {text}")
        with suppress(OSError):
            print(text, file=self.output, flush=True)

    def stopped(self):
        return os.path.lexists(self.path.parent / "STOP")

    def check(self):
        data = self.document
        if self.stopped():
            raise routine.OperatorStopped("batch operator stop")
        routine.require(data["not_before"] <= time.time() < data["expires_at"], "batch authority outside validity")
        routine.require(routine.digest(private_bytes(self.path)) == self.approved, "batch authority changed")

    def bind(self, plan, remaining, used):
        data = self.document
        scope = plan["scope"]
        routine.require(scope.get("campaign_assignment") == self.campaign_assignment,
                        "campaign child requires its bound campaign runner")
        routine.require((scope["protocol"] == manifest.UNATTENDED) == self.unattended
                        and scope["implementation"] == data["release"] and scope.get("record") == data["record"]
                        and scope["registry"] == data["registry"] and scope["runtime"] == digest(data["runtime_contract"]),
                        "batch scope mismatch")
        cells = {c["id"] for c in plan["cells"]}
        routine.require(set(data["cases"]) <= cells and {c["id"] for c in remaining} <= data["cases"].keys(),
                        "missing or unknown approved case")
        self.starts = used
        self.reviewers = len(remaining)
        total = used + sum(sum(c["maximum"].values()) + manifest.verification_count(c["config"]) for c in remaining)
        routine.require(total <= data["max_starts"] <= scope["max_invocations"]
                        and total * self.quote <= data["max_admission_mills"] <= scope["max_admission_mills"]
                        and data["reviewer_reserve_mills"] == plan["maximum"]["reviewer"] * self.quote, "batch launch or admission cap")

    def check_invocation(self, run, invocation):
        self.check()
        data = self.document
        parent = invocation.parent
        routine.require(invocation.account.mode == "subscription" and invocation.account.binding == data["account_binding"]
                        and parent is not None and parent.transport is not None and parent.runtime == data["runtime_contract"]
                        and parent.release == data["release"] and parent.provider_sha256 == run.request["policy_sha256"]
                        and {host for host, _ in parent.transport.destinations} <= set(data["provider_authorities"]),
                        "batch account, runtime or provider binding mismatch")
        if self.unattended:
            if run.batch_account is None:
                run.batch_account = invocation.account
            else:
                routine.require(run.batch_account.stamp == invocation.account.stamp
                                and run.batch_account.source == invocation.account.source
                                and run.batch_account.launcher == invocation.account.launcher,
                                "unattended login context changed")

    def admit(self, run, role, invocation, profile):
        try:
            self.reserve(run, role, invocation, profile)
        except (OSError, ValueError) as exc:
            raise RoutingUnavailable(f"batch admission refused: {exc}") from None

    def reserve(self, run, role, invocation, profile):
        self.check_invocation(run, invocation)
        data = self.document
        routine.require(routine.installed_record() == data["record"], "batch installation changed")
        routine.require(not os.path.lexists(run.root / "STOP") and run.expires > time.time(),
                        "dispatch stopped")
        current = self.starts + 1
        reserved = self.reviewers - (role == "reviewer")
        routine.require(current <= data["max_starts"] and reserved >= 0
                        and (current + reserved) * self.quote <= data["max_admission_mills"],
                        "batch budget exhausted")
        name = role if role != "verification" else f"verification-{routine.digest(profile.encode())}"
        # Persist admission before the process can start. A crash leaves an uncertain
        # reservation and a consumed claim, which prevents automatic continuation.
        path = run.root / f"batch-admission-{name}.json"
        entry = sealed({"batch": data["batch"], "cell": run.assignment["cell"], "authority": self.approved,
                        "role": role, "profile": profile, "sequence": current,
                        "admission_mills": self.quote, "when": time.time()})
        with path.open("x") as stream:
            json.dump(entry, stream)
            stream.flush()
            os.fsync(stream.fileno())
        with provider_policy._trusted_directory(run.root) as directory:
            os.fsync(directory)
        self.starts, self.reviewers = current, reserved
        if self.unattended:
            run.admissions.append(entry)
            run.logs[path.name] = routine.digest(path.read_bytes())
        self.progress(f"Reserved launch {current}/{data['max_starts']} for {role} {profile} · "
                      f"Registry admission {current * self.quote}/{data['max_admission_mills']} mills.")
        self.check()
        routine.require(run.expires > time.time(), "dispatch stopped")


def recorded_reservations(authority):
    """Read durable launch reservations, including an incomplete process's upper bound."""
    high_water = authority.starts
    for cell, entry in authority.document["cases"].items():
        directory = Path(entry["execution"]["directory"])
        for path in (directory / "run").glob("batch-admission-*.json"):
            data = routine.read_json(private_bytes(path))
            verify(data)
            routine.require(data["batch"] == authority.document["batch"] and data["cell"] == cell
                            and manifest.count(data["sequence"]) and data["admission_mills"] == authority.quote,
                            "invalid durable launch reservation")
            high_water = max(high_water, data["sequence"])
    return high_water


def read_case(authority, cell, entry, purpose):
    fields(entry, "directory request policy", "invalid approved case")
    case = Path(entry["directory"])
    routine.require(case.is_absolute() and case.resolve(strict=True) == case and not case.stat().st_mode & 0o077,
                    "unsafe case directory")
    request = private_bytes(case / "request.review.json")
    policy = private_bytes(case / "policy.review.json")
    data = routine.read_json(request)
    routine.require(routine.digest(request) == entry["request"] and routine.digest(policy) == entry["policy"]
                    and data["policy_sha256"] == entry["policy"] and data["runtime_contract"] == authority.document["runtime_contract"]
                    and data["assignment"] == {"archive": str(authority.archive), "batch": authority.document["batch"],
                                               "cell": cell["id"]}, "approved case digest or scope mismatch")
    workspace = Path(data["workspace"]).resolve(strict=True)
    routine.require(not authority.path.is_relative_to(workspace), "batch authority is inside the checkout")
    reviewed = provider_policy._parse(policy)
    routine.require(reviewed.canonical == policy
                    and {host for host, _ in reviewed.transport.destinations} <= set(authority.document["provider_authorities"])
                    and time.time() + routine.MIN_VERIFICATION <= reviewed.transport.expires_at
                    <= authority.document["expires_at"], "provider scope or validity mismatch")
    routine.require(not any(os.path.lexists(case / n) for n in ("run", "request.json", "policy.json"))
                    and (case / "home").resolve(strict=True) == case / "home"
                    and not (case / "home").stat().st_mode & 0o077
                    and not any((case / "home").iterdir()), f"{purpose} case is not fresh")
    return case, data["workspace"], request, policy


def stage(authority, case, request, policy, *, confirm):
    authority.check()
    for name, data in (("policy.json", policy), ("request.json", request)):
        with (case / name).open("xb") as stream:
            stream.write(data)
    with case_home(case):
        return routine.execute(routine.Routine(case / "request.json", routine.digest(request), batch_guard=authority),
                               confirm=confirm)


def pending(archive, plan, resume):
    batch = plan["sha256"]
    cells = plan["cells"]
    rows = manifest.status(archive, batch)
    used = 0
    for index, row in enumerate(rows):
        if row["status"] == "unstarted":
            routine.require(all(t["status"] == "unstarted" for t in rows[index:]), "batch has an out-of-order claim")
            return cells[index:], used
        routine.require(resume and row["status"] == "recorded", "batch has a consumed cell; use --resume only for a completed prefix")
        result = archive.read(f"result-{batch}-{row['cell']}.json")
        measurement = result["measurement"]
        routine.require(measurement["stage"] == "completed" and
                        all(v["process_started"] is True for v in measurement["verifications"].values())
                        and set(measurement["verifications"]) == set(measurement["evidence"]["receipts"])
                        and sum(a["process_started"] is True for a in measurement["usage"]["attempts"])
                        == sum(result["launches"].values()), "batch has a stopped cell or unknown launch count")
        used += sum(result["launches"].values()) + len(measurement["verifications"])
    return [], used


def run(authority, *, resume):
    data = authority.document
    batch = data["batch"]
    began = time.monotonic()
    stop_reason = None
    with batch_lock(authority.archive, batch), Archive(authority.archive) as archive:
        plan = manifest._load(archive, batch)
        routine.require(plan["scope"].get("protocol") in manifest.ROUTINE_PROTOCOLS, "not a hardened routine batch")
        routine.require(archive.manifest["mode"] == routine.PROVENANCE, "batch archive provenance mismatch")
        try:
            remaining, used = pending(archive, plan, resume)
            authority.bind(plan, remaining, used)
            authority.progress(f"Batch {batch} · {len(plan['cells']) - len(remaining)} completed, "
                               f"{len(remaining)} remaining · {used}/{data['max_starts']} confirmed starts from sealed results")
            for index, cell in enumerate(remaining, len(plan["cells"]) - len(remaining) + 1):
                authority.context = f"[{batch[:12]} assignment {index}/{len(plan['cells'])}] "
                authority.check()
                entry = data["cases"][cell["id"]]
                fields(entry, "preflight execution", "missing preflight or execution approval")
                before = read_case(authority, cell, entry["preflight"], "preflight")
                execute = read_case(authority, cell, entry["execution"], "execution")
                routine.require(before[0] != execute[0] and before[1] != execute[1], "preflight and execution must be separate")
                title = cell.get("planner_descriptor", {}).get("title") or cell["family"]
                authority.progress(f"{title} · family {cell['family']} ({cell['window']}) · "
                                   f"Worker {cell['config']['worker']} · call-free preflight")
                started = time.monotonic()
                stage(authority, before[0], *before[2:], confirm=False)
                execute = read_case(authority, cell, entry["execution"], "execution")
                authority.progress("Call-free preflight passed · starting scoped verification")
                stage(authority, execute[0], *execute[2:], confirm=True)
                result = archive.read(f"result-{batch}-{cell['id']}.json")
                routine.require(result["measurement"]["stage"] == "completed", "batch assignment did not complete")
                authority.progress(f"Independent functional verdict {result['outcome']} · "
                                   f"assignment {time.monotonic() - started:.1f}s · batch {time.monotonic() - began:.1f}s · "
                                   f"{index} completed, {len(plan['cells']) - index} remaining · "
                                   f"{authority.starts}/{data['max_starts']} confirmed starts")
        except BaseException as exc:
            stop_reason = str(exc) or type(exc).__name__
            authority.stop_type = type(exc).__name__
            authority.progress(f"Stopped ({authority.stop_type}). See the batch outcome and sealed case evidence.")
            raise
        finally:
            paired = benchmark_report.report(archive, batch)
            confirmed = sum(row["confirmed_native_launches"] for row in paired["profiles"])
            try:
                reserved = max(confirmed, recorded_reservations(authority))
            except (OSError, ValueError, KeyError, TypeError):
                reserved = None  # A damaged journal cannot establish spare launch authority.
            summary = {"batch": batch, "confirmed_starts": confirmed, "authorised_starts": data["max_starts"],
                              "confirmed_starts_basis": "sealed_batch_results",
                              "conservatively_reserved_starts": reserved,
                              "authorised_admission_mills": data["max_admission_mills"],
                              "protected_reviewer_mills": data["reviewer_reserve_mills"],
                              "reserved_admission_mills": None if reserved is None else reserved * authority.quote,
                              "remaining_admission_mills": (None if reserved is None else
                                                            data["max_admission_mills"] - reserved * authority.quote),
                              "elapsed_seconds": round(time.monotonic() - began, 3),
                              "assignments": manifest.status(archive, batch), "stop": stop_reason,
                              "paired": paired}
            authority.context = ""
            measured = [row["resources"]["api_equivalent_usd"]["subtotal"] for row in paired["profiles"]]
            costs = [cost for cost in measured if cost is not None]
            passes = sum(row["outcomes"].get("passed", 0) for row in paired["profiles"])
            fails = sum(row["outcomes"].get("failed", 0) for row in paired["profiles"])
            cost_text = f"USD {sum(costs):.8f} measured subtotal" if costs else "unknown"
            authority.progress(f"Batch final · {passes} functional pass, {fails} functional fail · "
                               f"{confirmed}/{data['max_starts']} confirmed starts in sealed results · {reserved} reserved · "
                               f"Registry admission {summary['reserved_admission_mills']}/{data['max_admission_mills']} mills · "
                               f"API-equivalent usage {cost_text} · {summary['elapsed_seconds']:.1f}s")
            try:
                directory = benchmark_export.write(authority, archive, plan, summary, authority.events)
            except Exception as exc:
                print(f"Batch result export failed ({type(exc).__name__}). Sealed evidence is in {authority.archive}.",
                      flush=True)
            else:
                print(f"Batch results: {directory}", flush=True)
            print(json.dumps(summary, indent=2), flush=True)


def prepare(argv):
    """Produce inert cases and the digest table for prospective review."""
    parser = argparse.ArgumentParser(prog="orch.batch_runner prepare", description=prepare.__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("batch")
    parser.add_argument("assets", type=Path)
    parser.add_argument("families", type=Path, help="JSON object mapping family IDs to private seed and template directories")
    parser.add_argument("policy", type=Path, help="reviewable provider policy to bind to every prepared case")
    parser.add_argument("output", type=Path, help="new private operator directory")
    args = parser.parse_args(argv)
    prepared = prepare_cases(args.archive.absolute(), args.batch, args.assets.absolute(),
                             args.families.absolute(), args.policy.absolute(), args.output.absolute())
    print(json.dumps(prepared, indent=2))
    return 0


def prepare_cases(archive_path, batch, assets_path, families, policy_path, output):
    """Build inert, separate case directories for a registered child batch."""
    sources = routine.read_json(private_bytes(families))
    policy = provider_policy._parse(private_bytes(policy_path)).canonical
    policy_sha = routine.digest(policy)
    with Archive(archive_path) as archive:
        plan = manifest._load(archive, batch)
        remaining, _ = pending(archive, plan, resume=True)
    scope = plan["scope"]
    routine.require(scope.get("protocol") in manifest.ROUTINE_PROTOCOLS and scope["implementation"] == routine.gitutil.orch_commit()
                    and scope.get("record") == routine.installed_record() and scope["registry"] == routine.REGISTRY,
                    "batch installation mismatch")
    runtime = routine.read_json(policy)["runtime_contract"]
    routine.require(scope["runtime"] == digest(runtime), "policy runtime differs from frozen batch")
    assets = {}
    with provider_policy._trusted_directory(assets_path) as directory:
        for name in ("observer", "registry.json", "bundle.zip", "rollback.whl", "rollback-report.json"):
            with registry._state_file(name, directory) as stream:
                assets[name] = stream.read(public_validation.LIMIT + 1)
                routine.require(len(assets[name]) <= public_validation.LIMIT, "oversized case asset")
    routine.require(routine.digest(assets["observer"]) == scope["observer"]
                    and registry.parse(routine.read_json(assets["registry.json"])).content_hash == scope["registry"],
                    "observer or Registry mismatch")
    with provider_policy._trusted_directory(output.parent):
        output.mkdir(mode=0o700)
    cases = {}
    for cell in remaining:
        family = Path(sources[cell["family"]])
        routine.require(family.is_absolute() and family.resolve(strict=True) == family, "unsafe family directory")
        template = routine.read_json(private_bytes(family / "request-template.json"))
        resources = {name: private_bytes(family / name) for name in ("runner.py", "inputs", "expected")}
        routine.require(all(routine.digest(data) == template["resources"][name] for name, data in resources.items())
                        and manifest.fixture(template) == cell["fixture"]
                        and manifest.evaluator(template["resources"]) == cell["evaluator"]
                        and digest(template["goal"]) == cell["goal"] and template["base"] == cell["seed_commit"]
                        and template["bundle_sha256"] == routine.digest(assets["bundle.zip"]),
                        "case inputs differ from frozen assignment")
        seed = family / "seed"
        with provider_policy._trusted_directory(seed):
            routine.require(routine.gitutil.head_commit(seed) == cell["seed_commit"], "seed revision mismatch")
        template["resources"].update({name: routine.digest(assets[name])
                                      for name in ("rollback.whl", "rollback-report.json")})
        cases[cell["id"]] = {}
        for purpose in ("preflight", "execution"):
            case = output / f"{cell['id']}-{purpose}"
            case.mkdir(mode=0o700)
            (case / "home").mkdir(mode=0o700)
            project = cache.checkout()
            subprocess.run(["/usr/bin/git", "clone", "-q", "--no-local", "--", str(seed), str(project)], check=True,
                           env=cache.environment(project.parent, {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null",
                                                                  "GIT_CONFIG_NOSYSTEM": "1"}))
            routine.require(routine.gitutil.head_commit(project) == cell["seed_commit"], "cloned seed revision mismatch")
            request = {**template, "workspace": str(project), "policy_sha256": policy_sha,
                       "revision": scope["implementation"], "record_sha256": scope["record"],
                       "observer_sha256": scope["observer"], "runtime_contract": runtime,
                       "assignment": {"archive": str(archive_path), "batch": batch, "cell": cell["id"]}}
            for name, data in {**assets, **resources, "policy.review.json": policy}.items():
                with (case / name).open("xb") as stream:
                    stream.write(data)
            (case / "observer").chmod(0o700)
            request_sha = routine.save(case / "request.review.json", request)
            cases[cell["id"]][purpose] = {"directory": str(case), "request": request_sha, "policy": policy_sha}
    return {"archive": str(archive_path), "batch": batch, "cases": cases}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["prepare"]:
        previous = os.umask(0o077)
        try:
            return prepare(argv[1:])
        finally:
            os.umask(previous)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("authority", type=Path)
    parser.add_argument("--approve-authority", required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--unattended", action="store_true")
    args = parser.parse_args(argv)
    old_umask = os.umask(0o077)
    try:
        routine.require(Path(os.environ["HOME"]).is_absolute() and Path(os.environ["CODEX_HOME"]).is_absolute(),
                        "explicit host HOME and CODEX_HOME required")
        run(Authority(args.authority.absolute(), args.approve_authority, unattended=args.unattended), resume=args.resume)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(f"Batch stopped: {exc}", flush=True)
        return 1
    finally:
        os.umask(old_umask)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
