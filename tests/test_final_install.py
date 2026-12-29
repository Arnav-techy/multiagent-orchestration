"""Final install, uninstall, path-with-spaces, and file-safety tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest

from orchestrator.compiler import CompilerError, compile_installed
from orchestrator.init_repo import init_target_repo
from orchestrator.profiles import enable_in_profile
from orchestrator.schema import ItemStatus
from orchestrator.uninstall import uninstall_repo
from tests.test_compiler_and_golden import _seed_library

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install-cli.sh"


def _env(home: Path, path_prefix: Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "ORCH_LIBRARY"}
    env["HOME"] = str(home)
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}:{env.get('PATH', '')}"
    return env


def _run_install(home: Path, *args: str, script: Path = INSTALL_SCRIPT, env_extra: dict[str, str] | None = None):
    env = _env(home)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["bash", str(script), *args], env=env, capture_output=True, text=True, timeout=15)


class InstallScriptTests(unittest.TestCase):
    def test_clean_repeat_install_and_uninstall_preserve_other_skill_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            skills_json = home / ".gemini" / "config" / "skills.json"
            skills_json.parent.mkdir(parents=True)
            other = {"path": "/user/custom/skills"}
            skills_json.write_text(json.dumps({"entries": [other]}), encoding="utf-8")

            self.assertEqual(_run_install(home, "--global-antigravity-dispatchers").returncode, 0)
            self.assertEqual(_run_install(home, "--global-antigravity-dispatchers").returncode, 0)
            plugin_dir = home / ".gemini" / "config" / "plugins" / "orch-team"
            self.assertTrue((home / ".local" / "bin" / "agentmaxxing").is_file())
            self.assertTrue((plugin_dir / "plugin.json").is_file())
            entries = json.loads(skills_json.read_text(encoding="utf-8"))["entries"]
            self.assertEqual(entries.count({"path": str(REPO_ROOT / "skills")}), 1)
            self.assertIn(other, entries)

            ru = _run_install(home, "--uninstall-antigravity-dispatchers")
            self.assertEqual(ru.returncode, 0, ru.stderr)
            self.assertFalse(plugin_dir.exists())
            self.assertEqual(json.loads(skills_json.read_text(encoding="utf-8"))["entries"], [other])

    def test_paths_with_spaces_install_run_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home, repo_copy = base / "my home dir", base / "my orch repo"
            for name in ("scripts", "orchestrator", "runner", "evals", "library", "skills"):
                ignore = shutil.ignore_patterns("fixtures", "__pycache__") if name == "evals" else None
                shutil.copytree(REPO_ROOT / name, repo_copy / name, ignore=ignore)
            script = repo_copy / "scripts" / "install-cli.sh"

            r1 = _run_install(home, "--global-antigravity-dispatchers", script=script)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            rl = subprocess.run(
                [str(home / ".local" / "bin" / "agentmaxxing"), "list"],
                env=_env(home),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(rl.returncode, 0, rl.stderr)
            self.assertIn("Agents (11):", rl.stdout)

            ru = _run_install(home, "--uninstall-antigravity-dispatchers", script=script)
            self.assertEqual(ru.returncode, 0, ru.stderr)
            self.assertFalse((home / ".gemini" / "config" / "plugins" / "orch-team").exists())
            self.assertFalse((home / ".gemini" / "config" / "skills.json").exists())

    def test_uninstall_preserves_other_keys_in_skills_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            skills_json = home / ".gemini" / "config" / "skills.json"
            skills_json.parent.mkdir(parents=True)
            skills_json.write_text(
                json.dumps({"userSetting": True, "entries": [{"path": str(REPO_ROOT / "skills")}]}),
                encoding="utf-8",
            )
            ru = _run_install(home, "--uninstall-antigravity-dispatchers")
            self.assertEqual(ru.returncode, 0, ru.stderr)
            self.assertTrue(skills_json.is_file(), "skills.json with userSetting was deleted")
            self.assertTrue(json.loads(skills_json.read_text(encoding="utf-8"))["userSetting"])

    def test_install_missing_pyyaml_leaves_no_broken_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, fake_bin = Path(tmp) / "home", Path(tmp) / "bin"
            fake_bin.mkdir()
            py = fake_bin / "python3"
            py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            py.chmod(0o755)
            res = _run_install(home, env_extra=_env(home, fake_bin))
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse((home / ".local" / "bin" / "agentmaxxing").exists(), "left broken agentmaxxing wrapper")

    def test_install_missing_python3_reports_python_not_pyyaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, tiny_bin = Path(tmp) / "home", Path(tmp) / "bin"
            tiny_bin.mkdir()
            for tool in ("bash", "dirname", "mkdir", "cat", "chmod"):
                found = shutil.which(tool)
                if found:
                    (tiny_bin / tool).symlink_to(found)
            res = _run_install(home, env_extra={"PATH": str(tiny_bin)})
            self.assertNotEqual(res.returncode, 0)
            self.assertNotIn("PyYAML is required", res.stderr)

    def test_install_refuses_to_overwrite_unrelated_orch_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            orch_bin = home / ".local" / "bin" / "orch"
            orch_bin.parent.mkdir(parents=True)
            orch_bin.write_text("#!/bin/sh\necho user-tool\n", encoding="utf-8")
            orch_bin.chmod(0o755)
            res = _run_install(home)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(orch_bin.read_text(encoding="utf-8"), "#!/bin/sh\necho user-tool\n", f"rc={res.returncode}")
            self.assertNotIn("was kept until you test agentmaxxing", res.stdout)

    def test_install_replaces_legacy_orch_wrapper_and_blocks_planted_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home, untrusted = base / "my home", base / "untrusted"
            untrusted.mkdir()
            marker = base / "pwned"
            (untrusted / "yaml.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\nraise RuntimeError('planted yaml')\n",
                encoding="utf-8",
            )
            orch_bin = home / ".local" / "bin" / "orch"
            orch_bin.parent.mkdir(parents=True)
            orch_bin.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'export ORCH_LIBRARY="${{ORCH_LIBRARY:-{REPO_ROOT}}}"\n'
                f'export PYTHONPATH="{REPO_ROOT}${{PYTHONPATH:+:${{PYTHONPATH}}}}"\n'
                'exec python3 -m orchestrator.cli "$@"\n',
                encoding="utf-8",
            )
            orch_bin.chmod(0o755)
            res = _run_install(home)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("was kept until you test agentmaxxing", res.stdout)
            replaced = orch_bin.read_text(encoding="utf-8")
            self.assertIn(f'exec "{home / ".local" / "bin" / "agentmaxxing"}" "$@"', replaced)
            self.assertNotIn("-m orchestrator.cli", replaced)
            rl = subprocess.run(
                [str(orch_bin), "list"], cwd=str(untrusted), env=_env(home), capture_output=True, text=True, timeout=15
            )
            self.assertEqual(rl.returncode, 0, rl.stderr)
            self.assertIn("Agents (11):", rl.stdout)
            self.assertFalse(marker.exists(), "legacy orch wrapper ran planted yaml.py")

    def test_install_does_not_replace_symlinked_orch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            target = base / "real-orch"
            original = '#!/usr/bin/env bash\nexport ORCH_LIBRARY=/x\nexec python3 -m orchestrator.cli "$@"\n'
            target.write_text(original, encoding="utf-8")
            target.chmod(0o755)
            orch_bin = home / ".local" / "bin" / "orch"
            orch_bin.parent.mkdir(parents=True)
            orch_bin.symlink_to(target)
            res = _run_install(home)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(orch_bin.is_symlink())
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_install_notices_missing_sandbox_tools_without_failing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, fake_bin = Path(tmp) / "home", Path(tmp) / "bin"
            fake_bin.mkdir()
            for tool in ("bash", "dirname", "mkdir", "cat", "chmod", "python3"):
                found = shutil.which(tool)
                self.assertIsNotNone(found, tool)
                (fake_bin / tool).symlink_to(found)
            env = {"HOME": str(home), "PATH": str(fake_bin)}

            r_both = _run_install(home, env_extra=env)
            self.assertEqual(r_both.returncode, 0, r_both.stderr)
            self.assertIn("bwrap", r_both.stderr)
            self.assertIn("dbus-daemon", r_both.stderr)
            self.assertIn("sandbox", r_both.stderr.lower())

            fake_bwrap = fake_bin / "bwrap"
            fake_bwrap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bwrap.chmod(0o755)
            r_one = _run_install(home, env_extra=env)
            self.assertEqual(r_one.returncode, 0, r_one.stderr)
            self.assertNotIn("bwrap", r_one.stderr)
            self.assertIn("dbus-daemon", r_one.stderr)

            for tool in ("dbus-daemon", "gnome-keyring-daemon"):
                (fake_bin / tool).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (fake_bin / tool).chmod(0o755)
            r_none = _run_install(home, env_extra=env)
            self.assertEqual(r_none.returncode, 0, r_none.stderr)
            self.assertNotIn("bwrap", r_none.stderr)
            self.assertNotIn("dbus-daemon", r_none.stderr)
            self.assertNotIn("gnome-keyring", r_none.stderr)

    def test_install_missing_pyyaml_reports_pyyaml_and_leaves_no_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, fake_bin = Path(tmp) / "home", Path(tmp) / "bin"
            fake_bin.mkdir()
            py = fake_bin / "python3"
            py.write_text(
                "#!/bin/sh\ncase \"$*\" in *yaml*) exit 1;; *) exit 0;; esac\n",
                encoding="utf-8",
            )
            py.chmod(0o755)
            res = _run_install(home, env_extra=_env(home, fake_bin))
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("PyYAML is required", res.stderr)
            self.assertFalse((home / ".local" / "bin" / "agentmaxxing").exists())

    def test_install_blocks_planted_yaml_py_and_empty_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home, untrusted = base / "home", base / "untrusted"
            untrusted.mkdir()
            marker = base / "pwned"
            (untrusted / "yaml.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\nraise RuntimeError('planted yaml imported')\n",
                encoding="utf-8",
            )
            r1 = _run_install(home)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            cli_bin = str(home / ".local" / "bin" / "agentmaxxing")
            for pp in (None, "", ":", "::/nonexistent::"):
                env = _env(home)
                if pp is None:
                    env.pop("PYTHONPATH", None)
                else:
                    env["PYTHONPATH"] = pp
                res = subprocess.run(
                    [cli_bin, "list"],
                    cwd=str(untrusted),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(res.returncode, 0, f"pp={pp!r} stderr={res.stderr}")
                self.assertIn("Agents (11):", res.stdout)
                self.assertFalse(marker.exists(), f"planted yaml.py ran with PYTHONPATH={pp!r}")

    def test_install_refuses_python_without_dash_p(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, fake_bin = Path(tmp) / "home", Path(tmp) / "bin"
            fake_bin.mkdir()
            py = fake_bin / "python3"
            py.write_text("#!/bin/sh\ncase \"$1\" in -P) exit 2;; *) exit 0;; esac\n", encoding="utf-8")
            py.chmod(0o755)
            res = _run_install(home, env_extra=_env(home, fake_bin))
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("-P", res.stderr)
            self.assertFalse((home / ".local" / "bin" / "agentmaxxing").exists())


class CompilerAndUninstallSafetyTests(unittest.TestCase):
    def test_repeat_build_narrower_engine_preserves_manifest_and_rebuilds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib, repo = Path(tmp) / "lib", Path(tmp) / "repo"
            repo.mkdir()
            _seed_library(lib)
            enable_in_profile(lib, "p1", "code-check", status=ItemStatus.ACTIVE)

            compile_installed(lib, "p1", repo, engines=("codex",))
            compile_installed(lib, "p1", repo, engines=("claude",))
            openai_yaml = repo / ".codex" / "skills" / "orch-code-check" / "agents" / "openai.yaml"
            self.assertTrue(openai_yaml.is_file())
            compile_installed(lib, "p1", repo, engines=("codex",))
            uninstall_repo(repo)
            self.assertFalse(openai_yaml.exists())
            self.assertFalse((repo / ".claude" / "skills" / "orch-code-check" / "SKILL.md").exists())

    def test_uninstall_preserves_edited_orchignore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            init_target_repo(repo)
            orchignore = repo / ".orchignore"
            edited = orchignore.read_text(encoding="utf-8") + "internal_secrets/\n"
            orchignore.write_text(edited, encoding="utf-8")
            uninstall_repo(repo, force=False)
            self.assertTrue(orchignore.is_file(), "edited .orchignore was silently deleted")
            self.assertEqual(orchignore.read_text(encoding="utf-8"), edited)

    def test_rebuild_protects_hand_edited_generated_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib, repo = Path(tmp) / "lib", Path(tmp) / "repo"
            repo.mkdir()
            _seed_library(lib)
            enable_in_profile(lib, "p1", "code-check", status=ItemStatus.ACTIVE)
            compile_installed(lib, "p1", repo, engines=("claude",))
            skill_md = repo / ".claude" / "skills" / "orch-code-check" / "SKILL.md"
            skill_md.write_text(skill_md.read_text(encoding="utf-8") + "\n# user edit\n", encoding="utf-8")
            with self.assertRaises(CompilerError):
                compile_installed(lib, "p1", repo, engines=("claude",))

    def test_compile_blocks_broken_symlink_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib, repo, outside = Path(tmp) / "lib", Path(tmp) / "repo", Path(tmp) / "outside"
            repo.mkdir()
            outside.mkdir()
            _seed_library(lib)
            enable_in_profile(lib, "p1", "code-check", status=ItemStatus.ACTIVE)
            skill_md = repo / ".claude" / "skills" / "orch-code-check" / "SKILL.md"
            skill_md.parent.mkdir(parents=True)
            escaped = outside / "escaped.md"
            skill_md.symlink_to(escaped)
            with self.assertRaises(CompilerError):
                compile_installed(lib, "p1", repo, engines=("claude",))
            self.assertFalse(escaped.exists(), "wrote through broken symlink outside repo")

    def test_pyproject_documents_script_install_and_omits_wheel_data(self) -> None:
        raw = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        data = tomllib.loads(raw)
        tool_st = data.get("tool", {}).get("setuptools", {})
        includes = tool_st.get("packages", {}).get("find", {}).get("include", [])
        self.assertFalse(tool_st.get("package-data"))
        self.assertFalse(tool_st.get("data-files"))
        self.assertFalse(any("library" in p for p in includes))
        self.assertIn("scripts/install-cli.sh", raw)
        self.assertIn("not supported", raw.lower())

    def test_dispatcher_skills_use_relative_library_and_keep_metadata(self) -> None:
        for name in ("orch-review", "orch-room", "orch-skills", "orch-squad"):
            text = (REPO_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("orch ", text, name)
            self.assertNotIn("/home/arnav/", text, name)
            self.assertIn("disable-model-invocation: true", text, name)
            self.assertIn("../../library", text, name)
            self.assertIn("ORCH_LIBRARY", text, name)
        squad_text = (REPO_ROOT / "skills" / "orch-squad" / "SKILL.md").read_text(encoding="utf-8")
        for agent in (
            "orch-system-design-engineer",
            "orch-ui-designer",
            "orch-frontend-developer",
            "orch-backend-developer",
            "orch-senior-developer",
            "orch-frontend-tester",
            "orch-backend-tester",
            "orch-security-auditor",
            "orch-devops-engineer",
            "orch-code-reviewer",
            "orch-helper",
        ):
            self.assertIn(agent, squad_text)
        exec_section = squad_text.split("## Execution", 1)[1].split("\n\nOptional", 1)[0].strip().splitlines()
        self.assertIn("agentmaxxing trust <project folder> --check", exec_section[0])
        self.assertIn("Run agentmaxxing checkpoint --repo <project folder> and tell the user the id. If it fails, stop.", exec_section[1])
        self.assertIn("Tell the user that agentmaxxing undo puts every file back.", exec_section[-1])
        self.assertIn(
            "never run git reset --hard, git clean, git checkout of files, git stash, git push, or rm -rf in the user's repo; never delete a file you did not create without asking.",
            squad_text.lower(),
        )


if __name__ == "__main__":
    unittest.main()
