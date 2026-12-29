# Multi-Terminal Autonomous Subagent Swarm

## One-Command Usage (`agentmaxxing`)

Run any agent or skill directly from any terminal (default bus: `default`):

```bash
# Run one subagent listening in this terminal (short aliases like `backend`, `reviewer` work too)
agentmaxxing backend-developer

# Run once directly with a prompt
agentmaxxing backend-developer --prompt "check error handling in src/api.py"

# Launch a tmux swarm (agent + default companion, or list explicit companions)
agentmaxxing backend-developer --swarm
agentmaxxing backend-developer --swarm frontend-developer code-reviewer --prompt "add auth"

# Run a skill directly (or print its info with no flags)
agentmaxxing ponytail-review
agentmaxxing ponytail-review --prompt "review my uncommitted changes"
agentmaxxing ponytail-review --swarm --prompt "review auth.py"

# Send a follow-up task from any terminal, or stop everything cleanly
agentmaxxing say @backend-developer "hand off to @code-reviewer"
agentmaxxing stop --kill-tmux
```

All `term`, `review`, `room`, `worktree`, `memory`, and `antigravity` subcommands also work under `agentmaxxing` (e.g. `agentmaxxing term join ...`). Antigravity slash commands (`/orch-squad`, `/orch-review`, `/orch-room`, `/orch-skills`) stay unchanged.

## Full Control (`agentmaxxing term`)

In **any** project directory:

```bash
# Terminal 1 — Live board view
agentmaxxing term watch my-swarm

# Terminal 2 — Autonomous worker (uses your library/agents/<cat>/<name>.md later)
agentmaxxing term join my-swarm --name builder --engine claude --tier T4

# Terminal 3 — Independent reviewer terminal
agentmaxxing term join my-swarm --name reviewer --engine claude --tier T2 --skill ponytail-review

# Terminal 4 (or anywhere) — Kick off work (terminals then talk to each other automatically!)
agentmaxxing term send my-swarm --to @builder --body "Implement feature X and hand off to @reviewer when ready"
```

## 2. Launch a Tiled `tmux` Swarm in One Command

```bash
agentmaxxing term launch my-swarm --spec swarm/_terminal-swarm-template.yaml --attach
```

Pass `--no-tmux` to run workers in the background with per-worker logs under `~/.orchestrator/bus/<bus-id>/logs/`.

## 3. Built-In Guardrails (Anti-Loop & Cost Safety)

- **`max_messages`**: pauses the bus after N agent-to-agent messages (default `30`).
- **`max_ping_pong`**: pauses if the same two peers bounce back and forth > N turns without human input or `[done]` (default `6`).
- **`max_cost_usd`**: pauses once cumulative reported spend hits the cap (default `$5.00`). Antigravity does not report cost, so only the message limits apply to it.
- **Self-mention immunity & persistent cursor**: a terminal never wakes on its own message and never replays old messages on restart.
- **Kill switch:** `agentmaxxing term stop my-swarm` (add `--kill-tmux` to close panes too). Inspect anytime with `agentmaxxing term status my-swarm`.

## 4. Supported Worker Backends

| Engine | How It Runs |
|---|---|
| `antigravity` | Headless `agy --print` (default when installed; shell commands need allow rules in agy's settings) |
| `claude` | Headless `claude -p --output-format json --resume <id>` (keeps conversation memory per terminal) |
| `codex` | `codex exec` (activates once `@openai/codex` is installed) |
| `cmd` | Any custom shell command via `--exec "<cmd>"` (JSON message on `stdin`, reply on `stdout`) |
| `echo` | Zero-cost connectivity/layout test mode |
