"""Profile lifecycle operations: list, enable, disable, and resolve composition."""

from __future__ import annotations

from pathlib import Path
import yaml

from orchestrator.discovery import LibraryCatalog, discover_library
from orchestrator.schema import (
    ItemStatus,
    ProfileAgentEntry,
    ProfileSkillEntry,
    ProfileSpec,
    SchemaError,
    VALID_NAME_RE,
)


def load_profile(library_root: Path, profile_name: str) -> ProfileSpec:
    """Load a named profile from `profiles/<profile_name>.yaml`."""
    path = library_root / "profiles" / f"{profile_name}.yaml"
    if not path.is_file():
        raise SchemaError(f"Profile '{profile_name}' not found at {path}")
    return ProfileSpec.from_file(path)


def save_profile(profile: ProfileSpec, path: Path) -> None:
    """Persist a ProfileSpec deterministically with PyYAML."""
    path.parent.mkdir(parents=True, exist_ok=True)
    dumped = yaml.safe_dump(profile.to_dict(), sort_keys=False, allow_unicode=False)
    path.write_text(dumped, encoding="utf-8")


def enable_in_profile(
    library_root: Path,
    profile_name: str,
    item_name: str,
    *,
    kind: str | None = None,
    status: ItemStatus = ItemStatus.CANDIDATE,
    engine: str = "claude",
    extra_skills: list[str] | None = None,
) -> tuple[ProfileSpec, str]:
    """Enable an agent or skill from the library into a profile.

    Validates existence in the library (never auto-enables `_examples`).
    """
    if status in (ItemStatus.LIBRARY, ItemStatus.EXAMPLE):
        raise SchemaError(f"Cannot enable item with status '{status.value}'; use candidate, active, or manual-accept")
    if not VALID_NAME_RE.match(profile_name):
        raise SchemaError(
            f"Profile name '{profile_name}' must be lowercase kebab-case (2-63 chars)"
        )

    catalog: LibraryCatalog = discover_library(library_root, include_examples=False)
    profile_path = library_root / "profiles" / f"{profile_name}.yaml"
    if profile_path.is_file():
        profile = ProfileSpec.from_file(profile_path)
    else:
        profile = ProfileSpec(
            name=profile_name,
            version="0.1.0",
            description=f"Profile {profile_name}",
        )

    in_agents = item_name in catalog.agents
    in_skills = item_name in catalog.skills

    resolved_kind = kind
    if resolved_kind is None:
        if in_agents and not in_skills:
            resolved_kind = "agent"
        elif in_skills and not in_agents:
            resolved_kind = "skill"
        elif in_agents and in_skills:
            raise SchemaError(
                f"Name '{item_name}' exists as both agent and skill; pass --kind agent|skill"
            )
        else:
            raise SchemaError(f"Item '{item_name}' not found in library/agents or library/skills")

    if resolved_kind == "agent":
        if not in_agents:
            raise SchemaError(f"Agent '{item_name}' not found in library/agents/")
        for skill_name in extra_skills or []:
            if skill_name not in catalog.skills:
                raise SchemaError(f"Composed skill '{skill_name}' not found in library/skills/")
        existing = next((a for a in profile.agents if a.name == item_name), None)
        if existing:
            existing.status = status
            existing.engine = engine
            if extra_skills is not None:
                existing.skills = list(extra_skills)
        else:
            profile.agents.append(
                ProfileAgentEntry(
                    name=item_name,
                    status=status,
                    engine=engine,
                    skills=list(extra_skills or []),
                )
            )
    elif resolved_kind == "skill":
        if not in_skills:
            raise SchemaError(f"Skill '{item_name}' not found in library/skills/")
        existing = next((s for s in profile.skills if s.name == item_name), None)
        if existing:
            existing.status = status
            existing.engine = engine
        else:
            profile.skills.append(
                ProfileSkillEntry(name=item_name, status=status, engine=engine)
            )
    else:
        raise SchemaError(f"Invalid kind '{resolved_kind}'; expected 'agent' or 'skill'")

    save_profile(profile, profile_path)
    return profile, resolved_kind


def disable_in_profile(
    library_root: Path,
    profile_name: str,
    item_name: str,
    *,
    kind: str | None = None,
) -> tuple[ProfileSpec, bool]:
    """Remove an agent or skill from a profile without deleting it from library/."""
    profile_path = library_root / "profiles" / f"{profile_name}.yaml"
    profile = load_profile(library_root, profile_name)

    before = len(profile.agents) + len(profile.skills)
    if kind in (None, "agent"):
        profile.agents = [a for a in profile.agents if a.name != item_name]
    if kind in (None, "skill"):
        profile.skills = [s for s in profile.skills if s.name != item_name]

    changed = (len(profile.agents) + len(profile.skills)) != before
    if changed:
        save_profile(profile, profile_path)
    return profile, changed
