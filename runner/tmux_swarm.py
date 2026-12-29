"""Multi-terminal swarm launcher supporting tiled tmux panes or background processes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shlex
import shutil
import subprocess
from typing import Any, Sequence

from orchestrator.schema import SchemaError
from runner.bus import TerminalBus


@dataclass(frozen=True)
class LaunchResult:
    """Result of launching a multi-terminal swarm."""

    mode: str  # "tmux" | "background"
    session_name: str
    pids: list[int]
    log_dir: Path | None = None


def _resolve_orch_bin(orch_bin: str) -> str:
    found = shutil.which(orch_bin)
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / orch_bin
    if candidate.exists():
        return str(candidate)
    return orch_bin


def _build_worker_cmd(orch_bin: str, bus_id: str, spec: dict[str, Any], bus_root: Path | None) -> list[str]:
    cmd = [_resolve_orch_bin(orch_bin)]
    if spec.get("library"):
        cmd.extend(["--library", str(spec["library"])])
    cmd.extend(["term", "join", bus_id, "--name", spec["name"], "--engine", spec.get("engine", "claude")])
    if bus_root is not None:
        cmd.extend(["--bus-root", str(bus_root)])
    if spec.get("agent"):
        cmd.extend(["--agent", spec["agent"]])
    for sk in spec.get("skills") or []:
        cmd.extend(["--skill", sk])
    if spec.get("tier"):
        cmd.extend(["--tier", spec["tier"]])
    if spec.get("repo"):
        cmd.extend(["--repo", str(spec["repo"])])
    if spec.get("channel"):
        cmd.extend(["--channel", spec["channel"]])
    if spec.get("system_prompt"):
        cmd.extend(["--system-prompt", spec["system_prompt"]])
    if spec.get("exec"):
        cmd.extend(["--exec", spec["exec"]])
    if spec.get("listen_all"):
        cmd.append("--listen-all")
    return cmd


def launch_swarm(
    bus_id: str,
    worker_specs: Sequence[dict[str, Any]],
    *,
    orch_bin: str = "agentmaxxing",
    bus_root: Path | None = None,
    use_tmux: bool = True,
    attach: bool = False,
) -> LaunchResult:
    """Launch named worker terminals attached to `bus_id` via tiled tmux panes or background processes."""
    if not worker_specs:
        raise SchemaError("At least one worker spec is required to launch a swarm")

    session_name = f"orch-{bus_id}"
    tmux_bin = shutil.which("tmux")

    if use_tmux and tmux_bin:
        has_proc = subprocess.run(
            [tmux_bin, "has-session", "-t", f"={session_name}"],
            capture_output=True,
            check=False,
        )
        if has_proc.returncode == 0:
            reg = TerminalBus(bus_id, bus_root=bus_root).get_registry(reap_stale=True)
            live = sorted(name for name, p in reg.items() if p.status in ("idle", "busy"))
            if live:
                raise SchemaError(
                    f"tmux session '{session_name}' already exists with live worker(s): {', '.join(live)}. "
                    f"Stop them first with `agentmaxxing stop --bus {bus_id} --kill-tmux`."
                )
            subprocess.run([tmux_bin, "kill-session", "-t", f"={session_name}"], capture_output=True, check=False)

        watch_cmd = [_resolve_orch_bin(orch_bin)]
        if worker_specs[0].get("library"):
            watch_cmd.extend(["--library", str(worker_specs[0]["library"])])
        watch_cmd.extend(["term", "watch", bus_id])
        if bus_root is not None:
            watch_cmd.extend(["--bus-root", str(bus_root)])
        created = False
        try:
            proc = subprocess.run(
                [tmux_bin, "new-session", "-d", "-x", "240", "-y", "80", "-s", session_name, shlex.join(watch_cmd)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise SchemaError(
                    f"Failed to create tmux session '{session_name}': "
                    f"{proc.stderr.strip() or proc.stdout.strip() or f'exit {proc.returncode}'}"
                )
            created = True
            for spec in worker_specs:
                cmd = _build_worker_cmd(orch_bin, bus_id, spec, bus_root)
                split = subprocess.run(
                    [tmux_bin, "split-window", "-t", session_name, shlex.join(cmd)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if split.returncode != 0:
                    raise SchemaError(
                        f"Failed to open tmux pane for '{spec.get('name', '?')}' in '{session_name}': "
                        f"{split.stderr.strip() or split.stdout.strip() or f'exit {split.returncode}'}"
                    )
                layout = subprocess.run(
                    [tmux_bin, "select-layout", "-t", session_name, "tiled"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if layout.returncode != 0:
                    raise SchemaError(
                        f"Failed to tile tmux session '{session_name}': "
                        f"{layout.stderr.strip() or layout.stdout.strip() or f'exit {layout.returncode}'}"
                    )
        except Exception as exc:
            if created:
                subprocess.run([tmux_bin, "kill-session", "-t", f"={session_name}"], capture_output=True, check=False)
            if isinstance(exc, SchemaError):
                raise
            raise SchemaError(f"Failed to launch tmux swarm '{session_name}': {exc}") from exc
        if attach:
            subprocess.run([tmux_bin, "attach-session", "-t", session_name], check=False)
        return LaunchResult(mode="tmux", session_name=session_name, pids=[])

    # Background fallback when tmux is absent or disabled
    log_dir = (bus_root or (Path.home() / ".orchestrator" / "bus")) / bus_id / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    pids: list[int] = []
    for spec in worker_specs:
        cmd = _build_worker_cmd(orch_bin, bus_id, spec, bus_root)
        log_path = log_dir / f"{spec['name']}.log"
        with log_path.open("a", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True)
        pids.append(proc.pid)
    return LaunchResult(mode="background", session_name=session_name, pids=pids, log_dir=log_dir)


def stop_tmux_session(bus_id: str) -> bool:
    """Kill the tmux session associated with `bus_id`, if running."""
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return False
    session_name = f"orch-{bus_id}"
    proc = subprocess.run([tmux_bin, "kill-session", "-t", session_name], capture_output=True, check=False)
    return proc.returncode == 0
