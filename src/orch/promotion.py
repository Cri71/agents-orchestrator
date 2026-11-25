"""Local operator records. This release records synthetic rehearsals only."""

from __future__ import annotations

import json
import os
import secrets
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .adaptive import sha256
from .calibration import canonical, digest
from .execution_facts import identifier
from .prospective import evaluate, validate_evaluation, validate_protocol

LOCATION = Path("/var/lib/orch/routing-promotion")
MAX_VALID_SECONDS = 86400
MAX_RECORD_BYTES = 262144
PURPOSES = ("synthetic_evaluation_authorization", "synthetic_rehearsal")


def _trusted(info, owner, *, directory=False):
    if directory:
        valid = stat.S_ISDIR(info.st_mode)
    else:
        valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or info.st_uid != owner or info.st_mode & 0o022:
        raise ValueError("promotion_storage_untrusted")


@contextmanager
def ledger(*, write=False):
    """Resolve the fixed root-owned path by descriptor, refusing writable parents and links."""
    if sys.platform != "linux":
        raise ValueError("operator_storage_requires_linux")
    if write and (os.geteuid(), os.getuid()) != (0, 0):
        raise ValueError("operator_root_required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        _trusted(os.fstat(fd), 0, directory=True)
        for piece in LOCATION.parts[1:]:
            child = os.open(piece, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            _trusted(os.fstat(fd), 0, directory=True)
        yield _Ledger(fd, 0)
    finally:
        os.close(fd)


class _Ledger:
    """Operations within a checked directory descriptor."""

    def __init__(self, fd, owner):
        _trusted(os.fstat(fd), owner, directory=True)
        self.fd = fd
        self.owner = owner

    def _read(self, name):
        _trusted(os.fstat(self.fd), self.owner, directory=True)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(name, flags, dir_fd=self.fd)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            _trusted(os.fstat(stream.fileno()), self.owner)
            raw = stream.read(MAX_RECORD_BYTES + 1)
        if len(raw) > MAX_RECORD_BYTES:
            raise ValueError("promotion_record_too_large")
        record = json.loads(raw)
        if not isinstance(record, dict) or raw != canonical(record) + b"\n":
            raise ValueError("promotion_record_not_canonical")
        return record

    @contextmanager
    def _lock(self):
        import fcntl

        _trusted(os.fstat(self.fd), self.owner, directory=True)
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(".lock", flags, 0o600, dir_fd=self.fd), "r+b") as stream:
            _trusted(os.fstat(stream.fileno()), self.owner)
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            yield

    def _publish(self, name, record):
        if self._read(name) is not None:
            raise ValueError("promotion_record_already_exists")
        content = canonical(record) + b"\n"
        if len(content) > MAX_RECORD_BYTES:
            raise ValueError("promotion_record_too_large")
        temporary = ".new-" + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=self.fd)
            except FileNotFoundError:
                pass

    def _approval(self, identity):
        if not sha256(identity):
            raise ValueError("invalid_promotion_id")
        record = self._read(identity + ".approval.json")
        if record is not None and (
            record.get("promotion_id") != identity
            or record.get("purpose") not in PURPOSES
            or record.get("format_version") != 1
            or record.get("operator") != f"uid:{self.owner}"
            or record.get("deployment_authorized") is not False
            or digest([record.get(key) for key in ("purpose", "protocol_sha256", "evaluation_sha256")]) != identity
            or digest({key: value for key, value in record.items() if key != "record_sha256"})
            != record.get("record_sha256")
        ):
            raise ValueError("promotion_identity_mismatch")
        return record

    def status(self, identity, *, now=None):
        now = time.time() if now is None else now
        status = {"promotion_id": identity, "live_enabled": False, "deployment_authorized": False}
        approval = self._approval(identity)
        if approval is None:
            return {**status, "state": "missing"}
        revocation = self._read(identity + ".revocation.json")
        if revocation is not None:
            if (revocation.get("promotion_id") != identity
                    or revocation.get("format_version") != 1
                    or revocation.get("operator") != f"uid:{self.owner}"
                    or digest({key: value for key, value in revocation.items() if key != "record_sha256"})
                    != revocation.get("record_sha256")):
                raise ValueError("revocation_identity_mismatch")
            return {**status, "state": "revoked", "approval": approval, "revocation": revocation}
        state = ("expired" if not approval["approved_at"] <= now < approval["expires_at"]
                 else "rehearsal_approved" if approval["purpose"] == "synthetic_rehearsal"
                 else "synthetic_evaluation_authorized")
        return {**status, "state": state, "approval": approval}

    def approve(self, protocol, *, purpose, evaluation_hash=None, valid_seconds, now=None, authorization=None):
        if purpose not in PURPOSES or type(valid_seconds) is not int or not 0 < valid_seconds <= MAX_VALID_SECONDS:
            raise ValueError("invalid_rehearsal_approval")
        if (purpose == "synthetic_rehearsal" and (not sha256(evaluation_hash) or not sha256(authorization))
                or purpose == "synthetic_evaluation_authorization"
                and (evaluation_hash is not None or authorization is not None)):
            raise ValueError("invalid_approval_evidence_binding")
        spec = protocol["spec"]
        identity = digest([purpose, protocol["protocol_sha256"], evaluation_hash])
        with self._lock():
            approved_at = time.time() if now is None else now
            if approved_at < protocol["registered_at"]:
                raise ValueError("invalid_rehearsal_approval")
            if authorization is not None:
                permit = self.status(authorization, now=approved_at)
                if (permit["state"] != "synthetic_evaluation_authorized"
                        or permit["approval"]["protocol_sha256"] != protocol["protocol_sha256"]):
                    raise ValueError("evaluation_authorization_no_longer_valid")
            record = {
                "format_version": 1, "purpose": purpose, "approved_at": approved_at,
                "expires_at": approved_at + valid_seconds,
                "operator": f"uid:{self.owner}", "protocol_sha256": protocol["protocol_sha256"],
                "evaluation_sha256": evaluation_hash, "calibration_sha256": spec["calibration_sha256"],
                "authorization_id": authorization,
                "registry_sha256": spec["registry_sha256"], "adaptive_version": protocol["adaptive_version"],
                "policy": spec["policy"], "roles": ["worker"], "profiles": spec["profiles"],
                "runtime": spec["runtime"], "fallback": "abstain", "estimated_budget_usd": spec["estimated_budget_usd"],
                "estimate_is_billing_cap": False, "deployment_authorized": False, "promotion_id": identity,
            }
            record["record_sha256"] = digest(record)
            self._publish(identity + ".approval.json", record)
        return record

    def revoke(self, identity, reason, *, now=None):
        if not identifier(reason):
            raise ValueError("revocation_reason_code_required")
        with self._lock():
            approval = self._approval(identity)
            if approval is None:
                raise ValueError("promotion_missing")
            # A wall-clock rollback must never block a stop request.
            revoked_at = time.time() if now is None else now
            record = {"format_version": 1, "promotion_id": identity, "reason": reason, "revoked_at": revoked_at,
                      "operator": f"uid:{self.owner}"}
            record["record_sha256"] = digest(record)
            self._publish(identity + ".revocation.json", record)
            return record


def authorize(store, protocol, *, confirmed_protocol, budget, valid_seconds, now=None):
    validate_protocol(protocol)
    if confirmed_protocol != protocol["protocol_sha256"] or budget != protocol["spec"]["estimated_budget_usd"]:
        raise ValueError("protocol_or_budget_confirmation_mismatch")
    return store.approve(protocol, purpose="synthetic_evaluation_authorization",
                         valid_seconds=valid_seconds, now=now)


def promote(store, protocol, evaluation, observations, *, calibration, registry, source,
            confirmed_evaluation, authorization, valid_seconds, now=None):
    validate_protocol(protocol)
    validate_evaluation(evaluation)
    if confirmed_evaluation != evaluation["evaluation_sha256"]:
        raise ValueError("evaluation_confirmation_mismatch")
    checked_at = time.time() if now is None else now
    permit = store.status(authorization, now=checked_at)
    if (permit["state"] != "synthetic_evaluation_authorized"
            or permit["approval"]["protocol_sha256"] != protocol["protocol_sha256"]
            or not permit["approval"]["approved_at"] < min(
                (row["started_at"] for row in observations["runs"]), default=0)
            or max((row["finished_at"] for row in observations["runs"]), default=0) >= permit["approval"]["expires_at"]):
        raise ValueError("evaluation_authorization_missing_or_out_of_scope")
    if evaluation["created_at"] > checked_at:
        raise ValueError("evaluation_created_in_future")
    reproduced = evaluate(protocol, observations, calibration=calibration, registry=registry,
                          source=source, now=evaluation["created_at"])
    if reproduced != evaluation:
        raise ValueError("evaluation_reproduction_mismatch")
    if evaluation["gates"]["status"] != "eligible_for_operator_review":
        raise ValueError("rehearsal_gates_not_satisfied")
    return store.approve(protocol, purpose="synthetic_rehearsal", evaluation_hash=confirmed_evaluation,
                         valid_seconds=valid_seconds, now=now, authorization=authorization)
