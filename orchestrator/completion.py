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


def _inside_prompt_value(words: list[str], prev: str) -> bool:
    """True when the cursor is writing the `--prompt` argument text (no suggestions should appear)."""
    if prev == "--prompt":
        return True
    # Check if an earlier --prompt opened an unclosed quote.
    in_quote: str | None = None
    saw_prompt = False
    for tok in words:
        if tok == "--prompt":
            saw_prompt = True
            continue
        if saw_prompt:
            if in_quote is None and tok and tok[0] in ('"', "'"):
                if len(tok) == 1 or not tok.endswith(tok[0]):
                    return True
                saw_prompt = False
            elif tok.startswith("--"):
                saw_prompt = False
            else:
                return True
    return False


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
    elif prev in data["agents"] or prev in data["aliases"] or prev in data["skills"]:
        pool = data["flags"]
    elif len(words) >= 2 and words[0] == "agentmaxxing" and not prev.startswith("-"):
        pool = data["flags"]
    else:
        pool = sorted(set(data["agents"] + data["aliases"] + data["skills"] + data["commands"]))
    return sorted(item for item in pool if item.startswith(cur))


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

# Inline fzf dropdown on Tab when typing `agentmaxxing ...` (inserts directly onto your command line!)
if [[ $- == *i* ]] && command -v fzf >/dev/null 2>&1; then
    _agentmaxxing_fzf_tab() {
        local before="${READLINE_LINE:0:READLINE_POINT}"
        if [[ "${before}" != "agentmaxxing "* ]]; then
            # Not an agentmaxxing command — fall back to normal completion behavior.
            local cur="${before##* }"
            local prefix="${before%"${cur}"}"
            local files
            files="$(compgen -f -- "${cur}" | head -n 50)"
            [[ -z "${files}" ]] && return 0
            local pick
            pick="$(printf '%s\n' "${files}" | fzf --height=35% --reverse --select-1 --exit-0 --query="${cur}")" || return 0
            READLINE_LINE="${prefix}${pick}${READLINE_LINE:READLINE_POINT}"
            READLINE_POINT=$(( ${#prefix} + ${#pick} ))
            return 0
        fi
        local after="${READLINE_LINE:READLINE_POINT}"
        local cur="" prev=""
        if [[ "${before}" == *" " ]]; then
            cur=""
            local trimmed="${before% }"
            prev="${trimmed##* }"
        else
            cur="${before##* }"
            local rest="${before%"${cur}"}"
            rest="${rest% }"
            prev="${rest##* }"
        fi
        local suggestions
        suggestions="$(agentmaxxing _complete "$prev" "$cur" "$before" 2>/dev/null)" || return 0
        # Empty means inside --prompt (or no matches): do not interrupt typing.
        [[ -z "${suggestions}" ]] && return 0
        local pick
        pick="$(printf '%s\n' "${suggestions}" | fzf --height=40% --reverse --select-1 --exit-0 --query="${cur}" --prompt="agentmaxxing> ")" || return 0
        local head="${before%"${cur}"}"
        READLINE_LINE="${head}${pick} ${after}"
        READLINE_POINT=$(( ${#head} + ${#pick} + 1 ))
    }
    bind -x '"\t": _agentmaxxing_fzf_tab'
fi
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
    # Print the command so the user can keep typing directly, or pass --prompt right away.
    print(f"agentmaxxing {chosen} ")
    return None
