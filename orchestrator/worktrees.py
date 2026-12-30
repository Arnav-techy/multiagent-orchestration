"""External git worktrees and explicit file ownership manifest for `/orch-squad`."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import fcntl
from fnmatch import fnmatch
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Iterator, Sequence

from orchestrator.git_exclude import ensure_orchestrator_excluded
from orchestrator.safety import atomic_write_text
from orchestrator.schema import SchemaError
from runner.board import repo_slug


_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$")


def _validate_name(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_NAME_RE.match(value) or ".." in value:
        raise SchemaError(f"Invalid {label} '{value}' (use alnum, '-', '_', '.', no '..', 1-63 chars)")
    return value


def default_worktrees_root() -> Path:
    """Default external worktrees directory outside any repository."""
    return Path.home() / ".orchestrator" / "worktrees"


@dataclass
class WorktreeSeat:
    """Single agent's external worktree and disjoint file ownership globs."""

    agent: str
    branch: str
    worktree_path: str
    owned_patterns: list[str]


@dataclass
class OwnershipManifest:
    """Manifest controlling parallel worktree boundaries and merge order."""

    room_id: str
    repo_root: str
    base_branch: str
    merge_order: list[str] = field(default_factory=list)
    seats: dict[str, WorktreeSeat] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> OwnershipManifest:
        raw = json.loads(path.read_text(encoding="utf-8"))
        seats = {k: WorktreeSeat(**v) for k, v in raw.get("seats", {}).items()}
        return cls(
            room_id=raw["room_id"],
            repo_root=raw["repo_root"],
            base_branch=raw["base_branch"],
            merge_order=list(raw.get("merge_order", [])),
            seats=seats,
        )

    def save(self, path: Path) -> None:
        payload = {
            "room_id": self.room_id,
            "repo_root": self.repo_root,
            "base_branch": self.base_branch,
            "merge_order": self.merge_order,
            "seats": {k: asdict(v) for k, v in self.seats.items()},
        }
        atomic_write_text(path, json.dumps(payload, indent=2) + "\n")


def _patterns_overlap(p1: str, p2: str, existing_files: Sequence[str] = ()) -> bool:
    a = p1.removeprefix("./").rstrip("/")
    b = p2.removeprefix("./").rstrip("/")
    if a == b or fnmatch(a, b) or fnmatch(b, a) or a.startswith(b + "/") or b.startswith(a + "/"):
        return True
    if existing_files and any(fnmatch(f, a) and fnmatch(f, b) for f in existing_files):
        return True
    # Under Python fnmatch, `*` crosses `/`, so `src/*.py` and `src/sub/*` both match `src/sub/x.py`.
    if any(c in a for c in ("*", "?", "[")) and any(c in b for c in ("*", "?", "[")):
        pa = re.split(r"[*?\[]", a, maxsplit=1)[0]
        pb = re.split(r"[*?\[]", b, maxsplit=1)[0]
        tail_a = a.rsplit("*", 1)[-1] if "*" in a else ""
        tail_b = b.rsplit("*", 1)[-1] if "*" in b else ""
        sa = tail_a if not any(c in tail_a for c in ("?", "[")) else ""
        sb = tail_b if not any(c in tail_b for c in ("?", "[")) else ""
        if (pa.startswith(pb) or pb.startswith(pa)) and (sa.endswith(sb) or sb.endswith(sa)):
            return True
    return False


def _manifest_path(repo_root: Path, room_id: str) -> Path:
    _validate_name(room_id, "room_id")
    return repo_root.resolve() / ".orchestrator" / "rooms" / room_id / "ownership.json"


@contextmanager
def _manifest_lock(repo_root: Path, room_id: str) -> Iterator[None]:
    """Serialize concurrent manifest reads/updates for the same room."""
    lock_path = _manifest_path(repo_root, room_id).parent / ".ownership.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def add_worktree_seat(
    repo_root: Path,
    room_id: str,
    agent_name: str,
    owned_patterns: Sequence[str],
    *,
    worktrees_base: Path | None = None,
) -> WorktreeSeat:
    """Create an external git worktree under `~/.orchestrator/worktrees/` with ownership check."""
    repo_root = repo_root.resolve()
    _validate_name(room_id, "room_id")
    _validate_name(agent_name, "agent_name")
    if not owned_patterns:
        raise SchemaError("owned_patterns must specify at least one file/dir glob per worktree seat")

    base_dir = (worktrees_base or default_worktrees_root()).resolve()
    # Guard against placing worktrees inside repo_root
    try:
        base_dir.relative_to(repo_root)
        raise SchemaError(f"Worktrees directory {base_dir} must reside OUTSIDE repo {repo_root}")
    except ValueError:
        pass

    ensure_orchestrator_excluded(repo_root)
    mpath = _manifest_path(repo_root, room_id)
    with _manifest_lock(repo_root, room_id):
        if mpath.is_file():
            manifest = OwnershipManifest.load(mpath)
        else:
            base_branch = subprocess.check_output(
                ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
                text=True,
            ).strip()
            if base_branch == "HEAD":
                base_branch = subprocess.check_output(
                    ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
                    text=True,
                ).strip()
            manifest = OwnershipManifest(
                room_id=room_id,
                repo_root=str(repo_root),
                base_branch=base_branch,
            )

        existing_files = subprocess.check_output(
            ["git", "-C", str(repo_root), "ls-files"],
            text=True,
        ).splitlines()
        for existing_name, existing_seat in manifest.seats.items():
            if existing_name == agent_name:
                continue
            for pat_new in owned_patterns:
                for pat_old in existing_seat.owned_patterns:
                    if _patterns_overlap(pat_new, pat_old, existing_files):
                        raise SchemaError(
                            f"Ownership conflict: '{agent_name}' ({pat_new}) overlaps '{existing_name}' ({pat_old})"
                        )

        wt_path = base_dir / repo_slug(repo_root) / room_id / agent_name
        branch = f"orch/{room_id}/{agent_name}"
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        if not wt_path.exists():
            wt_proc = subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "add", "-b", branch, str(wt_path)],
                check=False,
                capture_output=True,
                text=True,
            )
            if wt_proc.returncode != 0:
                raise SchemaError(
                    f"Failed to create worktree '{wt_path}' on branch '{branch}': "
                    f"{wt_proc.stderr.strip() or wt_proc.stdout.strip() or f'exit {wt_proc.returncode}'}"
                )

        seat = WorktreeSeat(
            agent=agent_name,
            branch=branch,
            worktree_path=str(wt_path),
            owned_patterns=list(owned_patterns),
        )
        manifest.seats[agent_name] = seat
        if agent_name not in manifest.merge_order:
            manifest.merge_order.append(agent_name)
        manifest.save(mpath)
        return seat


def _uncommitted(worktree: str) -> list[str]:
    out = subprocess.check_output(["git", "-C", worktree, "status", "--porcelain"], text=True)
    return [line[3:] for line in out.splitlines()]


def verify_worktree_ownership(repo_root: Path, room_id: str, agent_name: str) -> list[str]:
    """Return any files modified in `agent_name`'s worktree that violate declared ownership."""
    _validate_name(room_id, "room_id")
    _validate_name(agent_name, "agent_name")
    mpath = _manifest_path(repo_root, room_id)
    manifest = OwnershipManifest.load(mpath)
    seat = manifest.seats[agent_name]
    # Diff against merge-base so upstream commits on base_branch are not blamed on this agent.
    mb_proc = subprocess.run(
        ["git", "-C", seat.worktree_path, "merge-base", manifest.base_branch, "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    diff_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 and mb_proc.stdout.strip() else manifest.base_branch
    out = subprocess.check_output(
        ["git", "-C", seat.worktree_path, "diff", "--name-only", diff_base],
        text=True,
    )
    untracked = subprocess.check_output(
        ["git", "-C", seat.worktree_path, "ls-files", "--others", "--exclude-standard"],
        text=True,
    )
    changed = [line.strip() for line in (out + "\n" + untracked).splitlines() if line.strip()]
    violations: list[str] = []
    for rel in changed:
        if not any(
            fnmatch(rel, pat.removeprefix("./")) or rel.startswith(pat.removeprefix("./").rstrip("/") + "/")
            for pat in seat.owned_patterns
        ):
            violations.append(rel)
    return violations


def merge_worktrees(repo_root: Path, room_id: str) -> list[str]:
    """Verify ownership and merge worktree branches into base branch in manifest order."""
    repo_root = repo_root.resolve()
    mpath = _manifest_path(repo_root, room_id)
    with _manifest_lock(repo_root, room_id):
        manifest = OwnershipManifest.load(mpath)

        for agent in manifest.merge_order:
            violations = verify_worktree_ownership(repo_root, room_id, agent)
            if violations:
                raise SchemaError(
                    f"Cannot merge '{agent}': edited outside declared ownership -> {violations}"
                )
            # A merge only sees commits, so uncommitted work would be reported as merged and then lost.
            worktree = manifest.seats[agent].worktree_path
            pending = _uncommitted(worktree)
            if pending:
                raise SchemaError(f"Cannot merge '{agent}': commit its work first in {worktree} -> {pending}")

        merged: list[str] = []
        for agent in manifest.merge_order:
            seat = manifest.seats[agent]
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "merge", "--no-ff", "--no-edit", seat.branch],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                subprocess.run(["git", "-C", str(repo_root), "merge", "--abort"], check=False)
                raise SchemaError(
                    f"Merge conflict while integrating '{agent}' ({seat.branch}); aborted cleanly: {proc.stderr.strip()}"
                )
            merged.append(seat.branch)
        return merged


def cleanup_worktrees(
    repo_root: Path,
    room_id: str,
    *,
    force: bool = False,
    worktrees_base: Path | None = None,
) -> list[str]:
    """Remove external worktrees and branches; refuses to discard unmerged work unless `force`."""
    _validate_name(room_id, "room_id")
    repo_root = repo_root.resolve()
    mpath = _manifest_path(repo_root, room_id)
    if not mpath.is_file():
        return []
    with _manifest_lock(repo_root, room_id):
        manifest = OwnershipManifest.load(mpath)
        managed_room_dir = ((worktrees_base or default_worktrees_root()).resolve() / repo_slug(repo_root) / room_id).resolve()

        validated: list[tuple[WorktreeSeat, Path, bool]] = []
        for seat_key, seat in manifest.seats.items():
            _validate_name(seat_key, "agent_name")
            _validate_name(seat.agent, "agent_name")
            if seat.agent != seat_key:
                raise SchemaError(f"Manifest seat key '{seat_key}' does not match agent '{seat.agent}'")
            expected_branch = f"orch/{room_id}/{seat.agent}"
            if seat.branch != expected_branch:
                raise SchemaError(
                    f"Refusing to clean up unexpected branch '{seat.branch}' (expected '{expected_branch}')"
                )
            raw_wt = Path(seat.worktree_path)
            wt_resolved = raw_wt.resolve()
            expected_wt = (managed_room_dir / seat.agent).resolve()
            is_managed = (
                not raw_wt.is_symlink()
                and wt_resolved == expected_wt
                and wt_resolved != managed_room_dir
                and wt_resolved.is_relative_to(managed_room_dir)
            )
            validated.append((seat, wt_resolved, is_managed))

        if not force:
            for seat, wt_resolved, is_managed in validated:
                pending = _uncommitted(str(wt_resolved)) if is_managed and wt_resolved.exists() else []
                branch_exists = subprocess.run(
                    ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{seat.branch}"],
                    check=False,
                    capture_output=True,
                ).returncode == 0
                unmerged: list[str] = []
                if branch_exists:
                    rev_proc = subprocess.run(
                        ["git", "-C", str(repo_root), "rev-list", f"{manifest.base_branch}..{seat.branch}"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if rev_proc.returncode != 0:
                        raise SchemaError(
                            f"Cannot check unmerged commits against '{manifest.base_branch}': "
                            f"{rev_proc.stderr.strip() or f'exit {rev_proc.returncode}'}"
                        )
                    unmerged = rev_proc.stdout.split()
                if pending or unmerged:
                    raise SchemaError(
                        f"Cleanup would discard work by '{seat.agent}' in {seat.worktree_path} "
                        f"({len(pending)} uncommitted file(s), {len(unmerged)} unmerged commit(s)). Merge it, or pass --force"
                    )
        removed: list[str] = []
        for seat, wt_resolved, is_managed in validated:
            # Never touch paths or branches that do not live inside the managed folder for this repo/room.
            if not is_managed:
                continue
            if wt_resolved.exists():
                subprocess.run(
                    ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_resolved)],
                    check=False,
                    capture_output=True,
                )
                if wt_resolved.exists():
                    shutil.rmtree(wt_resolved, ignore_errors=True)
            subprocess.run(
                ["git", "-C", str(repo_root), "branch", "-D", seat.branch],
                check=False,
                capture_output=True,
            )
            removed.append(seat.agent)
        subprocess.run(["git", "-C", str(repo_root), "worktree", "prune"], check=False, capture_output=True)
        return removed
