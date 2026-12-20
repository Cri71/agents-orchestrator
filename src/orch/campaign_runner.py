"""Prepare, approve and supervise a bounded campaign using the hardened child runner."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from . import cache
from . import batch_runner, benchmark_campaign as compiler, benchmark_catalog, benchmark_closeout as closeout
from . import benchmark_manifest as manifest, codex_rules, evidence_collection, provider_policy, registry, routine
from .calibration import canonical, digest
from .evidence_archive import MAX_BYTES, Archive, sealed, verify
from .profiles import parse_spec
from .requested_evidence import fields, is_hash, require

KIND = "orch_campaign_approval_v1"
RECOVERY = "same_approval_unstarted_only"
ERRORS = (*closeout.READ_ERRORS, RuntimeError, AttributeError)
COMPLETE = {"passed": "passed", "failed": "functional_failure"}


class ApprovalExpired(ValueError):
    pass


class BudgetExhausted(ValueError):
    pass


@contextmanager
def private_umask():
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


def private_dir(path):
    require(path.is_absolute() and path == path.resolve(strict=True), "unsafe campaign directory")
    with provider_policy._trusted_directory(path) as fd:
        require(not os.fstat(fd).st_mode & 0o077, "campaign directories must be private")


def publish(path, doc, *, replace=False):
    """Publish a complete file and persist its directory entry before dispatch."""
    with private_umask(), provider_policy._trusted_directory(path.parent) as fd:
        payload = canonical(doc) + b"\n"
        registry.publish_bytes(payload, path, replace=replace)
        os.fsync(fd)
    return routine.digest(payload)


def load(path):
    return routine.read_json(batch_runner.private_bytes(path, limit=MAX_BYTES))


def cli_profiles(plan):
    return {profile["id"]: profile["cli_profile"] for profile in plan["profiles"]}


def expected_launches(row, profiles):
    return [(launch["role"], profiles[launch["profile_id"]]) for launch in row["launches"]]


def limits(row, quote):
    launches = len(row["launches"])
    return {"starts": launches, "verifications": row["scoped_verifications"],
            "admission_mills": launches * quote, "reviewer_reserve_mills": quote}


def campaign_limits(plan, quote):
    counters = Counter()
    for row in plan["assignments"]:
        counters.update(limits(row, quote))
    return dict(counters)


def date_at(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()


def check_budget(plan, quote):
    budget = plan["budget"]
    caps = campaign_limits(plan, quote)
    require(not plan["qualification_blockers"] and all(budget[k] is not None for k in (
        "registry_admission_ceiling_mills", "protected_reviewer_reserve_mills")),
        "campaign has unknown qualification or admission")
    require(all(estimate["admission_mills"] == quote for estimate in plan["launch_estimates"])
            and budget["registry_admission_ceiling_mills"] == caps["admission_mills"]
            and budget["protected_reviewer_reserve_mills"] == caps["reviewer_reserve_mills"]
            and budget["max_model_starts"] == caps["starts"]
            and budget["scoped_verifications"] == caps["verifications"], "campaign and runtime admission quotes differ")
    return caps


def runtime_check(plan, snapshot, catalog, runtime, validity):
    """Use only the currently qualified native adapter and its existing envelope."""
    require(runtime["release"] == routine.gitutil.orch_commit()
            and runtime["record"] == routine.installed_record()
            and runtime["registry"] == routine.REGISTRY == snapshot.content_hash
            and runtime["contract"] == batch_runner.RUNTIME_CONTRACT,
            "campaign installation, runtime or Registry mismatch")
    require(all(all(n is not None for n in b.values())
                and sum(b[k] for k in ("input", "cache_read", "cache_write")) == routine.INPUT_TOKENS
                and b["output"] == routine.OUTPUT_TOKENS for b in plan["configuration"]["token_budgets"].values()),
            "campaign token envelope differs from native runtime")
    profiles = cli_profiles(plan)
    for selection in {tuple(row["profiles"][role] for role in compiler.ROLES) for row in plan["assignments"]}:
        routine.validate_benchmark_profiles({role: profiles[p] for role, p in zip(compiler.ROLES, selection, strict=True)})
    quote = round(routine.QUOTE * 1000)
    caps = check_budget(plan, quote)
    cfg = SimpleNamespace(codex_input_tokens=routine.INPUT_TOKENS, codex_output_tokens=routine.OUTPUT_TOKENS)
    for spec in profiles.values():
        profile, = parse_spec(spec)
        require(codex_rules.quote(snapshot, cfg, profile).usd == routine.QUOTE,
                "profile does not match the exact native admission quote")
    # Once a dated schedule becomes applicable the compiler fails closed,
    # so the last valid UTC date also guards any pricing change in the window.
    end_date = date_at(validity["expires_at"] - 1)
    if plan["request"]["as_of"] != end_date:
        end = compiler.compile_plan({**plan["request"], "as_of": end_date}, snapshot, catalog)
        check_budget(end, quote)
    return caps


def alias_scope(plan, runtime, validity, children):
    if plan["request"].get("identity_mode") != "scoped_alias":
        return None
    require(validity["expires_at"] - validity["not_before"] <= routine.POLICY_SECONDS,
            "alias approval exceeds the native provider review window")
    require(all(profile.get("alias_identity") and profile["alias_identity"]["provider_evidence"]
                for profile in plan["profiles"]), "alias identity lacks provider provenance")
    return sealed({"kind": "orch_scoped_alias_qualification_v1", "campaign": plan["sha256"],
                   "registry_sha256": runtime["registry"], "runtime": runtime,
                   "qualification_as_of": plan["request"]["as_of"],
                   "not_before": validity["not_before"], "expires_at": validity["expires_at"],
                   "account_binding": validity["account_binding"], "dataset": "training",
                   "provider_policy_sha256": sorted({child["policy_sha256"] for child in children}),
                   "identities": {profile["id"]: profile["alias_identity"] for profile in plan["profiles"]},
                   "verification": "fresh_scoped_verification_before_each_assignment",
                   "limitations": "Provider revision and server-confirmed identity may be unavailable."})


def child_spec(row, task, descriptor, profiles, runtime, quote):
    require(row["window"] == "training" and digest(task) == row["family_revision"]
            and digest(descriptor) == task["descriptor"], "campaign task provenance mismatch")
    family = {key: task[key] for key in benchmark_catalog.IDENTITY_FIELDS}
    arm = {"name": row["arm"], "strategy": "rules", "slots": 1, "tasks": 1, "worker_attempts": 1,
           "planner_attempts": 1, **{role: profiles[p] for role, p in row["profiles"].items()}}
    cap = limits(row, quote)
    return {"campaign_assignment": row["id"], "seed": 0, "protocol": manifest.UNATTENDED,
            "unattended_contract": manifest.UNATTENDED_CONTRACT, "implementation": runtime["release"],
            "record": runtime["record"], "observer": runtime["observer"], "registry": runtime["registry"],
            "runtime": digest(runtime["contract"]), "max_invocations": cap["starts"],
            "max_admission_mills": cap["admission_mills"],
            "families": [{**family, "window": "training", "planner_descriptor": descriptor, "arms": [arm]}]}


def child_authority(plan, runtime, validity, archive, cases, hosts, quote):
    return {"kind": batch_runner.UNATTENDED_KIND, "unattended_contract": manifest.UNATTENDED_CONTRACT,
            "archive": str(archive), "batch": plan["sha256"], "release": runtime["release"],
            "record": runtime["record"], "registry": runtime["registry"], "runtime_contract": runtime["contract"],
            "cases": cases, "provider_authorities": sorted(hosts), **validity,
            "max_starts": plan["scope"]["max_invocations"], "max_admission_mills": plan["scope"]["max_admission_mills"],
            "reviewer_reserve_mills": quote, "retries": 0, "fallbacks": 0, "exploration": 0}


def policy_scope(path, runtime, validity):
    reviewed = provider_policy._parse(batch_runner.private_bytes(path))
    doc = routine.read_json(reviewed.canonical)
    require(doc["runtime_contract"] == runtime["contract"]
            and doc["expires_at"] - doc["reviewed_at"] == routine.POLICY_SECONDS
            and doc["reviewed_at"] <= validity["not_before"]
            and max(time.time(), validity["not_before"]) + routine.MIN_VERIFICATION <= doc["expires_at"]
            <= validity["expires_at"], "reviewed policy is outside campaign scope or verification margin")
    return reviewed


def check_replicate_lineage(root, plan):
    lineage = plan["request"].get("replicate_of")
    if lineage is None:
        return
    require(lineage["campaign"] != plan["sha256"], "replicate cannot reference itself")
    parent = Package(root / lineage["campaign"] / "approval.json")
    require(parent.doc["sha256"] == lineage["approval"], "replicate parent approval mismatch")
    require(plan["configuration"] == parent.plan["configuration"]
            and all(plan["request"][key] == parent.plan["request"][key] for key in ("candidates", "controls"))
            and plan["request"].get("identity_mode", "immutable")
            == parent.plan["request"].get("identity_mode", "immutable"),
            "replicate comparison differs from its parent")
    parent_ordinals = {row["repetition"] for row in parent.plan["replicates"]}
    require(parent_ordinals.isdisjoint(row["repetition"] for row in plan["replicates"]),
            "replicate ordinals overlap with the parent campaign")


def prepare(root, spec):
    """Publish an inert approval package with exact registered child cases."""
    fields(spec, "plan assets families policies catalog not_before expires_at account_binding"
           + (" collection" if "collection" in spec else "")
           + (" allow_scoped_alias" if "allow_scoped_alias" in spec else ""), "invalid preparation request")
    private_dir(root)
    validity = {key: spec[key] for key in ("not_before", "expires_at", "account_binding")}
    require(type(spec["not_before"]) is type(spec["expires_at"]) is int
            and 0 < spec["not_before"] <= time.time() < spec["expires_at"] <= 253402300799
            and is_hash(spec["account_binding"]), "campaign preparation requires an active reviewed window")
    assets = Path(spec["assets"])
    private_dir(assets)
    snapshot = registry.load(assets / "registry.json")
    catalog_dir = Path(spec["catalog"]) if spec["catalog"] is not None else None
    if catalog_dir is not None:
        private_dir(catalog_dir)
    catalog = benchmark_catalog.load(catalog_dir)
    plan = compiler.validate_plan(load(Path(spec["plan"])), snapshot, catalog)
    alias = plan["request"].get("identity_mode") == "scoped_alias"
    require((alias and spec.get("allow_scoped_alias") is True)
            or (not alias and "allow_scoped_alias" not in spec),
            "alias campaign requires explicit allow_scoped_alias")
    if alias:
        require(validity["expires_at"] - validity["not_before"] <= routine.POLICY_SECONDS,
                "alias approval exceeds the native provider review window")
    runtime = {"adapter": "native_hardened_codex", "contract": batch_runner.RUNTIME_CONTRACT,
               "release": routine.gitutil.orch_commit(), "record": routine.installed_record(),
               "observer": closeout.fingerprint(assets / "observer"), "registry": snapshot.content_hash}
    caps = runtime_check(plan, snapshot, catalog, runtime, validity)
    cache.location(create=True, check_capacity=True)
    quote = round(routine.QUOTE * 1000)
    families_path = Path(spec["families"])
    sources = load(families_path)
    collection_scope = {}
    if "collection" in spec:
        from .benchmark_pipeline import bind_collection

        collection_scope["collection"] = bind_collection(spec["collection"], plan["request"]["classification"])
    profiles = cli_profiles(plan)
    tasks = {task["family"]: task for task in plan["families"]}
    policies = spec["policies"]
    require(isinstance(policies, str) or isinstance(policies, dict)
            and set(policies) == {a["id"] for a in plan["assignments"]}, "reviewed policies must cover all assignments")
    bindings = []
    descriptors = {}
    for row in plan["assignments"]:
        family = row["family"]
        if family not in descriptors:
            template = load(Path(sources[family]) / "request-template.json")
            descriptors[family] = {"id": "t1", "title": tasks[family]["name"], "prompt": template["goal"],
                                   "files": [template["source"]], "depends_on": []}
        child = child_spec(row, tasks[family], descriptors[family], profiles, runtime, quote)
        policy = Path(policies if isinstance(policies, str) else policies[row["id"]])
        reviewed = policy_scope(policy, runtime, validity)
        bindings.append((row, child, policy, reviewed))
    package = root / plan["sha256"]
    with private_umask(), batch_runner.batch_lock(root, "campaign"):
        claims = root / "claims"
        claims.mkdir(mode=0o700, exist_ok=True)
        private_dir(claims)
        with provider_policy._trusted_directory(root) as directory:
            os.fsync(directory)
        require(not any(os.path.lexists(claims / f"{row['id']}.claim.json") for row in plan["assignments"]),
                "at least one campaign assignment was previously claimed")
        check_replicate_lineage(root, plan)
        package.mkdir(mode=0o700)
        publish(package / "plan.json", plan)
        publish(package / "registry.json", snapshot.as_dict())
        if catalog_dir is not None:
            destination = package / "catalog"
            destination.mkdir(mode=0o700)
            # Validate the copied catalog as a set so every ancestor is available.
            for (name, version), suite in catalog.versions.items():
                publish(destination / f"{name}-{version}.suite.json", suite)
            require(benchmark_catalog.load(destination).versions == catalog.versions,
                    "campaign catalog copy differs from validated source")
        children = []
        for row, spec_child, policy, reviewed in bindings:
            folder = package / row["id"]
            folder.mkdir(mode=0o700)
            archive_path = folder / "archive"
            with Archive(archive_path, initialize=routine.PROVENANCE) as archive:
                child = manifest.register(archive, spec_child)
            created = batch_runner.prepare_cases(archive_path, child["sha256"], assets, families_path, policy, folder / "cases")
            hosts = {host for host, _ in reviewed.transport.destinations}
            authority = child_authority(child, runtime, validity, archive_path, created["cases"], hosts, quote)
            checksum = publish(folder / "authority.json", authority)
            authority_check = batch_runner.Authority(folder / "authority.json", checksum, unattended=True)
            cell, = child["cells"]
            for purpose, entry in created["cases"][cell["id"]].items():
                batch_runner.read_case(authority_check, cell, entry, purpose)
            children.append({"assignment": row["id"], "replicate": row["replicate_id"], "batch": child["sha256"],
                             "cell": cell["id"], "authority_sha256": checksum,
                             "policy_sha256": reviewed.sha256, "provider_authorities": sorted(hosts),
                             "limits": limits(row, quote)})
        identity_scope = alias_scope(plan, runtime, validity, children)
        document = sealed({"kind": KIND, "root": str(root), "campaign": plan["sha256"],
                           "suite": plan["request"]["suite"], "profiles": profiles, "runtime": runtime,
                           "validity": validity, "quote_mills": quote, "limits": caps,
                           "recovery": RECOVERY, "children": children, **collection_scope,
                           **({"alias_qualification": identity_scope} if identity_scope else {}),
                           **({"replicate_of": plan["request"]["replicate_of"]} if "replicate_of" in plan["request"] else {})})
        publish(package / "approval.json", document)
    return package / "approval.json", document


class Package:
    def __init__(self, path):
        self.path = path
        self.folder = path.parent
        self.root = self.folder.parent
        private_dir(self.root)
        private_dir(self.folder)
        self.doc = d = load(path)
        verify(d)
        fields(d, "kind root campaign suite profiles runtime validity quote_mills limits recovery children sha256"
               + (" collection" if "collection" in d else "")
               + (" alias_qualification" if "alias_qualification" in d else "")
               + (" replicate_of" if "replicate_of" in d else ""),
               "invalid campaign approval package")
        require(path.name == "approval.json" and d["kind"] == KIND and d["root"] == str(self.root)
                and d["campaign"] == self.folder.name and d["recovery"] == RECOVERY,
                "approval package is outside its prepared scope")
        self.claims = self.root / "claims"
        private_dir(self.claims)
        self.catalog = benchmark_catalog.load(self.folder / "catalog" if (self.folder / "catalog").exists() else None)
        self.snapshot = registry.load(self.folder / "registry.json")
        self.plan = compiler.validate_plan(load(self.folder / "plan.json"), self.snapshot, self.catalog)
        require(self.plan["sha256"] == d["campaign"] and self.plan["request"]["suite"] == d["suite"]
                and cli_profiles(self.plan) == d["profiles"] and type(d["quote_mills"]) is int and d["quote_mills"] > 0
                and check_budget(self.plan, d["quote_mills"]) == d["limits"], "campaign approval and plan differ")
        require(("replicate_of" in d) == ("replicate_of" in self.plan["request"])
                and d.get("replicate_of") == self.plan["request"].get("replicate_of"),
                "replicate lineage differs from plan")
        fields(d["validity"], "not_before expires_at account_binding", "invalid campaign validity")
        valid = d["validity"]
        require(type(valid["not_before"]) is type(valid["expires_at"]) is int
                and 0 < valid["not_before"] < valid["expires_at"] <= 253402300799
                and is_hash(valid["account_binding"]), "invalid campaign validity")
        fields(d["runtime"], "adapter contract release record observer registry", "invalid adapter binding")
        require(d["runtime"]["adapter"] == "native_hardened_codex", "unsupported campaign adapter")
        self.alias_qualification = alias_scope(self.plan, d["runtime"], valid, d["children"])
        require(self.alias_qualification == d.get("alias_qualification"),
                "alias qualification does not match the approved scope")
        self.items = {}
        self.assignments = {row["id"]: row for row in self.plan["assignments"]}
        tasks = {task["family"]: task for task in self.plan["families"]}
        case_dirs = set()
        for child, row in zip(d["children"], self.plan["assignments"], strict=True):
            fields(child, "assignment replicate batch cell authority_sha256 policy_sha256 provider_authorities limits",
                   "invalid child approval binding")
            ident = row["id"]
            require(child["assignment"] == ident and child["replicate"] == row["replicate_id"]
                    and child["limits"] == limits(row, d["quote_mills"]), "child does not match campaign assignment")
            folder = self.folder / ident
            private_dir(folder)
            authority = folder / "authority.json"
            raw = batch_runner.private_bytes(authority)
            require(routine.digest(raw) == child["authority_sha256"], "child authority digest changed")
            data = routine.read_json(raw)
            archive_path = folder / "archive"
            with Archive(archive_path) as archive:
                written = manifest._load(archive, child["batch"])
            cell, = written["cells"]
            descriptor = cell["planner_descriptor"]
            spec = child_spec(row, tasks[row["family"]], descriptor, d["profiles"], d["runtime"], d["quote_mills"])
            require(written == manifest.freeze(spec) and cell["id"] == child["cell"],
                    "child manifest differs from campaign assignment")
            require(set(data["cases"]) == {cell["id"]} and data == child_authority(
                written, d["runtime"], d["validity"], archive_path, data["cases"], child["provider_authorities"],
                d["quote_mills"]), "child authority scope differs from package")
            cases = data["cases"][cell["id"]]
            fields(cases, "preflight execution", "invalid child case bindings")
            for purpose, case in cases.items():
                fields(case, "directory request policy", "invalid child case")
                case_path = folder / "cases" / f"{cell['id']}-{purpose}"
                require(case["directory"] == str(case_path) and case_path not in case_dirs
                        and case["policy"] == child["policy_sha256"], "child case or policy outside package")
                case_dirs.add(case_path)
                for name, key in (("request.review.json", "request"), ("policy.review.json", "policy")):
                    require(routine.digest(batch_runner.private_bytes(case_path / name)) == case[key],
                            "child case input changed")
            self.items[ident] = (child, folder, cases)

    def check(self):
        valid = self.doc["validity"]
        require(not any(os.path.lexists(path / "STOP") for path in (self.root, self.folder)), "campaign operator stop")
        now = time.time()
        if now >= valid["expires_at"]:
            raise ApprovalExpired("campaign authority outside validity")
        require(valid["not_before"] <= now, "campaign authority outside validity")
        require(load(self.path) == self.doc, "campaign approval changed")

    def active(self, approved):
        require(is_hash(approved) and approved == self.doc["sha256"], "explicit campaign approval digest mismatch")
        self.check()
        check_replicate_lineage(self.root, self.plan)
        cache.location(create=True, check_capacity=True)
        require(runtime_check(self.plan, self.snapshot, self.catalog, self.doc["runtime"], self.doc["validity"])
                == self.doc["limits"] and self.doc["quote_mills"] == round(routine.QUOTE * 1000),
                "approved campaign no longer matches runtime budget")

    def record(self, ident, kind, **extra):
        path = self.claims / f"{ident}.{kind}.json"
        child = self.items[ident][0]
        publish(path, sealed({"kind": kind, "approval": self.doc["sha256"], "assignment": ident,
                              "batch": child["batch"], **extra}))

    def ledger(self, ident):
        result = {}
        child = self.items[ident][0]
        for kind in ("claim", "running", "terminal"):
            try:
                record = load(self.claims / f"{ident}.{kind}.json")
            except FileNotFoundError:
                continue
            verify(record)
            require(record["approval"] == self.doc["sha256"] and record["assignment"] == ident
                    and record["kind"] == kind and record["batch"] == child["batch"], "foreign or altered campaign claim")
            result[kind] = record
        require(not result or "claim" in result and result["claim"]["limits"] == child["limits"],
                "inconsistent campaign ledger")
        return result

    def inventory(self, ids=None):
        batches = []
        for ident in self.items if ids is None else ids:
            child, folder, cases = self.items[ident]
            batches.append({"batch": child["batch"], "archive": str((folder / "archive").relative_to(self.folder)),
                            "suites": {"training": self.doc["suite"]["sha256"]},
                            "cases": {child["cell"]: str((Path(cases["execution"]["directory"]) / "run").relative_to(self.folder))},
                            "exports": sorted(str(p.relative_to(self.folder)) for p in folder.glob("results-*"))})
        return {"schema": 1, "batches": batches, **({"catalog": "catalog"} if (self.folder / "catalog").exists() else {})}


class ChildGuard(batch_runner.Authority):
    """Conjunct the campaign gate with every existing child authority check."""

    def __init__(self, package, ident):
        self.package = package
        child, folder, _ = package.items[ident]
        super().__init__(folder / "authority.json", child["authority_sha256"], unattended=True)
        self.campaign_assignment = ident
        self.alias_qualification = package.alias_qualification
        self.launches = expected_launches(package.assignments[ident], package.doc["profiles"])

    def reserve(self, run, role, invocation, profile):
        require(self.starts < len(self.launches) and (role, profile) == self.launches[self.starts],
                "launch would exceed or change the approved role and verification sequence")
        super().reserve(run, role, invocation, profile)

    def bind(self, plan, remaining, used):
        ledger = self.package.ledger(self.campaign_assignment)
        require("running" in ledger and "terminal" not in ledger and not used,
                "campaign child lacks its durable reservation")
        super().bind(plan, remaining, used)

    def check(self):
        self.package.check()
        super().check()


def verified_terminal(package, ident, row, evidence):
    child = package.items[ident][0]
    if not evidence or evidence["outcome"] not in COMPLETE:
        return None
    expected = expected_launches(row, package.doc["profiles"])
    journals = evidence["admissions"]
    usage = evidence["usage"]
    require(evidence["acceptance_verified"] and not evidence["findings"]
            and evidence["stage"] == "completed" and len(journals) == len(usage) == len(expected)
            and [(j["role"], j["profile"]) for j in journals] == expected
            and all(j["authority"] == child["authority_sha256"]
                    and j["admission_mills"] == package.doc["quote_mills"] for j in journals)
            and [j["sequence"] for j in journals] == list(range(1, len(expected) + 1))
            and {u.get("admission_sequence") for u in usage} == set(range(1, len(expected) + 1))
            and all(u["process_started"] is True for u in usage), "sealed child outcome or admissions did not reconcile")
    return {"outcome": COMPLETE[evidence["outcome"]], "result": evidence["result_sha256"],
            "observation": evidence["observation_sha256"], "label": evidence["label_sha256"],
            "admissions": [j["sha256"] for j in journals]}


def closeout_rows(package, ids=None):
    report = closeout.reconcile(package.folder, package.inventory(ids))
    require(not report["ingestion"]["findings"], "campaign closeout integrity findings")
    return {row["batch"]: row for row in report["assignments"]}, report["summary"]


def classify(package, row, evidence, ledger):
    ident = row["id"]
    terminal = verified_terminal(package, ident, row, evidence)
    if not ledger:
        require(evidence["outcome"] == "unstarted", "child consumed outside its campaign ledger")
        return "pending", None
    if terminal:
        if "terminal" in ledger:
            require(all(ledger["terminal"][k] == value for k, value in terminal.items()), "terminal campaign evidence changed")
        return terminal["outcome"], terminal
    require("terminal" not in ledger, "missing terminal campaign evidence")
    if evidence["outcome"] in ("invalid", "interrupted"):
        return evidence["outcome"], None
    return ("unknown_execution_state" if "running" in ledger or evidence["claim_sha256"] else "claimed"), None


@contextmanager
def heartbeat(ident):
    # Child CLI calls temporarily redirect process-wide standard output.
    progress = sys.stdout
    stop = threading.Event()

    def announce():
        while not stop.wait(15):
            print(f"Campaign heartbeat · {ident[:12]} active", file=progress, flush=True)

    worker = threading.Thread(target=announce, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


def report(package, *, stop=None, live=False):
    records = []
    reserved = Counter()
    accounting_known = True
    try:
        evidence, telemetry = ({}, None) if live else closeout_rows(package)
    except ERRORS:
        evidence, telemetry, stop = {}, None, stop or "evidence_integrity"
    for row in package.plan["assignments"]:
        ident = row["id"]
        child = package.items[ident][0]
        details = evidence.get(child["batch"], {})
        try:
            ledger = package.ledger(ident)
            if ledger:
                reserved.update(child["limits"])
            if live:
                state = ("recorded" if "terminal" in ledger else "running" if "running" in ledger
                         else "claimed" if ledger else "pending")
                if "terminal" in ledger:
                    state = ledger["terminal"]["outcome"]
            else:
                require(bool(details), "unavailable child evidence")
                state, _ = classify(package, row, details, ledger)
        except ERRORS:
            state, accounting_known = "unknown_execution_state", False
        records.append({"assignment": ident, "replicate": row["replicate_id"], "family": row["family"],
                        "worker": package.doc["profiles"][row["profiles"]["worker"]], "state": state,
                        "batch": child["batch"], "cell": child["cell"], "result": details.get("result_sha256"),
                        "observation": details.get("observation"), "observation_sha256": details.get("observation_sha256"),
                        "label": details.get("label_sha256"),
                        "failure": details.get("failure"), "claim": details.get("claim_sha256"),
                        "origin": details.get("origin_sha256"), "wall_ms": details.get("native_workflow_wall_ms"),
                        "resources": closeout.resources(details["usage"]) if details else None,
                        "admissions": [j["sha256"] for j in details.get("admissions", [])],
                        "confirmed_starts": sum(u["process_started"] is True for u in details.get("usage", []))
                        if details else None,
                        "unknown_start_records": sum(u["process_started"] is None for u in details.get("usage", []))
                        if details else None})
    unsafe = any(x["state"] not in ("pending", *COMPLETE.values()) for x in records)
    try:
        package.check()
        valid = True
    except ERRORS:
        valid = False
    can_resume = not live and not unsafe and valid and (not stop or stop == "operator_interrupt")
    unavailable_case = False
    if can_resume:
        try:
            for entry in records:
                if entry["state"] != "pending":
                    continue
                ident = entry["assignment"]
                child, _, cases = package.items[ident]
                guard = ChildGuard(package, ident)
                for purpose, case in cases.items():
                    batch_runner.read_case(guard, {"id": child["cell"]}, case, purpose)
        except ERRORS:
            can_resume = False
            unavailable_case = True
    if not can_resume and not live:
        for entry in records:
            if entry["state"] == "pending":
                entry["state"] = "blocked"
    return sealed({"kind": "orch_campaign_report_v1", "campaign": package.doc["campaign"],
                   "approval": package.doc["sha256"],
                   **({"replicate_of": package.doc["replicate_of"]} if "replicate_of" in package.doc else {}),
            **({"identity_mode": "scoped_alias", "alias_cohort": package.alias_qualification["sha256"]}
               if package.alias_qualification else {}), "stop": stop, "live": live, "assignments": records,
                   "progress": dict(Counter(x["state"] for x in records)), "telemetry": telemetry,
                   "review_required": unsafe and not live,
                   "block_reason": ("consumed_or_unverifiable" if unsafe and not live else
                                    "approval_inactive" if not valid else
                                    "pending_case_unavailable" if unavailable_case else stop),
                   "remaining": ({k: v - reserved[k] for k, v in package.doc["limits"].items()}
                                 if accounting_known and not live else None),
                   "resume_eligible": can_resume and any(x["state"] == "pending" for x in records)})


def run(package, approved, *, resume=False):
    """Single-writer execution. Charge an entire child envelope before calling it."""
    with batch_runner.batch_lock(package.root, "campaign"), private_umask():
        stop = None
        try:
            package.active(approved)
            evidence, _ = closeout_rows(package)
            charged = Counter()
            pending = []
            for row in package.plan["assignments"]:
                ident = row["id"]
                child = package.items[ident][0]
                ledger = package.ledger(ident)
                state, terminal = classify(package, row, evidence[child["batch"]], ledger)
                if not ledger:
                    pending.append(row)
                    continue
                require(resume, "existing claims require explicit resume")
                require(not pending, "out-of-order campaign claim")
                charged.update(child["limits"])
                require(terminal is not None, "consumed assignment requires review before further execution")
                if "terminal" not in ledger:
                    package.record(ident, "terminal", **terminal)
            reviewer_reserved = sum(package.items[row["id"]][0]["limits"]["reviewer_reserve_mills"] for row in pending)
            for index, row in enumerate(pending, 1):
                package.check()
                ident = row["id"]
                child, _, cases = package.items[ident]
                guard = ChildGuard(package, ident)
                with Archive(guard.archive) as archive:
                    plan = manifest._load(archive, child["batch"])
                    cell, = plan["cells"]
                    require(manifest.status(archive, child["batch"])[0]["status"] == "unstarted", "child already consumed")
                for purpose, scope in cases.items():
                    batch_runner.read_case(guard, cell, scope, purpose)
                new_charge = charged + Counter(child["limits"])
                reviewer_reserved -= child["limits"]["reviewer_reserve_mills"]
                if (any(new_charge[k] > cap for k, cap in package.doc["limits"].items())
                        or new_charge["admission_mills"] + reviewer_reserved > package.doc["limits"]["admission_mills"]):
                    raise BudgetExhausted("campaign budget or Reviewer reserve exhausted")
                package.check()
                package.record(ident, "claim", limits=child["limits"])
                charged = new_charge
                package.record(ident, "running")
                print(f"Campaign · {index}/{len(pending)} remaining assignments · {ident[:12]}", flush=True)
                with heartbeat(ident):
                    batch_runner.run(guard, resume=False)
                rows, _ = closeout_rows(package, [ident])
                terminal = verified_terminal(package, ident, row, rows[child["batch"]])
                require(terminal is not None, "child requires review")
                package.record(ident, "terminal", **terminal)
        except KeyboardInterrupt:
            stop = "operator_interrupt"
            raise
        except BaseException as exc:
            stop = type(exc).__name__
            raise
        finally:
            publish(package.folder / "report.json", report(package, stop=stop), replace=True)


def export(package, data):
    """Export validated portable evidence with the compact campaign summary."""
    require(not data["live"], "campaign export requires a quiescent ledger")
    records = []
    for entry in data["assignments"]:
        if entry["state"] not in COMPLETE.values():
            continue
        _, _, cases = package.items[entry["assignment"]]
        path = Path(cases["execution"]["directory"]) / "run" / "archive"
        with Archive(path) as archive:
            doc = evidence_collection.observation(archive, entry["observation"])
            label = evidence_collection.accepted_label(archive, doc)
            require(entry["observation_sha256"] == doc["sha256"] and label
                    and label["sha256"] == entry["label"]
                    and archive.manifest["sha256"] == entry["origin"], "portable evidence changed during export")
            records.append({"assignment": entry["assignment"], "origin": entry["origin"],
                            "observation": doc, "label": label})
    return sealed({"kind": "orch_campaign_evidence_export_v1", "report": data, "records": records})



def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("root", type=Path)
    prep.add_argument("request", type=Path)
    for command in ("inspect", "run", "resume", "status", "export"):
        sub = commands.add_parser(command)
        sub.add_argument("approval", type=Path)
        if command in ("run", "resume"):
            sub.add_argument("--approve-campaign", required=True)
        if command == "export":
            sub.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            path, document = prepare(args.root.absolute(), load(args.request.absolute()))
            print(json.dumps({"approval": str(path), "sha256": document["sha256"], "limits": document["limits"]}, indent=2))
        else:
            package = Package(args.approval.absolute())
            if args.command == "inspect":
                print(json.dumps(package.doc, indent=2))
            elif args.command in ("run", "resume"):
                require(all(Path(os.environ[key]).is_absolute() for key in ("HOME", "CODEX_HOME")),
                        "explicit host HOME and CODEX_HOME required")
                collection_failed = False
                try:
                    run(package, args.approve_campaign, resume=args.command == "resume")
                finally:
                    if package.doc.get("collection") and args.approve_campaign == package.doc["sha256"]:
                        from .benchmark_pipeline import collect

                        try:
                            collection_result = collect(package, args.approve_campaign)
                            print(f"Campaign evidence · {collection_result['ingestion']}", flush=True)
                        except ERRORS as exc:
                            collection_failed = True
                            print(f"Campaign evidence collection requires attention ({type(exc).__name__})",
                                  file=sys.stderr, flush=True)
                if collection_failed:
                    return 3
            else:
                try:
                    with batch_runner.batch_lock(package.root, "campaign"):
                        data = report(package)
                        if args.command == "export":
                            publish(args.output.absolute(), export(package, data))
                except BlockingIOError:
                    require(args.command == "status", "campaign export requires a quiescent ledger")
                    data = report(package, live=True)
                if args.command == "status":
                    print(json.dumps(data, indent=2))
    except KeyboardInterrupt:
        return 130
    except ERRORS as exc:
        print(f"Campaign stopped ({type(exc).__name__}): {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
