"""Operating-system sandbox (bubblewrap) for agents and for the code they write.

Inside it an agent may have every permission: only the workspace is writable, the home folder is hidden, and
Docker, SSH keys, the desktop session and the repo's `.git` are out of reach. Prompts ask; this enforces.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterator, Sequence

from runner import netgate


class SandboxError(RuntimeError):
    """Raised when an operation requires a working OS sandbox that is unavailable."""


HOME_TOOLS_READ_ONLY = (
    ".local/bin", ".local/lib", ".local/share/pnpm", ".local/share/uv", ".local/share/mise", ".nvm", ".volta",
    ".pyenv", ".sdkman", ".rustup", ".cache/ms-playwright", ".gitconfig",
)
# These need to write caches while running; the writes are thrown away.
HOME_TOOLS_SCRATCH = (".cargo", ".bun", ".deno", "go")
HOME_TOOL_SECRETS = (".cargo/credentials", ".cargo/credentials.toml")
PASS_ENV = (
    "PATH", "USER", "LOGNAME", "LANG", "TERM", "SHELL", "TZ", "VIRTUAL_ENV", "JAVA_HOME", "GOPATH", "CARGO_HOME",
    "RUSTUP_HOME", "NVM_DIR", "NVM_BIN", "PNPM_HOME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy",
    "https_proxy", "no_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS",
)
CODE_SUFFIXES = frozenset(
    ".py .js .jsx .ts .tsx .mjs .cjs .go .rs .java .kt .rb .php .c .h .cc .cpp .cs .swift .vue .svelte .md .mdx .html"
    " .css .scss .sql .sh".split()
)
TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")


@lru_cache(maxsize=1)
def sandbox_problem() -> str | None:
    """Return why the sandbox cannot be used here, or None when it works."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return "bubblewrap (bwrap) is not installed"
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("low", "up", "work"):
            (Path(tmp) / name).mkdir()
        probe = [bwrap, "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--overlay-src",
                 f"{tmp}/low", "--overlay", f"{tmp}/up", f"{tmp}/work", f"{tmp}/low",
                 "--overlay-src", f"{tmp}/low", "--tmp-overlay", f"{tmp}/up", "true"]
        try:
            proc = subprocess.run(probe, capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"bubblewrap failed: {exc}"
        _make_removable(Path(tmp))
    return None if proc.returncode == 0 else f"bubblewrap failed: {proc.stderr.strip() or proc.returncode}"


def _make_removable(root: Path) -> None:
    """Overlay work folders are created without permissions; allow deleting them."""
    for dirpath, dirnames, _ in os.walk(root):
        for name in dirnames:
            path = Path(dirpath) / name
            if not path.is_symlink():
                path.chmod(0o700)


def is_secret_file(rel_path: str, patterns: Sequence[str]) -> bool:
    """True for files holding secrets, but not for source files and templates that only have such a name."""
    from runner.egress import is_path_ignored

    name = Path(rel_path).name.lower()
    if name.endswith(TEMPLATE_SUFFIXES) or Path(name).suffix in CODE_SUFFIXES:
        return False
    return is_path_ignored(rel_path, patterns)


@contextmanager
def _keyring_for_sign_in() -> Iterator[Path | None]:
    """Offer the desktop keyring only until the CLI has read its own sign-in, then cut the connection.

    The agent cannot act before the first model reply, and that needs the sign-in, so it never sees the keyring.
    """
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    proxy_bin = shutil.which("xdg-dbus-proxy")
    if not address or not proxy_bin:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="amx-bus-") as tmp:
        sock, log = Path(tmp) / "bus", Path(tmp) / "log"
        with log.open("w") as fh:
            proc = subprocess.Popen(
                [proxy_bin, address, str(sock), "--filter", "--log", "--talk=org.freedesktop.secrets"],
                stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            )
        done = threading.Event()

        def _close_after_sign_in() -> None:
            deadline = time.monotonic() + 8
            while not done.is_set() and time.monotonic() < deadline:
                if "GetSecret" in log.read_text(errors="replace"):
                    done.wait(0.5)
                    break
                done.wait(0.05)
            proc.kill()

        watcher = threading.Thread(target=_close_after_sign_in, daemon=True)
        try:
            for _ in range(100):
                if sock.exists() or proc.poll() is not None:
                    break
                time.sleep(0.02)
            watcher.start()
            yield sock if sock.exists() else None
        finally:
            done.set()
            proc.kill()
            proc.wait()


def _git_dirs(repo: Path) -> list[Path]:
    """The repo's git folders, also when it is a linked worktree."""
    dirs = [repo / ".git"] if (repo / ".git").exists() else []
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode == 0 and Path(proc.stdout.strip()) not in dirs:
        dirs.append(Path(proc.stdout.strip()))
    return dirs


@contextmanager
def sandboxed(
    cmd: Sequence[str],
    repo: Path,
    *,
    workspace: Path | None = None,
    writable: bool = True,
    network: bool = True,
    agent: bool = False,
    deps_store: Path | None = None,
) -> Iterator[list[str]]:
    """Yield `cmd` wrapped so it can only change `workspace` (or, without one, `repo` except its `.git`).

    An `agent` reaches the internet, but not this machine's own services such as a local database.
    `workspace` appears at the path of `repo`, so absolute paths, virtualenvs and reports stay correct.
    `deps_store` keeps packages that agents install apart from the ones in the real repo.
    """
    problem = sandbox_problem()
    if problem:
        raise SandboxError(problem)
    repo, home = repo.resolve(), Path.home().resolve()
    if repo == home or repo in home.parents:
        raise ValueError(f"Refusing to run agents on {repo}: choose a project folder")
    if writable and workspace is None and not (repo / ".git").exists():
        raise ValueError(f"{repo} is not the top folder of a git repo. Run `git init` there first, so that agents cannot plant one")
    root = (workspace or repo).resolve()
    bind = "--bind" if writable else "--ro-bind"

    args = [shutil.which("bwrap") or "bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for hidden in ("/tmp", "/var/tmp", "/run", "/mnt", "/media", "/root"):
        if Path(hidden).is_dir() and not Path(hidden).is_symlink():
            args += ["--tmpfs", hidden]
    args += ["--tmpfs", str(home)]
    if network and not agent:
        args += ["--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve"]
    else:
        args.append("--unshare-net")
    for rel in HOME_TOOLS_READ_ONLY:
        if (home / rel).exists():
            args += ["--ro-bind", str((home / rel).resolve()), str(home / rel)]
    for rel in HOME_TOOLS_SCRATCH:
        if (home / rel).is_dir():
            args += ["--overlay-src", str((home / rel).resolve()), "--tmp-overlay", str(home / rel)]
    for rel in HOME_TOOL_SECRETS:
        if (home / rel).is_file():
            args += ["--ro-bind", "/dev/null", str(home / rel)]
    venv = os.environ.get("VIRTUAL_ENV")
    if venv and Path(venv).is_dir() and not Path(venv).resolve().is_relative_to(repo):
        args += ["--ro-bind", venv, venv]

    env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
    env.update({k: v for k, v in os.environ.items() if k.startswith("LC_")})
    env.update(HOME=str(home), TMPDIR="/tmp", GIT_OPTIONAL_LOCKS="0", npm_config_cache="/tmp/npm", PYTHONDONTWRITEBYTECODE="1")

    args += [bind, str(root), str(repo)]
    if workspace is None:
        for git_dir in _git_dirs(repo):
            args += ["--ro-bind", str(git_dir), str(git_dir)]
        args += _mask_secrets(repo)
    else:
        args += _dependency_mounts(repo, root, deps_store if writable or not agent else None)

    with _agent_mounts(home, cmd[0], None if workspace else repo) if agent else _nothing() as (extra, extra_env):
        env.update(extra_env)
        args += [*extra, "--clearenv"]
        for key, value in env.items():
            args += ["--setenv", key, value]
        if not (agent and network):
            yield [*args, "--chdir", str(repo), "--", *cmd]
            return
        with netgate.gate() as sock:
            for key, value in netgate.proxy_env().items():
                args += ["--setenv", key, value]
            args += ["--ro-bind", str(sock), netgate.INSIDE_SOCKET, "--ro-bind", netgate.__file__, netgate.INSIDE_SCRIPT]
            yield [*args, "--chdir", str(repo), "--", "/usr/bin/python3", "-I", netgate.INSIDE_SCRIPT, *cmd]


@contextmanager
def _nothing() -> Iterator[tuple[list[str], dict[str, str]]]:
    yield [], {}


@contextmanager
def _agent_mounts(home: Path, binary: str, repo: Path | None) -> Iterator[tuple[list[str], dict[str, str]]]:
    """What the Antigravity CLI needs. Changes to its settings and hooks are thrown away."""
    extra: list[str] = []
    cli = home / ".gemini" / "antigravity-cli"
    if cli.is_dir():
        extra += ["--overlay-src", str(cli), "--tmp-overlay", str(cli)]
        for private in ("brain", "implicit", "log", "worktrees"):
            extra += ["--tmpfs", str(cli / private)]
        if repo is None:
            extra += ["--tmpfs", str(cli / "conversations")]
        else:
            # Agents resume their own chats in this repo, but never see yours or those of other projects.
            chats = home / ".orchestrator" / "agent-chats" / hashlib.sha256(str(repo).encode()).hexdigest()[:16]
            chats.mkdir(parents=True, exist_ok=True, mode=0o700)
            extra += ["--bind", str(chats), str(cli / "conversations")]
    extra += ["--ro-bind", str(Path(binary).resolve()), str(Path(binary))]
    with _keyring_for_sign_in() as sock:
        if sock is None:
            yield extra, {}
        else:
            extra += ["--ro-bind", str(sock), "/run/amx-bus"]
            yield extra, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/amx-bus"}


def _mask_secrets(repo: Path) -> list[str]:
    from runner.egress import load_orchignore, secret_read_paths

    patterns = load_orchignore(repo)
    args: list[str] = []
    for text in secret_read_paths(repo):
        path = Path(text)
        if path.is_relative_to(repo) and path.is_file() and is_secret_file(path.relative_to(repo).as_posix(), patterns):
            args += ["--ro-bind", "/dev/null", str(path)]
    return args


def dependency_dirs(repo: Path) -> list[str]:
    """Git-ignored folders of installed packages, relative to `repo`."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-oi", "--exclude-standard", "--directory", "-z"],
        capture_output=True, check=False,
    )
    found = []
    for raw in proc.stdout.split(b"\0"):
        rel = os.fsdecode(raw)
        path = repo / rel.rstrip("/")
        if rel.endswith("/") and not path.is_symlink() and (
            path.name in ("node_modules", "vendor") or (path / "pyvenv.cfg").is_file()
        ):
            found.append(rel.rstrip("/"))
    return found


def _dependency_mounts(repo: Path, workspace: Path, store: Path | None) -> list[str]:
    """Show installed packages inside the workspace; the real ones can never change."""
    args: list[str] = []
    for index, rel in enumerate(dependency_dirs(repo)):
        point = workspace / rel
        if point.resolve() != point:  # an agent replaced a parent folder with a link
            continue
        if not point.exists():
            point.mkdir(parents=True)
        target = str(repo / rel)
        args += ["--overlay-src", target]
        if store is None:
            args += ["--tmp-overlay", target]
        else:
            upper, work = store / f"{index}-up", store / f"{index}-work"
            upper.mkdir(parents=True, exist_ok=True)
            work.mkdir(parents=True, exist_ok=True)
            args += ["--overlay", str(upper), str(work), target]
    return args


_LIBC = ctypes.CDLL(None, use_errno=True) if sys.platform == "linux" else None


def _die_with_parent() -> None:
    if _LIBC is not None:
        _LIBC.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


def run_limited(
    cmd: Sequence[str], *, timeout: float, cwd: Path | None = None, input_text: str | None = None, shell: bool = False
) -> subprocess.CompletedProcess[str]:
    """Like `subprocess.run`, but the child dies with us, on timeout and on interrupt; it never keeps editing files.

    Raises `subprocess.TimeoutExpired` with the output so far.
    """
    with tempfile.TemporaryFile("w+", errors="replace") as out, tempfile.TemporaryFile("w+", errors="replace") as err:
        with tempfile.TemporaryFile("w+") as inp:
            inp.write(input_text or "")
            inp.seek(0)
            proc = subprocess.Popen(
                cmd if shell else list(cmd), stdin=inp, stdout=out, stderr=err, cwd=cwd, shell=shell,
                start_new_session=True, preexec_fn=_die_with_parent,
            )
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(), err.read()
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def require_safe_writer(engine: str) -> None:
    """Agents that change files must run in the sandbox. `AGENTMAXXING_UNSAFE=1` is the only way around it."""
    if os.environ.get("AGENTMAXXING_UNSAFE") == "1":
        sys.stderr.write(
            f"WARNING: AGENTMAXXING_UNSAFE=1 set — running '{engine}' writer WITHOUT OS sandbox!\n"
        )
        return
    problem = sandbox_problem() if engine == "antigravity" else f"the sandbox does not support {engine} yet"
    if problem:
        raise SandboxError(
            f"Refusing to run an agent that edits files without the sandbox: {problem}. Use the antigravity engine and "
            "install bubblewrap, or set AGENTMAXXING_UNSAFE=1 to accept the risk."
        )
