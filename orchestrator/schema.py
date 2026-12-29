"""Canonical schemas, YAML frontmatter parsing, and strict validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re
from pathlib import Path
from typing import Any

import yaml


VALID_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?$")


class PermissionTier(str, Enum):
    """Four-tier capability classification (enforcement proof pending Phase 0b)."""

    T1 = "T1"  # ro-strict: read tools only, no write, no shell
    T2 = "T2"  # ro-analyzed: read tools only, no shell (runner supplies diff/test output)
    T3 = "T3"  # tests-only: test file edits + test runner
    T4 = "T4"  # worktree-write: write/shell inside external worktree


class ItemStatus(str, Enum):
    """Lifecycle status of an agent, skill, or profile item."""

    LIBRARY = "library"
    CANDIDATE = "candidate"
    ACTIVE = "active"
    MANUAL_ACCEPT = "manual-accept"
    EXAMPLE = "example"


class EgressPolicy(str, Enum):
    """Data egress boundary for runner-driven executions."""

    LOCAL_ONLY = "local_only"
    SINGLE_VENDOR = "single_vendor"
    MULTI_VENDOR = "multi_vendor"
    RUNNER_ONLY = "runner_only"
    UNRESTRICTED = "unrestricted"


class SchemaError(ValueError):
    """Raised when a canonical agent, skill, or profile fails validation."""


def parse_frontmatter_markdown(path: Path) -> tuple[dict[str, Any], str]:
    """Split a Markdown file with YAML frontmatter into metadata dict and body.

    Strictly uses yaml.safe_load to avoid unsafe YAML deserialization.
    """
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        raise SchemaError(f"{path}: missing opening YAML frontmatter delimiter '---'")

    lines = text.splitlines(keepends=True)
    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break

    if closing_idx is None:
        raise SchemaError(f"{path}: missing closing YAML frontmatter delimiter '---'")

    raw_yaml = "".join(lines[1:closing_idx])
    body = "".join(lines[closing_idx + 1 :]).lstrip("\r\n")

    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        raise SchemaError(f"{path}: invalid YAML frontmatter: {exc}") from exc

    if not isinstance(parsed, dict):
        raise SchemaError(f"{path}: YAML frontmatter must parse to a mapping")

    return parsed, body


def _validate_name(value: Any, field_name: str, source: Path) -> str:
    if not isinstance(value, str) or not VALID_NAME_RE.match(value):
        raise SchemaError(
            f"{source}: '{field_name}' must be lowercase kebab-case (2-63 chars), got {value!r}"
        )
    return value


def _validate_version(value: Any, source: Path) -> str:
    if not isinstance(value, str) or not SEMVER_RE.match(value):
        raise SchemaError(f"{source}: 'version' must be semver (e.g. 0.1.0), got {value!r}")
    return value


def _validate_str_list(value: Any, field_name: str, source: Path) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise SchemaError(f"{source}: '{field_name}' must be a list of non-empty strings")
    return list(value)


@dataclass(frozen=True)
class AgentSpec:
    """Canonical engine-neutral agent specification."""

    name: str
    version: str
    description: str
    permission_tier: PermissionTier
    body: str
    source_path: Path
    category: str
    model: str = "inherit"
    skills: tuple[str, ...] = ()
    egress: EgressPolicy = EgressPolicy.SINGLE_VENDOR
    status: ItemStatus = ItemStatus.LIBRARY
    memory: dict[str, Any] = field(default_factory=dict)
    context_budget: dict[str, Any] = field(default_factory=dict)
    engines: dict[str, Any] = field(default_factory=dict)
    can_split: bool = False  # may start `helper` subagents where the engine supports nesting

    @classmethod
    def from_file(cls, path: Path, category: str) -> AgentSpec:
        """Load and strictly validate a canonical agent markdown file."""
        meta, body = parse_frontmatter_markdown(path)
        allowed_keys = {
            "name",
            "version",
            "description",
            "permission_tier",
            "model",
            "skills",
            "egress",
            "status",
            "memory",
            "context_budget",
            "engines",
            "can_split",
        }
        unknown = set(meta.keys()) - allowed_keys
        if unknown:
            raise SchemaError(f"{path}: unknown canonical agent fields: {sorted(unknown)}")

        name = _validate_name(meta.get("name"), "name", path)
        if path.stem != name and path.parent.name != name:
            raise SchemaError(f"{path}: file/folder name must match frontmatter name '{name}'")

        version = _validate_version(meta.get("version"), path)
        description = meta.get("description")
        if not isinstance(description, str) or not description.strip():
            raise SchemaError(f"{path}: 'description' must be a non-empty string")

        raw_tier = meta.get("permission_tier")
        try:
            tier = PermissionTier(raw_tier)
        except ValueError as exc:
            raise SchemaError(
                f"{path}: 'permission_tier' must be one of {[t.value for t in PermissionTier]}, got {raw_tier!r}"
            ) from exc

        raw_status = meta.get("status", ItemStatus.LIBRARY.value)
        try:
            status = ItemStatus(raw_status)
        except ValueError as exc:
            raise SchemaError(
                f"{path}: 'status' must be one of {[s.value for s in ItemStatus]}, got {raw_status!r}"
            ) from exc

        raw_egress = meta.get("egress", EgressPolicy.SINGLE_VENDOR.value)
        try:
            egress = EgressPolicy(raw_egress)
        except ValueError as exc:
            raise SchemaError(
                f"{path}: 'egress' must be one of {[e.value for e in EgressPolicy]}, got {raw_egress!r}"
            ) from exc

        model = meta.get("model", "inherit")
        if not isinstance(model, str) or not model.strip():
            raise SchemaError(f"{path}: 'model' must be a non-empty string")

        skills = tuple(_validate_str_list(meta.get("skills"), "skills", path))
        memory = meta.get("memory") or {}
        context_budget = meta.get("context_budget") or {}
        engines = meta.get("engines") or {}

        for field_name, mapping in (("memory", memory), ("context_budget", context_budget), ("engines", engines)):
            if not isinstance(mapping, dict):
                raise SchemaError(f"{path}: '{field_name}' must be a YAML mapping")

        can_split = meta.get("can_split", False)
        if not isinstance(can_split, bool):
            raise SchemaError(f"{path}: 'can_split' must be a boolean")

        if not body.strip():
            raise SchemaError(f"{path}: agent prompt body cannot be empty")

        return cls(
            name=name,
            version=version,
            description=description.strip(),
            permission_tier=tier,
            body=body.strip() + "\n",
            source_path=path,
            category=category,
            model=model.strip(),
            skills=skills,
            egress=egress,
            status=status,
            memory=memory,
            context_budget=context_budget,
            engines=engines,
            can_split=can_split,
        )


@dataclass(frozen=True)
class SkillSpec:
    """Canonical engine-neutral opt-in skill pack specification."""

    name: str
    version: str
    description: str
    body: str
    source_path: Path
    category: str
    disable_model_invocation: bool = True
    status: ItemStatus = ItemStatus.LIBRARY
    origin: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_file(cls, path: Path, category: str) -> SkillSpec:
        """Load and strictly validate a canonical SKILL.md file."""
        meta, body = parse_frontmatter_markdown(path)
        allowed_keys = {
            "name",
            "version",
            "description",
            "disable_model_invocation",
            "status",
            "origin",
        }
        unknown = set(meta.keys()) - allowed_keys
        if unknown:
            raise SchemaError(f"{path}: unknown canonical skill fields: {sorted(unknown)}")

        name = _validate_name(meta.get("name"), "name", path)
        if path.parent.name != name:
            raise SchemaError(f"{path}: parent folder '{path.parent.name}' must match name '{name}'")

        version = _validate_version(meta.get("version"), path)
        description = meta.get("description")
        if not isinstance(description, str) or not description.strip():
            raise SchemaError(f"{path}: 'description' must be a non-empty string")

        disable_auto = meta.get("disable_model_invocation", True)
        if not isinstance(disable_auto, bool) or not disable_auto:
            raise SchemaError(
                f"{path}: 'disable_model_invocation' must be true for canonical opt-in skills"
            )

        raw_status = meta.get("status", ItemStatus.LIBRARY.value)
        try:
            status = ItemStatus(raw_status)
        except ValueError as exc:
            raise SchemaError(
                f"{path}: 'status' must be one of {[s.value for s in ItemStatus]}, got {raw_status!r}"
            ) from exc

        origin = meta.get("origin") or {}
        if not isinstance(origin, dict):
            raise SchemaError(f"{path}: 'origin' must be a YAML mapping")

        if not body.strip():
            raise SchemaError(f"{path}: skill instructions body cannot be empty")

        return cls(
            name=name,
            version=version,
            description=description.strip(),
            body=body.strip() + "\n",
            source_path=path,
            category=category,
            disable_model_invocation=disable_auto,
            status=status,
            origin=origin,
        )


@dataclass
class ProfileAgentEntry:
    """An agent reference inside an activation profile."""

    name: str
    status: ItemStatus = ItemStatus.CANDIDATE
    engine: str = "claude"
    skills: list[str] = field(default_factory=list)
    engine_status: dict[str, str] = field(default_factory=dict)


@dataclass
class ProfileSkillEntry:
    """A free-standing skill reference inside an activation profile."""

    name: str
    status: ItemStatus = ItemStatus.CANDIDATE
    engine: str = "claude"
    engine_status: dict[str, str] = field(default_factory=dict)


@dataclass
class ProfileSpec:
    """Profile selecting active/candidate items from the library."""

    name: str
    version: str
    description: str
    egress_policy: EgressPolicy = EgressPolicy.SINGLE_VENDOR
    install_agents: bool = False
    agents: list[ProfileAgentEntry] = field(default_factory=list)
    skills: list[ProfileSkillEntry] = field(default_factory=list)
    source_path: Path | None = None

    @classmethod
    def from_file(cls, path: Path) -> ProfileSpec:
        """Load and strictly validate a YAML profile using yaml.safe_load."""
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise SchemaError(f"{path}: invalid profile YAML: {exc}") from exc

        if not isinstance(data, dict):
            raise SchemaError(f"{path}: profile must be a YAML mapping")

        allowed_keys = {
            "name",
            "version",
            "description",
            "egress_policy",
            "install_agents",
            "agents",
            "skills",
        }
        unknown = set(data.keys()) - allowed_keys
        if unknown:
            raise SchemaError(f"{path}: unknown profile fields: {sorted(unknown)}")

        name = _validate_name(data.get("name"), "name", path)
        version = _validate_version(data.get("version"), path)
        description = data.get("description")
        if not isinstance(description, str) or not description.strip():
            raise SchemaError(f"{path}: 'description' must be a non-empty string")

        raw_egress = data.get("egress_policy", EgressPolicy.SINGLE_VENDOR.value)
        try:
            egress_policy = EgressPolicy(raw_egress)
        except ValueError as exc:
            raise SchemaError(f"{path}: invalid egress_policy {raw_egress!r}") from exc

        install_agents = data.get("install_agents", False)
        if not isinstance(install_agents, bool):
            raise SchemaError(f"{path}: 'install_agents' must be a boolean")

        agents: list[ProfileAgentEntry] = []
        for idx, item in enumerate(data.get("agents") or []):
            if not isinstance(item, dict):
                raise SchemaError(f"{path}: agents[{idx}] must be a mapping")
            a_name = _validate_name(item.get("name"), f"agents[{idx}].name", path)
            a_status = _parse_profile_status(item.get("status", ItemStatus.CANDIDATE.value), path)
            a_engine = item.get("engine", "claude")
            if not isinstance(a_engine, str) or not a_engine.strip():
                raise SchemaError(f"{path}: agents[{idx}].engine must be a non-empty string")
            a_skills = _validate_str_list(item.get("skills"), f"agents[{idx}].skills", path)
            a_eng_status = _parse_engine_status(item.get("engine_status"), path)
            agents.append(
                ProfileAgentEntry(
                    name=a_name,
                    status=a_status,
                    engine=a_engine.strip(),
                    skills=a_skills,
                    engine_status=a_eng_status,
                )
            )

        skills: list[ProfileSkillEntry] = []
        for idx, item in enumerate(data.get("skills") or []):
            if not isinstance(item, dict):
                raise SchemaError(f"{path}: skills[{idx}] must be a mapping")
            s_name = _validate_name(item.get("name"), f"skills[{idx}].name", path)
            s_status = _parse_profile_status(item.get("status", ItemStatus.CANDIDATE.value), path)
            s_engine = item.get("engine", "claude")
            if not isinstance(s_engine, str) or not s_engine.strip():
                raise SchemaError(f"{path}: skills[{idx}].engine must be a non-empty string")
            s_eng_status = _parse_engine_status(item.get("engine_status"), path)
            skills.append(
                ProfileSkillEntry(
                    name=s_name,
                    status=s_status,
                    engine=s_engine.strip(),
                    engine_status=s_eng_status,
                )
            )

        return cls(
            name=name,
            version=version,
            description=description.strip(),
            egress_policy=egress_policy,
            install_agents=install_agents,
            agents=agents,
            skills=skills,
            source_path=path,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize profile to deterministic plain dict for YAML dumping."""
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "egress_policy": self.egress_policy.value,
            "install_agents": self.install_agents,
            "agents": [
                {
                    "name": a.name,
                    "status": a.status.value,
                    "engine": a.engine,
                    "skills": list(a.skills),
                    **({"engine_status": dict(a.engine_status)} if a.engine_status else {}),
                }
                for a in self.agents
            ],
            "skills": [
                {
                    "name": s.name,
                    "status": s.status.value,
                    "engine": s.engine,
                    **({"engine_status": dict(s.engine_status)} if s.engine_status else {}),
                }
                for s in self.skills
            ],
        }


def _parse_profile_status(raw_status: Any, source: Path) -> ItemStatus:
    try:
        status = ItemStatus(raw_status)
    except ValueError as exc:
        raise SchemaError(f"{source}: invalid item status {raw_status!r}") from exc
    if status in (ItemStatus.LIBRARY, ItemStatus.EXAMPLE):
        raise SchemaError(
            f"{source}: profile item status must be 'candidate', 'active', or 'manual-accept', got {status.value!r}"
        )
    return status


def _parse_engine_status(raw: Any, source: Path) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SchemaError(f"{source}: 'engine_status' must be a mapping")
    parsed: dict[str, str] = {}
    for eng, st in raw.items():
        if not isinstance(eng, str) or not eng.strip():
            raise SchemaError(f"{source}: invalid engine key in engine_status: {eng!r}")
        parsed[eng.strip()] = _parse_profile_status(st, source).value
    return parsed
