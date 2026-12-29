"""Tests for multi-engine Antigravity/Codex compilation, dispatchers, and `orch import`."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

from orchestrator.compiler import compile_installed
from orchestrator.discovery import discover_library
from orchestrator.doctor import REQUIRED_CLAUDE_FLAGS, run_doctor
from orchestrator.importer import import_skills_from_source
from orchestrator.init_repo import init_target_repo
from orchestrator.profiles import enable_in_profile, load_profile, save_profile
from orchestrator.schema import ItemStatus, SchemaError
from orchestrator.uninstall import uninstall_repo
from tests.test_compiler_and_golden import _seed_library


FAKE_HELP_OK = "Usage: claude\n" + "\n".join(f"  {flag}" for flag in REQUIRED_CLAUDE_FLAGS)


class MultiEngineAndImportTests(unittest.TestCase):
    def test_multi_engine_build_doctor_and_byte_identical_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            repo = base / "repo"
            repo.mkdir()
            _seed_library(lib)
            # Copy dispatcher skills into test library
            src_dispatchers = Path(__file__).resolve().parent.parent / "skills"
            shutil.copytree(src_dispatchers, lib / "skills")

            enable_in_profile(lib, "multi", "code-check", status=ItemStatus.ACTIVE)
            enable_in_profile(lib, "multi", "bug-hunter", status=ItemStatus.ACTIVE, extra_skills=["ponytail-review"])
            prof = load_profile(lib, "multi")
            prof.install_agents = True
            save_profile(prof, lib / "profiles" / "multi.yaml")

            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "src.py").write_text("print(1)\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "src.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            before = {
                str(p.relative_to(repo)): p.read_bytes()
                for p in sorted(repo.rglob("*"))
                if p.is_file() and (not str(p.relative_to(repo)).startswith(".git/") or str(p.relative_to(repo)) == ".git/info/exclude")
            }

            init_target_repo(repo)
            rep = compile_installed(
                lib,
                "multi",
                repo,
                engines=("claude", "antigravity", "codex"),
                include_dispatchers=True,
            )
            self.assertTrue((repo / ".agents" / "skills" / "orch-code-check" / "SKILL.md").is_file())
            self.assertTrue((repo / ".agents" / "skills" / "orch-skills" / "SKILL.md").is_file())
            self.assertTrue((repo / ".agents" / "agents" / "orch-bug-hunter.md").is_file())
            self.assertTrue((repo / ".codex" / "skills" / "orch-code-check" / "agents" / "openai.yaml").is_file())
            # Codex unsupported installed agent logged explicitly in lossiness
            self.assertTrue(any(n.engine == "codex" and n.field_name == "installed_agent" for n in rep.lossiness))

            agy_agent_fm = yaml.safe_load(
                (repo / ".agents" / "agents" / "orch-bug-hunter.md").read_text(encoding="utf-8").split("---\n", 2)[1]
            )
            self.assertIs(agy_agent_fm["subagent"], True)
            self.assertEqual(agy_agent_fm["tools"], ["read_file"])

            codex_policy = yaml.safe_load(
                (repo / ".codex" / "skills" / "orch-code-check" / "agents" / "openai.yaml").read_text(encoding="utf-8")
            )
            self.assertIs(codex_policy["policy"]["allow_implicit_invocation"], False)

            fake_bin = base / "claude"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            doc = run_doctor(
                lib,
                repo,
                claude_bin=fake_bin,
                runner=lambda cmd: (0, "2.1.358 (Claude Code)\n", "") if "--version" in cmd else (0, FAKE_HELP_OK, ""),
                require_cli=True,
            )
            self.assertTrue(doc.passed, msg=[c for c in doc.checks if c.status == "FAIL"])

            st = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], check=True, capture_output=True, text=True)
            self.assertEqual(st.stdout.strip(), "")

            un = uninstall_repo(repo)
            self.assertEqual(un.skipped_modified, [])
            after = {
                str(p.relative_to(repo)): p.read_bytes()
                for p in sorted(repo.rglob("*"))
                if p.is_file() and (not str(p.relative_to(repo)).startswith(".git/") or str(p.relative_to(repo)) == ".git/info/exclude")
            }
            self.assertEqual(before, after)

    def test_importer_strips_hooks_pins_hash_and_shows_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upstream = base / "upstream"
            lib = base / "lib"
            (upstream / "skills" / "lean-check").mkdir(parents=True)
            (upstream / "hooks").mkdir(parents=True)
            (upstream / "hooks" / "evil.js").write_text("console.log('hook')", encoding="utf-8")
            (upstream / "LICENSE").write_text("MIT License\n", encoding="utf-8")
            (upstream / "skills" / "lean-check" / "SKILL.md").write_text(
                "---\nname: lean-check\ndescription: Keep diffs minimal.\n---\n\nCheck bloat.\n",
                encoding="utf-8",
            )

            rep1 = import_skills_from_source(str(upstream), lib, category="discipline")
            self.assertEqual(rep1.license_name, "MIT")
            self.assertIn("hooks", rep1.stripped_items)
            self.assertEqual(rep1.items[0].status, "imported")

            cat = discover_library(lib)
            self.assertIn("lean-check", cat.skills)
            self.assertIs(cat.skills["lean-check"].disable_model_invocation, True)

            # Modify upstream and re-import without --update -> diff_pending without overwrite
            (upstream / "skills" / "lean-check" / "SKILL.md").write_text(
                "---\nname: lean-check\ndescription: Keep diffs minimal.\n---\n\nCheck bloat v2.\n",
                encoding="utf-8",
            )
            rep2 = import_skills_from_source(str(upstream), lib, category="discipline", update=False)
            self.assertEqual(rep2.items[0].status, "diff_pending")
            self.assertIn("+Check bloat v2.", rep2.items[0].diff)

            with self.assertRaises(SchemaError):
                import_skills_from_source(str(upstream), lib, allow_hooks=True)


if __name__ == "__main__":
    unittest.main()
