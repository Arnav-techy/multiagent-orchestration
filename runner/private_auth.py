"""Dedicated, isolated D-Bus + Secret Service session for sandboxed `agy` runs.

Never connects to the host session bus (`DBUS_SESSION_BUS_ADDRESS`) or desktop keyring.
Instead, it spawns a private `dbus-daemon` and `gnome-keyring-daemon` backed solely by
`~/.orchestrator/auth/antigravity/data/keyrings/` (mode 0700), populated by a one-time
dedicated `agentmaxxing auth antigravity` login performed by the user.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Iterator, Sequence


INSIDE_PRIVATE_BUS = "/run/amx-private-bus"
_LIBC = ctypes.CDLL(None, use_errno=True) if sys.platform == "linux" else None


def _die_with_parent() -> None:
    if _LIBC is not None:
        _LIBC.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


def private_auth_dir() -> Path:
    """Return the dedicated XDG_DATA_HOME directory holding only the sandbox `agy` keyring."""
    return Path.home() / ".orchestrator" / "auth" / "antigravity" / "data"


def ensure_private_auth_dir(data_dir: Path | None = None) -> Path:
    root = (data_dir or private_auth_dir()).resolve()
    (root / "keyrings").mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(root.parent, 0o700)
        os.chmod(root, 0o700)
        os.chmod(root / "keyrings", 0o700)
    except OSError:
        pass
    return root


def sync_unified_credential_alias(env: dict[str, str]) -> bool:
    """Mirror `username=antigravity-unified` to `username=antigravity` inside the private keyring only.

    `agy` 1.6.6 writes `antigravity-unified` on `agy login` but reads `antigravity` in
    `login --status` and `--print`. Secrets stay strictly in memory (never printed or saved to disk).
    """
    st_bin = shutil.which("secret-tool")
    if not st_bin:
        return False
    existing = subprocess.run(
        [st_bin, "lookup", "service", "gemini", "username", "antigravity"],
        env=env,
        capture_output=True,
        check=False,
    )
    if existing.returncode == 0 and existing.stdout:
        return False
    unified = subprocess.run(
        [st_bin, "lookup", "service", "gemini", "username", "antigravity-unified"],
        env=env,
        capture_output=True,
        check=False,
    )
    if unified.returncode != 0 or not unified.stdout:
        return False
    stored = subprocess.run(
        [
            st_bin, "store",
            "--label=Password for 'antigravity' on 'gemini'",
            "service", "gemini",
            "username", "antigravity",
        ],
        input=unified.stdout,
        env=env,
        capture_output=True,
        check=False,
    )
    return stored.returncode == 0


def _stop_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)
    except OSError:
        pass


@contextmanager
def private_keyring_session(data_dir: Path | None = None) -> Iterator[tuple[Path | None, dict[str, str]]]:
    """Start an ephemeral private D-Bus + `gnome-keyring-daemon` bound only to `data_dir`.

    Yields `(socket_path, env_overrides)`. Host `DBUS_SESSION_BUS_ADDRESS` is never referenced.
    """
    dbus_bin = shutil.which("dbus-daemon")
    gkd_bin = shutil.which("gnome-keyring-daemon")
    if not dbus_bin or not gkd_bin:
        yield None, {}
        return

    root = ensure_private_auth_dir(data_dir)
    dbus_proc: subprocess.Popen | None = None
    gkd_proc: subprocess.Popen | None = None

    with tempfile.TemporaryDirectory(prefix="amx-priv-bus-") as td:
        rt = Path(td)
        fake_home = rt / "home"
        fake_home.mkdir(mode=0o700)
        sock = rt / "bus"
        bus_addr = f"unix:path={sock}"

        try:
            dbus_proc = subprocess.Popen(
                [dbus_bin, "--session", f"--address={bus_addr}", "--nofork"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                preexec_fn=_die_with_parent,
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if sock.exists() or dbus_proc.poll() is not None:
                    break
                time.sleep(0.02)
            if not sock.exists():
                yield None, {}
                return

            daemon_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(fake_home),
                "XDG_DATA_HOME": str(root),
                "XDG_RUNTIME_DIR": str(rt),
                "DBUS_SESSION_BUS_ADDRESS": bus_addr,
            }
            gkd_proc = subprocess.Popen(
                [gkd_bin, "--unlock", "--components=secrets", "--foreground"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=daemon_env,
                text=True,
                preexec_fn=_die_with_parent,
            )
            assert gkd_proc.stdin is not None
            gkd_proc.stdin.write("\n")
            gkd_proc.stdin.close()

            # Wait briefly for org.freedesktop.secrets to register on the private bus.
            gdbus = shutil.which("gdbus")
            if gdbus:
                wait_end = time.monotonic() + 3.0
                while time.monotonic() < wait_end and gkd_proc.poll() is None:
                    probe = subprocess.run(
                        [
                            gdbus, "call", "--session",
                            "--dest", "org.freedesktop.secrets",
                            "--object-path", "/org/freedesktop/secrets",
                            "--method", "org.freedesktop.DBus.Peer.Ping",
                        ],
                        env=daemon_env,
                        capture_output=True,
                        check=False,
                    )
                    if probe.returncode == 0:
                        break
                    time.sleep(0.05)
            else:
                time.sleep(0.3)

            # Bridge agy 1.6.6 attribute mismatch inside the private keyring only.
            sync_unified_credential_alias(daemon_env)

            yield sock, {"DBUS_SESSION_BUS_ADDRESS": bus_addr, "XDG_DATA_HOME": str(root)}
        finally:
            _stop_proc(gkd_proc)
            _stop_proc(dbus_proc)


def run_private_agy_auth(
    agy_args: Sequence[str],
    *,
    agy_bin: Path | None = None,
    data_dir: Path | None = None,
) -> int:
    """Run `agy` login/logout/--status inside the isolated private keyring session."""
    from runner.adapters.antigravity_cli import find_agy_binary

    binary = agy_bin or find_agy_binary()
    if binary is None:
        raise FileNotFoundError("agy binary not found on PATH or at ~/.gemini/bin/agy")

    with private_keyring_session(data_dir) as (sock, env_extra):
        if sock is None:
            raise RuntimeError(
                "Private keyring requires both `dbus-daemon` and `gnome-keyring-daemon` installed on the host."
            )
        env = {k: v for k, v in os.environ.items() if k != "DBUS_SESSION_BUS_ADDRESS"}
        env.update(env_extra)
        proc = subprocess.run([str(binary), *agy_args], env=env, check=False)
        if proc.returncode == 0 and "login" in agy_args and "--status" not in agy_args:
            sync_unified_credential_alias(env)
        if "logout" in agy_args:
            st_bin = shutil.which("secret-tool")
            if st_bin:
                for uname in ("antigravity", "antigravity-unified"):
                    subprocess.run([st_bin, "clear", "service", "gemini", "username", uname], env=env, check=False, capture_output=True)
        return proc.returncode


def clear_private_auth(data_dir: Path | None = None) -> bool:
    """Remove the dedicated sandbox keyring directory."""
    root = (data_dir or private_auth_dir()).resolve()
    if not root.exists():
        return False
    shutil.rmtree(root)
    return True
