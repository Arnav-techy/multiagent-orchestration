# Opt-In Skills and Layered Harness Rules

## 1. Two Skill Activation Cases (Single Source of Truth)

Skill eligibility is declared on the agent (in `skills: [...]`) and/or composed at the profile level (`profiles/<name>.yaml`) — never duplicated across a separate `allowed_agents` list in each skill file.

1. **Free-standing opt-in skills** (listed under `profile.skills`):
   - Compiled to `orch-<skill>/SKILL.md` with `disable-model-invocation: true`.
   - Activate **only** when you explicitly invoke `/orch-<skill>` in an interactive session.
   - `agentmaxxing doctor` statically asserts that every free-standing compiled skill carries `disable-model-invocation: true` and that nothing from `library/skills/` sits directly in an auto-discovery path.
2. **Preloaded agent skills** (listed in an agent's `skills:` or composed on the agent in the profile):
   - Compiled into the agent's `skills:` list (when `install_agents: true` or inside an Ephemeral `--plugin-dir` bundle).
   - Active whenever that agent runs — which remains controlled because installing interactive agents is opt-in per profile (`install_agents: false` by default).

## 2. Layered Harness Placement

Do **not** dump orchestration rules into global `~/.claude/CLAUDE.md` or `~/.codex/AGENTS.md` (which taxes unrelated sessions in other projects). Keep shared harness instructions embedded inside orchestrator/specialist prompts or initialized explicitly per repository.

## 3. Adding, Deleting, and Auditing Skills

1. Place your skill pack under `library/skills/<category>/<name>/SKILL.md` matching `library/_examples/example-review/SKILL.md`.
2. `disable_model_invocation: true` is mandatory in canonical skill frontmatter (`SchemaError` otherwise).
3. Enable in a profile as `candidate` via `agentmaxxing enable <name> --profile <profile> --kind skill`, then run `agentmaxxing build --profile <profile>` and `agentmaxxing doctor`.
4. Note: `agentmaxxing doctor` provides **static** verification in Phase 1a (compiled flags, manifest integrity, CLI version & `--help` flag contract). Runtime activation hooks belong to Phase 4.
