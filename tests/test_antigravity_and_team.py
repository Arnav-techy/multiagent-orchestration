"""Tests for the agent team, the Antigravity engine and plugin, and data-safety regressions."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from orchestrator.antigravity_plugin import install_plugin, uninstall_plugin
from orchestrator.cli import main as cli_main
from orchestrator.compiler import CompilerError
from orchestrator.discovery import discover_library
from orchestrator.schema import PermissionTier, SchemaError, parse_frontmatter_markdown
from orchestrator.worktrees import add_worktree_seat, cleanup_worktrees, merge_worktrees, verify_worktree_ownership
from runner.adapters.antigravity_cli import AntigravityCLIAdapter
from runner.adapters.base import SeatRequest
from runner.adapters.claude_cli import ClaudeCLIAdapter
from runner.bus import TerminalBus
from runner.egress import is_path_ignored
from runner.room_runner import compute_repo_diff, run_review
from runner.egress import load_orchignore

ROOT = Path(__file__).resolve().parent.parent


def _repo(path: Path) -> Path:
    path.mkdir()
    for cmd in (["init", "-b", "main"], ["config", "user.email", "t@e.com"], ["config", "user.name", "T"]):
        subprocess.run(["git", "-C", str(path), *cmd], check=True, capture_output=True)
    (path / "a.py").write_text("a = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)
    return path


def _fake_agy(folder: Path, payload: dict, rc: int = 0) -> Path:
    script = folder / "agy"
    script.write_text(f"#!/bin/sh\ncat <<'JSON'\n{json.dumps(payload)}\nJSON\nexit {rc}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def _request(cwd: Path, tier: PermissionTier) -> SeatRequest:
    return SeatRequest("s", "antigravity", tier, "SYSTEM", "USER", cwd)


class TeamAndPluginTests(unittest.TestCase):
    def test_every_agent_resolves_and_squad_lists_the_whole_team(self) -> None:
        catalog = discover_library(ROOT)
        self.assertEqual(catalog.errors, [])
        squad = (ROOT / "skills" / "orch-squad" / "SKILL.md").read_text(encoding="utf-8")
        for name, spec in catalog.agents.items():
            self.assertIn(f"`orch-{name}`", squad)
            for skill in spec.skills:
                self.assertIn(skill, catalog.skills)

    def test_team_size_and_splitting_stops_at_one_level(self) -> None:
        self.assertEqual(len(discover_library(ROOT).agents), 11)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "orch-team"
            install_plugin(ROOT, dest)
            can_start_agents = set()
            for path in (dest / "agents").glob("*.md"):
                meta, body = parse_frontmatter_markdown(path)
                if "invoke_subagent" in meta["tools"]:
                    can_start_agents.add(meta["name"])
                    self.assertIn("## Working with helpers", body)
            self.assertEqual(
                can_start_agents, {"orch-backend-developer", "orch-frontend-developer", "orch-senior-developer"}
            )

    def test_new_code_needs_unit_and_integration_tests(self) -> None:
        catalog = discover_library(ROOT)
        texts = {n: catalog.agents[n].body for n in (
            "backend-developer", "frontend-developer", "senior-developer", "helper", "code-reviewer",
            "backend-tester", "frontend-tester")}
        for rel in ("AGENTS.md", "skills/orch-squad/SKILL.md"):
            texts[rel] = (ROOT / rel).read_text(encoding="utf-8")
        for name, text in texts.items():
            with self.subTest(name):
                self.assertRegex(text, r"(?i)unit")
                self.assertRegex(text, r"(?i)integration\W+tests")

    def test_typed_commands_never_start_by_themselves(self) -> None:
        for path in (ROOT / "skills").glob("*/SKILL.md"):
            with self.subTest(path.parent.name):
                self.assertIs(parse_frontmatter_markdown(path)[0].get("disable-model-invocation"), True)

    def test_plugin_install_inlines_skills_and_protects_hand_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "orch-team"
            install_plugin(ROOT, dest)
            install_plugin(ROOT, dest)  # reinstall over an untouched copy
            reviewer = dest / "agents" / "orch-code-reviewer.md"
            meta, body = parse_frontmatter_markdown(reviewer)
            self.assertEqual(meta["tools"], ["read_file"])
            self.assertIn("Preloaded Skill: ponytail-review", body)
            for skill in (dest / "skills").glob("*/SKILL.md"):
                self.assertIs(parse_frontmatter_markdown(skill)[0]["disable-model-invocation"], True)

            reviewer.write_text(reviewer.read_text(encoding="utf-8") + "my edit\n", encoding="utf-8")
            with self.assertRaises(CompilerError):
                install_plugin(ROOT, dest)
            with self.assertRaises(CompilerError):
                uninstall_plugin(dest)
            self.assertTrue(uninstall_plugin(dest, force=True))

            foreign = Path(tmp) / "mine"
            foreign.mkdir()
            with self.assertRaises(CompilerError):
                install_plugin(ROOT, foreign, force=True)


class AntigravityAdapterTests(unittest.TestCase):
    def test_read_only_tiers_use_deny_rules(self) -> None:
        adapter = AntigravityCLIAdapter(Path("/bin/true"))
        for tier in PermissionTier:
            cmd = adapter.build_command(_request(ROOT, tier))
            read_only = tier in (PermissionTier.T1, PermissionTier.T2)
            self.assertEqual("--settings" in cmd, read_only)
            self.assertNotIn("--dangerously-skip-permissions", cmd)
            if read_only:
                deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
                self.assertEqual(deny, ["write_file(*)", "edit_file(*)", "command(*)"])

    def test_success_and_silent_denial(self) -> None:
        from runner.sandbox import sandbox_problem

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            ok = _fake_agy(folder, {"status": "SUCCESS", "response": "hi", "conversation_id": "c1"})
            resp = AntigravityCLIAdapter(ok).invoke(_request(folder, PermissionTier.T2))
            self.assertEqual((resp.content, resp.session_id, resp.is_error), ("hi", "c1", False))
            if sandbox_problem() is not None:
                self.skipTest("bubblewrap sandbox unavailable in this environment for T4 writer test")
            signed_out = _fake_agy(folder, {"status": "ERROR", "error": "authentication failed or timed out"})
            resp = AntigravityCLIAdapter(signed_out).invoke(_request(folder, PermissionTier.T2))
            self.assertEqual(resp.error_type, "not_signed_in")
            self.assertIn("agentmaxxing auth antigravity", resp.error_message or "")
            denied = _fake_agy(
                folder, {"status": "SUCCESS", "response": "", "denied_actions": [{"action": "command"}]}
            )
            resp = AntigravityCLIAdapter(denied).invoke(_request(folder, PermissionTier.T4))
            self.assertEqual(resp.error_type, "permission_denied")
            self.assertIn("permissions.allow", resp.error_message or "")

            read_denied = _fake_agy(
                folder, {"status": "SUCCESS", "response": "", "denied_actions": [{"action": "read_file"}]}
            )
            resp = AntigravityCLIAdapter(read_denied).invoke(_request(folder, PermissionTier.T2))
            self.assertEqual(resp.error_type, "permission_denied")
            self.assertIn(".git/*", resp.error_message or "")
            self.assertNotIn("command(npm test)", resp.error_message or "")

    def test_read_only_direct_context_attaches_sanitized_diff_and_git_note(self) -> None:
        from unittest import mock
        from orchestrator.cli import _attach_read_only_context, _invoke_direct
        from runner.adapters.base import SeatResponse

        with tempfile.TemporaryDirectory() as tmp:
            # Non-git directory: still gets the .git/ warning, no diff section.
            plain = Path(tmp) / "plain"
            plain.mkdir()
            sys_p, usr_p = _attach_read_only_context(plain, "SYS", "check")
            self.assertIn(".git/", sys_p)
            self.assertEqual(usr_p, "check")

            # Prompt already containing a diff: don't append a duplicate diff.
            repo = _repo(Path(tmp) / "r")
            (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
            (repo / ".env").write_text("TOP_SECRET=do_not_leak\n", encoding="utf-8")
            (repo / ".orchignore").write_text(".env\n", encoding="utf-8")
            _, usr_dup = _attach_read_only_context(repo, "SYS", "diff --git a/x b/x\n+1\n")
            self.assertNotIn("Current Working-Tree Diff", usr_dup)

            # Integration through _invoke_direct: sanitized diff + .git/ note reach adapter; stdout stays ANSI-free.
            from contextlib import redirect_stderr, redirect_stdout
            import io
            seen = []

            class SpyAdapter:
                def invoke(self, req):
                    seen.append(req)
                    return SeatResponse(req.seat_name, req.engine, "ok \x1b[2J clean")

            out_buf = io.StringIO()
            with mock.patch("orchestrator.cli.AntigravityCLIAdapter", return_value=SpyAdapter()), redirect_stdout(out_buf):
                rc = _invoke_direct(
                    seat_name="code-reviewer",
                    engine="antigravity",
                    tier=PermissionTier.T2,
                    system_prompt="SYS",
                    user_prompt="check fixes",
                    repo_root=repo,
                    exec_cmd=None,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(seen), 1)
            self.assertIn(".git/", seen[0].system_prompt)
            self.assertIn("a = 2", seen[0].user_prompt)
            self.assertNotIn("TOP_SECRET", seen[0].user_prompt)
            self.assertNotIn("\x1b", out_buf.getvalue())
            self.assertIn("ok", out_buf.getvalue())

            # #10: oversized single file produces no empty diff fence; diff errors warn on stderr.
            (repo / ".orchignore").unlink()
            (repo / "a.py").write_text("x = '" + ("a" * 70000) + "'\n", encoding="utf-8")
            _, usr_big = _attach_read_only_context(repo, "SYS", "check")
            self.assertNotIn("```diff", usr_big)
            self.assertIn("Omitted Diff Files", usr_big)

            err_buf = io.StringIO()
            with mock.patch("runner.room_runner.compute_repo_diff", side_effect=RuntimeError("boom")), redirect_stderr(err_buf):
                _attach_read_only_context(repo, "SYS", "check")
            self.assertIn("WARNING: could not attach working-tree diff", err_buf.getvalue())

    def test_writer_fails_closed_with_sandbox_unavailable_and_unsafe_warns(self) -> None:
        import io
        from contextlib import redirect_stderr
        from unittest import mock

        from runner.adapters.codex_cli import CodexCLIAdapter
        from runner.sandbox import SandboxError, require_safe_writer

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            marker = folder / "ran.txt"
            fake = folder / "fake-bin"
            fake.write_text(f"#!/bin/sh\necho ran > {marker}\nexit 0\n", encoding="utf-8")
            fake.chmod(0o755)

            with mock.patch("runner.sandbox.sandbox_problem", return_value="bwrap missing"):
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("AGENTMAXXING_UNSAFE", None)
                    with self.assertRaises(SandboxError):
                        require_safe_writer("antigravity")
                    with mock.patch("runner.adapters.antigravity_cli.sandbox_problem", return_value="bwrap missing"):
                        agy_resp = AntigravityCLIAdapter(fake).invoke(_request(folder, PermissionTier.T4))
                        self.assertTrue(agy_resp.is_error)
                        self.assertEqual(agy_resp.error_type, "sandbox_unavailable")
                        self.assertNotEqual(agy_resp.error_type, "binary_missing")
                    claude_resp = ClaudeCLIAdapter(fake).invoke(_request(folder, PermissionTier.T4))
                    self.assertEqual(claude_resp.error_type, "sandbox_unavailable")
                    codex_resp = CodexCLIAdapter(fake).invoke(_request(folder, PermissionTier.T4))
                    self.assertEqual(codex_resp.error_type, "sandbox_unavailable")
                    self.assertFalse(marker.exists(), "writer executed without sandbox!")

                    err = io.StringIO()
                    with mock.patch.dict(os.environ, {"AGENTMAXXING_UNSAFE": "1"}), redirect_stderr(err):
                        require_safe_writer("antigravity")
                    self.assertIn("WARNING: AGENTMAXXING_UNSAFE=1", err.getvalue())


class ClaudeAdapterTests(unittest.TestCase):
    def test_review_and_room_argv_include_strict_mcp_config(self) -> None:
        adapter = ClaudeCLIAdapter(Path("/bin/true"))
        for seat_name, tier in (("review-code-reviewer", PermissionTier.T2), ("room-system-design", PermissionTier.T1)):
            req = SeatRequest(
                seat_name=seat_name,
                engine="claude",
                permission_tier=tier,
                system_prompt="sys",
                user_prompt="user",
                cwd=ROOT,
            )
            cmd = adapter.build_command(req)
            self.assertIn("--setting-sources", cmd)
            self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "")
            self.assertIn("--disable-slash-commands", cmd)
            self.assertIn("--strict-mcp-config", cmd)
            self.assertIn("--restricted", cmd)
            self.assertIn("--disallowedTools", cmd)
            self.assertIn("Bash,Write,Edit", cmd[cmd.index("--disallowedTools") + 1])

    def test_budget_stop_is_named_in_the_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake_agy(
                Path(tmp),
                {"is_error": True, "subtype": "error_max_budget_usd", "errors": ["Reached maximum budget ($0.01)"]},
                rc=1,
            )
            resp = ClaudeCLIAdapter(fake).invoke(_request(Path(tmp), PermissionTier.T2))
            self.assertEqual(resp.error_type, "error_max_budget_usd")
            self.assertIn("maximum budget", resp.error_message)


class SafetyRegressionTests(unittest.TestCase):
    def test_nested_secret_files_are_ignored(self) -> None:
        patterns = [".env", ".env.*", "*.pem", "**/private/**"]
        for path in (".env", "config/.env", "config/.env.local", "certs/x.pem", "a/private/b.txt"):
            self.assertTrue(is_path_ignored(path, patterns), path)
        for path in ("env", "src/environment.py"):
            self.assertFalse(is_path_ignored(path, patterns), path)

    def test_review_diff_has_new_files_but_not_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repo(Path(tmp) / "r")
            (repo / "new file.py").write_text("NEW = 1\n", encoding="utf-8")
            (repo / "cfg").mkdir()
            (repo / "cfg" / ".env").write_text("TOKEN=hunter2\n", encoding="utf-8")
            diff, blocked = compute_repo_diff(repo, ignore_patterns=load_orchignore(repo))
            self.assertIn("+NEW = 1", diff)
            self.assertNotIn("hunter2", diff)
            self.assertEqual(blocked, ["cfg/.env"])

    def test_worktree_never_loses_uncommitted_or_unmerged_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _repo(Path(tmp) / "r")
            wt = Path(tmp) / "wt"
            seat = add_worktree_seat(repo, "r1", "ops", [".github/*"], worktrees_base=wt)
            work = Path(seat.worktree_path) / ".github" / "ci.yml"
            work.parent.mkdir()
            work.write_text("x: 1\n", encoding="utf-8")
            self.assertEqual(verify_worktree_ownership(repo, "r1", "ops"), [])
            with self.assertRaises(SchemaError):
                merge_worktrees(repo, "r1")
            with self.assertRaises(SchemaError):
                cleanup_worktrees(repo, "r1", worktrees_base=wt)
            subprocess.run(["git", "-C", seat.worktree_path, "add", "."], check=True)
            subprocess.run(["git", "-C", seat.worktree_path, "commit", "-m", "ci"], check=True, capture_output=True)
            with self.assertRaises(SchemaError):
                cleanup_worktrees(repo, "r1", worktrees_base=wt)
            merge_worktrees(repo, "r1")
            # A merged branch whose worktree still has uncommitted edits must never be discarded.
            extra = Path(seat.worktree_path) / ".github" / "draft.yml"
            extra.write_text("draft: true\n", encoding="utf-8")
            with self.assertRaises(SchemaError):
                cleanup_worktrees(repo, "r1", worktrees_base=wt)
            self.assertTrue(extra.is_file())
            extra.unlink()
            self.assertEqual(cleanup_worktrees(repo, "r1", worktrees_base=wt), ["ops"])
            self.assertTrue((repo / ".github" / "ci.yml").is_file())
            status = subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"], text=True)
            self.assertEqual(status, "")

    def test_run_works_again_after_stop_and_resume_resets_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus = TerminalBus("b", bus_root=root)
            bus.init_state(max_messages=1)
            bus.register_peer("helper", pid=1, engine="echo")
            bus.update_peer("helper", status="offline")
            bus.post("x", "one")
            self.assertEqual(bus.get_state().status, "paused")
            self.assertEqual(bus.resume().agent_message_count, 0)

            args = ["--bus", "b", "--bus-root", str(root)]
            self.assertEqual(cli_main(["stop", *args]), 0)
            self.assertEqual(cli_main(["say", "@helper", "hello", *args]), 0)
            self.assertEqual(cli_main(["run", "helper", "--engine", "echo", "--once", *args]), 0)
            self.assertIn("ack", bus.read_messages()[-1].body)

    def test_failed_review_is_reported_as_failure(self) -> None:
        from orchestrator.cli import _finish

        class Broken:
            def invoke(self, req):
                from runner.adapters.base import SeatResponse
                return SeatResponse(req.seat_name, req.engine, "", is_error=True, error_type="quota")

        with tempfile.TemporaryDirectory() as tmp:
            repo = _repo(Path(tmp) / "r")
            res = run_review(
                ROOT, repo, adhoc_agents=["code-reviewer:claude"],
                adapters={"claude": Broken()}, off_repo_base=Path(tmp) / "runs",
            )
            self.assertEqual(_finish("Review", res.room_id, res.report_path, res.reviewer_responses, res.synthesis), 1)


if __name__ == "__main__":
    unittest.main()
