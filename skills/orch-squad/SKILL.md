---
name: orch-squad
description: Launch an on-demand swarm of specialist agents to tackle a task in parallel in any repo (no init required).
disable-model-invocation: true
---

# `/orch-squad` — On-Demand Agent Swarm

Use this skill ONLY when the user explicitly invokes `/orch-squad <task>` (or explicitly asks to swarm agents in the prompt).
Works in **any repository with no `agentmaxxing init` required**.

Central library: `../../library/` relative to this `SKILL.md` folder (falling back to `$ORCH_LIBRARY/library/` if set).

## The team

Each agent is installed as a native subagent named `orch-<name>`. If those subagents are missing, tell the user to run
`agentmaxxing antigravity install`, and meanwhile use the prompt files in `library/agents/<category>/<name>.md`.

| Need | Agent |
|---|---|
| Architecture, API contracts, splitting large work | `orch-system-design-engineer` |
| Screens, tokens, prototypes, UX review | `orch-ui-designer` |
| Web UI code | `orch-frontend-developer` (can split) |
| Server code and database | `orch-backend-developer` (can split) |
| Hard changes, unknown bugs, integration | `orch-senior-developer` (can split) |
| UI and browser tests | `orch-frontend-tester` |
| API, logic, permission and load tests | `orch-backend-tester` |
| Security audit of a feature, area or diff | `orch-security-auditor` |
| CI/CD, containers, infrastructure and their tests | `orch-devops-engineer` |
| Code and security review, picking the best version | `orch-code-reviewer` |
| One slice or one competing version | `orch-helper` (started by the agents that can split) |

## Naming agents in the command

The user can name agents before a colon and put the prompt after it: `/orch-squad backend, frontend-tester: add password reset`.

- Use exactly the agents named, and give each one its part of the prompt. One name is fine. Do not add others; suggest them at the end.
- Accept short names: `backend`, `frontend`, `senior`, `architect`, `designer`, `devops`, `reviewer`, `security`, with or without `orch-`.
  `tester` means the backend or frontend tester, whichever fits the work.
- `agent = instructions` gives an agent its own prompt: `/orch-squad backend = build the API; tester = check the login flow`.
- `split` or `compare` after a developer's name sets its mode: `/orch-squad backend split: build the orders API`.
- If a name matches no agent, say so and list the team. Do not guess.

## Splitting and comparing

- **Split:** for a feature with several independent parts, tell one developer agent to split it. It starts up to 3 helpers with separate files,
  then joins and checks their work.
- **Compare:** when the user says "best", "compare" or "try different ways", or one piece is hard and risky, tell one developer agent to
  compare. It has 2 or 3 helpers build different versions in separate workspaces, runs the same checks on each and keeps the winner.
- Name the mode in the brief: "Work alone", "Split" or "Compare". Default to "Work alone". Each helper uses extra quota, so let at most two
  agents split or compare in one task, and tell the user when you do.

## Execution

1. Run `agentmaxxing trust <project folder> --check`. If it exits non-zero (`untrusted`), **STOP** and refuse direct-edit `/orch-squad` — tell the user to run `/orch-ship <task>` (sandboxed) instead, or run `agentmaxxing trust <project folder>` only if they own and trust this repo.
2. Run agentmaxxing checkpoint --repo <project folder> and tell the user the id. If it fails, stop.
3. Use the agents the user named. Otherwise pick the smallest set that fits, usually one to four, and say which and why.
4. Write down who owns which files before any writer starts. No file has two writers. Shared files (routes, lockfiles,
   schemas, shared types) get one owner. If the work cannot be split cleanly, run writers one after another.
5. Fix the API contract before frontend and backend start in parallel.
6. Call `invoke_subagent` for each agent. A subagent knows nothing about this chat, so its brief must include: the goal, the files it
   owns, files it must not touch, the contract, the commands to run, and what done means.
7. Order: design, then build, then test, then review. Skip stages the task does not need.
8. `orch-code-reviewer`, `orch-security-auditor` and `orch-system-design-engineer` cannot run commands. Put the diff
   in their brief, including new untracked files. Keep secrets such as `.env` files out of it.
9. Send real findings back to the agent that wrote the code, then check again. Stop after two rounds and tell the user what is left.
10. New code built from scratch must have unit tests and integration tests, and both must pass. Put this in every developer's brief. If either is
   missing, the task is not finished: send it back, or tell the user plainly.
11. Run the project's tests yourself before finishing. Read the diff rather than trusting a subagent's summary.
12. Do not commit, push or deploy unless the user asked. Never run git reset --hard, git clean, git checkout of files, git stash, git push, or rm -rf in the user's repo; never delete a file you did not create without asking.
13. Tell the user that agentmaxxing undo puts every file back.

Optional isolation with git worktrees: `agentmaxxing worktree add --repo . --room <id> --agent <name> --own "<glob>"`. Each agent must commit
in its worktree before `agentmaxxing worktree merge --repo . --room <id>`.
