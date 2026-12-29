"""The ship, apply, checkpoint and undo commands, run as a user would."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from orchestrator import ship as ship_module
from orchestrator.cli import main
from tests.test_ship import GOOD, FakeTeam, SafetyCase

LIB = Path(__file__).resolve().parent.parent


class SafetyCliTests(SafetyCase):
    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONPATH": str(LIB)}
        return subprocess.run([sys.executable, "-m", "orchestrator.cli", *args], cwd=self.repo / "tests", env=env,
                              capture_output=True, text=True, timeout=60)

    def test_checkpoint_and_undo_from_a_subfolder(self) -> None:
        saved = self.cli("checkpoint")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        (self.repo / "calc.py").unlink()
        (self.repo / ".env").write_text("lost")
        self.assertIn("manual", self.cli("undo", "--list").stdout)
        undone = self.cli("undo")
        self.assertEqual(undone.returncode, 0, undone.stderr)
        self.assertIn("brought back calc.py", undone.stdout)
        self.assertEqual(_files(self.repo), {k: v[0] for k, v in self.before.items()})

    def test_bad_input_is_a_clear_error(self) -> None:
        for args in (("undo",), ("undo", "nope"), ("apply", "../../etc"), ("ship", "x", "--agent", "nobody")):
            with self.subTest(args):
                proc = self.cli(*args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(_files(self.repo), {k: v[0] for k, v in self.before.items()})

    def test_ship_and_apply_commands(self) -> None:
        real = ship_module.ship

        def fake(repo, task, **kw):
            return real(repo, task, team=FakeTeam({"senior-developer": GOOD}, {}, repo), **kw)

        with mock.patch("orchestrator.ship.ship", fake):
            self.assertEqual(main(["ship", "add sub()", "--repo", str(self.repo), "--no-apply"]), 0)
            self.assertNotIn("def sub", (self.repo / "calc.py").read_text())
            run_id = max(p.name for p in (self.home / ".orchestrator" / "ship").iterdir())
            self.assertEqual(main(["apply", run_id, "--repo", str(self.repo)]), 0)
        self.assertIn("def sub", (self.repo / "calc.py").read_text())


def _files(repo: Path) -> dict[str, bytes]:
    return {str(p.relative_to(repo)): p.read_bytes() for p in sorted(repo.rglob("*")) if p.is_file() and not p.is_symlink()}


if __name__ == "__main__":
    unittest.main()
