# Central Agent Library (`library/agents/`)

Drop any number of canonical agent `.md` files into category subfolders here:

```
library/agents/<category>/<agent-name>.md
```

They are discovered automatically by `agentmaxxing list`, `agentmaxxing review --agent <name>`, `agentmaxxing room --agent <name>`, and the global `/orch-skills`, `/orch-review`, `/orch-room`, and `/orch-squad` dispatchers — **with no `agentmaxxing init` needed in other repos**.

- See `library/_examples/example-reviewer.md` for the exact frontmatter schema.
- Dropping a file here adds it to the library; it is **never** auto-activated on normal prompts.
- Delete a file here to remove it from the library.

## Roster

Tiers: `T1`/`T2` read only, `T3` tests only, `T4` writes code. On Antigravity, T3's "tests only" is an instruction in the prompt, not a lock.

| Category | Agents |
|---|---|
| `architecture` | `system-design-engineer` |
| `engineering` | `frontend-developer`, `backend-developer`, `senior-developer`, `helper` |
| `testing` | `frontend-tester`, `backend-tester` |
| `review` | `code-reviewer` |
| `security` | `security-auditor` |
| `devops` | `devops-engineer` |
| `design` | `ui-designer` |

Agents with `can_split: true` (the three developers) can start up to 3 `helper` agents at once, either to share out a feature or to build competing versions and keep the best. Helpers do not get the tool to start agents, so splitting stops at one level. The limit of 3 is an instruction, not a lock. This works inside Antigravity only.

Ponytail is built into every agent that writes product code (`ponytail`) and into `code-reviewer` (`ponytail-review`). For a whole-repo audit, use `/orch-ponytail-audit`.

## Adding your own agent

1. Copy `library/_examples/example-reviewer.md` to `library/agents/<category>/<name>.md` and edit it.
2. Run `agentmaxxing list` to check it, then `agentmaxxing antigravity install`.
3. Add it to the table in `skills/orch-squad/SKILL.md` so the squad knows when to use it.

## Sources

The prompts were written for this repo after studying these MIT-licensed projects (stars on 2026-12-28):
[msitarzewski/agency-agents](https://github.com/msitarzewski/agency-agents) (179k),
[addyosmani/agent-skills](https://github.com/addyosmani/agent-skills) (127k),
[wshobson/agents](https://github.com/wshobson/agents) (44k) and
[VoltAgent/awesome-claude-code-subagents](https://github.com/VoltAgent/awesome-claude-code-subagents) (28k).
The compare-by-the-same-checks idea also draws on [WorldFlowAI/everything-claude-code](https://github.com/WorldFlowAI/everything-claude-code) (8k); no files were copied from it.
`security-auditor` is adapted from [cloudflare/security-audit-skill](https://github.com/cloudflare/security-audit-skill) (91k, MIT), also included as `skills/security-audit/`. The testers' case checklist draws on [e2e-inc/e2e](https://github.com/e2e-inc/e2e) (15k, Apache-2.0).
Skills in `library/skills/` are imported from [obra/superpowers](https://github.com/obra/superpowers) (345k),
[DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail) (221k), `e2e-inc/e2e` and `addyosmani/agent-skills`; each file records its commit and license.
