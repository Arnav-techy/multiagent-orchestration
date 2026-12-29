"""Discovery of canonical agents, skills, and profiles from a library root."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from orchestrator.schema import AgentSpec, ProfileSpec, SchemaError, SkillSpec


@dataclass
class LibraryCatalog:
    """Discovered catalog of canonical agents, skills, and profiles."""

    agents: dict[str, AgentSpec] = field(default_factory=dict)
    skills: dict[str, SkillSpec] = field(default_factory=dict)
    profiles: dict[str, ProfileSpec] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def discover_library(root: Path, *, include_examples: bool = False) -> LibraryCatalog:
    """Scan `library/agents/`, `library/skills/`, and `profiles/` cleanly.

    Skips `_examples/` and profile templates starting with `_` unless `include_examples=True`.
    Reports invalid files and duplicate names explicitly instead of silently dropping them.
    """
    catalog = LibraryCatalog()
    agents_dir = root / "library" / "agents"
    skills_dir = root / "library" / "skills"
    profiles_dir = root / "profiles"

    if agents_dir.is_dir():
        for path in sorted(agents_dir.rglob("*.md")):
            if path.name.lower() == "readme.md":
                continue
            rel = path.relative_to(agents_dir)
            category = rel.parts[0] if len(rel.parts) > 1 else "uncategorized"
            try:
                spec = AgentSpec.from_file(path, category=category)
            except SchemaError as exc:
                catalog.errors.append(str(exc))
                continue
            if spec.name in catalog.agents:
                catalog.errors.append(
                    f"Duplicate agent name '{spec.name}': {path} conflicts with {catalog.agents[spec.name].source_path}"
                )
                continue
            catalog.agents[spec.name] = spec

    if skills_dir.is_dir():
        for path in sorted(skills_dir.rglob("SKILL.md")):
            rel = path.relative_to(skills_dir)
            category = rel.parts[0] if len(rel.parts) > 2 else "uncategorized"
            try:
                spec = SkillSpec.from_file(path, category=category)
            except SchemaError as exc:
                catalog.errors.append(str(exc))
                continue
            if spec.name in catalog.skills:
                catalog.errors.append(
                    f"Duplicate skill name '{spec.name}': {path} conflicts with {catalog.skills[spec.name].source_path}"
                )
                continue
            catalog.skills[spec.name] = spec

    if include_examples:
        examples_dir = root / "library" / "_examples"
        if examples_dir.is_dir():
            for path in sorted(examples_dir.glob("*.md")):
                try:
                    spec = AgentSpec.from_file(path, category="_examples")
                    catalog.agents.setdefault(spec.name, spec)
                except SchemaError as exc:
                    catalog.errors.append(str(exc))
            for path in sorted(examples_dir.rglob("SKILL.md")):
                try:
                    spec = SkillSpec.from_file(path, category="_examples")
                    catalog.skills.setdefault(spec.name, spec)
                except SchemaError as exc:
                    catalog.errors.append(str(exc))

    if profiles_dir.is_dir():
        for path in sorted(profiles_dir.glob("*.yaml")):
            if path.name.startswith("_") and not include_examples:
                continue
            try:
                profile = ProfileSpec.from_file(path)
            except SchemaError as exc:
                catalog.errors.append(str(exc))
                continue
            if profile.name in catalog.profiles:
                catalog.errors.append(
                    f"Duplicate profile name '{profile.name}': {path}"
                )
                continue
            catalog.profiles[profile.name] = profile

    return catalog
