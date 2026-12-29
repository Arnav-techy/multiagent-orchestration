---
name: orch-skills
description: List and manually activate opt-in orchestration skills from the central library in any repo (no init required).
disable-model-invocation: true
---

# `/orch-skills` — On-Demand Skill Library

Use this skill ONLY when the user explicitly types `/orch-skills` or `/orch-skills <skill-name>`.
Works in **any repository with no `agentmaxxing init` required**.

Central library: `../../library/` relative to this `SKILL.md` folder (falling back to `$ORCH_LIBRARY/library/` if set).

## Steps

1. Run `agentmaxxing list --json` (or scan `../../library/skills/` and `../../library/agents/` relative to this `SKILL.md` folder, falling back to `$ORCH_LIBRARY/library/`, directly) to inspect available skills and agents.
2. If no skill name was specified, list available skills and agents cleanly and stop — **do not activate anything**.
3. If the user named one or more skills (e.g., `/orch-skills ponytail-review`), read ONLY those `SKILL.md` files from `../../library/skills/` (falling back to `$ORCH_LIBRARY/library/skills/`) and follow them for the current request only.
4. Stay completely dormant on subsequent unrelated prompts unless explicitly invoked again.
