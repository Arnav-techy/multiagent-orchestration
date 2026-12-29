"""Security and validation tests for orchestrator.importer."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from orchestrator.importer import import_skills_from_source
from orchestrator.schema import SchemaError


def _make_skill(root: Path, name: str = "safe-skill", body: str = "Check code.\n") -> Path:
    skill_dir = root / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {name}\ndescription: Safe skill.\n---\n\n{body}",
        encoding="utf-8",
    )
    return skill_md


class FinalImporterTests(unittest.TestCase):
    def test_rejects_symlinks_leaving_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            secret = outside / "SKILL.md"
            secret.write_text("---\nname: evil\ndescription: x\n---\n\nsecret\n", encoding="utf-8")
            outside_license = outside / "LICENSE"
            outside_license.write_text("MIT License\n", encoding="utf-8")

            lib = base / "lib"

            # 1. Symlinked SKILL.md leaving checkout
            up1 = base / "up1"
            (up1 / "skills" / "evil").mkdir(parents=True)
            (up1 / "skills" / "evil" / "SKILL.md").symlink_to(secret)
            with self.assertRaises(SchemaError):
                import_skills_from_source(str(up1), lib)

            # 2. Symlinked skill directory leaving checkout
            up2 = base / "up2"
            (up2 / "skills").mkdir(parents=True)
            (up2 / "skills" / "evil").symlink_to(outside)
            with self.assertRaises(SchemaError):
                import_skills_from_source(str(up2), lib)

            # 3. Symlinked skills/ directory leaving checkout
            up3 = base / "up3"
            up3.mkdir(parents=True)
            (up3 / "skills").symlink_to(outside)
            with self.assertRaises(SchemaError):
                import_skills_from_source(str(up3), lib)

            # 4. Symlinked LICENSE leaving checkout
            up4 = base / "up4"
            _make_skill(up4)
            (up4 / "LICENSE").symlink_to(outside_license)
            with self.assertRaises(SchemaError):
                import_skills_from_source(str(up4), lib)

            self.assertFalse(lib.exists())

    def test_validates_category_and_skill_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upstream = base / "upstream"
            lib = base / "lib"
            _make_skill(upstream, "good-skill")

            for bad_cat in ("../escape", "Bad_Cat", "a/b", "x", ""):
                with self.assertRaises(SchemaError, msg=bad_cat):
                    import_skills_from_source(str(upstream), lib, category=bad_cat)

            for bad_skill in ("../escape", "Bad_Skill", "a/b", "x"):
                with self.assertRaises(SchemaError, msg=bad_skill):
                    import_skills_from_source(str(upstream), lib, skill_names=[bad_skill])

            _make_skill(upstream, "Bad_Dir")
            with self.assertRaises(SchemaError):
                import_skills_from_source(str(upstream), lib)

            self.assertFalse(lib.exists())

    def test_rejects_disallowed_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "lib"
            bad_sources = (
                "",
                "   ",
                "http://example.com/repo.git",
                "git://example.com/repo.git",
                "ftp://example.com/repo.git",
                "file:///tmp/some-repo",
                "ext::sh -c touch /tmp/pwn",
                "--upload-pack=sh",
                "git@no-colon",
                str(Path(tmp) / "does-not-exist"),
            )
            for src in bad_sources:
                with self.assertRaises(SchemaError, msg=src):
                    import_skills_from_source(src, lib)

    def test_remote_clone_disables_ext_and_uses_double_dash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "lib"
            for url in (
                "https://example.com/org/repo.git",
                "ssh://git@example.com/org/repo.git",
                "git@github.com:org/repo.git",
            ):
                seen: list[list[str]] = []

                def fake_run(cmd: list[str], **kwargs):
                    seen.append(list(cmd))
                    dest = Path(cmd[-1])
                    _make_skill(dest, "remote-skill")
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                with (
                    patch("orchestrator.importer.subprocess.run", side_effect=fake_run),
                    patch("orchestrator.importer.subprocess.check_output", return_value="deadbeef\n"),
                ):
                    rep = import_skills_from_source(url, lib, category="imported")

                self.assertEqual(rep.pinned_ref, "deadbeef")
                self.assertEqual(len(seen), 1)
                cmd = seen[0]
                self.assertIn("protocol.ext.allow=never", cmd)
                self.assertEqual(cmd[cmd.index(url) - 1], "--")

            # Option injection via ref is rejected before calling git
            with self.assertRaises(SchemaError):
                import_skills_from_source("https://example.com/org/repo.git", lib, ref="--upload-pack=evil")

    def test_local_git_checkout_imports_and_pins_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upstream = base / "upstream"
            lib = base / "lib"
            _make_skill(upstream, "local-skill")
            (upstream / "LICENSE").write_text("MIT License\n", encoding="utf-8")
            subprocess.run(["git", "init", str(upstream)], check=True, capture_output=True, timeout=15)
            subprocess.run(["git", "-C", str(upstream), "config", "user.email", "t@e.com"], check=True, timeout=15)
            subprocess.run(["git", "-C", str(upstream), "config", "user.name", "T"], check=True, timeout=15)
            subprocess.run(["git", "-C", str(upstream), "add", "."], check=True, timeout=15)
            subprocess.run(["git", "-C", str(upstream), "commit", "-m", "init"], check=True, capture_output=True, timeout=15)
            expected_head = subprocess.check_output(
                ["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True, timeout=15
            ).strip()

            rep = import_skills_from_source(str(upstream), lib, category="imported")
            self.assertEqual(rep.pinned_ref, expected_head)
            self.assertEqual(rep.license_name, "MIT")
            self.assertTrue((lib / "library" / "skills" / "imported" / "local-skill" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
