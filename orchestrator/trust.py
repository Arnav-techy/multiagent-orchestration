"""User-side repository trust levels (`trusted` vs `untrusted`).

Stored solely at `~/.orchestrator/trust.json`, keyed by canonical resolved filesystem path.
Never reads trust from inside a repository, never matches on git remote URLs, and defaults
every unknown path to `untrusted`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile

from orchestrator.safety import state_root


TRUST_LEVELS = ("trusted", "untrusted")


@dataclass(frozen=True)
class TrustRecord:
    path: str
    level: str  # "trusted" | "untrusted"
    reason: str
    root_commit: str | None = None


def trust_store_path() -> Path:
    return state_root() / "trust.json"


def _canonical_path(path: Path) -> Path:
    return path.expanduser().resolve()


def _git_root_commit(repo: Path) -> str | None:
    if not (repo / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--max-parents=0", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        return None
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    return lines[0] if lines else None


def _load_store() -> dict[str, dict]:
    p = trust_store_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_store(data: dict[str, dict]) -> None:
    p = trust_store_path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=".trust-", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, p)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def get_trust(path: Path) -> TrustRecord:
    """Look up trust level by canonical path; returns `untrusted` if unknown or repo replaced."""
    canon = _canonical_path(path)
    key = str(canon)
    entry = _load_store().get(key)
    if not isinstance(entry, dict) or entry.get("level") != "trusted":
        return TrustRecord(path=key, level="untrusted", reason="not explicitly trusted")
    recorded_root = entry.get("root_commit")
    current_root = _git_root_commit(canon)
    if recorded_root and current_root != recorded_root:
        return TrustRecord(
            path=key,
            level="untrusted",
            reason="git root commit changed since path was trusted (path reuse detected)",
            root_commit=current_root,
        )
    return TrustRecord(path=key, level="trusted", reason="explicitly trusted", root_commit=recorded_root)


def set_trust(path: Path, level: str = "trusted") -> TrustRecord:
    """Explicitly trust or untrust a canonical resolved path."""
    if level not in TRUST_LEVELS:
        raise ValueError(f"Invalid trust level '{level}' (expected {TRUST_LEVELS})")
    canon = _canonical_path(path)
    if not canon.is_dir():
        raise ValueError(f"Trust target is not an existing directory: {canon}")
    key = str(canon)
    data = _load_store()
    if level == "untrusted":
        data.pop(key, None)
        _save_store(data)
        return TrustRecord(path=key, level="untrusted", reason="revoked")
    root_commit = _git_root_commit(canon)
    data[key] = {
        "level": "trusted",
        "root_commit": root_commit,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _save_store(data)
    return TrustRecord(path=key, level="trusted", reason="explicitly trusted", root_commit=root_commit)


def list_trusted() -> list[TrustRecord]:
    data = _load_store()
    return [get_trust(Path(k)) for k in sorted(data)]
