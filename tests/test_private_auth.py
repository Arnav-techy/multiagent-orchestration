"""Tests proving the sandbox never bridges the host D-Bus or desktop keyring."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from runner.sandbox import sandbox_problem, sandboxed


def _has_private_keyring_tools() -> bool:
    return bool(shutil.which("dbus-daemon") and shutil.which("gnome-keyring-daemon") and shutil.which("secret-tool"))


@unittest.skipIf(sandbox_problem(), "the sandbox does not work here")
class KeyringIsolationTests(unittest.TestCase):
    def test_bwrap_argv_never_binds_host_dbus_or_amx_bus(self) -> None:
        host_bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        host_sock = host_bus.split("path=", 1)[1].split(",", 1)[0] if "path=" in host_bus else ""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            py_real = str(Path(sys.executable).resolve())
            with sandboxed([py_real, "-c", "pass"], repo, writable=False, network=False, agent=True) as argv:
                joined = " ".join(argv)
                self.assertNotIn("/run/amx-bus", joined)
                if host_sock:
                    self.assertNotIn(host_sock, joined)
                if host_bus:
                    self.assertNotIn(host_bus, joined)
                self.assertNotIn("/run/user/", joined)

    @unittest.skipUnless(_has_private_keyring_tools(), "dbus-daemon/gnome-keyring-daemon/secret-tool required")
    def test_real_keyring_canary_is_unreachable_and_private_keyring_works(self) -> None:
        from runner.private_auth import private_keyring_session

        canary_app = "agentmaxxing-isolation-canary"
        canary_val = "REAL_KEYRING_CANARY_MUST_NOT_LEAK"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            fake_host_data = base / "fake-host-auth"
            priv_data = base / "priv-auth"
            (fake_host_data / "keyrings").mkdir(parents=True, mode=0o700)
            (priv_data / "keyrings").mkdir(parents=True, mode=0o700)
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)

            # Hermetic fake "host" session bus + keyring holding the canary (no desktop keyring dependency).
            with private_keyring_session(fake_host_data) as (host_sock, host_env_extra):
                self.assertIsNotNone(host_sock)
                host_env = dict(os.environ, **host_env_extra)
                store_host = subprocess.run(
                    ["secret-tool", "store", "--label=amx-isolation-canary", "app", canary_app],
                    input=canary_val, text=True, env=host_env, capture_output=True, check=False,
                )
                self.assertEqual(store_host.returncode, 0, store_host.stderr)

                # Seed a separate dummy item in the private keyring only.
                with private_keyring_session(priv_data) as (priv_sock, priv_env_extra):
                    self.assertIsNotNone(priv_sock)
                    priv_env = dict(os.environ, **priv_env_extra)
                    st = subprocess.run(
                        ["secret-tool", "store", "--label=priv-only-dummy", "app", "agentmaxxing-priv-dummy"],
                        input="PRIVATE_DUMMY_OK", text=True, env=priv_env, capture_output=True, check=False,
                    )
                    self.assertEqual(st.returncode, 0, st.stderr)

                py_real = str(Path(sys.executable).resolve())
                probe = r"""
import os, re, subprocess
print("HOST_AMX_BUS_EXISTS:", os.path.exists("/run/amx-bus"))
print("DBUS_ADDR:", os.environ.get("DBUS_SESSION_BUS_ADDRESS", ""))
canary = subprocess.run(["secret-tool", "lookup", "app", "agentmaxxing-isolation-canary"],
                        capture_output=True, text=True, check=False)
print("CANARY_RC:", canary.returncode)
print("CANARY_LEAKED:", canary.stdout.strip() == "REAL_KEYRING_CANARY_MUST_NOT_LEAK")
priv = subprocess.run(["secret-tool", "lookup", "app", "agentmaxxing-priv-dummy"],
                      capture_output=True, text=True, check=False)
print("PRIV_RC:", priv.returncode)
print("PRIV_MATCH:", priv.stdout.strip() == "PRIVATE_DUMMY_OK")
cols = subprocess.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.secrets",
                       "--object-path", "/org/freedesktop/secrets",
                       "--method", "org.freedesktop.DBus.Properties.Get",
                       "org.freedesktop.Secret.Service", "Collections"],
                      capture_output=True, text=True, check=False)
total_items = 0
for cp in re.findall(r"/org/freedesktop/secrets/collection/[^'\",\]\s)]+", cols.stdout):
    items = subprocess.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.secrets",
                            "--object-path", cp,
                            "--method", "org.freedesktop.DBus.Properties.Get",
                            "org.freedesktop.Secret.Collection", "Items"],
                           capture_output=True, text=True, check=False)
    total_items += len(re.findall(r"/org/freedesktop/secrets/collection/[^'\",\]\s)]+/\d+", items.stdout))
print("TOTAL_VISIBLE_ITEMS:", total_items)
"""
                with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": host_env_extra["DBUS_SESSION_BUS_ADDRESS"]}):
                    with mock.patch("runner.private_auth.private_auth_dir", return_value=priv_data):
                        with sandboxed([py_real, "-c", probe], repo, writable=False, network=False, agent=True) as argv:
                            self.assertNotIn(str(host_sock), " ".join(argv))
                            proc = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False)
                out = proc.stdout
                self.assertIn("HOST_AMX_BUS_EXISTS: False", out, out + proc.stderr)
                self.assertIn("DBUS_ADDR: unix:path=/run/amx-private-bus", out, out + proc.stderr)
                self.assertIn("CANARY_LEAKED: False", out, out + proc.stderr)
                self.assertNotIn("CANARY_RC: 0", out, out + proc.stderr)
                self.assertIn("PRIV_RC: 0", out, out + proc.stderr)
                self.assertIn("PRIV_MATCH: True", out, out + proc.stderr)
                self.assertIn("TOTAL_VISIBLE_ITEMS: 1", out, out + proc.stderr)

    @unittest.skipUnless(_has_private_keyring_tools(), "dbus-daemon/gnome-keyring-daemon/secret-tool required")
    def test_empty_private_keyring_does_not_leak_host_agy_login(self) -> None:
        from runner.adapters.antigravity_cli import find_agy_binary

        agy = find_agy_binary()
        if agy is None:
            self.skipTest("agy not installed")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            empty_priv = base / "empty-auth"
            (empty_priv / "keyrings").mkdir(parents=True, mode=0o700)
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            with mock.patch("runner.private_auth.private_auth_dir", return_value=empty_priv):
                with sandboxed([str(agy), "login", "--status"], repo, writable=False, network=False, agent=True) as argv:
                    proc = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False)
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("not signed in", (proc.stdout + proc.stderr).lower())

    @unittest.skipUnless(_has_private_keyring_tools(), "dbus-daemon/gnome-keyring-daemon required")
    def test_private_daemons_die_when_parent_is_sigkilled(self) -> None:
        import signal
        import time

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            priv = base / "priv"
            mark = base / "sock.txt"
            code = f"""
import time
from pathlib import Path
from runner.private_auth import private_keyring_session
with private_keyring_session(Path({str(priv)!r})) as (sock, _):
    Path({str(mark)!r}).write_text(str(sock))
    time.sleep(30)
"""
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent.parent))
            parent = subprocess.Popen([sys.executable, "-c", code], env=env)
            try:
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline and not mark.is_file():
                    time.sleep(0.05)
                self.assertTrue(mark.is_file(), "private keyring session never started")
                sock_dir = str(Path(mark.read_text(encoding="utf-8").strip()).parent)
                os.kill(parent.pid, signal.SIGKILL)
                parent.wait(timeout=5)
                end = time.monotonic() + 3.0
                while time.monotonic() < end:
                    chk = subprocess.run(["pgrep", "-f", sock_dir], capture_output=True, check=False)
                    if chk.returncode != 0:
                        return
                    time.sleep(0.05)
                self.fail(f"private daemon referencing {sock_dir} survived parent SIGKILL")
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=3)

    @unittest.skipUnless(_has_private_keyring_tools(), "dbus-daemon/gnome-keyring-daemon/secret-tool required")
    def test_syncs_antigravity_unified_alias_inside_private_keyring_only(self) -> None:
        from runner.private_auth import private_keyring_session

        with tempfile.TemporaryDirectory() as tmp:
            priv_data = Path(tmp) / "priv"
            (priv_data / "keyrings").mkdir(parents=True, mode=0o700)
            # First session stores only the `antigravity-unified` attribute (what agy 1.6.6 writes).
            with private_keyring_session(priv_data) as (sock, env_extra):
                self.assertIsNotNone(sock)
                env = dict(os.environ, **env_extra)
                st = subprocess.run(
                    ["secret-tool", "store", "--label=unified", "service", "gemini", "username", "antigravity-unified"],
                    input="DUMMY_UNIFIED_TOKEN", text=True, env=env, capture_output=True, check=False,
                )
                self.assertEqual(st.returncode, 0, st.stderr)

            # Second session automatically syncs it to `username=antigravity` inside the private keyring.
            with private_keyring_session(priv_data) as (sock, env_extra):
                self.assertIsNotNone(sock)
                env = dict(os.environ, **env_extra)
                lk = subprocess.run(
                    ["secret-tool", "lookup", "service", "gemini", "username", "antigravity"],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(lk.returncode, 0, lk.stderr)
                self.assertEqual(lk.stdout, "DUMMY_UNIFIED_TOKEN")
                # Must not overwrite an already-present `username=antigravity` item.
                subprocess.run(
                    ["secret-tool", "store", "--label=override", "service", "gemini", "username", "antigravity"],
                    input="KEEP_ME", text=True, env=env, capture_output=True, check=False,
                )

            with private_keyring_session(priv_data) as (sock, env_extra):
                self.assertIsNotNone(sock)
                env = dict(os.environ, **env_extra)
                lk2 = subprocess.run(
                    ["secret-tool", "lookup", "service", "gemini", "username", "antigravity"],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(lk2.stdout, "KEEP_ME")


if __name__ == "__main__":
    unittest.main()
