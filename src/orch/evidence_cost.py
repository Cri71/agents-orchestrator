"""Cost bases for execution evidence. Legacy budget accounting lives in prices.py."""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, localcontext

from .execution_facts import count, identifier, money

BASES = ("actual_billed", "cli_reported", "token_estimate", "api_list_estimate")


def _estimate(usage: dict, rates: dict) -> dict:
    counts = {key: count(usage.get(f"{key}_tokens"))
              for key in ("input", "output", "cache_read", "cache_write")}
    if usage.get("cache_in_input") and counts["input"] is not None:
        cached = (counts["cache_read"], counts["cache_write"])
        counts["input"] = (None if None in cached else
                           count(counts["input"] - sum(cached)))
    if (usage.get("cache_write_5m_tokens") or 0) > 0 and (usage.get("cache_write_1h_tokens") or 0) > 0:
        # A single write rate cannot establish a mixed-TTL charge.
        counts["cache_write"] = None
    components = {}
    reported, calculated = usage.get("total_tokens"), usage.get("calculated_total_tokens")
    unpriced = (reported is not None and calculated is not None and reported > calculated
                or any(usage.get(key) for key in ("tool_tokens", "web_search_requests", "web_fetch_requests")))
    unit = count(rates.get("unit_tokens"))
    usable = unit and usage.get("status") not in ("missing", "ambiguous")
    with localcontext() as ctx:
        ctx.prec = 50
        for key, tokens in counts.items():
            rate = money(rates.get(key))
            components[key] = (None if not usable or tokens is None
                               or (rate is None and tokens != 0)
                               else str(tokens * (rate or Decimal(0)) / unit))
        known = [Decimal(v) for v in components.values() if v is not None]
        subtotal = str(sum(known)) if known else None
    return {
        "amount": subtotal, "currency": rates["currency"], "rates": rates,
        "components": components,
        "complete": (len(known) == len(components) and usage.get("status") == "complete"
                     and not unpriced),
        "scope": "text_tokens",
        "cache_basis": "input_includes_cache" if usage.get("cache_in_input") else "cache_separate",
    }


def _api_rates(snapshot: dict, backend: str, model: str, version: str | None,
               started_at: float) -> dict | None:
    provider = {"claude": "anthropic", "codex": "openai"}.get(backend)
    if provider is None or model is None:
        return None
    schedules = []
    for entry in snapshot.get("models", ()):
        if (entry["provider"], entry["model_id"], entry["version"]) != (provider, model, version):
            continue
        for price in entry["pricing"] or ():
            if price["kind"] != "api_list" or not price["currency"] or not price["unit_tokens"]:
                continue
            start = price["effective_from"]
            effective = datetime.fromisoformat(start.upper().replace("Z", "+00:00")).timestamp() if start else None
            if effective is None or effective <= started_at:
                schedules.append((effective, price))
    if not schedules:
        return None
    # Multiple platforms/tiers require verified scope. Do not guess a rate.
    if len({(p["platform"], p["currency"], p["scope"]) for _, p in schedules}) != 1:
        return None
    latest = max((t for t, _ in schedules if t is not None), default=None)
    selected = [price for effective, price in schedules if effective == latest]
    if len(selected) != 1:
        return None
    price = selected[0]
    scope = price["scope"]
    return {
        **{key: value for key, value in price.items() if key not in ("scope", "platform")},
        "platform": identifier(price["platform"]),
        "scope_hash": hashlib.sha256(scope.encode()).hexdigest() if scope is not None else None,
        "source": "pinned_registry", "model": model, "version": version,
    }


def cost_evidence(row, facts: dict, identity: dict, usage: dict, snapshot: dict) -> dict:
    costs = dict.fromkeys(BASES)
    reported = facts.get("cli_reported_cost", {})
    amount = money(reported.get("amount"))
    if not facts and row["cost_source"] == "reported":
        amount = money(row["cost_usd"])
    if amount is not None:
        costs["cli_reported"] = {
            "amount": str(amount), "currency": "USD",
            "complete": reported.get("complete", row["status"] not in ("timeout", "stalled", "cancelled")
                                     and (row["exit_code"] is None or row["exit_code"] >= 0)),
            "source": reported.get("source") or "legacy_attempt_cost_source",
        }
    # The legacy estimator may have used a request alias or an inferred zero.
    # It remains visible separately and is ineligible for a supported subtotal.
    legacy = money(row["cost_usd"]) if row["cost_source"] == "estimated" else None
    costs["legacy_token_estimate"] = str(legacy) if legacy is not None else None
    rates = facts.get("token_rate_basis")
    if rates and rates["model"] == identity["observed_model"] and not identity["version_conflict"]:
        costs["token_estimate"] = _estimate(usage, rates)
    api = _api_rates(snapshot, row["backend"], identity["observed_model"],
                     identity["observed_version"], row["started_at"])
    if api and not identity["version_conflict"]:
        costs["api_list_estimate"] = _estimate(usage, api)
    return costs


class CostSummary:
    def __init__(self) -> None:
        self.samples = 0
        self.coverage: Counter = Counter()
        self.bases: Counter = Counter()
        self.distribution: dict = defaultdict(list)

    def add(self, costs: dict) -> None:
        self.samples += 1
        selected = None
        for base in BASES:
            entry = costs[base]
            if entry is None or (amount := money(entry["amount"])) is None:
                continue
            currency, complete = entry["currency"], entry["complete"]
            self.distribution[base, currency].append(amount)
            if selected is None or (complete and not selected[3]):
                selected = (base, currency, amount, complete)
        if selected:
            base, currency, amount, complete = selected
            self.bases[f"{base}:{currency}"] += 1
            self.coverage["complete" if complete else "partial"] += 1
            self.distribution["selected_" + base, currency].append(amount)

    def merge(self, other: CostSummary) -> None:
        self.samples += other.samples
        self.coverage.update(other.coverage)
        self.bases.update(other.bases)
        for key, amounts in other.distribution.items():
            self.distribution[key].extend(amounts)

    @property
    def complete(self) -> bool:
        return bool(self.samples) and self.samples == self.coverage["complete"]

    def selected_subtotals(self) -> dict:
        subtotals: dict = defaultdict(Decimal)
        with localcontext() as ctx:
            ctx.prec = 50
            for (basis, currency), amounts in self.distribution.items():
                if basis.startswith("selected_"):
                    category = "estimated_cost_subtotal" if "estimate" in basis else "known_cost_subtotal"
                    subtotals[category, currency] += sum(amounts)
        return dict(subtotals)

    def report(self, distribution) -> dict:
        complete = self.coverage["complete"]
        partial = self.coverage["partial"]
        selected = self.selected_subtotals()
        bases = {}
        with localcontext() as ctx:
            ctx.prec = 50
            for (basis, currency), amounts in sorted(self.distribution.items()):
                if not basis.startswith("selected_"):
                    bases.setdefault(basis, {})[currency] = {
                        "subtotal": str(sum(amounts)), **distribution(amounts, decimal=True)}
        return {
            "known_cost_subtotal": {cur: str(v) for (base, cur), v in selected.items()
                                    if base == "known_cost_subtotal"},
            "estimated_cost_subtotal": {cur: str(v) for (base, cur), v in selected.items()
                                        if base == "estimated_cost_subtotal"},
            "observations": self.samples, "complete_cost_count": complete,
            "partial_cost_count": partial, "missing_cost_count": self.samples - complete - partial,
            "cost_coverage": (complete + partial) / self.samples if self.samples else None,
            "complete": self.complete,
            "selected_basis_distribution": dict(self.bases), "by_basis": bases,
            "verified_billing_count": sum(n for k, n in self.bases.items() if k.startswith("actual_billed:")),
        }
