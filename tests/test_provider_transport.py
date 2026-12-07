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
    client.connect(str(endpoint))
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
                peer.sendall(f"GET {path} HTTP/1.1\r\nHost: fixture.invalid\r\n".encode() +
                             b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
                with peer.makefile("rb") as stream:
                    status = stream.readline(128)
                    while stream.readline(256) not in (b"\r\n", b""):
                        pass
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
            client.connect(str(endpoint))
            client.sendall(b"CONNECT")
        client.settimeout(1)
        try:
            assert client.recv(1) == b""
        except ConnectionResetError:
            pass
    assert not endpoint.exists()
    assert time.monotonic() - started < 3
