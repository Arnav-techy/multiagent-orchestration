---
name: orch-room
description: Start an on-demand commit-reveal deliberation room across agents/vendors in any repo (no init required).
disable-model-invocation: true
---

# `/orch-room` — On-Demand Deliberation Room

Use this skill ONLY when the user explicitly invokes `/orch-room <agenda>`.
Works in **any repository with no `agentmaxxing init` required**.

Central library: `../../library/` relative to this `SKILL.md` folder (falling back to `$ORCH_LIBRARY/library/` if set).

## Execution

1. **Multi-vendor CLI runner:** Run `agentmaxxing room "<agenda>" --repo . --agent <a:claude> --agent <b:codex> [--skill <skill>] --max-rounds 2` (refuses `< 2` vendors unless `--allow-single-vendor` is explicitly requested).
2. **In-session Antigravity Swarm (when explicitly requested):** Create a lean swarm using the requested `orch-<name>` subagents (or their `.md` specs in `library/agents/`) and explicitly named skills from `library/skills/`. Run blind Round 1 proposals before revealing and cross-examining, then synthesize the winning approach, rejected options, and preserved dissent.
3. Never modify source files during deliberation, and stay dormant on ordinary prompts.
