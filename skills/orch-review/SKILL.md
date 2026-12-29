---
name: orch-review
description: Run on-demand parallel read-only reviewers and synthesize findings in any repo (no init required).
disable-model-invocation: true
---

# `/orch-review` — On-Demand Parallel Review

Use this skill ONLY when the user explicitly invokes `/orch-review`.
Works in **any repository with no `agentmaxxing init` required**.

Central library: `../../library/` relative to this `SKILL.md` folder (falling back to `$ORCH_LIBRARY/library/` if set).

## Execution

1. Check what agents/skills the user asked for (or list `../../library/` relative to this `SKILL.md` folder, falling back to `$ORCH_LIBRARY/library/`).
2. Choose execution path:
   - **Inside Antigravity (default):** invoke `orch-code-reviewer` (Ponytail plus a security pass), and also `orch-ui-designer` for a UX review when UI files changed, or the agents the user named. Tell every reviewer not to edit files. The code reviewer cannot run commands, so put the full `git diff HEAD` and the content of new untracked files in each brief. Leave out secrets such as `.env` files. Check each finding against the code, then merge and rank them by severity with `file:line` evidence. Security and correctness beat minimalism.
   - **From a terminal:** `agentmaxxing review --repo . --agent code-reviewer` (or `--profile <profile>`). No `agentmaxxing init` required.
3. Do NOT run or delegate automatically on normal prompts outside `/orch-review`.
