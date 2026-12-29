"""Tests for canonical schema parsing, validation, discovery, and profiles."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from orchestrator.discovery import discover_library
from orchestrator.profiles import disable_in_profile, enable_in_profile
from orchestrator.schema import AgentSpec, ItemStatus, PermissionTier, SchemaError, SkillSpec


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


VALID_AGENT = """---
name: sample-rev
version: 0.1.0
description: Sample reviewer agent.
permission_tier: T2
model: inherit
skills:
  - sample-skill
egress: runner_only
status: library
---

Review changes carefully.
"""

VALID_SKILL = """---
name: sample-skill
version: 0.1.0
description: Sample opt-in skill.
disable_model_invocation: true
status: library
---

Inspect diff line by line.
"""


class SchemaAndDiscoveryTests(unittest.TestCase):
    def test_examples_excluded_by_default_and_valid_when_included(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        default_cat = discover_library(repo_root, include_examples=False)
        self.assertEqual(default_cat.errors, [])
        self.assertNotIn("example-reviewer", default_cat.agents)
        self.assertNotIn("example-review", default_cat.skills)
        self.assertIn("ponytail-review", default_cat.skills)

        with_examples = discover_library(repo_root, include_examples=True)
        self.assertEqual(with_examples.errors, [])
        self.assertIn("example-reviewer", with_examples.agents)
        self.assertIn("example-review", with_examples.skills)

    def test_skill_requires_disable_model_invocation_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(
                Path(tmp) / "library" / "skills" / "review" / "bad-skill" / "SKILL.md",
                VALID_SKILL.replace("sample-skill", "bad-skill").replace(
                    "disable_model_invocation: true", "disable_model_invocation: false"
                ),
            )
            with self.assertRaises(SchemaError):
                SkillSpec.from_file(path, category="review")

    def test_agent_rejects_unknown_fields_and_name_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_field = _write(
                Path(tmp) / "sample-rev.md",
                VALID_AGENT.replace("status: library", "status: library\nunknown_key: 123"),
            )
            with self.assertRaises(SchemaError):
                AgentSpec.from_file(bad_field, category="review")

            mismatch = _write(Path(tmp) / "wrong-name.md", VALID_AGENT)
            with self.assertRaises(SchemaError):
                AgentSpec.from_file(mismatch, category="review")

    def test_duplicate_names_reported_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "library" / "agents" / "cat1" / "sample-rev.md", VALID_AGENT)
            _write(root / "library" / "agents" / "cat2" / "sample-rev.md", VALID_AGENT)
            cat = discover_library(root)
            self.assertEqual(len(cat.errors), 1)
            self.assertIn("Duplicate agent name 'sample-rev'", cat.errors[0])

    def test_enable_and_disable_profile_preserves_library(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "library" / "agents" / "rev" / "sample-rev.md", VALID_AGENT)
            _write(root / "library" / "skills" / "rev" / "sample-skill" / "SKILL.md", VALID_SKILL)

            prof, kind = enable_in_profile(
                root,
                "sprint",
                "sample-rev",
                status=ItemStatus.CANDIDATE,
                extra_skills=["sample-skill"],
            )
            self.assertEqual(kind, "agent")
            self.assertEqual(prof.agents[0].skills, ["sample-skill"])
            self.assertEqual(prof.agents[0].status, ItemStatus.CANDIDATE)

            prof, changed = disable_in_profile(root, "sprint", "sample-rev")
            self.assertTrue(changed)
            self.assertEqual(prof.agents, [])
            self.assertTrue((root / "library" / "agents" / "rev" / "sample-rev.md").is_file())

            with self.assertRaises(SchemaError):
                enable_in_profile(root, "p", "sample-rev")


if __name__ == "__main__":
    unittest.main()
