# Multi-Project Usage and Egress Guardrails

## 1. Per-Project Isolation by Default

Running `agentmaxxing init` and `agentmaxxing build` inside any repository:
- Writes compiled targets into `<repo>/.claude/` and `<repo>/.agents/` (and `<repo>/.codex/` when selected) using `orch-` prefixed filenames.
- Excludes generated and orchestration files via `<repo>/.git/info/exclude` so `git status` stays clean without modifying the target repository's tracked `.gitignore`.
- Never writes to `~/.claude/`, `~/.gemini/config/`, or `~/.codex/` unless `--global` is explicitly passed.
- Never overwrites unmanaged user files (such as `~/.claude/skills/synced/`).

## 2. `.orchignore` and `egress_policy` Scope

> **Critical boundary:** `.orchignore` and `egress_policy` bind **only runner-driven invocations** (`agentmaxxing review`, `agentmaxxing room`, `agentmaxxing eval`). Interactive IDE or CLI sessions launched directly by you are **not** filtered by `.orchignore`.

- `runner/egress.py` removes diff hunks matching `<repo>/.orchignore` before sending diffs to runner seats.
- `egress_policy` (`local_only`, `single_vendor`, `multi_vendor`) causes the runner to refuse violating seat configurations before invoking any CLI.
