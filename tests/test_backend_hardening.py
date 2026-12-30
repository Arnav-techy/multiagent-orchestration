"""Unit and integration tests for backend correctness, concurrency, and safety fixes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from orchestrator.antigravity_plugin import install_plugin
from orchestrator.cli import main as cli_main
from orchestrator.compiler import CompilerError, compute_sha256
from orchestrator.schema import PermissionTier, SchemaError
from orchestrator.ship import _load_run
from orchestrator.trust import set_trust, trust_store_path
from orchestrator.uninstall import uninstall_repo
from orchestrator.worktrees import (
    OwnershipManifest,
    add_worktree_seat,
    cleanup_worktrees,
    verify_worktree_ownership,
)
from runner.adapters.antigravity_cli import AntigravityCLIAdapter
from runner.adapters.base import SeatRequest, SeatResponse
from runner.adapters.claude_cli import ClaudeCLIAdapter
from runner.board import CommitRevealBoard
from runner.bus import TerminalBus
from runner.room_runner import compute_repo_diff, run_review
from runner.tmux_swarm import LaunchResult


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)


class BackendHardeningTests(unittest.TestCase):
    def test_bus_rejects_bad_cost_and_uses_private_dir_and_atomic_board(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = TerminalBus("cost-sec", bus_root=Path(tmp))
            bus.init_state(max_cost_usd=1.0)
            self.assertEqual(bus.bus_dir.stat().st_mode & 0o777, 0o700)
            bus.post("a", "ok", sender_kind="agent", engine="cmd", cost_usd=0.6)
            for bad in (-0.5, float("nan"), float("inf"), float("-inf")):
                with self.subTest(cost_usd=bad), self.assertRaises(SchemaError):
                    bus.post("a", "bad", sender_kind="agent", engine="cmd", cost_usd=bad)
            self.assertAlmostEqual(bus.get_state().total_cost_usd, 0.6, places=6)
            self.assertEqual(bus.get_state().status, "running")
            self.assertEqual(list(bus.bus_dir.glob("*.tmp")), [])
            self.assertTrue(bus.board_md_path.is_file())

    def test_board_blocks_seat_path_traversal_and_writes_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            off = base / "off"
            repo.mkdir()
            board = CommitRevealBoard(repo, "r1", off_repo_base=off)
            for bad_seat in ("../escape", "a/../../escape", "a/b"):
                with self.subTest(seat=bad_seat), self.assertRaises(SchemaError):
                    board.write_private_draft(1, bad_seat, engine="claude", msg_type="review", content="x")
            draft = board.write_private_draft(1, "reviewer", engine="claude", msg_type="review", content="ok")
            self.assertTrue(draft.is_file())
            board.reveal_round(1)
            self.assertEqual(list(board.room_dir.glob("*.tmp")), [])
            self.assertEqual(list(board.drafts_dir.glob("*.tmp")), [])

    def test_room_runner_bad_base_ref_and_min_budget_and_adhoc_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            lib = base / "lib"
            off = base / "off"
            _init_repo(repo)
            with self.assertRaises(SchemaError):
                compute_repo_diff(repo, base_ref="no-such-branch-xyz")

            (lib / "library" / "agents" / "review").mkdir(parents=True)
            (lib / "library" / "agents" / "review" / "rev.md").write_text(
                "---\nname: rev\nversion: 0.1.0\ndescription: r\npermission_tier: T2\nstatus: library\n---\n\nCheck.\n",
                encoding="utf-8",
            )
            seen: list[SeatRequest] = []

            class _Fake:
                def invoke(self, req: SeatRequest) -> SeatResponse:
                    seen.append(req)
                    return SeatResponse(seat_name=req.seat_name, engine="claude", content="ok", cost_usd=0.0)

            res = run_review(
                lib,
                repo,
                None,
                adhoc_agents=["rev:claude"],
                max_cost_usd=0.01,
                adapters={"claude": _Fake()},
                off_repo_base=off,
            )
            self.assertGreaterEqual(seen[0].max_budget_usd, 0.01)
            report = res.report_path.read_text(encoding="utf-8")
            self.assertIn("`ad-hoc`", report)
            self.assertNotIn("`None`", report)

    def test_worktrees_concurrent_add_merge_base_verify_and_error_wrapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            wt = base / "wt"
            _init_repo(repo)

            # Concurrent seat creation must retain all seats in ownership.json.
            with ThreadPoolExecutor(4) as pool:
                futs = [
                    pool.submit(add_worktree_seat, repo, "r-conc", f"dev-{i}", [f"f{i}.py"], worktrees_base=wt)
                    for i in range(4)
                ]
                seats = [f.result() for f in futs]
            manifest = OwnershipManifest.load(repo / ".orchestrator" / "rooms" / "r-conc" / "ownership.json")
            self.assertEqual(set(manifest.seats.keys()), {s.agent for s in seats})

            # Duplicate branch creation fails cleanly with SchemaError (not CalledProcessError).
            s_dup = add_worktree_seat(repo, "r-dup2", "dev-x", ["a.py"], worktrees_base=wt)
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", s_dup.worktree_path], check=True)
            with self.assertRaises(SchemaError):
                add_worktree_seat(repo, "r-dup2", "dev-x", ["a.py"], worktrees_base=wt)

            # Upstream commit on main after branching must not be flagged as agent violation.
            s_mb = add_worktree_seat(repo, "r-mb", "dev-a", ["a.py"], worktrees_base=wt)
            (repo / "b.py").write_text("b = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "commit", "-am", "upstream change"], check=True, capture_output=True)
            (Path(s_mb.worktree_path) / "a.py").write_text("a = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", s_mb.worktree_path, "commit", "-am", "agent change"], check=True, capture_output=True)
            self.assertEqual(verify_worktree_ownership(repo, "r-mb", "dev-a"), [])

            # Missing base_branch during cleanup raises SchemaError instead of CalledProcessError.
            mpath = repo / ".orchestrator" / "rooms" / "r-mb" / "ownership.json"
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["base_branch"] = "deleted-branch"
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaises(SchemaError):
                cleanup_worktrees(repo, "r-mb", force=False, worktrees_base=wt)

    def test_adapters_handle_non_dict_json_payloads_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            fake_list = folder / "fake-list"
            fake_list.write_text("#!/bin/sh\necho '[\"not\", \"an\", \"object\"]'\n", encoding="utf-8")
            fake_list.chmod(0o755)

            req = SeatRequest(seat_name="s", engine="claude", permission_tier=PermissionTier.T2, system_prompt="", user_prompt="hi", cwd=folder)
            c_resp = ClaudeCLIAdapter(fake_list).invoke(req)
            self.assertTrue(c_resp.is_error)
            self.assertEqual(c_resp.error_type, "invalid_json")

            fake_bad_fields = folder / "fake-bad-fields"
            fake_bad_fields.write_text(
                '#!/bin/sh\necho \'{"status":"SUCCESS","response":"","denied_actions":["command"],"usage":"bad"}\'\n',
                encoding="utf-8",
            )
            fake_bad_fields.chmod(0o755)

            with mock.patch("runner.adapters.antigravity_cli.sandbox_problem", return_value="no sandbox"):
                a_list = AntigravityCLIAdapter(fake_list).invoke(req)
                self.assertTrue(a_list.is_error)
                self.assertEqual(a_list.error_type, "invalid_output")

                a_bad = AntigravityCLIAdapter(fake_bad_fields).invoke(req)
                self.assertTrue(a_bad.is_error)
                self.assertEqual(a_bad.error_type, "permission_denied")

    def test_uninstall_blocks_manifest_paths_outside_repo_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            outside = base / "victim.txt"
            outside.write_text("keep me", encoding="utf-8")
            (repo / ".orchestrator").mkdir(parents=True)
            link_path = repo / "linked.md"
            link_path.symlink_to(outside)
            manifest = {
                "is_global": False,
                "files": [
                    {"path": str(outside), "kind": "skill-policy", "sha256": compute_sha256("keep me")},
                    {"path": str(link_path), "kind": "skill-policy", "sha256": compute_sha256("keep me")},
                ],
                "created_dirs": [str(base)],
            }
            (repo / ".orchestrator" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            rep = uninstall_repo(repo, force=True)
            self.assertTrue(outside.is_file())
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep me")
            self.assertTrue(link_path.is_symlink())
            self.assertEqual(len(rep.skipped_modified), 2)

    def test_antigravity_plugin_corrupt_manifest_and_ship_corrupt_run_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            plugin_dir = base / "plugin"
            plugin_dir.mkdir()
            (plugin_dir / "plugin.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(CompilerError):
                install_plugin(Path(__file__).resolve().parent.parent, plugin_dir)

            (plugin_dir / "plugin.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(CompilerError):
                install_plugin(Path(__file__).resolve().parent.parent, plugin_dir)

            run_id = "20261231-010203-abcd"
            run_dir = base / "ship" / run_id
            run_dir.mkdir(parents=True)
            (run_dir / "run.json").write_text("{bad json", encoding="utf-8")
            with mock.patch("orchestrator.ship.state_root", return_value=base):
                with self.assertRaises(SchemaError):
                    _load_run(base / "repo", run_id)

    def test_cli_swarm_forwards_library_and_term_launch_validates_spec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "lib"
            bus_root = base / "bus"
            (lib / "library" / "agents" / "dev").mkdir(parents=True)
            (lib / "library" / "agents" / "dev" / "worker.md").write_text(
                "---\nname: worker\nversion: 0.1.0\ndescription: w\npermission_tier: T2\nstatus: library\n---\n\nWork.\n",
                encoding="utf-8",
            )
            captured = []

            def _fake_launch(bus_id, workers, **kwargs):
                captured.append(workers)
                return LaunchResult("background", f"orch-{bus_id}", [])

            with mock.patch("orchestrator.cli.launch_swarm", side_effect=_fake_launch), mock.patch(
                "orchestrator.cli._wait_for_workers", return_value=[]
            ):
                rc = cli_main(["--library", str(lib), "swarm", "worker", "--engine", "echo", "--no-tmux", "--bus-root", str(bus_root)])
            self.assertEqual(rc, 0)
            self.assertEqual(captured[0][0]["library"], str(lib.resolve()))

            bad_spec = base / "bad.yaml"
            bad_spec.write_text("workers: not-a-list\n", encoding="utf-8")
            self.assertEqual(cli_main(["term", "launch", "b1", "--spec", str(bad_spec), "--bus-root", str(bus_root)]), 1)

            good_spec = base / "good.yaml"
            good_spec.write_text(
                "guardrails:\n  max_tokens: 42000\n  token_alert_threshold: 20000\nworkers:\n  - name: w1\n    engine: echo\n",
                encoding="utf-8",
            )
            with mock.patch("orchestrator.cli.launch_swarm", side_effect=_fake_launch):
                rc2 = cli_main(["term", "launch", "b2", "--spec", str(good_spec), "--no-tmux", "--bus-root", str(bus_root)])
            self.assertEqual(rc2, 0)
            st = TerminalBus("b2", bus_root=bus_root).get_state()
            self.assertEqual(st.max_tokens, 42000)
            self.assertEqual(st.token_alert_threshold, 20000)

    def test_trust_store_atomic_write_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            repo = base / "repo"
            home.mkdir()
            _init_repo(repo)
            with mock.patch("orchestrator.trust.state_root", return_value=home / ".orchestrator"):
                set_trust(repo, "trusted")
                tp = trust_store_path()
                self.assertEqual(tp.stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(tp.parent.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
