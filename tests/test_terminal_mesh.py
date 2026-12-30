"""Multi-process integration and guardrail tests for the multi-terminal subagent mesh."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from orchestrator.schema import SchemaError
from runner.bus import TerminalBus, extract_mentions, message_matches_peer


class TerminalMeshTests(unittest.TestCase):
    def test_mentions_prefix_routing_and_self_immunity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("routing-test", bus_root=Path(tmp))
            bus.init_state()
            msg = bus.post("dev-1", "@dev check @reviewer and ignore mail@example.com")
            self.assertEqual(msg.mentions, ("dev", "reviewer"))
            self.assertFalse(message_matches_peer(msg, "dev-1", ["main"]))
            self.assertTrue(message_matches_peer(msg, "dev-2", ["main"]))
            self.assertTrue(message_matches_peer(msg, "reviewer", ["main"]))
            self.assertFalse(message_matches_peer(msg, "other", ["main"]))

    def test_ping_pong_loop_guard_and_cost_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("loop-test", bus_root=Path(tmp))
            bus.init_state(max_messages=20, max_ping_pong=3, max_cost_usd=10.0)

            bus.post("alpha", "@beta ping 1", sender_kind="agent", engine="cmd")
            bus.post("beta", "@alpha pong 2", sender_kind="agent", engine="cmd")
            bus.post("alpha", "@beta ping 3", sender_kind="agent", engine="cmd")

            state = bus.get_state()
            self.assertEqual(state.status, "paused")
            self.assertIn("ping-pong", state.pause_reason or "")
            with self.assertRaises(SchemaError):
                bus.post("beta", "@alpha should fail", sender_kind="agent", engine="cmd")

            bus.resume()
            self.assertEqual(bus.get_state().status, "running")

            # Cost cap pauses deterministically
            bus_cost = TerminalBus("cost-test", bus_root=Path(tmp))
            bus_cost.init_state(max_cost_usd=0.25)
            bus_cost.post("alpha", "@beta expensive", sender_kind="agent", engine="claude", cost_usd=0.30)
            self.assertEqual(bus_cost.get_state().status, "paused")
            self.assertIn("max_cost_usd", bus_cost.get_state().pause_reason or "")

    def test_stale_pid_reaping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("stale-test", bus_root=Path(tmp))
            bus.init_state()
            bus.register_peer("ghost", pid=999999, engine="cmd")
            reg = bus.get_registry(reap_stale=True)
            self.assertEqual(reg["ghost"].status, "offline")

    def test_three_real_terminal_worker_processes_talk_autonomously(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            bus_root = Path(tmp) / "bus"
            bus_id = "mesh-live"
            bus = TerminalBus(bus_id, bus_root=bus_root)
            bus.init_state(max_messages=10, max_ping_pong=4, max_cost_usd=1.0)

            # Tiny deterministic worker scripts simulating autonomous handoffs:
            # user -> @builder -> @reviewer -> @lead [done] -> final [done]
            builder_script = (
                f"{sys.executable} -c \"import json, sys; "
                "d = json.load(sys.stdin); "
                "print('@reviewer implemented slice for #' + str(d['message']['seq']))\""
            )
            reviewer_script = (
                f"{sys.executable} -c \"import json, sys; "
                "d = json.load(sys.stdin); "
                "print('@lead [done] verified #' + str(d['message']['seq']))\""
            )
            lead_script = (
                f"{sys.executable} -c \"import json, sys; "
                "d = json.load(sys.stdin); "
                "print('[done] sprint complete after #' + str(d['message']['seq']))\""
            )

            procs = []
            try:
                for name, cmd_script in (
                    ("builder", builder_script),
                    ("reviewer", reviewer_script),
                    ("lead", lead_script),
                ):
                    p = subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "orchestrator.cli",
                            "term",
                            "join",
                            bus_id,
                            "--bus-root",
                            str(bus_root),
                            "--name",
                            name,
                            "--engine",
                            "cmd",
                            "--exec",
                            cmd_script,
                            "--poll-interval",
                            "0.05",
                            "--repo",
                            str(repo_root),
                        ],
                        cwd=str(repo_root),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    procs.append(p)

                # Wait until all 3 independent OS worker processes register as idle
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    reg = bus.get_registry()
                    if len(reg) == 3 and all(p.status == "idle" for p in reg.values()):
                        break
                    time.sleep(0.05)
                self.assertEqual(len(bus.get_registry()), 3)

                # Kick off with a SINGLE human message to @builder
                bus.post("user", "@builder build auth middleware", sender_kind="human", engine="human", msg_type="task")

                # Wait for autonomous chain: user -> builder -> reviewer -> lead (4 total messages)
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    msgs = bus.read_messages()
                    if len(msgs) >= 4:
                        break
                    time.sleep(0.05)

                msgs = bus.read_messages()
                self.assertGreaterEqual(len(msgs), 4, msg=[m.body for m in msgs])
                senders = [m.sender for m in msgs[:4]]
                self.assertEqual(senders, ["user", "builder", "reviewer", "lead"])
                self.assertTrue(msgs[2].is_done)
                self.assertTrue(msgs[3].is_done)
                self.assertTrue(bus.board_md_path.is_file())

                # Broadcast stop -> all 3 worker processes exit cleanly
                bus.stop("test complete")
                for p in procs:
                    rc = p.wait(timeout=5)
                    self.assertEqual(rc, 0, msg=p.stderr.read() if p.stderr else "")
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.terminate()
                        p.wait(timeout=3)
                    if p.stdout:
                        p.stdout.close()
                    if p.stderr:
                        p.stderr.close()

    def test_shortcut_run_say_stop_commands(self) -> None:
        from orchestrator.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            bus_root = base / "bus"
            (lib / "library" / "agents" / "dev").mkdir(parents=True)
            (lib / "library" / "agents" / "dev" / "worker.md").write_text(
                "---\nname: worker\nversion: 0.1.0\ndescription: test worker\npermission_tier: T2\nstatus: library\n---\n\nBe concise.\n",
                encoding="utf-8",
            )
            # Missing agent without --prompt fails cleanly with exit 1
            rc_missing = cli_main(["--library", str(lib), "run", "missing-agent", "--bus-root", str(bus_root)])
            self.assertEqual(rc_missing, 1)

            # Shortcut say -> run --once (echo) -> stop
            bus = TerminalBus("default", bus_root=bus_root)
            bus.init_state()
            self.assertEqual(cli_main(["--library", str(lib), "say", "worker", "hello", "--bus-root", str(bus_root)]), 0)
            p = subprocess.Popen(
                [
                    sys.executable, "-m", "orchestrator.cli",
                    "--library", str(lib), "run", "worker",
                    "--engine", "echo", "--bus-root", str(bus_root), "--once",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and "worker" not in bus.get_registry():
                    time.sleep(0.05)
                # Send a fresh message after worker joined (start_from_head=True)
                self.assertEqual(cli_main(["--library", str(lib), "say", "@worker", "ping", "--bus-root", str(bus_root)]), 0)
                self.assertEqual(p.wait(timeout=5), 0)
            finally:
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=3)
                if p.stdout:
                    p.stdout.close()
                if p.stderr:
                    p.stderr.close()

            msgs = bus.read_messages()
            self.assertTrue(any(m.sender == "worker" and "ping" in m.body for m in msgs))
            self.assertEqual(cli_main(["--library", str(lib), "stop", "--bus-root", str(bus_root)]), 0)

    def test_agentmaxxing_shorthand_unit_and_integration(self) -> None:
        from orchestrator.cli import _build_shorthand_parser, _resolve_agent_alias, _split_global_flags, main as cli_main

        # Unit: flag splitting, alias resolution, and shorthand parser grammar
        lib_p, rest = _split_global_flags(["--library", "/tmp/lib", "backend", "--swarm", "reviewer", "--prompt", "hi"])
        self.assertEqual(lib_p, Path("/tmp/lib"))
        self.assertEqual(rest, ["backend", "--swarm", "reviewer", "--prompt", "hi"])
        parsed = _build_shorthand_parser().parse_args(rest)
        self.assertEqual(parsed.target, "backend")
        self.assertEqual(parsed.swarm, ["reviewer"])
        self.assertEqual(parsed.prompt, "hi")
        parsed_bare_swarm = _build_shorthand_parser().parse_args(["backend", "--swarm", "--prompt", "go"])
        self.assertEqual(parsed_bare_swarm.swarm, [])
        self.assertEqual(parsed_bare_swarm.prompt, "go")
        self.assertEqual(_resolve_agent_alias("backend", {}), "backend-developer")
        self.assertEqual(_resolve_agent_alias("backend", {"backend": object()}), "backend")

        # Integration: real library discovery + direct prompt + skill info/prompt + unknown error + background swarm
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            bus_root = base / "bus"
            (lib / "library" / "agents" / "engineering").mkdir(parents=True)
            (lib / "library" / "agents" / "review").mkdir(parents=True)
            (lib / "library" / "skills" / "discipline" / "tiny-review").mkdir(parents=True)
            (lib / "library" / "agents" / "engineering" / "backend-developer.md").write_text(
                "---\nname: backend-developer\nversion: 0.1.0\ndescription: backend dev\npermission_tier: T4\nstatus: library\n---\n\nBuild APIs.\n",
                encoding="utf-8",
            )
            (lib / "library" / "agents" / "review" / "code-reviewer.md").write_text(
                "---\nname: code-reviewer\nversion: 0.1.0\ndescription: reviewer\npermission_tier: T2\nstatus: library\n---\n\nReview code.\n",
                encoding="utf-8",
            )
            (lib / "library" / "skills" / "discipline" / "tiny-review" / "SKILL.md").write_text(
                "---\nname: tiny-review\nversion: 0.1.0\ndescription: Tiny review skill\ndisable_model_invocation: true\nstatus: library\n---\n\nCheck bugs.\n",
                encoding="utf-8",
            )

            # Unknown target fails cleanly
            self.assertEqual(cli_main(["--library", str(lib), "does-not-exist"]), 1)

            # Direct agent prompt via alias + echo
            out_agent = subprocess.run(
                [sys.executable, "-m", "orchestrator.cli", "--library", str(lib), "backend", "--engine", "echo", "--prompt", "build orders"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(out_agent.returncode, 0, out_agent.stderr)
            self.assertIn("[echo] (backend-developer) build orders", out_agent.stdout)

            # Skill info (no flags) and direct skill prompt
            out_skill_info = subprocess.run(
                [sys.executable, "-m", "orchestrator.cli", "--library", str(lib), "tiny-review"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(out_skill_info.returncode, 0, out_skill_info.stderr)
            self.assertIn("Skill: tiny-review", out_skill_info.stdout)

            out_skill_prompt = subprocess.run(
                [sys.executable, "-m", "orchestrator.cli", "--library", str(lib), "tiny-review", "--engine", "echo", "--prompt", "scan auth.py"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(out_skill_prompt.returncode, 0, out_skill_prompt.stderr)
            self.assertIn("[echo] (tiny-review) scan auth.py", out_skill_prompt.stdout)

            # Real --swarm --prompt in background mode (--no-tmux) spawns real worker processes
            agentmaxxing_bin = Path.home() / ".local" / "bin" / "agentmaxxing"
            if agentmaxxing_bin.exists():
                swarm_bus = "shorthand-swarm-test"
                rc_swarm = cli_main([
                    "--library", str(lib),
                    "backend", "--swarm", "--engine", "echo",
                    "--prompt", "check api", "--bus", swarm_bus,
                    "--bus-root", str(bus_root), "--no-tmux",
                ])
                self.assertEqual(rc_swarm, 0)
                bus = TerminalBus(swarm_bus, bus_root=bus_root)
                try:
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        msgs = bus.read_messages()
                        if any(m.sender == "backend-developer" and "check api" in m.body for m in msgs):
                            break
                        time.sleep(0.1)
                    self.assertTrue(
                        any(m.sender == "backend-developer" and "check api" in m.body for m in bus.read_messages()),
                        f"Expected reply from backend-developer; got {bus.read_messages()}",
                    )
                finally:
                    bus.stop("test done")
                    # Ensure background workers exit cleanly
                    time.sleep(0.3)
                    for peer in bus.get_registry().values():
                        try:
                            os.kill(peer.pid, 15)
                        except OSError:
                            pass

    def test_multi_agent_shorthand_swarm_preserves_per_agent_skills(self) -> None:
        from unittest import mock
        from orchestrator.cli import _split_multi_agent_argv, main as cli_main
        from orchestrator.schema import SchemaError
        from runner.tmux_swarm import LaunchResult

        # Unit: splits repeated `agent <name> [--skill ...] [--engine ...] [--tier ...]` cleanly.
        primary, extras = _split_multi_agent_argv([
            "backend-developer", "--skill", "ponytail",
            "agent", "code-reviewer", "--skill", "ponytail-review", "--engine", "claude", "--tier", "T2",
            "--swarm", "--prompt", "work together agent ignored",
        ])
        self.assertEqual(primary, ["backend-developer", "--skill", "ponytail", "--swarm", "--prompt", "work together agent ignored"])
        self.assertEqual(extras, [("code-reviewer", ["ponytail-review"], "claude", "T2")])

        # Unit: missing agent name after repeated `agent` raises SchemaError.
        with self.assertRaises(SchemaError):
            _split_multi_agent_argv(["backend-developer", "agent", "--swarm"])

        # Integration: cli_main passes distinct per-agent skills into launch_swarm.
        captured = []

        def _fake_launch(bus_id, workers, **kwargs):
            captured.append((bus_id, workers, kwargs))
            return LaunchResult("background", f"orch-{bus_id}", [])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            bus_root = base / "bus"
            (lib / "library" / "agents" / "engineering").mkdir(parents=True)
            (lib / "library" / "agents" / "review").mkdir(parents=True)
            (lib / "library" / "agents" / "engineering" / "backend-developer.md").write_text(
                "---\nname: backend-developer\nversion: 0.1.0\ndescription: dev\npermission_tier: T4\nstatus: library\n---\n\nBuild.\n",
                encoding="utf-8",
            )
            (lib / "library" / "agents" / "review" / "code-reviewer.md").write_text(
                "---\nname: code-reviewer\nversion: 0.1.0\ndescription: rev\npermission_tier: T2\nstatus: library\n---\n\nReview.\n",
                encoding="utf-8",
            )
            with mock.patch("orchestrator.cli.launch_swarm", side_effect=_fake_launch), mock.patch(
                "orchestrator.cli._wait_for_workers", return_value=[]
            ):
                rc = cli_main([
                    "--library", str(lib),
                    "agent", "backend-developer", "--skill", "ponytail",
                    "agent", "code-reviewer", "--skill", "ponytail-review",
                    "--swarm", "--engine", "echo", "--prompt", "ship it",
                    "--bus", "multi-test", "--bus-root", str(bus_root), "--no-tmux",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(captured), 1)
            workers = {w["name"]: w for w in captured[0][1]}
            self.assertEqual(set(workers), {"backend-developer", "code-reviewer"})
            self.assertEqual(workers["backend-developer"]["skills"], ["ponytail"])
            self.assertEqual(workers["code-reviewer"]["skills"], ["ponytail-review"])

    def test_aliases_known_subcommands_typo_and_swarm_wait_all(self) -> None:
        import io
        import threading
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch
        from orchestrator.cli import AGENT_ALIASES, KNOWN_SUBCOMMANDS, main as cli_main
        from runner.tmux_swarm import LaunchResult

        self.assertEqual(AGENT_ALIASES["security"], "security-auditor")
        self.assertEqual(AGENT_ALIASES["tester"], "backend-tester")
        for sub in ("checkpoint", "undo", "ship", "apply"):
            self.assertIn(sub, KNOWN_SUBCOMMANDS)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            bus_root = base / "bus"
            (lib / "library" / "agents" / "engineering").mkdir(parents=True)
            (lib / "library" / "agents" / "review").mkdir(parents=True)
            (lib / "library" / "agents" / "engineering" / "backend-developer.md").write_text(
                "---\nname: backend-developer\nversion: 0.1.0\ndescription: dev\npermission_tier: T4\nstatus: library\n---\n\nBuild.\n",
                encoding="utf-8",
            )
            (lib / "library" / "agents" / "review" / "code-reviewer.md").write_text(
                "---\nname: code-reviewer\nversion: 0.1.0\ndescription: rev\npermission_tier: T2\nstatus: library\n---\n\nReview.\n",
                encoding="utf-8",
            )

            # Mistyped command must never start an agent or swarm.
            err_buf = io.StringIO()
            with patch("orchestrator.cli.TerminalWorker") as mock_worker, patch(
                "orchestrator.cli.launch_swarm"
            ) as mock_swarm, patch("orchestrator.cli._invoke_direct") as mock_direct, redirect_stderr(err_buf):
                rc_typo = cli_main(["--library", str(lib), "reveiw"])
            self.assertEqual(rc_typo, 1)
            self.assertIn("Did you mean 'review'?", err_buf.getvalue())
            mock_worker.assert_not_called()
            mock_swarm.assert_not_called()
            mock_direct.assert_not_called()

            # --swarm must wait for ALL workers (not just the lead) before sending --prompt.
            bus = TerminalBus("wait-all-shorthand", bus_root=bus_root)
            bus.init_state()

            def _fake_launch(bus_id, workers, **kwargs):
                def _late_reg():
                    # Lead registers immediately; companion registers 0.25s later.
                    bus.register_peer(workers[0]["name"], pid=os.getpid(), engine="echo")
                    time.sleep(0.25)
                    for w in workers[1:]:
                        bus.register_peer(w["name"], pid=os.getpid(), engine="echo")

                threading.Thread(target=_late_reg, daemon=True).start()
                return LaunchResult(mode="background", session_name=f"orch-{bus_id}", pids=[])

            out_buf = io.StringIO()
            with patch("orchestrator.cli.launch_swarm", side_effect=_fake_launch), redirect_stdout(out_buf):
                rc = cli_main([
                    "--library", str(lib), "backend", "--swarm", "reviewer",
                    "--engine", "echo", "--prompt", "go", "--bus", "wait-all-shorthand",
                    "--bus-root", str(bus_root), "--no-tmux",
                ])
            self.assertEqual(rc, 0)
            self.assertNotIn("not yet registered", out_buf.getvalue())
            self.assertEqual(set(bus.get_registry().keys()), {"backend-developer", "code-reviewer"})
            self.assertTrue(any(m.body == "@backend-developer go" for m in bus.read_messages()))


if __name__ == "__main__":
    unittest.main()
