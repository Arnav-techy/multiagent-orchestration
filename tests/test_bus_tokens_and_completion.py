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
            # Top-level shows clean grouped subcommands (not a wall of all agents & skills).
            top = complete_tokens(lib, "", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing ")
            self.assertIn("agent", top)
            self.assertIn("skill", top)
            self.assertIn("ship", top)
            self.assertIn("swarm", top)
            self.assertIn("exec", top)
            self.assertNotIn("demo-backend", top)
            self.assertNotIn("my-review", top)

            # Hierarchical: `agent` -> agents only; `skill` -> skills only; `ship` -> ship flags; `swarm` -> agents.
            self.assertEqual(complete_tokens(lib, "agent", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing agent "), ["demo-backend"])
            self.assertEqual(complete_tokens(lib, "skill", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing skill "), ["my-review"])
            self.assertIn("--no-apply", complete_tokens(lib, "ship", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing ship "))
            self.assertEqual(complete_tokens(lib, "swarm", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing swarm "), ["demo-backend"])

            self.assertEqual(complete_tokens(lib, "--engine", "c", commands=cmds, aliases=AGENT_ALIASES), ["claude", "cmd", "codex"])
            self.assertEqual(complete_tokens(lib, "--skill", "my-", commands=cmds, aliases=AGENT_ALIASES), ["my-review"])
            self.assertIn("--swarm", complete_tokens(lib, "demo-backend", "--s", commands=cmds, aliases=AGENT_ALIASES))
            # After picking an agent, suggest flags instead of repeating agent names.
            after_agent = complete_tokens(lib, "demo-backend", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing agent demo-backend ")
            self.assertIn("--swarm", after_agent)
            self.assertIn("--prompt", after_agent)
            self.assertNotIn("demo-backend", after_agent)
            # Inside --prompt, return NO suggestions at all.
            self.assertEqual(complete_tokens(lib, "--prompt", "", commands=cmds, aliases=AGENT_ALIASES, line="agentmaxxing agent demo-backend --prompt "), [])
            self.assertEqual(complete_tokens(lib, '"fix', "auth", commands=cmds, aliases=AGENT_ALIASES, line='agentmaxxing agent demo-backend --prompt "fix auth'), [])

            # Real CLI integration for `agent`, `skill`, and `exec` subcommands.
            for sub_args, expected in (
                (["agent", "demo-backend", "--engine", "echo", "--prompt", "hi"], "[echo] (demo-backend) hi"),
                (["skill", "my-review", "--engine", "echo", "--prompt", "diff"], "[echo] (my-review) diff"),
                (["exec", "demo-backend", "--engine", "echo", "--prompt", "run"], "[echo] (demo-backend) run"),
            ):
                p = subprocess.run(
                    [sys.executable, "-m", "orchestrator.cli", "--library", str(lib), *sub_args],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn(expected, p.stdout)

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

            # #15: bash script does not globally hijack Tab, and closed quoted --prompt resumes flag completion.
            bash_script = render_completion_script("bash")
            self.assertNotIn("bind -x", bash_script)
            after_closed = complete_tokens(
                lib, '"auth"', "--e", commands=cmds, aliases=AGENT_ALIASES,
                line='agentmaxxing agent demo-backend --prompt "fix auth" --e',
            )
            self.assertEqual(after_closed, ["--engine", "--exec"])
            # #9: escaped quote at end of first --prompt token does NOT close the quote.
            inside_escaped = complete_tokens(
                lib, r'"hi\"', "--e", commands=cmds, aliases=AGENT_ALIASES,
                line=r'agentmaxxing agent demo-backend --prompt "hi\" --e',
            )
            self.assertEqual(inside_escaped, [])

    def test_formatter_styles_tty_and_strips_ansi_when_plain(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import io
        import time
        from orchestrator.format_out import print_agent_output, render_markdown, thinking_spinner

        sample = (
            "### Must fix\n\n"
            "1. **Bug title** (`a.py:L1`)\n"
            "   - **Fix:** use `x`.\n"
            "```python\nprint(1)\n```\n"
            "Verdict: Ship.\n"
        )
        styled = render_markdown(sample, color=True)
        self.assertIn("\033[1;31m", styled)
        self.assertIn("▌ Must fix", styled)
        self.assertIn("● Verdict: Ship.", styled)
        self.assertIn("│", styled)

        plain = render_markdown(sample, color=False)
        self.assertNotIn("\033[", plain)
        self.assertIn("Must fix", plain)
        self.assertIn("Verdict: Ship.", plain)

        # #5: sanitize raw ANSI / OSC sequences in model output and header.
        evil = "hi \x1b[2J world \x1b]52;c;abcd\x07 end"
        self.assertNotIn("\x1b[2J", render_markdown(evil, color=False))
        self.assertNotIn("\x1b]52;", render_markdown(evil, color=True))

        # #6: default streams resolve at call time (redirect_stdout / redirect_stderr work).
        out = io.StringIO()
        with redirect_stdout(out):
            print_agent_output(evil, header="hdr\x1b[31m")
        self.assertNotIn("\x1b", out.getvalue())
        self.assertIn("hi", out.getvalue())

        class _FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        tty_out = _FakeTTY()
        print_agent_output("body", header="agent\x1b]52;c;x\x07", stream=tty_out)
        self.assertIn("◆ agent", tty_out.getvalue())
        self.assertNotIn("\x1b]52;", tty_out.getvalue())

        tty_err = _FakeTTY()
        with self.assertRaises(RuntimeError):
            with thinking_spinner("working\x1b[2J", stream=tty_err):
                time.sleep(0.15)
                raise RuntimeError("boom")
        self.assertIn("\r\033[K", tty_err.getvalue())
        self.assertNotIn("\x1b[2J", tty_err.getvalue())

        plain_err = io.StringIO()
        with redirect_stderr(plain_err):
            with thinking_spinner("quiet"):
                pass
        self.assertEqual(plain_err.getvalue(), "")

        # Unit: format_event_line styles TTY, sanitizes escapes, and uses plain_fallback when piped.
        from orchestrator.format_out import format_event_line
        styled_ev = format_event_line("●", "worker\x1b[2J", "ready", tone="green", plain_fallback="[worker] ok", stream=tty_out)
        self.assertIn("● worker", styled_ev)
        self.assertNotIn("\x1b[2J", styled_ev)
        plain_ev = format_event_line("●", "worker", "ready", tone="green", plain_fallback="[worker] ok\x1b[31m", stream=io.StringIO())
        self.assertEqual(plain_ev, "[worker] ok")

        # Integration: TerminalWorker uses rich formatting + spinner on default print without leaking ANSI when piped.
        from runner.adapters.base import SeatResponse
        from runner.terminal_worker import TerminalWorker
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("rich-worker-test", bus_root=Path(tmp) / "bus")
            bus.init_state()
            bus.post("user", "@helper hi \x1b[2J", sender_kind="human", engine="human", msg_type="task")
            worker = TerminalWorker(
                bus, name="helper", engine="echo", library_root=Path(tmp), repo_root=Path(tmp),
            )
            w_out = io.StringIO()
            w_err = _FakeTTY()
            with redirect_stdout(w_out), redirect_stderr(w_err):
                # Also verify _invoke_with_spinner runs spinner on TTY and clears line.
                def _slow(req):
                    time.sleep(0.15)
                    return SeatResponse(req.seat_name, req.engine, "done")
                from runner.adapters.base import SeatRequest
                from orchestrator.schema import PermissionTier
                worker._invoke_with_spinner(_slow, SeatRequest("helper", "echo", PermissionTier.T2, "", "", Path(tmp)), bus.read_messages()[0])
                worker.run(once=True, start_from_head=False)
            self.assertIn("\r\033[K", w_err.getvalue())
            self.assertIn("Running helper (echo) — #1", w_err.getvalue())
            self.assertNotIn("\x1b", w_out.getvalue())
            self.assertIn("[helper] online", w_out.getvalue())
            self.assertIn("ack #1", w_out.getvalue())

    def test_review_fixes_diff_injection_egress_recursive_and_skill_dedupe(self) -> None:
        from unittest import mock
        from runner.egress import is_path_ignored
        from runner.room_runner import compute_repo_diff
        from runner.terminal_worker import _resolve_system_prompt
        from orchestrator.safety import atomic_write_text
        from orchestrator.schema import PermissionTier, SchemaError

        # #3: recursive **/ before multi-folder path matches both files and descendants inside nested folders.
        self.assertTrue(is_path_ignored("services/api/secrets/prod.yaml", ["**/secrets/prod.yaml"]))
        self.assertTrue(is_path_ignored("services/api/secrets/prod/key.pem", ["**/secrets/prod/**"]))
        self.assertTrue(is_path_ignored("services/api/secrets/prod/key.pem", ["**/secrets/prod"]))
        self.assertFalse(is_path_ignored("services/api/public/prod.yaml", ["**/secrets/prod.yaml"]))

        # #8: atomic_write_text handles normal write, mode, and temp cleanup on failure.
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sub" / "state.json"
            atomic_write_text(p, "hello", mode=0o600)
            self.assertEqual(p.read_text(encoding="utf-8"), "hello")
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            with mock.patch("orchestrator.safety.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    atomic_write_text(p, "broken")
            self.assertEqual(p.read_text(encoding="utf-8"), "hello")
            self.assertEqual(list(p.parent.glob("*.tmp")), [])

        # #2: base_ref starting with '-' is rejected
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SchemaError):
                compute_repo_diff(Path(tmp), base_ref="--output=/tmp/evil")

        # Skill dedupe: preloaded skill requested again via --skill appears only once.
        root = Path(__file__).resolve().parent.parent
        prompt, _ = _resolve_system_prompt(
            root, peer_name="code-reviewer", agent_name="code-reviewer",
            skill_names=["ponytail-review"], inline_prompt=None, default_tier=PermissionTier.T2,
        )
        self.assertEqual(prompt.count("## Preloaded Skill: ponytail-review"), 1)
        self.assertEqual(prompt.count("## Requested Skill: ponytail-review"), 0)


if __name__ == "__main__":
    unittest.main()
