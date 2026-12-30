"""The gateway lets agents reach the internet but nothing private."""

from __future__ import annotations

import socket
import threading
import unittest
from unittest import mock

from runner import netgate


class NetgateTests(unittest.TestCase):
    def test_private_addresses_are_refused(self) -> None:
        for host in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0", "::1", "::ffff:127.0.0.1", "100.64.0.1", "localhost"):
            with self.subTest(host), self.assertRaises(PermissionError):
                netgate.public_address(host, 80)
        self.assertEqual(netgate.public_address("1.1.1.1", 443), ("1.1.1.1", 443))

    def _ask(
        self,
        request: bytes,
        reply: bytes = b"",
        *,
        allowed_hosts: frozenset[str] | None = frozenset({"example.com"}),
    ) -> tuple[bytes, list[bytes]]:
        seen: list[bytes] = []
        with socket.create_server(("127.0.0.1", 0)) as server, netgate.gate(allowed_hosts=allowed_hosts) as path:
            def _serve() -> None:
                conn, _ = server.accept()
                with conn:
                    seen.append(conn.recv(65536))
                    conn.sendall(reply)

            threading.Thread(target=_serve, daemon=True).start()
            with mock.patch("runner.netgate.public_address", return_value=server.getsockname()), socket.socket(socket.AF_UNIX) as c:
                c.settimeout(5)
                c.connect(str(path))
                c.sendall(request)
                got = b""
                while True:
                    data = c.recv(65536)
                    if not data:
                        return got, seen
                    got += data
                    if got.endswith(b"200 OK\r\n\r\n") and request.startswith(b"CONNECT") and not seen:
                        c.sendall(b"hello")

    def test_tunnel_and_plain_http(self) -> None:
        got, seen = self._ask(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n", b"bye")
        self.assertTrue(got.endswith(b"bye"))
        self.assertEqual(b"".join(seen)[-5:], b"hello")
        # Plain HTTP on port 80 is blocked under the locked allowlist (port 443 only).
        got_80, _ = self._ask(b"GET http://example.com/a?b=1 HTTP/1.1\r\nHost: example.com\r\n\r\n", b"HTTP/1.1 200 OK\r\n\r\nhi")
        self.assertIn(b"403", got_80)
        # In explicit log_only discovery mode, plain HTTP proxy header stripping still works.
        with socket.create_server(("127.0.0.1", 0)) as server, netgate.gate(log_only=True) as path:
            seen_http: list[bytes] = []
            def _srv() -> None:
                conn, _ = server.accept()
                with conn:
                    seen_http.append(conn.recv(65536))
                    conn.sendall(b"HTTP/1.1 200 OK\r\n\r\nhi")
            threading.Thread(target=_srv, daemon=True).start()
            with mock.patch("runner.netgate.public_address", return_value=server.getsockname()), socket.socket(socket.AF_UNIX) as c:
                c.settimeout(5)
                c.connect(str(path))
                c.sendall(b"GET http://example.com/a?b=1 HTTP/1.1\r\nHost: example.com\r\nProxy-Authorization: x\r\n\r\n")
                got = c.recv(4096)
            self.assertTrue(got.endswith(b"hi"))
            self.assertTrue(seen_http[0].startswith(b"GET /a?b=1 HTTP/1.1\r\n"))
            self.assertNotIn(b"Proxy-", seen_http[0])

    def test_garbage_is_refused(self) -> None:
        with netgate.gate() as path, socket.socket(socket.AF_UNIX) as c:
            c.settimeout(5)
            c.connect(str(path))
            c.sendall(b"nonsense\r\n\r\n")
            self.assertIn(b"403", c.recv(1000))

    def test_ipv6_mapped_decimal_octal_and_dns_rebinding_characterization(self) -> None:
        # IPv6 private/link-local/loopback and IPv4-mapped IPv6 forms are refused.
        for host in (
            "::1", "fc00::1", "fd00::1", "fe80::1",
            "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
            "2130706433", "0177.0.0.1",
        ):
            with self.subTest(host=host), self.assertRaises(PermissionError):
                netgate.public_address(host, 443)

        # DNS rebinding: hostname resolving to a private IP is refused at connect resolution time.
        fake_private = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 443))]
        with mock.patch("runner.netgate.socket.getaddrinfo", return_value=fake_private):
            with self.assertRaises(PermissionError):
                netgate.public_address("rebind.example.com", 443)

        # Strict enforcement: non-443 ports and IP-literal CONNECTs are rejected even for allowlisted hosts.
        got_8080, _ = self._ask(b"CONNECT example.com:8080 HTTP/1.1\r\n\r\n", b"nope")
        self.assertIn(b"403", got_8080)
        got_ip, _ = self._ask(b"CONNECT 1.1.1.1:443 HTTP/1.1\r\n\r\n", b"nope")
        self.assertIn(b"403", got_ip)

    def test_fail_closed_defaults_and_locked_engine_allowlists(self) -> None:
        import io
        from contextlib import redirect_stderr

        # No engine and no allowlist -> deny-all (fail closed).
        with netgate.gate() as path, socket.socket(socket.AF_UNIX) as c:
            c.settimeout(5)
            c.connect(str(path))
            c.sendall(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"403", c.recv(1000))
        self.assertEqual(netgate.allowlist_for_engine("unknown-engine"), frozenset())

        # Locked lists exclude telemetry, updater, avatar, storage, and mcp-proxy.
        # www.googleapis.com is kept solely because agy's eligibility check requires GET /oauth2/v2/userinfo.
        agy_list = netgate.allowlist_for_engine("antigravity")
        self.assertEqual(
            agy_list,
            frozenset({"daily-cloudcode-pa.googleapis.com", "aicode.googleapis.com", "oauth2.googleapis.com", "www.googleapis.com"}),
        )
        for banned in ("storage.googleapis.com", "play.googleapis.com", "lh3.googleusercontent.com"):
            self.assertNotIn(banned, agy_list)
        claude_list = netgate.allowlist_for_engine("claude")
        self.assertEqual(claude_list, frozenset({"api.anthropic.com"}))
        for banned in ("http-intake.logs.us5.datadoghq.com", "mcp-proxy.anthropic.com"):
            self.assertNotIn(banned, claude_list)

        # log_only=True emits a loud stderr warning.
        err = io.StringIO()
        with redirect_stderr(err), netgate.gate(log_only=True):
            pass
        self.assertIn("WARNING: netgate running in LOG-ONLY mode", err.getvalue())

    def test_idle_client_times_out_cleanly(self) -> None:
        with mock.patch.object(netgate, "HEADER_TIMEOUT_SEC", 0.1), netgate.gate() as path:
            with socket.socket(socket.AF_UNIX) as c:
                c.settimeout(2.0)
                c.connect(str(path))
                # Send no bytes: server must close after header timeout.
                data = c.recv(1000)
                self.assertEqual(data, b"")

    def test_accept_enforces_max_concurrent_limit(self) -> None:
        from pathlib import Path
        import tempfile
        import threading

        release = threading.Event()
        entered = threading.Event()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "p.sock"
            server.bind(str(sock_path))
            server.listen(8)

            def _hold(conn: socket.socket) -> None:
                entered.set()
                release.wait(2.0)
                conn.close()

            t = threading.Thread(target=netgate._accept, args=(server, _hold), kwargs={"max_concurrent": 1}, daemon=True)
            t.start()
            c1 = socket.socket(socket.AF_UNIX)
            try:
                c1.connect(str(sock_path))
                self.assertTrue(entered.wait(1.0))

                c2 = socket.socket(socket.AF_UNIX)
                c2.settimeout(1.0)
                c2.connect(str(sock_path))
                # Second connection exceeds max_concurrent=1 and must be closed immediately.
                self.assertEqual(c2.recv(16), b"")
                c2.close()
            finally:
                release.set()
                c1.close()
                server.close()
                t.join(timeout=1.0)

    def test_allowlist_enforces_exact_host_port_443_no_ip_literals_and_logs(self) -> None:
        import tempfile
        from pathlib import Path

        allowed = frozenset({"api.anthropic.com"})
        # Exact hostname on 443 succeeds (mocking DNS to a public IP)
        with mock.patch("runner.netgate.public_address", return_value=("93.184.216.34", 443)):
            self.assertEqual(netgate.validate_target("api.anthropic.com", 443, allowed_hosts=allowed), ("93.184.216.34", 443))
            self.assertEqual(netgate.validate_target("API.ANTHROPIC.COM.", 443, allowed_hosts=allowed), ("93.184.216.34", 443))
        # Subdomain / non-listed host / wildcard / storage host refused
        for bad_host in ("evil.api.anthropic.com", "storage.googleapis.com", "*.anthropic.com", "1.1.1.1", "2130706433", "0177.0.0.1", "::1"):
            with self.subTest(host=bad_host), self.assertRaises(PermissionError):
                netgate.validate_target(bad_host, 443, allowed_hosts=allowed)
        # Non-443 ports refused even for allowlisted host
        for bad_port in (80, 8080, 22, 8443):
            with self.subTest(port=bad_port), self.assertRaises(PermissionError):
                netgate.validate_target("api.anthropic.com", bad_port, allowed_hosts=allowed)

        # Log-only recording via gate(log_path=...)
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "net.log"
            with netgate.gate(allowed_hosts=allowed, log_path=log_file) as path, socket.socket(socket.AF_UNIX) as c:
                c.settimeout(5)
                c.connect(str(path))
                c.sendall(b"CONNECT storage.googleapis.com:443 HTTP/1.1\r\n\r\n")
                resp = c.recv(1000)
            self.assertIn(b"403", resp)
            self.assertIn("BLOCK(PermissionError) CONNECT storage.googleapis.com:443", log_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
