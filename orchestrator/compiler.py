"""Multi-engine compiler generating Installed and Ephemeral targets with drift markers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Sequence

import yaml

from orchestrator import __version__
from orchestrator.capability_matrix import (
    LossinessNotice,
    map_antigravity_agent,
    map_antigravity_skill,
    map_claude_agent,
    map_claude_skill,
    map_codex_skill,
    report_codex_agent_unsupported,
)
from orchestrator.discovery import discover_library
from orchestrator.git_exclude import add_managed_excludes
from orchestrator.init_repo import DEFAULT_GIT_EXCLUDES
from orchestrator.profiles import load_profile
from orchestrator.schema import SchemaError, parse_frontmatter_markdown


SUPPORTED_ENGINES = ("claude", "antigravity", "codex")

MARKER_RE = re.compile(
    r"^<!--\s*orch-generated:\s*true;\s*orch-hash:\s*sha256:([0-9a-f]{64});\s*orch-source:\s*(.*?)\s*-->\r?\n?",
    re.MULTILINE,
)


class CompilerError(RuntimeError):
    """Raised when compilation hits an unmanaged collision or missing dependency."""


@dataclass
class BuildReport:
    """Summary of a compile run for reporting and testing."""

    profile_name: str
    target_mode: str  # "installed" | "ephemeral"
    output_root: Path
    is_global: bool
    engines: tuple[str, ...] = ("claude",)
    written_files: list[Path] = field(default_factory=list)
    lossiness: list[LossinessNotice] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    manifest_path: Path | None = None


def compute_sha256(text: str) -> str:
    """Return hex SHA-256 digest of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def render_frontmatter_markdown(frontmatter: dict[str, Any], body: str, source_rel: str) -> tuple[str, str]:
    """Render YAML frontmatter + content-hash marker + body deterministically."""
    yaml_text = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=False).strip()
    core = f"---\n{yaml_text}\n---\n\n{body.strip()}\n"
    digest = compute_sha256(core)
    marker = f"<!-- orch-generated: true; orch-hash: sha256:{digest}; orch-source: {source_rel} -->\n"
    full_text = f"---\n{yaml_text}\n---\n{marker}\n{body.strip()}\n"
    return full_text, digest


def verify_marker_integrity(text: str) -> tuple[bool, str | None, str | None]:
    """Verify whether a generated Markdown file still matches its embedded SHA-256 marker."""
    match = MARKER_RE.search(text)
    if not match:
        return False, None, None
    expected_hash = match.group(1)
    without_marker = MARKER_RE.sub("", text, count=1)
    normalized = without_marker.replace("---\n\n\n", "---\n\n", 1)
    actual_hash = compute_sha256(normalized)
    if actual_hash != expected_hash:
        alt_hash = compute_sha256(without_marker)
        if alt_hash == expected_hash:
            return True, expected_hash, alt_hash
    return actual_hash == expected_hash, expected_hash, actual_hash


def _safe_write_managed(
    target_path: Path,
    content: str,
    previously_managed: dict[str, str | None],
    created_dirs: list[Path],
    base_root: Path,
) -> None:
    """Write a generated file only if missing or unmodified and managed by orch."""
    if target_path.is_symlink():
        raise CompilerError(f"Refusing to write through symlink: {target_path}")
    resolved_target = target_path.resolve()
    resolved_base = base_root.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise CompilerError(f"Refusing to write outside {resolved_base}: {target_path}")

    resolved_str = str(resolved_target)
    if target_path.exists():
        try:
            existing = target_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise CompilerError(f"Refusing to overwrite non-UTF-8 file: {target_path}") from exc
        is_marked = MARKER_RE.search(existing) is not None
        if resolved_str in previously_managed:
            expected_sha = previously_managed[resolved_str]
            if expected_sha is not None and compute_sha256(existing) != expected_sha:
                raise CompilerError(f"Refusing to overwrite modified managed file: {target_path}")
            if expected_sha is None and is_marked and not verify_marker_integrity(existing)[0]:
                raise CompilerError(f"Refusing to overwrite modified managed file: {target_path}")
        elif is_marked:
            if not verify_marker_integrity(existing)[0]:
                raise CompilerError(f"Refusing to overwrite modified managed file: {target_path}")
        else:
            raise CompilerError(f"Refusing to overwrite unmanaged file: {target_path}")

    missing_parents: list[Path] = []
    cur = target_path.parent
    while cur != base_root and cur != cur.parent and not cur.exists():
        missing_parents.append(cur)
        cur = cur.parent
    target_path.parent.mkdir(parents=True, exist_ok=True)
    for d in reversed(missing_parents):
        if d not in created_dirs:
            created_dirs.append(d)

    target_path.write_text(content, encoding="utf-8")


def _engine_root(engine: str, target_repo: Path, global_install: bool, home_dir: Path) -> tuple[Path, Path]:
    if global_install:
        base = home_dir
        if engine == "claude":
            return base / ".claude", base
        if engine == "antigravity":
            return base / ".gemini" / "config", base
        if engine == "codex":
            return base / ".codex", base
    else:
        base = target_repo
        if engine == "claude":
            return base / ".claude", base
        if engine == "antigravity":
            return base / ".agents", base
        if engine == "codex":
            return base / ".codex", base
    raise CompilerError(f"Unsupported engine '{engine}'")


def _resolve_profile_items(library_root: Path, profile_name: str):
    catalog = discover_library(library_root, include_examples=False)
    if catalog.errors:
        raise SchemaError("Library validation errors:\n" + "\n".join(catalog.errors))
    profile = load_profile(library_root, profile_name)

    resolved_agents = []
    needed_skills: dict[str, tuple[str, bool]] = {}

    for entry in profile.agents:
        if entry.name not in catalog.agents:
            raise SchemaError(f"Profile '{profile.name}' references missing agent '{entry.name}'")
        agent_spec = catalog.agents[entry.name]
        composed_skills = list(dict.fromkeys([*agent_spec.skills, *entry.skills]))
        for s_name in composed_skills:
            if s_name not in catalog.skills:
                raise SchemaError(
                    f"Agent '{agent_spec.name}' (in profile '{profile.name}') references missing skill '{s_name}'"
                )
            needed_skills.setdefault(s_name, (entry.engine, False))
        resolved_agents.append((entry, agent_spec, composed_skills))

    for s_entry in profile.skills:
        if s_entry.name not in catalog.skills:
            raise SchemaError(f"Profile '{profile.name}' references missing skill '{s_entry.name}'")
        needed_skills[s_entry.name] = (s_entry.engine, True)

    return profile, catalog, resolved_agents, needed_skills


def compile_installed(
    library_root: Path,
    profile_name: str,
    target_repo: Path,
    *,
    global_install: bool = False,
    home_dir: Path | None = None,
    strict: bool = False,
    engines: Sequence[str] = ("claude",),
    include_dispatchers: bool = False,
) -> BuildReport:
    """Compile a profile to Installed targets (repo-scoped by default; `--global` for user home)."""
    target_repo = target_repo.resolve()
    resolved_home = (home_dir or Path.home()).resolve()
    engine_tuple = tuple(dict.fromkeys(engines))
    for eng in engine_tuple:
        if eng not in SUPPORTED_ENGINES:
            raise CompilerError(f"Unsupported engine '{eng}'. Expected one of {SUPPORTED_ENGINES}")

    profile, catalog, resolved_agents, needed_skills = _resolve_profile_items(library_root, profile_name)
    orch_dir = target_repo / ".orchestrator"
    orch_existed_at_build = orch_dir.exists()
    manifest_path = orch_dir / "manifest.json"

    prior_entries_by_path: dict[str, dict[str, Any]] = {}
    previously_managed: dict[str, str | None] = {}
    prior_created_dirs: list[str] = []
    prior_target_roots: dict[str, str] = {}
    if manifest_path.is_file():
        prior_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for f in prior_manifest.get("files", []):
            p_str = str(Path(f["path"]).resolve())
            prior_entries_by_path[p_str] = f
            previously_managed[p_str] = f.get("sha256")
        prior_created_dirs = list(prior_manifest.get("created_dirs", []))
        prior_target_roots = dict(prior_manifest.get("target_roots", {}))

    primary_root, _ = _engine_root(engine_tuple[0], target_repo, global_install, resolved_home)
    report = BuildReport(
        profile_name=profile.name,
        target_mode="installed",
        output_root=primary_root,
        is_global=global_install,
        engines=engine_tuple,
        manifest_path=manifest_path,
    )

    created_dirs: list[Path] = []
    manifest_files: list[dict[str, Any]] = []
    target_roots: dict[str, str] = {}
    exclude_patterns = list(DEFAULT_GIT_EXCLUDES)

    for engine in engine_tuple:
        eng_root, base_root = _engine_root(engine, target_repo, global_install, resolved_home)
        target_roots[engine] = str(eng_root.resolve())
        if not global_install and not eng_root.exists():
            eng_root.mkdir(parents=True, exist_ok=True)
            created_dirs.append(eng_root)

        # 1. Compile opt-in skills
        for skill_name, (_, is_freestanding) in sorted(needed_skills.items()):
            if not is_freestanding and not (profile.install_agents and engine in ("claude", "antigravity")):
                continue
            skill_spec = catalog.skills[skill_name]
            if engine == "claude":
                compiled_skill = map_claude_skill(skill_spec, strict=strict)
            elif engine == "antigravity":
                compiled_skill = map_antigravity_skill(skill_spec, strict=strict)
            else:
                compiled_skill = map_codex_skill(skill_spec, strict=strict)

            report.lossiness.extend(compiled_skill.lossiness)
            rel_src = str(skill_spec.source_path.relative_to(library_root))
            content, digest = render_frontmatter_markdown(
                compiled_skill.frontmatter, compiled_skill.body, rel_src
            )
            out_path = eng_root / "skills" / compiled_skill.compiled_name / "SKILL.md"
            _safe_write_managed(out_path, content, previously_managed, created_dirs, base_root)
            report.written_files.append(out_path)
            manifest_files.append(
                {
                    "path": str(out_path.resolve()),
                    "engine": engine,
                    "kind": "skill",
                    "canonical_name": skill_name,
                    "compiled_name": compiled_skill.compiled_name,
                    "freestanding": is_freestanding,
                    "disable_model_invocation": engine in ("claude", "antigravity"),
                    "sha256": compute_sha256(content),
                    "core_sha256": digest,
                    "source": rel_src,
                }
            )
            for rel_extra, extra_text in compiled_skill.extra_files.items():
                extra_path = eng_root / "skills" / compiled_skill.compiled_name / rel_extra
                _safe_write_managed(extra_path, extra_text, previously_managed, created_dirs, base_root)
                report.written_files.append(extra_path)
                manifest_files.append(
                    {
                        "path": str(extra_path.resolve()),
                        "engine": engine,
                        "kind": "skill-policy",
                        "canonical_name": skill_name,
                        "compiled_name": compiled_skill.compiled_name,
                        "sha256": compute_sha256(extra_text),
                        "source": rel_src,
                    }
                )

        # 2. Optional framework dispatcher entry points (skills/orch-*)
        if include_dispatchers and (library_root / "skills").is_dir():
            for disp_md in sorted((library_root / "skills").glob("orch-*/SKILL.md")):
                fm, body = parse_frontmatter_markdown(disp_md)
                d_name = fm["name"]
                rel_src = str(disp_md.relative_to(library_root))
                if engine == "codex":
                    d_fm = {"name": d_name, "description": fm["description"]}
                    extra_yaml = yaml.safe_dump(
                        {
                            "interface": {"display_name": d_name, "short_description": str(fm["description"])[:120]},
                            "policy": {"allow_implicit_invocation": False},
                        },
                        sort_keys=False,
                        allow_unicode=False,
                    )
                    extra_path = eng_root / "skills" / d_name / "agents" / "openai.yaml"
                    _safe_write_managed(extra_path, extra_yaml, previously_managed, created_dirs, base_root)
                    report.written_files.append(extra_path)
                    manifest_files.append(
                        {
                            "path": str(extra_path.resolve()),
                            "engine": engine,
                            "kind": "dispatcher-policy",
                            "canonical_name": d_name,
                            "compiled_name": d_name,
                            "sha256": compute_sha256(extra_yaml),
                            "source": rel_src,
                        }
                    )
                else:
                    d_fm = {
                        "name": d_name,
                        "description": fm["description"],
                        "disable-model-invocation": True,
                    }
                d_content, d_digest = render_frontmatter_markdown(d_fm, body, rel_src)
                d_out = eng_root / "skills" / d_name / "SKILL.md"
                _safe_write_managed(d_out, d_content, previously_managed, created_dirs, base_root)
                report.written_files.append(d_out)
                manifest_files.append(
                    {
                        "path": str(d_out.resolve()),
                        "engine": engine,
                        "kind": "dispatcher",
                        "canonical_name": d_name,
                        "compiled_name": d_name,
                        "freestanding": True,
                        "disable_model_invocation": engine in ("claude", "antigravity"),
                        "sha256": compute_sha256(d_content),
                        "core_sha256": d_digest,
                        "source": rel_src,
                    }
                )

        # 3. Compile agents ONLY when profile opts in (`install_agents: true`)
        if profile.install_agents:
            for _, agent_spec, composed_skills in resolved_agents:
                if engine == "codex":
                    notice = report_codex_agent_unsupported(agent_spec, strict=strict)
                    report.lossiness.append(notice)
                    continue
                if engine == "claude":
                    compiled_agent = map_claude_agent(agent_spec, composed_skills, strict=strict)
                else:
                    compiled_agent = map_antigravity_agent(agent_spec, composed_skills, strict=strict)

                report.lossiness.extend(compiled_agent.lossiness)
                rel_src = str(agent_spec.source_path.relative_to(library_root))
                content, digest = render_frontmatter_markdown(
                    compiled_agent.frontmatter, compiled_agent.body, rel_src
                )
                out_path = eng_root / "agents" / f"{compiled_agent.compiled_name}.md"
                _safe_write_managed(out_path, content, previously_managed, created_dirs, base_root)
                report.written_files.append(out_path)
                manifest_files.append(
                    {
                        "path": str(out_path.resolve()),
                        "engine": engine,
                        "kind": "agent",
                        "canonical_name": agent_spec.name,
                        "compiled_name": compiled_agent.compiled_name,
                        "preloaded_skills": [f"orch-{s}" for s in composed_skills],
                        "sha256": compute_sha256(content),
                        "core_sha256": digest,
                        "source": rel_src,
                    }
                )
        elif resolved_agents and engine == engine_tuple[0]:
            report.warnings.append(
                "install_agents is false: agents were not installed into agent directories "
                "(use Ephemeral build for runner seats or set install_agents: true in profile)."
            )

        if not global_install:
            rel_eng = str(eng_root.relative_to(target_repo))
            exclude_patterns.extend([f"{rel_eng}/skills/orch-*", f"{rel_eng}/agents/orch-*"])
            if eng_root in created_dirs:
                exclude_patterns.append(f"{rel_eng}/")

    git_excluded = add_managed_excludes(target_repo, exclude_patterns)

    if not orch_existed_at_build:
        orch_dir.mkdir(parents=True, exist_ok=True)
        if orch_dir not in created_dirs:
            created_dirs.append(orch_dir)
    else:
        orch_dir.mkdir(parents=True, exist_ok=True)

    all_created_dirs = list(
        dict.fromkeys([*prior_created_dirs, *[str(d.resolve()) for d in created_dirs]])
    )

    merged_files_by_path = dict(prior_entries_by_path)
    for entry in manifest_files:
        merged_files_by_path[entry["path"]] = entry
    merged_target_roots = {**prior_target_roots, **target_roots}
    merged_engines = list(dict.fromkeys([*prior_target_roots.keys(), *engine_tuple]))

    manifest_data = {
        "compiler_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "profile": profile.name,
        "install_agents": profile.install_agents,
        "is_global": global_install,
        "engines": merged_engines,
        "target_root": str(primary_root.resolve()),
        "target_roots": merged_target_roots,
        "repo_root": str(target_repo),
        "git_exclude_managed": git_excluded,
        "files": list(merged_files_by_path.values()),
        "created_dirs": all_created_dirs,
    }
    manifest_path.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")
    return report


def compile_ephemeral(
    library_root: Path,
    profile_name: str,
    output_dir: Path,
    *,
    strict: bool = False,
) -> BuildReport:
    """Compile a profile to Ephemeral runner bundles (`--agents` JSON + `--plugin-dir`)."""
    output_dir = output_dir.resolve()
    profile, catalog, resolved_agents, needed_skills = _resolve_profile_items(
        library_root, profile_name
    )

    report = BuildReport(
        profile_name=profile.name,
        target_mode="ephemeral",
        output_root=output_dir,
        is_global=False,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    plugin_dir = output_dir / "plugin"
    (plugin_dir / ".claude-plugin").mkdir(parents=True, exist_ok=True)

    agents_json: dict[str, Any] = {}
    all_skills_needed: dict[str, Any] = {}
    for s_name, (engine, _) in needed_skills.items():
        if engine == "claude":
            all_skills_needed[s_name] = catalog.skills[s_name]

    for entry, agent_spec, composed_skills in resolved_agents:
        if entry.engine != "claude":
            report.warnings.append(
                f"Agent '{agent_spec.name}' targets engine '{entry.engine}'; skipped in Claude ephemeral bundle"
            )
            continue
        compiled_agent = map_claude_agent(agent_spec, composed_skills, strict=strict)
        report.lossiness.extend(compiled_agent.lossiness)
        agents_json[compiled_agent.compiled_name] = compiled_agent.ephemeral_json

        rel_src = str(agent_spec.source_path.relative_to(library_root))
        agent_md, _ = render_frontmatter_markdown(
            compiled_agent.frontmatter, compiled_agent.body, rel_src
        )
        agent_path = plugin_dir / "agents" / f"{compiled_agent.compiled_name}.md"
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text(agent_md, encoding="utf-8")
        report.written_files.append(agent_path)

        for s_name in composed_skills:
            all_skills_needed[s_name] = catalog.skills[s_name]

    for s_name, skill_spec in sorted(all_skills_needed.items()):
        compiled_skill = map_claude_skill(skill_spec, strict=strict)
        report.lossiness.extend(compiled_skill.lossiness)
        rel_src = str(skill_spec.source_path.relative_to(library_root))
        skill_md, _ = render_frontmatter_markdown(
            compiled_skill.frontmatter, compiled_skill.body, rel_src
        )
        skill_path = plugin_dir / "skills" / compiled_skill.compiled_name / "SKILL.md"
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(skill_md, encoding="utf-8")
        report.written_files.append(skill_path)

    agents_json_path = output_dir / "claude-agents.json"
    agents_json_path.write_text(json.dumps(agents_json, indent=2) + "\n", encoding="utf-8")
    report.written_files.append(agents_json_path)

    plugin_manifest = {
        "name": f"orch-{profile.name}",
        "version": profile.version,
        "description": profile.description,
        "author": {"name": "multiagent-orchestration"},
        "license": "MIT",
    }
    plugin_json_path = plugin_dir / ".claude-plugin" / "plugin.json"
    plugin_json_path.write_text(json.dumps(plugin_manifest, indent=2) + "\n", encoding="utf-8")
    report.written_files.append(plugin_json_path)

    readme_path = plugin_dir / "README.md"
    readme_text = (
        f"# orch-{profile.name}\n\n"
        "This ephemeral runner bundle was compiled automatically by the multiagent-orchestration "
        "framework for isolated Claude Code execution using --plugin-dir and --bare without "
        "modifying repository customization directories or global user configuration paths. "
        "All generated agents, opt-in skills, and manifests remain safe to regenerate, validate, "
        "or delete at any time.\n"
    )
    readme_path.write_text(readme_text, encoding="utf-8")
    report.written_files.append(readme_path)

    return report
