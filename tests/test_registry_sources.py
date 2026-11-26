"""Network policy tests using a scripted HTTPS transport."""

import http.client
import io
from typing import ClassVar

import pytest

from orch import registry_sources as source


class Response:
    def __init__(self, status=200, body=b"# Markdown\n", *, headers=None, length=None):
        self.status = status
        self.length = length
        self.headers = {"Content-Type": "text/markdown", **(headers or {})}
        self.body = io.BytesIO(body)

    def getheader(self, key, default=None):
        return self.headers.get(key, default)

    def read1(self, size):
        return self.body.read(size)


@pytest.fixture
def transport(monkeypatch):
    class Connection:
        outcomes: ClassVar[list] = []
        calls: ClassVar[list] = []
        sleeps: ClassVar[list] = []

        def __init__(self, host, *, timeout):
            self.calls.append(("connection", host, timeout))
            self.outcome = self.outcomes.pop(0)
            self.sock = self

        def connect(self):
            if self.outcome == "connect timeout":
                raise TimeoutError

        def settimeout(self, timeout):
            self.calls.append(("read timeout", timeout))

        def request(self, method, path, headers):
            self.calls.append((method, path, headers))

        def getresponse(self):
            if self.outcome == "read timeout":
                raise TimeoutError
            if self.outcome == "malformed":
                raise http.client.BadStatusLine("SECRET_FROM_RESPONSE")
            return self.outcome

        def close(self):
            self.calls.append(("close",))

    monkeypatch.setattr(source.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(source.time, "sleep", Connection.sleeps.append)
    return Connection


def test_anonymous_http_and_short_rate_limit_retry(transport, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "OPENAI_TEST_DO_NOT_SEND")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ANTHROPIC_TEST_DO_NOT_SEND")
    monkeypatch.setenv("HTTPS_PROXY", "https://user:PROXY_TEST_DO_NOT_SEND@evil.invalid")
    transport.outcomes = [Response(429, headers={"Retry-After": "1"}), Response()]
    doc = source.fetch(source.OPENAI_MODELS)
    assert doc.markdown() == "# Markdown\n"
    assert transport.sleeps == [1]
    assert transport.calls.count(("connection", "developers.openai.com", source.CONNECT_TIMEOUT)) == 2
    assert ("read timeout", source.READ_TIMEOUT) in transport.calls
    assert "DO_NOT_SEND" not in repr(transport.calls)
    assert all("Authorization" not in req[2] for req in transport.calls if req[0] == "GET")
    assert all(req[1] == "/api/docs/models/all.md" for req in transport.calls if req[0] == "GET")


@pytest.mark.parametrize(("responses", "reason", "attempts"), [
    (["connect timeout"] * 3, "connection timeout", 3),
    (["read timeout"] * 3, "read timeout", 3),
    (["malformed"] * 3, "malformed HTTP", 3),
    ([Response(429)] * 3, "HTTP 429", 3),
    ([Response(429, headers={"Retry-After": "99"})], "retry deferred", 1),
    ([Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})], "retry deferred", 1),
    ([Response(302, headers={"Location": "https://evil.invalid/token?secret=SECRET_FROM_RESPONSE"})],
     "redirect refused", 1),
    ([Response(301, headers={"Location": source.OPENAI_PRICES})], "redirect refused", 1),
    ([Response(length=65)], "exceeds size", 1),
    ([Response(body=b"x" * 65)], "exceeds size", 1),
    ([Response(headers={"Content-Encoding": "gzip"})], "unexpected response representation", 1),
])
def test_failures_are_bounded_and_redacted(transport, monkeypatch, responses, reason, attempts):
    monkeypatch.setattr(source, "MAX_BYTES", 64)
    transport.outcomes = list(responses)
    with pytest.raises(source.SourceError, match=reason) as exc:
        source.fetch(source.CLAUDE_MODELS)
    assert "SECRET_FROM_RESPONSE" not in str(exc.value)
    assert transport.calls.count(("close",)) == attempts
    assert transport.calls.count(("connection", "platform.claude.com", source.CONNECT_TIMEOUT)) == attempts
    assert not transport.outcomes


@pytest.mark.parametrize("url", [
    "http://developers.openai.com/api/docs/models/all.md",
    "https://developers.openai.com.evil.invalid/api/docs/models/all.md",
    "https://user:password@developers.openai.com/api/docs/models/all.md",
    "https://developers.openai.com:444/api/docs/models/all.md",
    "https://developers.openai.com/api/docs/models/..evil.md",
    "https://developers.openai.com/api/docs/models/%2e%2e.md",
    source.OPENAI_MODELS + "?different=host",
    "https://raw.githubusercontent.com/evil/codex/main/models.json",
])
def test_unapproved_url_never_reaches_network(transport, url):
    with pytest.raises(source.SourceError, match="outside the official allowlist") as exc:
        source.fetch(url)
    assert not transport.calls
    assert "password" not in str(exc.value)


@pytest.mark.parametrize("body", [
    b'{"models": [], "models": []}',
    b'{"models": [}',
    b'{"models": NaN}',
    b'{"models":[{"slug":"a","slug":"b"}]}',
    b'{"models":\xff}',
])
def test_malformed_json_and_duplicate_keys(body):
    with pytest.raises(source.ParseError):
        source.Document(source.CODEX, body, "2026-11-26T00:00:00Z").json()
