"""OpenAI Codex CLI runner adapter (activates once `codex` is installed on host)."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import time

from orchestrator.schema import PermissionTier
from runner.adapters.base import SeatRequest, SeatResponse
from runner.sandbox import SandboxError, require_safe_writer, run_limited


class CodexCLIAdapter:
    """Invokes `codex exec` cleanly, reporting actionable install error if missing.

    Note: Codex CLI has no per-path read-deny rule, so `SeatRequest.denied_read_paths`
    cannot be enforced by this adapter.
    """

    def __init__(self, codex_bin: Path | None = None) -> None:
        self.codex_bin = codex_bin or self._resolve_bin()

    @staticmethod
    def _resolve_bin() -> Path | None:
        found = shutil.which("codex")
        return Path(found) if found else None

    def build_command(self, req: SeatRequest) -> list[str]:
        """Construct non-interactive `codex exec` command matching permission tier."""
        if self.codex_bin is None:
            raise FileNotFoundError(
                "codex CLI not installed on host; install with `npm install -g @openai/codex`"
            )

        sandbox_mode = (
            "read-only"
            if req.permission_tier in (PermissionTier.T1, PermissionTier.T2)
            else "workspace-write"
        )
        prompt = f"{req.system_prompt.strip()}\n\n{req.user_prompt}".strip()
        return [
            str(self.codex_bin),
            "exec",
            "--sandbox",
            sandbox_mode,
            "--cd",
            str(req.cwd),
            prompt,
        ]

    def invoke(self, req: SeatRequest) -> SeatResponse:
        """Execute `codex exec` or return clean binary_missing / timeout response."""
        start = time.monotonic()
        try:
            cmd = self.build_command(req)
        except FileNotFoundError as exc:
            return SeatResponse(
                seat_name=req.seat_name,
                engine="codex",
                content="",
                is_error=True,
                error_type="binary_missing",
                error_message=str(exc),
            )

        try:
            if req.permission_tier in (PermissionTier.T3, PermissionTier.T4):
                require_safe_writer("codex")
            proc = run_limited(cmd, timeout=req.timeout_sec, cwd=req.workspace or req.cwd)
        except SandboxError as exc:
            return SeatResponse(
                seat_name=req.seat_name,
                engine="codex",
                content="",
                duration_ms=int((time.monotonic() - start) * 1000),
                is_error=True,
                error_type="sandbox_unavailable",
                error_message=str(exc),
            )
        except subprocess.TimeoutExpired:
            return SeatResponse(
                seat_name=req.seat_name,
                engine="codex",
                content="",
                duration_ms=int((time.monotonic() - start) * 1000),
                is_error=True,
                error_type="timeout",
                error_message=f"Codex CLI timed out after {req.timeout_sec}s",
            )
        except OSError as exc:
            return SeatResponse(
                seat_name=req.seat_name,
                engine="codex",
                content="",
                duration_ms=int((time.monotonic() - start) * 1000),
                is_error=True,
                error_type="os_error",
                error_message=str(exc),
            )

        elapsed = int((time.monotonic() - start) * 1000)
        if proc.returncode != 0:
            return SeatResponse(
                seat_name=req.seat_name,
                engine="codex",
                content=proc.stdout.strip(),
                duration_ms=elapsed,
                is_error=True,
                error_type="cli_error",
                error_message=proc.stderr.strip() or f"codex exited {proc.returncode}",
            )
        return SeatResponse(
            seat_name=req.seat_name,
            engine="codex",
            content=proc.stdout.strip(),
            duration_ms=elapsed,
        )
