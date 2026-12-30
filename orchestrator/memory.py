"""Inbox-promoted repository memory keeping raw logs separate from curated shared truth."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fcntl
from orchestrator.safety import atomic_write_text
import json
import os
from pathlib import Path
import re
import uuid
from typing import Sequence


_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def sanitize_terminal_text(text: str) -> str:
    """Strip ANSI escape sequences and control characters for safe terminal output."""
    return _CTRL_RE.sub("", _ANSI_RE.sub("", text))


def _sanitize_md_label(text: str) -> str:
    """Neutralise newlines and HTML comment markers in promoted labels."""
    return text.replace("\r", " ").replace("\n", " ").replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def _append_line(path: Path, line_bytes: bytes) -> None:
    with path.open("a+b") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell() > 0:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
        fh.seek(0, os.SEEK_END)
        fh.write(line_bytes)


def _load_rows(inbox: Path) -> list[dict]:
    if not inbox.is_file():
        return []
    rows: list[dict] = []
    for raw in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if not all(k in data for k in ("entry_id", "timestamp", "agent", "content")):
            continue
        rows.append(data)
    return rows


@dataclass(frozen=True)
class MemoryEntry:
    """Single agent-submitted memory note awaiting review before shared promotion."""

    entry_id: str
    timestamp: str
    agent: str
    content: str
    tags: tuple[str, ...] = ()
    promoted: bool = False


def _inbox_path(repo_root: Path) -> Path:
    return repo_root.resolve() / ".orchestrator" / "memory" / "inbox" / "entries.jsonl"


def _raw_log_path(repo_root: Path) -> Path:
    return repo_root.resolve() / ".orchestrator" / "memory" / "logs" / "raw.jsonl"


def _shared_path(repo_root: Path) -> Path:
    return repo_root.resolve() / ".orchestrator" / "memory" / "shared" / "project-context.md"


def append_inbox(
    repo_root: Path,
    agent: str,
    content: str,
    *,
    tags: Sequence[str] = (),
) -> MemoryEntry:
    """Append a memory proposal to `memory/inbox/` and immutable `memory/logs/raw.jsonl`.

    Does NOT modify `memory/shared/project-context.md` directly (prevents unreviewed poisoning).
    """
    repo_root = repo_root.resolve()
    inbox = _inbox_path(repo_root)
    raw_log = _raw_log_path(repo_root)
    inbox.parent.mkdir(parents=True, exist_ok=True)
    raw_log.parent.mkdir(parents=True, exist_ok=True)

    entry = MemoryEntry(
        entry_id=uuid.uuid4().hex[:10],
        timestamp=datetime.now(timezone.utc).isoformat(),
        agent=agent,
        content=content.strip(),
        tags=tuple(tags),
        promoted=False,
    )
    line = (json.dumps(asdict(entry)) + "\n").encode("utf-8")

    lock_file = inbox.parent / ".memory.lock"
    with lock_file.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            _append_line(inbox, line)
            _append_line(raw_log, line)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    return entry


def list_inbox(repo_root: Path, *, only_pending: bool = True) -> list[MemoryEntry]:
    """Return memory entries from `memory/inbox/entries.jsonl`."""
    inbox = _inbox_path(repo_root)
    entries: list[MemoryEntry] = []
    for data in _load_rows(inbox):
        entry = MemoryEntry(
            entry_id=str(data["entry_id"]),
            timestamp=str(data["timestamp"]),
            agent=str(data["agent"]),
            content=str(data["content"]),
            tags=tuple(data.get("tags") or ()),
            promoted=bool(data.get("promoted", False)),
        )
        if not only_pending or not entry.promoted:
            entries.append(entry)
    return entries


def promote_entries(
    repo_root: Path,
    entry_ids: Sequence[str],
    *,
    curator: str = "human",
) -> list[MemoryEntry]:
    """Promote explicitly approved inbox entry IDs into `memory/shared/project-context.md`."""
    repo_root = repo_root.resolve()
    inbox = _inbox_path(repo_root)
    shared = _shared_path(repo_root)
    if not inbox.is_file():
        return []

    target_ids = set(entry_ids)
    promoted: list[MemoryEntry] = []
    lock_file = inbox.parent / ".memory.lock"

    with lock_file.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            rows = _load_rows(inbox)
            for row in rows:
                if row["entry_id"] in target_ids and not row.get("promoted", False):
                    row["promoted"] = True
                    promoted.append(
                        MemoryEntry(
                            entry_id=str(row["entry_id"]),
                            timestamp=str(row["timestamp"]),
                            agent=str(row["agent"]),
                            content=str(row["content"]),
                            tags=tuple(row.get("tags") or ()),
                            promoted=True,
                        )
                    )

            if promoted:
                atomic_write_text(inbox, "".join(json.dumps(r) + "\n" for r in rows))
                shared.parent.mkdir(parents=True, exist_ok=True)
                if not shared.is_file():
                    shared.write_text("# Shared Project Context (Curated)\n\n", encoding="utf-8")
                safe_curator = _sanitize_md_label(curator)
                with shared.open("a", encoding="utf-8") as sf:
                    for item in promoted:
                        safe_id = _sanitize_md_label(item.entry_id)
                        safe_agent = _sanitize_md_label(item.agent)
                        sf.write(
                            f"<!-- entry:{safe_id} promoted_by:{safe_curator} -->\n"
                            f"- **[{item.timestamp}] {safe_agent}**: {item.content}\n\n"
                        )
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    return promoted


def read_shared_memory(repo_root: Path) -> str:
    """Read curated `memory/shared/project-context.md`."""
    shared = _shared_path(repo_root)
    return shared.read_text(encoding="utf-8") if shared.is_file() else ""
