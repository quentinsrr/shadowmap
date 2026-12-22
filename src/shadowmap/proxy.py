"""HTTP CONNECT proxy that only lets the agent reach an allowlist of hosts.

It listens on a Unix socket mounted into the sandbox, so the sandbox needs no network of its own.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterable
from pathlib import Path

TIMEOUT = 30


class AllowlistProxy:
    def __init__(self, socket_path: Path, hosts: Iterable[str]) -> None:
        self.socket_path = socket_path
        self.hosts = {h.lower() for h in hosts}
        self.denied: set[str] = set()
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(socket_path))
        socket_path.chmod(0o600)
        self._server.listen(64)

    def start(self) -> None:
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._server.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        client.settimeout(TIMEOUT)
        try:
            head = b""
            while b"\r\n\r\n" not in head and len(head) < 8192:
                chunk = client.recv(1024)
                if not chunk:
                    return
                head += chunk
            method, target, *_ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            host, _, port = target.rpartition(":")
            # Only TLS tunnels to allowed names: plain HTTP and raw IP addresses are refused.
            if method != "CONNECT" or port != "443" or host.lower() not in self.hosts:
                self.denied.add(target if method == "CONNECT" else f"{method} request")
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            upstream = socket.create_connection((host, 443), timeout=TIMEOUT)
        except (OSError, ValueError, UnicodeError):
            client.close()
            return
        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        client.settimeout(None)
        upstream.settimeout(None)
        for a, b in ((client, upstream), (upstream, client)):
            threading.Thread(target=_pipe, args=(a, b), daemon=True).start()


def _pipe(source: socket.socket, target: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        for s in (source, target):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
