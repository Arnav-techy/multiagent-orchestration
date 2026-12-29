"""Runner-scoped metrics and execution logging (JSONL)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path


@dataclass(frozen=True)
class RunnerMetricEntry:
    """Single runner seat invocation telemetry entry."""

    timestamp: str
    room_id: str
    mode: str
    seat_name: str
    engine: str
    permission_tier: str
    duration_ms: int
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    is_error: bool
    error_type: str | None = None
    permission_denials: int = 0


def append_metric(repo_root: Path, entry: RunnerMetricEntry) -> Path:
    """Append a metric line to `<repo>/.orchestrator/logs/runner-metrics.jsonl`."""
    log_path = repo_root / ".orchestrator" / "logs" / "runner-metrics.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(entry)) + "\n")
    return log_path


def make_timestamp() -> str:
    """Return UTC ISO-8601 timestamp."""
    return datetime.now(timezone.utc).isoformat()
