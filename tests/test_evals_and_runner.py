"""Tests for 3-arm evals, egress/.orchignore, commit-reveal rooms, worktrees, and inbox memory."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from evals.harness import promote_in_profile, run_three_arm_eval
from evals.schema import load_eval_fixtures
from evals.scorer import ObservedFinding
from orchestrator.init_repo import init_target_repo
from orchestrator.memory import append_inbox, list_inbox, promote_entries, read_shared_memory
from orchestrator.profiles import enable_in_profile, load_profile
from orchestrator.schema import EgressPolicy, ItemStatus, PermissionTier, SchemaError
from orchestrator.worktrees import (
    add_worktree_seat,
    cleanup_worktrees,
    merge_worktrees,
    verify_worktree_ownership,
)
from runner.adapters.base import SeatRequest, SeatResponse
from runner.board import CommitRevealBoard
from runner.egress import enforce_egress_policy, filter_unified_diff, load_orchignore
from runner.room_runner import run_review, run_room


class FakeAdapter:
    """Deterministic test adapter simulating reviewer/room responses and tracking calls."""

    def __init__(self, engine: str, fail_seats: set[str] | None = None) -> None:
        self.engine = engine
        self.fail_seats = fail_seats or set()
        self.requests: list[SeatRequest] = []

    def invoke(self, request: SeatRequest) -> SeatResponse:
        self.requests.append(request)
        if request.seat_name in self.fail_seats:
            return SeatResponse(
                seat_name=request.seat_name,
                engine=self.engine,
                content="",
                is_error=True,
                error_type="usage_limit_reached",
                error_message="429 quota hit",
                cost_usd=0.0,
            )
        return SeatResponse(
            seat_name=request.seat_name,
            engine=self.engine,
            content=f"[{self.engine}:{request.seat_name}] Verified finding with file:line evidence.",
            session_id=f"sess-{request.seat_name}",
            cost_usd=0.05,
            input_tokens=100,
            output_tokens=40,
            duration_ms=50,
        )


def _seed_two_engine_library(lib: Path) -> None:
    (lib / "library" / "agents" / "review").mkdir(parents=True, exist_ok=True)
    for name, tier in (("rev-a", "T2"), ("rev-b", "T1"), ("synth", "T1")):
        (lib / "library" / "agents" / "review" / f"{name}.md").write_text(
            f"---\nname: {name}\nversion: 0.1.0\ndescription: {name}\npermission_tier: {tier}\nstatus: library\n---\n\nInspect carefully.\n",
            encoding="utf-8",
        )


class EvalsAndRunnerTests(unittest.TestCase):
    def test_v0_eval_fixtures_and_three_arm_gate(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        cases = load_eval_fixtures(repo_root / "evals" / "fixtures")
        self.assertEqual(len(cases), 15)

        def fake_exec(arm: str, case, _prompt: str) -> list[ObservedFinding]:
            if arm == "candidate":
                exp = case.expected_findings[0]
                return [
                    ObservedFinding(
                        file=exp.file,
                        line=exp.line_start,
                        category=exp.category,
                        preserved_guards=case.anti_regression_must_preserve,
                    )
                ]
            return []

        verdict = run_three_arm_eval(cases[:3], candidate_system_prompt="Candidate", executor=fake_exec, runs_per_case=5)
        self.assertTrue(verdict.passed)
        self.assertEqual(verdict.candidate.mean_recall, 1.0)

        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            _seed_two_engine_library(lib)
            enable_in_profile(lib, "p1", "rev-a", status=ItemStatus.CANDIDATE, engine="claude")
            with self.assertRaises(SchemaError):
                promote_in_profile(lib, "p1", "rev-a", engine="claude", verdict=None)

            promote_in_profile(lib, "p1", "rev-a", engine="claude", verdict=verdict)
            prof = load_profile(lib, "p1")
            self.assertEqual(prof.agents[0].engine_status["claude"], "active")
            self.assertEqual(prof.agents[0].status, ItemStatus.ACTIVE)

    def test_egress_orchignore_and_off_repo_commit_reveal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            off_repo = base / "off_repo"
            repo.mkdir()
            init_target_repo(repo)
            patterns = load_orchignore(repo)

            sample_diff = (
                "diff --git a/.env b/.env\n--- a/.env\n+++ b/.env\n+SECRET=123\n"
                "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n+x = 1\n"
            )
            filtered, blocked = filter_unified_diff(sample_diff, patterns)
            self.assertEqual(blocked, [".env"])
            self.assertNotIn("SECRET=123", filtered)
            self.assertIn("x = 1", filtered)

            with self.assertRaises(SchemaError):
                enforce_egress_policy(EgressPolicy.SINGLE_VENDOR, ["claude", "codex"])

            board = CommitRevealBoard(repo, "room-1", off_repo_base=off_repo)
            draft_path = board.write_private_draft(1, "seat-a", engine="claude", msg_type="proposal", content="Secret R1")
            # Draft lives OUTSIDE repo until reveal
            with self.assertRaises(ValueError):
                draft_path.resolve().relative_to(repo.resolve())
            self.assertEqual(board.read_board(), [])

            revealed = board.reveal_round(1)
            self.assertEqual(len(revealed), 1)
            self.assertEqual(board.read_board()[0].content, "Secret R1")

    def test_review_room_multivendor_gate_and_partial_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            repo = base / "repo"
            off_repo = base / "off_repo"
            repo.mkdir()
            _seed_two_engine_library(lib)

            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")

            init_target_repo(repo)
            enable_in_profile(lib, "single", "rev-a", status=ItemStatus.ACTIVE, engine="claude")
            enable_in_profile(lib, "single", "synth", status=ItemStatus.ACTIVE, engine="claude")

            # Room refuses < 2 vendors unless allow_single_vendor=True
            with self.assertRaises(SchemaError):
                run_room(lib, repo, "single", "Test agenda")

            # Review succeeds with 1 vendor and injects external diff to T1/T2 seats
            claude_mock = FakeAdapter("claude", fail_seats={"rev-b"})
            rev_res = run_review(
                lib,
                repo,
                "single",
                synthesizer_name="synth",
                adapters={"claude": claude_mock},
                off_repo_base=off_repo,
            )
            self.assertTrue(rev_res.report_path.is_file())
            self.assertIn("x = 2", claude_mock.requests[0].user_prompt)

            # Multi-vendor room with 1 failing seat completes and resumes session on surviving seat
            enable_in_profile(lib, "multi", "rev-a", status=ItemStatus.ACTIVE, engine="claude")
            enable_in_profile(lib, "multi", "rev-b", status=ItemStatus.ACTIVE, engine="codex")
            prof = load_profile(lib, "multi")
            prof.egress_policy = EgressPolicy.MULTI_VENDOR
            from orchestrator.profiles import save_profile
            save_profile(prof, lib / "profiles" / "multi.yaml")

            codex_mock = FakeAdapter("codex", fail_seats={"rev-b"})
            room_res = run_room(
                lib,
                repo,
                "multi",
                "Architecture choice",
                max_rounds=2,
                adapters={"claude": FakeAdapter("claude"), "codex": codex_mock},
                off_repo_base=off_repo,
            )
            self.assertTrue(room_res.decision_path.is_file())
            self.assertEqual(room_res.rounds_completed, 2)

            # Zero-init ad-hoc review with direct agent + skill (no profile needed)
            bare_repo = base / "no-init-repo"
            bare_repo.mkdir()
            subprocess.run(["git", "init", str(bare_repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare_repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(bare_repo), "config", "user.name", "T"], check=True)
            (bare_repo / "main.py").write_text("y = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(bare_repo), "add", "main.py"], check=True)
            subprocess.run(["git", "-C", str(bare_repo), "commit", "-m", "init"], check=True, capture_output=True)
            (bare_repo / "main.py").write_text("y = 2\n", encoding="utf-8")
            (lib / "library" / "skills" / "discipline" / "lean").mkdir(parents=True, exist_ok=True)
            (lib / "library" / "skills" / "discipline" / "lean" / "SKILL.md").write_text(
                "---\nname: lean\nversion: 0.1.0\ndescription: Lean check\ndisable_model_invocation: true\nstatus: library\n---\n\nKeep minimal.\n",
                encoding="utf-8",
            )
            adhoc_mock = FakeAdapter("claude")
            adhoc_res = run_review(
                lib,
                bare_repo,
                None,
                adhoc_agents=["rev-a:claude"],
                adhoc_skills=["lean"],
                adapters={"claude": adhoc_mock},
                off_repo_base=off_repo,
            )
            self.assertTrue(adhoc_res.report_path.is_file())
            self.assertIn("Keep minimal.", adhoc_mock.requests[0].system_prompt)

    def test_external_worktrees_ownership_and_inbox_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            wt_root = base / "ext-worktrees"
            repo.mkdir()

            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
            (repo / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "src"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            # Reject overlapping ownership
            s1 = add_worktree_seat(repo, "squad-1", "dev-a", ["src/a.py"], worktrees_base=wt_root)
            with self.assertRaises(SchemaError):
                add_worktree_seat(repo, "squad-1", "dev-b", ["src/*"], worktrees_base=wt_root)
            s2 = add_worktree_seat(repo, "squad-1", "dev-b", ["src/b.py"], worktrees_base=wt_root)

            # Edit inside owned file in s1, edit OUTSIDE ownership in s2 -> verify catches violation
            (Path(s1.worktree_path) / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", s1.worktree_path, "commit", "-am", "update a"], check=True, capture_output=True)

            (Path(s2.worktree_path) / "src" / "a.py").write_text("hack\n", encoding="utf-8")
            viols = verify_worktree_ownership(repo, "squad-1", "dev-b")
            self.assertEqual(viols, ["src/a.py"])
            with self.assertRaises(SchemaError):
                merge_worktrees(repo, "squad-1")

            # Fix s2 ownership violation -> merge succeeds cleanly
            subprocess.run(["git", "-C", s2.worktree_path, "checkout", "--", "src/a.py"], check=True)
            (Path(s2.worktree_path) / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", s2.worktree_path, "commit", "-am", "update b"], check=True, capture_output=True)

            merged = merge_worktrees(repo, "squad-1")
            self.assertEqual(len(merged), 2)
            self.assertEqual((repo / "src" / "a.py").read_text(encoding="utf-8"), "a = 2\n")
            cleanup_worktrees(repo, "squad-1")

            # Inbox memory does not touch shared/ until explicitly promoted
            e1 = append_inbox(repo, "rev-a", "SQLite WAL required under concurrency")
            self.assertEqual(read_shared_memory(repo), "")
            self.assertEqual(len(list_inbox(repo)), 1)
            promote_entries(repo, [e1.entry_id], curator="arnav")
            self.assertIn("SQLite WAL required under concurrency", read_shared_memory(repo))
            self.assertEqual(list_inbox(repo, only_pending=True), [])


if __name__ == "__main__":
    unittest.main()
