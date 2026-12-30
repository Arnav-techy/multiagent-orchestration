"""Antigravity (`agy`) headless runner adapter, verified live against agy 1.6.4."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import time

from orchestrator.schema import PermissionTier
from runner.adapters.base import SeatRequest, SeatResponse
from runner.sandbox import SandboxError, require_safe_writer, run_limited, sandbox_problem, sandboxed


# Deny rules, not `--mode plan`: plan mode is silently ignored when slash commands are disabled.
READ_ONLY_SETTINGS = {"permissions": {"deny": ["write_file(*)", "edit_file(*)", "command(*)"]}}


def find_agy_binary() -> Path | None:
    """Locate `agy` on PATH or where the Antigravity app installs it."""
    found = shutil.which("agy")
    if found:
        return Path(found)
    candidate = Path.home() / ".gemini" / "bin" / "agy"
    return candidate if candidate.exists() else None


class AntigravityCLIAdapter:
    """Invokes `agy --print` with tier-mapped permissions and JSON output."""

    def __init__(self, agy_bin: Path | None = None) -> None:
        self.agy_bin = agy_bin or find_agy_binary()

    def build_command(self, req: SeatRequest, *, sandboxed: bool = False) -> list[str]:
        """Construct the `agy` argument list for `req`. Only a sandboxed writer gets every permission."""
        if self.agy_bin is None:
            raise FileNotFoundError("agy not found on PATH or at ~/.gemini/bin/agy; install the Antigravity CLI")

        cmd = [str(self.agy_bin), "--output-format", "json", "--disable-slash-commands"]
        read_deny = [f"read_file({p})" for p in req.denied_read_paths]
        if req.permission_tier in (PermissionTier.T1, PermissionTier.T2):
            deny = [*READ_ONLY_SETTINGS["permissions"]["deny"], *read_deny]
            cmd.extend(["--settings", json.dumps({"permissions": {"deny": deny}})])
        else:
            cmd.extend(["--dangerously-skip-permissions"] if sandboxed else ["--mode", "accept-edits"])
            if read_deny:
                cmd.extend(["--settings", json.dumps({"permissions": {"deny": read_deny}})])
        if req.session_id:
            cmd.extend(["--conversation", req.session_id])
        if req.json_schema is not None:
            cmd.extend(["--json-schema", json.dumps(req.json_schema)])
        # agy has no system-prompt flag, and `-p` needs its prompt attached with `=`.
        cmd.append(f"--print={req.system_prompt.strip()}\n\n{req.user_prompt}")
        return cmd

    def invoke(self, req: SeatRequest) -> SeatResponse:
        """Run `agy` headless; denied tools with no reply count as errors, not success."""
        start = time.monotonic()

        def _response(content: str = "", *, error: tuple[str, str] | None = None, **extra) -> SeatResponse:
            return SeatResponse(
                seat_name=req.seat_name,
                engine="antigravity",
                content=content,
                duration_ms=int((time.monotonic() - start) * 1000),
                is_error=error is not None,
                error_type=error[0] if error else None,
                error_message=error[1] if error else None,
                **extra,
            )

        try:
            writes = req.permission_tier in (PermissionTier.T3, PermissionTier.T4)
            if writes:
                require_safe_writer("antigravity")
            if sandbox_problem() is None:
                cmd = self.build_command(req, sandboxed=True)
                with sandboxed(
                    cmd, req.cwd, workspace=req.workspace, writable=writes, agent=True, engine="antigravity", deps_store=req.deps_store
                ) as wrapped:
                    proc = run_limited(wrapped, timeout=req.timeout_sec)
            else:
                import sys

                prefix = "\r\033[K" if sys.stderr.isatty() else ""
                sys.stderr.write(
                    f"{prefix}WARNING: bubblewrap sandbox unavailable ({sandbox_problem()}); "
                    "running read-only agy WITHOUT OS sandbox!\n"
                )
                proc = run_limited(self.build_command(req), timeout=req.timeout_sec, cwd=req.workspace or req.cwd)
        except SandboxError as exc:
            return _response(error=("sandbox_unavailable", str(exc)))
        except FileNotFoundError as exc:
            return _response(error=("binary_missing", str(exc)))
        except subprocess.TimeoutExpired:
            return _response(error=("timeout", f"agy timed out after {req.timeout_sec}s"))
        except (OSError, ValueError) as exc:  # includes E2BIG when the diff is larger than one argv entry allows
            return _response(error=("os_error", str(exc)))

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"agy exited {proc.returncode}"
            return _response(error=("invalid_output", detail[-2000:]))
        if not isinstance(payload, dict):
            return _response(error=("invalid_output", "Expected JSON object from agy"))

        content = str(payload.get("response") or "").strip()
        raw_denied = payload.get("denied_actions")
        denied = tuple(raw_denied) if isinstance(raw_denied, list) else ()
        error: tuple[str, str] | None = None
        if proc.returncode != 0 or payload.get("status") != "SUCCESS":
            error = ("cli_error", str(payload.get("error") or proc.stderr.strip() or f"agy exited {proc.returncode}"))
            if any(text in error[1].lower() for text in ("not signed in", "authentication failed")):
                error = ("not_signed_in", f"agy: {error[1]}. Sign in once with: agentmaxxing auth antigravity")
        elif not content and denied:
            actions = sorted({str(d.get("action") if isinstance(d, dict) else d) for d in denied})
            names = ", ".join(actions)
            if "read_file" in actions:
                hint = (
                    "agy auto-denies read_file on protected paths (such as .git/*) in headless mode. "
                    "Pass the diff explicitly or use `agentmaxxing review`, and avoid asking the agent to read .git/ files."
                )
            else:
                hint = (
                    "Run this agent inside Antigravity (/orch-squad), or add a narrow rule such as "
                    "command(npm test) to permissions.allow in agy's settings.json."
                )
            error = (
                "permission_denied",
                f"agy stopped because headless mode auto-denied: {names}. {hint}",
            )
        elif not content:
            error = ("empty_response", "agy returned no text")

        raw_usage = payload.get("usage")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        return _response(
            content,
            error=error,
            session_id=payload.get("conversation_id") or None,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            permission_denials=denied,
        )
