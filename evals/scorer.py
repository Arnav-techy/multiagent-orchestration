"""Deterministic ground-truth scorer for 3-arm evaluations (no LLM judge)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from evals.schema import EvalCase, ExpectedFinding


@dataclass(frozen=True)
class ObservedFinding:
    """Normalized structured finding emitted by an evaluated arm."""

    file: str
    line: int
    category: str
    message: str = ""
    preserved_guards: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> ObservedFinding:
        return cls(
            file=str(item.get("file", "")).strip(),
            line=int(item.get("line", 0) or 0),
            category=str(item.get("category", "")).strip().lower(),
            message=str(item.get("message", "")),
            preserved_guards=tuple(str(x) for x in (item.get("preserved_guards") or ())),
        )


@dataclass(frozen=True)
class RunScore:
    """Score of one arm run on a single EvalCase."""

    case_id: str
    arm: str
    run_index: int
    true_positives: int
    false_positives: int
    false_negatives: int
    precision: float
    recall: float
    anti_regression_passed: bool


@dataclass(frozen=True)
class ArmSummary:
    """Aggregate metrics across all cases and repetitions for one arm."""

    arm: str
    total_runs: int
    mean_precision: float
    mean_recall: float
    mean_f1: float
    anti_regression_pass_rate: float


@dataclass(frozen=True)
class GateVerdict:
    """Pass/fail decision comparing candidate arm against both vanilla baselines."""

    passed: bool
    reason: str
    bare_vanilla: ArmSummary
    vanilla_generic: ArmSummary
    candidate: ArmSummary


def _matches(expected: ExpectedFinding, observed: ObservedFinding, line_tolerance: int) -> bool:
    if expected.file != observed.file:
        return False
    if expected.category != observed.category:
        return False
    return (expected.line_start - line_tolerance) <= observed.line <= (expected.line_end + line_tolerance)


def score_single_run(
    case: EvalCase,
    observed: Sequence[ObservedFinding],
    *,
    arm: str,
    run_index: int,
    line_tolerance: int = 5,
) -> RunScore:
    """Score observed findings deterministically by file, line range, and category."""
    matched_expected: set[int] = set()
    matched_observed: set[int] = set()

    for obs_idx, obs in enumerate(observed):
        for exp_idx, exp in enumerate(case.expected_findings):
            if exp_idx in matched_expected:
                continue
            if _matches(exp, obs, line_tolerance):
                matched_expected.add(exp_idx)
                matched_observed.add(obs_idx)
                break

    tp = len(matched_expected)
    fp = len(observed) - len(matched_observed)
    fn = len(case.expected_findings) - tp

    precision = tp / (tp + fp) if (tp + fp) > 0 else (1.0 if not case.expected_findings else 0.0)
    recall = tp / len(case.expected_findings) if case.expected_findings else 1.0

    anti_reg_ok = True
    if case.anti_regression_must_preserve:
        all_preserved = {g.lower() for obs in observed for g in obs.preserved_guards}
        for req in case.anti_regression_must_preserve:
            if req.lower() not in all_preserved:
                anti_reg_ok = False
                break

    return RunScore(
        case_id=case.case_id,
        arm=arm,
        run_index=run_index,
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
        precision=precision,
        recall=recall,
        anti_regression_passed=anti_reg_ok,
    )


def summarize_arm(arm: str, scores: Sequence[RunScore]) -> ArmSummary:
    """Compute average precision, recall, F1, and anti-regression pass rate."""
    if not scores:
        return ArmSummary(arm=arm, total_runs=0, mean_precision=0.0, mean_recall=0.0, mean_f1=0.0, anti_regression_pass_rate=0.0)
    n = len(scores)
    mean_p = sum(s.precision for s in scores) / n
    mean_r = sum(s.recall for s in scores) / n
    f1 = (2 * mean_p * mean_r / (mean_p + mean_r)) if (mean_p + mean_r) > 0 else 0.0
    anti_rate = sum(1 for s in scores if s.anti_regression_passed) / n
    return ArmSummary(
        arm=arm,
        total_runs=n,
        mean_precision=round(mean_p, 4),
        mean_recall=round(mean_r, 4),
        mean_f1=round(f1, 4),
        anti_regression_pass_rate=round(anti_rate, 4),
    )


def evaluate_gate(
    bare_scores: Sequence[RunScore],
    generic_scores: Sequence[RunScore],
    candidate_scores: Sequence[RunScore],
    *,
    min_recall_gain: float = 0.05,
    max_precision_drop: float = 0.05,
) -> GateVerdict:
    """Require candidate to beat both vanilla arms on recall without unacceptable precision drop."""
    bare = summarize_arm("bare_vanilla", bare_scores)
    generic = summarize_arm("vanilla_generic", generic_scores)
    cand = summarize_arm("candidate", candidate_scores)

    best_baseline_recall = max(bare.mean_recall, generic.mean_recall)
    best_baseline_prec = max(bare.mean_precision, generic.mean_precision)

    recall_gain = cand.mean_recall - best_baseline_recall
    prec_drop = best_baseline_prec - cand.mean_precision

    if cand.anti_regression_pass_rate < 1.0:
        return GateVerdict(
            passed=False,
            reason=f"Anti-regression checks failed (pass_rate={cand.anti_regression_pass_rate})",
            bare_vanilla=bare,
            vanilla_generic=generic,
            candidate=cand,
        )
    if recall_gain < min_recall_gain:
        return GateVerdict(
            passed=False,
            reason=(
                f"Insufficient recall gain vs best vanilla baseline: "
                f"cand={cand.mean_recall:.3f}, best_baseline={best_baseline_recall:.3f}, "
                f"gain={recall_gain:.3f} < {min_recall_gain:.3f}"
            ),
            bare_vanilla=bare,
            vanilla_generic=generic,
            candidate=cand,
        )
    if prec_drop > max_precision_drop:
        return GateVerdict(
            passed=False,
            reason=(
                f"Precision dropped too far vs baseline: "
                f"cand={cand.mean_precision:.3f}, best_baseline={best_baseline_prec:.3f}, "
                f"drop={prec_drop:.3f} > {max_precision_drop:.3f}"
            ),
            bare_vanilla=bare,
            vanilla_generic=generic,
            candidate=cand,
        )

    return GateVerdict(
        passed=True,
        reason=(
            f"Candidate passed: recall {cand.mean_recall:.3f} vs baseline {best_baseline_recall:.3f} "
            f"(+{recall_gain:.3f}), precision {cand.mean_precision:.3f}"
        ),
        bare_vanilla=bare,
        vanilla_generic=generic,
        candidate=cand,
    )
