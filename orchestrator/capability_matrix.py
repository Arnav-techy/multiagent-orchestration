"""Per-engine capability matrix for compiling canonical specs without silent drops."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml

from orchestrator.schema import AgentSpec, PermissionTier, SchemaError, SkillSpec


CLAUDE_TIER_TOOLS: dict[PermissionTier, tuple[list[str], list[str], str]] = {
    PermissionTier.T1: (
        ["Read", "Grep", "Glob"],
        ["Bash", "Write", "Edit"],
        "plan",
    ),
    PermissionTier.T2: (
        # T2 has NO shell; diffs and test results are passed by runner.
        ["Read", "Grep", "Glob"],
        ["Bash", "Write", "Edit"],
        "plan",
    ),
    PermissionTier.T3: (
        ["Read", "Grep", "Glob", "Edit", "Write", "Bash"],
        [],
        "acceptEdits",
    ),
    PermissionTier.T4: (
        ["Read", "Grep", "Glob", "Edit", "Write", "Bash"],
        [],
        "acceptEdits",
    ),
}

# Antigravity native subagent tool names (from migrate-agent-settings/SKILL.md).
ANTIGRAVITY_TIER_TOOLS: dict[PermissionTier, list[str]] = {
    PermissionTier.T1: ["read_file"],
    PermissionTier.T2: ["read_file"],
    PermissionTier.T3: ["read_file", "edit_file", "write_file", "run_command", "manage_task"],
    PermissionTier.T4: ["read_file", "edit_file", "write_file", "run_command", "manage_task", "search_web"],
}


# Appended to agents with `can_split: true`. Helpers lack `invoke_subagent`, so splitting stops at one level.
SPLIT_GUIDE = """
## Working with helpers
You can start `orch-helper` subagents with `invoke_subagent`. Default to doing the work yourself: small tasks are faster alone.
Never run more than 3 helpers at once or more than 4 in one task. Start only `orch-helper`, no other agent.

**Split** when the feature has parts that do not touch the same files, or when you are asked to split.
1. Fix the shared contract first, and write any shared file yourself.
2. Start one helper per part with Workspace `inherit`. Give each its own files; no file has two owners.
3. When all are done, read the changes, connect the parts, add the integration tests that cover them together, and run the full checks yourself.

**Compare** when you are asked for the best version, or when one piece is hard and there are really different ways to build it.
1. Before starting anyone, write down the checks that decide the winner: commands to run and cases to handle.
2. Start 2 or 3 helpers with Workspace `branch`. Give each the same goal and checks, but a different approach.
3. Run the same checks yourself on every version, in its own workspace. Reject any that fails. Do not trust a helper's own score.
4. Among those that pass, choose the one that is safest on edge cases, then the simplest. Speed counts only if you measured it.
5. Copy only the winner's changes into your own workspace and run the checks again there.
6. Once the winner is in place, use `manage_subagents` to stop the helpers, which deletes their workspaces. Touch no other workspace.

A helper has not seen your brief. Give it: its role, the goal, its files, files it must not touch, the contract, the checks to run and what done means.
In your report, say what each helper did. After a comparison, add a table: version, approach, check results, chosen or rejected, and why.
"""


@dataclass(frozen=True)
class LossinessNotice:
    """Documents a canonical field or guarantee that an engine cannot enforce natively."""

    item_name: str
    item_kind: str
    engine: str
    field_name: str
    reason: str


@dataclass
class CompiledAgentPayload:
    """Compiled representation for an agent targeting an engine."""

    canonical_name: str
    compiled_name: str
    frontmatter: dict[str, Any]
    body: str
    ephemeral_json: dict[str, Any] = field(default_factory=dict)
    lossiness: list[LossinessNotice] = field(default_factory=list)


@dataclass
class CompiledSkillPayload:
    """Compiled representation for an opt-in skill targeting an engine."""

    canonical_name: str
    compiled_name: str
    frontmatter: dict[str, Any]
    body: str
    extra_files: dict[str, str] = field(default_factory=dict)
    lossiness: list[LossinessNotice] = field(default_factory=list)


def _common_agent_lossiness(agent: AgentSpec, engine: str) -> list[LossinessNotice]:
    notices: list[LossinessNotice] = []
    if agent.permission_tier in (PermissionTier.T3, PermissionTier.T4):
        notices.append(
            LossinessNotice(
                item_name=agent.name,
                item_kind="agent",
                engine=engine,
                field_name="permission_tier",
                reason=(
                    f"{agent.permission_tier.value} path/worktree scoping is not enforced by "
                    f"{engine} frontmatter alone; runner isolation is required"
                ),
            )
        )
    if agent.can_split and engine != "antigravity":
        notices.append(
            LossinessNotice(
                item_name=agent.name,
                item_kind="agent",
                engine=engine,
                field_name="can_split",
                reason=f"Splitting into helpers is only set up for Antigravity; on {engine} this agent works alone",
            )
        )
    if agent.context_budget:
        notices.append(
            LossinessNotice(
                item_name=agent.name,
                item_kind="agent",
                engine=engine,
                field_name="context_budget",
                reason=f"{engine} subagent frontmatter has no native context_budget enforcement",
            )
        )
    if agent.memory:
        notices.append(
            LossinessNotice(
                item_name=agent.name,
                item_kind="agent",
                engine=engine,
                field_name="memory",
                reason=f"Custom inbox/shared memory paths are managed by orch runner, not {engine}",
            )
        )
    notices.append(
        LossinessNotice(
            item_name=agent.name,
            item_kind="agent",
            engine=engine,
            field_name="egress",
            reason="Egress policy is enforced only on runner-driven invocations, not interactive sessions",
        )
    )
    return notices


def map_claude_agent(
    agent: AgentSpec,
    composed_skills: list[str],
    *,
    strict: bool = False,
) -> CompiledAgentPayload:
    """Map a canonical AgentSpec to Claude Code's native subagent schema."""
    lossiness = _common_agent_lossiness(agent, "claude")
    tools, disallowed, default_perm_mode = CLAUDE_TIER_TOOLS[agent.permission_tier]

    if strict and lossiness:
        reasons = "; ".join(f"{n.field_name}: {n.reason}" for n in lossiness)
        raise SchemaError(f"Strict compilation blocked for agent '{agent.name}': {reasons}")

    claude_overrides = agent.engines.get("claude", {})
    if not isinstance(claude_overrides, dict):
        raise SchemaError(f"Agent '{agent.name}': engines.claude must be a mapping")

    perm_mode = claude_overrides.get("permission_mode", default_perm_mode)
    model = claude_overrides.get("model", agent.model)

    prefixed_skills = [f"orch-{s}" for s in composed_skills]
    compiled_name = f"orch-{agent.name}"

    frontmatter: dict[str, Any] = {
        "name": compiled_name,
        "description": agent.description,
        "tools": tools,
        "disallowedTools": disallowed,
        "permissionMode": perm_mode,
    }
    if model and model != "inherit":
        frontmatter["model"] = model
    if prefixed_skills:
        frontmatter["skills"] = prefixed_skills

    ephemeral_json: dict[str, Any] = {
        "description": agent.description,
        "prompt": agent.body.strip(),
        "tools": tools,
        "disallowedTools": disallowed,
    }
    if model and model != "inherit":
        ephemeral_json["model"] = model

    return CompiledAgentPayload(
        canonical_name=agent.name,
        compiled_name=compiled_name,
        frontmatter=frontmatter,
        body=agent.body,
        ephemeral_json=ephemeral_json,
        lossiness=lossiness,
    )


def map_claude_skill(skill: SkillSpec, *, strict: bool = False) -> CompiledSkillPayload:
    """Map a canonical SkillSpec to Claude Code's native opt-in skill schema."""
    lossiness: list[LossinessNotice] = []
    if skill.origin:
        lossiness.append(
            LossinessNotice(
                item_name=skill.name,
                item_kind="skill",
                engine="claude",
                field_name="origin",
                reason="Provenance metadata is tracked in manifest, not Claude SKILL.md frontmatter",
            )
        )

    if strict and lossiness:
        reasons = "; ".join(f"{n.field_name}: {n.reason}" for n in lossiness)
        raise SchemaError(f"Strict compilation blocked for skill '{skill.name}': {reasons}")

    compiled_name = f"orch-{skill.name}"
    frontmatter = {
        "name": compiled_name,
        "description": skill.description,
        "disable-model-invocation": True,
    }
    return CompiledSkillPayload(
        canonical_name=skill.name,
        compiled_name=compiled_name,
        frontmatter=frontmatter,
        body=skill.body,
        lossiness=lossiness,
    )


def map_antigravity_agent(
    agent: AgentSpec,
    composed_skills: list[str],
    *,
    strict: bool = False,
) -> CompiledAgentPayload:
    """Map a canonical AgentSpec to Antigravity subagent frontmatter."""
    lossiness = _common_agent_lossiness(agent, "antigravity")
    if agent.model != "inherit":
        lossiness.append(
            LossinessNotice(
                item_name=agent.name,
                item_kind="agent",
                engine="antigravity",
                field_name="model",
                reason="Antigravity agent frontmatter drops external model IDs; use runner or model picker",
            )
        )
    if composed_skills:
        lossiness.append(
            LossinessNotice(
                item_name=agent.name,
                item_kind="agent",
                engine="antigravity",
                field_name="skills",
                reason="Antigravity subagent frontmatter has no native skills preload list; added prompt reference",
            )
        )

    if strict and lossiness:
        reasons = "; ".join(f"{n.field_name}: {n.reason}" for n in lossiness)
        raise SchemaError(f"Strict compilation blocked for agent '{agent.name}' (antigravity): {reasons}")

    compiled_name = f"orch-{agent.name}"
    tools = list(ANTIGRAVITY_TIER_TOOLS[agent.permission_tier])
    if agent.can_split:
        tools += ["invoke_subagent", "manage_subagents"]
    frontmatter: dict[str, Any] = {
        "name": compiled_name,
        "description": agent.description,
        "subagent": True,
        "mainAgent": False,
        "tools": tools,
    }

    body = agent.body.strip()
    if agent.can_split:
        body += "\n\n" + SPLIT_GUIDE.strip()
    if composed_skills:
        skill_refs = ", ".join(f"/orch-{s}" for s in composed_skills)
        body += f"\n\n## Composed Opt-In Skills\nApply the protocols from: {skill_refs}\n"
    else:
        body += "\n"

    return CompiledAgentPayload(
        canonical_name=agent.name,
        compiled_name=compiled_name,
        frontmatter=frontmatter,
        body=body,
        ephemeral_json={
            "name": compiled_name,
            "description": agent.description,
            "tools": tools,
            "prompt": body.strip(),
        },
        lossiness=lossiness,
    )


def map_antigravity_skill(skill: SkillSpec, *, strict: bool = False) -> CompiledSkillPayload:
    """Map a canonical SkillSpec to Antigravity's native opt-in SKILL.md format."""
    lossiness: list[LossinessNotice] = []
    if skill.origin:
        lossiness.append(
            LossinessNotice(
                item_name=skill.name,
                item_kind="skill",
                engine="antigravity",
                field_name="origin",
                reason="Provenance metadata is tracked in manifest, not Antigravity SKILL.md frontmatter",
            )
        )
    if strict and lossiness:
        reasons = "; ".join(f"{n.field_name}: {n.reason}" for n in lossiness)
        raise SchemaError(f"Strict compilation blocked for skill '{skill.name}' (antigravity): {reasons}")

    compiled_name = f"orch-{skill.name}"
    frontmatter = {
        "name": compiled_name,
        "description": skill.description,
        "disable-model-invocation": True,
    }
    return CompiledSkillPayload(
        canonical_name=skill.name,
        compiled_name=compiled_name,
        frontmatter=frontmatter,
        body=skill.body,
        lossiness=lossiness,
    )


def map_codex_skill(skill: SkillSpec, *, strict: bool = False) -> CompiledSkillPayload:
    """Map a canonical SkillSpec to Codex SKILL.md + agents/openai.yaml policy."""
    lossiness: list[LossinessNotice] = []
    if skill.origin:
        lossiness.append(
            LossinessNotice(
                item_name=skill.name,
                item_kind="skill",
                engine="codex",
                field_name="origin",
                reason="Provenance metadata is tracked in manifest, not Codex SKILL.md frontmatter",
            )
        )
    if strict and lossiness:
        reasons = "; ".join(f"{n.field_name}: {n.reason}" for n in lossiness)
        raise SchemaError(f"Strict compilation blocked for skill '{skill.name}' (codex): {reasons}")

    compiled_name = f"orch-{skill.name}"
    frontmatter = {
        "name": compiled_name,
        "description": skill.description,
    }
    openai_yaml = yaml.safe_dump(
        {
            "interface": {
                "display_name": compiled_name,
                "short_description": skill.description[:120],
            },
            "policy": {
                "allow_implicit_invocation": False,
            },
        },
        sort_keys=False,
        allow_unicode=False,
    )
    return CompiledSkillPayload(
        canonical_name=skill.name,
        compiled_name=compiled_name,
        frontmatter=frontmatter,
        body=skill.body,
        extra_files={"agents/openai.yaml": openai_yaml},
        lossiness=lossiness,
    )


def report_codex_agent_unsupported(agent: AgentSpec, *, strict: bool = False) -> LossinessNotice:
    """Codex has no native `.codex/agents/*.md` subagent file format; report explicitly."""
    notice = LossinessNotice(
        item_name=agent.name,
        item_kind="agent",
        engine="codex",
        field_name="installed_agent",
        reason="Codex CLI has no native .codex/agents/*.md discovery; use runner codex exec instead",
    )
    if strict:
        raise SchemaError(f"Strict compilation blocked for agent '{agent.name}' (codex): {notice.reason}")
    return notice
