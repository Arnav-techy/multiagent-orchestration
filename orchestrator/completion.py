"""Shell tab-completion (`bash`/`zsh`/`fish`) and interactive `fzf` dropdown picker for `agentmaxxing`."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from orchestrator.discovery import discover_library


SHORTHAND_FLAGS = (
    "--swarm",
    "--prompt",
    "--engine",
    "--skill",
    "--tier",
    "--bus",
    "--exec",
    "--repo",
    "--once",
    "--no-tmux",
    "--no-attach",
    "--help",
)

ENGINES = ("antigravity", "claude", "codex", "cmd", "echo")


def list_completion_candidates(
    library_root: Path,
    *,
    commands: tuple[str, ...],
    aliases: dict[str, str],
) -> dict[str, list[str]]:
    """Collect live completion names directly from `library/` without modifying anything."""
    cat = discover_library(library_root, include_examples=False)
    return {
        "commands": sorted(commands),
        "agents": sorted(cat.agents),
        "aliases": sorted(aliases),
        "skills": sorted(cat.skills),
        "flags": list(SHORTHAND_FLAGS),
        "engines": list(ENGINES),
    }


def complete_tokens(
    library_root: Path,
    prev: str,
    cur: str,
    *,
    commands: tuple[str, ...],
    aliases: dict[str, str],
) -> list[str]:
    """Return matching completion suggestions for the current cursor token."""
    data = list_completion_candidates(library_root, commands=commands, aliases=aliases)
    if prev == "--engine":
        pool = data["engines"]
    elif prev == "--skill":
        pool = data["skills"]
    elif prev == "--tier":
        pool = ["T1", "T2", "T3", "T4"]
    elif prev == "--swarm":
        pool = sorted(set(data["agents"] + data["aliases"]))
    elif prev == "completion":
        pool = ["bash", "zsh", "fish"]
    elif prev == "auth":
        pool = ["antigravity"]
    elif prev == "antigravity":
        pool = ["install", "uninstall"]
    elif cur.startswith("-"):
        pool = data["flags"]
    else:
        pool = sorted(set(data["agents"] + data["aliases"] + data["skills"] + data["commands"]))
    return sorted(item for item in pool if item.startswith(cur))


def render_completion_script(shell: str) -> str:
    """Emit a shell completion script that queries `agentmaxxing _complete` live."""
    if shell == "bash":
        return """# bash completion for agentmaxxing (add to ~/.bashrc: eval "$(agentmaxxing completion bash)")
_agentmaxxing_complete() {
    local cur prev
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]:-}"
    local suggestions
    suggestions="$(agentmaxxing _complete "$prev" "$cur" 2>/dev/null)" || return 0
    COMPREPLY=( $(compgen -W "${suggestions}" -- "${cur}") )
}
complete -F _agentmaxxing_complete agentmaxxing
"""
    if shell == "zsh":
        return """# zsh completion for agentmaxxing (add to ~/.zshrc: eval "$(agentmaxxing completion zsh)")
_agentmaxxing() {
    local cur prev suggestions
    cur="${words[CURRENT]}"
    prev="${words[CURRENT-1]:-}"
    suggestions=("${(@f)$(agentmaxxing _complete "$prev" "$cur" 2>/dev/null)}")
    compadd -a suggestions
}
compdef _agentmaxxing agentmaxxing
"""
    if shell == "fish":
        return """# fish completion for agentmaxxing (add to ~/.config/fish/completions/agentmaxxing.fish)
complete -c agentmaxxing -f -a '(agentmaxxing _complete (commandline -ct) (commandline -ct) 2>/dev/null)'
"""
    raise ValueError(f"Unsupported shell '{shell}' (expected bash, zsh, or fish)")


def build_picker_rows(
    library_root: Path,
    *,
    commands: tuple[str, ...],
) -> list[str]:
    """Build picker rows: names only for agents and skills; keep label for commands."""
    cat = discover_library(library_root, include_examples=False)
    rows: list[str] = []
    for name in sorted(cat.agents):
        rows.append(f"agent\t{name}")
    for name in sorted(cat.skills):
        rows.append(f"skill\t{name}")
    for cmd in sorted(commands):
        if cmd.startswith("_"):
            continue
        rows.append(f"cmd\t{cmd}\tsubcommand")
    return rows


def interactive_pick(
    library_root: Path,
    *,
    commands: tuple[str, ...],
    aliases: dict[str, str],
) -> list[str] | None:
    """Open an interactive `fzf` dropdown of agents, skills, and commands when run bare in a TTY."""
    fzf_bin = shutil.which("fzf")
    rows = build_picker_rows(library_root, commands=commands)

    if not fzf_bin:
        print("Available targets (install fzf for an interactive dropdown):")
        for r in rows:
            parts = r.split("\t")
            kind, name = parts[0], parts[1]
            extra = f" {parts[2]}" if len(parts) > 2 else ""
            print(f"  [{kind:5s}] {name:26s}{extra}")
        print("\nTip: enable Tab dropdowns with: eval \"$(agentmaxxing completion bash)\"")
        return None

    proc = subprocess.run(
        [fzf_bin, "--height=50%", "--reverse", "--prompt=agentmaxxing> ", "--delimiter=\t", "--with-nth=1,2,3"],
        input="\n".join(rows) + "\n",
        text=True,
        stdout=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    parts = proc.stdout.strip().split("\t")
    kind, chosen = parts[0], parts[1]
    if kind == "cmd":
        return [chosen]
    mode = input(f"Selected {kind} '{chosen}'. Press Enter to run, type 's' for --swarm, or type a prompt: ").strip()
    if mode.lower() == "s":
        return [chosen, "--swarm"]
    if mode:
        return [chosen, "--prompt", mode]
    return [chosen]
