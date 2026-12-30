"""Clean, drift-checked uninstall for managed files and repository scaffolding."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil

from orchestrator.compiler import compute_sha256, verify_marker_integrity
from orchestrator.git_exclude import remove_managed_excludes
from orchestrator.init_repo import DEFAULT_ORCHIGNORE


@dataclass
class UninstallReport:
    """Summary of removed, skipped, and restored artifacts."""

    removed_files: list[Path] = field(default_factory=list)
    skipped_modified: list[Path] = field(default_factory=list)
    removed_dirs: list[Path] = field(default_factory=list)
    restored_git_exclude: bool = False


def uninstall_repo(
    target_repo: Path,
    *,
    force: bool = False,
) -> UninstallReport:
    """Remove only orch-managed unmodified artifacts and restore repo state cleanly.

    Refuses to delete generated files whose content was edited by the user unless `force=True`.
    Leaves all unmanaged files (e.g., `~/.claude/skills/synced/`) completely untouched.
    """
    target_repo = target_repo.resolve()
    orch_dir = target_repo / ".orchestrator"
    manifest_path = orch_dir / "manifest.json"
    init_state_path = orch_dir / "init-state.json"

    report = UninstallReport()
    dirs_to_prune: list[Path] = []

    is_global = False
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        is_global = bool(manifest.get("is_global", False))
        for entry in manifest.get("files", []):
            fpath = Path(entry["path"])
            if fpath.is_symlink() or (not is_global and not fpath.resolve().is_relative_to(target_repo)):
                report.skipped_modified.append(fpath)
                continue
            if not fpath.is_file():
                continue
            text = fpath.read_text(encoding="utf-8")
            expected_file_hash = entry.get("sha256")
            matches_manifest = compute_sha256(text) == expected_file_hash
            is_yaml_policy = entry.get("kind") in ("skill-policy", "dispatcher-policy")
            if is_yaml_policy:
                unmodified = matches_manifest
            else:
                unmodified_marker, _, _ = verify_marker_integrity(text)
                unmodified = unmodified_marker and matches_manifest

            if not force and not unmodified:
                report.skipped_modified.append(fpath)
                continue

            fpath.unlink()
            report.removed_files.append(fpath)
            dirs_to_prune.append(fpath.parent)
            if is_yaml_policy:
                dirs_to_prune.append(fpath.parent.parent)

        for d_str in manifest.get("created_dirs", []):
            cand_dir = Path(d_str)
            if not cand_dir.is_symlink() and (is_global or cand_dir.resolve().is_relative_to(target_repo)):
                dirs_to_prune.append(cand_dir)

        if not report.skipped_modified:
            manifest_path.unlink()
            report.removed_files.append(manifest_path)

    ephemeral_dir = orch_dir / "ephemeral"
    if ephemeral_dir.is_dir() and not report.skipped_modified:
        shutil.rmtree(ephemeral_dir)

    baseline_path = orch_dir / "doctor-baseline.json"
    if baseline_path.is_file() and not report.skipped_modified:
        baseline_path.unlink()
        report.removed_files.append(baseline_path)

    if init_state_path.is_file() and not report.skipped_modified:
        init_state = json.loads(init_state_path.read_text(encoding="utf-8"))
        file_hashes = init_state.get("created_file_hashes", {})
        for rel_file in init_state.get("created_files", []):
            fpath = target_repo / rel_file
            if not fpath.is_file():
                continue
            expected_hash = file_hashes.get(rel_file)
            if expected_hash is None and rel_file == ".orchignore":
                expected_hash = compute_sha256(DEFAULT_ORCHIGNORE)
            if not force and expected_hash is not None:
                try:
                    actual_hash = compute_sha256(fpath.read_text(encoding="utf-8"))
                except UnicodeDecodeError:
                    report.skipped_modified.append(fpath)
                    continue
                if actual_hash != expected_hash:
                    report.skipped_modified.append(fpath)
                    continue
            fpath.unlink()
            report.removed_files.append(fpath)
        if not report.skipped_modified:
            for rel_dir in init_state.get("created_dirs", []):
                dirs_to_prune.append(target_repo / rel_dir)
            init_state_path.unlink()
            report.removed_files.append(init_state_path)

    if not report.skipped_modified:
        report.restored_git_exclude = remove_managed_excludes(target_repo)

    # Prune managed directories deepest-first only if empty
    unique_dirs = sorted(
        {d.resolve() for d in dirs_to_prune},
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for d in unique_dirs:
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
            report.removed_dirs.append(d)

    if orch_dir.is_dir() and not any(orch_dir.iterdir()):
        orch_dir.rmdir()
        report.removed_dirs.append(orch_dir)

    return report
