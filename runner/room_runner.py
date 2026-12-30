"""Deterministic review and commit-reveal deliberation runner."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import secrets
import subprocess
import sys
from typing import Mapping, Sequence

from orchestrator.discovery import discover_library
from orchestrator.git_exclude import ensure_orchestrator_excluded
from orchestrator.profiles import load_profile
from orchestrator.schema import AgentSpec, EgressPolicy, PermissionTier, SchemaError
from runner.adapters.antigravity_cli import AntigravityCLIAdapter
from runner.adapters.base import RunnerAdapter, SeatRequest, SeatResponse
from runner.adapters.claude_cli import ClaudeCLIAdapter
from runner.adapters.codex_cli import CodexCLIAdapter
from runner.board import CommitRevealBoard
from runner.egress import (
    _parse_diff_git_header,
    enforce_egress_policy,
    filter_paths,
    filter_unified_diff,
    load_orchignore,
    secret_read_paths,
)
from runner.observability import RunnerMetricEntry, append_metric, make_timestamp

MAX_DIFF_BYTES = 64 * 1024
_MAX_OMITTED_LIST_BYTES = 8 * 1024


@dataclass(frozen=True)
class RoomSeat:
    """Resolved runtime participant in a review or deliberation room."""

    name: str
    engine: str
    agent_spec: AgentSpec
    system_prompt: str


@dataclass
class ReviewRunResult:
    """Output of `/orch-review` (parallel read-only reviewers + synthesizer)."""

    room_id: str
    report_path: Path
    diff_blocked_files: list[str] = field(default_factory=list)
    reviewer_responses: list[SeatResponse] = field(default_factory=list)
    synthesis: SeatResponse | None = None
    total_cost_usd: float = 0.0


@dataclass
class RoomRunResult:
    """Output of `/orch-room` (multi-round commit-reveal deliberation)."""

    room_id: str
    decision_path: Path
    rounds_completed: int
    vendors: list[str] = field(default_factory=list)
    responses: list[SeatResponse] = field(default_factory=list)
    synthesis: SeatResponse | None = None
    total_cost_usd: float = 0.0


def compute_repo_diff(
    repo_root: Path,
    *,
    base_ref: str | None = None,
    ignore_patterns: Sequence[str] = (),
) -> tuple[str, list[str]]:
    """Compute git diff externally in the runner and strip `.orchignore` paths.

    T2 reviewers receive the sanitized diff without ever needing shell access.
    """
    if base_ref and base_ref.startswith("-"):
        raise SchemaError(f"Invalid base_ref '{base_ref}': must not start with '-'")
    safe_git = [
        "git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
        "-c", "core.quotepath=false", "-C", str(repo_root),
    ]
    cmd = [*safe_git, "diff", "--no-ext-diff", "--no-textconv", "--end-of-options", base_ref or "HEAD"]
    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode != 0 and base_ref:
        raise SchemaError(f"Invalid base_ref '{base_ref}': {proc.stderr.strip() or f'git diff exited {proc.returncode}'}")
    diff_text = proc.stdout if proc.returncode == 0 else ""
    if proc.returncode != 0 and not base_ref:
        # Before first commit (no HEAD yet): collect both staged and unstaged changes.
        cached = subprocess.run(
            [*safe_git, "diff", "--no-ext-diff", "--no-textconv", "--cached"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        unstaged = subprocess.run(
            [*safe_git, "diff", "--no-ext-diff", "--no-textconv"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        diff_text = (cached.stdout if cached.returncode == 0 else "") + (
            unstaged.stdout if unstaged.returncode == 0 else ""
        )

    # `git diff` omits new files, which are often most of the change.
    untracked = subprocess.run(
        [*safe_git, "ls-files", "-z", "--others", "--exclude-standard", "--", ".", ":!.orchestrator"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    ).stdout.split("\0")
    allowed, blocked = filter_paths([p for p in untracked if p], ignore_patterns)
    kept, blocked_tracked = filter_unified_diff(diff_text, ignore_patterns)
    for rel in allowed:
        kept += subprocess.run(
            [*safe_git, "diff", "--no-ext-diff", "--no-textconv", "--no-index", "--", "/dev/null", rel],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        ).stdout
    return kept, [*blocked_tracked, *blocked]


def _cap_diff_by_bytes(diff_text: str, max_bytes: int = MAX_DIFF_BYTES) -> tuple[str, list[str]]:
    """Keep whole file diff sections up to `max_bytes` UTF-8 bytes; return `(kept, omitted)`."""
    if len(diff_text.encode("utf-8")) <= max_bytes:
        return diff_text, []

    sections: list[str] = []
    cur: list[str] = []
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git ") and cur:
            sections.append("".join(cur))
            cur = [line]
        else:
            cur.append(line)
    if cur:
        sections.append("".join(cur))

    kept: list[str] = []
    omitted: list[str] = []
    used = 0
    for sec in sections:
        size = len(sec.encode("utf-8"))
        if used + size <= max_bytes:
            kept.append(sec)
            used += size
        else:
            first_line = sec.splitlines()[0] if sec else ""
            parsed = _parse_diff_git_header(first_line)
            omitted.append(parsed[-1] if parsed else "(unlabeled diff)")
    return "".join(kept), omitted


def _dedupe_seat_names(seats: list[RoomSeat]) -> list[RoomSeat]:
    counts = Counter(s.name for s in seats)
    if all(c == 1 for c in counts.values()):
        return seats
    used: set[str] = {s.name for s in seats if counts[s.name] == 1}
    out: list[RoomSeat] = []
    for s in seats:
        if counts[s.name] == 1:
            out.append(s)
            continue
        base = f"{s.name}-{s.engine}"
        name = base
        idx = 2
        while name in used:
            name = f"{base}-{idx}"
            idx += 1
        used.add(name)
        out.append(RoomSeat(name=name, engine=s.engine, agent_spec=s.agent_spec, system_prompt=s.system_prompt))
    return out


def run_sandboxed_tests(
    repo_root: Path,
    test_command: Sequence[str],
    *,
    timeout_sec: int = 120,
) -> tuple[int, str]:
    """Run an explicit test command in a stripped environment and return `(rc, tail_output)`."""
    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo_root),
        "LANG": "C.UTF-8",
    }
    proc = subprocess.run(
        list(test_command),
        cwd=str(repo_root),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    combined = (proc.stdout + "\n" + proc.stderr).strip()
    lines = combined.splitlines()
    tail = "\n".join(lines[-80:]) if len(lines) > 80 else combined
    return proc.returncode, tail


def _build_default_adapters() -> dict[str, RunnerAdapter]:
    return {
        "antigravity": AntigravityCLIAdapter(),
        "claude": ClaudeCLIAdapter(),
        "codex": CodexCLIAdapter(),
    }


def _resolve_seats_from_profile(
    library_root: Path,
    profile_name: str,
) -> tuple[EgressPolicy, list[RoomSeat]]:
    catalog = discover_library(library_root, include_examples=False)
    if catalog.errors:
        raise SchemaError("Library errors:\n" + "\n".join(catalog.errors))
    profile = load_profile(library_root, profile_name)
    if not profile.agents:
        raise SchemaError(f"Profile '{profile_name}' has no agents enabled")

    seats: list[RoomSeat] = []
    for entry in profile.agents:
        if entry.name not in catalog.agents:
            raise SchemaError(f"Profile '{profile_name}' references missing agent '{entry.name}'")
        spec = catalog.agents[entry.name]
        composed = list(dict.fromkeys([*spec.skills, *entry.skills]))
        skill_blocks: list[str] = []
        for s_name in composed:
            if s_name not in catalog.skills:
                raise SchemaError(f"Missing skill '{s_name}' referenced by agent '{spec.name}'")
            skill_blocks.append(f"## Preloaded Skill: {s_name}\n\n{catalog.skills[s_name].body.strip()}")
        full_prompt = spec.body.strip()
        if skill_blocks:
            full_prompt += "\n\n" + "\n\n".join(skill_blocks)
        seats.append(
            RoomSeat(
                name=spec.name,
                engine=entry.engine,
                agent_spec=spec,
                system_prompt=full_prompt + "\n",
            )
        )
    return profile.egress_policy, _dedupe_seat_names(seats)


def _resolve_seats_adhoc(
    library_root: Path,
    agent_specs: Sequence[str],
    extra_skills: Sequence[str] = (),
    default_engine: str = "claude",
) -> tuple[EgressPolicy, list[RoomSeat]]:
    """Resolve seats directly from `library/` without requiring a profile or `orch init`."""
    catalog = discover_library(library_root, include_examples=False)
    if catalog.errors:
        raise SchemaError("Library errors:\n" + "\n".join(catalog.errors))
    if not agent_specs:
        raise SchemaError("Provide either --profile <name> or at least one --agent <name[:engine]>")

    extra_skill_blocks: list[str] = []
    for s_name in extra_skills:
        if s_name not in catalog.skills:
            raise SchemaError(f"Skill '{s_name}' not found in library/skills/")
        extra_skill_blocks.append(f"## Requested Skill: {s_name}\n\n{catalog.skills[s_name].body.strip()}")

    seats: list[RoomSeat] = []
    for raw in agent_specs:
        if ":" in raw:
            a_name, engine = raw.split(":", 1)
        else:
            a_name, engine = raw, default_engine
        a_name = a_name.strip()
        engine = engine.strip()
        if a_name not in catalog.agents:
            raise SchemaError(f"Agent '{a_name}' not found in library/agents/")
        spec = catalog.agents[a_name]
        blocks: list[str] = []
        for s_name in spec.skills:
            if s_name not in catalog.skills:
                raise SchemaError(f"Missing skill '{s_name}' referenced by agent '{spec.name}'")
            blocks.append(f"## Preloaded Skill: {s_name}\n\n{catalog.skills[s_name].body.strip()}")
        blocks.extend(extra_skill_blocks)
        full_prompt = spec.body.strip()
        if blocks:
            full_prompt += "\n\n" + "\n\n".join(blocks)
        seats.append(
            RoomSeat(
                name=spec.name,
                engine=engine,
                agent_spec=spec,
                system_prompt=full_prompt + "\n",
            )
        )

    vendors = {s.engine for s in seats}
    policy = EgressPolicy.MULTI_VENDOR if len(vendors) > 1 else EgressPolicy.SINGLE_VENDOR
    return policy, _dedupe_seat_names(seats)


def _invoke_and_log(
    adapter: RunnerAdapter,
    req: SeatRequest,
    repo_root: Path,
    room_id: str,
    mode: str,
) -> SeatResponse:
    resp = adapter.invoke(req)
    append_metric(
        repo_root,
        RunnerMetricEntry(
            timestamp=make_timestamp(),
            room_id=room_id,
            mode=mode,
            seat_name=req.seat_name,
            engine=req.engine,
            permission_tier=req.permission_tier.value,
            duration_ms=resp.duration_ms,
            input_tokens=resp.input_tokens,
            output_tokens=resp.output_tokens,
            cost_usd=resp.cost_usd,
            is_error=resp.is_error,
            error_type=resp.error_type,
            permission_denials=len(resp.permission_denials),
        ),
    )
    return resp


def run_review(
    library_root: Path,
    repo_root: Path,
    profile_name: str | None = None,
    *,
    adhoc_agents: Sequence[str] | None = None,
    adhoc_skills: Sequence[str] = (),
    base_ref: str | None = None,
    test_command: Sequence[str] | None = None,
    synthesizer_name: str | None = None,
    adapters: Mapping[str, RunnerAdapter] | None = None,
    off_repo_base: Path | None = None,
    timeout_sec: int = 300,
    max_cost_usd: float = 2.00,
) -> ReviewRunResult:
    """Default workflow (`/orch-review`): parallel RO reviewers + synthesizer (zero-init capable)."""
    repo_root = repo_root.resolve()
    if profile_name:
        egress_policy, seats = _resolve_seats_from_profile(library_root, profile_name)
    elif adhoc_agents:
        egress_policy, seats = _resolve_seats_adhoc(library_root, adhoc_agents, adhoc_skills)
    else:
        raise SchemaError("Pass either profile_name or adhoc_agents")
    enforce_egress_policy(egress_policy, [s.engine for s in seats])

    ro_seats = [
        s for s in seats
        if s.agent_spec.permission_tier in (PermissionTier.T1, PermissionTier.T2)
        and s.name != synthesizer_name
    ]
    if not ro_seats:
        label = profile_name or ",".join(adhoc_agents or ())
        raise SchemaError(
            f"Selection '{label}' has no T1/T2 read-only reviewer seats for /orch-review"
        )

    synth_seat = next((s for s in seats if s.name == synthesizer_name), None) if synthesizer_name else None
    ignore_patterns = load_orchignore(repo_root)
    denied_read_paths = secret_read_paths(repo_root)
    diff_text, blocked_files = compute_repo_diff(
        repo_root, base_ref=base_ref, ignore_patterns=ignore_patterns
    )
    diff_text, omitted_files = _cap_diff_by_bytes(diff_text)

    omitted_section = ""
    if omitted_files:
        shown: list[str] = []
        shown_bytes = 0
        for p in omitted_files:
            entry_bytes = len(f"- `{p}`\n".encode("utf-8"))
            if shown and shown_bytes + entry_bytes > _MAX_OMITTED_LIST_BYTES:
                break
            shown.append(p)
            shown_bytes += entry_bytes
        extra = len(omitted_files) - len(shown)
        omitted_section = (
            f"\n\n## Omitted Files (diff exceeded {MAX_DIFF_BYTES} bytes — NOT reviewed)\n"
            + "\n".join(f"- `{p}`" for p in shown)
            + (f"\n- ... and {extra} more file(s)" if extra else "")
        )
        print(
            f"WARNING: diff truncated ({len(omitted_files)} file(s) omitted over {MAX_DIFF_BYTES} bytes): "
            + ", ".join(shown)
            + (f" (+{extra} more)" if extra else ""),
            file=sys.stderr,
        )

    test_section = ""
    if test_command:
        rc, tail = run_sandboxed_tests(repo_root, test_command, timeout_sec=timeout_sec)
        test_section = f"\n\n## Runner Test Output (exit={rc})\n```\n{tail}\n```\n"

    ensure_orchestrator_excluded(repo_root)
    room_id = f"review-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    board = CommitRevealBoard(repo_root, room_id, off_repo_base=off_repo_base)
    active_adapters = dict(adapters or _build_default_adapters())

    diff_body = diff_text or ("(diff omitted due to size limit)" if omitted_files else "(no diff)")
    review_prompt = (
        "Review the repository diff below. Cite exact file:line evidence for every claim. "
        "Note: you do not have shell access; rely on Read/Grep/Glob and the runner-computed diff.\n\n"
        f"## Git Diff\n```diff\n{diff_body}\n```{omitted_section}{test_section}"
    )

    per_seat_budget = max(0.01, round(max_cost_usd / max(1, len(ro_seats) + 1), 2))

    def _run_seat(seat: RoomSeat) -> SeatResponse:
        adapter = active_adapters.get(seat.engine)
        if adapter is None:
            return SeatResponse(
                seat_name=seat.name,
                engine=seat.engine,
                content="",
                is_error=True,
                error_type="unsupported_engine",
                error_message=f"No runner adapter registered for '{seat.engine}'",
            )
        # Force T1/T2 read-only tier even if overridden elsewhere
        tier = seat.agent_spec.permission_tier
        req = SeatRequest(
            seat_name=seat.name,
            engine=seat.engine,
            permission_tier=tier,
            system_prompt=seat.system_prompt,
            user_prompt=review_prompt,
            cwd=repo_root,
            timeout_sec=timeout_sec,
            max_budget_usd=per_seat_budget,
            denied_read_paths=denied_read_paths,
        )
        resp = _invoke_and_log(adapter, req, repo_root, room_id, "review")
        board.write_private_draft(
            1,
            seat.name,
            engine=seat.engine,
            msg_type="error" if resp.is_error else "review",
            content=resp.error_message or resp.content if resp.is_error else resp.content,
            is_error=resp.is_error,
        )
        return resp

    with ThreadPoolExecutor(max_workers=min(4, len(ro_seats))) as pool:
        responses = list(pool.map(_run_seat, ro_seats))

    revealed = board.reveal_round(1)
    valid_reviews = [m for m in revealed if not m.is_error and m.content.strip()]

    synthesis_resp: SeatResponse | None = None
    total_cost = sum(r.cost_usd or 0.0 for r in responses)
    if valid_reviews:
        synth_target = synth_seat or ro_seats[0]
        synth_adapter = active_adapters.get(synth_target.engine)
        if synth_adapter is not None:
            compiled_reviews = "\n\n---\n\n".join(
                f"### {m.seat} ({m.engine})\n{m.content}" for m in valid_reviews
            )
            synth_prompt = (
                "Synthesize the independent reviews below into one deduplicated, severity-ranked report.\n"
                "Precedence rule: security and correctness findings strictly override minimalism/YAGNI preferences on conflict.\n\n"
                f"{compiled_reviews}"
            )
            synth_req = SeatRequest(
                seat_name=f"{synth_target.name}-synthesizer",
                engine=synth_target.engine,
                permission_tier=PermissionTier.T1,
                system_prompt=(
                    synth_seat.system_prompt if synth_seat else "You are a ruthless review synthesizer. Deduplicate, rank by severity, and enforce security/correctness precedence."
                ),
                user_prompt=synth_prompt,
                cwd=repo_root,
                timeout_sec=timeout_sec,
                max_budget_usd=per_seat_budget,
                denied_read_paths=denied_read_paths,
            )
            synthesis_resp = _invoke_and_log(synth_adapter, synth_req, repo_root, room_id, "review-synth")
            total_cost += synthesis_resp.cost_usd or 0.0
            board.write_private_draft(
                2,
                synth_req.seat_name,
                engine=synth_req.engine,
                msg_type="error" if synthesis_resp.is_error else "synthesis",
                content=(synthesis_resp.error_message or "") if synthesis_resp.is_error else synthesis_resp.content,
                is_error=synthesis_resp.is_error,
            )
            board.reveal_round(2)

    report_path = board.room_dir / "review-report.md"
    lines = [
        f"# Review Report (`{room_id}`)\n",
        f"- **Profile:** `{profile_name or 'ad-hoc'}`",
        f"- **Blocked by `.orchignore`:** {blocked_files or 'none'}",
    ]
    if omitted_files:
        shown_rpt = ", ".join(omitted_files[:20])
        more_rpt = f" (+{len(omitted_files) - 20} more)" if len(omitted_files) > 20 else ""
        lines.append(f"- **Omitted (diff too large):** {len(omitted_files)} file(s) — {shown_rpt}{more_rpt}")
    lines.extend([
        f"- **Total Runner Cost (USD):** ${total_cost:.4f}\n",
        "## Synthesized Verdict\n",
        (synthesis_resp.content if synthesis_resp and not synthesis_resp.is_error else "(No synthesis generated — inspect individual reviews or errors in board.md)"),
        "\n\n## Seat Status\n",
    ])
    for r in responses:
        status = f"ERROR ({r.error_type})" if r.is_error else f"OK ({r.duration_ms}ms)"
        lines.append(f"- `{r.seat_name}` (`{r.engine}`): {status}")
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return ReviewRunResult(
        room_id=room_id,
        report_path=report_path,
        diff_blocked_files=blocked_files,
        reviewer_responses=responses,
        synthesis=synthesis_resp,
        total_cost_usd=total_cost,
    )


def run_room(
    library_root: Path,
    repo_root: Path,
    profile_name: str | None,
    agenda: str,
    *,
    adhoc_agents: Sequence[str] | None = None,
    adhoc_skills: Sequence[str] = (),
    max_rounds: int = 2,
    timeout_sec: int = 300,
    max_cost_usd: float = 3.00,
    allow_single_vendor: bool = False,
    adapters: Mapping[str, RunnerAdapter] | None = None,
    off_repo_base: Path | None = None,
) -> RoomRunResult:
    """High-stakes deliberation room (`/orch-room`) with commit-reveal and multi-vendor gate."""
    if max_rounds < 1 or max_rounds > 4:
        raise SchemaError(f"max_rounds must be between 1 and 4, got {max_rounds}")

    repo_root = repo_root.resolve()
    if profile_name:
        egress_policy, seats = _resolve_seats_from_profile(library_root, profile_name)
    elif adhoc_agents:
        egress_policy, seats = _resolve_seats_adhoc(library_root, adhoc_agents, adhoc_skills)
    else:
        raise SchemaError("Pass either profile_name or adhoc_agents")
    vendors = enforce_egress_policy(egress_policy, [s.engine for s in seats])

    if len(vendors) < 2 and not allow_single_vendor:
        raise SchemaError(
            f"/orch-room requires >= 2 distinct vendors to avoid single-model theater "
            f"(found {vendors}). Use /orch-review instead, or pass --allow-single-vendor explicitly."
        )

    ensure_orchestrator_excluded(repo_root)
    denied_read_paths = secret_read_paths(repo_root)
    room_id = f"room-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    board = CommitRevealBoard(repo_root, room_id, off_repo_base=off_repo_base)
    (board.room_dir / "agenda.md").write_text(f"# Agenda\n\n{agenda.strip()}\n", encoding="utf-8")

    active_adapters = dict(adapters or _build_default_adapters())
    all_responses: list[SeatResponse] = []
    session_ids: dict[str, str] = {}
    total_cost = 0.0
    rounds_done = 0

    for round_num in range(1, max_rounds + 1):
        if total_cost >= max_cost_usd:
            break
        prior_board = board.read_board()
        board_context = "\n\n".join(
            f"### #{m.seq} {m.seat} ({m.engine}) [{m.msg_type}]\n{m.content}"
            for m in prior_board
            if not m.is_error
        )

        remaining_rounds = max_rounds - round_num + 1
        remaining_calls = remaining_rounds * len(seats) + 1  # +1 for synthesis
        remaining_budget = max(0.0, max_cost_usd - total_cost)
        per_seat_budget = max(0.01, round(remaining_budget / max(1, remaining_calls), 2))
        msg_type = "proposal" if round_num == 1 else ("challenge" if round_num == 2 else "rebuttal")

        def _run_round_seat(seat: RoomSeat) -> SeatResponse:
            adapter = active_adapters.get(seat.engine)
            if adapter is None:
                resp = SeatResponse(
                    seat_name=seat.name,
                    engine=seat.engine,
                    content="",
                    is_error=True,
                    error_type="unsupported_engine",
                    error_message=f"No runner adapter registered for '{seat.engine}'",
                )
            else:
                if round_num == 1:
                    prompt = (
                        f"AGENDA: {agenda}\n\n"
                        "Write your independent Round 1 proposal (Position, Evidence, Trade-offs, Risks). "
                        "You have not seen any other seat's proposal."
                    )
                else:
                    prompt = (
                        f"AGENDA: {agenda}\n\nRevealed prior board:\n{board_context}\n\n"
                        f"Round {round_num}: Steel-man competing proposals, challenge weak claims with concrete evidence, "
                        "address challenges to your earlier position, and state any concessions or dissent."
                    )

                req = SeatRequest(
                    seat_name=seat.name,
                    engine=seat.engine,
                    permission_tier=PermissionTier.T1,
                    system_prompt=seat.system_prompt,
                    user_prompt=prompt,
                    cwd=repo_root,
                    timeout_sec=timeout_sec,
                    max_budget_usd=per_seat_budget,
                    session_id=session_ids.get(seat.name),
                    denied_read_paths=denied_read_paths,
                )
                resp = _invoke_and_log(adapter, req, repo_root, room_id, f"room-r{round_num}")

            board.write_private_draft(
                round_num,
                seat.name,
                engine=seat.engine,
                msg_type="error" if resp.is_error else msg_type,
                content=(resp.error_message or "") if resp.is_error else resp.content,
                is_error=resp.is_error,
            )
            return resp

        with ThreadPoolExecutor(max_workers=min(4, len(seats))) as pool:
            round_resps = list(pool.map(_run_round_seat, seats))

        for r in round_resps:
            all_responses.append(r)
            total_cost += r.cost_usd or 0.0
            if r.session_id:
                session_ids[r.seat_name] = r.session_id

        board.reveal_round(round_num)
        rounds_done = round_num

    # Final synthesis
    final_msgs = [m for m in board.read_board() if not m.is_error and m.content.strip()]
    synthesis_resp: SeatResponse | None = None
    if final_msgs:
        mod = seats[0]
        mod_adapter = active_adapters.get(mod.engine)
        if mod_adapter is not None and total_cost < max_cost_usd:
            transcript = "\n\n---\n\n".join(
                f"### #{m.seq} Round {m.round_num} | {m.seat} ({m.engine})\n{m.content}" for m in final_msgs
            )
            synth_req = SeatRequest(
                seat_name="moderator-synthesis",
                engine=mod.engine,
                permission_tier=PermissionTier.T1,
                system_prompt=(
                    "Synthesize the deliberation. Precedence: security and correctness beat minimalism. "
                    "Preserve legitimate dissent and explain rejected alternatives."
                ),
                user_prompt=(
                    f"AGENDA: {agenda}\n\n{transcript}\n\n"
                    "Produce: Selected Approach, Rejected Alternatives, Unresolved Dissent, and Concrete Next Steps."
                ),
                cwd=repo_root,
                timeout_sec=timeout_sec,
                max_budget_usd=round(max(0.01, max_cost_usd - total_cost), 2),
                denied_read_paths=denied_read_paths,
            )
            synthesis_resp = _invoke_and_log(mod_adapter, synth_req, repo_root, room_id, "room-synth")
            total_cost += synthesis_resp.cost_usd or 0.0

    decisions_dir = repo_root / ".orchestrator" / "decisions"
    decisions_dir.mkdir(parents=True, exist_ok=True)
    decision_path = decisions_dir / f"{room_id}.md"
    decision_path.write_text(
        "\n".join(
            [
                f"# Decision Record (`{room_id}`)\n",
                f"- **Agenda:** {agenda}",
                f"- **Vendors:** {', '.join(vendors)}",
                f"- **Rounds:** {rounds_done}",
                f"- **Total Cost (USD):** ${total_cost:.4f}\n",
                "## Synthesis\n",
                (synthesis_resp.content if synthesis_resp and not synthesis_resp.is_error else "(Synthesis unavailable; inspect board.md)"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    return RoomRunResult(
        room_id=room_id,
        decision_path=decision_path,
        rounds_completed=rounds_done,
        vendors=vendors,
        responses=all_responses,
        synthesis=synthesis_resp,
        total_cost_usd=total_cost,
    )
