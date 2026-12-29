"""Internet for sandboxed agents without access to this machine's services (databases, dev servers) or the local network.

The sandbox has its own empty network. Inside it, this file listens on localhost and passes connections through a socket
file to a small HTTP proxy outside, which only connects to public addresses. Standard library only: it also runs alone.
"""

from __future__ import annotations

from contextlib import contextmanager
import ipaddress
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import threading
from typing import Iterator
from urllib.parse import urlsplit

PORT = 47128
INSIDE_SOCKET = "/run/amx-net.sock"
INSIDE_SCRIPT = "/run/amx-net.py"


def _pump(a: socket.socket, b: socket.socket) -> None:
    """Copy both ways until both sides have finished."""
    open_ends = {a: b, b: a}
    while open_ends:
        ready, _, _ = select.select(list(open_ends), [], [], 900)
        if not ready:
            return
        for source in ready:
            data = source.recv(65536)
            if data:
                open_ends[source].sendall(data)
                continue
            target = open_ends.pop(source)
            try:
                target.shutdown(socket.SHUT_WR)
            except OSError:
                return


def public_address(host: str, port: int) -> tuple[str, int]:
    """Resolve once and return a public address; connecting to that address leaves no room for a DNS trick."""
    for *_, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(address[0].split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_global and not ip.is_multicast:
            return str(ip), port
    raise PermissionError(f"{host} is not a public address")


def _serve_proxy(client: socket.socket) -> None:
    with client:
        head = b""
        while b"\r\n\r\n" not in head:
            data = client.recv(65536)
            if not data or len(head) > 65536:
                return
            head += data
        try:
            method, target, version = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            tunnel = method == "CONNECT"
            url = urlsplit(f"//{target}" if tunnel else target)
            address = public_address(url.hostname or "", url.port or (443 if tunnel else 80))
            upstream = socket.create_connection(address, timeout=20)
        except (OSError, ValueError) as exc:
            reason = str(exc).replace("\r", " ").replace("\n", " ")
            client.sendall(f"HTTP/1.1 403 Blocked\r\nContent-Length: 0\r\nX-Reason: {reason}\r\nConnection: close\r\n\r\n".encode())
            return
        with upstream:
            upstream.settimeout(None)
            if tunnel:
                client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                upstream.sendall(head.split(b"\r\n\r\n", 1)[1])
            else:
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                lines, body = head.split(b"\r\n\r\n", 1)
                kept = [line for line in lines.split(b"\r\n")[1:]
                        if not line.lower().startswith((b"proxy-", b"connection:"))]
                first = f"{method} {path} {version}".encode("latin-1")
                upstream.sendall(b"\r\n".join([first, *kept, b"Connection: close"]) + b"\r\n\r\n" + body)
            _pump(client, upstream)


def _accept(server: socket.socket, handle) -> None:
    def _safe(conn: socket.socket) -> None:
        try:
            handle(conn)
        except OSError:
            pass
        finally:
            conn.close()

    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        threading.Thread(target=_safe, args=(conn,), daemon=True).start()


@contextmanager
def gate() -> Iterator[Path]:
    """Run the proxy outside the sandbox and yield its socket file."""
    with tempfile.TemporaryDirectory(prefix="amx-net-") as tmp, socket.socket(socket.AF_UNIX) as server:
        path = Path(tmp) / "net"
        server.bind(str(path))
        server.listen(64)
        threading.Thread(target=_accept, args=(server, _serve_proxy), daemon=True).start()
        try:
            yield path
        finally:
            try:
                server.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def proxy_env() -> dict[str, str]:
    url = f"http://127.0.0.1:{PORT}"
    local = "localhost,127.0.0.1,::1"
    return {"HTTP_PROXY": url, "HTTPS_PROXY": url, "http_proxy": url, "https_proxy": url, "NO_PROXY": local, "no_proxy": local,
            "NODE_USE_ENV_PROXY": "1"}


def _forward(conn: socket.socket) -> None:
    with conn, socket.socket(socket.AF_UNIX) as outside:
        outside.connect(INSIDE_SOCKET)
        _pump(conn, outside)


def main(cmd: list[str]) -> int:
    """Inside the sandbox: offer the proxy on localhost while `cmd` runs."""
    server = socket.create_server(("127.0.0.1", PORT), backlog=64)
    threading.Thread(target=_accept, args=(server, _forward), daemon=True).start()
    code = subprocess.run(cmd, check=False).returncode
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.stdout.flush()
    os._exit(main(sys.argv[1:]))
