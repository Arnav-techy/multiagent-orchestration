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


if __name__ == "__main__":
    unittest.main()
