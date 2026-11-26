"""Bounded, credential-free retrieval of first-party registry sources."""

from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from .registry import _constant, _object

OPENAI = "https://developers.openai.com/api/docs"
ANTHROPIC = "https://platform.claude.com/docs/en"
OPENAI_MODELS = OPENAI + "/models/all.md"
OPENAI_PRICES = OPENAI + "/pricing.md"
OPENAI_LIFECYCLE = OPENAI + "/deprecations.md"
CODEX = "https://raw.githubusercontent.com/openai/codex/main/codex-rs/models-manager/models.json"
CLAUDE_MODELS = ANTHROPIC + "/models/overview.md"
CLAUDE_PRICES = ANTHROPIC + "/about-claude/pricing.md"
CLAUDE_LIFECYCLE = ANTHROPIC + "/about-claude/model-deprecations.md"
CLAUDE_EFFORT = ANTHROPIC + "/build-with-claude/effort.md"
CLAUDE_CODE = "https://code.claude.com/docs/en/model-config.md"

STATIC = frozenset((OPENAI_MODELS, OPENAI_PRICES, OPENAI_LIFECYCLE, CODEX, CLAUDE_MODELS,
                    CLAUDE_PRICES, CLAUDE_LIFECYCLE, CLAUDE_EFFORT, CLAUDE_CODE))
SLUG = r"[a-z0-9][a-z0-9.-]{0,99}"
OPENAI_DETAIL = re.compile(re.escape(OPENAI) + rf"/models/({SLUG})\.md")
CLAUDE_DETAIL = re.compile(re.escape(ANTHROPIC) + rf"/models/({SLUG})/overview\.md")

MAX_BYTES = 2_000_000
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 8
ATTEMPTS = 3


class SourceError(ValueError):
    pass


class ParseError(ValueError):
    pass


def timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Document:
    url: str
    body: bytes
    retrieved_at: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.body).hexdigest()

    def markdown(self) -> str:
        try:
            return self.body.decode("utf-8")
        except UnicodeError:
            raise ParseError("invalid UTF-8") from None

    def json(self):
        try:
            return json.loads(self.markdown(), object_pairs_hook=_object, parse_constant=_constant)
        except (ValueError, RecursionError):
            raise ParseError("malformed or ambiguous JSON") from None


def _approved(url: str) -> bool:
    if url in STATIC:
        return True
    match = OPENAI_DETAIL.fullmatch(url) or CLAUDE_DETAIL.fullmatch(url)
    return match is not None and ".." not in match[1]


def _request(url: str) -> Document:
    target = urlsplit(url)
    conn = http.client.HTTPSConnection(target.hostname, timeout=CONNECT_TIMEOUT)
    try:
        try:
            conn.connect()
        except TimeoutError:
            raise _Retry("connection timeout") from None
        conn.sock.settimeout(READ_TIMEOUT)
        conn.request("GET", target.path, headers={
            "Accept": "application/json, text/markdown" if url == CODEX else "text/markdown",
            "Accept-Encoding": "identity",
            "User-Agent": "Orch registry refresher/1",
        })
        response = conn.getresponse()
        if 300 <= response.status < 400:
            raise SourceError("redirect refused")
        if response.status == 429 or response.status in (500, 502, 503, 504):
            retry = response.getheader("Retry-After", "")
            # A long Retry-After is respected by ending this one-shot attempt.
            delay = int(retry) if re.fullmatch(r"[0-9]{1,6}", retry) else None
            if (delay is not None and delay > 2) or (retry and delay is None):
                raise SourceError(f"HTTP {response.status}; retry deferred")
            raise _Retry(f"HTTP {response.status}", delay)
        if response.status != 200:
            raise SourceError(f"HTTP {response.status}")
        media = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        expected = ("application/json", "text/plain") if url == CODEX else ("text/markdown", "text/plain")
        if media not in expected or response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise SourceError("unexpected response representation")
        if response.length is not None and response.length > MAX_BYTES:
            raise SourceError("response exceeds size limit")
        # read1 returns after one underlying read, so a slow stream has a total
        # body deadline in addition to the socket's idle timeout.
        deadline = time.monotonic() + READ_TIMEOUT
        body = bytearray()
        while True:
            chunk = response.read1(min(65536, MAX_BYTES + 1 - len(body)))
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise SourceError("response exceeds size limit")
            if time.monotonic() > deadline:
                raise _Retry("read timeout")
            if not chunk:
                break
        if response.length or not body:
            raise _Retry("truncated or empty response")
        return Document(url, bytes(body), timestamp())
    except TimeoutError:
        raise _Retry("read timeout") from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        if isinstance(exc, (SourceError, _Retry)):
            raise
        # Never propagate remote headers, response bodies, or transport secrets.
        raise _Retry("network or malformed HTTP response") from None
    finally:
        conn.close()


class _Retry(ValueError):
    def __init__(self, message: str, delay: int | None = None):
        super().__init__(message)
        self.delay = delay


def fetch(url: str) -> Document:
    if not _approved(url):
        raise SourceError("source URL is outside the official allowlist")
    for attempt in range(ATTEMPTS):
        try:
            return _request(url)
        except _Retry as exc:
            if attempt == ATTEMPTS - 1:
                raise SourceError(str(exc)) from None
            time.sleep(exc.delay if exc.delay is not None else 0.25 * (2 ** attempt))
    raise AssertionError("retry attempts exhausted")
