"""Scoped Codex verification receipts under the existing routing authority."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from contextlib import contextmanager
from math import isfinite
from pathlib import Path

from . import codex_capability as codex
from . import codex_hardened, codex_rules, live_routing, registry

FORMAT = 2
BINDING_VERSION = 1
DIGEST = re.compile(r"[0-9a-f]{64}")
TEXT = ("text_input", "text_output")


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _sign(key: bytes, purpose: bytes, value: bytes) -> str:
    return hmac.digest(key, purpose + b"\0" + value, "sha256").hex()


def _projection(snapshot, profile) -> dict:
    if profile.backend != "codex" or not profile.model or not profile.effort or not codex.MODEL_ID.fullmatch(
        profile.model
    ):
        raise live_routing.RoutingUnavailable("codex_exact_profile_required")
    matches = snapshot.records(profile.model)
    if len(matches) != 1 or matches[0]["provider"] != "openai":
        raise live_routing.RoutingUnavailable("codex_registry_identity_unverified")
    model, = matches
    published = model.get("published", {})
    efforts = published.get("codex_cli_efforts")
    if not published.get("codex_cli_listed") or efforts is None:
        raise live_routing.RoutingUnavailable("codex_published_profile_unknown")
    if profile.effort not in efforts:
        raise live_routing.RoutingUnavailable("effort_unsupported")
    projection = _model_facts(model)
    target = published.get("api_alias_target")
    if target:
        targets = snapshot.records(target)
        if targets:
            if (len(targets) != 1 or targets[0]["provider"] != "openai"
                    or targets[0].get("published", {}).get("identity") == "moving_alias"
                    or targets[0].get("published", {}).get("api_alias_target")):
                raise live_routing.RoutingUnavailable("codex_alias_target_unverified")
            projection["alias_target_facts"] = _model_facts(targets[0])
    projection["listed_effort"] = profile.effort
    return projection


def _model_facts(model: dict) -> dict:
    published = model.get("published", {})
    life = model["lifecycle"]
    if (life["status"] in ("deprecated", "retired")
            or model["availability"]["api"] is False or model["availability"]["cli"] is False):
        raise live_routing.RoutingUnavailable("codex_model_unavailable")
    if (model["backends"].get("codex") is False
            or any(model["capabilities"].get(name) is False for name in TEXT)):
        raise live_routing.RoutingUnavailable("codex_capability_unsupported")
    return {
        "identity": [model["provider"], model["model_id"], model["version"]],
        "stability": published.get("identity"), "alias_target": published.get("api_alias_target"),
        "lifecycle": life["status"], "retired_at": life["retired_at"],
        "api_available": model["availability"]["api"], "cli_available": model["availability"]["cli"],
        "backend_compatible": model["backends"].get("codex"),
        "text": {name: model["capabilities"].get(name) for name in TEXT},
    }


def _check_date(projection: dict, now: float) -> None:
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).date().isoformat()
    for facts in (projection, projection.get("alias_target_facts", {})):
        if (date := facts.get("retired_at")) and date <= today:
            raise live_routing.RoutingUnavailable("codex_model_unavailable")


def profile_preflight(cfg, snapshot, profile, now):
    """Describe Registry qualification and the existing quote independently of receipts."""
    try:
        _check_date(_projection(snapshot, profile), now)
    except live_routing.RoutingUnavailable as exc:
        return {"registry_status": str(exc), "planning_quote_usd": None}
    quote = codex_rules.quote(snapshot, cfg, profile)
    return {"registry_status": "codex_requested_profile_listed", "planning_quote_usd": quote.usd,
            "planning_quote_source": quote.source}


def _binding(cfg, profile, capability, projection, seal, credential) -> dict:
    return {
        "version": BINDING_VERSION, "method": codex.METHOD, "profile": profile.spec,
        "registry_facts": projection,
        "invocation": {
            "authentication": "api_key", "credential_scope": _sign(seal, b"credential", credential.encode()),
            "cli_version": capability.version, "executable": _digest([str(capability.path), capability.executable]),
            "operator_workspace": _digest(str(cfg.cwd.resolve(strict=True))),
            "sandbox": "read-only", "workspace": "disposable", "approval": "never",
            "arguments": codex.command_arguments(cfg, profile),
        },
    }


def _boot_clock() -> tuple[str | None, float]:
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None, time.monotonic()
    return _digest(boot) if boot else None, time.monotonic()


@contextmanager
def _storage(cfg, *, create=False):
    root = live_routing._directory().absolute()
    workspace = cfg.cwd.resolve(strict=True)
    directory = root / "codex-v2"
    registry._safe_state_path(directory, (workspace, *live_routing.SANDBOX_TEMP_ROOTS))
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    live_routing._private(root.lstat(), directory=True)
    with registry._state_dir(root) as parent:
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        with registry._state_dir("codex-v2", parent=parent) as fd:
            live_routing._private(os.fstat(fd), directory=True)
            if create:
                try:
                    registry.publish_bytes(secrets.token_bytes(32), directory / "seal")
                except FileExistsError:
                    pass
            with registry._state_file("seal", fd) as file:
                live_routing._private(os.fstat(file.fileno()))
                seal = file.read(33)
            if len(seal) != 32:
                raise ValueError("invalid seal")
            yield directory, fd, seal


def _read(fd: int, name: str, limit: int) -> bytes:
    with registry._state_file(name, fd) as file:
        live_routing._private(os.fstat(file.fileno()))
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized receipt")
    return data


def _receipt(fd: int, seal: bytes, ref: str) -> dict:
    if not DIGEST.fullmatch(ref):
        raise ValueError("invalid receipt ID")
    raw = _read(fd, f"receipt-{ref}.json", 16384)
    if not hmac.compare_digest(ref, _sign(seal, b"receipt", raw)):
        raise ValueError("invalid receipt authentication")
    data = json.loads(raw, object_pairs_hook=registry._object, parse_constant=registry._constant)
    binding = data["binding"]
    if (type(data["version"]) is not int or data["version"] != FORMAT
            or type(binding["version"]) is not int
            or (binding["version"], binding["method"]) not in (
                (BINDING_VERSION, codex.METHOD), (2, codex_rules.LEGACY_METHOD), (2, codex_rules.METHOD),
                (2, codex_hardened.METHOD))):
        raise ValueError("unsupported attestation version or method")
    if data["binding_digest"] != _digest(binding):
        raise ValueError("invalid binding digest")
    return data


def _public(data: dict, ref: str) -> dict:
    return {
        "attestation": ref, "format_version": FORMAT, "binding_digest": data["binding_digest"],
        "profile": data["binding"]["profile"], "method": data["binding"]["method"],
        "registry_hash": data["registry_hash"], "verified_at": data["verified_at"],
        "expires_at": data["verified_at"] + live_routing.VALID_FOR,
        "cli_version": data["binding"]["invocation"]["cli_version"],
        "authentication": data["binding"]["invocation"]["authentication"],
        "scope": ("shared_edit" if data["binding"]["method"] in (codex_rules.LEGACY_METHOD, codex_rules.METHOD)
                  else "hardened_shared_edit" if data["binding"]["method"] == codex_hardened.METHOD
                  else "disposable_read_only"), "verified_request": data["verified_request"],
        "arguments": data["binding"]["invocation"]["arguments"],
        "verification_estimate_usd": data["verification_estimate_usd"], "budget_evidence": None,
        **({"runtime_contract": value} if (value := data["binding"]["invocation"].get("runtime_contract")) else {}),
    }


def _latest_name(profile) -> str:
    return f"latest-{_digest(profile.spec)}"


def _applicable(data, binding, now, clock) -> str:
    old = data["binding"]
    if old["invocation"] != binding["invocation"]:
        return ("attestation_account_changed" if old["invocation"]["credential_scope"]
                != binding["invocation"]["credential_scope"] else "attestation_invocation_changed")
    if old != binding:
        return "attestation_registry_binding_changed"
    verified_at = data["verified_at"]
    boot, ticks = clock
    if (not isfinite(now) or now < verified_at
            or (boot is not None and boot == data["boot"] and ticks < data["monotonic"])):
        return "attestation_clock_rollback"
    if (now >= verified_at + live_routing.VALID_FOR or (boot is not None and boot == data["boot"]
            and ticks >= data["monotonic"] + live_routing.VALID_FOR)):
        return "attestation_expired"
    return "attestation_request_verified"


def _requirement_gaps(profile, requirements, workspace, permission) -> list[str]:
    gaps = [req.value for req in requirements.capabilities if req.value not in TEXT and req.mandatory]
    gaps.extend(f"tool:{req.value}" for req in requirements.tools if req.mandatory)
    gaps.extend(name for name in ("context_tokens", "output_tokens", "quality_floor", "budget_basis")
                if (req := getattr(requirements, name)) is not None and req.mandatory)
    for name, value in (("workspace", workspace), ("permission", permission)):
        requirement = getattr(requirements, name)
        if requirement and requirement.mandatory and requirement.value != value:
            gaps.append(name)
    if (allowed := requirements.allowed_backends) and allowed.mandatory and profile.backend not in allowed.value:
        gaps.append("backend")
    if (pin := requirements.pin) and any(
        (required := getattr(pin.value, field)) is not None and required != getattr(profile, field)
        for field in ("backend", "model", "effort")
    ):
        gaps.append("pin")
    return gaps


def compatibility(cfg, snapshot, profile, capability, *, now=None, workspace="disposable",
                  read_only=True, permission="read-only", requirements=None) -> dict:
    """Evaluate current applicability without granting strict eligibility or a cost quote."""
    now = time.time() if now is None else now
    if snapshot is None:
        return {"status": "registry_unavailable"}
    try:
        projection = _projection(snapshot, profile)
        _check_date(projection, now)
        if capability.reason != "supported" or not codex.current(cfg, capability):
            return {"status": capability.reason if capability.reason != "supported"
                    else "codex_invocation_context_changed"}
        codex.require_scope(capability, "api-key", "disposable-read-only")
        credential = codex.configured_key()
        if not credential:
            return {"status": "codex_api_key_required"}
        with _storage(cfg) as (_, fd, seal):
            ref = _read(fd, _latest_name(profile), 64).decode("ascii")
            data = _receipt(fd, seal, ref)
            binding = _binding(cfg, profile, capability, projection, seal, credential)
            status = _applicable(data, binding, now, _boot_clock())
        gaps = [] if requirements is None else _requirement_gaps(profile, requirements, workspace, permission)
        applicable_scope = workspace == "disposable" and read_only and permission == "read-only"
        decision = status
        if status == "attestation_request_verified":
            if not applicable_scope:
                decision = "attestation_invocation_scope_mismatch"
            elif gaps:
                decision = "attestation_requirements_unverified"
        return {
            "status": decision,
            "verification_scope_status": status,
            "receipt": _public(data, ref),
            "strict_eligibility_evidence": False,
            "unverified_requirements": ["served_model", "served_effort", *gaps],
        }
    except live_routing.RoutingUnavailable as exc:
        return {"status": str(exc)}
    except FileNotFoundError:
        return {"status": "attestation_missing"}
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return {"status": "attestation_unverifiable"}


def show(cfg, ref: str) -> dict:
    with _storage(cfg) as (_, fd, seal):
        return _public(_receipt(fd, seal, ref), ref)


async def verify(cfg, snapshot, profile, estimate: float, *, confirm: bool, authentication: str | None) -> dict:
    if confirm is not True:
        raise live_routing.RoutingUnavailable("codex_model_call_confirmation_required")
    if authentication != "api-key":
        raise live_routing.RoutingUnavailable("codex_explicit_api_key_authentication_required")
    if type(estimate) not in (int, float) or not isfinite(estimate) or estimate <= 0:
        raise live_routing.RoutingUnavailable("positive_attempt_estimate_required")
    projection = _projection(snapshot, profile)
    started = time.time()
    _check_date(projection, started)
    credential = codex.configured_key()
    if not credential:
        raise live_routing.RoutingUnavailable("codex_api_key_required")
    capability = codex.inspect(cfg)
    if capability.reason != "supported":
        raise live_routing.RoutingUnavailable(capability.reason)
    codex.require_scope(capability, "api-key", "disposable-read-only")
    with _storage(cfg, create=True) as (directory, fd, seal):
        binding = _binding(cfg, profile, capability, projection, seal, credential)
        request = await codex.witness(cfg, capability, profile, credential)
        return _publish(directory, fd, seal, _latest_name(profile), binding,
                        snapshot, estimate, started, request)


def _publish(directory, fd, seal, latest, binding, snapshot, estimate, started, request):
    boot, ticks = _boot_clock()
    now = time.time()
    if now < started:
        raise live_routing.RoutingUnavailable("attestation_clock_rollback")
    data = {
        "version": FORMAT, "registry_hash": snapshot.content_hash, "binding": binding,
        "binding_digest": _digest(binding), "verified_at": now, "boot": boot, "monotonic": ticks,
        "verification_estimate_usd": str(estimate) if estimate is not None else None, "verified_request": request,
    }
    raw = _canonical(data)
    ref = _sign(seal, b"receipt", raw)
    registry.publish_bytes(raw, directory / f"receipt-{ref}.json", reuse=True)
    os.fsync(fd)
    registry.publish_bytes(ref.encode("ascii"), directory / latest, replace=True)
    os.fsync(fd)
    return _public(data, ref)


def _shared_name(profile, mode, parent=None):
    prefix = "hardened-shared" if parent else "shared"
    scope = [profile.spec, mode]
    if parent and parent.runtime != codex_hardened.RUNTIME:
        scope.append(parent.runtime)
    return f"{prefix}-{_digest(scope)}"


def _shared_binding(cfg, profile, invocation, projection, seal, *, method=codex_rules.METHOD, registry_sha256=None):
    account = invocation.account
    capability = invocation.capability
    contract = capability.contract
    validation = bool(invocation.parent and invocation.parent.validation)
    return {
        "version": 2, "method": method, "profile": profile.spec,
        "registry_facts": projection,
        "invocation": {
            "authentication": account.mode,
            "credential_scope": _sign(seal, b"shared-account", account.binding.encode()),
            "cli_version": capability.version,
            "executable": _digest([str(capability.path), capability.executable, account.launcher]),
            "operator_workspace": _digest(str(cfg.cwd.resolve(strict=True))),
            "login_source": _digest(str(account.source)),
            "sandbox": "workspace-only", "workspace": "shared", "approval": "never",
            "arguments": codex_rules.arguments(cfg, profile, account.mode, contract, hardened=invocation.parent is not None),
            "sandbox_policy": _digest(codex_rules._filesystem(Path("/orch-runtime"), account, capability.path)),
            **({"hardened_policy": invocation.parent.binding(), "registry_sha256": registry_sha256,
                "workspace_identity": list(codex_hardened.workspace_identity(cfg.cwd)),
                "read_only_sandbox_policy": _digest(codex_rules._filesystem(
                    Path("/orch-runtime"), account, capability.path, read_only=True
                ))}
               if invocation.parent else {}),
            **({"public_validation_policy": {
                "arguments": codex_rules.arguments(cfg, profile, account.mode, contract, hardened=True, validation=True),
                "worker": _digest(codex_rules._filesystem(Path("/orch-runtime"), account, capability.path,
                                                          validation=True)),
                "reviewer": _digest(codex_rules._filesystem(Path("/orch-runtime"), account, capability.path,
                                                            read_only=True, validation=True)),
            }} if validation else {}),
            **({"runtime_contract": contract.identifier} if contract and contract.binary_sha256 else {}),
        },
    }


def shared_compatibility(cfg, snapshot, profile, invocation, now):
    """The scoped receipt proves a successful local request and an exercised edit."""
    try:
        invocation.require_current(cfg)
        projection = _projection(snapshot, profile)
        _check_date(projection, now)
        with _storage(cfg) as (_, fd, seal):
            latest = _shared_name(profile, invocation.account.mode, invocation.parent)
            ref = _read(fd, latest, 64).decode("ascii")
            data = _receipt(fd, seal, ref)
            method = data["binding"]["method"]
            methods = (codex_hardened.METHOD,) if invocation.parent else (codex_rules.LEGACY_METHOD, codex_rules.METHOD)
            if method not in methods:
                raise ValueError("expected shared-edit attestation")
            binding = _shared_binding(cfg, profile, invocation, projection, seal, method=method,
                                      registry_sha256=snapshot.content_hash)
            reason = _applicable(data, binding, now, _boot_clock())
        result = {"status": reason, "receipt": _public(data, ref), "strict_eligibility_evidence": False}
        if reason in ("attestation_account_changed", "attestation_invocation_changed",
                      "attestation_registry_binding_changed"):
            old, new = data["binding"]["invocation"], binding["invocation"]
            buckets = {
                "account_or_workspace_binding": ("credential_scope", "authentication"),
                "workspace_scope": ("operator_workspace", "workspace", "workspace_identity"),
                "credential_state": ("login_source",),
                "executable_identity": ("executable",),
                "cli_version": ("cli_version",),
                "permission_scope": ("sandbox", "approval", "sandbox_policy", "read_only_sandbox_policy",
                                     "public_validation_policy"),
                "invocation_configuration": ("arguments", "runtime_contract"),
                "hardened_policy": ("hardened_policy",),
                "registry_identity": ("registry_sha256",),
            }
            result["context_changes"] = (["registry_facts"] if reason == "attestation_registry_binding_changed" else
                                         [name for name, keys in buckets.items()
                                          if any(old.get(k) != new.get(k) for k in keys)])
        return result
    except live_routing.InvocationContextChanged as exc:
        return {"status": str(exc), "context_changes": list(exc.changes)}
    except live_routing.RoutingUnavailable as exc:
        return {"status": str(exc)}
    except FileNotFoundError:
        return {"status": "attestation_missing"}
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return {"status": "attestation_unverifiable"}


def _configuration_context(before, detected, phase):
    try:
        after_failure = list(codex._configuration_blockers())
    except OSError:
        after_failure = None
    return {"observer": "orch_host", "phase": phase, "before": list(before),
            "detected": list(detected), "after_failure": after_failure}


async def verify_shared(cfg, snapshot, profile, estimate, *, confirm, authentication, diagnostics=None,
                        qualify_runtime=None, hardened=False, provider_policy=None, validation=None, admit=None):

    if confirm is not True:
        raise live_routing.RoutingUnavailable("codex_model_call_confirmation_required")
    if (estimate is not None or authentication == "api-key") and (
        type(estimate) not in (int, float) or not isfinite(estimate) or estimate <= 0
    ):
        raise live_routing.RoutingUnavailable("positive_attempt_estimate_required")
    projection = _projection(snapshot, profile)
    started = time.time()
    _check_date(projection, started)
    codex_rules.project_check(cfg.cwd, hardened=hardened)
    capability = codex.inspect(cfg)
    if diagnostics is not None:
        diagnostics["cli_version"] = capability.version
        diagnostics["runtime_contract"] = capability.contract.identifier if capability.contract else None
    if capability.reason != "supported":
        if diagnostics is not None and capability.configuration_blockers:
            diagnostics["configuration_context"] = _configuration_context(
                capability.configuration_blockers, capability.configuration_blockers, "initial_inspection")
        raise live_routing.RoutingUnavailable(capability.reason)
    contract = capability.contract
    if (contract.binary_sha256 or qualify_runtime is not None) and qualify_runtime != contract.identifier:
        raise live_routing.RoutingUnavailable("codex_runtime_qualification_confirmation_required")
    if contract.binary_sha256:
        if estimate is None:
            raise live_routing.RoutingUnavailable("positive_attempt_estimate_required")
        quote = codex_rules.quote(snapshot, cfg, profile).usd
        if not quote:
            raise live_routing.RoutingUnavailable("codex_api_equivalent_rate_unknown")
        if (hardened or cfg.codex_execution == "hardened") and estimate < quote:
            raise live_routing.RoutingUnavailable("codex_hardened_verification_estimate_below_quote")
    codex.require_scope(capability, authentication, "shared-edit")
    try:
        invocation = codex_rules.Invocation.resolve(cfg, capability, authentication, hardened=hardened,
                                                    provider_policy=provider_policy, validation=validation)
        with _storage(cfg, create=True) as (directory, fd, seal):
            method = codex_hardened.METHOD if invocation.parent else codex_rules.METHOD
            binding = _shared_binding(cfg, profile, invocation, projection, seal, method=method,
                                      registry_sha256=snapshot.content_hash)
            options = {} if admit is None else {"before_spawn": lambda: admit(invocation, profile)}
            request = await codex_rules.witness(cfg, invocation, profile, diagnostics=diagnostics, **options)
            return _publish(directory, fd, seal, _shared_name(profile, authentication, invocation.parent), binding,
                            snapshot, estimate, started, request)
    except live_routing.InvocationContextChanged as exc:
        if diagnostics is not None and "managed_configuration" in exc.changes:
            diagnostics["configuration_context"] = _configuration_context(
                capability.configuration_blockers, exc.configuration_blockers, exc.phase)
        raise


def shared_evidence(cfg, snapshot, profile, invocation, now):
    from .admission import CostEvidence
    from .eligibility import Environment

    if profile not in cfg.codex_request_profiles:
        check = {"status": "codex_request_verification_not_authorized"}
    else:
        check = shared_compatibility(cfg, snapshot, profile, invocation, now)
    reason = check["status"]
    if reason != "attestation_request_verified":
        return (Environment(now, invocation_check=("unsupported", reason)),
                CostEvidence(None, "estimate", reason))
    return (_shared_environment(snapshot, profile, invocation, now, check["receipt"]),
            codex_rules.quote(snapshot, cfg, profile))


def _shared_environment(snapshot, profile, invocation, now, receipt, *,
                        reason="codex_request_verified_operator_authorized"):
    from .eligibility import Environment, LocalEvidence, LocalScope

    local = LocalScope("codex", receipt["binding_digest"], invocation.version, "edit-sandbox", "shared")
    model, = snapshot.records(profile.model)
    evidence = LocalEvidence((model["provider"], model["model_id"], model["version"]), local,
                             receipt["expires_at"], receipt["attestation"], available=True,
                             backend_compatible=True,
                             capabilities=tuple((name, True) for name in TEXT),
                             efforts=(profile.effort,))
    return Environment(now, scope=local, cli_version=invocation.version,
                       permission=local.permission, workspace=local.workspace, evidence=(evidence,),
                       invocation_check=("supported", reason))
