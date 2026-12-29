"""Golden-file, capability-matrix, target isolation, and drift marker tests."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import yaml

from orchestrator.compiler import (
    CompilerError,
    compile_ephemeral,
    compile_installed,
    verify_marker_integrity,
)
from orchestrator.profiles import enable_in_profile, load_profile, save_profile
from orchestrator.schema import ItemStatus, SchemaError


def _seed_library(root: Path) -> None:
    (root / "library" / "agents" / "review").mkdir(parents=True, exist_ok=True)
    (root / "library" / "skills" / "review" / "code-check").mkdir(parents=True, exist_ok=True)
    (root / "library" / "skills" / "discipline" / "ponytail-review").mkdir(parents=True, exist_ok=True)

    (root / "library" / "agents" / "review" / "bug-hunter.md").write_text(
        """---
name: bug-hunter
version: 0.1.0
description: Finds subtle logic bugs without shell access.
permission_tier: T2
model: sonnet
skills:
  - code-check
egress: runner_only
status: library
context_budget:
  max_files_per_turn: 12
---

Look for off-by-one bugs and swallowed errors.
""",
        encoding="utf-8",
    )
    (root / "library" / "skills" / "review" / "code-check" / "SKILL.md").write_text(
        """---
name: code-check
version: 0.1.0
description: Systematic diff check skill.
disable_model_invocation: true
status: library
---

Check invariants and boundary conditions.
""",
        encoding="utf-8",
    )
    (root / "library" / "skills" / "discipline" / "ponytail-review" / "SKILL.md").write_text(
        """---
name: ponytail-review
version: 0.1.0
description: YAGNI diff bloat check.
disable_model_invocation: true
status: library
origin:
  type: upstream
  source: DietrichGebert/ponytail
  pinned_ref: v0.1.0
  license: MIT
---

Flag speculative abstractions while keeping validation and error checks intact.
""",
        encoding="utf-8",
    )


class CompilerAndGoldenTests(unittest.TestCase):
    def test_installed_target_golden_output_and_opt_in_agents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            repo = base / "repo"
            home = base / "home"
            repo.mkdir()
            home.mkdir()
            _seed_library(lib)

            # Compose ponytail-review onto bug-hunter + install code-check as free-standing skill
            enable_in_profile(
                lib,
                "review-prof",
                "bug-hunter",
                status=ItemStatus.ACTIVE,
                extra_skills=["ponytail-review"],
            )
            enable_in_profile(lib, "review-prof", "code-check", status=ItemStatus.ACTIVE)

            # Default install_agents is False -> no .claude/agents emitted
            rep1 = compile_installed(lib, "review-prof", repo, home_dir=home)
            self.assertFalse((repo / ".claude" / "agents" / "orch-bug-hunter.md").exists())
            self.assertTrue((repo / ".claude" / "skills" / "orch-code-check" / "SKILL.md").is_file())
            self.assertFalse((home / ".claude").exists())

            # Opt in to install_agents: true -> agent + composed skills compile
            prof = load_profile(lib, "review-prof")
            prof.install_agents = True
            save_profile(prof, lib / "profiles" / "review-prof.yaml")

            rep2 = compile_installed(lib, "review-prof", repo, home_dir=home)
            self.assertTrue(len(rep2.lossiness) >= 1)  # context_budget, egress, origin logged

            agent_path = repo / ".claude" / "agents" / "orch-bug-hunter.md"
            skill_path = repo / ".claude" / "skills" / "orch-code-check" / "SKILL.md"
            pony_path = repo / ".claude" / "skills" / "orch-ponytail-review" / "SKILL.md"

            self.assertTrue(agent_path.is_file())
            self.assertTrue(pony_path.is_file())

            agent_text = agent_path.read_text(encoding="utf-8")
            ok_marker, _, _ = verify_marker_integrity(agent_text)
            self.assertTrue(ok_marker)

            # Golden structure checks for Claude Code agent
            parts = agent_text.split("---\n", 2)
            agent_fm = yaml.safe_load(parts[1])
            self.assertEqual(agent_fm["name"], "orch-bug-hunter")
            self.assertEqual(agent_fm["tools"], ["Read", "Grep", "Glob"])
            self.assertEqual(agent_fm["disallowedTools"], ["Bash", "Write", "Edit"])
            self.assertEqual(agent_fm["permissionMode"], "plan")
            self.assertEqual(agent_fm["model"], "sonnet")
            self.assertEqual(agent_fm["skills"], ["orch-code-check", "orch-ponytail-review"])

            skill_text = skill_path.read_text(encoding="utf-8")
            skill_fm = yaml.safe_load(skill_text.split("---\n", 2)[1])
            self.assertEqual(skill_fm["name"], "orch-code-check")
            self.assertIs(skill_fm["disable-model-invocation"], True)

    def test_strict_mode_blocks_lossy_mapping_instead_of_silent_drop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            repo = base / "repo"
            repo.mkdir()
            _seed_library(lib)
            enable_in_profile(lib, "p1", "code-check", status=ItemStatus.ACTIVE)
            enable_in_profile(lib, "p1", "bug-hunter", status=ItemStatus.ACTIVE)
            prof = load_profile(lib, "p1")
            prof.install_agents = True
            save_profile(prof, lib / "profiles" / "p1.yaml")

            with self.assertRaises(SchemaError):
                compile_installed(lib, "p1", repo, strict=True)

    def test_never_overwrites_unmanaged_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            repo = base / "repo"
            repo.mkdir()
            _seed_library(lib)
            enable_in_profile(lib, "p1", "code-check", status=ItemStatus.ACTIVE)

            unmanaged = repo / ".claude" / "skills" / "orch-code-check" / "SKILL.md"
            unmanaged.parent.mkdir(parents=True, exist_ok=True)
            unmanaged.write_text("user custom unmanaged file\n", encoding="utf-8")

            with self.assertRaises(CompilerError):
                compile_installed(lib, "p1", repo)
            self.assertEqual(unmanaged.read_text(encoding="utf-8"), "user custom unmanaged file\n")

    def test_ephemeral_target_emits_agents_json_and_plugin_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            out = base / "eph"
            _seed_library(lib)
            enable_in_profile(lib, "p1", "bug-hunter", status=ItemStatus.CANDIDATE)

            compile_ephemeral(lib, "p1", out)
            agents_json = json.loads((out / "claude-agents.json").read_text(encoding="utf-8"))
            self.assertIn("orch-bug-hunter", agents_json)
            self.assertEqual(agents_json["orch-bug-hunter"]["tools"], ["Read", "Grep", "Glob"])
            self.assertTrue((out / "plugin" / ".claude-plugin" / "plugin.json").is_file())
            self.assertTrue((out / "plugin" / "agents" / "orch-bug-hunter.md").is_file())
            self.assertTrue((out / "plugin" / "skills" / "orch-code-check" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
