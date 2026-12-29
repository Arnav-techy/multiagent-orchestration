"""Base adapter protocol and request/response structures for CLI execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from orchestrator.schema import PermissionTier


@dataclass(frozen=True)
class SeatRequest:
    """Parameters for a single runner-driven seat invocation."""

    seat_name: str
    engine: str
    permission_tier: PermissionTier
    system_prompt: str
    user_prompt: str
    cwd: Path
    timeout_sec: int = 120
    max_budget_usd: float | None = 0.50
    session_id: str | None = None
    json_schema: dict[str, Any] | None = None
    isolation: str = "setting-sources"  # "setting-sources" | "bare"
    denied_read_paths: tuple[str, ...] = ()
    workspace: Path | None = None  # edit this copy instead of `cwd`; it appears at the path of `cwd`
    deps_store: Path | None = None


@dataclass(frozen=True)
class SeatResponse:
    """Normalized execution output and telemetry from a CLI seat."""

    seat_name: str
    engine: str
    content: str
    session_id: str | None = None
    cost_usd: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0
    is_error: bool = False
    error_type: str | None = None
    error_message: str | None = None
    permission_denials: tuple[Any, ...] = field(default_factory=tuple)


class RunnerAdapter(Protocol):
    """Protocol implemented by each engine CLI adapter."""

    def invoke(self, request: SeatRequest) -> SeatResponse:
        """Execute `request` and return a normalized SeatResponse."""
        ...
