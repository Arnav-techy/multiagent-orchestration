"""Regression tests for final review fixes in egress, adapters, board, and room_runner."""

from __future__ import annotations

from datetime import datetime, timezone
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from orchestrator.capability_matrix import CLAUDE_TIER_TOOLS
from orchestrator.init_repo import DEFAULT_ORCHIGNORE, init_target_repo
from orchestrator.profiles import enable_in_profile, load_profile, save_profile
from orchestrator.schema import EgressPolicy, ItemStatus, PermissionTier
from runner.adapters.antigravity_cli import AntigravityCLIAdapter
from runner.adapters.base import SeatRequest, SeatResponse
from runner.adapters.claude_cli import ClaudeCLIAdapter
from runner.adapters.codex_cli import CodexCLIAdapter
from runner.board import CommitRevealBoard
from runner.egress import filter_unified_diff, load_orchignore, secret_read_paths
from runner.room_runner import (
    MAX_DIFF_BYTES,
    _cap_diff_by_bytes,
    _resolve_seats_from_profile,
    compute_repo_diff,
    run_review,
    run_room,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        timeout=10,
    )


def _init_repo(repo: Path, *, commit: bool = True) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    if commit:
        (repo / "base.py").write_text("x = 1\n", encoding="utf-8")
        _git(repo, "add", "base.py")
        _git(repo, "commit", "-m", "init")
    return repo


def _seed_library(lib: Path) -> None:
    agents = lib / "library" / "agents" / "review"
    agents.mkdir(parents=True, exist_ok=True)
    for name, tier in (("code-reviewer", "T2"), ("synth", "T1")):
        (agents / f"{name}.md").write_text(
            f"---\nname: {name}\nversion: 0.1.0\ndescription: {name}\n"
            f"permission_tier: {tier}\nstatus: library\n---\n\nReview carefully.\n",
            encoding="utf-8",
        )


class _RecordingAdapter:
    def __init__(self, engine: str, cost_usd: float = 0.05) -> None:
        self.engine = engine
        self.cost_usd = cost_usd
        self.requests: list[SeatRequest] = []

    def invoke(self, request: SeatRequest) -> SeatResponse:
        self.requests.append(request)
        return SeatResponse(
            seat_name=request.seat_name,
            engine=self.engine,
            content=f"{self.engine}:{request.seat_name} ok",
            session_id=f"sess-{self.engine}-{len(self.requests)}",
            cost_usd=self.cost_usd,
            duration_ms=5,
        )


class FinalReviewFixesTests(unittest.TestCase):
    def test_filter_unified_diff_renames_spaces_quoted_and_headers(self) -> None:
        patterns = [".env", ".env.*", "*.key"]

        # Rename from ignored old path to benign new path
        rename_diff = (
            "diff --git a/.env b/config.txt\n"
            "similarity index 100%\n"
            "rename from .env\n"
            "rename to config.txt\n"
            "--- a/.env\n"
            "+++ b/config.txt\n"
            "@@ -1 +1 @@\n"
            "-TOKEN=secret\n"
            "+TOKEN=secret\n"
            "diff --git a/ok.py b/ok.py\n"
            "--- a/ok.py\n"
            "+++ b/ok.py\n"
            "@@ -1 +1 @@\n"
            "--- old yaml marker\n"
            "+print('hi')\n"
        )
        kept, blocked = filter_unified_diff(rename_diff, patterns)
        self.assertIn(".env", blocked)
        self.assertNotIn("TOKEN=secret", kept)
        self.assertIn("print('hi')", kept)
        self.assertIn("--- old yaml marker", kept)

        # Paths with spaces
        space_diff = (
            "diff --git a/my dir/.env b/my dir/.env\n"
            "--- a/my dir/.env\n"
            "+++ b/my dir/.env\n"
            "+SPACE_SECRET=1\n"
            "diff --git a/my dir/ok.py b/my dir/ok.py\n"
            "--- a/my dir/ok.py\n"
            "+++ b/my dir/ok.py\n"
            "+SAFE=1\n"
        )
        kept, blocked = filter_unified_diff(space_diff, patterns)
        self.assertEqual(blocked, ["my dir/.env"])
        self.assertNotIn("SPACE_SECRET", kept)
        self.assertIn("SAFE=1", kept)

        # Git C-quoted path with octal UTF-8 escape
        quoted_diff = (
            'diff --git "a/caf\\303\\251/.env" "b/caf\\303\\251/ok.txt"\n'
            '--- "a/caf\\303\\251/.env"\n'
            '+++ "b/caf\\303\\251/ok.txt"\n'
            "+QUOTED_SECRET=1\n"
        )
        kept, blocked = filter_unified_diff(quoted_diff, patterns)
        self.assertEqual(kept, "")
        self.assertIn("café/.env", blocked)

        # Rename line alone catches ignored old path even if diff --git looks benign
        header_only_rename = (
            "diff --git a/a.txt b/b.txt\n"
            "rename from sub/.env\n"
            "rename to b.txt\n"
            "+LEAK=1\n"
        )
        kept, blocked = filter_unified_diff(header_only_rename, patterns)
        self.assertEqual(kept, "")
        self.assertIn("sub/.env", blocked)

        # --- header alone catches ignored file
        minus_header = (
            "diff --git a/a.txt b/b.txt\n"
            "--- a/keys/prod.key\n"
            "+++ b/b.txt\n"
            "+KEY=1\n"
        )
        kept, blocked = filter_unified_diff(minus_header, patterns)
        self.assertEqual(kept, "")
        self.assertIn("keys/prod.key", blocked)

        # Unparseable headers are blocked fail-closed
        for bad in (
            "diff --git garbage\n+SECRET=1\n",
            'diff --git "a/unclosed b/ok.txt\n+SECRET=1\n',
            'diff --git a/ok.txt b/ok.txt\n--- "a/unclosed\n+SECRET=1\n',
        ):
            kept, blocked = filter_unified_diff(bad, patterns)
            self.assertEqual(kept, "", msg=bad)
            self.assertIn("<unparseable>", blocked, msg=bad)

    def test_load_orchignore_keeps_defaults_and_ignores_negations(self) -> None:
        defaults = [
            line.strip()
            for line in DEFAULT_ORCHIGNORE.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            # Empty .orchignore must still retain all defaults
            (repo / ".orchignore").write_text("", encoding="utf-8")
            self.assertEqual(load_orchignore(repo), defaults)

            # Repo patterns are added; negations cannot remove defaults
            (repo / ".orchignore").write_text("!.env\n!*.key\n*.p12\n", encoding="utf-8")
            pats = load_orchignore(repo)
            for d in defaults:
                self.assertIn(d, pats)
            self.assertIn("*.p12", pats)
            self.assertNotIn("!.env", pats)
            self.assertNotIn("!*.key", pats)

    def test_secret_read_paths_and_adapters_and_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            repo = _init_repo(base / "repo")
            lib = base / "lib"
            _seed_library(lib)

            (repo / ".gitignore").write_text("ignored.key\n", encoding="utf-8")
            (repo / ".env").write_text("A=1\n", encoding="utf-8")
            (repo / "cfg").mkdir()
            (repo / "cfg" / "ignored.key").write_text("K=1\n", encoding="utf-8")
            (repo / "my_secret.txt").write_text("S=1\n", encoding="utf-8")
            # Skipped directories
            for skip in (".git", "node_modules", ".venv", "customenv"):
                d = repo / skip
                d.mkdir(exist_ok=True)
                (d / ".env").write_text("SKIP=1\n", encoding="utf-8")
            (repo / "customenv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")

            with patch.dict(os.environ, {"HOME": str(home)}):
                denied = secret_read_paths(repo)

            resolved_repo = repo.resolve()
            self.assertIn(str(resolved_repo / ".env"), denied)
            self.assertIn(str(resolved_repo / "cfg" / "ignored.key"), denied)
            self.assertIn(str(resolved_repo / "my_secret.txt"), denied)
            for skip in (".git", "node_modules", ".venv", "customenv"):
                self.assertNotIn(str(resolved_repo / skip / ".env"), denied)
            for rel in (".ssh", ".aws", ".gnupg", ".netrc", ".config/gcloud"):
                self.assertIn(str((home / rel).resolve()), denied)

            # Antigravity: T1/T2 keep existing denies + read_file(/abs); T3/T4 get deny-only --settings
            agy = AntigravityCLIAdapter(Path("/bin/true"))
            sample = (str(resolved_repo / ".env"), str((home / ".ssh").resolve()))
            for tier in PermissionTier:
                req = SeatRequest("s", "antigravity", tier, "SYS", "USR", repo, denied_read_paths=sample)
                cmd = agy.build_command(req)
                self.assertIn("--settings", cmd)
                settings = json.loads(cmd[cmd.index("--settings") + 1])
                deny = settings["permissions"]["deny"]
                self.assertNotIn("allow", settings["permissions"])
                for p in sample:
                    self.assertIn(f"read_file({p})", deny)
                if tier in (PermissionTier.T1, PermissionTier.T2):
                    self.assertIn("write_file(*)", deny)
                else:
                    self.assertIn("--mode", cmd)
                    self.assertNotIn("write_file(*)", deny)

            # Claude: Read(//abs) appended without mutating CLAUDE_TIER_TOOLS
            claude = ClaudeCLIAdapter(Path("/bin/true"))
            orig_t1 = list(CLAUDE_TIER_TOOLS[PermissionTier.T1][1])
            orig_t3 = list(CLAUDE_TIER_TOOLS[PermissionTier.T3][1])
            for tier in (PermissionTier.T1, PermissionTier.T3):
                req = SeatRequest("s", "claude", tier, "SYS", "USR", repo, denied_read_paths=sample)
                cmd = claude.build_command(req)
                disallowed = cmd[cmd.index("--disallowedTools") + 1].split(",")
                for p in sample:
                    self.assertIn(f"Read(//{p.lstrip('/')})", disallowed)
                if tier == PermissionTier.T1:
                    self.assertIn("Bash", disallowed)
            self.assertEqual(CLAUDE_TIER_TOOLS[PermissionTier.T1][1], orig_t1)
            self.assertEqual(CLAUDE_TIER_TOOLS[PermissionTier.T3][1], orig_t3)

            # Codex documents lack of per-path read-deny rule
            self.assertIn("denied_read_paths", CodexCLIAdapter.__doc__ or "")

            # Runner integration: run_review and run_room pass denied_read_paths to every seat + synthesis
            with patch.dict(os.environ, {"HOME": str(home)}):
                rev_adapter = _RecordingAdapter("claude")
                run_review(
                    lib,
                    repo,
                    adhoc_agents=["code-reviewer:claude"],
                    adapters={"claude": rev_adapter},
                    off_repo_base=base / "runs",
                )
                self.assertEqual(len(rev_adapter.requests), 2)
                for req in rev_adapter.requests:
                    self.assertIn(str(resolved_repo / ".env"), req.denied_read_paths)
                    self.assertIn(str((home / ".ssh").resolve()), req.denied_read_paths)

                c_ad = _RecordingAdapter("claude")
                x_ad = _RecordingAdapter("codex")
                run_room(
                    lib,
                    repo,
                    None,
                    "Security check",
                    adhoc_agents=["code-reviewer:claude", "synth:codex"],
                    max_rounds=1,
                    adapters={"claude": c_ad, "codex": x_ad},
                    off_repo_base=base / "runs",
                )
                for req in (*c_ad.requests, *x_ad.requests):
                    self.assertIn(str(resolved_repo / ".env"), req.denied_read_paths)
                    self.assertIn(str((home / ".ssh").resolve()), req.denied_read_paths)

    def test_duplicate_seat_names_get_unique_names_drafts_and_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base / "repo")
            lib = base / "lib"
            _seed_library(lib)

            # Profile resolution dedupes duplicates as agent-engine
            enable_in_profile(lib, "dup", "code-reviewer", status=ItemStatus.ACTIVE, engine="claude")
            prof = load_profile(lib, "dup")
            prof.egress_policy = EgressPolicy.MULTI_VENDOR
            prof.agents.append(type(prof.agents[0])(name="code-reviewer", engine="codex", status=ItemStatus.ACTIVE))
            save_profile(prof, lib / "profiles" / "dup.yaml")
            _, resolved = _resolve_seats_from_profile(lib, "dup")
            self.assertEqual([s.name for s in resolved], ["code-reviewer-claude", "code-reviewer-codex"])

            # run_room keeps separate drafts and separate session IDs per engine
            c_ad = _RecordingAdapter("claude")
            x_ad = _RecordingAdapter("codex")
            res = run_room(
                lib,
                repo,
                None,
                "Compare engines",
                adhoc_agents=["code-reviewer:claude", "code-reviewer:codex"],
                max_rounds=2,
                adapters={"claude": c_ad, "codex": x_ad},
                off_repo_base=base / "runs",
            )
            board = CommitRevealBoard(repo, res.room_id, off_repo_base=base / "runs")
            r1_drafts = board.read_private_drafts(1)
            self.assertEqual(sorted(d["seat"] for d in r1_drafts), ["code-reviewer-claude", "code-reviewer-codex"])
            # Round 2 each seat resumes its own engine's session id
            self.assertEqual(c_ad.requests[1].session_id, "sess-claude-1")
            self.assertEqual(x_ad.requests[1].session_id, "sess-codex-1")

    def test_room_ids_unique_within_same_second(self) -> None:
        fixed = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base / "repo")
            lib = base / "lib"
            _seed_library(lib)
            with patch("runner.room_runner.datetime") as fake_dt:
                fake_dt.now.return_value = fixed
                r1 = run_review(
                    lib, repo, adhoc_agents=["code-reviewer:claude"],
                    adapters={"claude": _RecordingAdapter("claude")}, off_repo_base=base / "runs",
                )
                r2 = run_review(
                    lib, repo, adhoc_agents=["code-reviewer:claude"],
                    adapters={"claude": _RecordingAdapter("claude")}, off_repo_base=base / "runs",
                )
            self.assertNotEqual(r1.room_id, r2.room_id)
            self.assertTrue(r1.room_id.startswith("review-20260101-120000-"))

    def test_read_board_blocks_until_exclusive_lock_released(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            board = CommitRevealBoard(repo, "lock-test", off_repo_base=base / "runs")
            board.write_private_draft(1, "seat-a", engine="claude", msg_type="proposal", content="hello")
            board.reveal_round(1)  # must not deadlock calling _read_board_unlocked

            lock_path = board.room_dir / ".board.lock"
            done = threading.Event()
            result: list = []

            def _reader() -> None:
                result.extend(board.read_board())
                done.set()

            with lock_path.open("a+", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                t = threading.Thread(target=_reader, daemon=True)
                t.start()
                try:
                    self.assertFalse(done.wait(timeout=0.15), "read_board bypassed .board.lock")
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            t.join(timeout=2.0)
            self.assertTrue(done.is_set())
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].content, "hello")

    def test_compute_repo_diff_non_utf8_and_staged_before_first_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Before first commit: staged non-UTF-8 file + staged secret file
            uncommitted = _init_repo(base / "uncommitted", commit=False)
            (uncommitted / "staged.bin").write_bytes(b"hdr\xff\xfe\n")
            (uncommitted / ".env").write_text("SECRET=nope\n", encoding="utf-8")
            _git(uncommitted, "add", "staged.bin", ".env")
            diff, blocked = compute_repo_diff(uncommitted, ignore_patterns=load_orchignore(uncommitted))
            self.assertIn("staged.bin", diff)
            self.assertNotIn("SECRET=nope", diff)
            self.assertIn(".env", blocked)

            # After commit: tracked file modified with invalid UTF-8 bytes
            committed = _init_repo(base / "committed", commit=True)
            (committed / "base.py").write_bytes(b"x = '\xff\xfe'\n")
            diff2, _ = compute_repo_diff(committed, ignore_patterns=load_orchignore(committed))
            self.assertIn("base.py", diff2)

    def test_run_review_caps_large_diff_by_bytes_and_warns(self) -> None:
        # Multi-byte UTF-8 check: 40k chars == 80k bytes > 64 KiB
        mb_diff = f"diff --git a/utf8.txt b/utf8.txt\n+{'é' * 40000}\n"
        kept, omitted = _cap_diff_by_bytes(mb_diff)
        self.assertEqual(kept, "")
        self.assertEqual(omitted, ["utf8.txt"])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base / "repo")
            lib = base / "lib"
            _seed_library(lib)
            (repo / "small.py").write_text("S = 1\n", encoding="utf-8")
            (repo / "big.py").write_text("B = '" + ("x" * (MAX_DIFF_BYTES + 10000)) + "'\n", encoding="utf-8")
            init_target_repo(repo)

            adapter = _RecordingAdapter("claude")
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                res = run_review(
                    lib,
                    repo,
                    adhoc_agents=["code-reviewer:claude"],
                    adapters={"claude": adapter},
                    off_repo_base=base / "runs",
                )
            prompt = adapter.requests[0].user_prompt
            self.assertIn("small.py", prompt)
            self.assertIn("## Omitted Files", prompt)
            self.assertIn("big.py", prompt)
            self.assertNotIn("x" * 1000, prompt)
            self.assertIn("WARNING: diff truncated", stderr.getvalue())
            self.assertIn("big.py", stderr.getvalue())
            self.assertIn("big.py", res.report_path.read_text(encoding="utf-8"))

    def test_codex_adapter_catches_os_error(self) -> None:
        adapter = CodexCLIAdapter(Path("/bin/true"))
        req = SeatRequest("s", "codex", PermissionTier.T1, "SYS", "USR", Path("."))
        with patch("runner.adapters.codex_cli.run_limited", side_effect=OSError(errno.E2BIG, "Argument list too long")):
            resp = adapter.invoke(req)
        self.assertTrue(resp.is_error)
        self.assertEqual(resp.error_type, "os_error")
        self.assertIn("Argument list too long", resp.error_message or "")

    def test_run_room_shares_budget_and_records_rebuttal_msg_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = _init_repo(base / "repo")
            lib = base / "lib"
            _seed_library(lib)

            c_ad = _RecordingAdapter("claude", cost_usd=0.10)
            x_ad = _RecordingAdapter("codex", cost_usd=0.10)
            res = run_room(
                lib,
                repo,
                None,
                "Budget test",
                adhoc_agents=["code-reviewer:claude", "synth:codex"],
                max_rounds=3,
                max_cost_usd=2.10,
                adapters={"claude": c_ad, "codex": x_ad},
                off_repo_base=base / "runs",
            )
            # Round 1: remaining 2.10 / (3*2 + 1) = 0.30
            self.assertEqual(c_ad.requests[0].max_budget_usd, 0.30)
            self.assertEqual(x_ad.requests[0].max_budget_usd, 0.30)
            # Round 2: remaining 1.90 / (2*2 + 1) = 0.38
            self.assertEqual(c_ad.requests[1].max_budget_usd, 0.38)
            # Round 3: remaining 1.70 / (1*2 + 1) = 0.57
            self.assertEqual(c_ad.requests[2].max_budget_usd, 0.57)
            # Synthesis: remaining 1.50
            self.assertEqual(c_ad.requests[3].max_budget_usd, 1.50)

            board = CommitRevealBoard(repo, res.room_id, off_repo_base=base / "runs")
            by_round: dict[int, set[str]] = {}
            for m in board.read_board():
                by_round.setdefault(m.round_num, set()).add(m.msg_type)
            self.assertEqual(by_round[1], {"proposal"})
            self.assertEqual(by_round[2], {"challenge"})
            self.assertEqual(by_round[3], {"rebuttal"})


if __name__ == "__main__":
    unittest.main()
