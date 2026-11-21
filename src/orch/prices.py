"""Estimate cost from tokens with a price table, for CLIs that don't report cost."""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

SHIPPED = Path(__file__).parent / "prices.toml"


def user_prices_path() -> Path:
    if env := os.environ.get("ORCH_PRICES"):
        return Path(env).expanduser()
    return Path.home() / ".orch" / "prices.toml"


@lru_cache(maxsize=None)
def load_prices(user_path: Path | None = None) -> dict[str, dict[str, float]]:
    table = tomllib.loads(SHIPPED.read_text())
    path = user_path or user_prices_path()
    if path.is_file():
        table.update(tomllib.loads(path.read_text()))
    return table


def fallback_attempt_cost(effort: str | None,
                          prices: dict[str, dict[str, float]] | None = None) -> float:
    """USD one attempt is assumed to cost under --max-cost when nothing better is known."""
    table = (prices if prices is not None else load_prices()).get("budget_fallback", {})
    return float(table.get(effort or "default", table.get("default", 1.0)))


def estimate_cost(backend: str, model: str | None, input_tokens: int, output_tokens: int,
                  cache_read: int, cache_write: int,
                  prices: dict[str, dict[str, float]] | None = None) -> float | None:
    """USD for one call, or None when the model is not in the table.

    Codex reports cache reads and writes as part of input_tokens, so they are subtracted
    there (https://developers.openai.com/api/docs/guides/prompt-caching)."""
    price = (prices if prices is not None else load_prices()).get(model or "")
    if not price:
        return None
    fresh_input = input_tokens - cache_read - cache_write if backend == "codex" else input_tokens
    return (max(fresh_input, 0) * price.get("input", 0)
            + output_tokens * price.get("output", 0)
            + cache_read * price.get("cache_read", 0)
            + cache_write * price.get("cache_write", 0)) / 1e6


def execution_rate_basis(model: str | None,
                         prices: dict[str, dict[str, float]]) -> dict | None:
    """Capture the observed model's entry from the effective execution-time table."""
    rate = prices.get(model or "")
    if not rate:
        return None
    from .execution_facts import money

    fields = {key: str(amount) if (amount := money(rate.get(key))) is not None else None
              for key in ("input", "output", "cache_read", "cache_write")}
    return {"source": "orch_prices_effective_table", "model": model,
            "currency": "USD", "unit_tokens": 1000000, "effective_from": None, **fields}
