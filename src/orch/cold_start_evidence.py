"""Phase 7B artifact adapter for offline cold-start comparison."""

from .calibration import digest
from .cold_start import HistoricalProjection, task_features
from .profiles import AgentProfile
from .ranking import MetricEvidence, RankingEvidence
from .requested_calibration import KIND, report
from .requested_evidence import COMMIT, fields, is_hash, number, require


class ReviewedArtifact:
    def __init__(self, artifact, cutoff, until, bindings, reviewed_digest):
        fields(bindings, "implementation protocol environment evaluator", "invalid routing calibration bindings")
        require(is_hash(bindings["implementation"], COMMIT)
                and all(is_hash(bindings[key]) for key in ("protocol", "environment", "evaluator")),
                "invalid routing calibration binding identity")
        data = report(artifact, cutoff=cutoff, until=until)
        self.reference = digest(data)
        require(self.reference == reviewed_digest, "reviewed requested-profile report digest is required")
        self.until = until
        self.bindings = {key: bindings[key] for key in ("implementation", "protocol", "environment")}
        self.evaluator = bindings["evaluator"]
        self.comparisons = {row["comparison_sha256"]: row for row in data["comparisons"]}
        self.expiration = {}
        for row in artifact["rows"]:
            if (row["provenance"] == "controlled" and row["strategy"] in ("A", "B")
                    and row["finished_at"] is not None and row["available_at"] < cutoff
                    and row["finished_at"] >= cutoff - data["freshness_seconds"]):
                key = digest([row["scope"], row["task"], row["evaluator"]])
                expiration = row["finished_at"] + data["freshness_seconds"]
                self.expiration[key] = min(self.expiration.get(key, expiration), expiration)

    def lookup(self, record, task, baseline):
        context = record["context"]

        def result(status, evidence=(), reasons=()):
            return HistoricalProjection(status, evidence, self.reference, KIND, reasons)

        if context.get("identity_policy") != "request_verified" or context.get("authentication") not in (
            "subscription", "api-key"
        ) or baseline.registry_hash != record["registry_hash"]:
            return result("incompatible_identity_scope")
        at = context.get("evaluated_at")
        if not number(at) or self.until > at:
            return result("unavailable_at_decision_time")
        scope = {**self.bindings, "registry": baseline.registry_hash,
                 "workspace": context.get("workspace"), "permission": context.get("permission_profile"),
                 "topology": context.get("topology"), "auth": context.get("authentication")}
        recorded = task_features(context)
        if (task.category, task.size, task.difficulty) != (recorded.category, recorded.size, recorded.difficulty):
            return result("incompatible_task_metadata")
        tags = {"type": recorded.category.value, "size": recorded.size.value, "difficulty": recorded.difficulty.value}
        key = digest([scope, tags, self.evaluator])
        comparison = self.comparisons.get(key)
        if comparison is None:
            return result("incompatible_comparison_scope")
        if not comparison["ready_for_offline_projection"]:
            return result("insufficient_comparable_evidence", reasons=tuple(comparison["reasons"]))
        if at > self.expiration.get(key, 0):
            return result("stale_training")
        version = context.get("cli_versions", {}).get("codex")
        profiles = {AgentProfile("codex", row["model"], row["effort"])
                    for row in comparison["profiles"]
                    if row["backend"] == "codex" and row["role"] == "worker" and row["cli_version"] == version}
        if len(profiles) != 2 or profiles != {row.profile for row in baseline.ordered}:
            return result("incompatible_candidate_scope")
        basis = f"{KIND}:{self.reference}:{key}"
        return result("ready", tuple(
            (AgentProfile("codex", profile["model"], profile["effort"]), RankingEvidence(
                latency_ms=(MetricEvidence(metrics["worker_latency_ms"]["p50"]["estimate"], basis, basis),),
                reliability=(MetricEvidence(metrics["success"]["estimate"], basis, basis),),
            )) for profile, metrics in zip(comparison["profiles"], comparison["metrics"])
        ))
