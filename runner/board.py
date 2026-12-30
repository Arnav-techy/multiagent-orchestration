"""Off-repo commit-reveal staging and file-locked shared room board."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from orchestrator.safety import atomic_write_text, inside
from orchestrator.schema import SchemaError

_SEAT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


@dataclass(frozen=True)
class BoardMessage:
    """Single revealed message on `.orchestrator/rooms/<room-id>/board.jsonl`."""

    seq: int
    timestamp: str
    round_num: int
    seat: str
    engine: str
    msg_type: str  # proposal | review | challenge | rebuttal | synthesis | error
    content: str
    is_error: bool = False


def default_off_repo_root() -> Path:
    """Default off-repo staging root (`~/.orchestrator/runs`)."""
    return Path.home() / ".orchestrator" / "runs"


def repo_slug(repo_root: Path) -> str:
    """Return collision-resistant slug for a repository path."""
    resolved = str(repo_root.resolve())
    short_hash = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:8]
    return f"{repo_root.resolve().name}-{short_hash}"


class CommitRevealBoard:
    """Holds private drafts outside `<repo>` until round close, then reveals atomically."""

    def __init__(
        self,
        repo_root: Path,
        room_id: str,
        *,
        off_repo_base: Path | None = None,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.room_id = room_id
        self.room_dir = self.repo_root / ".orchestrator" / "rooms" / room_id
        self.board_jsonl = self.room_dir / "board.jsonl"
        self.board_md = self.room_dir / "board.md"

        base = (off_repo_base or default_off_repo_root()).resolve()
        self.drafts_dir = base / repo_slug(self.repo_root) / room_id / "drafts"
        self.room_dir.mkdir(parents=True, exist_ok=True)
        self.drafts_dir.mkdir(parents=True, exist_ok=True)

    def write_private_draft(
        self,
        round_num: int,
        seat: str,
        *,
        engine: str,
        msg_type: str,
        content: str,
        is_error: bool = False,
    ) -> Path:
        """Stage a seat's draft outside `<repo>` so peer seats cannot read it mid-round."""
        if not _SEAT_NAME_RE.match(seat) or ".." in seat:
            raise SchemaError(f"Invalid seat name '{seat}'")
        draft_path = inside(self.drafts_dir, f"r{round_num}-{seat}.json")
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "round_num": round_num,
            "seat": seat,
            "engine": engine,
            "msg_type": msg_type,
            "content": content,
            "is_error": is_error,
        }
        atomic_write_text(draft_path, json.dumps(payload, indent=2) + "\n")
        return draft_path

    def read_private_drafts(self, round_num: int) -> list[dict[str, Any]]:
        """Read staged off-repo drafts for `round_num`."""
        drafts: list[dict[str, Any]] = []
        for path in sorted(self.drafts_dir.glob(f"r{round_num}-*.json")):
            drafts.append(json.loads(path.read_text(encoding="utf-8")))
        return drafts

    def reveal_round(self, round_num: int) -> list[BoardMessage]:
        """Publish all off-repo drafts for `round_num` atomically to `board.jsonl` and `board.md`."""
        drafts = self.read_private_drafts(round_num)
        revealed: list[BoardMessage] = []
        lock_path = self.room_dir / ".board.lock"
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                existing = self._read_board_unlocked()
                next_seq = (existing[-1].seq + 1) if existing else 1
                with self.board_jsonl.open("a", encoding="utf-8") as jf:
                    for draft in drafts:
                        msg = BoardMessage(
                            seq=next_seq,
                            timestamp=draft["timestamp"],
                            round_num=draft["round_num"],
                            seat=draft["seat"],
                            engine=draft["engine"],
                            msg_type=draft["msg_type"],
                            content=draft["content"],
                            is_error=bool(draft.get("is_error", False)),
                        )
                        jf.write(json.dumps(asdict(msg)) + "\n")
                        revealed.append(msg)
                        next_seq += 1
                self._render_markdown([*existing, *revealed])
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        return revealed

    def _read_board_unlocked(self, *, since_seq: int = 0) -> list[BoardMessage]:
        if not self.board_jsonl.is_file():
            return []
        messages: list[BoardMessage] = []
        for line in self.board_jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            raw = json.loads(line)
            msg = BoardMessage(**raw)
            if msg.seq > since_seq:
                messages.append(msg)
        return messages

    def read_board(self, *, since_seq: int = 0) -> list[BoardMessage]:
        """Read revealed messages with `seq > since_seq` under a shared board lock."""
        lock_path = self.room_dir / ".board.lock"
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
            try:
                return self._read_board_unlocked(since_seq=since_seq)
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _render_markdown(self, messages: list[BoardMessage]) -> None:
        sections = [f"# Room `{self.room_id}` Transcript\n"]
        for m in messages:
            flag = " [ERROR]" if m.is_error else ""
            sections.append(
                f"## #{m.seq} — Round {m.round_num} | `{m.seat}` (`{m.engine}`) [{m.msg_type}]{flag}\n"
                f"*{m.timestamp}*\n\n{m.content.strip()}\n"
            )
        atomic_write_text(self.board_md, "\n---\n\n".join(sections) + "\n")
