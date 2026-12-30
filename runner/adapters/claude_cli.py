"""Claude Code CLI runner adapter using verified 2.1.x headless flags."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import time

from orchestrator.capability_matrix import CLAUDE_TIER_TOOLS
from orchestrator.schema import PermissionTier
from runner.adapters.base import SeatRequest, SeatResponse
from runner.sandbox import SandboxError, require_safe_writer, run_limited


class ClaudeCLIAdapter:
    """Invokes `claude -p --output-format json` with tier-mapped tool flags and telemetry."""

    def __init__(self, claude_bin: Path | None = None) -> None:
        self.claude_bin = claude_bin or self._resolve_bin()

    @staticmethod
    def _resolve_bin() -> Path | None:
        found = shutil.which("claude")
        if found:
            return Path(found)
        candidate = Path.home() / ".local" / "bin" / "claude"
        return candidate if candidate.exists() else None

    def build_command(self, req: SeatRequest) -> list[str]:
        """Construct the CLI argument list cleanly for `req`."""
        if self.claude_bin is None:
            raise FileNotFoundError("claude binary not found on PATH or ~/.local/bin/claude")

        tools, disallowed, perm_mode = CLAUDE_TIER_TOOLS[req.permission_tier]
        cmd = [
            str(self.claude_bin),
            "-p",
            "--output-format",
            "json",
            "--tools",
            ",".join(tools),
            "--permission-mode",
            perm_mode,
            "--permission-prompts",
            "none",
        ]
        all_disallowed = [
            *disallowed,
            *(f"Read(//{p.lstrip('/')})" for p in req.denied_read_paths),
        ]
        if all_disallowed:
            cmd.extend(["--disallowedTools", ",".join(all_disallowed)])

        if req.isolation == "bare":
            cmd.append("--bare")
        else:
            cmd.extend(["--setting-sources", "", "--disable-slash-commands", "--strict-mcp-config", "--restricted"])

        if req.max_budget_usd is not None:
            cmd.extend(["--max-budget-usd", f"{req.max_budget_usd:.2f}"])

        if req.session_id:
            cmd.extend(["--resume", req.session_id])

        if req.system_prompt.strip():
            cmd.extend(["--append-system-prompt", req.system_prompt.strip()])

        if req.json_schema is not None:
            cmd.extend(["--json-schema", json.dumps(req.json_schema)])

        cmd.append(req.user_prompt)
        return cmd

    def invoke(self, req: SeatRequest) -> SeatResponse:
        """Run Claude Code headless and parse JSON result, usage, and error state."""
        start = time.monotonic()
        try:
            cmd = self.build_command(req)
        except FileNotFoundError as exc:
            return SeatResponse(
                seat_name=req.seat_name,
                engine="claude",
                content="",
                is_error=True,
                error_type="binary_missing",
                error_message=str(exc),
            )

        try:
            if req.permission_tier in (PermissionTier.T3, PermissionTier.T4):
                require_safe_writer("claude")
            proc = run_limited(cmd, timeout=req.timeout_sec, cwd=req.workspace or req.cwd)
        except SandboxError as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            return SeatResponse(
                seat_name=req.seat_name,
                engine="claude",
                content="",
                duration_ms=elapsed,
                is_error=True,
                error_type="sandbox_unavailable",
                error_message=str(exc),
            )
        except subprocess.TimeoutExpired:
            elapsed = int((time.monotonic() - start) * 1000)
            return SeatResponse(
                seat_name=req.seat_name,
                engine="claude",
                content="",
                duration_ms=elapsed,
                is_error=True,
                error_type="timeout",
                error_message=f"Claude CLI timed out after {req.timeout_sec}s",
            )
        except OSError as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            return SeatResponse(
                seat_name=req.seat_name,
                engine="claude",
                content="",
                duration_ms=elapsed,
                is_error=True,
                error_type="os_error",
                error_message=str(exc),
            )

        elapsed = int((time.monotonic() - start) * 1000)
        raw_out = proc.stdout.strip()
        try:
            payload = json.loads(raw_out) if raw_out else {}
        except json.JSONDecodeError:
            return SeatResponse(
                seat_name=req.seat_name,
                engine="claude",
                content=raw_out,
                duration_ms=elapsed,
                is_error=proc.returncode != 0,
                error_type="invalid_json" if proc.returncode != 0 else None,
                error_message=proc.stderr.strip() or None,
            )
        if not isinstance(payload, dict):
            return SeatResponse(
                seat_name=req.seat_name,
                engine="claude",
                content=raw_out,
                duration_ms=elapsed,
                is_error=True,
                error_type="invalid_json",
                error_message="Expected JSON object from claude CLI",
            )

        raw_usage = payload.get("usage")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        is_err = bool(payload.get("is_error")) or proc.returncode != 0
        return SeatResponse(
            seat_name=req.seat_name,
            engine="claude",
            content=str(payload.get("result") or ""),
            session_id=payload.get("session_id"),
            cost_usd=payload.get("total_cost_usd"),
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            duration_ms=int(payload.get("duration_ms") or elapsed),
            is_error=is_err,
            error_type=payload.get("api_error") or payload.get("api_error_type") or (payload.get("subtype") if is_err and payload.get("subtype") != "success" else None) or ("cli_error" if is_err else None),
            error_message=str(payload.get("result") or "; ".join(map(str, payload.get("errors") or ())) or proc.stderr.strip() or "") if is_err else None,
            permission_denials=tuple(payload.get("permission_denials") or ()),
        )
