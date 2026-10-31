"""Load the role prompts kept in src/orch/prompts/ (Part 5 of the roadmap).

A prompt file is Markdown with `$placeholders` (string.Template). It starts with an HTML
comment that says why each rule exists; that comment is never sent. Optional parts of a
prompt are sections introduced by a line `<!-- @name -->`; text before the first section
is the main template. Files whose name starts with `_` are shared snippets."""

from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from pathlib import Path
from string import Template

PROMPTS_DIR = Path(__file__).parent / "prompts"
_WHY = re.compile(r"\A\s*<!--.*?-->\s*", re.S)
_SECTION = re.compile(r"^<!-- @(\w+) -->[ \t]*\n?", re.M)


def body(name: str) -> str:
    """The text of a prompt file without its leading why-comment."""
    return _WHY.sub("", (PROMPTS_DIR / f"{name}.md").read_text(), count=1)


@lru_cache(maxsize=None)
def sections(name: str) -> dict[str, Template]:
    parts = _SECTION.split(body(name))
    out = {"main": Template(parts[0].strip("\n") + "\n")}
    for key, text in zip(parts[1::2], parts[2::2]):
        out[key] = Template(text.strip("\n"))
    return out


def render(name: str, section: str = "main", **values: str) -> str:
    return sections(name)[section].substitute(**values)


def prompts_hash() -> str:
    h = hashlib.sha256()
    for p in sorted(PROMPTS_DIR.glob("*.md")):
        h.update(p.name.encode() + b"\0" + p.read_bytes())
    return h.hexdigest()[:16]
