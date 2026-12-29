"""Tests for `orch doctor`: opt-in enforcement, agent checks, drift, and CLI contracts."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from orchestrator.compiler import compile_installed
from orchestrator.doctor import REQUIRED_CLAUDE_FLAGS, check_claude_cli_contract, run_doctor
from orchestrator.profiles import enable_in_profile, load_profile, save_profile
from orchestrator.schema import ItemStatus
from tests.test_compiler_and_golden import _seed_library


FAKE_HELP_OK = "Usage: claude\n" + "\n".join(f"  {flag}" for flag in REQUIRED_CLAUDE_FLAGS)


class DoctorTests(unittest.TestCase):
    def test_cli_contract_and_version_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            baseline = Path(tmp) / "baseline.json"
            fake_bin = Path(tmp) / "claude"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            def runner_v1(cmd: list[str]) -> tuple[int, str, str]:
                if "--version" in cmd:
                    return 0, "2.1.337 (Claude Code)\n", ""
                return 0, FAKE_HELP_OK, ""

            checks, ver = check_claude_cli_contract(
                claude_bin=fake_bin,
                runner=runner_v1,
                require_cli=True,
                baseline_path=baseline,
                record_baseline=True,
            )
            self.assertEqual(ver, "2.1.337 (Claude Code)")
            self.assertTrue(all(c.status == "PASS" for c in checks))
            self.assertTrue(baseline.is_file())

            # Simulate version change and dropped flag -> drift WARN + contract FAIL
            def runner_v2(cmd: list[str]) -> tuple[int, str, str]:
                if "--version" in cmd:
                    return 0, "2.2.0 (Claude Code)\n", ""
                return 0, FAKE_HELP_OK.replace("--bare", ""), ""

            checks2, _ = check_claude_cli_contract(
                claude_bin=fake_bin,
                runner=runner_v2,
                require_cli=True,
                baseline_path=baseline,
            )
            statuses = {c.name: c.status for c in checks2}
            self.assertEqual(statuses["claude-cli-contract"], "FAIL")
            self.assertEqual(statuses["claude-cli-drift"], "WARN")

    def test_doctor_detects_auto_invocable_skill_and_unopted_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            repo = base / "repo"
            repo.mkdir()
            _seed_library(lib)
            enable_in_profile(lib, "p1", "code-check", status=ItemStatus.ACTIVE)
            compile_installed(lib, "p1", repo)

            fake_bin = base / "claude"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            def ok_runner(cmd: list[str]) -> tuple[int, str, str]:
                return (0, "2.1.337 (Claude Code)\n", "") if "--version" in cmd else (0, FAKE_HELP_OK, "")

            ok_report = run_doctor(lib, repo, claude_bin=fake_bin, runner=ok_runner)
            self.assertTrue(ok_report.passed)

            # Tamper skill: remove disable-model-invocation -> doctor must FAIL
            skill_md = repo / ".claude" / "skills" / "orch-code-check" / "SKILL.md"
            original_skill = skill_md.read_text(encoding="utf-8")
            skill_md.write_text(
                original_skill.replace("disable-model-invocation: true", "disable-model-invocation: false"),
                encoding="utf-8",
            )
            bad_report = run_doctor(lib, repo, claude_bin=fake_bin, runner=ok_runner)
            self.assertFalse(bad_report.passed)

            # Restore skill, then drop an orch- agent while install_agents=false -> doctor must FAIL
            skill_md.write_text(original_skill, encoding="utf-8")
            (repo / ".claude" / "agents").mkdir(parents=True, exist_ok=True)
            (repo / ".claude" / "agents" / "orch-rogue.md").write_text("---\nname: orch-rogue\n---\n", encoding="utf-8")
            agent_fail = run_doctor(lib, repo, claude_bin=fake_bin, runner=ok_runner)
            self.assertFalse(agent_fail.passed)
            self.assertTrue(any(c.name == "agent-opt-in-policy" and c.status == "FAIL" for c in agent_fail.checks))

    def test_doctor_reports_sandbox_pass_or_warn(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            repo = base / "repo"
            repo.mkdir()
            _seed_library(lib)
            fake_bin = base / "claude"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            def ok_runner(cmd: list[str]) -> tuple[int, str, str]:
                return (0, "2.1.337 (Claude Code)\n", "") if "--version" in cmd else (0, FAKE_HELP_OK, "")

            with patch("runner.sandbox.sandbox_problem", return_value=None):
                ok_rep = run_doctor(lib, repo, claude_bin=fake_bin, runner=ok_runner)
            ok_chk = next(c for c in ok_rep.checks if c.name == "sandbox")
            self.assertEqual(ok_chk.status, "PASS")

            with patch("runner.sandbox.sandbox_problem", return_value="bubblewrap (bwrap) is not installed"):
                warn_rep = run_doctor(lib, repo, claude_bin=fake_bin, runner=ok_runner)
            warn_chk = next(c for c in warn_rep.checks if c.name == "sandbox")
            self.assertEqual(warn_chk.status, "WARN")
            self.assertIn("bwrap", warn_chk.detail)


if __name__ == "__main__":
    unittest.main()
