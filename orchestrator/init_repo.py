"""Initialize `.orchestrator/` cleanly inside any target repository."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from orchestrator.git_exclude import add_managed_excludes


DEFAULT_ORCHIGNORE = """# Paths excluded from runner-driven multi-vendor egress (Phases 2-3).
# Note: does NOT bind interactive IDE/CLI sessions launched outside the runner.
.env
.env.*
*.pem
*.key
*secret*
*credential*
"""

SCAFFOLD_SUBDIRS = [
    "memory/inbox",
    "memory/shared",
    "rooms",
    "logs",
]

DEFAULT_GIT_EXCLUDES = [
    ".orchestrator/",
    ".orchignore",
]


def init_target_repo(repo_root: Path) -> dict[str, object]:
    """Create `.orchestrator/` scaffolding and exclude patterns in `repo_root`."""
    repo_root = repo_root.resolve()
    orch_dir = repo_root / ".orchestrator"
    orch_existed = orch_dir.exists()

    created_dirs: list[str] = []
    if not orch_existed:
        orch_dir.mkdir(parents=True, exist_ok=True)
        created_dirs.append(".orchestrator")

    for rel in SCAFFOLD_SUBDIRS:
        target = orch_dir / rel
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            created_dirs.append(f".orchestrator/{rel}")

    created_files: list[str] = []
    created_file_hashes: dict[str, str] = {}
    orchignore_path = repo_root / ".orchignore"
    if not orchignore_path.exists():
        orchignore_path.write_text(DEFAULT_ORCHIGNORE, encoding="utf-8")
        created_files.append(".orchignore")
        created_file_hashes[".orchignore"] = hashlib.sha256(DEFAULT_ORCHIGNORE.encode("utf-8")).hexdigest()

    git_excluded = add_managed_excludes(repo_root, DEFAULT_GIT_EXCLUDES)

    state_path = orch_dir / "init-state.json"
    state = {
        "initialized_at": datetime.now(timezone.utc).isoformat(),
        "orch_existed_before": orch_existed,
        "created_dirs": created_dirs,
        "created_files": created_files,
        "created_file_hashes": created_file_hashes,
        "git_exclude_managed": git_excluded,
    }
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return state
