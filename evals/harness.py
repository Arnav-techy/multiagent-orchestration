"""Three-arm isolated evaluation runner and per-engine profile promoter."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
from typing import Any, Callable, Sequence

from evals.schema import EvalCase, load_eval_fixtures
from evals.scorer import GateVerdict, ObservedFinding, RunScore, evaluate_gate, score_single_run
from orchestrator.discovery import discover_library
from orchestrator.profiles import load_profile, save_profile
from orchestrator.schema import ItemStatus, SchemaError


FINDING_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "category": {"type": "string"},
                    "message": {"type": "string"},
                    "preserved_guards": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["file", "line", "category"],
            },
        }
    },
    "required": ["findings"],
}

ArmExecutor = Callable[[str, EvalCase, str], list[ObservedFinding]]


def build_arm_prompts(
    case: EvalCase,
    *,
    generic_instruction: str,
    candidate_system_prompt: str,
) -> dict[str, tuple[str, str]]:
    """Build (system_prompt, user_prompt) pairs for the 3 isolated eval arms."""
    user_prompt = (
        f"{case.prompt}\n\n"
        "Respond ONLY with JSON matching the schema (`findings`: [{file, line, category, message, preserved_guards}]).\n\n"
        f"Target artifact:\n```\n{case.code_or_diff}\n```"
    )
    return {
        "bare_vanilla": ("You are a helpful software engineer.", user_prompt),
        "vanilla_generic": (f"You are a helpful software engineer. {generic_instruction}", user_prompt),
        "candidate": (candidate_system_prompt, user_prompt),
    }


def run_three_arm_eval(
    cases: Sequence[EvalCase],
    *,
    candidate_system_prompt: str,
    executor: ArmExecutor,
    generic_instruction: str = "Review carefully for bugs, security risks, and bloat.",
    runs_per_case: int = 5,
    allow_low_n: bool = False,
    min_recall_gain: float = 0.05,
    max_precision_drop: float = 0.05,
) -> GateVerdict:
    """Execute 3 arms across `cases` with `runs_per_case` repetitions and score deterministically."""
    if not cases:
        raise SchemaError("No eval fixture cases found to evaluate")
    if runs_per_case < 5 and not allow_low_n:
        raise SchemaError(
            f"Eval gate requires runs_per_case >= 5 (got {runs_per_case}); pass allow_low_n=True only for smoke runs"
        )

    bare_scores: list[RunScore] = []
    generic_scores: list[RunScore] = []
    cand_scores: list[RunScore] = []

    for case in cases:
        prompts = build_arm_prompts(
            case,
            generic_instruction=generic_instruction,
            candidate_system_prompt=candidate_system_prompt,
        )
        for idx in range(runs_per_case):
            for arm_name, target_list in (
                ("bare_vanilla", bare_scores),
                ("vanilla_generic", generic_scores),
                ("candidate", cand_scores),
            ):
                sys_prompt, _ = prompts[arm_name]
                observed = executor(arm_name, case, sys_prompt)
                target_list.append(
                    score_single_run(case, observed, arm=arm_name, run_index=idx)
                )

    return evaluate_gate(
        bare_scores,
        generic_scores,
        cand_scores,
        min_recall_gain=min_recall_gain,
        max_precision_drop=max_precision_drop,
    )


def promote_in_profile(
    library_root: Path,
    profile_name: str,
    item_name: str,
    *,
    engine: str,
    manual_accept: bool = False,
    verdict: GateVerdict | None = None,
) -> Path:
    """Record per-engine promotion (`active` or `manual-accept`) in a profile after eval or manual approval."""
    profile_path = library_root / "profiles" / f"{profile_name}.yaml"
    profile = load_profile(library_root, profile_name)
    target_status = ItemStatus.MANUAL_ACCEPT if manual_accept else ItemStatus.ACTIVE

    if not manual_accept and (verdict is None or not verdict.passed):
        raise SchemaError(
            f"Cannot promote '{item_name}' to active on '{engine}' without a passing eval verdict (or use --manual-accept for unscorable roles)"
        )

    updated = False
    for entry in [*profile.agents, *profile.skills]:
        if entry.name == item_name:
            entry.engine_status[engine] = target_status.value
            if entry.engine == engine:
                entry.status = target_status
            updated = True

    if not updated:
        raise SchemaError(f"Item '{item_name}' is not listed in profile '{profile_name}'")

    save_profile(profile, profile_path)
    return profile_path


def write_eval_report(report_path: Path, item_name: str, engine: str, verdict: GateVerdict) -> None:
    """Persist structured JSON eval report."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "item": item_name,
        "engine": engine,
        "verdict": {
            "passed": verdict.passed,
            "reason": verdict.reason,
            "bare_vanilla": asdict(verdict.bare_vanilla),
            "vanilla_generic": asdict(verdict.vanilla_generic),
            "candidate": asdict(verdict.candidate),
        },
    }
    report_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
