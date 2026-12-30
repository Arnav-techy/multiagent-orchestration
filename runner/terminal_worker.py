"""Autonomous worker loop that runs inside a terminal and talks via TerminalBus."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Sequence

from orchestrator.discovery import discover_library
from orchestrator.format_out import format_event_line, print_agent_output, thinking_spinner
from orchestrator.memory import sanitize_terminal_text
from orchestrator.schema import PermissionTier, SchemaError
from runner.adapters.antigravity_cli import AntigravityCLIAdapter
from runner.adapters.base import SeatRequest, SeatResponse
from runner.adapters.claude_cli import ClaudeCLIAdapter
from runner.adapters.codex_cli import CodexCLIAdapter
from runner.bus import BusMessage, TerminalBus, message_matches_peer
from runner.sandbox import run_limited


class _StopTurn(BaseException):
    """Raised by signal handlers to abort an in-flight turn immediately."""


PROTOCOL_SUFFIX = """
You are an autonomous worker terminal connected to a shared multi-agent message bus.
- Your peer name is `{peer_name}`.
- To hand off or ask another terminal, mention it directly (e.g. `@verifier check this`).
- Prefix completed task summaries with `[done]` (e.g. `@coordinator [done] ...`).
- Do NOT mention yourself (`@{peer_name}`).
- Omit `@` mentions when no peer action is needed.
"""


def _resolve_system_prompt(
    library_root: Path,
    *,
    peer_name: str,
    agent_name: str | None,
    skill_names: Sequence[str],
    inline_prompt: str | None,
    default_tier: PermissionTier,
) -> tuple[str, PermissionTier]:
    parts: list[str] = []
    tier = default_tier

    if agent_name or skill_names:
        catalog = discover_library(library_root, include_examples=False)
        if catalog.errors:
            raise SchemaError("Library errors:\n" + "\n".join(catalog.errors))
        preloaded: set[str] = set()
        if agent_name:
            if agent_name not in catalog.agents:
                raise SchemaError(f"Agent '{agent_name}' not found in library/agents/")
            spec = catalog.agents[agent_name]
            tier = spec.permission_tier
            parts.append(spec.body.strip())
            for s_name in spec.skills:
                if s_name in catalog.skills:
                    preloaded.add(s_name)
                    parts.append(f"## Preloaded Skill: {s_name}\n\n{catalog.skills[s_name].body.strip()}")
        for s_name in skill_names:
            if s_name in preloaded:
                continue
            if s_name not in catalog.skills:
                raise SchemaError(f"Skill '{s_name}' not found in library/skills/")
            parts.append(f"## Requested Skill: {s_name}\n\n{catalog.skills[s_name].body.strip()}")

    if inline_prompt and inline_prompt.strip():
        parts.append(inline_prompt.strip())

    parts.append(PROTOCOL_SUFFIX.format(peer_name=peer_name).strip())
    return "\n\n".join(parts) + "\n", tier


def _run_cmd_backend(exec_cmd: str, msg: BusMessage, cwd: Path, peer_name: str, timeout_sec: int) -> SeatResponse:
    """Invoke a custom shell command passing message JSON on stdin, reading reply on stdout."""
    start = time.monotonic()
    payload = json.dumps({"peer": peer_name, "message": asdict(msg)})
    try:
        proc = run_limited(exec_cmd, timeout=timeout_sec, cwd=cwd, input_text=payload, shell=True)
    except subprocess.TimeoutExpired:
        return SeatResponse(
            seat_name=peer_name,
            engine="cmd",
            content="",
            duration_ms=int((time.monotonic() - start) * 1000),
            is_error=True,
            error_type="timeout",
            error_message=f"Worker command timed out after {timeout_sec}s",
        )
    elapsed = int((time.monotonic() - start) * 1000)
    if proc.returncode != 0:
        return SeatResponse(
            seat_name=peer_name,
            engine="cmd",
            content=proc.stdout.strip(),
            duration_ms=elapsed,
            is_error=True,
            error_type="cmd_error",
            error_message=proc.stderr.strip() or f"exit {proc.returncode}",
        )
    return SeatResponse(
        seat_name=peer_name,
        engine="cmd",
        content=proc.stdout.strip(),
        duration_ms=elapsed,
    )


def _format_incoming_prompt(msg: BusMessage, peer_name: str, board_tail: list[BusMessage]) -> str:
    context_lines = [
        f"### #{m.seq} `{m.sender}` ({m.engine}) [{m.msg_type}]\n{m.body}"
        for m in board_tail[-8:]
        if m.seq != msg.seq
    ]
    context_block = "\n\n".join(context_lines)
    prefix = f"## Recent Bus Context\n{context_block}\n\n" if context_block else ""
    return (
        f"{prefix}## Incoming Message #{msg.seq} from `{msg.sender}` ({msg.engine}) [{msg.msg_type}]\n"
        f"{msg.body}\n\n"
        f"Respond as `{peer_name}`."
    )


class TerminalWorker:
    """Long-lived terminal worker that listens on a TerminalBus and responds autonomously."""

    def __init__(
        self,
        bus: TerminalBus,
        *,
        name: str,
        engine: str,
        library_root: Path,
        repo_root: Path,
        agent_name: str | None = None,
        skill_names: Sequence[str] = (),
        inline_prompt: str | None = None,
        exec_cmd: str | None = None,
        permission_tier: PermissionTier = PermissionTier.T2,
        channels: Sequence[str] = ("main",),
        mentions_only: bool = True,
        poll_interval: float = 0.25,
        timeout_sec: int | None = None,
        per_turn_budget_usd: float = 0.50,
        output_fn: Callable[[str], None] = print,
    ) -> None:
        if engine not in ("antigravity", "claude", "codex", "cmd", "echo"):
            raise SchemaError(f"Unsupported worker engine '{engine}' (expected antigravity, claude, codex, cmd, echo)")
        if engine == "cmd" and not exec_cmd:
            raise SchemaError("--exec <command> is required when --engine cmd")

        self.bus = bus
        self.name = name
        self.engine = engine
        self.repo_root = repo_root.resolve()
        self.agent_name = agent_name
        self.exec_cmd = exec_cmd
        self.channels = list(dict.fromkeys(["main", *channels]))
        self.mentions_only = mentions_only
        self.poll_interval = poll_interval
        self.per_turn_budget_usd = per_turn_budget_usd
        self.output_fn = output_fn
        self._use_rich = output_fn is print
        self._stop_requested = False
        self._in_turn = False

        self.system_prompt, self.tier = _resolve_system_prompt(
            library_root,
            peer_name=name,
            agent_name=agent_name,
            skill_names=skill_names,
            inline_prompt=inline_prompt,
            default_tier=permission_tier,
        )
        # Agents that edit code and run tests need far longer turns than reviewers.
        writes = self.tier in (PermissionTier.T3, PermissionTier.T4)
        self.timeout_sec = timeout_sec or (900 if writes else 300)
        self._antigravity = AntigravityCLIAdapter() if engine == "antigravity" else None
        self._claude = ClaudeCLIAdapter() if engine == "claude" else None
        self._codex = CodexCLIAdapter() if engine == "codex" else None

    def request_stop(self) -> None:
        self._stop_requested = True

    def _checkpoint_if_writer(self, msg: BusMessage) -> SeatResponse | None:
        if self.tier not in (PermissionTier.T3, PermissionTier.T4):
            return None
        prev_in_turn = self._in_turn
        self._in_turn = False
        try:
            from orchestrator.safety import create_checkpoint

            cp_id = create_checkpoint(self.repo_root, f"{self.name} turn #{msg.seq}")
        except Exception as exc:
            return SeatResponse(
                seat_name=self.name,
                engine=self.engine,
                content="",
                is_error=True,
                error_type="checkpoint_error",
                error_message=f"Failed to create checkpoint: {exc}",
            )
        finally:
            self._in_turn = prev_in_turn
        self.output_fn(
            format_event_line(
                "◆",
                f"{self.name} checkpoint",
                f"{cp_id}  (undo: agentmaxxing undo {cp_id})",
                tone="yellow",
                plain_fallback=f"[{self.name}] checkpoint {cp_id} (restore with: agentmaxxing undo {cp_id})",
            )
            if self._use_rich
            else f"[{self.name}] checkpoint {cp_id} (restore with: agentmaxxing undo {cp_id})"
        )
        if self._stop_requested:
            raise _StopTurn()
        return None

    def _dispatch_turn(self, msg: BusMessage, session_id: str | None) -> SeatResponse:
        if self.engine == "echo":
            return SeatResponse(
                seat_name=self.name,
                engine="echo",
                content=f"[done] ({self.name}) ack #{msg.seq}: {msg.body}",
            )
        if self.engine == "cmd":
            assert self.exec_cmd is not None
            return _run_cmd_backend(self.exec_cmd, msg, self.repo_root, self.name, self.timeout_sec)

        cp_err = self._checkpoint_if_writer(msg)
        if cp_err is not None:
            return cp_err

        from runner.egress import secret_read_paths

        board_tail = self.bus.read_messages(since_seq=max(0, msg.seq - 8))
        user_prompt = _format_incoming_prompt(msg, self.name, board_tail)
        req = SeatRequest(
            seat_name=self.name,
            engine=self.engine,
            permission_tier=self.tier,
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            cwd=self.repo_root,
            timeout_sec=self.timeout_sec,
            max_budget_usd=self.per_turn_budget_usd,
            session_id=session_id,
            denied_read_paths=secret_read_paths(self.repo_root),
        )
        if self.engine == "antigravity":
            assert self._antigravity is not None
            return self._invoke_with_spinner(self._antigravity.invoke, req, msg)
        if self.engine == "claude":
            assert self._claude is not None
            return self._invoke_with_spinner(self._claude.invoke, req, msg)
        assert self._codex is not None
        return self._invoke_with_spinner(self._codex.invoke, req, msg)

    def _invoke_with_spinner(self, invoke_fn: Callable[[SeatRequest], SeatResponse], req: SeatRequest, msg: BusMessage) -> SeatResponse:
        if not self._use_rich:
            return invoke_fn(req)
        with thinking_spinner(f"Running {self.name} ({self.engine}) — #{msg.seq}"):
            return invoke_fn(req)

    def run(self, *, once: bool = False, start_from_head: bool = False) -> int:
        """Register peer, poll bus, wake on matching messages, and reply autonomously."""
        is_main = threading.current_thread() is threading.main_thread()
        prev_handlers: dict[int, Any] = {}
        handled_sigs = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGHUP"):
            handled_sigs.append(signal.SIGHUP)

        def _on_signal(_signum: int, _frame: Any) -> None:
            self.request_stop()
            if self._in_turn:
                self._in_turn = False
                raise _StopTurn()

        if is_main:
            for sig in handled_sigs:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)

        entry = self.bus.register_peer(
            self.name,
            pid=os.getpid(),
            engine=self.engine,
            agent=self.agent_name,
            channels=self.channels,
            cwd=str(self.repo_root),
            start_from_head=start_from_head,
        )
        cursor = entry.cursor
        session_id = entry.session_id
        plain_online = f"[{self.name}] online (bus={self.bus.bus_id}, engine={self.engine}, tier={self.tier.value}, cursor={cursor})"
        self.output_fn(
            format_event_line(
                "●",
                f"{self.name} · {self.engine} · {self.tier.value}",
                f"bus={self.bus.bus_id}, cursor={cursor} (waiting for @{self.name})",
                tone="green",
                plain_fallback=plain_online,
            )
            if self._use_rich
            else plain_online
        )

        try:
            while not self._stop_requested:
                state = self.bus.get_state()
                if state.status == "stopped":
                    self.output_fn(f"[{self.name}] bus stopped: {state.pause_reason}")
                    self.bus.update_peer(self.name, status="stopped", cursor=cursor, session_id=session_id)
                    return 0

                if state.status == "paused":
                    self.bus.update_peer(self.name, status="idle", cursor=cursor, session_id=session_id)
                    time.sleep(self.poll_interval)
                    continue

                incoming = self.bus.read_messages(since_seq=cursor)
                handled = False
                for msg in incoming:
                    if self._stop_requested:
                        return 0
                    cur_state = self.bus.get_state()
                    if cur_state.status == "stopped":
                        self.output_fn(f"[{self.name}] bus stopped: {cur_state.pause_reason}")
                        self.bus.update_peer(self.name, status="stopped", cursor=cursor, session_id=session_id)
                        return 0
                    if cur_state.status == "paused":
                        self.bus.update_peer(self.name, status="idle", cursor=cursor, session_id=session_id)
                        break
                    cursor = msg.seq
                    if msg.msg_type == "stop":
                        # The bus status check above does the stopping; an old stop must not kill a resumed bus.
                        self.bus.update_peer(self.name, cursor=cursor)
                        continue
                    if not message_matches_peer(
                        msg, self.name, self.channels, mentions_only=self.mentions_only
                    ):
                        self.bus.update_peer(self.name, cursor=cursor)
                        continue

                    self.bus.update_peer(self.name, status="busy", cursor=cursor, session_id=session_id)
                    plain_in = f"[{self.name}] <- #{msg.seq} from @{msg.sender}: {msg.body[:120]}"
                    self.output_fn(
                        format_event_line(
                            "←",
                            f"#{msg.seq} from @{msg.sender}",
                            msg.body[:160],
                            tone="cyan",
                            plain_fallback=plain_in,
                        )
                        if self._use_rich
                        else plain_in
                    )

                    stop_ev = threading.Event()
                    turn_done = False
                    turn_lock = threading.Lock()

                    def _watch_stop() -> None:
                        while not stop_ev.wait(0.05):
                            if self._stop_requested or self.bus.get_state().status == "stopped":
                                with turn_lock:
                                    if not turn_done:
                                        os.kill(os.getpid(), signal.SIGTERM)
                                return

                    watcher = threading.Thread(target=_watch_stop, daemon=True) if is_main else None
                    self._in_turn = True
                    try:
                        if watcher is not None:
                            watcher.start()
                        resp = self._dispatch_turn(msg, session_id)
                    except _StopTurn:
                        self._in_turn = False
                        if self.bus.get_state().status == "stopped":
                            self.bus.update_peer(self.name, status="stopped", cursor=cursor, session_id=session_id)
                        return 0
                    finally:
                        with turn_lock:
                            turn_done = True
                            stop_ev.set()
                        self._in_turn = False
                        if watcher is not None:
                            watcher.join(timeout=1.0)
                    if resp.session_id:
                        session_id = resp.session_id

                    try:
                        if resp.is_error:
                            self.bus.post(
                                self.name,
                                f"[error:{resp.error_type}] {resp.error_message}",
                                sender_kind="agent",
                                engine=self.engine,
                                channel=msg.channel,
                                msg_type="error",
                                reply_to=msg.seq,
                                cost_usd=resp.cost_usd or 0.0,
                                tokens=(resp.input_tokens or 0) + (resp.output_tokens or 0),
                            )
                            plain_err = f"[{self.name}] ! error: {resp.error_type}: {resp.error_message}"
                            self.output_fn(
                                format_event_line(
                                    "✖",
                                    f"error ({resp.error_type})",
                                    str(resp.error_message or ""),
                                    tone="red",
                                    plain_fallback=plain_err,
                                )
                                if self._use_rich
                                else plain_err
                            )
                        elif resp.content.strip():
                            posted = self.bus.post(
                                self.name,
                                resp.content,
                                sender_kind="agent",
                                engine=self.engine,
                                channel=msg.channel,
                                msg_type="done" if "[done]" in resp.content.lower() else "reply",
                                reply_to=msg.seq,
                                cost_usd=resp.cost_usd or 0.0,
                                tokens=(resp.input_tokens or 0) + (resp.output_tokens or 0),
                            )
                            if self._use_rich:
                                print_agent_output(resp.content, header=f"{self.name} · {self.engine} · #{posted.seq}")
                            else:
                                self.output_fn(f"[{self.name}] -> #{posted.seq}: {sanitize_terminal_text(posted.body[:120])}")
                    except SchemaError as exc:
                        plain_pause = f"[{self.name}] paused/blocked by bus guardrail: {exc}"
                        self.output_fn(
                            format_event_line(
                                "●",
                                "paused by guardrail",
                                str(exc),
                                tone="yellow",
                                plain_fallback=plain_pause,
                            )
                            if self._use_rich
                            else plain_pause
                        )

                    self.bus.update_peer(self.name, status="idle", cursor=cursor, session_id=session_id)
                    handled = True
                    if once:
                        return 0

                if not handled:
                    self.bus.update_peer(self.name, status="idle", cursor=cursor, session_id=session_id)
                    time.sleep(self.poll_interval)
        finally:
            if is_main:
                for sig, prev in prev_handlers.items():
                    try:
                        signal.signal(sig, prev)
                    except ValueError:
                        pass
            if self.bus.get_state().status != "stopped":
                self.bus.update_peer(self.name, status="offline", cursor=cursor, session_id=session_id)
        return 0
