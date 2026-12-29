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

    def _ask(self, request: bytes, reply: bytes = b"") -> tuple[bytes, list[bytes]]:
        seen: list[bytes] = []
        with socket.create_server(("127.0.0.1", 0)) as server, netgate.gate() as path:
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
        got, seen = self._ask(b"GET http://example.com/a?b=1 HTTP/1.1\r\nHost: example.com\r\nProxy-Authorization: x\r\n\r\n", b"HTTP/1.1 200 OK\r\n\r\nhi")
        self.assertTrue(got.endswith(b"hi"))
        self.assertTrue(seen[0].startswith(b"GET /a?b=1 HTTP/1.1\r\n"))
        self.assertNotIn(b"Proxy-", seen[0])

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

        # Characterization of current pre-2.2 behavior: non-443 ports and IP literals on public IPs are allowed.
        self.assertEqual(netgate.public_address("1.1.1.1", 80), ("1.1.1.1", 80))
        self.assertEqual(netgate.public_address("1.1.1.1", 8080), ("1.1.1.1", 8080))
        got, _ = self._ask(b"CONNECT example.com:8080 HTTP/1.1\r\n\r\n", b"ok8080")
        self.assertTrue(got.endswith(b"ok8080"))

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
