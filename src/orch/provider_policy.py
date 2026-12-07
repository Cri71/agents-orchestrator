"""Operator approval and origin checks for hardened CONNECT policy snapshots."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import provider_transport, registry
from .live_routing import SANDBOX_TEMP_ROOTS, RoutingUnavailable, _executable_identity

AUTHORITIES = frozenset(("chatgpt.com", "us.chatgpt.com"))
LIMIT = 32 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")
FIELDS = frozenset(("version", "runtime_contract", "broker_sha256", "tls_ca_bundle_sha256",
                    "reviewed_at", "expires_at", "destinations"))


@dataclass(frozen=True)
class Selection:
    path: Path
    approval: str | None


@dataclass(frozen=True)
class ReviewedPolicy:
    canonical: bytes
    sha256: str
    transport: provider_transport.Policy

    def status(self, selection, *, runtime, broker, ca_bundle):
        document = json.loads(self.canonical)
        if document["runtime_contract"] != runtime:
            return "codex_hardened_provider_runtime_mismatch"
        if document["broker_sha256"] != broker:
            return "codex_hardened_provider_broker_mismatch"
        if document["tls_ca_bundle_sha256"] != ca_bundle:
            return "codex_hardened_provider_tls_mismatch"
        if time.time() < document["reviewed_at"]:
            return "codex_hardened_provider_policy_not_current"
        if not self.transport.current():
            return "codex_hardened_provider_policy_expired"
        if selection.approval is None:
            return "codex_hardened_provider_policy_approval_missing"
        if selection.approval != self.sha256:
            return "codex_hardened_provider_policy_mismatch"
        return "approved"


def _parse(raw):
    document = json.loads(raw.decode("utf-8"), object_pairs_hook=registry._object, parse_constant=registry._constant)
    if (not isinstance(document, dict) or document.keys() != FIELDS
            or type(document["version"]) is not int or document["version"] != 1
            or not isinstance(document["runtime_contract"], str)
            or not re.fullmatch(r"[a-z0-9.-]{1,80}", document["runtime_contract"])
            or any(not isinstance(document[name], str) or not SHA256.fullmatch(document[name])
                   for name in ("broker_sha256", "tls_ca_bundle_sha256"))
            or any(type(document[name]) is not int for name in ("reviewed_at", "expires_at"))
            or not 0 < document["reviewed_at"] < document["expires_at"] <= 253402300799):
        raise ValueError
    entries = document["destinations"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= len(AUTHORITIES):
        raise ValueError
    destinations = []
    for entry in entries:
        if (not isinstance(entry, dict) or entry.keys() != {"authority", "port", "address", "provenance"}
                or not isinstance(entry["authority"], str) or entry["authority"] not in AUTHORITIES
                or type(entry["port"]) is not int or entry["port"] != 443
                or not isinstance(entry["address"], str)
                or not isinstance(entry["provenance"], str) or not 1 <= len(entry["provenance"]) <= 512
                or not entry["provenance"].strip() or not entry["provenance"].isprintable()):
            raise ValueError
        destinations.append((entry["authority"], str(ipaddress.ip_address(entry["address"]))))
    policy = provider_transport.Policy(tuple(destinations), document["expires_at"])
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    return ReviewedPolicy(canonical, hashlib.sha256(canonical).hexdigest(), policy)


@contextmanager
def _trusted_directory(path):
    # Validate the directories we actually traverse, even during rename or replacement.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        trusted = {os.fstat(fd).st_uid, os.getuid()}
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid not in trusted or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
                raise ValueError
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError
        yield fd
    finally:
        os.close(fd)


def load(selection, workspace):
    if selection is None:
        raise RoutingUnavailable("codex_hardened_provider_policy_missing")
    path = selection.path
    if path.anchor != "/" or ".." in path.parts or not path.name:
        raise RoutingUnavailable("codex_hardened_provider_policy_origin_untrusted")
    try:
        if any(path.parent.is_relative_to(root) for root in (workspace.resolve(strict=True), *SANDBOX_TEMP_ROOTS)):
            raise ValueError
        with _trusted_directory(path.parent) as directory, registry._state_file(path.name, directory) as stream:
            identity = os.fstat(stream.fileno())
            if identity.st_mode & 0o077:
                raise ValueError
            raw = stream.read(LIMIT + 1)
            if _executable_identity(os.fstat(stream.fileno())) != _executable_identity(identity):
                raise ValueError
    except FileNotFoundError:
        raise RoutingUnavailable("codex_hardened_provider_policy_missing") from None
    except (OSError, ValueError, RuntimeError):
        raise RoutingUnavailable("codex_hardened_provider_policy_origin_untrusted") from None
    try:
        if len(raw) > LIMIT:
            raise ValueError
        return _parse(raw)
    except (ValueError, RecursionError):
        raise RoutingUnavailable("codex_hardened_provider_policy_invalid") from None
