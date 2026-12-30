"""Shell tab-completion (`bash`/`zsh`/`fish`) and interactive `fzf` dropdown picker for `agentmaxxing`."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from orchestrator.discovery import discover_library


TOP_LEVEL_COMMANDS = (
    "agent",
    "skill",
    "ship",
    "swarm",
    "exec",
    "review",
    "room",
    "say",
    "stop",
    "list",
    "trust",
    "auth",
    "doctor",
    "checkpoint",
    "undo",
    "term",
    "antigravity",
    "completion",
    "init",
    "build",
    "uninstall",
)

SHIP_FLAGS = (
    "--agent",
    "--check",
    "--rounds",
    "--no-apply",
    "--network-checks",
    "--resume",
    "--help",
)

REVIEW_FLAGS = (
    "--agent",
    "--skill",
    "--profile",
    "--max-cost-usd",
    "--repo",
    "--help",
)

ROOM_FLAGS = (
    "--agent",
    "--skill",
    "--profile",
    "--max-rounds",
    "--allow-single-vendor",
    "--repo",
    "--help",
)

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


def _inside_prompt_value(words: list[str], prev: str) -> bool:
    """True when the cursor is writing the `--prompt` argument text (no suggestions should appear)."""
    if prev == "--prompt":
        return True
    in_quote: str | None = None
    saw_prompt = False
    for tok in words:
        if in_quote is not None:
            if tok.endswith(in_quote) and not tok.endswith("\\" + in_quote):
                in_quote = None
                saw_prompt = False
            continue
        if tok == "--prompt":
            saw_prompt = True
            continue
        if saw_prompt:
            if tok and tok[0] in ('"', "'"):
                if len(tok) == 1 or not (tok.endswith(tok[0]) and not tok.endswith("\\" + tok[0])):
                    in_quote = tok[0]
                    continue
                saw_prompt = False
            elif tok.startswith("--"):
                saw_prompt = False
            else:
                return True
    return in_quote is not None


def complete_tokens(
    library_root: Path,
    prev: str,
    cur: str,
    *,
    commands: tuple[str, ...],
    aliases: dict[str, str],
    line: str = "",
) -> list[str]:
    """Return matching completion suggestions for the current cursor token."""
    words = line.split() if line else []
    if _inside_prompt_value(words, prev):
        return []

    data = list_completion_candidates(library_root, commands=commands, aliases=aliases)
    all_agents = set(data["agents"]) | set(data["aliases"])
    all_skills = set(data["skills"])

    # Determine top-level subcommand after `agentmaxxing`.
    subcmd = ""
    if words and words[0] == "agentmaxxing" and len(words) >= 2:
        subcmd = words[1]
    elif prev in TOP_LEVEL_COMMANDS or prev in data["commands"]:
        subcmd = prev

    if prev == "--engine":
        pool = data["engines"]
    elif prev == "--skill":
        pool = data["skills"]
    elif prev in ("--agent", "--swarm"):
        pool = data["agents"]
    elif prev == "--tier":
        pool = ["T1", "T2", "T3", "T4"]
    elif prev == "completion":
        pool = ["bash", "zsh", "fish"]
    elif prev == "auth":
        pool = ["antigravity"]
    elif prev == "antigravity":
        pool = ["install", "uninstall"]
    elif prev == "agent":
        pool = data["agents"]
    elif prev == "skill":
        pool = data["skills"]
    elif prev == "exec":
        pool = sorted(all_agents | all_skills)
    elif subcmd == "ship":
        pool = list(SHIP_FLAGS)
    elif subcmd == "review":
        pool = list(REVIEW_FLAGS)
    elif subcmd == "room":
        pool = list(ROOM_FLAGS)
    elif subcmd == "swarm" and not cur.startswith("-"):
        pool = data["agents"]
    elif cur.startswith("-"):
        pool = data["flags"]
    elif prev in all_agents or prev in all_skills:
        pool = data["flags"]
    elif subcmd in ("agent", "skill", "exec") and len(words) >= 3:
        pool = data["flags"]
    else:
        pool = list(TOP_LEVEL_COMMANDS)
    return sorted(set(item for item in pool if item.startswith(cur)))


def render_completion_script(shell: str) -> str:
    """Emit a shell completion script with inline fzf dropdown (bash) and zero suggestions in --prompt."""
    if shell == "bash":
        return r"""# IDE-style completion for agentmaxxing (add to ~/.bashrc: eval "$(agentmaxxing completion bash)")
_agentmaxxing_complete() {
    local cur prev line
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]:-}"
    line="${COMP_LINE:0:COMP_POINT}"
    local suggestions
    suggestions="$(agentmaxxing _complete "$prev" "$cur" "$line" 2>/dev/null)" || return 0
    if [[ -z "${suggestions}" ]]; then
        COMPREPLY=()
        return 0
    fi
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
    suggestions=("${(@f)$(agentmaxxing _complete "$prev" "$cur" "${LBUFFER}" 2>/dev/null)}")
    compadd -a suggestions
}
compdef _agentmaxxing agentmaxxing
"""
    if shell == "fish":
        return """# fish completion for agentmaxxing (add to ~/.config/fish/completions/agentmaxxing.fish)
complete -c agentmaxxing -f -a '(agentmaxxing _complete (commandline -op)[-1] (commandline -ct) (commandline -cp) 2>/dev/null)'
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

    try:
        proc = subprocess.run(
            [fzf_bin, "--height=50%", "--reverse", "--prompt=agentmaxxing> ", "--delimiter=\t", "--with-nth=1,2,3"],
            input="\n".join(rows) + "\n",
            text=True,
            stdout=subprocess.PIPE,
            check=False,
        )
    except KeyboardInterrupt:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    parts = proc.stdout.strip().split("\t")
    kind, chosen = parts[0], parts[1]
    if kind == "cmd":
        return [chosen]
    print(f"agentmaxxing {kind} {chosen} ")
    return None
