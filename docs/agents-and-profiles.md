# Agents, Profiles, and Permission Tiers

## 1. Library vs. Candidate vs. Active

Dropping a file into `library/` adds it to the catalog — it does **not** activate it anywhere.

- **`library`** — Stored in `library/agents/<category>/<name>.md`; inactive.
- **`candidate`** — Enabled in a `profiles/<name>.yaml` so it can be evaluated in Phase 1b.
- **`active`** — Promoted in a profile per engine after passing the 3-arm eval (Phase 1b).
- **`manual-accept`** — Promoted manually for roles without objective ground truth (e.g., UX, design, docs).

## 2. Adding or Deleting an Agent

1. Create `library/agents/<category>/<name>.md` matching the canonical schema in `library/_examples/example-reviewer.md` (filename must match `name`, semver `version`, valid `permission_tier` `T1`–`T4`).
2. Enable it in a profile:
   ```bash
   agentmaxxing enable <name> --profile <profile> --status candidate
   ```
3. To deactivate without deleting from the library:
   ```bash
   agentmaxxing disable <name> --profile <profile>
   ```
4. To delete permanently: remove the file from `library/agents/` and run `agentmaxxing build --profile <profile>` / `agentmaxxing doctor`.

## 3. Two Compile Targets (`agentmaxxing build`)

- **Installed (`--target installed`)**: Writes `orch-` prefixed artifacts into `<repo>/.claude/` by default and updates `.git/info/exclude`. Never writes to `~/.claude/` unless `--global` is passed explicitly, and never overwrites unmanaged files (such as `~/.claude/skills/synced/`).
  - **Interactive agent install is opt-in per profile (`install_agents: false` by default)** because Claude Code auto-delegates installed subagents based on their `description` and has no documented agent-level `disable-model-invocation` toggle.
- **Ephemeral (`--target ephemeral`)**: Emits `claude-agents.json` (for `claude --agents`) and `plugin/` (for `claude --plugin-dir ... --bare`) under `.orchestrator/ephemeral/<profile>/`, leaving `<repo>/.claude/` and `~/.claude/` untouched.

## 4. Permission Tiers & Capability Matrix

| Tier | Intended Access | Compiled Claude Tools (Phase 1a) | Lossiness / Pending Proof |
|---|---|---|---|
| `T1` | `ro-strict` (no write, no shell) | `tools: [Read, Grep, Glob]`, `disallowedTools: [Bash, Write, Edit]`, `permissionMode: plan` | Live denial behavior unverified until Phase 0b. |
| `T2` | `ro-analyzed` (no shell; runner passes diffs/test logs) | `tools: [Read, Grep, Glob]`, `disallowedTools: [Bash, Write, Edit]`, `permissionMode: plan` | Live denial behavior unverified until Phase 0b. |
| `T3` | `tests-only` | `tools: [Read, Grep, Glob, Edit, Write, Bash]`, `permissionMode: acceptEdits` | Test-path scoping requires runner isolation (Phases 2–3). |
| `T4` | `worktree-write` | `tools: [Read, Grep, Glob, Edit, Write, Bash]`, `permissionMode: acceptEdits` | External worktree scoping requires runner isolation (Phases 2–3). |

`context_budget`, `memory`, and `egress` have no native Claude Code agent frontmatter fields; `agentmaxxing build` reports them in the lossiness table (and refuses compilation under `--strict`).

## 5. Drift Protection & Clean Uninstall

Every generated Markdown file embeds a SHA-256 content-hash marker (`<!-- orch-generated: true; orch-hash: sha256:... -->`). `agentmaxxing uninstall` refuses to delete any generated file you manually modified unless `--force` is passed, and cleanly removes the managed `.git/info/exclude` block.
