"""Agent profiles: which CLI, model and reasoning effort an agent slot uses.

A profile is written as a spec string, ``backend[:model[:effort]][*count]``:

    claude                      Claude Code with its default model and effort
    claude:opus:low             Claude Code, Opus, low effort
    codex:gpt-5-codex:high*3    three Codex agents on gpt-5-codex, high effort
    claude::max                 default model, max effort
"""

from __future__ import annotations

import re
from dataclasses import dataclass

BACKENDS = ("claude", "codex")

# Accepted by `claude --effort` and Codex's `model_reasoning_effort` respectively.
EFFORTS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("minimal", "low", "medium", "high", "xhigh"),
}


@dataclass(frozen=True)
class AgentProfile:
    backend: str
    model: str | None = None  # as passed to the CLI; None means the CLI's default
    effort: str | None = None  # None means the CLI's default

    def __post_init__(self) -> None:
        if self.backend not in BACKENDS:
            raise ValueError(f"unknown backend {self.backend!r}; use one of {BACKENDS}")
        if self.effort and self.effort not in EFFORTS[self.backend]:
            raise ValueError(f"{self.backend} effort must be one of {EFFORTS[self.backend]}")

    @property
    def spec(self) -> str:
        return ":".join([self.backend, self.model or "", self.effort or ""]).rstrip(":")

    def label(self, resolved_model: str | None = None) -> str:
        """Human name such as "Claude Opus 5.5 Low"; prefers the model the CLI reported."""
        parts = [self.backend.capitalize(), model_display_name(resolved_model or self.model)]
        if self.effort:
            parts.append(self.effort.capitalize())
        return " ".join(parts)


def parse_spec(spec: str) -> list[AgentProfile]:
    """Parse one spec (possibly with a ``*count`` suffix) into profiles."""
    spec = spec.strip()
    count = 1
    if m := re.fullmatch(r"(.+)\*(\d+)", spec):
        spec, count = m.group(1), int(m.group(2))
        if count < 1:
            raise ValueError("agent count must be at least 1")
    parts = spec.split(":")
    if len(parts) > 3:
        raise ValueError(f"bad agent spec {spec!r}; expected backend[:model[:effort]]")
    backend, model, effort = (parts + [None, None])[:3]
    profile = AgentProfile(backend.strip().lower(), (model or "").strip() or None,
                           (effort or "").strip().lower() or None)
    return [profile] * count


def model_display_name(model: str | None) -> str:
    """'claude-opus-5-5' -> 'Opus 5.5', 'claude-sonnet-4-5-20250929' -> 'Sonnet 4.5',
    'opus' -> 'Opus', 'gpt-5-codex' -> 'GPT-5 Codex', None -> 'default'."""
    if not model:
        return "default"
    name = re.sub(r"\[.*\]$", "", model)  # e.g. "[1m]" context suffix
    name = re.sub(r"-\d{8}$", "", name)  # date suffix
    if name.startswith("claude-"):
        m = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d+))?", name)
        if m:
            family, major, minor = m.groups()
            return f"{family.capitalize()} {major}" + (f".{minor}" if minor else "")
        name = name[len("claude-"):]
    if m := re.fullmatch(r"gpt-([\d.]+)(?:-(.+))?", name):
        version, rest = m.groups()
        tail = " ".join(w.capitalize() for w in rest.split("-")) if rest else ""
        return f"GPT-{version}" + (f" {tail}" if tail else "")
    return " ".join(w.capitalize() if w.isalpha() else w for w in name.split("-"))
