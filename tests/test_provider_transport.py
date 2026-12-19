import base64
import hashlib
import socket
import socketserver
import ssl
import subprocess
import time
from contextlib import contextmanager

import pytest

from orch import provider_transport as transport


@contextmanager
def upstream(tmp_path, monkeypatch):
    cert, key = (tmp_path / name for name in ("cert.pem", "key.pem"))
    subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=fixture.invalid",
                    "-addext", "subjectAltName=DNS:fixture.invalid"],
                   check=True, timeout=10, capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    class Peer(socketserver.StreamRequestHandler):
        def handle(self):
            cmd = self.rfile.readline(128)
            headers = {}
            while (line := self.rfile.readline(256)) not in (b"\r\n", b""):
                name, value = line.split(b":", 1)
                headers[name.lower()] = value.strip()
            if cmd == b"GET /health HTTP/1.1\r\n":
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
            elif cmd == b"GET /stream HTTP/1.1\r\n":
                assert headers[b"upgrade"] == b"websocket"
                assert headers[b"connection"] == b"Upgrade"
                assert headers[b"sec-websocket-version"] == b"13"
                accept = base64.b64encode(hashlib.sha1(
                    headers[b"sec-websocket-key"] + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11", usedforsecurity=False,
                ).digest())
                self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                                 b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
                                 b"\x81\x02OK")
    with transport._Loopback(("127.0.0.1", 0), Peer) as server:
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        calls = []

        def dial(address):
            calls.append(address)
            return socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=3)

        monkeypatch.setattr(transport, "_dial", dial)
        with transport._serving(server):
            yield ssl.create_default_context(cafile=str(cert)), calls


def _connect(endpoint, command=b"CONNECT fixture.invalid:443 HTTP/1.1", *, expected=b"200"):
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(3)
    with transport.unix_address(endpoint) as address:
        client.connect(address)
    client.sendall(command + b"\r\n\r\n")
    try:
        response = client.makefile("rb")
        with response:
            assert response.readline(256).split()[1] == expected
            while response.readline(256) not in (b"\r\n", b""):
                pass
        return client
    except BaseException:
        client.close()
        raise


def test_exact_authority_and_public_addresses():
    for address in ("127.0.0.1", "::1", "10.0.0.1", "169.254.1.1", "fc00::1", "224.0.0.1",
                    "::ffff:1.1.1.1", "fe80::1%eth0", "64:ff9b::a00:1", "2002:0a00:0001::"):
        with pytest.raises(ValueError, match="provider_destination_invalid"):
            transport.Policy((("fixture.invalid", address),))
    for authority in ("127.0.0.1", "::1", "fixture.invalid."):
        with pytest.raises(ValueError, match="provider_destination_invalid"):
            transport.Policy(((authority, "1.1.1.1"),))
    policy = transport.Policy((("fixture.invalid", "2606:4700:4700::1111"),))
    assert policy.address(b"fixture.invalid:443") == "2606:4700:4700::1111"
    assert policy.address(b"fixture.invalid:80") is None


def test_broker_passes_https_and_websocket_preserving_tls(tmp_path, monkeypatch):
    policy = transport.Policy((("fixture.invalid", "1.1.1.1"),))
    with upstream(tmp_path, monkeypatch) as (tls, calls), transport.broker(tmp_path, policy) as endpoint:
        for denied in (b"CONNECT 127.0.0.1:443 HTTP/1.1", b"CONNECT fixture.invalid:80 HTTP/1.1",
                       b"GET https://fixture.invalid HTTP/1.1", b"CONNECT other.invalid:443 HTTP/1.1"):
            _connect(endpoint, denied, expected=b"403").close()
        assert calls == []
        for path in ("/health", "/stream"):
            with _connect(endpoint) as raw, tls.wrap_socket(raw, server_hostname="fixture.invalid") as peer:
                request = f"GET {path} HTTP/1.1\r\nHost: fixture.invalid\r\n".encode()
                if path == "/stream":
                    request += (b"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                                b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n")
                peer.sendall(request + b"\r\n")
                with peer.makefile("rb") as stream:
                    status = stream.readline(128)
                    headers = []
                    while (line := stream.readline(256)) not in (b"\r\n", b""):
                        headers.append(line)
                    if path == "/stream":
                        assert b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n" in headers
                    assert stream.read(2 if path == "/health" else 4) == (
                        b"OK" if path == "/health" else b"\x81\x02OK")
                    assert status.startswith(b"HTTP/1.1 " + (b"200" if path == "/health" else b"101"))
        with _connect(endpoint) as raw, pytest.raises(ssl.SSLCertVerificationError):
            tls.wrap_socket(raw, server_hostname="other.invalid")
        assert calls == ["1.1.1.1"] * 3
    assert not endpoint.exists()


def test_broker_shutdown_interrupts_incomplete_request(tmp_path):
    started = time.monotonic()
    with socket.socket(socket.AF_UNIX) as client:
        with transport.broker(tmp_path, transport.Policy((("fixture.invalid", "1.1.1.1"),))) as endpoint:
            with transport.unix_address(endpoint) as address:
                client.connect(address)
            client.sendall(b"CONNECT")
        client.settimeout(1)
        try:
            assert client.recv(1) == b""
        except ConnectionResetError:
            pass
    assert not endpoint.exists()
    assert time.monotonic() - started < 3


def test_broker_rejects_malformed_and_conflicting_connect_headers(tmp_path, monkeypatch):
    calls = []

    def dial(address):
        calls.append(address)
        raise OSError

    monkeypatch.setattr(transport, "_dial", dial)
    start = b"CONNECT fixture.invalid:443 HTTP/1.1"
    invalid = (
        b"Host: other.invalid:443",
        b"Host: fixture.invalid:443\r\nHost: fixture.invalid:443",
        b"Host : fixture.invalid:443",
        b" User-Agent: fixture",
        b"X-Invalid: abc\x00def",
        b"Transfer-Encoding: chunked",
        b"Content-Length: 5",
        b"header without a colon",
        b"X-Long: " + b"x" * transport.HEADER_LIMIT,
    )
    with transport.broker(tmp_path, transport.Policy((("fixture.invalid", "1.1.1.1"),))) as endpoint:
        for headers in invalid:
            _connect(endpoint, start + b"\r\n" + headers, expected=b"403").close()
    assert calls == []


def test_partial_broker_startup_unlinks_its_endpoint(tmp_path, monkeypatch):
    from pathlib import Path

    chmod = Path.chmod

    def deny(path, mode):
        if path == tmp_path / "p.sock":
            raise PermissionError("fixture startup failure")
        chmod(path, mode)

    monkeypatch.setattr(Path, "chmod", deny)
    with pytest.raises(PermissionError, match="fixture startup failure"), transport.broker(
        tmp_path, transport.Policy((("fixture.invalid", "1.1.1.1"),)),
    ):
        pytest.fail("a partially started broker was yielded")
    assert not (tmp_path / "p.sock").exists()


def test_expired_policy_rejects_new_connect_without_dialling(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(transport.time, "time", lambda: clock[0])

    def unexpected_dial(address):
        pytest.fail(f"expired policy dialled {address}")

    monkeypatch.setattr(transport, "_dial", unexpected_dial)
    policy = transport.Policy((("fixture.invalid", "1.1.1.1"),), expires_at=101)
    with transport.broker(tmp_path, policy) as endpoint:
        clock[0] = 101
        _connect(endpoint, expected=b"403").close()
    with pytest.raises(OSError, match="provider_policy_expired"), transport.broker(tmp_path, policy):
        pytest.fail("expired broker was yielded")


def test_broker_rejects_excess_connections_without_dialling(tmp_path, monkeypatch):
    monkeypatch.setattr(transport, "MAX_CONNECTIONS", 1)
    calls = []
    pending, peer = socket.socketpair()

    def dial(address):
        calls.append(address)
        return pending

    monkeypatch.setattr(transport, "_dial", dial)
    policy = transport.Policy((("fixture.invalid", "1.1.1.1"),))
    with pending, peer, transport.broker(tmp_path, policy) as endpoint, _connect(endpoint) as active:
        with socket.socket(socket.AF_UNIX) as excess:
            excess.settimeout(2)
            with transport.unix_address(endpoint) as address:
                excess.connect(address)
            try:
                assert excess.recv(1) == b""
            except ConnectionResetError:
                pass
        active.sendall(b"a")
        peer.settimeout(2)
        assert peer.recv(1) == b"a"
        peer.sendall(b"b")
        assert active.recv(1) == b"b"
    assert calls == ["1.1.1.1"] and not endpoint.exists()


def test_broker_rejects_new_tunnel_when_policy_expires_during_dial(tmp_path, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(transport.time, "time", lambda: now)
    policy = transport.Policy((("fixture.invalid", "1.1.1.1"),), expires_at=now + 1)
    calls = []

    def dial(address):
        nonlocal now
        calls.append(address)
        now += 1
        left, right = socket.socketpair()
        right.close()
        return left

    monkeypatch.setattr(transport, "_dial", dial)
    with transport.broker(tmp_path, policy) as endpoint:
        _connect(endpoint, expected=b"403").close()
        _connect(endpoint, expected=b"403").close()
    assert calls == ["1.1.1.1"]


def test_provider_broker_with_long_disk_backed_path(tmp_path):
    root = tmp_path / ("long-cache-parent-" * 8)
    root.mkdir(mode=0o700)
    policy = transport.Policy((("fixture.invalid", "1.1.1.1"),))
    with transport.broker(root, policy) as endpoint:
        assert len(str(endpoint)) > 108
        _connect(endpoint, b"CONNECT denied.invalid:443 HTTP/1.1", expected=b"403").close()
    assert not endpoint.exists()
