"""Schema and loader for deterministic eval benchmark fixtures."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from orchestrator.schema import SchemaError


@dataclass(frozen=True)
class ExpectedFinding:
    """Ground-truth finding expected in a benchmark fixture."""

    file: str
    line_start: int
    line_end: int
    category: str
    description: str


@dataclass(frozen=True)
class EvalCase:
    """Single deterministic evaluation benchmark case."""

    case_id: str
    category: str
    prompt: str
    code_or_diff: str
    expected_findings: tuple[ExpectedFinding, ...]
    anti_regression_must_preserve: tuple[str, ...] = ()
    source_path: Path | None = None

    @classmethod
    def from_file(cls, path: Path) -> EvalCase:
        """Load and validate an eval fixture YAML safely."""
        data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SchemaError(f"{path}: eval fixture must be a YAML mapping")
        for req in ("case_id", "category", "prompt", "code_or_diff", "expected_findings"):
            if req not in data:
                raise SchemaError(f"{path}: missing required eval fixture key '{req}'")

        expected: list[ExpectedFinding] = []
        for idx, item in enumerate(data["expected_findings"] or []):
            if not isinstance(item, dict):
                raise SchemaError(f"{path}: expected_findings[{idx}] must be a mapping")
            expected.append(
                ExpectedFinding(
                    file=str(item["file"]),
                    line_start=int(item["line_start"]),
                    line_end=int(item.get("line_end", item["line_start"])),
                    category=str(item["category"]).strip().lower(),
                    description=str(item.get("description", "")),
                )
            )

        return cls(
            case_id=str(data["case_id"]),
            category=str(data["category"]),
            prompt=str(data["prompt"]),
            code_or_diff=str(data["code_or_diff"]),
            expected_findings=tuple(expected),
            anti_regression_must_preserve=tuple(data.get("anti_regression_must_preserve") or ()),
            source_path=path,
        )


def load_eval_fixtures(fixtures_root: Path, *, category: str | None = None) -> list[EvalCase]:
    """Load all YAML eval cases under `fixtures_root`, optionally filtered by category."""
    cases: list[EvalCase] = []
    for path in sorted(fixtures_root.rglob("*.yaml")):
        case = EvalCase.from_file(path)
        if category is None or case.category == category:
            cases.append(case)
    return cases
