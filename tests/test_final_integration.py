"""Final integration tests for bus, terminal worker, worktrees, and memory."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from orchestrator.cli import _wait_for_workers, main as cli_main
from orchestrator.memory import append_inbox, list_inbox, promote_entries, read_shared_memory
from orchestrator.schema import SchemaError
from orchestrator.worktrees import (
    add_worktree_seat,
    cleanup_worktrees,
    verify_worktree_ownership,
)
from runner.adapters.base import SeatResponse
from runner.bus import TerminalBus
from runner.terminal_worker import TerminalWorker
from runner.tmux_swarm import LaunchResult, launch_swarm


REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "src" / "sub").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
    (repo / "src" / "sub" / "shared.py").write_text("s = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "src"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


class FinalIntegrationTests(unittest.TestCase):
    def test_two_processes_concurrent_bus_posts_and_message_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus_root = Path(tmp) / "bus"
            home = Path(tmp) / "home"
            home.mkdir()
            bus = TerminalBus("race-bus", bus_root=bus_root)
            bus.init_state(max_messages=25, max_ping_pong=100, max_cost_usd=10.0)
            go_file = Path(tmp) / "go"

            script = (
                "from pathlib import Path; import sys, time; "
                "from orchestrator.schema import SchemaError; "
                "from runner.bus import TerminalBus; "
                "bus = TerminalBus('race-bus', bus_root=Path(sys.argv[1])); "
                "go = Path(sys.argv[2]); name = sys.argv[3]; "
                "ok = rej = 0\n"
                "while not go.exists(): time.sleep(0.01)\n"
                "for i in range(15):\n"
                "    try:\n"
                "        bus.post(name, f'msg {i}', sender_kind='agent', engine='cmd', cost_usd=0.01)\n"
                "        ok += 1\n"
                "    except SchemaError:\n"
                "        rej += 1\n"
                "print(f'{ok},{rej}')"
            )
            env = {"HOME": str(home), "PYTHONPATH": str(REPO_ROOT), "PATH": "/usr/bin:/bin"}
            p1 = subprocess.Popen(
                [sys.executable, "-c", script, str(bus_root), str(go_file), "proc-a"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            )
            p2 = subprocess.Popen(
                [sys.executable, "-c", script, str(bus_root), str(go_file), "proc-b"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            )
            try:
                go_file.write_text("1", encoding="utf-8")
                out1, err1 = p1.communicate(timeout=10)
                out2, err2 = p2.communicate(timeout=10)
                self.assertEqual(p1.returncode, 0, msg=err1)
                self.assertEqual(p2.returncode, 0, msg=err2)
            finally:
                for p in (p1, p2):
                    if p.poll() is None:
                        p.kill()

            ok1, rej1 = map(int, out1.strip().split(","))
            ok2, rej2 = map(int, out2.strip().split(","))
            self.assertEqual(ok1 + ok2, 25)
            self.assertEqual(rej1 + rej2, 5)
            msgs = bus.read_messages()
            self.assertEqual([m.seq for m in msgs], list(range(1, 26)))
            state = bus.get_state()
            self.assertEqual(state.status, "paused")
            self.assertEqual(state.agent_message_count, 25)
            self.assertAlmostEqual(state.total_cost_usd, 0.25, places=6)

    def test_bus_cost_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("cost-edge", bus_root=Path(tmp))
            bus.init_state(max_messages=20, max_ping_pong=10, max_cost_usd=0.50)
            bus.post("alpha", "step 1", sender_kind="agent", engine="cmd", cost_usd=0.49)
            self.assertEqual(bus.get_state().status, "running")
            bus.post("alpha", "step 2", sender_kind="agent", engine="cmd", cost_usd=0.01)
            self.assertEqual(bus.get_state().status, "paused")
            with self.assertRaises(SchemaError):
                bus.post("alpha", "step 3", sender_kind="agent", engine="cmd", cost_usd=0.0)

    def test_bus_survives_truncated_jsonl_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("corrupt-bus", bus_root=Path(tmp))
            bus.init_state()
            bus.post("user", "valid message", sender_kind="human", engine="human")
            with bus.messages_path.open("a", encoding="utf-8") as fh:
                fh.write('{"seq": 2, "sender": "crashed')
            msgs = bus.read_messages()
            self.assertEqual(len(msgs), 1)
            self.assertEqual(msgs[0].body, "valid message")
            # Next append must start on a new line so it is not merged into the corrupt line.
            bus.post("user", "after corruption", sender_kind="human", engine="human")
            msgs = bus.read_messages()
            self.assertEqual([m.body for m in msgs], ["valid message", "after corruption"])

    def test_register_peer_dead_pid_keeps_cursor_and_new_cwd_resets_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("reap-cursor", bus_root=Path(tmp))
            bus.init_state()
            bus.post("user", "@alpha one", sender_kind="human", engine="human", msg_type="task")
            # Dead PID (999999) stuck in "busy" status simulates SIGKILL before updating status.
            bus.register_peer("alpha", pid=999999, engine="cmd", cwd="/repo-a", start_from_head=True)
            bus.update_peer("alpha", status="busy", cursor=0, session_id="sess-a")
            bus.post("user", "@alpha two", sender_kind="human", engine="human", msg_type="task")

            rejoined = bus.register_peer("alpha", pid=os.getpid(), engine="cmd", cwd="/repo-a", start_from_head=True)
            self.assertEqual(rejoined.cursor, 0)
            self.assertEqual(rejoined.session_id, "sess-a")

            moved = bus.register_peer("alpha", pid=os.getpid(), engine="cmd", cwd="/repo-b", start_from_head=True)
            self.assertEqual(moved.cursor, 2)
            self.assertIsNone(moved.session_id)

    def test_worker_cmd_timeout_and_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bus = TerminalBus("cmd-err", bus_root=base / "bus")
            bus.init_state()
            bus.post("user", "@alpha slow", sender_kind="human", engine="human", msg_type="task")
            w_slow = TerminalWorker(
                bus, name="alpha", engine="cmd", library_root=base, repo_root=base,
                exec_cmd=f"{sys.executable} -c \"import time; time.sleep(5)\"",
                timeout_sec=1, poll_interval=0.02, output_fn=lambda _: None,
            )
            self.assertEqual(w_slow.run(once=True, start_from_head=False), 0)
            bus.post("user", "@alpha fail", sender_kind="human", engine="human", msg_type="task")
            w_fail = TerminalWorker(
                bus, name="alpha", engine="cmd", library_root=base, repo_root=base,
                exec_cmd=f"{sys.executable} -c \"import sys; sys.stderr.write('boom'); sys.exit(2)\"",
                timeout_sec=5, poll_interval=0.02, output_fn=lambda _: None,
            )
            self.assertEqual(w_fail.run(once=True, start_from_head=False), 0)
            errs = [m for m in bus.read_messages() if m.msg_type == "error"]
            self.assertEqual(len(errs), 2)
            self.assertIn("[error:timeout]", errs[0].body)
            self.assertIn("[error:cmd_error] boom", errs[1].body)

    def test_worker_stops_before_second_message_in_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bus_root = base / "bus"
            home = base / "home"
            home.mkdir()
            log_file = base / "handled.txt"
            bus = TerminalBus("batch-stop", bus_root=bus_root)
            bus.init_state()
            bus.post("user", "@alpha first", sender_kind="human", engine="human", msg_type="task")
            bus.post("user", "@alpha second", sender_kind="human", engine="human", msg_type="task")
            worker_code = (
                "import sys; from pathlib import Path; "
                "from runner.bus import TerminalBus; "
                "from runner.terminal_worker import TerminalWorker; "
                "bus_root = Path(sys.argv[1]); base = Path(sys.argv[2]); log_file = Path(sys.argv[3]); "
                "bus = TerminalBus('batch-stop', bus_root=bus_root); "
                "cmd = ("
                "    f\"{sys.executable} -c \\\"import json, sys; from pathlib import Path; "
                f"    sys.path.insert(0, {str(REPO_ROOT)!r}); "
                "    from runner.bus import TerminalBus; "
                "    d = json.load(sys.stdin); s = d['message']['seq']; "
                "    open(\" + repr(str(log_file)) + \", 'a').write(str(s) + '\\\\n'); "
                "    s == 1 and TerminalBus('batch-stop', bus_root=Path(\" + repr(str(bus_root)) + \")).stop('halt'); "
                "    print('[done] ok')\\\"\"); "
                "w = TerminalWorker(bus, name='alpha', engine='cmd', library_root=base, repo_root=base, "
                "exec_cmd=cmd, poll_interval=0.02, output_fn=lambda _: None); "
                "sys.exit(w.run(once=False, start_from_head=False))"
            )
            env = {"HOME": str(home), "PYTHONPATH": str(REPO_ROOT), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            proc = subprocess.run(
                [sys.executable, "-c", worker_code, str(bus_root), str(base), str(log_file)],
                capture_output=True, text=True, timeout=5, env=env, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(log_file.read_text(encoding="utf-8").splitlines(), ["1"])
            self.assertEqual(bus.get_registry()["alpha"].cursor, 1)

    def test_worker_pauses_and_sigterms_before_second_message_in_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bus_root = base / "bus"
            home = base / "home"
            home.mkdir()
            log_file = base / "pause.txt"
            bus = TerminalBus("batch-pause", bus_root=bus_root)
            bus.init_state(max_messages=1, max_ping_pong=10, max_cost_usd=5.0)
            bus.post("user", "@alpha first", sender_kind="human", engine="human", msg_type="task")
            bus.post("user", "@alpha second", sender_kind="human", engine="human", msg_type="task")
            worker_code = (
                "import sys, threading, time; from pathlib import Path; "
                "from runner.bus import TerminalBus; "
                "from runner.terminal_worker import TerminalWorker; "
                "bus = TerminalBus('batch-pause', bus_root=Path(sys.argv[1])); "
                "base = Path(sys.argv[2]); log_file = Path(sys.argv[3]); "
                "w = TerminalWorker(bus, name='alpha', engine='echo', library_root=base, repo_root=base, "
                "poll_interval=0.02, output_fn=lambda _: None); "
                "orig = w._dispatch_turn\n"
                "def d(msg, sid):\n"
                "    log_file.open('a').write(str(msg.seq) + '\\n')\n"
                "    return orig(msg, sid)\n"
                "w._dispatch_turn = d\n"
                "def stopper():\n"
                "    end = time.monotonic() + 3.0\n"
                "    while time.monotonic() < end and bus.get_state().status == 'running': time.sleep(0.02)\n"
                "    time.sleep(0.1)\n"
                "    w.request_stop()\n"
                "threading.Thread(target=stopper, daemon=True).start(); "
                "sys.exit(w.run(once=False, start_from_head=False))"
            )
            env = {"HOME": str(home), "PYTHONPATH": str(REPO_ROOT), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            proc = subprocess.run(
                [sys.executable, "-c", worker_code, str(bus_root), str(base), str(log_file)],
                capture_output=True, text=True, timeout=5, env=env, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(bus.get_state().status, "paused")
            self.assertEqual(log_file.read_text(encoding="utf-8").splitlines(), ["1"])
            self.assertEqual(bus.get_registry()["alpha"].cursor, 1)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bus_root = base / "bus"
            home = base / "home"
            home.mkdir()
            log_file = base / "sig.txt"
            bus = TerminalBus("batch-sigterm", bus_root=bus_root)
            bus.init_state()
            bus.post("user", "@alpha first", sender_kind="human", engine="human", msg_type="task")
            bus.post("user", "@alpha second", sender_kind="human", engine="human", msg_type="task")
            worker_code = (
                "import os, signal, sys; from pathlib import Path; "
                "from runner.bus import TerminalBus; "
                "from runner.terminal_worker import TerminalWorker; "
                "bus = TerminalBus('batch-sigterm', bus_root=Path(sys.argv[1])); "
                "base = Path(sys.argv[2]); log_file = Path(sys.argv[3]); "
                "w = TerminalWorker(bus, name='alpha', engine='echo', library_root=base, repo_root=base, "
                "poll_interval=0.02, output_fn=lambda _: None); "
                "orig = w._dispatch_turn\n"
                "def d(msg, sid):\n"
                "    log_file.open('a').write(str(msg.seq) + '\\n')\n"
                "    if msg.seq == 1: os.kill(os.getpid(), signal.SIGTERM)\n"
                "    return orig(msg, sid)\n"
                "w._dispatch_turn = d; "
                "sys.exit(w.run(once=False, start_from_head=False))"
            )
            env = {"HOME": str(home), "PYTHONPATH": str(REPO_ROOT), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            proc = subprocess.run(
                [sys.executable, "-c", worker_code, str(bus_root), str(base), str(log_file)],
                capture_output=True, text=True, timeout=5, env=env, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(log_file.read_text(encoding="utf-8").splitlines(), ["1"])
            self.assertEqual(bus.get_registry()["alpha"].cursor, 1)

    def test_worktree_glob_overlap_src_py_and_nested_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            wt = Path(tmp) / "wt"
            _init_git_repo(repo)
            add_worktree_seat(repo, "r1", "dev-a", ["src/*.py"], worktrees_base=wt)
            with self.assertRaises(SchemaError):
                add_worktree_seat(repo, "r1", "dev-b", ["src/sub/*"], worktrees_base=wt)

    def test_worktree_detached_head_catches_out_of_ownership_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            wt = Path(tmp) / "wt"
            _init_git_repo(repo)
            subprocess.run(["git", "-C", str(repo), "checkout", "--detach", "HEAD"], check=True, capture_output=True)
            seat = add_worktree_seat(repo, "r1", "dev-a", ["src/a.py"], worktrees_base=wt)
            (Path(seat.worktree_path) / "src" / "b.py").write_text("b = 999\n", encoding="utf-8")
            subprocess.run(["git", "-C", seat.worktree_path, "commit", "-am", "escape"], check=True, capture_output=True)
            self.assertEqual(verify_worktree_ownership(repo, "r1", "dev-a"), ["src/b.py"])

    def test_worktree_cleanup_missing_dir_keeps_unmerged_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            wt = Path(tmp) / "wt"
            _init_git_repo(repo)
            seat = add_worktree_seat(repo, "r1", "dev-a", ["src/a.py"], worktrees_base=wt)
            (Path(seat.worktree_path) / "src" / "a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", seat.worktree_path, "commit", "-am", "work"], check=True, capture_output=True)
            shutil.rmtree(seat.worktree_path)
            with self.assertRaises(SchemaError):
                cleanup_worktrees(repo, "r1", force=False, worktrees_base=wt)
            branches = subprocess.check_output(["git", "-C", str(repo), "branch", "--list", seat.branch], text=True)
            self.assertIn(seat.branch, branches)
            self.assertEqual(cleanup_worktrees(repo, "r1", force=True, worktrees_base=wt), ["dev-a"])

    def test_worktree_cleanup_rejects_hostile_manifest_and_invalid_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            wt = Path(tmp) / "wt"
            victim = Path(tmp) / "victim"
            victim.mkdir()
            (victim / "keep.txt").write_text("do not delete", encoding="utf-8")
            _init_git_repo(repo)

            with self.assertRaises(SchemaError):
                add_worktree_seat(repo, "../escape", "dev-a", ["src/a.py"], worktrees_base=wt)
            with self.assertRaises(SchemaError):
                add_worktree_seat(repo, "r1", "../escape", ["src/a.py"], worktrees_base=wt)

            manifest_path = repo / ".orchestrator" / "rooms" / "r1" / "ownership.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            # Hostile branch name must raise and keep both victim and branch intact.
            manifest_path.write_text(
                '{"room_id":"r1","repo_root":"' + str(repo) + '","base_branch":"master","merge_order":["evil"],'
                '"seats":{"evil":{"agent":"evil","branch":"main","worktree_path":"' + str(victim) + '","owned_patterns":["*"]}}}',
                encoding="utf-8",
            )
            with self.assertRaises(SchemaError):
                cleanup_worktrees(repo, "r1", force=True, worktrees_base=wt)
            self.assertTrue((victim / "keep.txt").is_file())

            # Outside path with matching branch name must never be removed or rmtree'd.
            manifest_path.write_text(
                '{"room_id":"r1","repo_root":"' + str(repo) + '","base_branch":"master","merge_order":["evil"],'
                '"seats":{"evil":{"agent":"evil","branch":"orch/r1/evil","worktree_path":"' + str(victim) + '","owned_patterns":["*"]}}}',
                encoding="utf-8",
            )
            self.assertEqual(cleanup_worktrees(repo, "r1", force=True, worktrees_base=wt), [])
            self.assertTrue((victim / "keep.txt").is_file())

            # Symlink inside managed dir pointing to victim must never be deleted.
            from runner.board import repo_slug
            managed = wt / repo_slug(repo) / "r1"
            managed.mkdir(parents=True, exist_ok=True)
            link_path = managed / "evil"
            link_path.symlink_to(victim)
            manifest_path.write_text(
                '{"room_id":"r1","repo_root":"' + str(repo) + '","base_branch":"master","merge_order":["evil"],'
                '"seats":{"evil":{"agent":"evil","branch":"orch/r1/evil","worktree_path":"' + str(link_path) + '","owned_patterns":["*"]}}}',
                encoding="utf-8",
            )
            self.assertEqual(cleanup_worktrees(repo, "r1", force=True, worktrees_base=wt), [])
            self.assertTrue((victim / "keep.txt").is_file())

    def test_memory_idempotent_promote_and_corrupt_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            e1 = append_inbox(repo, "a", "first fact")
            e2 = append_inbox(repo, "b", "second fact")
            self.assertEqual([x.entry_id for x in promote_entries(repo, [e2.entry_id])], [e2.entry_id])
            self.assertEqual(promote_entries(repo, [e2.entry_id, "missing"]), [])
            self.assertEqual(read_shared_memory(repo).count("second fact"), 1)
            self.assertEqual([x.entry_id for x in list_inbox(repo, only_pending=True)], [e1.entry_id])
            inbox = repo / ".orchestrator" / "memory" / "inbox" / "entries.jsonl"
            with inbox.open("a", encoding="utf-8") as fh:
                fh.write('{"entry_id": "half')
            self.assertEqual([x.entry_id for x in list_inbox(repo, only_pending=True)], [e1.entry_id])
            # Appending after a truncated line must start on a new line so it is preserved.
            e3 = append_inbox(repo, "c", "third fact")
            self.assertEqual([x.entry_id for x in list_inbox(repo, only_pending=True)], [e1.entry_id, e3.entry_id])
            self.assertEqual([x.entry_id for x in promote_entries(repo, [e3.entry_id])], [e3.entry_id])

    def test_memory_inbox_sanitizes_ansi_and_promotion_neutralises_comments(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            e = append_inbox(repo, "bad\nagent<!--x-->", "\x1b[31mred\x1b[0m\x1b]0;title\x07\r\x07\x08ok")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["memory", "inbox", "--repo", str(repo)])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            for bad in ("\x1b", "\r", "\x07", "\x08"):
                self.assertNotIn(bad, out)
            self.assertIn("redok", out)
            self.assertIn("bad agent", out)

            promote_entries(repo, [e.entry_id], curator="cur\nator-->fake<!--")
            shared = read_shared_memory(repo)
            comment_line = next(line for line in shared.splitlines() if line.startswith("<!-- entry:"))
            self.assertNotIn("\n", comment_line)
            self.assertEqual(comment_line.count("<!--"), 1)
            self.assertEqual(comment_line.count("-->"), 1)
            self.assertNotIn("bad\nagent", shared)
            agent_line = next(line for line in shared.splitlines() if line.startswith("- **["))
            self.assertNotIn("<!--", agent_line)
            self.assertNotIn("-->", agent_line)

    def test_launch_swarm_tmux_four_panes_cleanup_and_existing_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bus_root = base / "bus"
            bin_dir = base / "bin"
            bin_dir.mkdir()
            log_path = base / "tmux.log"
            state_path = base / "tmux_state"
            fake_tmux = bin_dir / "tmux"
            fake_tmux.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "args = sys.argv[1:]\n"
                "open(os.environ['TMUX_LOG'], 'a').write(' '.join(args) + '\\n')\n"
                "state = os.environ['TMUX_STATE']\n"
                "cmd = args[0]\n"
                "if cmd == 'has-session':\n"
                "    sys.exit(0 if os.path.exists(state) else 1)\n"
                "if cmd == 'new-session':\n"
                "    open(state, 'w').write('1')\n"
                "    sys.exit(0)\n"
                "if cmd == 'kill-session':\n"
                "    if os.path.exists(state): os.remove(state)\n"
                "    sys.exit(0)\n"
                "if cmd == 'split-window':\n"
                "    if os.environ.get('FAIL_SPLIT') == '1':\n"
                "        cnt = open(os.environ['TMUX_LOG']).read().count('split-window')\n"
                "        if cnt >= 2:\n"
                "            sys.stderr.write('no space for a new pane\\n')\n"
                "            sys.exit(1)\n"
                "    sys.exit(0)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_tmux.chmod(0o755)
            specs = [{"name": f"w-{i}", "engine": "echo"} for i in range(4)]

            with patch.dict(os.environ, {"PATH": f"{bin_dir}:/usr/bin:/bin", "TMUX_LOG": str(log_path), "TMUX_STATE": str(state_path), "FAIL_SPLIT": "0"}):
                res = launch_swarm("four", specs, bus_root=bus_root, use_tmux=True, attach=False)
                self.assertEqual(res.mode, "tmux")
                lines = log_path.read_text(encoding="utf-8").splitlines()
                new_line = next(l for l in lines if l.startswith("new-session"))
                self.assertIn("-x 240 -y 80", new_line)
                ops = [l.split()[0] for l in lines if l.split()[0] in ("split-window", "select-layout")]
                self.assertEqual(ops, ["split-window", "select-layout"] * 4)

                # Existing session with NO live worker is replaced cleanly.
                log_path.write_text("", encoding="utf-8")
                launch_swarm("four", specs, bus_root=bus_root, use_tmux=True, attach=False)
                self.assertIn("kill-session", log_path.read_text(encoding="utf-8"))

                # Existing session WITH a live worker raises SchemaError.
                bus = TerminalBus("four", bus_root=bus_root)
                bus.init_state()
                bus.register_peer("w-0", pid=os.getpid(), engine="echo")
                with self.assertRaises(SchemaError):
                    launch_swarm("four", specs, bus_root=bus_root, use_tmux=True, attach=False)

                # Failure mid-split kills created session and raises SchemaError.
                bus.update_peer("w-0", status="offline")
                os.environ["FAIL_SPLIT"] = "1"
                log_path.write_text("", encoding="utf-8")
                with self.assertRaises(SchemaError) as ctx:
                    launch_swarm("four", specs, bus_root=bus_root, use_tmux=True, attach=False)
                self.assertIn("no space", str(ctx.exception))
                self.assertFalse(state_path.exists())

    def test_orch_swarm_waits_for_late_workers_and_warns(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bus_root = base / "bus"
            lib = base / "lib"
            lib.mkdir()
            bus = TerminalBus("wait-bus", bus_root=bus_root)
            bus.init_state()

            def _fake_launch(bus_id, workers, **kwargs):
                def _late_reg():
                    time.sleep(0.2)
                    for w in workers:
                        bus.register_peer(w["name"], pid=os.getpid(), engine="echo")
                threading.Thread(target=_late_reg, daemon=True).start()
                return LaunchResult(mode="background", session_name=f"orch-{bus_id}", pids=[])

            buf = io.StringIO()
            with patch("orchestrator.cli.launch_swarm", side_effect=_fake_launch), redirect_stdout(buf):
                rc = cli_main([
                    "--library", str(lib), "swarm", "late-a", "late-b",
                    "--bus", "wait-bus", "--engine", "echo", "--no-tmux", "--bus-root", str(bus_root),
                ])
            self.assertEqual(rc, 0)
            self.assertNotIn("[warn]", buf.getvalue())
            self.assertEqual(set(bus.get_registry().keys()), {"late-a", "late-b"})

            # Missing worker returns in missing list after timeout.
            self.assertEqual(_wait_for_workers(bus, ["late-a", "never-here"], timeout_sec=0.15), ["never-here"])

    def test_worker_passes_denied_read_paths_to_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            repo = base / "repo"
            repo.mkdir()
            (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
            bus = TerminalBus("deny-bus", bus_root=base / "bus")
            bus.init_state()
            bus.post("user", "@sec check", sender_kind="human", engine="human", msg_type="task")

            captured = []

            class _FakeAdapter:
                def invoke(self, req):
                    captured.append(req)
                    return SeatResponse(seat_name=req.seat_name, engine=req.engine, content="[done] ok")

            with patch.dict(os.environ, {"HOME": str(home)}), patch(
                "runner.terminal_worker.ClaudeCLIAdapter", return_value=_FakeAdapter()
            ):
                w = TerminalWorker(
                    bus, name="sec", engine="claude", library_root=base, repo_root=repo,
                    poll_interval=0.02, output_fn=lambda _: None,
                )
                self.assertEqual(w.run(once=True, start_from_head=False), 0)

            self.assertEqual(len(captured), 1)
            self.assertIn(str((repo / ".env").resolve()), captured[0].denied_read_paths)
            self.assertIn(str((home / ".ssh").resolve()), captured[0].denied_read_paths)

    def test_register_peer_stopped_with_live_pid_and_unset_cwd_keep_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("stopped-cursor", bus_root=Path(tmp))
            bus.init_state()
            bus.register_peer("alpha", pid=os.getpid(), engine="echo", cwd="/repo-a", start_from_head=True)
            bus.update_peer("alpha", status="stopped", cursor=0, session_id="sess-a")
            bus.post("user", "@alpha after stop", sender_kind="human", engine="human", msg_type="task")
            rejoined = bus.register_peer("alpha", pid=os.getpid(), engine="echo", cwd="/repo-a", start_from_head=True)
            self.assertEqual(rejoined.cursor, 0)
            self.assertEqual(rejoined.session_id, "sess-a")

            bus.register_peer("beta", pid=os.getpid(), engine="echo", cwd="", start_from_head=True)
            bus.update_peer("beta", status="offline", cursor=0, session_id="sess-b")
            rejoined_beta = bus.register_peer("beta", pid=os.getpid(), engine="echo", cwd="/repo-b", start_from_head=True)
            self.assertEqual(rejoined_beta.cursor, 0)
            self.assertIsNone(rejoined_beta.session_id)

    def test_worker_stop_sigterm_sighup_end_running_cmd_turn_within_2s(self) -> None:
        def _pid_exists(pid: int) -> bool:
            stat_path = Path(f"/proc/{pid}/stat")
            if stat_path.exists():
                try:
                    # A zombie ('Z') is dead and only awaiting PID 1 reaping in minimal containers.
                    return stat_path.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] != "Z"
                except (OSError, IndexError):
                    return False
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False

        for mode in ("stop", "stop-kill-tmux", "sigterm", "sighup"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                bus_root = base / "bus"
                home = base / "home"
                home.mkdir()
                pid_file = base / "child.pid"
                bus_id = f"abort-{mode}"
                bus = TerminalBus(bus_id, bus_root=bus_root)
                bus.init_state()
                bus.post("user", "@alpha hold", sender_kind="human", engine="human", msg_type="task")

                # Spawn a shell child that records its grandchild PID and sleeps for 30s.
                slow_cmd = (
                    f"{sys.executable} -c \"import pathlib, subprocess, sys; "
                    f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                    f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
                    f"p.wait()\""
                )
                env = {"HOME": str(home), "PYTHONPATH": str(REPO_ROOT), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
                proc = subprocess.Popen(
                    [
                        sys.executable, "-m", "orchestrator.cli",
                        "term", "join", bus_id, "--name", "alpha", "--engine", "cmd",
                        "--exec", slow_cmd, "--repo", str(base), "--bus-root", str(bus_root),
                        "--from-start", "--poll-interval", "0.02", "--timeout", "30",
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not pid_file.is_file():
                        time.sleep(0.02)
                    self.assertTrue(pid_file.is_file(), f"child did not start for {mode}")
                    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

                    t0 = time.monotonic()
                    if mode == "stop":
                        res = subprocess.run(
                            [sys.executable, "-m", "orchestrator.cli", "stop", "--bus", bus_id, "--bus-root", str(bus_root)],
                            capture_output=True, text=True, timeout=5, env=env, check=False,
                        )
                        self.assertEqual(res.returncode, 0, res.stderr)
                    elif mode == "stop-kill-tmux":
                        with patch("orchestrator.cli.stop_tmux_session", return_value=False) as mock_kill:
                            self.assertEqual(
                                cli_main(["stop", "--bus", bus_id, "--kill-tmux", "--bus-root", str(bus_root)]), 0
                            )
                            mock_kill.assert_called_once_with(bus_id)
                    elif mode == "sigterm":
                        os.kill(proc.pid, signal.SIGTERM)
                    else:
                        os.kill(proc.pid, signal.SIGHUP)

                    proc.wait(timeout=2.0)
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 2.0, f"{mode} took {elapsed:.2f}s")
                    self.assertEqual(proc.returncode, 0, proc.stderr.read() if proc.stderr else "")
                    # Allow brief kernel reap for killed grandchild process.
                    reap_end = time.monotonic() + 1.0
                    while time.monotonic() < reap_end and _pid_exists(child_pid):
                        time.sleep(0.02)
                    self.assertFalse(_pid_exists(child_pid), f"grandchild {child_pid} survived {mode}")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=2)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

    def test_invoke_direct_cmd_uses_run_limited_and_aborts_on_signal(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                home = base / "home"
                home.mkdir()
                pid_file = base / "direct.pid"
                slow_cmd = (
                    f"{sys.executable} -c \"import pathlib, subprocess, sys; "
                    f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                    f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
                    f"p.wait()\""
                )
                code = (
                    "from pathlib import Path; import sys; "
                    "from orchestrator.cli import _invoke_direct; "
                    "from orchestrator.schema import PermissionTier; "
                    "sys.exit(_invoke_direct(seat_name='s', engine='cmd', system_prompt='', "
                    "user_prompt='go', repo_root=Path(sys.argv[1]), tier=PermissionTier.T2, exec_cmd=sys.argv[2]))"
                )
                env = {"HOME": str(home), "PYTHONPATH": str(REPO_ROOT), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
                proc = subprocess.Popen(
                    [sys.executable, "-c", code, str(base), slow_cmd],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not pid_file.is_file():
                        time.sleep(0.02)
                    self.assertTrue(pid_file.is_file())
                    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                    t0 = time.monotonic()
                    os.kill(proc.pid, sig)
                    proc.wait(timeout=2.0)
                    self.assertLess(time.monotonic() - t0, 2.0)
                    reap_end = time.monotonic() + 1.0
                    while time.monotonic() < reap_end:
                        stat_path = Path(f"/proc/{child_pid}/stat")
                        if not stat_path.exists():
                            break
                        try:
                            # A zombie ('Z') is dead and only awaiting PID 1 reaping in minimal containers.
                            if stat_path.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] == "Z":
                                break
                        except (OSError, IndexError):
                            break
                        time.sleep(0.02)
                    else:
                        self.fail(f"child {child_pid} survived {sig}")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=2)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

    def test_checkpoint_before_real_writer_turns_and_blocks_on_failure(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from orchestrator.cli import _invoke_direct
        from orchestrator.schema import PermissionTier

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            repo = base / "repo"
            repo.mkdir()
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            bus = TerminalBus("cp-bus", bus_root=base / "bus")
            bus.init_state()
            bus.post("user", "@dev edit", sender_kind="human", engine="human", msg_type="task")

            invoked = []
            logs = []

            class _FakeAdapter:
                def invoke(self, req):
                    invoked.append(req.seat_name)
                    return SeatResponse(seat_name=req.seat_name, engine=req.engine, content="[done] edited")

            # 1) TerminalWorker T4 real engine creates checkpoint & prints id + hint.
            with patch.dict(os.environ, {"HOME": str(home)}), patch(
                "runner.terminal_worker.ClaudeCLIAdapter", return_value=_FakeAdapter()
            ), patch("orchestrator.safety.create_checkpoint", return_value="cp-123") as mock_cp:
                w = TerminalWorker(
                    bus, name="dev", engine="claude", library_root=base, repo_root=repo,
                    permission_tier=PermissionTier.T4, poll_interval=0.02, output_fn=logs.append,
                )
                self.assertEqual(w.run(once=True, start_from_head=False), 0)
            mock_cp.assert_called_once()
            self.assertEqual(invoked, ["dev"])
            self.assertTrue(any("cp-123" in l and "agentmaxxing undo" in l for l in logs), logs)

            # 2) TerminalWorker T3 real engine skips turn and posts error when create_checkpoint raises.
            invoked.clear()
            bus.post("user", "@dev edit again", sender_kind="human", engine="human", msg_type="task")
            with patch.dict(os.environ, {"HOME": str(home)}), patch(
                "runner.terminal_worker.ClaudeCLIAdapter", return_value=_FakeAdapter()
            ), patch("orchestrator.safety.create_checkpoint", side_effect=SchemaError("disk full")):
                w2 = TerminalWorker(
                    bus, name="dev", engine="claude", library_root=base, repo_root=repo,
                    permission_tier=PermissionTier.T3, poll_interval=0.02, output_fn=logs.append,
                )
                self.assertEqual(w2.run(once=True, start_from_head=False), 0)
            self.assertEqual(invoked, [])
            self.assertIn("disk full", bus.read_messages()[-1].body)

            # 3) TerminalWorker T2 real engine and T4 echo do NOT checkpoint.
            bus.post("user", "@rev check", sender_kind="human", engine="human", msg_type="task")
            with patch.dict(os.environ, {"HOME": str(home)}), patch(
                "runner.terminal_worker.ClaudeCLIAdapter", return_value=_FakeAdapter()
            ), patch("orchestrator.safety.create_checkpoint") as mock_cp_skip:
                w_ro = TerminalWorker(
                    bus, name="rev", engine="claude", library_root=base, repo_root=repo,
                    permission_tier=PermissionTier.T2, poll_interval=0.02, output_fn=lambda _: None,
                )
                self.assertEqual(w_ro.run(once=True, start_from_head=False), 0)
            mock_cp_skip.assert_not_called()

            # 4) _invoke_direct T4 real engine creates checkpoint, prints id + hint, and blocks on failure.
            out_buf, err_buf = io.StringIO(), io.StringIO()
            invoked.clear()
            with patch.dict(os.environ, {"HOME": str(home)}), patch(
                "orchestrator.cli.ClaudeCLIAdapter", return_value=_FakeAdapter()
            ), patch("orchestrator.safety.create_checkpoint", return_value="cp-456"), redirect_stdout(out_buf):
                rc = _invoke_direct(
                    seat_name="dev", engine="claude", system_prompt="S", user_prompt="U",
                    repo_root=repo, tier=PermissionTier.T4,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(invoked, ["dev"])
            self.assertIn("cp-456", out_buf.getvalue())
            self.assertIn("agentmaxxing undo", out_buf.getvalue())

            invoked.clear()
            with patch.dict(os.environ, {"HOME": str(home)}), patch(
                "orchestrator.cli.ClaudeCLIAdapter", return_value=_FakeAdapter()
            ), patch("orchestrator.safety.create_checkpoint", side_effect=RuntimeError("boom")), redirect_stderr(err_buf):
                rc_fail = _invoke_direct(
                    seat_name="dev", engine="claude", system_prompt="S", user_prompt="U",
                    repo_root=repo, tier=PermissionTier.T3,
                )
            self.assertEqual(rc_fail, 1)
            self.assertEqual(invoked, [])
            self.assertIn("boom", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
