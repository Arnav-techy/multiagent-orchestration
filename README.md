# Multi-Agent Orchestration Framework

Library-and-profile orchestration system (`agentmaxxing`) for managing your agents and opt-in skills, benchmarking them against deterministic baselines, and running parallel reviews, deliberation rooms, external git worktrees, and inbox-promoted memory across **any repository**.

> **Important Status & Honesty Note:**
> - **Claude Code (`2.1.358`)** works again (checked 2026-12-28): read-only tiers, `--resume` and `--max-budget-usd` were tested live; `--bare` breaks OAuth login (use `--setting-sources '' --strict-mcp-config` instead). **CRITICAL:** `ClaudeCLIAdapter` does **NOT** currently wrap `review` or `room` seats in `bubblewrap` or `netgate` — Claude seats run directly with host network and user filesystem access, so **use Claude seats on trusted repos only** until Claude is sandboxed. A Claude reviewer can stop early on the default `$2` review budget, so raise it with `--max-cost-usd`.
> - **Antigravity (`agy` 1.6.4)** is the default engine and runs inside `bubblewrap` with a dedicated isolated keyring (`agentmaxxing auth antigravity`) and a fail-closed `netgate` allowlist (`daily-cloudcode-pa.googleapis.com`, `aicode.googleapis.com`, `oauth2.googleapis.com`, and `www.googleapis.com` — required for `agy`'s `/oauth2/v2/userinfo` eligibility check; telemetry, updater, avatars, and shared storage are blocked).
> - **Repo trust levels:** All repos default to `untrusted` (`~/.orchestrator/trust.json`, keyed by canonical resolved path only + git root-commit guard). Direct-edit `/orch-squad` requires explicit `agentmaxxing trust <path>`. Only trust your own repos and never check out someone else's PR branch inside a trusted path.
> - **Codex (`codex`)** is not installed on this machine; its adapter activates once `@openai/codex` is installed.
> - **Ponytail (`DietrichGebert/ponytail`)** is imported stripped (commit `c018488`, MIT, hooks/always-on rules removed, `disable_model_invocation: true`) into `library/skills/discipline/` — inactive in `library/` until evaluated and enabled in a profile.

## Ship a change safely

```bash
cd ~/Projects/your-app
agentmaxxing ship "users can reset their password by email"
```

A team works on a private copy: an architect splits the task, developers build at the same time, testers add tests, and a code reviewer and a security auditor check the result. Problems go back to be fixed, up to two rounds. Your repo is touched once, at the end, and only if every gate passes. The change is left uncommitted for you to read.

| What could go wrong | What stops it |
|---|---|
| An agent deletes or overwrites your files | It works on a copy inside a sandbox. It cannot write to your repo, home folder or other projects, even with every permission. |
| The new code breaks a working feature | Your tests must pass, and your *original* version of any edited test is run against the new code. |
| Agents cheat by editing tests | Changed or deleted tests are held back for you to decide. |
| Risky changes slip in | Deleted files, new packages, CI, install scripts, git hooks, test settings, agent instructions, links, binary files, secrets and very large changes are held back. No reviewer agent can overrule this. |
| Secrets leak | `.env`, keys and your home folder are not visible to agents. Checks run without network. |
| Your local database gets wiped | Agents reach only their own engine's servers, nothing on this machine or your local network. |
| The run is interrupted or hits a usage limit | Finished work is kept: `agentmaxxing ship --resume <run>`. |
| You edited a file meanwhile | Your version wins; nothing is applied. |
| You do not like the result | `agentmaxxing undo` puts every file back. Undo can be undone. |

When something is held back, your repo is untouched. You see the reasons, a patch to read, and `agentmaxxing apply <run>` to accept it anyway.

Useful flags: `--agent backend-developer` (choose developers), `--check "npm test"` (choose the checks), `--rounds 3`, `--no-apply`, and `--network-checks` for tests that need the internet or a local database. Those tests then run with your normal network, so point them at a test database.

```bash
agentmaxxing checkpoint          # save all files now
agentmaxxing undo --list         # show saved points
agentmaxxing undo                # go back to the newest one
```

**Limits.** The gates are as good as your tests: a feature without a test can still break unnoticed. The project must be a git repo without submodules. Linux only, with `bubblewrap`, `dbus` and `gnome-keyring`. Agents never see your desktop keyring: Antigravity uses its own sign-in, made once with `agentmaxxing auth antigravity`. They can only reach the few Google hosts that Antigravity needs, so agents cannot install packages or open websites; a hostile repo could still make them send code, or that sign-in, to those hosts. Use a separate Google account without personal data. Undo covers tracked files, new files, and single ignored files up to 50 MB such as `.env`, but not ignored folders such as `node_modules` or `data/`.

`/orch-squad` inside Antigravity and `--swarm` in a terminal edit your repo directly. They save a checkpoint first, but only `ship` checks before it touches anything. Terminal agents are sandboxed to the project folder; agents inside Antigravity are not. For work that matters, use `ship` or `/orch-ship`.

## Quick Start in Antigravity

```bash
./scripts/install-cli.sh --global-antigravity-dispatchers   # once; restart Antigravity after
```

Then open any project and type, for example:

```
/orch-ship add password reset          # safest: checked before it reaches your repo
/orch-squad add password reset with backend, frontend and tests
/orch-squad backend, frontend-tester: add password reset     # you pick the agents
/orch-squad backend = build the API; tester = check login    # a prompt for each
/orch-squad split the orders API across backend helpers
/orch-squad compare 3 ways to build the rate limiter and keep the best one
/orch-review
/security-audit review my uncommitted changes
```

New code built by these agents must come with unit tests and integration tests.

This installs [11 agents](library/agents/README.md) as native subagents named `orch-<name>`. After changing anything in `library/`, run `agentmaxxing antigravity install` again.

Antigravity sees every installed subagent's description, so it may also pick one on its own for an ordinary prompt. The `/orch-*` commands and skills never start by themselves. Remove the agents with `agentmaxxing antigravity uninstall`.

## Zero-Init Global Usage (Any Project, On-Demand Only)

All 5 `/orch-*` dispatchers and `/security-audit` carry `disable-model-invocation: true`, so nothing runs on ordinary prompts. Once registered via `./scripts/install-cli.sh --global-antigravity-dispatchers`, you can open **any** project without running `agentmaxxing init` and invoke them on demand:

- `/orch-skills` — list available skills & agents in `library/` (or `/orch-skills ponytail-review` to apply one skill for this request only)
- `/orch-review` — parallel read-only reviewers + synthesizer on the current diff
- `/orch-room <agenda>` — blind commit-reveal deliberation (several vendors, or `--allow-single-vendor`)
- `/orch-ship <task>` — the safe pipeline above
- `/orch-squad <task>` — parallel swarm of named specialist agents working disjoint slices or worktrees
- `/security-audit <request>` — Cloudflare's security audit skill (needs Node 18+). Reviewing one change is quick; a full audit starts dozens of agents, so it shows a plan and asks first

CLI ad-hoc (no `agentmaxxing init`, no profile required):

```bash
agentmaxxing review --agent code-reviewer
agentmaxxing room "<agenda>" --agent <a:claude> --agent <b:codex> --skill ponytail
```

Remove the global Antigravity registration anytime:

```bash
./scripts/install-cli.sh --uninstall-antigravity-dispatchers
```

## One-Command Terminal Usage (`agentmaxxing`)

Run any agent or skill directly from any terminal — Antigravity `/orch-*` slash commands stay unchanged:

```bash
agentmaxxing <agent>                        # listen on the default bus in this terminal
agentmaxxing <agent> --prompt "<task>"      # run once directly and print the result
agentmaxxing <agent> --swarm                # launch tmux swarm (agent + companion)
agentmaxxing <agent> --swarm <a2> --prompt "<task>"   # swarm with explicit companions + initial task

agentmaxxing <skill>                        # show skill description and usage
agentmaxxing <skill> --prompt "<task>"      # run once with that skill loaded
agentmaxxing <skill> --swarm --prompt "<task>"        # run a swarm with that skill loaded

agentmaxxing say @<agent> "<task>"          # send a task to running bus workers
agentmaxxing stop --kill-tmux               # stop all running agents and close tmux panes
```

Short aliases work too (`backend`, `frontend`, `senior`, `architect`, `designer`, `devops`, `reviewer`, `security`, `tester`). All previous subcommands (`review`, `room`, `list`, `doctor`, `worktree`, `memory`, `antigravity`, `term`, etc.) work under `agentmaxxing`. See [Multi-Terminal Autonomous Subagent Swarm](docs/terminal-swarm.md) for custom buses, `--engine`, `--skill`, and guardrails.

## Optional Per-Repo Profile Setup

```bash
./scripts/install-cli.sh
```

## Using It in Another Repository

```bash
cd ~/Projects/your-other-app

# 1. Initialize .orchestrator/ + .orchignore + .git/info/exclude (git status stays clean)
agentmaxxing init

# 2. Compose & compile your active profile for Claude Code + Antigravity (+ Codex)
agentmaxxing enable my-reviewer --profile sprint --status candidate
agentmaxxing build --profile sprint --engine claude,antigravity --with-dispatchers

# 3. Verify static opt-in flags, drift markers, agent opt-in rules, and CLI contract
agentmaxxing doctor

# 4. Run parallel RO diff review + synthesizer (default workflow)
agentmaxxing review --profile sprint

# 5. Run external worktree squads & inbox-promoted memory
agentmaxxing worktree add --room task-1 --agent backend --own "src/api/*"
agentmaxxing memory write --agent backend --content "Auth middleware requires raw body"
agentmaxxing memory inbox
agentmaxxing memory promote <entry-id>

# 6. Clean, drift-checked removal anytime (byte-identical if files unmodified)
agentmaxxing uninstall
```

## Documentation

- [Multi-Terminal Autonomous Subagent Swarm (`agentmaxxing term`)](docs/terminal-swarm.md)
- [Agents, Profiles, and Permission Tiers](docs/agents-and-profiles.md)
- [Opt-In Skills and Layered Harness](docs/skills-and-harness.md)
- [Multi-Project Usage and Egress Guardrails](docs/multi-project-usage.md)
- [3-Arm Evals and Safe Upstream Imports](docs/eval-and-import.md)
- [Rooms, External Worktrees, and Inbox Memory](docs/room-and-worktrees.md)
