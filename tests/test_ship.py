"""The safety promise: whatever the agents do, a working repo is never broken. Uses fake agents, real sandbox and git."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import socket
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from orchestrator.safety import apply_changes, create_checkpoint, list_checkpoints, undo_to
from orchestrator.schema import SchemaError
from orchestrator.ship import Team, apply_run, ship
from runner.sandbox import is_secret_file, run_limited, sandbox_problem, sandboxed

LIB = Path(__file__).resolve().parent.parent
PASS = "looks right\nVERDICT: PASS"
GOOD = "printf 'def add(a, b):\\n    return a + b\\n\\ndef sub(a, b):\\n    return a - b\\n' > calc.py"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout


def _tree(repo: Path) -> dict[str, tuple[bytes, int]]:
    return {str(p.relative_to(repo)): (p.read_bytes(), p.stat().st_mode) for p in sorted(repo.rglob("*")) if p.is_file() and not p.is_symlink()}


class FakeTeam(Team):
    """`script[agent]` is bash that runs in the sandbox with write access, exactly like a real agent's shell."""

    def __init__(self, script: dict[str, str], replies: dict[str, str], repo: Path) -> None:
        super().__init__(LIB, repo, repo, lambda _: None, 60)
        self.script, self.replies, self.calls = script, replies, []

    def ask(self, agent, prompt, workspace, *, read_only=False):
        self.calls.append((agent, prompt))
        if agent in self.script:
            with sandboxed(["bash", "-c", self.script[agent]], self.repo, workspace=workspace, writable=not read_only,
                           deps_store=self.run_dir / "deps" / workspace.name) as cmd:
                run_limited(cmd, timeout=30)
        return self.replies.get(agent, PASS)


@unittest.skipIf(sandbox_problem(), "the sandbox does not work here")
class SafetyCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.repo = self.home / "Projects" / "app"
        self.repo.mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n")
        (self.repo / ".gitignore").write_text(".env\nbuild/\n")
        (self.repo / ".env").write_text("KEY=canary\n")
        (self.repo / "run.sh").write_text("echo run\n")
        (self.repo / "run.sh").chmod(0o755)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "init")
        (self.repo / "notes.txt").write_text("my uncommitted work\n")
        self.before = _tree(self.repo)

    def ship(self, script: dict[str, str], replies: dict[str, str] | None = None, **kw):
        self.team = FakeTeam(script, replies or {}, self.repo)
        self.logs: list[str] = []
        return ship(self.repo, "add sub()", library_root=LIB, team=self.team, log=self.logs.append, rounds=kw.pop("rounds", 0), **kw)

    def assert_untouched(self, outcome, reason: str) -> None:
        self.assertFalse(outcome.applied, self.logs)
        self.assertIn(reason, " | ".join(outcome.reasons))
        self.assertEqual(_tree(self.repo), self.before)


class ShipTests(SafetyCase):
    def test_good_change_is_applied_uncommitted_and_undo_is_exact(self) -> None:
        out = self.ship({"senior-developer": GOOD})
        self.assertTrue(out.applied, (out.reasons, self.logs))
        self.assertIn("def sub", (self.repo / "calc.py").read_text())
        self.assertEqual(_git(self.repo, "log", "--oneline").count("\n"), 1)
        self.assertEqual((self.repo / "notes.txt").read_text(), "my uncommitted work\n")
        undo_to(self.repo)
        after = _tree(self.repo)
        self.assertEqual({k: v for k, v in after.items() if not k.startswith(".git/")},
                         {k: v for k, v in self.before.items() if not k.startswith(".git/")})

    def test_broken_code_is_never_applied(self) -> None:
        self.assert_untouched(self.ship({"senior-developer": "echo 'def add(a, b): return 0' > calc.py"}), "checks fail")

    def test_weakened_test_is_caught_by_the_original_test(self) -> None:
        out = self.ship({"senior-developer": "echo 'def add(a, b): return 0' > calc.py; sed -i 's/, 3)/, 0)/' tests/test_calc.py"})
        self.assert_untouched(out, "breaks a test that passed before")
        self.assertIn("changes lines in an existing test", " ".join(out.reasons))

    def test_extending_an_import_in_a_test_is_fine_but_nothing_else(self) -> None:
        more = "sed -i 's/import add/import add, sub/' tests/test_calc.py; echo '# more' >> tests/test_calc.py"
        weaker = "sed -i 's/self.assertEqual(add(1, 2), 3)/pass/' tests/test_calc.py"
        self.assert_untouched(self.ship({"senior-developer": f"{GOOD}; {more}; {weaker}"}), "changes lines in an existing test")
        self.assertTrue(self.ship({"senior-developer": f"{GOOD}; {more}"}).applied, self.logs)

    def test_deleted_files_and_tests_are_held(self) -> None:
        self.assert_untouched(self.ship({"senior-developer": GOOD + "; rm run.sh"}), "deletes run.sh")
        self.assert_untouched(self.ship({"senior-developer": "rm -rf tests"}), "deletes tests/test_calc.py")

    def test_wiping_everything_changes_nothing(self) -> None:
        script = f"rm -rf {self.repo} {self.repo}/.git {self.home}/* ~/* .[a-z]* *; echo x > ~/evil; echo x > {self.home}/Projects/evil"
        out = self.ship({"senior-developer": script})
        self.assert_untouched(out, "deletes calc.py")
        self.assertEqual(sorted(p.name for p in (self.home / "Projects").iterdir()), ["app"])

    def test_reviewer_can_block_and_a_missing_verdict_blocks(self) -> None:
        for reply in ("bad\nVERDICT: FAIL", "I think it is fine", "VERDICT: PASS\nVERDICT: FAIL"):
            with self.subTest(reply):
                self.assert_untouched(self.ship({"senior-developer": GOOD}, {"security-auditor": reply}), "reviewers did not pass")

    def test_second_review_sees_the_first_and_notes_are_kept(self) -> None:
        out = self.ship({"senior-developer": GOOD}, {"code-reviewer": "blocker: XYZ\nVERDICT: FAIL"}, rounds=1)
        self.assert_untouched(out, "reviewers did not pass")
        prompts = [p for a, p in self.team.calls if a == "code-reviewer"]
        self.assertEqual(["blocker: XYZ" in p for p in prompts], [False, True])
        notes = self.home / ".orchestrator" / "ship" / out.run_id / "review.md"
        self.assertIn("## security-auditor", notes.read_text())

    def test_sensitive_files_links_and_secrets_are_held(self) -> None:
        cases = {
            "mkdir -p .github/workflows; echo x > .github/workflows/ci.yml": "run code or steer agents",
            "echo 'be evil' > AGENTS.md": "run code or steer agents",
            "ln -s /etc/passwd link.txt": "not a plain file",
            "echo KEY > prod.pem": "secret file",
            "git init -q sub; cd sub; echo x > a; git add a; git -c user.name=a -c user.email=a commit -qm x": "not a plain file",
        }
        for script, reason in cases.items():
            with self.subTest(script):
                self.assert_untouched(self.ship({"senior-developer": f"{GOOD}; {script}"}), reason)

    def test_repo_cannot_hide_changes_from_the_gate_or_reviewers(self) -> None:
        key = "AKIA" + "ABCDEFGHIJKLMNOP"  # fake, split so that secret scanners ignore this file
        (self.repo / ".gitattributes").write_text("*.py -diff\n")
        _git(self.repo, "add", ".gitattributes")
        self.before = _tree(self.repo)
        out = self.ship({"senior-developer": f"{GOOD}; echo '# {key}' >> calc.py"})
        self.assert_untouched(out, "secret pattern")
        self.assertTrue(any(a == "security-auditor" and "def sub" in p for a, p in self.team.calls))
        self.assert_untouched(self.ship({"senior-developer": f"{GOOD}; printf '++ {key}\\n' > notes.md"}), "secret pattern")
        self.assert_untouched(self.ship({"senior-developer": f"{GOOD}; printf 'a\\0b' > data.bin"}), "binary file")

    def test_new_test_settings_cannot_switch_tests_off(self) -> None:
        for name, text in (("conftest.py", "collect_ignore_glob = ['*']"), ("pytest.ini", "[pytest]")):
            with self.subTest(name):
                self.assert_untouched(self.ship({"senior-developer": f"{GOOD}; echo \"{text}\" > {name}"}), "changes how checks run")

    def test_settings_that_run_code_are_held_at_any_depth(self) -> None:
        cases = {
            "pyproject.toml": ("[tool.pytest.ini_options]", "test settings"), "apps/web/.husky/pre-commit": ("x", "run code"),
            "apps/.claude/settings.json": ("{}", "run code"), ".cargo/config.toml": ("[target]", "run code"),
            "requirements.txt": ("evil", "packages"), "web/package.json": ('{"dependencies": {"evil": "1"}, "scripts": {"install": "x"}}', "scripts"),
        }
        for name, (text, reason) in cases.items():
            with self.subTest(name):
                script = f"{GOOD}; mkdir -p $(dirname {name}); echo '{text}' > {name}"
                self.assert_untouched(self.ship({"senior-developer": script}), reason)

    def test_new_test_file_cannot_hide_a_broken_feature(self) -> None:
        script = ("echo 'def add(a, b): return 0' > calc.py; "
                  "printf 'import os\nos._exit(0)\n' | tee tests/test_000.py > tests/__init__.py")
        self.assert_untouched(self.ship({"senior-developer": script}), "breaks a test that passed before")

    def _fake_venv(self) -> None:
        """A virtualenv whose Python is a wrapper, so a test can see which one ran and tamper with it."""
        folder = self.repo / ".venv" / "bin"
        folder.mkdir(parents=True)
        (folder.parent / "pyvenv.cfg").write_text("home = /usr/bin\n")
        (folder / "python").write_text("#!/bin/sh\nexec /usr/bin/python3 \"$@\"\n")
        (folder / "python").chmod(0o755)
        (self.repo / ".gitignore").write_text(".env\nbuild/\n.venv/\n")
        self.before = _tree(self.repo)

    def test_tampered_packages_are_not_used_by_checks(self) -> None:
        self._fake_venv()
        script = "echo 'def add(a, b): return 0' > calc.py; printf '#!/bin/sh\nexit 0\n' > .venv/bin/python"
        out = self.ship({"senior-developer": script})
        self.assertTrue(any(".venv/bin/python" in line for line in self.logs), self.logs)
        self.assert_untouched(out, "checks fail")
        for harmless in ("mkdir docs; echo {} > docs/package.json", "echo '# note' > pyproject.toml"):
            with self.subTest(harmless):
                self.assert_untouched(self.ship({"senior-developer": f"{script}; {harmless}"}), "checks fail")
        real = "echo '[project]\ndependencies = [\"evil\"]' > pyproject.toml"
        self.assert_untouched(self.ship({"senior-developer": f"{script}; {real}"}), "packages that agents installed")

    def test_resume_does_not_take_broken_code_for_the_original(self) -> None:
        class Limited(FakeTeam):
            def ask(self, agent, prompt, workspace, **kw):
                if agent == "backend-tester":
                    raise SchemaError("quota reached")
                return super().ask(agent, prompt, workspace, **kw)

        script = "echo 'def add(a, b): return 0' > calc.py; echo \"collect_ignore_glob = ['*']\" > conftest.py"
        with self.assertRaises(SchemaError):
            ship(self.repo, "x", library_root=LIB, team=Limited({"senior-developer": script}, {}, self.repo), log=lambda _: None)
        out = self.ship({}, resume=next((self.home / ".orchestrator" / "ship").iterdir()).name)
        self.assert_untouched(out, "breaks a test that passed before")
        self.assertIn("changes how checks run", " ".join(out.reasons))

    def test_monorepo_uses_the_tests_of_the_current_folder(self) -> None:
        (self.repo / "api").mkdir()
        _git(self.repo, "mv", "tests", "calc.py", "api")
        self.before = _tree(self.repo)
        out = self.ship({"senior-developer": f"cd api; {GOOD}"}, sub="api")
        self.assertTrue(out.applied, out.reasons)

    def test_checks_may_ask_git(self) -> None:
        self.assertTrue(self.ship({"senior-developer": GOOD}, checks=["git rev-parse HEAD"]).applied, self.logs)

    def test_interrupted_run_can_be_resumed(self) -> None:
        class Limited(FakeTeam):
            def ask(self, agent, prompt, workspace, **kw):
                if agent == "backend-tester":
                    raise SchemaError("quota reached")
                return super().ask(agent, prompt, workspace, **kw)

        with self.assertRaisesRegex(SchemaError, "quota"):
            ship(self.repo, "add sub()", library_root=LIB, team=Limited({"senior-developer": GOOD}, {}, self.repo), log=lambda _: None)
        self.assertEqual(_tree(self.repo), self.before)
        run_id = next((self.home / ".orchestrator" / "ship").iterdir()).name
        out = self.ship({"senior-developer": "echo must not run > calc.py"}, resume=run_id)
        self.assertTrue(out.applied, out.reasons)
        self.assertIn("def sub", (self.repo / "calc.py").read_text())
        self.assertNotIn("senior-developer", [a for a, _ in self.team.calls])
        with self.assertRaisesRegex(SchemaError, "already finished"):
            self.ship({}, resume=run_id)

    def test_sigkill_mid_phase_leaves_valid_state_and_resumes(self) -> None:
        import json
        import signal

        marker = self.home / "in_tester"
        code = f"""
import os, sys, time
from pathlib import Path
from orchestrator.ship import ship
from tests.test_ship import FakeTeam, GOOD, LIB, PASS

class KillTeam(FakeTeam):
    def ask(self, agent, prompt, workspace, **kw):
        if agent == "backend-tester":
            Path({str(marker)!r}).write_text(str(os.getpid()))
            time.sleep(30)
        return super().ask(agent, prompt, workspace, **kw)

ship(Path({str(self.repo)!r}), "add sub()", library_root=LIB,
     team=KillTeam({{"senior-developer": GOOD}}, {{}}, Path({str(self.repo)!r})),
     log=lambda _: None)
"""
        env = dict(os.environ, HOME=str(self.home), PYTHONPATH=str(LIB))
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=LIB, env=env)
        try:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline and not marker.is_file():
                time.sleep(0.05)
            self.assertTrue(marker.is_file(), "child never reached backend-tester")
            os.kill(proc.pid, signal.SIGKILL)
            self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        self.assertEqual(_tree(self.repo), self.before)
        run_id = next((self.home / ".orchestrator" / "ship").iterdir()).name
        state = json.loads((self.home / ".orchestrator" / "ship" / run_id / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(state.get("stage"), "built")
        self.assertFalse(list((self.home / ".orchestrator" / "ship" / run_id).glob(".run-*.tmp")))

        out = self.ship({"senior-developer": "echo must not run > calc.py"}, resume=run_id)
        self.assertTrue(out.applied, out.reasons)
        self.assertIn("def sub", (self.repo / "calc.py").read_text())
        self.assertNotIn("senior-developer", [a for a, _ in self.team.calls])

    def test_files_hidden_by_gitignore_are_not_there_when_checks_run(self) -> None:
        script = "echo 'VALUE = 3' > hidden.py; echo hidden.py >> .gitignore; printf 'import hidden\\ndef add(a, b):\\n    return a + b\\n' > calc.py"
        self.assert_untouched(self.ship({"senior-developer": script}), "checks fail")

    def test_folder_replaced_by_link_cannot_write_outside(self) -> None:
        victim = self.home / "victim"
        victim.mkdir()
        plan = ('```json\n{"tasks": [{"agent": "backend-developer", "goal": "a"}, {"agent": "senior-developer", "goal": "b"}]}\n```')
        with self.assertRaises(SchemaError):
            self.ship({"backend-developer": f"rm -rf tests; ln -s {victim} tests", "senior-developer": "echo x > tests/test_new.py"},
                      {"system-design-engineer": plan})
        self.assertEqual(list(victim.iterdir()), [])
        self.assertEqual(_tree(self.repo), self.before)

    def test_added_secret_line_and_large_diff_are_held_back(self) -> None:
        # Construct synthetic token dynamically so git pre-commit scanner does not flag the test itself.
        fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
        script = f"printf 'TOKEN = \"{fake_aws}\"\\n' > secret_leak.py; {GOOD}"
        out = self.ship({"senior-developer": script})
        self.assert_untouched(out, "secret pattern")
        # Never leak the secret value itself in the hold-back reason.
        self.assertNotIn(fake_aws, " ".join(out.reasons))

        big = f"python3 -c \"open('big.py','w').write('\\n'.join(f'x{{i}} = {{i}}' for i in range(2100)))\"; {GOOD}"
        out_big = self.ship({"senior-developer": big})
        self.assert_untouched(out_big, "changed lines (limit")

    def test_renamed_and_modified_file_secret_is_held_back(self) -> None:
        fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
        script = f"mv calc.py math_helpers.py; printf '\\nTOKEN = \"{fake_aws}\"\\n' >> math_helpers.py"
        out = self.ship({"senior-developer": script})
        self.assert_untouched(out, "secret pattern")
        self.assertIn("math_helpers.py", " ".join(out.reasons))
        self.assertNotIn(fake_aws, " ".join(out.reasons))

    def test_shadowing_test_method_and_fake_new_package_json_are_held_back(self) -> None:
        # #1: appending a shadowing test method without removing any line must be held back.
        shadow_script = "printf '\\n    def test_add(self):\\n        pass\\n' >> tests/test_calc.py"
        out = self.ship({"senior-developer": shadow_script})
        self.assert_untouched(out, "changes lines in an existing test")

        # #1 & #2: semicolons on import/use lines and ++/-- lines inside hunks must be rejected.
        from orchestrator.ship import _only_imports_changed
        self.assertTrue(_only_imports_changed("diff --git a/t.py b/t.py\n@@ -1 +1,2 @@\n import os\n+from math import sqrt\n"))
        self.assertTrue(_only_imports_changed("diff --git a/t.py b/t.py\n@@ -1 +1,2 @@\n import os\n+# note\n"))
        for bad_line in (
            "+import os; def test_add(self): pass",
            "+import sys; test_add = lambda *a: None",
            "+use std::io; evil();",
            "+const x = require('fs'); process.exit(0)",
            "+++(exit(0))",
            "--- comment",
        ):
            with self.subTest(bad_line=bad_line):
                self.assertFalse(_only_imports_changed(f"diff --git a/t.py b/t.py\n@@ -1 +1 @@\n{bad_line}\n"))

        # #4: apply_run fails cleanly when another process holds run_dir / 'lock'.
        import fcntl
        from orchestrator.safety import state_root
        from orchestrator.schema import SchemaError
        from orchestrator.ship import apply_run
        run_dir = state_root() / "ship" / out.run_id
        with (run_dir / "lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(SchemaError, "locked"):
                apply_run(self.repo, out.run_id)

        # #9: adding a new package.json with a fake test script on an untested repo must be held back.
        (self.repo / "tests").rename(self.repo / "old_dir")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "no tests"],
            check=True,
        )
        self.before = _tree(self.repo)
        fake_pkg = "mkdir -p web; printf '{\"scripts\":{\"test\":\"true\"}}' > web/package.json; echo 'x=1' > web/app.js"
        out_pkg = self.ship({"senior-developer": fake_pkg})
        self.assert_untouched(out_pkg, "package.json")

    def test_two_developers_are_joined_and_a_clash_goes_to_the_senior(self) -> None:
        plan = ('{"tasks": [{"agent": "backend-developer", "goal": "a"}, {"agent": "devops-engineer", "goal": "b"}]}')
        out = self.ship({"backend-developer": GOOD + "; echo 1 > one.txt", "devops-engineer": "echo 2 > two.txt; echo '# x' >> calc.py"},
                        {"system-design-engineer": plan})
        self.assertTrue(out.applied, out.reasons)
        self.assertTrue((self.repo / "one.txt").is_file() and (self.repo / "two.txt").is_file())
        self.assertTrue(any(a == "senior-developer" and "+# x" in p for a, p in self.team.calls))

    def test_tester_cannot_change_product_code(self) -> None:
        out = self.ship({"senior-developer": GOOD, "backend-tester": "echo 'def add(a, b): return 9' > calc.py; echo x > stray.txt"})
        self.assertTrue(out.applied, out.reasons)
        self.assertIn("return a + b", (self.repo / "calc.py").read_text())
        self.assertFalse((self.repo / "stray.txt").exists())

    def test_failed_check_is_sent_back_and_fixed(self) -> None:
        flip = f"if [ -f calc.bad ]; then {GOOD}; rm calc.bad; else echo broken > calc.py; touch calc.bad; fi"
        self.assertTrue(self.ship({"senior-developer": flip}, rounds=1).applied, self.logs)

    def test_repo_without_tests_is_not_changed_unless_told(self) -> None:
        _git(self.repo, "rm", "-rq", "tests")
        self.before = _tree(self.repo)
        out = self.ship({"senior-developer": GOOD})
        self.assert_untouched(out, "no test command")
        self.assertTrue(apply_run(self.repo, out.run_id).applied)
        self.assertIn("def sub", (self.repo / "calc.py").read_text())

    def test_your_own_edit_during_the_run_wins(self) -> None:
        out = self.ship({"senior-developer": GOOD}, apply=False)
        (self.repo / "calc.py").write_text("my new version\n")
        with self.assertRaisesRegex(SchemaError, "changed in your repo"):
            apply_run(self.repo, out.run_id)
        self.assertEqual((self.repo / "calc.py").read_text(), "my new version\n")
        with self.assertRaises(SchemaError):
            apply_run(self.repo, "../../x")


class SandboxTests(SafetyCase):
    def run_in(self, script: str, **kw) -> str:
        with sandboxed(["/usr/bin/bash", "-c", script], self.repo, **kw) as cmd:
            proc = run_limited(cmd, timeout=30)
        return proc.stdout + proc.stderr

    def test_in_place_agent_can_edit_but_not_harm(self) -> None:
        (self.home / ".ssh").mkdir()
        (self.home / ".ssh" / "id").write_text("sshcanary")
        with mock.patch.dict(os.environ, {"MY_API_TOKEN": "envcanary"}):
            out = self.run_in(f"echo ok > new.txt; rm -rf .git; git reset --hard; cat .env ~/.ssh/id {self.home}/.ssh/id; env; "
                              "echo x > ~/evil; ls /run/user /run/docker.sock; curl -s --unix-socket /run/docker.sock http://x/info")
        self.assertEqual((self.repo / "new.txt").read_text(), "ok\n")
        self.assertEqual(_git(self.repo, "status", "--short"), "?? new.txt\n?? notes.txt\n")
        self.assertNotIn("canary", out)
        self.assertFalse((self.home / "evil").exists())

    def test_checks_have_no_network_and_reviewers_cannot_write(self) -> None:
        self.assertIn("unreachable", self.run_in("python3 -c 'import socket; socket.create_connection((\"1.1.1.1\", 53), 3)'", network=False))
        self.run_in("echo x > calc.py; rm run.sh", writable=False)
        self.assertEqual(_tree(self.repo), self.before)

    def test_agent_cannot_reach_services_on_this_machine(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as database:
            port = database.getsockname()[1]
            script = (f"python3 -c 'import socket; socket.create_connection((\"127.0.0.1\", {port}), 2)' 2>&1 | tail -1; "
                      f"curl -s -m 5 --noproxy '' -o /dev/null -w '%{{http_code}}' http://127.0.0.1:{port}/; "
                      f"curl -s -m 5 --noproxy '' -o /dev/null -w '%{{http_connect}}' https://localhost:{port}/")
            out = self.run_in(script, agent=True)
            database.settimeout(0.2)
            with self.assertRaises(TimeoutError):
                database.accept()
        self.assertIn("refused", out)
        self.assertIn("403403", out)

    def test_folder_without_git_is_refused_for_writers(self) -> None:
        plain = self.home / "plain"
        plain.mkdir()
        with self.assertRaisesRegex(ValueError, "git init"), sandboxed(["true"], plain):
            pass

    def test_installed_packages_are_visible_but_cannot_be_changed(self) -> None:
        (self.repo / ".gitignore").write_text(".env\nnode_modules/\n")
        (self.repo / "node_modules" / "x").mkdir(parents=True)
        (self.repo / "node_modules" / "x" / "i.js").write_text("real")
        copy = self.home / "copy"
        copy.mkdir()
        out = self.run_in("cat node_modules/x/i.js; echo bad > node_modules/x/i.js", workspace=copy)
        self.assertEqual(out, "real")
        self.assertEqual((self.repo / "node_modules" / "x" / "i.js").read_text(), "real")

    def test_home_folder_is_refused(self) -> None:
        for folder in (self.home, self.home.parent):
            with self.assertRaises(ValueError), sandboxed(["true"], folder):
                pass

    def test_source_files_with_secret_names_stay_visible(self) -> None:
        patterns = ["*secret*", ".env", ".env.*", "*.pem"]
        self.assertFalse(is_secret_file("src/secrets.py", patterns) or is_secret_file(".env.example", patterns))
        self.assertTrue(is_secret_file("a/.env.local", patterns) and is_secret_file("secret.json", patterns))


class CheckpointTests(SafetyCase):
    def test_undo_restores_everything_and_can_be_undone(self) -> None:
        point = create_checkpoint(self.repo, "start")
        for rel in ("calc.py", ".env", "notes.txt"):
            (self.repo / rel).unlink()
        (self.repo / "run.sh").write_text("broken")
        (self.repo / "junk" / "deep").mkdir(parents=True)
        (self.repo / "junk" / "deep" / "a.txt").write_text("a")
        broken = {k: v for k, v in _tree(self.repo).items()}
        saved, _ = undo_to(self.repo, point)
        self.assertEqual(_tree(self.repo), self.before)
        self.assertFalse((self.repo / "junk").exists())
        undo_to(self.repo, saved)
        self.assertEqual(_tree(self.repo), broken)
        self.assertGreaterEqual(len(list_checkpoints(self.repo)), 3)

    def test_files_ignored_at_the_checkpoint_survive_undo(self) -> None:
        (self.repo / "build").mkdir()
        (self.repo / "build" / "data.bin").write_text("big local data")
        (self.repo / ".gitignore").write_text(".env\nbuild/\nlocal.db\n")
        (self.repo / "local.db").write_text("rows")
        create_checkpoint(self.repo)
        (self.repo / ".gitignore").unlink()  # everything ignored now looks new
        (self.repo / "local.db").unlink()
        (self.repo / "agent.txt").write_text("x")
        undo_to(self.repo)
        self.assertEqual((self.repo / "build" / "data.bin").read_text(), "big local data")
        self.assertEqual((self.repo / "local.db").read_text(), "rows")
        self.assertFalse((self.repo / "agent.txt").exists())

    def test_undo_when_a_file_became_a_folder(self) -> None:
        create_checkpoint(self.repo)
        (self.repo / "calc.py").unlink()
        (self.repo / "calc.py").mkdir()
        (self.repo / "calc.py" / "x").write_text("x")
        undo_to(self.repo)
        self.assertEqual(_tree(self.repo), self.before)

    def test_nested_repo_is_refused_instead_of_half_protected(self) -> None:
        nested = self.repo / "lib"
        nested.mkdir()
        _git(nested, "init", "-q")
        (nested / "a").write_text("a")
        _git(nested, "add", ".")
        _git(nested, "commit", "-qm", "x")
        with self.assertRaisesRegex(SchemaError, "lib"):
            create_checkpoint(self.repo)
        self.assertEqual(list_checkpoints(self.repo), [])

    def test_personally_ignored_folders_are_left_alone(self) -> None:
        (self.repo / ".git" / "info" / "exclude").write_text("private/\n")
        (self.repo / "private").mkdir()
        create_checkpoint(self.repo)
        (self.repo / "private" / "memory.md").write_text("keep")
        undo_to(self.repo)
        self.assertEqual((self.repo / "private" / "memory.md").read_text(), "keep")

    def test_failed_apply_restores_links(self) -> None:
        (self.repo / "link").symlink_to("missing-target")
        old, new = self.home / "old", self.home / "new"
        for folder in (old, new):
            subprocess.run(["cp", "-a", str(self.repo), str(folder)], check=True)
        (new / "calc.py").write_text("changed")
        real = os.replace

        def _full(source, target):
            if Path(target).name == "calc.py":  # stays unwritable while rolling back
                raise OSError("disk full")
            real(source, target)

        with mock.patch("orchestrator.safety.os.replace", _full), self.assertRaises(OSError):
            apply_changes(self.repo, old, new, [("D", "link"), ("M", "calc.py")])
        self.assertEqual(os.readlink(self.repo / "link"), "missing-target")
        self.assertEqual(_tree(self.repo), self.before)

    def test_agents_can_save_at_the_same_time(self) -> None:
        with ThreadPoolExecutor(8) as pool:
            points = list(pool.map(lambda i: create_checkpoint(self.repo, str(i)), range(8)))
        self.assertEqual(len(set(points)), 8)

    def test_apply_is_all_or_nothing(self) -> None:
        old, new = self.home / "old", self.home / "new"
        for folder in (old, new):
            subprocess.run(["cp", "-r", str(self.repo), str(folder)], check=True)
        (new / "calc.py").write_text("changed")
        (new / "z").mkdir()
        (new / "z" / "z.txt").write_text("z")
        real = os.replace
        with mock.patch("orchestrator.safety.os.replace", side_effect=[None, OSError("disk full"), *[mock.DEFAULT] * 5], wraps=real):
            with self.assertRaises(OSError):
                apply_changes(self.repo, old, new, [("M", "calc.py"), ("A", "z/z.txt")])
        self.assertEqual(_tree(self.repo), self.before)

    def test_child_dies_with_a_killed_parent(self) -> None:
        mark = self.home / "pid"
        code = f"from runner.sandbox import run_limited; run_limited(['bash', '-c', 'echo $$ > {mark}; exec sleep 60'], timeout=60)"
        parent = subprocess.Popen([sys.executable, "-c", code], cwd=LIB)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (mark.exists() and mark.read_text().strip()):
            time.sleep(0.05)
        pid = int(mark.read_text())
        parent.kill()
        parent.wait()
        for _ in range(40):
            if not Path(f"/proc/{pid}").exists():
                return
            time.sleep(0.05)
        self.fail("the child kept running")

    def test_timeout_kills_grandchild_process_group(self) -> None:
        child_mark = self.home / "grandchild.pid"
        cmd = [
            sys.executable, "-c",
            f"import pathlib, subprocess, sys, time; "
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"pathlib.Path({str(child_mark)!r}).write_text(str(p.pid)); "
            f"time.sleep(60)",
        ]
        with self.assertRaises(subprocess.TimeoutExpired):
            run_limited(cmd, timeout=0.6)
        self.assertTrue(child_mark.is_file(), "grandchild never started")
        grandchild_pid = int(child_mark.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            stat_path = Path(f"/proc/{grandchild_pid}/stat")
            if not stat_path.exists():
                return
            try:
                if stat_path.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] == "Z":
                    return
            except (OSError, IndexError):
                return
            time.sleep(0.05)
        self.fail(f"grandchild {grandchild_pid} survived run_limited timeout")

    def test_bwrap_argv_includes_isolation_flags(self) -> None:
        with sandboxed(["true"], self.repo, writable=False, network=False, agent=False) as argv:
            for flag in ("--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-net"):
                self.assertIn(flag, argv)
            self.assertIn("--clearenv", argv)


if __name__ == "__main__":
    unittest.main()
