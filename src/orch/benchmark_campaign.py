"""Call-free model qualification and reproducible calibration campaign planning."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from math import ceil
from pathlib import Path

from . import benchmark_catalog, benchmark_manifest, codex_capability, codex_rules, registry
from .admission import estimate_token_cost
from .calibration import digest
from .evidence_archive import sealed, verify
from .execution_facts import identifier
from .profiles import AgentProfile
from .requested_evidence import fields, is_hash, read, require, save

KIND = "orch_benchmark_campaign_plan_v1"
ROLES = ("planner", "worker", "reviewer")
LAUNCH_ROLES = (*ROLES, "verification")
PROVIDERS = {"codex": "openai", "claude": "anthropic"}
TOKENS = ("input", "output", "cache_read", "cache_write")
ROLE_CAPABILITIES = {
    "planner": ("text_input", "text_output"),
    "worker": ("text_input", "text_output", "tool_calling"),
    "reviewer": ("text_input", "text_output", "tool_calling"),
}
MAX_ASSIGNMENTS = 10_000
MAX_TOKENS = 10_000_000


def effective_date(snapshot, at=None):
    if at is None:
        return datetime.fromisoformat(snapshot.as_dict()["generated_at"].upper().replace("Z", "+00:00")).date()
    value = date.fromisoformat(at)
    require(value.isoformat() == at, "as_of must be an ISO calendar date")
    return value


def resolve(snapshot, spec):
    fields(spec, "provider model_id version backend effort", "invalid candidate profile")
    require(identifier(spec["model_id"]) == spec["model_id"] and bool(spec["model_id"])
            and ":" not in spec["model_id"], "an explicit CLI model identifier is required")
    require(isinstance(spec["effort"], str) and bool(spec["effort"]),
            "an explicit reasoning effort is required")
    profile = AgentProfile(spec["backend"], spec["model_id"], spec["effort"])
    require(PROVIDERS[profile.backend] == spec["provider"], "provider and CLI backend do not match")
    require(profile.backend != "codex" or codex_capability.MODEL_ID.fullmatch(profile.model),
            "invalid Codex CLI model identifier")
    model = snapshot.find(f"{spec['provider']}/{spec['model_id']}", spec["version"])
    return profile, model, {**spec, "version": model["version"]}


def _applicable_prices(model, as_of):
    expected = f"{model['provider']}-api"
    return tuple(row for row in model["pricing"] or ()
                 if row["platform"] == expected and row["currency"] == "USD"
                 and (row["effective_from"] is None or row["effective_from"] <= as_of))


def _price(model, on):
    schedules = _applicable_prices(model, on.isoformat())
    if not schedules or len({row["scope"] for row in schedules}) != 1:
        return None
    latest = max(row["effective_from"] or "" for row in schedules)
    latest_rows = [row for row in schedules if (row["effective_from"] or "") == latest]
    return latest_rows[0] if len(latest_rows) == 1 else None


def qualify(snapshot, spec, on, *, identity_mode="immutable"):
    """Evaluate recorded metadata. A positive status never constitutes a runtime receipt."""
    require(identity_mode in ("immutable", "scoped_alias"), "unknown model identity qualification mode")
    profile, model, identity = resolve(snapshot, spec)
    alias = identity_mode == "scoped_alias"
    published = model.get("published", {})
    if profile.backend == "codex":
        listed = published.get("codex_cli_listed")
        efforts = published.get("codex_cli_efforts")
        availability = model["availability"]["cli"]
        cli = False if availability is False else True if listed else None
        effort_source = "/published/codex_cli_efforts"
    else:
        efforts = model["reasoning_efforts"]
        cli = model["availability"]["cli"]
        effort_source = "/reasoning_efforts"
    lifecycle = model["lifecycle"]
    unavailable = (lifecycle["status"] in ("deprecated", "retired")
                   or any(value is not None and value <= on.isoformat()
                          for value in (lifecycle["deprecated_at"], lifecycle["retired_at"]))
                   or (profile.backend == "codex" and model["availability"]["api"] is False))
    moving = (published.get("identity") == "moving_alias"
              or profile.backend == "claude" and published.get("claude_code_alias_target") is not None)
    binding = model["backends"].get(profile.backend)
    provider_sources = {source["id"]: source for source in snapshot.as_dict()["sources"] if source["kind"] == "provider"}

    def sources_for(pointer):
        return {sid for path, ids in model["evidence"].items() if pointer == path or pointer.startswith(path + "/")
                for sid in ids if sid in provider_sources}

    advertised = sources_for("/published/codex_cli_listed" if profile.backend == "codex" else "/availability/cli") if alias else set()
    effort_sources = sources_for("/published/codex_cli_efforts") if alias and profile.backend == "codex" else set()
    roles = {}
    for role, required in ROLE_CAPABILITIES.items():
        unsupported = []
        unknown = []
        if unavailable:
            unsupported.append("lifecycle_unavailable")
        elif lifecycle["status"] is None:
            unknown.append("lifecycle_unknown")
        if alias:
            if model["version"] is not None or published.get("identity") == "exact":
                unsupported.append("scoped_alias_requires_unversioned_identity")
            if cli is not True or not advertised:
                unknown.append("provider_alias_advertisement_unverified")
            if profile.backend == "codex" and not effort_sources:
                unknown.append("provider_alias_effort_unverified")
        elif moving:
            unsupported.append("moving_alias")
        elif model["version"] is None and published.get("identity") != "exact":
            unknown.append("identity_stability_unknown")
        if cli is False or binding is False:
            unsupported.append("cli_unavailable")
        elif cli is None and binding is not True:
            unknown.append("cli_availability_unknown")
        if efforts is None:
            unknown.append("reasoning_efforts_unknown")
        elif profile.effort not in efforts:
            unsupported.append("effort_unsupported")
        for capability in required:
            value = model["capabilities"].get(capability)
            if value is False:
                unsupported.append(f"{capability}_unsupported")
            elif value is None:
                unknown.append(f"{capability}_unknown")
        roles[role] = {"status": ("unsupported" if unsupported else "metadata_incomplete" if unknown
                                  else "metadata_qualified"),
                       "required_capabilities": list(required), "unsupported": unsupported, "unknown": unknown}
    price = _price(model, on)
    statuses = {role["status"] for role in roles.values()}
    return {
        "id": digest(identity), "profile": identity, "cli_profile": profile.spec, "registry_sha256": snapshot.content_hash,
        "as_of": on.isoformat(), "status": next(iter(statuses)) if len(statuses) == 1 else "role_dependent",
        "roles": roles,
        "runtime_verification": {"status": "unverified", "receipt": None,
                                 "requirement": ("fresh_scoped_shared_edit" if profile.backend == "codex"
                                                 else "adapter_verification_contract_required")},
        **({"alias_identity": {"provider": identity["provider"], "requested_alias": identity["model_id"],
                               "provider_advertised_model_id": model["model_id"] if advertised and cli is True else None,
                               "requested_effort": identity["effort"], "observed_effort": None,
                               "locally_confirmed_model_id": None, "runtime_reported_model_id": None,
                               "provider_confirmed_model_id": None, "immutable_model_revision": None,
                               "provider_evidence": [provider_sources[sid] for sid in sorted(advertised | effort_sources)],
                               "verification_status": "requires_campaign_approval_and_fresh_scoped_verification"}}
           if alias else {}),
        "metadata": {"availability": model["availability"], "backend_binding": binding,
                     "capabilities": model["capabilities"], "limits": model["limits"],
                     "identity_stability": published.get("identity"),
                     "lifecycle": lifecycle, "efforts": efforts, "effort_source": effort_source,
                     "evidence": model["evidence"]},
        "pricing": {"status": ("unknown_or_ambiguous" if price is None else
                               "partial" if any(price[key] is None for key in TOKENS) else "available"),
                    "api_schedule": price},
    }


def token_budgets(raw):
    require(isinstance(raw, dict) and raw.keys() <= set(LAUNCH_ROLES), "invalid token budget roles")
    result = {}
    for role in LAUNCH_ROLES:
        counts = raw.get(role, {})
        require(isinstance(counts, dict) and counts.keys() <= set(TOKENS), "invalid token buckets")
        require(all(n is None or type(n) is int and 0 <= n <= MAX_TOKENS for n in counts.values()),
                "token estimates must be nonnegative bounded integers or null")
        result[role] = {key: counts.get(key) for key in TOKENS}
    return result


def _launch_estimate(snapshot, q, counts, role):
    pricing = q["pricing"]["api_schedule"]
    envelope = any(count is not None for count in counts.values())
    total_input = sum(counts[k] for k in TOKENS if k != "output" and counts[k] is not None)
    limits = q["metadata"]["limits"]
    output = counts["output"]
    require(limits["context_tokens"] is None or total_input + (output or 0) <= limits["context_tokens"],
            f"token envelope exceeds Registry context for {q['cli_profile']} {role}")
    require(output is None or limits["output_tokens"] is None or output <= limits["output_tokens"],
            f"token envelope exceeds Registry output limit for {q['cli_profile']} {role}")
    complete = all(counts[key] is not None for key in TOKENS)
    amount = None
    reasons = [key + "_unknown" for key in ("context_tokens", "output_tokens") if limits[key] is None]
    if not complete:
        reasons.append("token_estimate_incomplete" if envelope else "token_estimate_missing")
    if pricing is None:
        reasons.append("api_schedule_unknown_or_ambiguous")
    elif complete:
        quote = estimate_token_cost(counts, pricing, pricing["unit_tokens"], digest(pricing), digest(counts))
        amount = quote.usd
        if amount is None:
            reasons.append(quote.source)

    # Reuse the current Codex quote rules. Other adapters need distinct
    # admission policies. Only complete Registry pricing for nonzero buckets
    # can support an admission estimate.
    admission = None
    admission_basis = None
    profile = q["profile"]
    if profile["backend"] == "codex":
        configured = AgentProfile(profile["backend"], profile["model_id"], profile["effort"])
        model = snapshot.find(f"{profile['provider']}/{profile['model_id']}", profile["version"])
        applicable = _applicable_prices(model, q["as_of"])
        rates = codex_rules.rates(snapshot, configured)
        # The runtime quote only handles undated rates. A dated row in scope
        # can supersede one or more of those rows, even when API pricing is ambiguous.
        if any(row["effective_from"] is not None for row in applicable):
            reasons.append("registry_admission_applicable_dated_rates")
        elif not rates or rates != applicable:
            reasons.append("registry_admission_schedule_unknown_or_ambiguous")
        elif complete and any(row[key] is None and (not key.startswith("cache_") or counts[key] != 0)
                              for row in rates for key in TOKENS):
            reasons.append("registry_admission_rates_incomplete")
        elif complete:
            # Round the maximum Rules quote upward without losing precision.
            quotes = []
            for row in rates:
                input_rate = max(Fraction(row[key]) for key in ("input", "cache_read", "cache_write")
                                 if row[key] is not None)
                quotes.append((total_input * input_rate + output * Fraction(row["output"])) / row["unit_tokens"])
            admission = ceil(max(quotes) * 1000)
            admission_basis = {"source": "codex_rules_registry_token_envelope", "rates_sha256": digest(rates)}
    if admission is None:
        reasons.append("registry_admission_quote_unknown")
    return {"profile_id": q["id"], "role": role, "token_buckets": counts,
            "api_equivalent_usd": amount, "api_schedule_sha256": digest(pricing) if pricing is not None else None,
            "admission_mills": admission, "admission_basis": admission_basis, "unknowns": reasons}


def _sum_known(entries, key):
    values = [Decimal(str(row[key])) for row in entries if row[key] is not None]
    return {"known_subtotal": (str(sum(values)) if key == "api_equivalent_usd" else int(sum(values))) if values else None,
            "estimated_starts": len(values), "unknown_starts": len(entries) - len(values)}


def _budget(assignments, launch_estimates):
    launches = [launch_estimates[launch["profile_id"], launch["role"]] for row in assignments for launch in row["launches"]]
    by_role = {role: [r for r in launches if r["role"] == role] for role in LAUNCH_ROLES}
    admission = _sum_known(launches, "admission_mills")
    reserve = _sum_known(by_role["reviewer"], "admission_mills")
    api = _sum_known(launches, "api_equivalent_usd")
    return {
        "assignments": len(assignments), "candidate_runs": sum(row["arm"] == "candidate" for row in assignments),
        "control_runs": sum(row["arm"] == "control" for row in assignments),
        "scoped_verifications": len(by_role["verification"]), "max_model_starts": len(launches),
        "starts_by_role": {role: len(rows) for role, rows in by_role.items()},
        "registry_admission_ceiling_mills": admission["known_subtotal"] if not admission["unknown_starts"] else None,
        "protected_reviewer_starts": len(by_role["reviewer"]),
        "protected_reviewer_reserve_mills": reserve["known_subtotal"] if not reserve["unknown_starts"] else None,
        "api_equivalent_estimate_usd": api["known_subtotal"] if not api["unknown_starts"] else None,
        "coverage": {"registry_admission_mills": admission, "reviewer_reserve_mills": reserve, "api_equivalent_usd": api},
        "unknowns": dict(sorted(Counter(reason for launch in launches for reason in launch["unknowns"]).items())),
    }


def compile_plan(spec, snapshot, catalog):
    optional = "".join(f" {key}" for key in ("identity_mode", "repetition_start", "replicate_of") if key in spec)
    fields(spec, "schema registry_sha256 suite classification candidates controls planner reviewer "
                 "repetitions seed as_of token_budgets" + optional,
           "invalid campaign specification")
    mode = spec.get("identity_mode", "immutable")
    require(mode in ("immutable", "scoped_alias"), "unknown model identity qualification mode")
    require(type(spec["schema"]) is int and spec["schema"] == 1, "unsupported campaign specification")
    require(spec["registry_sha256"] == snapshot.content_hash, "Registry snapshot digest mismatch")
    fields(spec["suite"], "name version sha256", "invalid pinned suite identity")
    pinned = spec["suite"]
    suite = catalog.versions.get((pinned["name"], pinned["version"]))
    require(suite and pinned["sha256"] == suite["sha256"], "suite version or digest mismatch")
    require(spec["classification"] == suite["window"] == "training",
            "onboarding requires a training suite. Holdout evaluation is separate")
    require(suite["protocol"] == benchmark_manifest.UNATTENDED, "unsupported benchmark planning protocol")
    repeats, seed = spec["repetitions"], spec["seed"]
    require(type(repeats) is int and repeats >= 1, "repetitions must be a positive integer")
    start = spec.get("repetition_start", 1)
    require(type(start) is int and 1 <= start and start + repeats <= 2**63, "invalid repetition ordinal range")
    if "replicate_of" in spec:
        parent = spec["replicate_of"]
        fields(parent, "campaign approval", "invalid replicate lineage")
        require(all(is_hash(value) for value in parent.values()), "invalid replicate lineage")
    require(seed is None or type(seed) is int and 0 <= seed < 2**63, "invalid order seed")
    require(isinstance(spec["candidates"], list) and bool(spec["candidates"]) and isinstance(spec["controls"], list),
            "at least one candidate and an explicit controls list are required")
    require((len(spec["candidates"]) + len(spec["controls"])) * repeats * len(suite["families"]) <= MAX_ASSIGNMENTS,
            "campaign exceeds assignment limit")
    on = effective_date(snapshot, spec["as_of"])
    tokens = token_budgets(spec["token_budgets"])
    qualifications = {}
    estimates = {}

    def profile_id(profile, role):
        q = qualify(snapshot, profile, on, identity_mode=mode)
        require(q["roles"][role]["status"] != "unsupported",
                f"unsupported {role} profile {q['cli_profile']}: {', '.join(q['roles'][role]['unsupported'])}")
        qualifications[q["id"]] = q
        return q["id"]

    planner, reviewer = (profile_id(spec[role], role) for role in ("planner", "reviewer"))
    candidates, controls = (sorted(profile_id(specification, "worker") for specification in spec[arm])
                            for arm in ("candidates", "controls"))
    workers = candidates + controls
    require(len(set(workers)) == len(workers), "duplicate candidate or control profile")
    require(len({q["cli_profile"] for q in qualifications.values()}) == len(qualifications),
            "ambiguous Registry revisions use the same CLI profile")

    # Ordering, arm membership, and price dates do not give an existing
    # assignment a fresh identity. Select a new ordinal explicitly.
    config = {"protocol": suite["protocol"], "unattended_contract": benchmark_manifest.UNATTENDED_CONTRACT,
              "classification": spec["classification"], "registry_sha256": snapshot.content_hash,
              "suite_sha256": suite["sha256"], "planner": planner, "reviewer": reviewer, "token_budgets": tokens,
              "strategy": "rules", "slots": 1, "tasks": 1, "attempt_limits": dict.fromkeys(ROLES, 1),
              "verification_policy": "fresh_once_per_distinct_profile_per_assignment", "retries": 0,
              "fallbacks": 0, "substitutions": 0}
    comparison = digest(config)
    groups = [(task, n, digest([comparison, task["family"], n]))
              for task in suite["families"] for n in range(start, start + repeats)]
    if seed is not None:
        groups.sort(key=lambda group: digest([seed, group[2]]))
    assignments = []
    replicates = []
    control_ids = set(controls)
    for task, n, replicate in groups:
        replicates.append({"id": replicate, "family": task["family"], "repetition": n,
                           "matched_controls": [digest([replicate, p]) for p in controls]})
        arms = workers if seed is None else sorted(workers, key=lambda worker: digest([seed, replicate, worker]))
        for worker in arms:
            arm = "control" if worker in control_ids else "candidate"
            roles = {"planner": planner, "reviewer": reviewer, "worker": worker}
            verifications = list(dict.fromkeys(roles[role] for role in ROLES))
            launches = [{"profile_id": p, "role": "verification"} for p in verifications]
            launches.extend({"profile_id": roles[role], "role": role} for role in ROLES)
            for launch in launches:
                p, role = launch["profile_id"], launch["role"]
                if (p, role) not in estimates:
                    estimates[p, role] = _launch_estimate(snapshot, qualifications[p], tokens[role], role)
            assignments.append({
                "id": digest([replicate, worker]), "replicate_id": replicate, "repetition": n, "arm": arm,
                "family": task["family"], "family_revision": digest(task), "window": suite["window"],
                "profiles": roles, "launches": launches,
                "scoped_verifications": benchmark_manifest.verification_count(roles),
            })
    budget = _budget(assignments, estimates)
    incomplete = sorted((profile, role) for profile, role in estimates if role != "verification"
                        and qualifications[profile]["roles"][role]["status"] != "metadata_qualified")
    normalized = {**spec, "as_of": on.isoformat(), "token_budgets": tokens,
                  "planner": qualifications[planner]["profile"], "reviewer": qualifications[reviewer]["profile"],
                  "candidates": [qualifications[p]["profile"] for p in candidates],
                  "controls": [qualifications[p]["profile"] for p in controls]}
    return sealed({
        "kind": KIND, "execution_authority": None, "request": normalized, "configuration": config,
        "qualification_blockers": [{"profile_id": p, "role": r} for p, r in incomplete],
        "profiles": [qualifications[p] for p in sorted(qualifications)],
        "families": suite["families"], "replicates": replicates, "assignments": assignments,
        "launch_estimates": [estimates[key] for key in sorted(estimates)], "budget": budget,
    })


def validate_plan(plan, snapshot, catalog):
    verify(plan)
    require(plan.get("kind") == KIND and plan == compile_plan(plan["request"], snapshot, catalog),
            "campaign plan differs from the pinned inputs")
    return plan


def human(plan, *, preview=False):
    b = plan["budget"]
    suite = plan["request"]["suite"]
    lines = [
        f"Calibration campaign {plan['sha256']}",
        f"Suite {suite['name']} {suite['version']} ({suite['sha256']})",
        f"{b['assignments']} assignments ({b['candidate_runs']} candidate, {b['control_runs']} control)",
        f"{b['scoped_verifications']} fresh scoped verifications, {b['max_model_starts']} maximum model starts",
        f"{b['protected_reviewer_starts']} protected Reviewer starts",
    ]
    if "repetition_start" in plan["request"]:
        start = plan["request"]["repetition_start"]
        lines.append(f"Repetition ordinals {start} through {start + plan['request']['repetitions'] - 1}")
    for label, field, coverage in (
        ("Registry admission ceiling (mills)", "registry_admission_ceiling_mills", "registry_admission_mills"),
        ("Reviewer reserve (mills)", "protected_reviewer_reserve_mills", "reviewer_reserve_mills"),
        ("API-equivalent estimate (USD)", "api_equivalent_estimate_usd", "api_equivalent_usd"),
    ):
        subtotal = b["coverage"][coverage]
        value = b[field] if b[field] is not None else "unknown"
        lines.append(f"{label} {value} ({subtotal['unknown_starts']} starts lack estimates)")
    lines.append(f"{len(plan['qualification_blockers'])} profile/role metadata gaps. Runtime verification is outstanding.")
    if preview:
        profiles = {q["id"]: q["cli_profile"] for q in plan["profiles"]}
        names = {task["family"]: task["name"] for task in plan["families"]}
        for n, row in enumerate(plan["assignments"], 1):
            lines.append(f"{n:>4}  {names[row['family']]}  repeat {row['repetition']}  "
                         f"{row['arm']}  {profiles[row['profiles']['worker']]}  {row['id']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True, help="pinned Registry JSON snapshot")
    parser.add_argument("--catalog", type=Path, help="additional suite catalog directory")
    commands = parser.add_subparsers(dest="command", required=True)
    query = commands.add_parser("qualify", help="inspect one profile's recorded metadata")
    query.add_argument("identity", metavar="PROVIDER/MODEL_ID")
    query.add_argument("--backend", choices=tuple(PROVIDERS), required=True)
    query.add_argument("--effort", required=True)
    query.add_argument("--version")
    query.add_argument("--as-of")
    query.add_argument("--identity-mode", choices=("immutable", "scoped_alias"), default="immutable")
    generate = commands.add_parser("generate", help="compile and optionally save a sealed plan")
    generate.add_argument("request", type=Path)
    generate.add_argument("--output", type=Path)
    for command in ("validate", "preview", "estimate"):
        commands.add_parser(command).add_argument("plan", type=Path)
    args = parser.parse_args(argv)
    try:
        snapshot = registry.load(args.registry)
        if args.command == "qualify":
            provider, sep, model = args.identity.partition("/")
            require(bool(sep), "expected PROVIDER/MODEL_ID")
            result = qualify(snapshot, {"provider": provider, "model_id": model, "version": args.version,
                                        "backend": args.backend, "effort": args.effort},
                             effective_date(snapshot, args.as_of), identity_mode=args.identity_mode)
        else:
            catalog = benchmark_catalog.load(args.catalog)
            if args.command == "generate":
                result = compile_plan(read(args.request), snapshot, catalog)
                if args.output:
                    save(args.output, result)
            else:
                plan = validate_plan(read(args.plan), snapshot, catalog)
                if args.command == "preview":
                    print(human(plan, preview=True))
                    return 0
                result = plan["budget"] if args.command == "estimate" else {"valid": True, "sha256": plan["sha256"]}
        print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        parser.exit(2, f"benchmark campaign: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
