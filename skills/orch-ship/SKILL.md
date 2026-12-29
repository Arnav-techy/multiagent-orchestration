---
name: orch-ship
description: Have a team of agents build a change in a private copy and apply it to the repo only if all checks pass.
disable-model-invocation: true
---

# `/orch-ship` — Safe team pipeline

Use this skill ONLY when the user explicitly invokes `/orch-ship <task>`.

1. Run this in the user's project folder, with the user's task as one quoted argument:
   `agentmaxxing ship "<task>"`
   Add `--agent backend-developer` (repeatable) if the user named developers, and `--check "<command>"` if they named a test command.
2. It takes about 5 to 30 minutes. Do not edit the project meanwhile, and do not start it twice.
3. Tell the user what it printed: `SHIPPED` with the changed files, or `NOT APPLIED` with every reason.
4. Never run `agentmaxxing apply` yourself. Show the reasons and let the user decide.
5. Do not commit or push. Tell the user that `agentmaxxing undo` puts every file back.
