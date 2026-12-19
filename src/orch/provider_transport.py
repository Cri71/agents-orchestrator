"""Bounded CONNECT transport. TLS stays between Codex and the approved peer."""

from __future__ import annotations

import ipaddress
import math
import os
import re
import select
import socket
import socketserver
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

HEADER_LIMIT = 8192
CONNECT_TIMEOUT = 5
IDLE_TIMEOUT = 30
MAX_LIFETIME = 600
MAX_CONNECTIONS = 8
PUBLIC_IPV6 = ipaddress.ip_network("2000::/3")
HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
HEADER_VALUE = re.compile(rb"[\t\x20-\x7e\x80-\xff]*")
HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")


@dataclass(frozen=True)
class Policy:
    """Reviewed exact authorities and public numeric destinations. No runtime DNS."""

    destinations: tuple[tuple[str, str], ...]
    expires_at: float | None = None

    def __post_init__(self):
        if self.expires_at is not None and (not math.isfinite(self.expires_at) or self.expires_at <= 0):
            raise ValueError("provider_expiry_invalid")
        if not self.destinations or len({host for host, _ in self.destinations}) != len(self.destinations):
            raise ValueError("provider_authorities_invalid")
        for host, address in self.destinations:
            ip = ipaddress.ip_address(address)
            public = (ip.is_global and not ip.is_multicast and not ip.is_reserved and "%" not in address
                      and (ip.version == 4 or ip in PUBLIC_IPV6 and not ip.sixtofour and not ip.teredo))
            if (not HOSTNAME.fullmatch(host) or "." not in host or not host.rsplit(".", 1)[1][0].isalpha()
                    or len(host) > 253
                    or not all(0 < len(label) <= 63 and not label.startswith("-") and not label.endswith("-")
                               for label in host.split("."))
                    or not public):
                raise ValueError("provider_destination_invalid")

    def current(self):
        return self.expires_at is None or time.time() < self.expires_at

    def address(self, authority):
        if not self.current():
            return None
        for host, address in self.destinations:
            if authority == f"{host}:443".encode("ascii"):
                return address
        return None


def _dial(address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family)
    try:
        sock.settimeout(CONNECT_TIMEOUT)
        sock.connect((address, 443))
        return sock
    except OSError:
        sock.close()
        raise


def _tunnel(left, right, stopping):
    peers = {left: right, right: left}
    deadline = time.monotonic() + MAX_LIFETIME
    active = time.monotonic()
    for sock in peers:
        sock.settimeout(CONNECT_TIMEOUT)
    while peers and not stopping.is_set():
        remaining = min(deadline, active + IDLE_TIMEOUT) - time.monotonic()
        if remaining <= 0:
            break
        ready, _, _ = select.select(peers, (), (), min(.1, remaining))
        if ready:
            active = time.monotonic()
        for source in ready:
            target = peers[source]
            block = source.recv(65536)
            if block:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                target.settimeout(min(CONNECT_TIMEOUT, remaining))
                target.sendall(block)
            else:
                target.shutdown(socket.SHUT_WR)
                del peers[source]


class _Server(socketserver.ThreadingMixIn):
    daemon_threads = False

    def __init__(self, *args, **kwargs):
        self.stopping = threading.Event()
        self._limit = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._clients = set()
        self._lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def process_request(self, client, address):
        if not self._limit.acquire(blocking=False):
            self.shutdown_request(client)
            return
        with self._lock:
            self._clients.add(client)
        try:
            super().process_request(client, address)
        except BaseException:
            self._forget(client)
            raise

    def process_request_thread(self, client, address):
        try:
            super().process_request_thread(client, address)
        finally:
            self._forget(client)

    def _forget(self, client):
        with self._lock:
            self._clients.discard(client)
        self._limit.release()

    def stop_clients(self):
        with self._lock:
            for client in self._clients:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def handle_error(self, request, client_address):
        # Tunnel errors can contain traffic or socket paths.
        pass


def _connect_authority(header):
    line, *headers = header.split(b"\r\n")
    request = line.split(b" ")
    if len(request) != 3 or request[0] != b"CONNECT" or request[2] not in (b"HTTP/1.0", b"HTTP/1.1"):
        return None
    authority = request[1]
    seen = set()
    for field in headers:
        name, sep, value = field.partition(b":")
        if not sep or not HEADER_NAME.fullmatch(name) or not HEADER_VALUE.fullmatch(value):
            return None
        name = name.lower()
        value = value.strip(b" \t")
        if name in (b"host", b"content-length", b"transfer-encoding"):
            if name in seen or name == b"transfer-encoding":
                return None
            if name == b"host" and value not in (authority, authority.removesuffix(b":443")):
                return None
            if name == b"content-length" and value != b"0":
                return None
            seen.add(name)
    return authority


class _Connect(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        deadline = time.monotonic() + CONNECT_TIMEOUT
        header = bytearray()
        while b"\r\n\r\n" not in header and len(header) < HEADER_LIMIT:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            client.settimeout(remaining)
            block = client.recv(min(1024, HEADER_LIMIT - len(header)))
            if not block:
                return
            header.extend(block)
        raw, end, payload = bytes(header).partition(b"\r\n\r\n")
        address = self.server.policy.address(_connect_authority(raw)) if end else None
        if address is None:
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            return
        try:
            upstream = _dial(address)
        except OSError:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            return
        with upstream:
            if not self.server.policy.current():
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                return
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if payload:
                upstream.sendall(payload)
            _tunnel(client, upstream, self.server.stopping)


@contextmanager
def unix_address(endpoint):
    """Address the same filesystem socket without the host path length limit."""
    path = Path(endpoint)
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield f"/proc/self/fd/{fd}/{path.name}"
    finally:
        os.close(fd)


class _Broker(_Server, socketserver.UnixStreamServer):
    def server_bind(self):
        endpoint = self.server_address
        try:
            with unix_address(endpoint) as address:
                self.server_address = address
                super().server_bind()
        finally:
            self.server_address = endpoint


class _Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as upstream:
            upstream.settimeout(CONNECT_TIMEOUT)
            with unix_address(self.server.endpoint) as address:
                upstream.connect(address)
            _tunnel(self.request, upstream, self.server.stopping)


class _Loopback(_Server, socketserver.TCPServer):
    pass


@contextmanager
def _serving(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
    thread.start()
    try:
        yield
    finally:
        server.stopping.set()
        server.shutdown()
        server.stop_clients()
        thread.join()


@contextmanager
def broker(root: Path, policy: Policy):
    endpoint = root / "p.sock"
    if not policy.current():
        raise OSError("provider_policy_expired")
    with _Broker(str(endpoint), _Connect, bind_and_activate=False) as server:
        server.server_bind()
        try:
            endpoint.chmod(0o600)
            server.policy = policy
            server.server_activate()
            with _serving(server):
                yield endpoint
        finally:
            endpoint.unlink(missing_ok=True)


def _launch(endpoint, argv):
    # Runs inside the parent's PID and network namespace. The socket pathname
    # is under its private runtime, which native candidate tools cannot mount.
    with _Loopback(("127.0.0.1", 0), _Relay) as server:
        server.endpoint = endpoint
        proxy = f"http://127.0.0.1:{server.server_address[1]}"
        env = dict(os.environ, HTTPS_PROXY=proxy, WSS_PROXY=proxy, HTTP_PROXY=proxy, WS_PROXY=proxy)
        with _serving(server):
            return subprocess.call(argv, env=env, close_fds=True)


if __name__ == "__main__":
    raise SystemExit(_launch(sys.argv[1], sys.argv[2:]))
