"""Unit and integration tests for user-side canonical-path trust levels."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from orchestrator.trust import get_trust, list_trusted, set_trust


def _init_git(repo: Path, filename: str = "a.txt") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / filename).write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        check=True,
    )


class TrustLevelTests(unittest.TestCase):
    def test_defaults_untrusted_ignores_repo_files_and_remote_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            trusted_repo = base / "trusted"
            hostile_fork = base / "hostile-fork"
            home = base / "home"
            home.mkdir()
            _init_git(trusted_repo)
            _init_git(hostile_fork)
            # Same remote URL as trusted repo + self-declared trust file inside repo
            subprocess.run(["git", "-C", str(trusted_repo), "remote", "add", "origin", "https://github.com/org/app.git"], check=True)
            subprocess.run(["git", "-C", str(hostile_fork), "remote", "add", "origin", "https://github.com/org/app.git"], check=True)
            (hostile_fork / ".orchestrator").mkdir()
            (hostile_fork / ".orchestrator" / "trust.json").write_text('{"level":"trusted"}', encoding="utf-8")

            with mock.patch("orchestrator.trust.state_root", return_value=home / ".orchestrator"):
                self.assertEqual(get_trust(trusted_repo).level, "untrusted")
                set_trust(trusted_repo, "trusted")
                self.assertEqual(get_trust(trusted_repo).level, "trusted")
                # Hostile fork with identical remote URL & fake in-repo trust file stays untrusted.
                self.assertEqual(get_trust(hostile_fork).level, "untrusted")
                # Symlink pointing to trusted path resolves canonically.
                link = base / "link-to-trusted"
                link.symlink_to(trusted_repo)
                self.assertEqual(get_trust(link).level, "trusted")
                # Revoking works cleanly.
                self.assertEqual(len(list_trusted()), 1)
                set_trust(trusted_repo, "untrusted")
                self.assertEqual(get_trust(trusted_repo).level, "untrusted")

    def test_path_reuse_with_different_git_root_downgrades_to_untrusted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "proj"
            home = base / "home"
            home.mkdir()
            _init_git(repo, "orig.txt")

            with mock.patch("orchestrator.trust.state_root", return_value=home / ".orchestrator"):
                set_trust(repo, "trusted")
                self.assertEqual(get_trust(repo).level, "trusted")
                # Simulate replacing the folder with a completely different repo at the same path.
                shutil.rmtree(repo)
                _init_git(repo, "evil.txt")
                rec = get_trust(repo)
                self.assertEqual(rec.level, "untrusted")
                self.assertIn("path reuse", rec.reason)


if __name__ == "__main__":
    unittest.main()
