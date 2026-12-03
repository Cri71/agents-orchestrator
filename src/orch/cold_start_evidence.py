"""Phase 7B artifact adapter for offline cold-start comparison."""

from copy import deepcopy

from .calibration import digest
from .cold_start import (
    CalibrationSnapshot,
    HistoricalProjection,
    IndexedEvidenceLookup,
    task_features,
)
from .profiles import AgentProfile
from .ranking import MetricEvidence, RankingEvidence
from .requested_calibration import KIND, report
from .requested_evidence import COMMIT, artifact, fields, is_hash, number, require


def project(source, reviewed_digest, bindings, record, task, baseline):
    if not is_hash(reviewed_digest):
        return HistoricalProjection("review_required")
    try:
        if isinstance(source, IndexedEvidenceLookup):
            if reviewed_digest != source.review_digest:
                return HistoricalProjection("invalid_or_unreviewed_snapshot")
            if bindings is None:
                return HistoricalProjection("incompatible_runtime_bindings")
            return source.lookup(record, task, baseline, bindings=bindings)
        data, review = reviewed_source(source, reviewed_digest)
        return _ReviewedArtifact(data, review, reviewed_digest, bindings).lookup(record, task, baseline)
    except Exception:  # noqa: BLE001
        # A failed optional source supplies no measurements or provider detail.
        return HistoricalProjection("invalid_or_unreviewed_snapshot")


def reviewed_source(source, reviewed_digest):
    """Validate the existing portable evidence and recompute its digest-bound report."""
    frozen = source.snapshot()
    require(type(frozen) is CalibrationSnapshot, "invalid calibration snapshot")
    data, cutoff, until = deepcopy(frozen.artifact), frozen.cutoff, frozen.until
    fields(data, "kind rows sha256", "invalid requested-profile artifact")
    require(isinstance(data["rows"], list) and artifact(data["rows"]) == data,
            "invalid requested-profile artifact or digest")
    require(number(until), "projection requires a closed holdout")
    result = report(data, cutoff=cutoff, until=until)
    require(digest(result) == reviewed_digest, "reviewed requested-profile report digest is required")
    return data, result


class _ReviewedArtifact:
    def __init__(self, data, report_data, reviewed_digest, bindings):
        cutoff, until = report_data["cutoff"], report_data["holdout_end"]
        fields(bindings, "implementation protocol environment evaluator", "invalid routing calibration bindings")
        require(is_hash(bindings["implementation"], COMMIT)
                and all(is_hash(bindings[key]) for key in ("protocol", "environment", "evaluator")),
                "invalid routing calibration binding identity")
        self.reference = reviewed_digest
        self.until = until
        self.review = {k: report_data[k] for k in ("cutoff", "holdout_end", "evidence_sha256",
                                                  "freshness_seconds", "policy")}
        self.bindings = {key: bindings[key] for key in ("implementation", "protocol", "environment")}
        self.evaluator = bindings["evaluator"]
        self.comparisons = {row["comparison_sha256"]: row for row in report_data["comparisons"]}
        self.expiration = {}
        for row in data["rows"]:
            if (row["provenance"] == "controlled" and row["strategy"] in ("A", "B")
                    and row["finished_at"] is not None and row["available_at"] < cutoff
                    and row["finished_at"] >= cutoff - report_data["freshness_seconds"]):
                key = digest([row["scope"], row["task"], row["evaluator"]])
                expiration = row["finished_at"] + report_data["freshness_seconds"]
                self.expiration[key] = min(self.expiration.get(key, expiration), expiration)

    def lookup(self, record, task, baseline):
        context = record["context"]

        def result(status, evidence=(), reasons=(), comparison=None):
            review = dict(self.review)
            if comparison is not None:
                review.update(comparison=comparison, expires_at=self.expiration.get(comparison["comparison_sha256"]))
            return HistoricalProjection(status, evidence, self.reference, KIND, reasons, review)

        if (context.get("subrole") != "worker" or context.get("identity_policy") != "request_verified"
                or context.get("authentication") not in ("subscription", "api-key")
                or baseline.registry_hash != record["registry_hash"]):
            return result("incompatible_identity_scope")
        at = context.get("evaluated_at")
        if not number(at) or self.until > at:
            return result("unavailable_at_decision_time")
        scope = {**self.bindings, "registry": baseline.registry_hash,
                 "workspace": context.get("workspace"), "permission": context.get("permission_profile"),
                 "topology": context.get("topology"), "auth": context.get("authentication")}
        recorded = task_features(context)
        if task.conflicts or recorded.conflicts or any(
            use.value != original.value for use, original in zip(
                (task.category, task.size, task.difficulty), (recorded.category, recorded.size, recorded.difficulty))
        ):
            return result("incompatible_task_metadata")
        tags = {"type": recorded.category.value, "size": recorded.size.value, "difficulty": recorded.difficulty.value}
        if None in tags.values():
            return result("incomplete_task_stratum")
        key = digest([scope, tags, self.evaluator])
        comparison = self.comparisons.get(key)
        if comparison is None:
            return result("incompatible_comparison_scope")
        if not comparison["ready_for_offline_projection"]:
            return result("insufficient_comparable_evidence", reasons=tuple(comparison["reasons"]), comparison=comparison)
        if at > self.expiration.get(key, 0):
            return result("stale_training", comparison=comparison)
        version = context.get("cli_versions", {}).get("codex")
        profiles = {AgentProfile("codex", row["model"], row["effort"])
                    for row in comparison["profiles"]
                    if row["backend"] == "codex" and row["role"] == "worker" and row["cli_version"] == version}
        if len(profiles) != 2 or profiles != {row.profile for row in baseline.ordered}:
            return result("incompatible_candidate_scope", comparison=comparison)
        basis = f"{KIND}:{self.reference}:{key}"
        return result("ready", tuple(
            (AgentProfile("codex", profile["model"], profile["effort"]), RankingEvidence(
                latency_ms=(MetricEvidence(metrics["worker_latency_ms"]["p50"]["estimate"], basis, basis),),
                reliability=(MetricEvidence(metrics["success"]["estimate"], basis, basis),),
            )) for profile, metrics in zip(comparison["profiles"], comparison["metrics"])
        ), comparison=comparison)
