"""Unit and integration tests for token-based bus alerts and shell tab-completion."""

from __future__ import annotations

from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from orchestrator.cli import AGENT_ALIASES, KNOWN_SUBCOMMANDS, main as cli_main
from orchestrator.completion import build_picker_rows, complete_tokens, render_completion_script
from runner.bus import TerminalBus


class TokenGuardrailAndCompletionTests(unittest.TestCase):
    def test_token_alert_at_100k_and_pause_at_150k_then_resume_resets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("tok-test", bus_root=Path(tmp))
            bus.init_state(max_messages=50, max_ping_pong=50, max_cost_usd=100.0)

            err = io.StringIO()
            with redirect_stderr(err):
                # Below alert threshold: running, no alert.
                bus.post("dev", "@rev step 1", sender_kind="agent", engine="antigravity", tokens=60_000)
                self.assertEqual(bus.get_state().status, "running")
                self.assertEqual(err.getvalue(), "")

                # Cross 100k alert threshold: emits alert ONCE, stays running!
                bus.post("rev", "@dev step 2", sender_kind="agent", engine="antigravity", tokens=45_000)
                st = bus.get_state()
                self.assertEqual(st.status, "running")
                self.assertTrue(st.token_alert_emitted)
                self.assertEqual(st.total_tokens, 105_000)
                self.assertIn("[ALERT]", err.getvalue())
                self.assertIn("100,000 tokens", err.getvalue())

                # Second turn still between 100k and 150k: does NOT duplicate alert.
                err.truncate(0)
                err.seek(0)
                bus.post("dev", "@rev step 3", sender_kind="agent", engine="antigravity", tokens=10_000)
                self.assertEqual(err.getvalue(), "")

                # Cross 150k cap: pauses bus cleanly.
                bus.post("rev", "@dev step 4", sender_kind="agent", engine="antigravity", tokens=40_000)
                st2 = bus.get_state()
                self.assertEqual(st2.status, "paused")
                self.assertIn("max_tokens", st2.pause_reason or "")
                self.assertEqual(st2.total_tokens, 155_000)

            resumed = bus.resume()
            self.assertEqual(resumed.status, "running")
            self.assertEqual(resumed.total_tokens, 0)
            self.assertFalse(resumed.token_alert_emitted)

    def test_legacy_state_json_without_token_fields_loads_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("legacy-bus", bus_root=Path(tmp))
            bus.bus_dir.mkdir(parents=True, exist_ok=True)
            bus.state_path.write_text(
                json.dumps(
                    {
                        "bus_id": "legacy-bus",
                        "status": "running",
                        "pause_reason": None,
                        "max_messages": 30,
                        "max_ping_pong": 6,
                        "max_cost_usd": 5.0,
                        "message_count": 0,
                        "agent_message_count": 0,
                        "total_cost_usd": 0.0,
                        "last_pair": [],
                        "pair_streak": 0,
                    }
                ),
                encoding="utf-8",
            )
            st = bus.get_state()
            self.assertEqual(st.max_tokens, 150_000)
            self.assertEqual(st.token_alert_threshold, 100_000)
            self.assertEqual(st.total_tokens, 0)

    def test_completion_scripts_and_dynamic_agent_skill_suggestions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            (lib / "library" / "agents" / "engineering").mkdir(parents=True)
            (lib / "library" / "skills" / "discipline" / "my-review").mkdir(parents=True)
            (lib / "library" / "agents" / "engineering" / "demo-backend.md").write_text(
                "---\nname: demo-backend\nversion: 0.1.0\ndescription: demo\npermission_tier: T4\nstatus: library\n---\n\nWork.\n",
                encoding="utf-8",
            )
            (lib / "library" / "skills" / "discipline" / "my-review" / "SKILL.md").write_text(
                "---\nname: my-review\nversion: 0.1.0\ndescription: demo skill\ndisable_model_invocation: true\nstatus: library\n---\n\nReview.\n",
                encoding="utf-8",
            )
            cmds = tuple(sorted(c for c in KNOWN_SUBCOMMANDS if not c.startswith("_")))
            top = complete_tokens(lib, "", "", commands=cmds, aliases=AGENT_ALIASES)
            self.assertIn("demo-backend", top)
            self.assertIn("my-review", top)
            self.assertIn("ship", top)
            self.assertIn("backend", top)

            self.assertEqual(complete_tokens(lib, "--engine", "c", commands=cmds, aliases=AGENT_ALIASES), ["claude", "cmd", "codex"])
            self.assertEqual(complete_tokens(lib, "--skill", "my-", commands=cmds, aliases=AGENT_ALIASES), ["my-review"])
            self.assertIn("--swarm", complete_tokens(lib, "demo-backend", "--s", commands=cmds, aliases=AGENT_ALIASES))
            # After picking an agent, suggest flags instead of repeating agent names.
            after_agent = complete_tokens(lib, "demo-backend", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing demo-backend ")
            self.assertIn("--swarm", after_agent)
            self.assertIn("--prompt", after_agent)
            self.assertNotIn("demo-backend", after_agent)
            # Inside --prompt, return NO suggestions at all.
            self.assertEqual(complete_tokens(lib, "--prompt", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing demo-backend --prompt "), [])
            self.assertEqual(complete_tokens(lib, '"fix', "auth", commands=cmds, aliases=AGENT_ALIASES, line='agentmaxxing demo-backend --prompt "fix auth'), [])

            for shell in ("bash", "zsh", "fish"):
                script = render_completion_script(shell)
                self.assertIn("agentmaxxing _complete", script)

            # Integration through real CLI subprocess
            proc = subprocess.run(
                [sys.executable, "-m", "orchestrator.cli", "--library", str(lib), "_complete", "--engine", "a"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "antigravity")

            proc_script = subprocess.run(
                [sys.executable, "-m", "orchestrator.cli", "--library", str(lib), "completion", "bash"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_script.returncode, 0, proc_script.stderr)
            self.assertIn("complete -F _agentmaxxing_complete agentmaxxing", proc_script.stdout)

            # Picker rows: names only for agents and skills; keep 'subcommand' for commands.
            rows = build_picker_rows(lib, commands=("ship", "review", "_complete"))
            self.assertIn("agent\tdemo-backend", rows)
            self.assertIn("skill\tmy-review", rows)
            self.assertIn("cmd\tship\tsubcommand", rows)
            self.assertIn("cmd\treview\tsubcommand", rows)
            self.assertFalse(any(r.startswith("cmd\t_complete") for r in rows))
            self.assertFalse(any("demo skill" in r for r in rows))


if __name__ == "__main__":
    unittest.main()
