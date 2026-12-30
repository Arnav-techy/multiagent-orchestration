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
_LOG_LOCK = threading.Lock()

# Locked per-engine exact hostname allowlists (port 443 only; no wildcards, no storage, no telemetry).
ENGINE_ALLOWLISTS: dict[str, frozenset[str]] = {
    "antigravity": frozenset({
        "daily-cloudcode-pa.googleapis.com",
        "aicode.googleapis.com",
        "oauth2.googleapis.com",
        "www.googleapis.com",  # Required empirically for agy eligibility check GET /oauth2/v2/userinfo
    }),
    "claude": frozenset({
        "api.anthropic.com",
    }),
}


def allowlist_for_engine(engine: str | None) -> frozenset[str]:
    """Return the locked allowlist for `engine`, failing closed to deny-all when unknown."""
    if not engine:
        return frozenset()
    return ENGINE_ALLOWLISTS.get(engine, frozenset())


def is_ip_literal(host: str) -> bool:
    """True when `host` is an IPv4/IPv6 literal (including decimal/octal/hex IPv4 forms)."""
    cleaned = host.strip("[]")
    if not cleaned:
        return True
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        pass
    try:
        socket.inet_aton(cleaned)
        return True
    except OSError:
        return False


def _log_request(log_path: Path | None, method: str, host: str, port: int, decision: str) -> None:
    if log_path is None:
        return
    line = f"{decision} {method} {host.lower().rstrip('.')}:{port}\n"
    with _LOG_LOCK, log_path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def validate_target(
    host: str,
    port: int,
    *,
    allowed_hosts: frozenset[str] | None = None,
) -> tuple[str, int]:
    """Validate target against optional exact hostname allowlist, port 443, and public-IP pinning."""
    norm = host.lower().rstrip(".")
    if allowed_hosts is not None:
        if port != 443:
            raise PermissionError(f"port {port} blocked (only 443 allowed)")
        if is_ip_literal(norm):
            raise PermissionError(f"IP-literal target {host} blocked")
        if norm not in allowed_hosts:
            raise PermissionError(f"host {norm} not in allowlist")
    return public_address(norm, port)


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


HEADER_TIMEOUT_SEC = 10.0


def _serve_proxy(
    client: socket.socket,
    *,
    allowed_hosts: frozenset[str] | None = None,
    log_path: Path | None = None,
    header_timeout: float | None = None,
) -> None:
    with client:
        client.settimeout(HEADER_TIMEOUT_SEC if header_timeout is None else header_timeout)
        head = b""
        while b"\r\n\r\n" not in head:
            data = client.recv(65536)
            if not data or len(head) > 65536:
                return
            head += data
        method = host = ""
        port = 0
        try:
            method, target, version = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
            tunnel = method == "CONNECT"
            url = urlsplit(f"//{target}" if tunnel else target)
            host = url.hostname or ""
            port = url.port or (443 if tunnel else 80)
            address = validate_target(host, port, allowed_hosts=allowed_hosts)
            _log_request(log_path, method, host, port, "ALLOW")
            upstream = socket.create_connection(address, timeout=20)
        except (OSError, ValueError) as exc:
            _log_request(log_path, method or "INVALID", host or "?", port, f"BLOCK({type(exc).__name__})")
            reason = str(exc).replace("\r", " ").replace("\n", " ")
            client.sendall(f"HTTP/1.1 403 Blocked\r\nContent-Length: 0\r\nX-Reason: {reason}\r\nConnection: close\r\n\r\n".encode())
            return
        with upstream:
            upstream.settimeout(None)
            client.settimeout(None)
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


def _accept(server: socket.socket, handle, *, max_concurrent: int = 64) -> None:
    sem = threading.BoundedSemaphore(max_concurrent)

    def _safe(conn: socket.socket) -> None:
        try:
            handle(conn)
        except OSError:
            pass
        finally:
            conn.close()
            sem.release()

    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        if not sem.acquire(blocking=False):
            conn.close()
            continue
        threading.Thread(target=_safe, args=(conn,), daemon=True).start()


@contextmanager
def gate(
    *,
    allowed_hosts: frozenset[str] | None = None,
    engine: str | None = None,
    log_only: bool = False,
    log_path: Path | None = None,
) -> Iterator[Path]:
    """Run the proxy outside the sandbox and yield its socket file.

    Fails closed to deny-all when neither `allowed_hosts` nor a known `engine` is given,
    unless `log_only=True` is passed explicitly (which emits a loud warning).
    """
    if log_only:
        sys.stderr.write("WARNING: netgate running in LOG-ONLY mode — allowing all public IPs for discovery!\n")
        effective_allowed: frozenset[str] | None = None
    elif allowed_hosts is not None:
        effective_allowed = allowed_hosts
    else:
        effective_allowed = allowlist_for_engine(engine)

    env_log = os.environ.get("AGENTMAXXING_NETGATE_LOG")
    resolved_log = log_path or (Path(env_log) if env_log else None)
    with tempfile.TemporaryDirectory(prefix="amx-net-") as tmp, socket.socket(socket.AF_UNIX) as server:
        path = Path(tmp) / "net"
        server.bind(str(path))
        server.listen(64)
        handler = lambda conn: _serve_proxy(conn, allowed_hosts=effective_allowed, log_path=resolved_log)
        threading.Thread(target=_accept, args=(server, handler), daemon=True).start()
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
