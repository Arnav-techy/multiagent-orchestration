"""File-locked persistent message bus and peer registry for multi-terminal subagents."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Sequence

from orchestrator.safety import atomic_write_text
from orchestrator.schema import SchemaError


MENTION_RE = re.compile(r"(?<![\w/])@([a-z][a-z0-9_-]{0,40})")
BUS_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$")
PEER_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,40}$")


def default_bus_root() -> Path:
    """Default bus directory outside any repo (`~/.orchestrator/bus`)."""
    return Path.home() / ".orchestrator" / "bus"


def extract_mentions(text: str) -> list[str]:
    """Extract lowercase @mentions from message body in order, deduplicated."""
    return list(dict.fromkeys(m.group(1).lower() for m in MENTION_RE.finditer(text)))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@dataclass(frozen=True)
class BusMessage:
    """Single message routed across the multi-terminal bus."""

    seq: int
    timestamp: str
    sender: str
    sender_kind: str  # "human" | "agent" | "system"
    engine: str
    channel: str
    msg_type: str  # "task" | "reply" | "question" | "review" | "done" | "error" | "stop"
    body: str
    mentions: tuple[str, ...] = ()
    reply_to: int | None = None
    cost_usd: float = 0.0
    tokens: int = 0
    is_done: bool = False


@dataclass
class PeerEntry:
    """Registered live terminal worker on the bus."""

    name: str
    pid: int
    engine: str
    agent: str | None = None
    channels: list[str] = field(default_factory=lambda: ["main"])
    cwd: str = ""
    status: str = "idle"  # "idle" | "busy" | "offline" | "stopped"
    cursor: int = 0
    session_id: str | None = None
    last_heartbeat: str = field(default_factory=_utc_now)


@dataclass
class BusState:
    """Bus-level deterministic guardrails and counters."""

    bus_id: str
    status: str = "running"  # "running" | "paused" | "stopped"
    pause_reason: str | None = None
    max_messages: int = 30
    max_ping_pong: int = 6
    max_cost_usd: float = 5.0
    max_tokens: int = 150_000
    token_alert_threshold: int = 100_000
    message_count: int = 0
    agent_message_count: int = 0
    total_cost_usd: float = 0.0
    total_tokens: int = 0
    token_alert_emitted: bool = False
    last_pair: list[str] = field(default_factory=list)
    pair_streak: int = 0
    created_at: str = field(default_factory=_utc_now)


def message_matches_peer(
    msg: BusMessage,
    peer_name: str,
    peer_channels: Sequence[str],
    *,
    mentions_only: bool = True,
) -> bool:
    """Determine whether `msg` should wake `peer_name`."""
    if msg.sender == peer_name:
        return False
    if msg.msg_type == "stop":
        return True
    if "all" in msg.mentions or peer_name in msg.mentions:
        return True
    # Prefix addressing: `@dev` wakes `dev-1`, `dev-2`
    for mention in msg.mentions:
        if peer_name.startswith(f"{mention}-"):
            return True
    if not mentions_only and msg.channel in peer_channels:
        return True
    return False


class TerminalBus:
    """File-locked persistent IPC bus allowing independent terminals to collaborate."""

    def __init__(self, bus_id: str, *, bus_root: Path | None = None) -> None:
        if not BUS_ID_RE.match(bus_id):
            raise SchemaError(f"Invalid bus_id '{bus_id}' (use alnum, '-', '_', 1-63 chars)")
        self.bus_id = bus_id
        self.base_root = (bus_root or default_bus_root()).resolve()
        self.bus_dir = self.base_root / bus_id
        self.messages_path = self.bus_dir / "messages.jsonl"
        self.board_md_path = self.bus_dir / "board.md"
        self.registry_path = self.bus_dir / "registry.json"
        self.state_path = self.bus_dir / "state.json"
        self.lock_path = self.bus_dir / ".bus.lock"
        self.bus_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _with_lock(self, fn):
        with self.lock_path.open("a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                return fn()
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def init_state(
        self,
        *,
        max_messages: int = 30,
        max_ping_pong: int = 6,
        max_cost_usd: float = 5.0,
        max_tokens: int = 150_000,
        token_alert_threshold: int = 100_000,
    ) -> BusState:
        """Create or return existing BusState with configured guardrails."""
        def _op() -> BusState:
            if self.state_path.is_file():
                return self._load_state_unlocked()
            state = BusState(
                bus_id=self.bus_id,
                max_messages=max_messages,
                max_ping_pong=max_ping_pong,
                max_cost_usd=max_cost_usd,
                max_tokens=max_tokens,
                token_alert_threshold=token_alert_threshold,
            )
            self._save_state_unlocked(state)
            return state
        return self._with_lock(_op)

    def _load_state_unlocked(self) -> BusState:
        if not self.state_path.is_file():
            state = BusState(bus_id=self.bus_id)
            self._save_state_unlocked(state)
            return state
        return BusState(**json.loads(self.state_path.read_text(encoding="utf-8")))

    def _save_state_unlocked(self, state: BusState) -> None:
        atomic_write_text(self.state_path, json.dumps(asdict(state), indent=2) + "\n")

    def _load_registry_unlocked(self) -> dict[str, PeerEntry]:
        if not self.registry_path.is_file():
            return {}
        raw = json.loads(self.registry_path.read_text(encoding="utf-8"))
        return {name: PeerEntry(**data) for name, data in raw.items()}

    def _save_registry_unlocked(self, reg: dict[str, PeerEntry]) -> None:
        payload = {name: asdict(entry) for name, entry in reg.items()}
        atomic_write_text(self.registry_path, json.dumps(payload, indent=2) + "\n")

    def _read_messages_unlocked(self, since_seq: int = 0) -> list[BusMessage]:
        if not self.messages_path.is_file():
            return []
        msgs: list[BusMessage] = []
        for line in self.messages_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                if not isinstance(raw, dict):
                    continue
                raw["mentions"] = tuple(raw.get("mentions") or ())
                msg = BusMessage(**raw)
            except (json.JSONDecodeError, TypeError, ValueError, KeyError):
                continue
            if msg.seq > since_seq:
                msgs.append(msg)
        return msgs

    def _render_board_unlocked(self, messages: list[BusMessage]) -> None:
        lines = [f"# Terminal Bus `{self.bus_id}`\n"]
        for m in messages:
            tag = " [DONE]" if m.is_done else ""
            to_str = f" -> {', '.join('@' + x for x in m.mentions)}" if m.mentions else ""
            lines.append(
                f"## #{m.seq} [{m.channel}] `{m.sender}` ({m.engine}) [{m.msg_type}]{tag}{to_str}\n"
                f"*{m.timestamp}*\n\n{m.body.strip()}\n"
            )
        atomic_write_text(self.board_md_path, "\n---\n\n".join(lines) + "\n")

    def get_state(self) -> BusState:
        return self._with_lock(self._load_state_unlocked)

    def get_registry(self, *, reap_stale: bool = True) -> dict[str, PeerEntry]:
        def _op() -> dict[str, PeerEntry]:
            reg = self._load_registry_unlocked()
            if reap_stale:
                changed = False
                for entry in reg.values():
                    if entry.status in ("idle", "busy") and not _pid_alive(entry.pid):
                        entry.status = "offline"
                        changed = True
                if changed:
                    self._save_registry_unlocked(reg)
            return reg
        return self._with_lock(_op)

    def register_peer(
        self,
        name: str,
        *,
        pid: int,
        engine: str,
        agent: str | None = None,
        channels: Sequence[str] = ("main",),
        cwd: str = "",
        start_from_head: bool = True,
    ) -> PeerEntry:
        """Register or refresh a terminal worker in `registry.json`."""
        if not PEER_NAME_RE.match(name) or name in ("all", "user", "system"):
            raise SchemaError(f"Invalid peer name '{name}' (lowercase kebab/snake, 2-41 chars, reserved excluded)")

        def _op() -> PeerEntry:
            reg = self._load_registry_unlocked()
            existing = reg.get(name)
            msgs = self._read_messages_unlocked()
            head = msgs[-1].seq if msgs else 0
            same_cwd = existing is not None and existing.cwd == cwd
            same_or_unset_cwd = existing is not None and (not existing.cwd or existing.cwd == cwd)
            was_offline = existing is not None and (
                existing.status in ("offline", "stopped") or not _pid_alive(existing.pid)
            )
            if existing is not None and same_or_unset_cwd and (not start_from_head or was_offline):
                cursor = existing.cursor
            else:
                cursor = head if start_from_head else 0
            entry = PeerEntry(
                name=name,
                pid=pid,
                engine=engine,
                agent=agent,
                channels=list(dict.fromkeys(["main", *channels])),
                cwd=cwd,
                status="idle",
                cursor=cursor,
                session_id=existing.session_id if same_cwd else None,
                last_heartbeat=_utc_now(),
            )
            reg[name] = entry
            self._save_registry_unlocked(reg)
            return entry
        return self._with_lock(_op)

    def update_peer(
        self,
        name: str,
        *,
        status: str | None = None,
        cursor: int | None = None,
        session_id: str | None = None,
    ) -> None:
        def _op() -> None:
            reg = self._load_registry_unlocked()
            entry = reg.get(name)
            if entry is None:
                return
            if status is not None:
                entry.status = status
            if cursor is not None:
                entry.cursor = cursor
            if session_id is not None:
                entry.session_id = session_id
            entry.last_heartbeat = _utc_now()
            self._save_registry_unlocked(reg)
        self._with_lock(_op)

    def read_messages(self, *, since_seq: int = 0) -> list[BusMessage]:
        return self._with_lock(lambda: self._read_messages_unlocked(since_seq))

    def post(
        self,
        sender: str,
        body: str,
        *,
        sender_kind: str = "agent",
        engine: str = "human",
        channel: str = "main",
        msg_type: str = "reply",
        mentions: Sequence[str] | None = None,
        reply_to: int | None = None,
        cost_usd: float = 0.0,
        tokens: int = 0,
        is_done: bool = False,
    ) -> BusMessage:
        """Append a message atomically with deterministic loop, hop, and cost guardrails."""
        def _op() -> BusMessage:
            state = self._load_state_unlocked()

            if sender_kind == "agent" and state.status != "running":
                raise SchemaError(
                    f"Bus '{self.bus_id}' is {state.status} ({state.pause_reason or 'manual stop'}); refusing agent post"
                )

            cost_val = float(cost_usd or 0.0)
            if not math.isfinite(cost_val) or cost_val < 0.0:
                raise SchemaError(f"Invalid cost_usd {cost_usd!r}: must be a finite non-negative number")

            all_msgs = self._read_messages_unlocked()
            next_seq = (all_msgs[-1].seq + 1) if all_msgs else 1
            parsed_mentions = list(dict.fromkeys([*(mentions or ()), *extract_mentions(body)]))

            msg = BusMessage(
                seq=next_seq,
                timestamp=_utc_now(),
                sender=sender,
                sender_kind=sender_kind,
                engine=engine,
                channel=channel,
                msg_type=msg_type,
                body=body.strip(),
                mentions=tuple(parsed_mentions),
                reply_to=reply_to,
                cost_usd=cost_val,
                tokens=max(0, int(tokens or 0)),
                is_done=is_done or ("[done]" in body.lower()),
            )

            with self.messages_path.open("a+b") as mf:
                mf.seek(0, os.SEEK_END)
                if mf.tell() > 0:
                    mf.seek(-1, os.SEEK_END)
                    if mf.read(1) != b"\n":
                        mf.write(b"\n")
                mf.seek(0, os.SEEK_END)
                mf.write((json.dumps(asdict(msg)) + "\n").encode("utf-8"))

            state.message_count += 1
            state.total_cost_usd = round(state.total_cost_usd + msg.cost_usd, 6)
            state.total_tokens += msg.tokens

            if (
                state.token_alert_threshold > 0
                and not state.token_alert_emitted
                and state.total_tokens >= state.token_alert_threshold
            ):
                state.token_alert_emitted = True
                sys.stderr.write(
                    f"[ALERT] Bus '{self.bus_id}' crossed {state.token_alert_threshold:,} tokens "
                    f"(current={state.total_tokens:,}). Check for an infinite loop or a long session.\n"
                )

            if sender_kind == "human":
                # Human intervention resets ping-pong streak cleanly
                state.pair_streak = 0
                state.last_pair = []
                if msg_type == "stop":
                    state.status = "stopped"
                    state.pause_reason = "stopped by human"
            elif sender_kind == "agent":
                state.agent_message_count += 1
                if msg.is_done:
                    state.pair_streak = 0
                    state.last_pair = []
                else:
                    target_agents = [m for m in msg.mentions if m not in ("all", "user", "human", sender)]
                    if len(target_agents) == 1:
                        pair = sorted([sender, target_agents[0]])
                        if pair == state.last_pair:
                            state.pair_streak += 1
                        else:
                            state.last_pair = pair
                            state.pair_streak = 1

                if state.agent_message_count >= state.max_messages:
                    state.status = "paused"
                    state.pause_reason = f"max_messages ({state.max_messages}) reached"
                elif state.max_tokens > 0 and state.total_tokens >= state.max_tokens:
                    state.status = "paused"
                    state.pause_reason = (
                        f"max_tokens ({state.total_tokens:,}/{state.max_tokens:,}) reached — "
                        f"check for an infinite loop or run `agentmaxxing term resume {self.bus_id}`"
                    )
                elif state.total_cost_usd >= state.max_cost_usd:
                    state.status = "paused"
                    state.pause_reason = f"max_cost_usd ({state.max_cost_usd:.2f}) reached"
                elif state.pair_streak >= state.max_ping_pong:
                    state.status = "paused"
                    state.pause_reason = (
                        f"ping-pong loop guard triggered between {state.last_pair} "
                        f"({state.pair_streak} turns)"
                    )

            self._save_state_unlocked(state)
            self._render_board_unlocked([*all_msgs, msg])
            return msg

        return self._with_lock(_op)

    def stop(self, reason: str = "manual stop") -> BusState:
        """Broadcast stop signal and mark bus stopped."""
        msg = self.post(
            "user",
            f"@all [stop] {reason}",
            sender_kind="human",
            engine="human",
            msg_type="stop",
            mentions=("all",),
        )
        assert msg.msg_type == "stop"
        return self.get_state()

    def resume(self) -> BusState:
        """Resume a paused or stopped bus with fresh loop, message, and cost counters."""
        def _op() -> BusState:
            state = self._load_state_unlocked()
            state.status = "running"
            state.pause_reason = None
            state.agent_message_count = 0
            state.total_cost_usd = 0.0
            state.total_tokens = 0
            state.token_alert_emitted = False
            state.pair_streak = 0
            state.last_pair = []
            self._save_state_unlocked(state)
            return state
        return self._with_lock(_op)
