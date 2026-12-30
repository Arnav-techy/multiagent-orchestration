"""Checkpoints and exact undo for a user's repo, kept outside it. Never touches the repo's own `.git`."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
from typing import Iterator

from orchestrator.schema import SchemaError


MAX_IGNORED_BYTES = 50_000_000


def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """Atomically write UTF-8 text via temp file + fsync + os.replace (and dir fsync)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def state_root() -> Path:
    return Path.home() / ".orchestrator"


def _slug(repo: Path) -> str:
    import hashlib

    return f"{repo.name}-{hashlib.sha256(str(repo).encode()).hexdigest()[:10]}"


class Shadow:
    """A private git store that records the files of `tree`, ignoring all git settings and hooks of the repo."""

    def __init__(self, git_dir: Path, tree: Path) -> None:
        self.git_dir, self.tree = git_dir, tree
        if not (git_dir / "HEAD").is_file():
            git_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.git("init", "-q")
        # Exact bytes: no line-ending, filter or LFS conversion. `!diff`: a repo cannot hide its changes from reviewers.
        (git_dir / "info").mkdir(exist_ok=True)
        (git_dir / "info" / "attributes").write_text("* -text -filter -ident -working-tree-encoding !diff\n")

    def git(self, *args: str, check: bool = True, data: bytes | None = None, env: dict | None = None) -> bytes:
        full = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        full.update(
            GIT_DIR=str(self.git_dir), GIT_WORK_TREE=str(self.tree), GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="agentmaxxing", GIT_AUTHOR_EMAIL="agentmaxxing@localhost",
            GIT_COMMITTER_NAME="agentmaxxing", GIT_COMMITTER_EMAIL="agentmaxxing@localhost", **(env or {}),
        )
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false",
             "-c", "gc.auto=0", "-c", "core.quotepath=false", "-c", "advice.addEmbeddedRepo=false", *args],
            cwd=self.tree, env=full, input=data, stdin=None if data is not None else subprocess.DEVNULL,
            capture_output=True, check=False,
        )
        if check and proc.returncode != 0:
            raise SchemaError(f"git {args[0]} failed: {os.fsdecode(proc.stderr).strip()[-500:]}")
        return proc.stdout

    def commit(self, message: str, *, extra: list[str] | None = None) -> str:
        """Record all files that are not git-ignored, plus the ignored paths in `extra`."""
        self.git("add", "-A", ".")
        if extra:
            self.git("add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul", data=b"\0".join(map(os.fsencode, extra)),
                     env={"GIT_LITERAL_PATHSPECS": "1"})
        self.git("commit", "-q", "--allow-empty", "--no-verify", "-m", message)
        return os.fsdecode(self.git("rev-parse", "HEAD")).strip()

    def export(self, target: Path) -> Path:
        """Write exactly the recorded files (nothing ignored or left over) to a new folder."""
        target.mkdir(parents=True)
        self.git("checkout-index", "-a", "-q", f"--prefix={target}/")
        return target

    def changes(self, old: str, new: str) -> list[tuple[str, str]]:
        """Return `(status, path)` pairs between two commits; renames count as delete plus add."""
        parts = self.git("diff", "--name-status", "--no-renames", "-z", old, new).split(b"\0")
        return [(os.fsdecode(parts[i]), os.fsdecode(parts[i + 1])) for i in range(0, len(parts) - 1, 2)]


@dataclass(frozen=True)
class Checkpoint:
    checkpoint_id: str
    created: str
    note: str


def _shadow(repo: Path) -> Shadow:
    repo = repo.resolve()
    if repo == Path.home().resolve() or repo in Path.home().resolve().parents:
        raise SchemaError(f"{repo} is not a project folder")
    shadow = Shadow(state_root() / "checkpoints" / f"{_slug(repo)}.git", repo)
    own = repo / ".git" / "info" / "exclude"  # personal ignore rules
    (shadow.git_dir / "info" / "exclude").write_bytes(own.read_bytes() if own.is_file() else b"")
    return shadow


@contextmanager
def _locked(repo: Path) -> Iterator[None]:
    """Several agents may save a checkpoint of the same repo at once."""
    folder = state_root() / "checkpoints"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / f"{_slug(repo.resolve())}.lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _ignored_secrets(repo: Path) -> list[str]:
    """Ignored files such as `.env` exist only on this machine, so a checkpoint must hold them too."""
    from runner.egress import secret_read_paths

    found = [str(Path(p).relative_to(repo)) for p in secret_read_paths(repo) if Path(p).is_relative_to(repo) and Path(p).is_file()]
    # Files that are tracked although an ignore rule matches them.
    tracked = subprocess.run(["git", "-C", str(repo), "ls-files", "-ci", "--exclude-standard", "-z"], capture_output=True, check=False)
    # Single ignored files (a local database, local settings), but not ignored folders such as node_modules.
    single = subprocess.run(["git", "-C", str(repo), "ls-files", "-oi", "--exclude-standard", "--directory", "-z"], capture_output=True, check=False)
    small = [f for f in map(os.fsdecode, single.stdout.split(b"\0"))
             if f and not f.endswith("/") and (repo / f).is_file() and (repo / f).stat().st_size <= MAX_IGNORED_BYTES]
    return found + small + [f for f in map(os.fsdecode, tracked.stdout.split(b"\0")) if f and (repo / f).is_file()]


def create_checkpoint(repo: Path, note: str = "") -> str:
    """Save every file of `repo` (except ignored build output) and return the checkpoint id."""
    with _locked(repo):
        return _save(repo.resolve(), note, refuse_nested=True)


def _save(repo: Path, note: str, *, refuse_nested: bool = False) -> str:
    shadow = _shadow(repo)
    commit = shadow.commit(note or "checkpoint", extra=_ignored_secrets(repo))
    entries = shadow.git("ls-files", "-s", "-z").split(b"\0")
    nested = [os.fsdecode(e.split(b"\t", 1)[1]) for e in entries if e.startswith(b"160000 ")]
    if nested and refuse_nested:
        raise SchemaError(f"{', '.join(nested[:3])}: a git repo inside this one, which undo cannot restore. Run this inside that folder instead")
    name = f"{datetime.now():%Y%m%d-%H%M%S-%f}-{secrets.token_hex(2)}"
    shadow.git("update-ref", f"refs/checkpoints/{name}", commit)
    return name


def list_checkpoints(repo: Path) -> list[Checkpoint]:
    """Newest first."""
    out = _shadow(repo).git("for-each-ref", "--sort=-refname", "--format=%(refname:lstrip=2)%09%(creatordate:iso)%09%(subject)",
                            "refs/checkpoints")
    return [Checkpoint(*line.split("\t", 2)) for line in out.decode(errors="replace").splitlines()]


def undo_to(repo: Path, checkpoint_id: str | None = None) -> tuple[str, list[tuple[str, str]]]:
    """Put files back as they were at a checkpoint. Saves the current state first, so an undo can be undone."""
    with _locked(repo):
        return _undo(repo.resolve(), checkpoint_id)


def _undo(repo: Path, checkpoint_id: str | None) -> tuple[str, list[tuple[str, str]]]:
    points = list_checkpoints(repo)
    if not points:
        raise SchemaError("There is no checkpoint for this folder")
    target = checkpoint_id or points[0].checkpoint_id
    if target not in {p.checkpoint_id for p in points}:
        raise SchemaError(f"Unknown checkpoint '{target}'")
    shadow = _shadow(repo)
    before = _save(repo, f"before undo to {target}")
    changed = shadow.changes(f"refs/checkpoints/{before}", f"refs/checkpoints/{target}")
    changed = _keep_ignored(shadow, repo, target, changed)
    # Remove first: a file may have to come back where an agent made a folder.
    for status, rel in changed:
        path = repo / rel
        if status == "D" and path.parent.resolve().is_relative_to(repo) and (path.is_file() or path.is_symlink()):
            path.unlink()
            _drop_empty_parents(path.parent, repo)
    restore = [p for s, p in changed if s != "D"]
    if restore:
        shadow.git("checkout", "-q", f"refs/checkpoints/{target}", "--pathspec-from-file=-", "--pathspec-file-nul",
                   data=b"\0".join(map(os.fsencode, restore)), env={"GIT_LITERAL_PATHSPECS": "1"})
    return before, changed


def _keep_ignored(shadow: Shadow, repo: Path, target: str, changed: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Leave files alone that the checkpoint could not hold because they were ignored then (an agent may edit `.gitignore`)."""
    rules = [(s, p) for s, p in changed if Path(p).name == ".gitignore"]
    if not rules:
        return changed
    with tempfile.TemporaryDirectory() as tmp:
        old = Path(tmp) / "tree"
        for rel in os.fsdecode(shadow.git("ls-tree", "-r", "-z", "--name-only", f"refs/checkpoints/{target}")).split("\0"):
            if Path(rel).name == ".gitignore":
                (old / rel).parent.mkdir(parents=True, exist_ok=True)
                (old / rel).write_bytes(shadow.git("cat-file", "blob", f"refs/checkpoints/{target}:{rel}"))
        old.mkdir(exist_ok=True)
        gone = [p for s, p in changed if s == "D"]
        out = subprocess.run(["git", f"--git-dir={shadow.git_dir}", f"--work-tree={old}", "check-ignore", "--no-index", "--stdin", "-z"],
                             cwd=old, input=b"\0".join(map(os.fsencode, gone)), capture_output=True, check=False).stdout
    ignored = {os.fsdecode(p) for p in out.split(b"\0")}
    return [(s, p) for s, p in changed if s != "D" or p not in ignored]


def _drop_empty_parents(folder: Path, repo: Path) -> None:
    while folder != repo and folder.is_relative_to(repo):
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def inside(root: Path, rel: str) -> Path:
    """`root/rel`, refusing any path that leaves `root`, also through a linked folder."""
    path = root / rel
    if Path(rel).is_absolute() or ".." in Path(rel).parts or path.parent.resolve() != root.resolve() / Path(rel).parent:
        raise SchemaError(f"Refusing to use '{rel}': it leads outside the copy")
    return path


def _same_file(a: Path, b: Path) -> bool:
    if a.is_symlink() or b.is_symlink():
        return a.is_symlink() and b.is_symlink() and os.readlink(a) == os.readlink(b)
    if not a.is_file() or not b.is_file():
        return not a.exists() and not b.exists()
    return a.read_bytes() == b.read_bytes()


def apply_changes(repo: Path, original: Path, result: Path, changes: list[tuple[str, str]]) -> None:
    """Copy `changes` from `result` into `repo`, all or nothing.

    Stops before writing anything if a file no longer matches `original`, so your own edits made meanwhile are safe.
    """
    repo = repo.resolve()
    for status, rel in changes:
        target = repo / rel
        parts = Path(rel).parts
        if Path(rel).is_absolute() or ".." in parts or ".git" in parts:
            raise SchemaError(f"Refusing to write '{rel}'")
        if any(parent.is_symlink() for parent in target.parents if parent.is_relative_to(repo) and parent != repo):
            raise SchemaError(f"Refusing to write '{rel}' through a linked folder")
        if not _same_file(target, original / rel):
            raise SchemaError(f"'{rel}' changed in your repo while the agents were working; nothing was applied")
        if status != "D" and ((result / rel).is_symlink() or not (result / rel).is_file()):
            raise SchemaError(f"'{rel}' is not a regular file")
    done: list[tuple[str, str]] = []
    try:
        for status, rel in changes:
            done.append((status, rel))
            target = repo / rel
            if status == "D":
                target.unlink()
                _drop_empty_parents(target.parent, repo)
            else:
                _replace(result / rel, target)
    except BaseException:
        for status, rel in reversed(done):
            try:
                if status == "A":
                    (repo / rel).unlink(missing_ok=True)
                    _drop_empty_parents((repo / rel).parent, repo)
                else:
                    _replace(original / rel, repo / rel)
            except OSError:  # the file that could not be written is still the original; put the others back
                continue
        raise


def _replace(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    try:
        if source.is_symlink():
            temp.symlink_to(os.readlink(source))
        else:
            shutil.copy(source, temp)  # content and executable bit
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
