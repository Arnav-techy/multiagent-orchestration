"""Safe, byte-reversible management of `.git/info/exclude`."""

from __future__ import annotations

from pathlib import Path


BLOCK_START = "# >>> multiagent-orchestration (managed) >>>"
BLOCK_END = "# <<< multiagent-orchestration (managed) <<<"


def find_git_dir(repo_root: Path) -> Path | None:
    """Return the `.git` directory if `repo_root` is a standard git checkout."""
    git_entry = repo_root / ".git"
    if git_entry.is_dir():
        return git_entry
    return None


def add_managed_excludes(repo_root: Path, patterns: list[str]) -> bool:
    """Insert or update the managed block in `.git/info/exclude`.

    Returns True if `.git/info/exclude` exists or was updated inside a git repo.
    """
    git_dir = find_git_dir(repo_root)
    if git_dir is None:
        return False

    exclude_path = git_dir / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    prior = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""

    cleaned = strip_managed_block(prior)
    unique_patterns = list(dict.fromkeys(patterns))
    block = "\n".join([BLOCK_START, *unique_patterns, BLOCK_END]) + "\n"

    if cleaned and not cleaned.endswith("\n"):
        new_content = cleaned + "\n" + block
    else:
        new_content = cleaned + block

    exclude_path.write_text(new_content, encoding="utf-8")
    return True


def ensure_orchestrator_excluded(repo_root: Path) -> None:
    """Keep runtime files out of `git status` without replacing an existing managed block."""
    if ".orchestrator/" not in read_managed_excludes(repo_root):
        add_managed_excludes(repo_root, [".orchestrator/"])


def remove_managed_excludes(repo_root: Path) -> bool:
    """Remove the managed block from `.git/info/exclude`, preserving prior bytes."""
    git_dir = find_git_dir(repo_root)
    if git_dir is None:
        return False

    exclude_path = git_dir / "info" / "exclude"
    if not exclude_path.is_file():
        return False

    prior = exclude_path.read_text(encoding="utf-8")
    if BLOCK_START not in prior:
        return False

    cleaned = strip_managed_block(prior)
    exclude_path.write_text(cleaned, encoding="utf-8")
    return True


def read_managed_excludes(repo_root: Path) -> list[str]:
    """Return patterns currently inside the managed exclude block."""
    git_dir = find_git_dir(repo_root)
    if git_dir is None:
        return []
    exclude_path = git_dir / "info" / "exclude"
    if not exclude_path.is_file():
        return []
    lines = exclude_path.read_text(encoding="utf-8").splitlines()
    inside = False
    found: list[str] = []
    for line in lines:
        if line.strip() == BLOCK_START:
            inside = True
            continue
        if line.strip() == BLOCK_END:
            break
        if inside and line.strip():
            found.append(line.strip())
    return found


def strip_managed_block(text: str) -> str:
    """Remove the managed block from `text` without altering surrounding lines."""
    lines = text.splitlines(keepends=True)
    result: list[str] = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if stripped == BLOCK_START:
            skipping = True
            continue
        if stripped == BLOCK_END:
            skipping = False
            continue
        if not skipping:
            result.append(line)
    return "".join(result)
