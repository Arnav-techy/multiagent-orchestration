"""Safe, pinned, hook-stripping importer for upstream and local agent/skill bundles."""

from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Sequence
from urllib.parse import urlparse

import yaml

from orchestrator.schema import SchemaError, VALID_NAME_RE, parse_frontmatter_markdown


STRIPPED_EXECUTABLE_DIRS = (
    "hooks",
    "scripts",
    ".claude-plugin",
    ".codex-plugin",
    ".devin-plugin",
    ".qoder-plugin",
    ".opencode",
    ".windsurf",
    ".cursor",
    ".clinerules",
)


@dataclass
class ImportItemReport:
    """Result for a single imported skill or agent."""

    name: str
    kind: str
    target_path: Path
    status: str  # "imported" | "updated" | "unchanged" | "diff_pending"
    sha256: str
    diff: str = ""


@dataclass
class ImportReport:
    """Summary of an `orch import` operation."""

    source: str
    pinned_ref: str
    license_name: str
    stripped_items: list[str] = field(default_factory=list)
    items: list[ImportItemReport] = field(default_factory=list)


def _ensure_within_checkout(path: Path, checkout: Path) -> Path:
    resolved_checkout = checkout.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_checkout):
        raise SchemaError(f"Refusing to follow symlink outside checkout: {path}")
    return resolved


def _is_allowed_remote_source(source: str) -> bool:
    if source.startswith(("https://", "ssh://")):
        return bool(urlparse(source).netloc) and not any(ch.isspace() for ch in source)
    if source.startswith("git@"):
        return ":" in source and not any(ch.isspace() for ch in source)
    return False


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not VALID_NAME_RE.match(value):
        raise SchemaError(f"Invalid {label} {value!r}: must be lowercase kebab-case (2-63 chars)")
    return value


def _detect_license(root: Path) -> str:
    for candidate in ("LICENSE", "LICENSE.md", "LICENSE.txt"):
        fpath = root / candidate
        if fpath.is_symlink() or fpath.exists():
            _ensure_within_checkout(fpath, root)
        if fpath.is_file():
            head = fpath.read_text(encoding="utf-8", errors="replace")[:400]
            if "MIT License" in head:
                return "MIT"
            if "Apache License" in head:
                return "Apache-2.0"
            if "BSD" in head:
                return "BSD"
            return "CUSTOM"
    return "UNKNOWN"


def _resolve_source_checkout(source: str, ref: str | None = None) -> tuple[Path, str, bool]:
    """Return (checkout_dir, pinned_commit_hash, should_cleanup)."""
    if not source or not source.strip() or "\x00" in source:
        raise SchemaError(f"Invalid import source: {source!r}")
    if source.startswith("ext::"):
        raise SchemaError(f"Unsupported import source {source!r}: ext protocol is forbidden")

    src_path = Path(source).expanduser()
    if src_path.exists():
        resolved = src_path.resolve()
        if not resolved.is_dir():
            raise SchemaError(f"Local import source is not a directory: {source!r}")
        if (resolved / ".git").exists():
            commit = subprocess.check_output(
                ["git", "-C", str(resolved), "rev-parse", "HEAD"],
                text=True,
                timeout=30,
            ).strip()
            return resolved, commit, False
        return resolved, "local-unversioned", False

    if not _is_allowed_remote_source(source):
        raise SchemaError(
            f"Unsupported import source {source!r}: only https://, ssh://, git@, or existing local paths are allowed"
        )
    if ref is not None and (not ref or ref.startswith("-")):
        raise SchemaError(f"Invalid git ref: {ref!r}")

    tmp_dir = Path(tempfile.mkdtemp(prefix="orch-import-"))
    try:
        clone_cmd = ["git", "-c", "protocol.ext.allow=never", "clone", "--depth", "1"]
        if ref:
            clone_cmd.extend(["--branch", ref])
        clone_cmd.extend(["--", source, str(tmp_dir)])
        subprocess.run(clone_cmd, check=True, capture_output=True, text=True, timeout=120)
        commit = subprocess.check_output(
            ["git", "-C", str(tmp_dir), "rev-parse", "HEAD"],
            text=True,
            timeout=30,
        ).strip()
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return tmp_dir, commit, True


def _render_canonical_skill(
    *,
    name: str,
    description: str,
    body: str,
    source_label: str,
    pinned_ref: str,
    license_name: str,
    stripped: list[str],
) -> tuple[str, str]:
    body_clean = body.strip() + "\n"
    body_hash = hashlib.sha256(body_clean.encode("utf-8")).hexdigest()
    meta = {
        "name": name,
        "version": "0.1.0",
        "description": description.strip(),
        "disable_model_invocation": True,
        "status": "library",
        "origin": {
            "type": "upstream",
            "source": source_label,
            "pinned_ref": pinned_ref,
            "license": license_name,
            "sha256": body_hash,
            "stripped": list(stripped),
        },
    }
    yaml_text = yaml.safe_dump(meta, sort_keys=False, allow_unicode=False).strip()
    return f"---\n{yaml_text}\n---\n\n{body_clean}", body_hash


def import_skills_from_source(
    source: str,
    library_root: Path,
    *,
    skill_names: Sequence[str] | None = None,
    category: str = "imported",
    ref: str | None = None,
    allow_hooks: bool = False,
    update: bool = False,
    source_label: str | None = None,
) -> ImportReport:
    """Import skills safely from an upstream git repo or local directory.

    Strips executable hooks/scripts and always-on rules by default, pins commit + license + SHA-256,
    enforces `disable_model_invocation: true`, and computes unified diffs before overwriting.
    """
    if allow_hooks:
        raise SchemaError("Executable hooks/scripts cannot be compiled in Phases 1-3; omit --allow-hooks")
    _validate_identifier(category, "category")
    if skill_names:
        for s_name in skill_names:
            _validate_identifier(s_name, "skill name")

    checkout, pinned_ref, cleanup = _resolve_source_checkout(source, ref=ref)
    try:
        license_name = _detect_license(checkout)
        stripped: list[str] = []
        for s_dir in STRIPPED_EXECUTABLE_DIRS:
            if (checkout / s_dir).exists():
                stripped.append(s_dir)

        skills_root = checkout / "skills"
        _ensure_within_checkout(skills_root, checkout)
        if not skills_root.is_dir():
            raise SchemaError(f"{source}: expected 'skills/' directory inside upstream repo")

        available: dict[str, Path] = {}
        for entry in sorted(skills_root.iterdir()):
            skill_md = entry / "SKILL.md"
            if entry.is_symlink() or skill_md.is_symlink():
                _ensure_within_checkout(entry, checkout)
                _ensure_within_checkout(skill_md, checkout)
            if skill_md.is_file():
                available[entry.name] = skill_md

        selected = list(skill_names) if skill_names else sorted(available.keys())
        missing = [s for s in selected if s not in available]
        if missing:
            raise SchemaError(f"{source}: requested skill(s) not found: {missing}")
        for name in selected:
            _validate_identifier(name, "skill name")
            _ensure_within_checkout(available[name].parent, checkout)
            _ensure_within_checkout(available[name], checkout)

        report = ImportReport(
            source=source_label or source,
            pinned_ref=pinned_ref,
            license_name=license_name,
            stripped_items=stripped,
        )

        for name in selected:
            src_skill_md = available[name]
            fm, body = parse_frontmatter_markdown(src_skill_md)
            description = str(fm.get("description") or f"Imported skill {name}")
            rendered, digest = _render_canonical_skill(
                name=name,
                description=description,
                body=body,
                source_label=source_label or source,
                pinned_ref=pinned_ref,
                license_name=license_name,
                stripped=stripped,
            )

            dest_path = library_root / "library" / "skills" / category / name / "SKILL.md"
            if dest_path.is_file():
                existing = dest_path.read_text(encoding="utf-8")
                if existing == rendered:
                    report.items.append(
                        ImportItemReport(name=name, kind="skill", target_path=dest_path, status="unchanged", sha256=digest)
                    )
                    continue
                diff_text = "".join(
                    difflib.unified_diff(
                        existing.splitlines(keepends=True),
                        rendered.splitlines(keepends=True),
                        fromfile=f"existing/{name}/SKILL.md",
                        tofile=f"incoming/{name}/SKILL.md",
                    )
                )
                if not update:
                    report.items.append(
                        ImportItemReport(
                            name=name,
                            kind="skill",
                            target_path=dest_path,
                            status="diff_pending",
                            sha256=digest,
                            diff=diff_text,
                        )
                    )
                    continue
                dest_path.write_text(rendered, encoding="utf-8")
                report.items.append(
                    ImportItemReport(
                        name=name,
                        kind="skill",
                        target_path=dest_path,
                        status="updated",
                        sha256=digest,
                        diff=diff_text,
                    )
                )
            else:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                dest_path.write_text(rendered, encoding="utf-8")
                report.items.append(
                    ImportItemReport(name=name, kind="skill", target_path=dest_path, status="imported", sha256=digest)
                )

        return report
    finally:
        if cleanup and checkout.exists():
            shutil.rmtree(checkout, ignore_errors=True)
