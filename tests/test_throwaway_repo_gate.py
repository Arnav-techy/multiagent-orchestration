"""Phase 1a exit gate test: throwaway git repo lifecycle -> byte-identical uninstall."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

from orchestrator.compiler import compile_installed
from orchestrator.doctor import REQUIRED_CLAUDE_FLAGS, run_doctor
from orchestrator.init_repo import init_target_repo
from orchestrator.profiles import enable_in_profile, load_profile, save_profile
from orchestrator.schema import ItemStatus
from orchestrator.uninstall import uninstall_repo
from tests.test_compiler_and_golden import _seed_library


FAKE_HELP_OK = "Usage: claude\n" + "\n".join(f"  {flag}" for flag in REQUIRED_CLAUDE_FLAGS)


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    """Capture exact relative paths and bytes for all files in `root` (including `.git/info/exclude`)."""
    snap: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(root))
        # Ignore internal git object database churn if any, keep .git/info/exclude explicitly
        if rel.startswith(".git/") and rel != ".git/info/exclude":
            continue
        snap[rel] = p.read_bytes()
    return snap


class ThrowawayRepoExitGateTests(unittest.TestCase):
    def test_end_to_end_init_build_doctor_clean_git_uninstall_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            repo = base / "throwaway-repo"
            repo.mkdir()
            _seed_library(lib)

            enable_in_profile(lib, "gate-profile", "code-check", status=ItemStatus.ACTIVE)
            enable_in_profile(lib, "gate-profile", "bug-hunter", status=ItemStatus.ACTIVE)
            prof = load_profile(lib, "gate-profile")
            prof.install_agents = True
            save_profile(prof, lib / "profiles" / "gate-profile.yaml")

            # Initialize real git repo with pre-existing tracked file and unmanaged .claude file
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
            unmanaged_skill = repo / ".claude" / "skills" / "synced" / "user-skill" / "SKILL.md"
            unmanaged_skill.parent.mkdir(parents=True, exist_ok=True)
            unmanaged_skill.write_text("keep me untouched\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py", ".claude"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)

            before_snapshot = _snapshot_tree(repo)

            # 1. Init
            init_target_repo(repo)

            # 2. Build (Installed target)
            compile_installed(lib, "gate-profile", repo)

            # 3. Doctor passes (with realistic CLI runner)
            fake_bin = base / "claude"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            doc_report = run_doctor(
                lib,
                repo,
                claude_bin=fake_bin,
                runner=lambda cmd: (0, "2.1.337 (Claude Code)\n", "") if "--version" in cmd else (0, FAKE_HELP_OK, ""),
                require_cli=True,
                record_baseline=True,
            )
            self.assertTrue(doc_report.passed, msg=[c for c in doc_report.checks if c.status == "FAIL"])

            # 4. git status is completely clean
            status_proc = subprocess.run(
                ["git", "-C", str(repo), "status", "--porcelain"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(status_proc.stdout.strip(), "", msg=f"Dirty git status: {status_proc.stdout}")

            # 5. Modified-file safety: editing generated file blocks silent deletion
            gen_skill = repo / ".claude" / "skills" / "orch-code-check" / "SKILL.md"
            original_gen = gen_skill.read_text(encoding="utf-8")
            gen_skill.write_text(original_gen + "\n# user edit\n", encoding="utf-8")
            blocked_un = uninstall_repo(repo, force=False)
            self.assertEqual(blocked_un.skipped_modified, [gen_skill.resolve()])
            self.assertTrue(gen_skill.is_file())

            # Restore clean generated content and uninstall
            gen_skill.write_text(original_gen, encoding="utf-8")
            un_report = uninstall_repo(repo, force=False)
            self.assertEqual(un_report.skipped_modified, [])

            # 6. Entire tree (including .git/info/exclude and synced file) is byte-identical
            after_snapshot = _snapshot_tree(repo)
            self.assertEqual(before_snapshot, after_snapshot)


if __name__ == "__main__":
    unittest.main()
