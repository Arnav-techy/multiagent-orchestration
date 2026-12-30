"""Command-line interface (`agentmaxxing`) across library, builds, evals, rooms, worktrees, and memory."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import time
from typing import Sequence

import yaml

from evals.harness import (
    FINDING_OUTPUT_SCHEMA,
    promote_in_profile,
    run_three_arm_eval,
    write_eval_report,
)
from evals.schema import EvalCase, load_eval_fixtures
from evals.scorer import ObservedFinding
from orchestrator.antigravity_plugin import default_plugin_dir, install_plugin, uninstall_plugin
from orchestrator.compiler import CompilerError, SUPPORTED_ENGINES, compile_ephemeral, compile_installed
from orchestrator.discovery import discover_library
from orchestrator.doctor import run_doctor
from orchestrator.importer import import_skills_from_source
from orchestrator.init_repo import init_target_repo
from orchestrator.memory import (
    append_inbox,
    list_inbox,
    promote_entries,
    read_shared_memory,
    sanitize_terminal_text,
)
from orchestrator.profiles import disable_in_profile, enable_in_profile
from orchestrator.schema import ItemStatus, PermissionTier, SchemaError
from orchestrator.uninstall import uninstall_repo
from orchestrator.worktrees import add_worktree_seat, cleanup_worktrees, merge_worktrees, verify_worktree_ownership
from runner.adapters.antigravity_cli import AntigravityCLIAdapter, find_agy_binary
from runner.adapters.base import SeatRequest, SeatResponse
from runner.adapters.claude_cli import ClaudeCLIAdapter
from runner.adapters.codex_cli import CodexCLIAdapter
from runner.bus import BusState, TerminalBus, message_matches_peer
from runner.room_runner import run_review, run_room
from runner.sandbox import run_limited
from runner.terminal_worker import TerminalWorker, _resolve_system_prompt
from runner.tmux_swarm import launch_swarm, stop_tmux_session


DEFAULT_LIBRARY_ROOT = Path(
    os.environ.get("ORCH_LIBRARY", str(Path(__file__).resolve().parent.parent))
)

AGENT_ALIASES: dict[str, str] = {
    "backend": "backend-developer",
    "frontend": "frontend-developer",
    "senior": "senior-developer",
    "architect": "system-design-engineer",
    "designer": "ui-designer",
    "devops": "devops-engineer",
    "reviewer": "code-reviewer",
    "auditor": "security-auditor",
    "security": "security-auditor",
    "tester": "backend-tester",
}

KNOWN_SUBCOMMANDS: frozenset[str] = frozenset({
    "agent", "skill", "exec",
    "run", "swarm", "say", "stop", "init", "list", "enable", "disable", "build",
    "doctor", "antigravity", "auth", "trust", "completion", "_complete",
    "uninstall", "import", "eval", "promote", "review",
    "room", "worktree", "memory", "term",
    "checkpoint", "undo", "ship", "apply",
})


def _parse_engines(raw: str) -> tuple[str, ...]:
    if raw == "all":
        return SUPPORTED_ENGINES
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return tuple(parts)


def _pick_default_engine() -> str:
    import shutil

    if find_agy_binary():
        return "antigravity"
    if shutil.which("claude") or (Path.home() / ".local" / "bin" / "claude").exists():
        return "claude"
    if shutil.which("codex"):
        return "codex"
    return "claude"


def _with_default_engine(agents: list[str] | None) -> list[str] | None:
    """Give each `name[:engine]` without an engine the default one."""
    return [a if ":" in a else f"{a}:{_pick_default_engine()}" for a in agents] if agents else None


def _open_bus(bus: TerminalBus) -> None:
    """Prepare a bus for new workers: `agentmaxxing stop` must not block the next run."""
    state = bus.init_state()
    if state.status == "stopped":
        bus.resume()
    elif state.status == "paused":
        print(f"Bus '{bus.bus_id}' is paused: {state.pause_reason}. Continue with: agentmaxxing term resume {bus.bus_id}")


def _resolve_agent_alias(name: str, agents: dict) -> str:
    """Resolve short aliases only when no agent with the exact name exists."""
    return name if name in agents else AGENT_ALIASES.get(name, name)


def _split_global_flags(argv: Sequence[str]) -> tuple[Path, list[str]]:
    """Extract top-level `--library` flag before deciding subcommand vs shorthand mode."""
    library = DEFAULT_LIBRARY_ROOT
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--library" and i + 1 < len(argv):
            library = Path(argv[i + 1])
            i += 2
            continue
        if tok.startswith("--library="):
            library = Path(tok.split("=", 1)[1])
            i += 1
            continue
        rest.append(tok)
        i += 1
    return library, rest


def _build_shorthand_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentmaxxing",
        description="Run an agent or skill directly: `agentmaxxing <agent-or-skill> [--swarm [companions...]] [--prompt \"...\"]`.",
    )
    parser.add_argument("target", help="Agent name (or alias, supports name[:engine]) or skill name from library/.")
    parser.add_argument(
        "--swarm",
        nargs="*",
        default=None,
        metavar="COMPANION",
        help="Launch a tmux swarm (optionally list companion agent names after --swarm).",
    )
    parser.add_argument("--prompt", default=None, help="Run directly with this prompt (or send to the swarm once started).")
    parser.add_argument("--engine", choices=["antigravity", "claude", "codex", "cmd", "echo"], default=None)
    parser.add_argument("--skill", action="append", dest="skills", default=[])
    parser.add_argument("--tier", choices=["T1", "T2", "T3", "T4"], default=None)
    parser.add_argument("--bus", default="default", help="Shared bus id (default: 'default').")
    parser.add_argument("--exec", dest="exec_cmd", default=None, help="Shell command when --engine cmd.")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--no-tmux", action="store_true")
    parser.add_argument("--no-attach", action="store_true")
    parser.add_argument("--bus-root", type=Path, default=None)
    return parser


def _attach_read_only_context(repo_root: Path, system_prompt: str, user_prompt: str) -> tuple[str, str]:
    """Give read-only direct turns the sanitized working-tree diff and warn against reading `.git/`."""
    note = (
        "\n\n## Headless Read-Only Note\n"
        "You are running read-only without shell access. Do NOT call `read_file` on `.git/` paths "
        "(headless `agy` auto-denies them and aborts the turn)."
    )
    sys_out = system_prompt if ".git/" in system_prompt and "auto-denies" in system_prompt else system_prompt + note
    if "diff --git " in user_prompt or not (repo_root / ".git").exists():
        return sys_out, user_prompt
    try:
        from runner.egress import load_orchignore
        from runner.room_runner import _cap_diff_by_bytes, compute_repo_diff

        diff_text, _blocked = compute_repo_diff(repo_root, ignore_patterns=load_orchignore(repo_root))
    except Exception as exc:
        print(f"WARNING: could not attach working-tree diff: {exc}", file=sys.stderr)
        return sys_out, user_prompt
    if not diff_text.strip():
        return sys_out, user_prompt
    kept, omitted = _cap_diff_by_bytes(diff_text)
    extra = ""
    if kept.strip():
        extra += f"\n\n## Current Working-Tree Diff (sanitized)\n\n```diff\n{kept.rstrip()}\n```"
    if omitted:
        extra += "\n\n## Omitted Diff Files (size cap)\n" + "\n".join(f"- {p}" for p in omitted)
    return sys_out, user_prompt + extra


def _invoke_direct(
    *,
    seat_name: str,
    engine: str,
    system_prompt: str,
    user_prompt: str,
    repo_root: Path,
    tier: PermissionTier,
    exec_cmd: str | None = None,
) -> int:
    """Run a single one-shot agent or skill prompt directly without joining a bus."""
    import signal
    import subprocess
    import threading

    if engine == "echo":
        print(f"[echo] ({seat_name}) {user_prompt}")
        return 0
    writes = tier in (PermissionTier.T3, PermissionTier.T4)
    timeout_sec = 900 if writes else 300
    if engine == "cmd":
        if not exec_cmd:
            raise SchemaError("--exec <command> is required when --engine cmd")
        is_main = threading.current_thread() is threading.main_thread()
        prev_handlers = {}
        handled_sigs = [signal.SIGTERM]
        if hasattr(signal, "SIGHUP"):
            handled_sigs.append(signal.SIGHUP)

        def _abort(signum: int, _frame) -> None:
            raise SystemExit(128 + signum)

        if is_main:
            for sig in handled_sigs:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _abort)
        try:
            proc = run_limited(
                exec_cmd,
                timeout=timeout_sec,
                cwd=repo_root.resolve(),
                input_text=json.dumps({"seat": seat_name, "system_prompt": system_prompt, "prompt": user_prompt}),
                shell=True,
            )
        except subprocess.TimeoutExpired:
            print(f"Error: command timed out after {timeout_sec}s", file=sys.stderr)
            return 1
        finally:
            if is_main:
                for sig, prev in prev_handlers.items():
                    signal.signal(sig, prev)
        if proc.stdout:
            print(proc.stdout.rstrip())
        if proc.returncode != 0 and proc.stderr:
            print(proc.stderr.rstrip(), file=sys.stderr)
        return proc.returncode

    if writes and engine in ("antigravity", "claude", "codex"):
        try:
            from orchestrator.safety import create_checkpoint

            cp_id = create_checkpoint(repo_root, f"{seat_name} direct turn")
        except Exception as exc:
            print(f"Error: failed to create checkpoint: {exc}", file=sys.stderr)
            return 1
        print(f"checkpoint {cp_id} (restore with: agentmaxxing undo {cp_id})")

    if tier in (PermissionTier.T1, PermissionTier.T2):
        system_prompt, user_prompt = _attach_read_only_context(repo_root.resolve(), system_prompt, user_prompt)

    req = SeatRequest(
        seat_name=seat_name,
        engine=engine,
        permission_tier=tier,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        cwd=repo_root.resolve(),
        timeout_sec=timeout_sec,
    )
    from orchestrator.format_out import print_agent_output, thinking_spinner

    with thinking_spinner(f"Running {seat_name} ({engine})"):
        if engine == "antigravity":
            resp = AntigravityCLIAdapter().invoke(req)
        elif engine == "claude":
            resp = ClaudeCLIAdapter().invoke(req)
        elif engine == "codex":
            resp = CodexCLIAdapter().invoke(req)
        else:
            raise SchemaError(f"Unsupported engine '{engine}'")

    if resp.is_error:
        print(f"Error ({resp.error_type}): {resp.error_message}", file=sys.stderr)
        return 1
    print_agent_output(resp.content, header=f"{seat_name} · {engine}")
    return 0


def _split_multi_agent_argv(rest_argv: list[str]) -> tuple[list[str], list[tuple[str, list[str], str | None, str | None]]]:
    """Extract repeated `agent <name> [--skill ...] [--engine ...] [--tier ...]` segments from shorthand argv."""
    value_flags = {"--prompt", "--engine", "--skill", "--tier", "--bus", "--exec", "--repo", "--bus-root"}
    primary: list[str] = []
    extras: list[tuple[str, list[str], str | None, str | None]] = []
    i = 0
    while i < len(rest_argv):
        tok = rest_argv[i]
        if tok in value_flags and i + 1 < len(rest_argv):
            primary.extend([tok, rest_argv[i + 1]])
            i += 2
            continue
        if tok == "agent" and primary:
            if i + 1 >= len(rest_argv) or rest_argv[i + 1].startswith("-"):
                raise SchemaError("Expected an agent name after 'agent'")
            name = rest_argv[i + 1]
            i += 2
            m_skills: list[str] = []
            m_engine: str | None = None
            m_tier: str | None = None
            while i < len(rest_argv):
                sub = rest_argv[i]
                if sub == "--skill" and i + 1 < len(rest_argv):
                    m_skills.append(rest_argv[i + 1])
                    i += 2
                elif sub.startswith("--skill="):
                    m_skills.append(sub.split("=", 1)[1])
                    i += 1
                elif sub == "--engine" and i + 1 < len(rest_argv):
                    m_engine = rest_argv[i + 1]
                    i += 2
                elif sub.startswith("--engine="):
                    m_engine = sub.split("=", 1)[1]
                    i += 1
                elif sub == "--tier" and i + 1 < len(rest_argv):
                    m_tier = rest_argv[i + 1]
                    i += 2
                elif sub.startswith("--tier="):
                    m_tier = sub.split("=", 1)[1]
                    i += 1
                else:
                    break
            extras.append((name, m_skills, m_engine, m_tier))
            continue
        primary.append(tok)
        i += 1
    return primary, extras


def _handle_shorthand(library_root: Path, rest_argv: list[str]) -> int:
    """Dispatch `agentmaxxing <agent-or-skill> [agent <other> ...] [--swarm ...] [--prompt \"...\"]`."""
    primary_argv, extra_agents = _split_multi_agent_argv(rest_argv)
    args = _build_shorthand_parser().parse_args(primary_argv)
    cat = discover_library(library_root, include_examples=False)
    if cat.errors:
        raise SchemaError("Library errors:\n" + "\n".join(cat.errors))

    raw_target = args.target.strip()
    if ":" in raw_target:
        target_name, target_engine = raw_target.split(":", 1)
        target_name = target_name.strip()
        engine = target_engine.strip()
    else:
        target_name = raw_target
        engine = args.engine or _pick_default_engine()

    resolved_agent = _resolve_agent_alias(target_name, cat.agents)
    agent_spec = cat.agents.get(resolved_agent)
    skill_spec = cat.skills.get(target_name) if agent_spec is None else None
    is_adhoc_agent = agent_spec is None and skill_spec is None and (":" in raw_target and engine in ("echo", "cmd"))

    if agent_spec is None and skill_spec is None and not is_adhoc_agent:
        import difflib

        avail_agents = ", ".join(sorted(cat.agents)) or "(none)"
        avail_skills = ", ".join(sorted(cat.skills)) or "(none)"
        matches = difflib.get_close_matches(target_name, sorted(KNOWN_SUBCOMMANDS), n=1, cutoff=0.7)
        hint = f"\n  Did you mean '{matches[0]}'?" if matches else ""
        raise SchemaError(
            f"'{target_name}' is not a known subcommand, agent, or skill.{hint}\n"
            f"  Agents: {avail_agents}\n"
            f"  Skills: {avail_skills}\n"
            f"  Run `agentmaxxing --help` to see all subcommands."
        )

    # Case 1: Skill target without --swarm or --prompt -> show info & usage
    if skill_spec is not None and args.swarm is None and not extra_agents and not args.prompt:
        print(f"Skill: {skill_spec.name} ({skill_spec.category})")
        print(f"  {skill_spec.description}")
        print(f"  Run once:  agentmaxxing {skill_spec.name} --prompt \"<your task>\"")
        print(f"  As swarm:  agentmaxxing {skill_spec.name} --swarm --prompt \"<your task>\"")
        return 0

    default_tier = (
        PermissionTier(args.tier)
        if args.tier
        else (agent_spec.permission_tier if agent_spec is not None else PermissionTier.T2)
    )

    # Case 2: --swarm mode (or multiple repeated `agent <name>` entries)
    if args.swarm is not None or extra_agents:
        shared_skills = list(args.skills)
        member_specs: list[tuple[str, list[str], str | None, str | None]]
        if skill_spec is not None:
            shared_skills.append(skill_spec.name)
            if args.swarm:
                member_specs = [(m, shared_skills, None, None) for m in args.swarm]
            elif extra_agents:
                member_specs = [(n, [*shared_skills, *sk], en, tr) for n, sk, en, tr in extra_agents]
            else:
                defaults = [n for n in ("code-reviewer", "backend-developer") if n in cat.agents]
                member_specs = [(m, shared_skills, None, None) for m in (defaults or [target_name])]
        elif extra_agents:
            member_specs = [
                (raw_target, list(args.skills), None, args.tier),
                *extra_agents,
                *((m, shared_skills, None, None) for m in (args.swarm or [])),
            ]
        else:
            raw_members = [raw_target, *(args.swarm or [])]
            if not args.swarm and agent_spec is not None:
                companion = "backend-developer" if resolved_agent == "code-reviewer" else "code-reviewer"
                if companion in cat.agents and companion != resolved_agent:
                    raw_members.append(companion)
            member_specs = [(m, shared_skills, None, None) for m in raw_members]

        workers: list[dict] = []
        seen_names: set[str] = set()
        for raw, m_skills, m_eng_override, m_tier_override in member_specs:
            if ":" in raw:
                m_name, m_eng = raw.split(":", 1)
                m_name, m_eng = m_name.strip(), m_eng.strip()
            else:
                m_name, m_eng = raw.strip(), (m_eng_override or engine)
            m_resolved = _resolve_agent_alias(m_name, cat.agents)
            m_spec = cat.agents.get(m_resolved)
            if m_spec is None and m_eng not in ("echo", "cmd"):
                avail = ", ".join(sorted(cat.agents)) or "(none)"
                raise SchemaError(f"Companion agent '{m_name}' not found in library/agents/. Available: {avail}.")
            peer_name = m_resolved if m_spec is not None else m_name
            if peer_name in seen_names:
                continue
            seen_names.add(peer_name)
            tier_val = (
                PermissionTier(m_tier_override).value
                if m_tier_override
                else (PermissionTier(args.tier).value if args.tier else (m_spec.permission_tier.value if m_spec else "T2"))
            )
            workers.append({
                "name": peer_name,
                "engine": m_eng,
                "agent": m_resolved if m_spec is not None else None,
                "skills": list(m_skills),
                "tier": tier_val,
                "repo": str(args.repo.resolve()),
                "library": str(library_root.resolve()),
                "exec": args.exec_cmd,
            })

        bus = TerminalBus(args.bus, bus_root=args.bus_root)
        _open_bus(bus)
        use_tmux = not args.no_tmux
        want_attach = use_tmux and not args.no_attach
        res = launch_swarm(
            args.bus,
            workers,
            orch_bin="agentmaxxing",
            bus_root=args.bus_root,
            use_tmux=use_tmux,
            attach=False if args.prompt else want_attach,
        )
        print(f"Swarm '{args.bus}' launched ({res.mode}, session={res.session_name}) with {len(workers)} agent(s): {', '.join(w['name'] for w in workers)}")
        missing: list[str] = []
        if args.prompt or res.mode == "background" or args.no_attach:
            missing = _wait_for_workers(bus, [w["name"] for w in workers])
            if missing:
                print(f"  [warn] worker(s) not yet registered: {', '.join(missing)}")
        if args.prompt:
            lead = workers[0]["name"]
            if lead not in missing:
                msg = bus.post("user", f"@{lead} {args.prompt}", sender_kind="human", engine="human", msg_type="task")
                print(f"Sent #{msg.seq} -> @{lead}")
            else:
                print(f"  [warn] @{lead} has not registered yet; send once ready with: agentmaxxing say @{lead} \"{args.prompt}\"")
            if res.mode == "tmux" and want_attach:
                import shutil
                import subprocess

                tmux_bin = shutil.which("tmux")
                if tmux_bin:
                    subprocess.run([tmux_bin, "attach-session", "-t", res.session_name], check=False)
        return 0

    # Case 3: Direct one-shot --prompt (for agent or skill)
    if args.prompt:
        skill_list = list(args.skills)
        if skill_spec is not None and skill_spec.name not in skill_list:
            skill_list.append(skill_spec.name)
        seat_name = resolved_agent if agent_spec is not None else target_name
        sys_prompt, resolved_tier = _resolve_system_prompt(
            library_root,
            peer_name=seat_name,
            agent_name=resolved_agent if agent_spec is not None else None,
            skill_names=skill_list,
            inline_prompt=None,
            default_tier=default_tier,
        )
        return _invoke_direct(
            seat_name=seat_name,
            engine=engine,
            system_prompt=sys_prompt,
            user_prompt=args.prompt,
            repo_root=args.repo,
            tier=PermissionTier(args.tier) if args.tier else resolved_tier,
            exec_cmd=args.exec_cmd,
        )

    # Case 4: Bare agent name -> run worker listening on the bus
    bus = TerminalBus(args.bus, bus_root=args.bus_root)
    _open_bus(bus)
    worker = TerminalWorker(
        bus,
        name=resolved_agent if agent_spec is not None else target_name,
        engine=engine,
        library_root=library_root,
        repo_root=args.repo,
        agent_name=resolved_agent if agent_spec is not None else None,
        skill_names=args.skills,
        exec_cmd=args.exec_cmd,
        permission_tier=default_tier,
    )
    return worker.run(once=args.once, start_from_head=True)


def _stop_bus(bus: TerminalBus, reason: str, kill_tmux: bool) -> tuple[BusState, bool]:
    import signal

    st = bus.stop(reason)
    # Signal live worker PIDs so any running turn aborts immediately rather than waiting for its timeout.
    for peer in bus.get_registry(reap_stale=True).values():
        if peer.pid != os.getpid() and peer.status in ("idle", "busy"):
            try:
                os.kill(peer.pid, signal.SIGTERM)
            except OSError:
                pass
    killed = stop_tmux_session(bus.bus_id) if kill_tmux else False
    return st, killed


def _repo_top(folder: Path) -> Path:
    """The top folder of the repo, so that these commands also work from a subfolder."""
    import subprocess

    proc = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    return Path(proc.stdout.strip()) if proc.returncode == 0 else folder.resolve()


def _safety_command(args: argparse.Namespace, *, library_root: Path) -> int:
    from orchestrator import safety, ship

    repo = _repo_top(args.repo)
    if args.command == "ship":
        here = args.repo.resolve()
        sub = here.relative_to(repo.resolve()).as_posix() if here.is_relative_to(repo.resolve()) else "."
        if bool(args.task.strip()) == bool(args.resume):
            raise SchemaError("Say what to build, or use --resume <run>")
        names = [AGENT_ALIASES.get(a, a) for a in args.agents]
        try:
            outcome = ship.ship(
                repo, args.task, library_root=library_root, agents=names, checks=args.checks, rounds=args.rounds,
                apply=not args.no_apply, network_checks=args.network_checks, log=lambda line: print(line, flush=True), resume=args.resume,
                sub="" if sub == "." else sub,
            )
        except KeyboardInterrupt:
            return 130
        return 0 if outcome.applied or (args.no_apply and not outcome.reasons) else 2
    if args.command == "apply":
        outcome = ship.apply_run(repo, args.run_id)
        print(f"Applied {len(outcome.changes)} file(s), not committed. Put everything back with: agentmaxxing undo")
        return 0
    if args.command == "checkpoint":
        print(f"Saved checkpoint {safety.create_checkpoint(repo, 'manual')} of {repo}. Go back with: agentmaxxing undo")
        return 0
    if args.list_only:
        for point in safety.list_checkpoints(repo):
            print(f"{point.checkpoint_id}  {point.note}")
        return 0
    saved, changed = safety.undo_to(repo, args.checkpoint_id)
    for status, rel in changed:
        print(f"  {({'A': 'brought back', 'D': 'removed'}).get(status, 'restored')} {rel}")
    print(f"{len(changed)} file(s) put back. To reverse this: agentmaxxing undo {saved}")
    return 0


def _wait_for_workers(bus: TerminalBus, expected: Sequence[str], timeout_sec: float = 10.0) -> list[str]:
    """Wait up to `timeout_sec` until every expected worker is registered live on `bus`."""
    deadline = time.monotonic() + timeout_sec
    while True:
        reg = bus.get_registry(reap_stale=True)
        missing = [name for name in expected if name not in reg or reg[name].status not in ("idle", "busy")]
        if not missing or time.monotonic() >= deadline:
            return missing
        time.sleep(0.1)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentmaxxing",
        description=(
            "Multi-agent orchestration CLI.\n"
            "Shorthand: `agentmaxxing <agent-or-skill> [--swarm [companions...]] [--prompt \"...\"]`"
        ),
    )
    parser.add_argument(
        "--library",
        type=Path,
        default=DEFAULT_LIBRARY_ROOT,
        help="Path to the orchestration library root (or set ORCH_LIBRARY).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # Shortcut commands: one command + agent name
    p_run = sub.add_parser("run", help="Start a subagent in this terminal: `agentmaxxing run <agent>`.")
    p_run.add_argument("agent", help="Agent name from library/agents/ (or custom name with --prompt/--engine echo|cmd).")
    p_run.add_argument("--bus", default="default", help="Shared bus id (default: 'default').")
    p_run.add_argument("--engine", choices=["antigravity", "claude", "codex", "cmd", "echo"], default=None)
    p_run.add_argument("--skill", action="append", dest="skills", default=[])
    p_run.add_argument("--prompt", default=None, help="Optional inline system prompt for ad-hoc agents.")
    p_run.add_argument("--exec", dest="exec_cmd", default=None, help="Shell command when --engine cmd.")
    p_run.add_argument("--repo", type=Path, default=Path.cwd())
    p_run.add_argument("--once", action="store_true")
    p_run.add_argument("--bus-root", type=Path, default=None)

    p_swarm = sub.add_parser("swarm", help="Launch multiple agents in tmux panes: `agentmaxxing swarm <a1> <a2> ...`.")
    p_swarm.add_argument("agents", nargs="+", help="One or more agent names (supports name[:engine]).")
    p_swarm.add_argument("--bus", default="default", help="Shared bus id (default: 'default').")
    p_swarm.add_argument("--engine", choices=["antigravity", "claude", "codex", "cmd", "echo"], default=None)
    p_swarm.add_argument("--repo", type=Path, default=Path.cwd())
    p_swarm.add_argument("--no-tmux", action="store_true")
    p_swarm.add_argument("--no-attach", action="store_true")
    p_swarm.add_argument("--bus-root", type=Path, default=None)

    p_say = sub.add_parser("say", help="Send a message to an agent: `agentmaxxing say @agent \"message\"`.")
    p_say.add_argument("target", help="Target @agent or @all.")
    p_say.add_argument("body", help="Message or task text.")
    p_say.add_argument("--bus", default="default")
    p_say.add_argument("--bus-root", type=Path, default=None)

    p_stop_short = sub.add_parser("stop", help="Stop the default (or named) terminal swarm bus.")
    p_stop_short.add_argument("--bus", default="default")
    p_stop_short.add_argument("--kill-tmux", action="store_true")
    p_stop_short.add_argument("--bus-root", type=Path, default=None)

    # init
    p_ship = sub.add_parser("ship", help="A team builds a change in a private copy; your repo changes only if every check passes.")
    p_ship.add_argument("task", nargs="?", default="", help="What to build, in plain words.")
    p_ship.add_argument("--resume", metavar="RUN", help="Continue a run that was interrupted, for example by a usage limit.")
    p_ship.add_argument("--agent", action="append", dest="agents", default=[], help="Developer to use (repeatable). Default: the architect picks.")
    p_ship.add_argument("--check", action="append", dest="checks", default=[], help="Command that must pass (repeatable). Default: found automatically.")
    p_ship.add_argument("--rounds", type=int, choices=range(0, 6), default=2, help="How often problems go back to be fixed (default 2).")
    p_ship.add_argument("--no-apply", action="store_true", help="Never change the repo; only show the result.")
    p_ship.add_argument("--network-checks", action="store_true", help="Let the checks use the network.")
    p_ship.add_argument("--repo", type=Path, default=Path.cwd())

    p_apply = sub.add_parser("apply", help="Apply a ship run that was held back, after you have read it.")
    p_apply.add_argument("run_id")
    p_apply.add_argument("--repo", type=Path, default=Path.cwd())

    p_cp = sub.add_parser("checkpoint", help="Save every file of this project now.")
    p_cp.add_argument("--repo", type=Path, default=Path.cwd())

    p_undo = sub.add_parser("undo", help="Put every file back as it was at a checkpoint (the newest by default).")
    p_undo.add_argument("checkpoint_id", nargs="?")
    p_undo.add_argument("--list", action="store_true", dest="list_only", help="Only show the saved points.")
    p_undo.add_argument("--repo", type=Path, default=Path.cwd())

    p_init = sub.add_parser("init", help="Initialize .orchestrator/ in any target repo.")
    p_init.add_argument("repo", nargs="?", type=Path, default=Path.cwd())

    # list
    p_list = sub.add_parser("list", help="List agents, skills, profiles, and errors.")
    p_list.add_argument("--include-examples", action="store_true")
    p_list.add_argument("--json", action="store_true")

    # enable
    p_en = sub.add_parser("enable", help="Enable a library agent or skill in a profile.")
    p_en.add_argument("item", help="Agent or skill name.")
    p_en.add_argument("--profile", required=True)
    p_en.add_argument("--kind", choices=["agent", "skill"], default=None)
    p_en.add_argument("--status", choices=["candidate", "active", "manual-accept"], default="candidate")
    p_en.add_argument("--engine", default="claude")
    p_en.add_argument("--skill", action="append", dest="extra_skills", default=None)

    # disable
    p_dis = sub.add_parser("disable", help="Disable an item from a profile (keeps in library).")
    p_dis.add_argument("item")
    p_dis.add_argument("--profile", required=True)
    p_dis.add_argument("--kind", choices=["agent", "skill"], default=None)

    # build
    p_build = sub.add_parser("build", help="Compile a profile to Installed or Ephemeral targets.")
    p_build.add_argument("--profile", required=True)
    p_build.add_argument("--target", choices=["installed", "ephemeral"], default="installed")
    p_build.add_argument("--engine", default="claude,antigravity", help="claude, antigravity, codex, comma-list, or 'all'")
    p_build.add_argument("--repo", type=Path, default=Path.cwd())
    p_build.add_argument("--out", type=Path, default=None, help="Output dir for ephemeral builds.")
    p_build.add_argument("--global", dest="is_global", action="store_true")
    p_build.add_argument("--with-dispatchers", action="store_true", help="Also compile /orch-* dispatcher skills.")
    p_build.add_argument("--strict", action="store_true", help="Fail on any lossy engine mapping.")

    # doctor
    p_doc = sub.add_parser("doctor", help="Run static opt-in, drift, and CLI contract checks.")
    p_doc.add_argument("--repo", type=Path, default=Path.cwd())
    p_doc.add_argument("--require-cli", action="store_true")
    p_doc.add_argument("--record-baseline", action="store_true")
    p_doc.add_argument("--json", action="store_true")

    # completion
    p_comp = sub.add_parser("completion", help="Print shell tab-completion script (bash, zsh, fish).")
    p_comp.add_argument("shell", choices=["bash", "zsh", "fish"])

    # trust (user-side canonical-path trust store)
    p_trust = sub.add_parser("trust", help="Manage explicit repo trust levels (~/.orchestrator/trust.json).")
    p_trust.add_argument("path", nargs="?", type=Path, default=None, help="Directory to trust, untrust, or check.")
    p_trust.add_argument("--untrust", action="store_true", help="Revoke trust for path.")
    p_trust.add_argument("--check", action="store_true", help="Exit 0 if trusted, 1 if untrusted.")
    p_trust.add_argument("--list", action="store_true", help="List explicitly trusted paths.")

    # auth (dedicated isolated sandbox keyring)
    p_auth = sub.add_parser("auth", help="Manage the dedicated isolated keyring used by sandboxed agents.")
    p_auth.add_argument("engine", choices=["antigravity"])
    p_auth.add_argument("--no-browser", action="store_true", help="Print sign-in URL and paste authorization code.")
    p_auth.add_argument("--status", action="store_true", help="Check sign-in status inside the isolated keyring.")
    p_auth.add_argument("--logout", action="store_true", help="Sign out inside the isolated keyring.")
    p_auth.add_argument("--reset", action="store_true", help="Delete the dedicated sandbox keyring directory.")

    # antigravity
    p_agy = sub.add_parser("antigravity", help="Install the library as native Antigravity subagents in every project.")
    p_agy.add_argument("action", choices=["install", "uninstall"])
    p_agy.add_argument("--dest", type=Path, default=None, help="Plugin folder (default: ~/.gemini/config/plugins/orch-team).")
    p_agy.add_argument("--force", action="store_true", help="Replace generated files even if edited by hand.")

    # uninstall
    p_un = sub.add_parser("uninstall", help="Cleanly uninstall orch-managed files from a repo.")
    p_un.add_argument("--repo", type=Path, default=Path.cwd())
    p_un.add_argument("--force", action="store_true")

    # import
    p_imp = sub.add_parser("import", help="Safely import stripped skills from a git repo or local dir.")
    p_imp.add_argument("source", help="Git URL or local path.")
    p_imp.add_argument("--skill", action="append", dest="skills", default=None)
    p_imp.add_argument("--category", default="imported")
    p_imp.add_argument("--ref", default=None)
    p_imp.add_argument("--source-label", default=None)
    p_imp.add_argument("--allow-hooks", action="store_true")
    p_imp.add_argument("--update", action="store_true")

    # eval
    p_eval = sub.add_parser("eval", help="Run 3-arm deterministic eval against library item.")
    p_eval.add_argument("item", help="Candidate agent or skill name.")
    p_eval.add_argument("--category", default=None, help="Filter fixture category (seeded_bugs, vulns, bloat).")
    p_eval.add_argument("--runs", type=int, default=5)
    p_eval.add_argument("--allow-low-n", action="store_true")
    p_eval.add_argument("--isolation", choices=["setting-sources", "bare"], default="setting-sources")
    p_eval.add_argument("--report-out", type=Path, default=None)

    # promote
    p_prom = sub.add_parser("promote", help="Promote an item per engine (`active` via eval or `--manual-accept`).")
    p_prom.add_argument("item")
    p_prom.add_argument("--profile", required=True)
    p_prom.add_argument("--engine", default="claude")
    p_prom.add_argument("--manual-accept", action="store_true")
    p_prom.add_argument("--eval-report", type=Path, default=None)

    # review (/orch-review)
    p_rev = sub.add_parser("review", help="Run parallel read-only reviewers + synthesizer on git diff.")
    p_rev.add_argument("--profile", default=None)
    p_rev.add_argument("--agent", action="append", dest="adhoc_agents", default=None, help="Ad-hoc agent name[:engine] (zero-init).")
    p_rev.add_argument("--skill", action="append", dest="adhoc_skills", default=[], help="Ad-hoc opt-in skill to attach.")
    p_rev.add_argument("--repo", type=Path, default=Path.cwd())
    p_rev.add_argument("--base-ref", default=None)
    p_rev.add_argument("--synthesizer", default=None)
    p_rev.add_argument("--max-cost-usd", type=float, default=2.00)
    p_rev.add_argument("--timeout", type=int, default=300)

    # room (/orch-room)
    p_room = sub.add_parser("room", help="Run high-stakes commit-reveal deliberation room.")
    p_room.add_argument("agenda")
    p_room.add_argument("--profile", default=None)
    p_room.add_argument("--agent", action="append", dest="adhoc_agents", default=None, help="Ad-hoc agent name[:engine] (zero-init).")
    p_room.add_argument("--skill", action="append", dest="adhoc_skills", default=[], help="Ad-hoc opt-in skill to attach.")
    p_room.add_argument("--repo", type=Path, default=Path.cwd())
    p_room.add_argument("--max-rounds", type=int, default=2)
    p_room.add_argument("--max-cost-usd", type=float, default=3.00)
    p_room.add_argument("--timeout", type=int, default=300)
    p_room.add_argument("--allow-single-vendor", action="store_true")

    # worktree (/orch-squad)
    p_wt = sub.add_parser("worktree", help="Manage external git worktrees and ownership manifests.")
    wt_sub = p_wt.add_subparsers(dest="wt_cmd", required=True)
    wt_add = wt_sub.add_parser("add")
    wt_add.add_argument("--repo", type=Path, default=Path.cwd())
    wt_add.add_argument("--room", required=True)
    wt_add.add_argument("--agent", required=True)
    wt_add.add_argument("--own", action="append", required=True, help="Owned file/dir glob (repeatable).")
    wt_ver = wt_sub.add_parser("verify")
    wt_ver.add_argument("--repo", type=Path, default=Path.cwd())
    wt_ver.add_argument("--room", required=True)
    wt_ver.add_argument("--agent", required=True)
    wt_mrg = wt_sub.add_parser("merge")
    wt_mrg.add_argument("--repo", type=Path, default=Path.cwd())
    wt_mrg.add_argument("--room", required=True)
    wt_cln = wt_sub.add_parser("cleanup")
    wt_cln.add_argument("--repo", type=Path, default=Path.cwd())
    wt_cln.add_argument("--room", required=True)
    wt_cln.add_argument("--force", action="store_true", help="Discard uncommitted or unmerged work.")

    # memory
    p_mem = sub.add_parser("memory", help="Manage inbox-promoted repository memory.")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", required=True)
    m_wr = mem_sub.add_parser("write")
    m_wr.add_argument("--repo", type=Path, default=Path.cwd())
    m_wr.add_argument("--agent", required=True)
    m_wr.add_argument("--content", required=True)
    m_wr.add_argument("--tag", action="append", dest="tags", default=[])
    m_in = mem_sub.add_parser("inbox")
    m_in.add_argument("--repo", type=Path, default=Path.cwd())
    m_in.add_argument("--all", action="store_true")
    m_pr = mem_sub.add_parser("promote")
    m_pr.add_argument("ids", nargs="+")
    m_pr.add_argument("--repo", type=Path, default=Path.cwd())
    m_pr.add_argument("--curator", default="human")
    m_rd = mem_sub.add_parser("read")
    m_rd.add_argument("--repo", type=Path, default=Path.cwd())

    # term (multi-terminal autonomous subagent mesh)
    p_term = sub.add_parser("term", help="Run autonomous talking subagents across multiple terminals/tmux panes.")
    t_sub = p_term.add_subparsers(dest="term_cmd", required=True)

    t_init = t_sub.add_parser("init", help="Create or inspect a persistent terminal bus.")
    t_init.add_argument("bus_id")
    t_init.add_argument("--bus-root", type=Path, default=None)
    t_init.add_argument("--max-messages", type=int, default=30)
    t_init.add_argument("--max-ping-pong", type=int, default=6)
    t_init.add_argument("--max-cost-usd", type=float, default=5.0)

    t_join = t_sub.add_parser("join", help="Attach this terminal as an autonomous worker watching the bus.")
    t_join.add_argument("bus_id")
    t_join.add_argument("--name", required=True)
    t_join.add_argument("--engine", choices=["antigravity", "claude", "codex", "cmd", "echo"], default="claude")
    t_join.add_argument("--agent", default=None, help="Optional agent name from library/agents/.")
    t_join.add_argument("--skill", action="append", dest="skills", default=[])
    t_join.add_argument("--tier", choices=["T1", "T2", "T3", "T4"], default="T2")
    t_join.add_argument("--repo", type=Path, default=Path.cwd())
    t_join.add_argument("--channel", action="append", dest="channels", default=[])
    t_join.add_argument("--system-prompt", default=None)
    t_join.add_argument("--exec", dest="exec_cmd", default=None, help="Shell command for --engine cmd.")
    t_join.add_argument("--listen-all", action="store_true", help="Wake on all messages in joined channels.")
    t_join.add_argument("--once", action="store_true", help="Handle one matching message and exit.")
    t_join.add_argument("--from-start", action="store_true", help="Process existing messages from seq 0.")
    t_join.add_argument("--poll-interval", type=float, default=0.25)
    t_join.add_argument("--timeout", type=int, default=None, help="Seconds per turn (default 300, or 900 for T3/T4).")
    t_join.add_argument("--turn-budget-usd", type=float, default=0.50)
    t_join.add_argument("--bus-root", type=Path, default=None)

    t_send = t_sub.add_parser("send", help="Send a message or task to @agent or @all on the bus.")
    t_send.add_argument("bus_id")
    t_send.add_argument("--to", default=None, help="Optional target mention, e.g. @backend or @all.")
    t_send.add_argument("--body", required=True)
    t_send.add_argument("--sender", dest="sender", default="user")
    t_send.add_argument("--sender-kind", choices=["human", "agent"], default="human")
    t_send.add_argument("--channel", default="main")
    t_send.add_argument("--type", dest="msg_type", default="task")
    t_send.add_argument("--bus-root", type=Path, default=None)

    t_watch = t_sub.add_parser("watch", help="Live-tail all messages on a terminal bus.")
    t_watch.add_argument("bus_id")
    t_watch.add_argument("--since", type=int, default=0)
    t_watch.add_argument("--bus-root", type=Path, default=None)

    t_stat = t_sub.add_parser("status", help="Show live peer table, guardrails, and cost totals.")
    t_stat.add_argument("bus_id")
    t_stat.add_argument("--json", action="store_true")
    t_stat.add_argument("--bus-root", type=Path, default=None)

    t_stop = t_sub.add_parser("stop", help="Broadcast stop signal and halt watching terminals.")
    t_stop.add_argument("bus_id")
    t_stop.add_argument("--reason", default="manual stop")
    t_stop.add_argument("--kill-tmux", action="store_true")
    t_stop.add_argument("--bus-root", type=Path, default=None)

    t_res = t_sub.add_parser("resume", help="Resume a paused or stopped bus.")
    t_res.add_argument("bus_id")
    t_res.add_argument("--bus-root", type=Path, default=None)

    t_ln = t_sub.add_parser("launch", help="Spawn multiple worker terminals in tiled tmux panes or background.")
    t_ln.add_argument("bus_id")
    t_ln.add_argument("--spec", type=Path, required=True, help="YAML/JSON file listing workers.")
    t_ln.add_argument("--no-tmux", action="store_true")
    t_ln.add_argument("--attach", action="store_true")
    t_ln.add_argument("--bus-root", type=Path, default=None)

    return parser


def _finish(label: str, room_id: str, path: Path, seats: list[SeatResponse], synthesis: SeatResponse | None) -> int:
    """Report every failed seat; exit non-zero when there is no final synthesis."""
    for r in [*seats, *([synthesis] if synthesis else [])]:
        if r.is_error:
            print(f"  [failed] {r.seat_name} ({r.engine}): {r.error_type}: {r.error_message}", file=sys.stderr)
    ok = synthesis is not None and not synthesis.is_error
    print(f"{label} {'complete' if ok else 'FAILED'} ({room_id}) -> {path}")
    return 0 if ok else 1


def _claude_eval_executor(repo_root: Path, isolation: str):
    adapter = ClaudeCLIAdapter()

    def _exec(arm_name: str, case: EvalCase, sys_prompt: str) -> list[ObservedFinding]:
        prompt = (
            f"{case.prompt}\n\nRespond ONLY with valid JSON matching the schema.\n\n"
            f"```\n{case.code_or_diff}\n```"
        )
        req = SeatRequest(
            seat_name=f"eval-{arm_name}",
            engine="claude",
            permission_tier=PermissionTier.T1,
            system_prompt=sys_prompt,
            user_prompt=prompt,
            cwd=repo_root,
            max_budget_usd=0.20,
            json_schema=FINDING_OUTPUT_SCHEMA,
            isolation=isolation,
        )
        resp = adapter.invoke(req)
        if resp.is_error:
            raise SchemaError(f"Eval CLI error on {arm_name}/{case.case_id}: {resp.error_type}: {resp.error_message}")
        parsed = json.loads(resp.content)
        return [ObservedFinding.from_dict(item) for item in parsed.get("findings", [])]

    return _exec


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    library_candidate, rest_argv = _split_global_flags(raw_argv)
    if not rest_argv and argv is None and sys.stdin.isatty() and sys.stdout.isatty():
        from orchestrator.completion import interactive_pick

        picked = interactive_pick(
            library_candidate.resolve(),
            commands=tuple(sorted(c for c in KNOWN_SUBCOMMANDS if not c.startswith("_"))),
            aliases=AGENT_ALIASES,
        )
        if not picked:
            return 0
        raw_argv = [*raw_argv, *picked]
        library_candidate, rest_argv = _split_global_flags(raw_argv)
    if rest_argv and rest_argv[0] == "_complete":
        from orchestrator.completion import complete_tokens

        prev_tok = rest_argv[1] if len(rest_argv) > 1 else ""
        cur_tok = rest_argv[2] if len(rest_argv) > 2 else ""
        line_tok = rest_argv[3] if len(rest_argv) > 3 else ""
        items = complete_tokens(
            library_candidate.resolve(),
            prev_tok,
            cur_tok,
            commands=tuple(sorted(c for c in KNOWN_SUBCOMMANDS if not c.startswith("_"))),
            aliases=AGENT_ALIASES,
            line=line_tok,
        )
        if items:
            print("\n".join(items))
        return 0
    if rest_argv and rest_argv[0] in ("agent", "skill", "exec"):
        sub_name = rest_argv[0]
        tail = rest_argv[1:]
        if not tail:
            cat = discover_library(library_candidate.resolve(), include_examples=False)
            if sub_name == "agent":
                print("Agents: " + (", ".join(sorted(cat.agents)) or "(none)"))
            elif sub_name == "skill":
                print("Skills: " + (", ".join(sorted(cat.skills)) or "(none)"))
            else:
                print(f"Usage: agentmaxxing exec <agent-or-skill> [--swarm ...] [--prompt \"...\"]")
            return 0
        try:
            return _handle_shorthand(library_candidate.resolve(), tail)
        except (SchemaError, CompilerError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    if rest_argv and not rest_argv[0].startswith("-") and rest_argv[0] not in KNOWN_SUBCOMMANDS:
        try:
            return _handle_shorthand(library_candidate.resolve(), rest_argv)
        except (SchemaError, CompilerError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    parser = _build_parser()
    args = parser.parse_args(raw_argv)
    library_root = args.library.resolve()

    try:
        if args.command == "init":
            state = init_target_repo(args.repo)
            print(f"Initialized .orchestrator/ in {args.repo.resolve()} ({len(state['created_dirs'])} dirs)")
            return 0

        if args.command == "list":
            catalog = discover_library(library_root, include_examples=args.include_examples)
            if args.json:
                payload = {
                    "agents": {k: {"category": v.category, "tier": v.permission_tier.value, "status": v.status.value} for k, v in catalog.agents.items()},
                    "skills": {k: {"category": v.category, "status": v.status.value} for k, v in catalog.skills.items()},
                    "profiles": list(catalog.profiles.keys()),
                    "errors": catalog.errors,
                }
                print(json.dumps(payload, indent=2))
            else:
                print(f"Agents ({len(catalog.agents)}): {', '.join(catalog.agents) or '(none)'}")
                print(f"Skills ({len(catalog.skills)}): {', '.join(catalog.skills) or '(none)'}")
                print(f"Profiles ({len(catalog.profiles)}): {', '.join(catalog.profiles) or '(none)'}")
                if catalog.errors:
                    print("Errors:")
                    for err in catalog.errors:
                        print(f"  - {err}")
            return 1 if catalog.errors else 0

        if args.command == "enable":
            profile, resolved_kind = enable_in_profile(
                library_root,
                args.profile,
                args.item,
                kind=args.kind,
                status=ItemStatus(args.status),
                engine=args.engine,
                extra_skills=args.extra_skills,
            )
            print(f"Enabled {resolved_kind} '{args.item}' in profile '{profile.name}' as {args.status}")
            return 0

        if args.command == "disable":
            profile, changed = disable_in_profile(library_root, args.profile, args.item, kind=args.kind)
            msg = "Disabled" if changed else "Not found in"
            print(f"{msg} '{args.item}' in profile '{profile.name}'")
            return 0

        if args.command == "build":
            if args.target == "installed":
                report = compile_installed(
                    library_root,
                    args.profile,
                    args.repo,
                    global_install=args.is_global,
                    strict=args.strict,
                    engines=_parse_engines(args.engine),
                    include_dispatchers=args.with_dispatchers,
                )
            else:
                out_dir = args.out or (args.repo.resolve() / ".orchestrator" / "ephemeral" / args.profile)
                report = compile_ephemeral(library_root, args.profile, out_dir, strict=args.strict)
            print(f"Built profile '{report.profile_name}' ({report.target_mode}, engines={','.join(report.engines)}) -> {len(report.written_files)} file(s)")
            for notice in report.lossiness:
                print(f"  [lossy:{notice.engine}] {notice.item_kind}/{notice.item_name}.{notice.field_name}: {notice.reason}")
            for warn in report.warnings:
                print(f"  [warn] {warn}")
            return 0

        if args.command == "doctor":
            report = run_doctor(
                library_root,
                args.repo,
                require_cli=args.require_cli,
                record_baseline=args.record_baseline,
            )
            if args.json:
                print(
                    json.dumps(
                        {
                            "passed": report.passed,
                            "claude_version": report.claude_version,
                            "checks": [{"name": c.name, "status": c.status, "detail": c.detail} for c in report.checks],
                        },
                        indent=2,
                    )
                )
            else:
                for chk in report.checks:
                    print(f"[{chk.status}] {chk.name}: {chk.detail}")
            return 0 if report.passed else 1

        if args.command == "completion":
            from orchestrator.completion import render_completion_script

            print(render_completion_script(args.shell), end="")
            return 0

        if args.command == "trust":
            from orchestrator.trust import get_trust, list_trusted, set_trust

            if args.list:
                rows = list_trusted()
                if not rows:
                    print("(no trusted paths; all repos default to untrusted)")
                for rec in rows:
                    print(f"{rec.level:9s}  {rec.path}  ({rec.reason})")
                return 0
            target = args.path or Path.cwd()
            if args.check:
                rec = get_trust(target)
                print(f"{rec.level}: {rec.path} ({rec.reason})")
                return 0 if rec.level == "trusted" else 1
            if args.untrust:
                rec = set_trust(target, "untrusted")
                print(f"{rec.level}: {rec.path} ({rec.reason})")
                return 0
            rec = set_trust(target, "trusted")
            print(f"{rec.level}: {rec.path} (root={rec.root_commit or 'non-git'})")
            return 0

        if args.command == "auth":
            from runner.private_auth import clear_private_auth, private_auth_dir, run_private_agy_auth

            if args.reset:
                removed = clear_private_auth()
                print(f"Dedicated sandbox keyring removed={removed} ({private_auth_dir()})")
                return 0
            if args.status:
                return run_private_agy_auth(["login", "--status"])
            if args.logout:
                return run_private_agy_auth(["logout"])
            login_args = ["login", *(["--no-browser"] if args.no_browser else [])]
            print(f"Signing in using dedicated isolated keyring: {private_auth_dir()}")
            return run_private_agy_auth(login_args)

        if args.command == "antigravity":
            dest = args.dest or default_plugin_dir()
            if args.action == "install":
                n_agents, n_skills = install_plugin(library_root, dest, force=args.force)
                print(f"Installed {n_agents} subagent(s) and {n_skills} manual skill(s) -> {dest}")
            else:
                print(f"Removed {dest}" if uninstall_plugin(dest, force=args.force) else f"Not installed at {dest}")
            return 0

        if args.command == "uninstall":
            rep = uninstall_repo(args.repo, force=args.force)
            print(
                f"Removed {len(rep.removed_files)} file(s), {len(rep.removed_dirs)} dir(s), "
                f"skipped {len(rep.skipped_modified)} modified file(s)"
            )
            for mod in rep.skipped_modified:
                print(f"  [skipped modified] {mod} (re-run with --force to remove)")
            return 1 if rep.skipped_modified else 0

        if args.command == "import":
            rep = import_skills_from_source(
                args.source,
                library_root,
                skill_names=args.skills,
                category=args.category,
                ref=args.ref,
                allow_hooks=args.allow_hooks,
                update=args.update,
                source_label=args.source_label,
            )
            print(f"Import from {rep.source} @ {rep.pinned_ref[:12]} (license={rep.license_name}, stripped={rep.stripped_items})")
            for item in rep.items:
                print(f"  [{item.status}] {item.name} -> {item.target_path} (sha256:{item.sha256[:12]})")
                if item.diff:
                    print(item.diff)
            return 0

        if args.command == "eval":
            cat = discover_library(library_root, include_examples=False)
            spec = cat.agents.get(args.item) or cat.skills.get(args.item)
            if spec is None:
                raise SchemaError(f"Item '{args.item}' not found in library/agents or library/skills")
            cases = load_eval_fixtures(library_root / "evals" / "fixtures", category=args.category)
            verdict = run_three_arm_eval(
                cases,
                candidate_system_prompt=spec.body,
                executor=_claude_eval_executor(library_root, args.isolation),
                runs_per_case=args.runs,
                allow_low_n=args.allow_low_n,
            )
            out_path = args.report_out or (library_root / "evals" / "reports" / f"{args.item}-claude.json")
            write_eval_report(out_path, args.item, "claude", verdict)
            print(f"[{'PASS' if verdict.passed else 'FAIL'}] {verdict.reason}")
            print(f"Report written to {out_path}")
            return 0 if verdict.passed else 1

        if args.command == "promote":
            verdict_obj = None
            if not args.manual_accept:
                if args.eval_report is None or not args.eval_report.is_file():
                    raise SchemaError("Pass --eval-report <json> from a passing eval, or --manual-accept")
                raw = json.loads(args.eval_report.read_text(encoding="utf-8"))["verdict"]
                from evals.scorer import ArmSummary, GateVerdict

                verdict_obj = GateVerdict(
                    passed=bool(raw["passed"]),
                    reason=str(raw["reason"]),
                    bare_vanilla=ArmSummary(**raw["bare_vanilla"]),
                    vanilla_generic=ArmSummary(**raw["vanilla_generic"]),
                    candidate=ArmSummary(**raw["candidate"]),
                )
            p_path = promote_in_profile(
                library_root,
                args.profile,
                args.item,
                engine=args.engine,
                manual_accept=args.manual_accept,
                verdict=verdict_obj,
            )
            print(f"Promoted '{args.item}' in {p_path} for engine '{args.engine}'")
            return 0

        if args.command == "review":
            res = run_review(
                library_root,
                args.repo,
                args.profile,
                adhoc_agents=_with_default_engine(args.adhoc_agents),
                adhoc_skills=args.adhoc_skills,
                base_ref=args.base_ref,
                synthesizer_name=args.synthesizer,
                timeout_sec=args.timeout,
                max_cost_usd=args.max_cost_usd,
            )
            return _finish("Review", res.room_id, res.report_path, res.reviewer_responses, res.synthesis)

        if args.command == "room":
            res = run_room(
                library_root,
                args.repo,
                args.profile,
                args.agenda,
                adhoc_agents=_with_default_engine(args.adhoc_agents),
                adhoc_skills=args.adhoc_skills,
                max_rounds=args.max_rounds,
                timeout_sec=args.timeout,
                max_cost_usd=args.max_cost_usd,
                allow_single_vendor=args.allow_single_vendor,
            )
            return _finish("Room", res.room_id, res.decision_path, res.responses, res.synthesis)

        if args.command == "worktree":
            if args.wt_cmd == "add":
                seat = add_worktree_seat(args.repo, args.room, args.agent, args.own)
                print(f"Worktree for {seat.agent} ({seat.branch}) -> {seat.worktree_path}")
            elif args.wt_cmd == "verify":
                viols = verify_worktree_ownership(args.repo, args.room, args.agent)
                if viols:
                    print(f"Ownership violations: {viols}")
                    return 1
                print("Ownership verified clean.")
            elif args.wt_cmd == "merge":
                merged = merge_worktrees(args.repo, args.room)
                print(f"Merged cleanly: {', '.join(merged)}")
            elif args.wt_cmd == "cleanup":
                removed = cleanup_worktrees(args.repo, args.room, force=args.force)
                print(f"Cleaned up worktrees: {', '.join(removed) or '(none)'}")
            return 0

        if args.command == "memory":
            if args.mem_cmd == "write":
                entry = append_inbox(args.repo, args.agent, args.content, tags=args.tags)
                print(f"Recorded inbox entry {entry.entry_id} (pending promotion)")
            elif args.mem_cmd == "inbox":
                entries = list_inbox(args.repo, only_pending=not args.all)
                for e in entries:
                    safe_id = sanitize_terminal_text(e.entry_id)
                    safe_agent = sanitize_terminal_text(e.agent).replace("\n", " ")
                    safe_content = sanitize_terminal_text(e.content)
                    print(f"[{safe_id}] ({'promoted' if e.promoted else 'pending'}) {safe_agent}: {safe_content}")
            elif args.mem_cmd == "promote":
                prom = promote_entries(args.repo, args.ids, curator=args.curator)
                print(f"Promoted {len(prom)} entry/entries to memory/shared/project-context.md")
            elif args.mem_cmd == "read":
                print(read_shared_memory(args.repo) or "(empty shared memory)")
            return 0

        if args.command == "term":
            bus = TerminalBus(args.bus_id, bus_root=args.bus_root)
            if args.term_cmd == "init":
                st = bus.init_state(
                    max_messages=args.max_messages,
                    max_ping_pong=args.max_ping_pong,
                    max_cost_usd=args.max_cost_usd,
                )
                print(
                    f"Bus '{st.bus_id}' ready at {bus.bus_dir} "
                    f"(max_messages={st.max_messages}, max_ping_pong={st.max_ping_pong}, max_cost_usd={st.max_cost_usd})"
                )
                return 0

            if args.term_cmd == "join":
                worker = TerminalWorker(
                    bus,
                    name=args.name,
                    engine=args.engine,
                    library_root=library_root,
                    repo_root=args.repo,
                    agent_name=args.agent,
                    skill_names=args.skills,
                    inline_prompt=args.system_prompt,
                    exec_cmd=args.exec_cmd,
                    permission_tier=PermissionTier(args.tier),
                    channels=args.channels,
                    mentions_only=not args.listen_all,
                    poll_interval=args.poll_interval,
                    timeout_sec=args.timeout,
                    per_turn_budget_usd=args.turn_budget_usd,
                )
                return worker.run(once=args.once, start_from_head=not args.from_start)

            if args.term_cmd == "send":
                body = args.body
                if args.to:
                    target = args.to if args.to.startswith("@") else f"@{args.to}"
                    if target.lower() not in body.lower():
                        body = f"{target} {body}"
                msg = bus.post(
                    args.sender,
                    body,
                    sender_kind=args.sender_kind,
                    engine="human" if args.sender_kind == "human" else "cli",
                    channel=args.channel,
                    msg_type=args.msg_type,
                )
                print(f"Posted #{msg.seq} to '{args.bus_id}' (mentions={list(msg.mentions)})")
                return 0

            if args.term_cmd == "watch":
                from orchestrator.format_out import _use_color, format_event_line, print_agent_output

                cursor = args.since
                print(
                    format_event_line(
                        "◆",
                        f"Watching bus '{args.bus_id}'",
                        f"{bus.bus_dir}  ·  Ctrl+C to exit",
                        tone="cyan",
                        plain_fallback=f"Watching bus '{args.bus_id}' ({bus.bus_dir}) — Ctrl+C to exit",
                    ),
                    flush=True,
                )
                try:
                    while True:
                        msgs = bus.read_messages(since_seq=cursor)
                        for m in msgs:
                            cursor = m.seq
                            to_part = f" -> {' '.join('@' + sanitize_terminal_text(x) for x in m.mentions)}" if m.mentions else ""
                            done_part = " [DONE]" if m.is_done else ""
                            if _use_color(sys.stdout):
                                header = (
                                    f"#{m.seq}  {sanitize_terminal_text(m.sender)} "
                                    f"({sanitize_terminal_text(m.engine)}) "
                                    f"[{sanitize_terminal_text(m.msg_type)}]{done_part}{to_part}"
                                )
                                print_agent_output(m.body, header=header)
                            else:
                                print(
                                    f"#{m.seq} [{sanitize_terminal_text(m.channel)}] "
                                    f"{sanitize_terminal_text(m.sender)} ({sanitize_terminal_text(m.engine)}) "
                                    f"[{sanitize_terminal_text(m.msg_type)}]{done_part}{to_part}: "
                                    f"{sanitize_terminal_text(m.body)}",
                                    flush=True,
                                )
                        time.sleep(0.25)
                except KeyboardInterrupt:
                    return 0

            if args.term_cmd == "status":
                st = bus.get_state()
                reg = bus.get_registry(reap_stale=True)
                if args.json:
                    print(json.dumps({"state": asdict(st), "peers": {k: asdict(v) for k, v in reg.items()}}, indent=2))
                else:
                    alert = " [TOKEN ALERT]" if st.token_alert_emitted else ""
                    print(
                        f"Bus '{st.bus_id}': status={st.status} messages={st.message_count} "
                        f"(agent={st.agent_message_count}/{st.max_messages}) "
                        f"tokens={st.total_tokens:,}/{st.max_tokens:,}{alert} "
                        f"cost=${st.total_cost_usd:.4f}/${st.max_cost_usd:.2f}"
                    )
                    if st.pause_reason:
                        print(f"  reason: {sanitize_terminal_text(st.pause_reason)}")
                    for peer in reg.values():
                        print(
                            f"  - {sanitize_terminal_text(peer.name):16s} [{peer.status:7s}] "
                            f"pid={peer.pid} engine={sanitize_terminal_text(peer.engine)} "
                            f"cursor={peer.cursor} agent={sanitize_terminal_text(peer.agent or '-')}"
                        )
                return 0

            if args.term_cmd == "stop":
                st, killed = _stop_bus(bus, args.reason, args.kill_tmux)
                print(f"Stopped bus '{st.bus_id}' (tmux_killed={killed})")
                return 0

            if args.term_cmd == "resume":
                st = bus.resume()
                print(f"Resumed bus '{st.bus_id}' (status={st.status})")
                return 0

            if args.term_cmd == "launch":
                try:
                    raw_spec = yaml.safe_load(args.spec.read_text(encoding="utf-8"))
                except (OSError, yaml.YAMLError) as exc:
                    raise SchemaError(f"Failed to read launch spec '{args.spec}': {exc}") from exc
                workers = raw_spec.get("workers", []) if isinstance(raw_spec, dict) else raw_spec
                if not isinstance(workers, list):
                    raise SchemaError(f"Launch spec '{args.spec}' must contain a list of workers")
                if isinstance(raw_spec, dict) and raw_spec.get("guardrails"):
                    gr = raw_spec["guardrails"]
                    if not isinstance(gr, dict):
                        raise SchemaError(f"Launch spec '{args.spec}': 'guardrails' must be a mapping")
                    bus.init_state(
                        max_messages=int(gr.get("max_messages", 30)),
                        max_ping_pong=int(gr.get("max_ping_pong", 6)),
                        max_cost_usd=float(gr.get("max_cost_usd", 5.0)),
                        max_tokens=int(gr.get("max_tokens", 150_000)),
                        token_alert_threshold=int(gr.get("token_alert_threshold", 100_000)),
                    )
                _open_bus(bus)
                res = launch_swarm(
                    args.bus_id,
                    workers,
                    orch_bin="agentmaxxing",
                    bus_root=args.bus_root,
                    use_tmux=not args.no_tmux,
                    attach=args.attach,
                )
                print(f"Launched {len(workers)} terminal worker(s) in mode={res.mode} session={res.session_name}")
                if res.pids:
                    print(f"  pids={res.pids} logs={res.log_dir}")
                return 0

        if args.command == "run":
            cat = discover_library(library_root, include_examples=False)
            spec = cat.agents.get(args.agent)
            if spec is None and not args.prompt and args.engine not in ("echo", "cmd"):
                avail = ", ".join(sorted(cat.agents)) or "(none yet)"
                raise SchemaError(
                    f"Agent '{args.agent}' not found in {library_root}/library/agents/. "
                    f"Available: {avail}. Drop your spec at library/agents/<category>/{args.agent}.md "
                    f"(or pass --prompt '...' to run ad-hoc)."
                )
            engine = args.engine or _pick_default_engine()
            bus = TerminalBus(args.bus, bus_root=args.bus_root)
            _open_bus(bus)
            worker = TerminalWorker(
                bus,
                name=args.agent,
                engine=engine,
                library_root=library_root,
                repo_root=args.repo,
                agent_name=args.agent if spec is not None else None,
                skill_names=args.skills,
                inline_prompt=args.prompt,
                exec_cmd=args.exec_cmd,
                permission_tier=spec.permission_tier if spec is not None else PermissionTier.T2,
            )
            return worker.run(once=args.once, start_from_head=True)

        if args.command == "swarm":
            cat = discover_library(library_root, include_examples=False)
            default_eng = args.engine or _pick_default_engine()
            workers = []
            for raw in args.agents:
                if ":" in raw:
                    a_name, a_eng = raw.split(":", 1)
                else:
                    a_name, a_eng = raw, default_eng
                a_name = a_name.strip()
                a_eng = a_eng.strip()
                spec = cat.agents.get(a_name)
                if spec is None and a_eng != "echo":
                    avail = ", ".join(sorted(cat.agents)) or "(none yet)"
                    raise SchemaError(
                        f"Agent '{a_name}' not found in {library_root}/library/agents/. "
                        f"Available: {avail}. Drop your spec at library/agents/<category>/{a_name}.md."
                    )
                workers.append(
                    {
                        "name": a_name,
                        "engine": a_eng,
                        "agent": a_name if spec is not None else None,
                        "tier": spec.permission_tier.value if spec is not None else "T2",
                        "repo": str(args.repo.resolve()),
                        "library": str(library_root.resolve()),
                    }
                )
            bus = TerminalBus(args.bus, bus_root=args.bus_root)
            _open_bus(bus)
            res = launch_swarm(
                args.bus,
                workers,
                orch_bin="agentmaxxing",
                bus_root=args.bus_root,
                use_tmux=not args.no_tmux,
                attach=not args.no_attach,
            )
            print(f"Swarm '{args.bus}' launched ({res.mode}, session={res.session_name}) with {len(workers)} agent(s)")
            if res.mode == "background" or args.no_attach:
                missing = _wait_for_workers(bus, [w["name"] for w in workers])
                if missing:
                    print(f"  [warn] worker(s) not yet registered: {', '.join(missing)}")
            return 0

        if args.command == "say":
            bus = TerminalBus(args.bus, bus_root=args.bus_root)
            _open_bus(bus)
            target = args.target if args.target.startswith("@") else f"@{args.target}"
            msg = bus.post("user", f"{target} {args.body}", sender_kind="human", engine="human", msg_type="task")
            print(f"Sent #{msg.seq} -> {target}")
            online = [p for p in bus.get_registry().values() if p.status in ("idle", "busy")]
            if not any(message_matches_peer(msg, p.name, p.channels) for p in online):
                print(f"  [warn] no running agent matches {target}. Start it with `agentmaxxing <agent>`, then send again.")
            return 0

        if args.command in ("ship", "apply", "checkpoint", "undo"):
            return _safety_command(args, library_root=args.library.resolve())

        if args.command == "stop":
            bus = TerminalBus(args.bus, bus_root=args.bus_root)
            st, killed = _stop_bus(bus, "manual stop", args.kill_tmux)
            print(f"Stopped bus '{st.bus_id}' (tmux_killed={killed})")
            return 0

    except (SchemaError, CompilerError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
