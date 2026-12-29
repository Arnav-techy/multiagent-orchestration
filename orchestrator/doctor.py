"""Static checks, manifest integrity, multi-engine opt-in guarantees, and CLI drift detection."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
from typing import Callable

import yaml

from orchestrator.compiler import verify_marker_integrity
from orchestrator.antigravity_plugin import default_plugin_dir
from orchestrator.discovery import discover_library
from orchestrator.git_exclude import find_git_dir, read_managed_excludes
from orchestrator.profiles import load_profile
from runner.adapters.antigravity_cli import find_agy_binary
from orchestrator.schema import SchemaError, parse_frontmatter_markdown


REQUIRED_CLAUDE_FLAGS = (
    "-p",
    "--print",
    "--output-format",
    "--resume",
    "--tools",
    "--allowedTools",
    "--disallowedTools",
    "--permission-mode",
    "--permission-prompts",
    "--bare",
    "--strict-mcp-config",
    "--restricted",
    "--agents",
    "--plugin-dir",
    "--max-budget-usd",
    "--json-schema",
)


@dataclass(frozen=True)
class DoctorCheck:
    """Single diagnostic assertion result."""

    name: str
    status: str  # "PASS" | "WARN" | "FAIL"
    detail: str


@dataclass
class DoctorReport:
    """Aggregated doctor diagnostics."""

    checks: list[DoctorCheck] = field(default_factory=list)
    claude_version: str | None = None

    @property
    def passed(self) -> bool:
        return not any(c.status == "FAIL" for c in self.checks)


CommandRunner = Callable[[list[str]], tuple[int, str, str]]


def _default_runner(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def find_claude_binary() -> Path | None:
    """Locate the `claude` CLI binary on PATH or standard user bin directory."""
    found = shutil.which("claude")
    if found:
        return Path(found)
    candidate = Path.home() / ".local" / "bin" / "claude"
    if candidate.exists():
        return candidate
    return None


def check_claude_cli_contract(
    *,
    claude_bin: Path | None = None,
    runner: CommandRunner | None = None,
    require_cli: bool = False,
    baseline_path: Path | None = None,
    record_baseline: bool = False,
) -> tuple[list[DoctorCheck], str | None]:
    """Verify installed Claude CLI version and presence of required flags in `--help`."""
    checks: list[DoctorCheck] = []
    run_cmd = runner or _default_runner
    resolved_bin = claude_bin or find_claude_binary()

    if resolved_bin is None:
        status = "FAIL" if require_cli else "WARN"
        checks.append(
            DoctorCheck(
                name="claude-cli-binary",
                status=status,
                detail="claude CLI not found on PATH or ~/.local/bin/claude",
            )
        )
        return checks, None

    try:
        rc_ver, out_ver, err_ver = run_cmd([str(resolved_bin), "--version"])
        rc_help, out_help, err_help = run_cmd([str(resolved_bin), "--help"])
    except OSError as exc:
        status = "FAIL" if require_cli else "WARN"
        checks.append(
            DoctorCheck(
                name="claude-cli-access",
                status=status,
                detail=f"Cannot execute {resolved_bin} (likely sandboxed): {exc}",
            )
        )
        return checks, None

    if rc_ver != 0 or rc_help != 0:
        status = "FAIL" if require_cli else "WARN"
        checks.append(
            DoctorCheck(
                name="claude-cli-access",
                status=status,
                detail=f"CLI exited non-zero: {err_ver.strip() or err_help.strip()}",
            )
        )
        return checks, None

    version_str = out_ver.strip().splitlines()[0] if out_ver.strip() else "unknown"
    missing_flags = [flag for flag in REQUIRED_CLAUDE_FLAGS if flag not in out_help]

    if missing_flags:
        checks.append(
            DoctorCheck(
                name="claude-cli-contract",
                status="FAIL",
                detail=f"Missing required CLI flags in {version_str}: {missing_flags}",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="claude-cli-contract",
                status="PASS",
                detail=f"Verified {len(REQUIRED_CLAUDE_FLAGS)} flags on {version_str}",
            )
        )

    if baseline_path is not None and baseline_path.is_file():
        prior = json.loads(baseline_path.read_text(encoding="utf-8"))
        prior_ver = prior.get("claude_version")
        if prior_ver and prior_ver != version_str:
            checks.append(
                DoctorCheck(
                    name="claude-cli-drift",
                    status="WARN",
                    detail=f"Claude CLI changed from {prior_ver} to {version_str}",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="claude-cli-drift",
                    status="PASS",
                    detail=f"Matches recorded CLI version {version_str}",
                )
            )

    if record_baseline and baseline_path is not None:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(
            json.dumps(
                {
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                    "claude_version": version_str,
                    "required_flags": list(REQUIRED_CLAUDE_FLAGS),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    return checks, version_str


def _check_codex_policy(skill_md: Path) -> bool:
    policy_path = skill_md.parent / "agents" / "openai.yaml"
    if not policy_path.is_file():
        return False
    try:
        parsed = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return False
    return isinstance(parsed, dict) and parsed.get("policy", {}).get("allow_implicit_invocation") is False


def run_doctor(
    library_root: Path,
    target_repo: Path,
    *,
    claude_bin: Path | None = None,
    runner: CommandRunner | None = None,
    require_cli: bool = False,
    record_baseline: bool = False,
    global_home: Path | None = None,
) -> DoctorReport:
    """Run static schema, multi-engine opt-in, drift, git-clean, and CLI contract checks."""
    report = DoctorReport()
    target_repo = target_repo.resolve()

    catalog = discover_library(library_root, include_examples=True)
    if catalog.errors:
        report.checks.append(DoctorCheck(name="library-schema", status="FAIL", detail="; ".join(catalog.errors)))
    else:
        report.checks.append(
            DoctorCheck(
                name="library-schema",
                status="PASS",
                detail=f"Validated {len(catalog.agents)} agents, {len(catalog.skills)} skills, {len(catalog.profiles)} profiles",
            )
        )

    manifest_path = target_repo / ".orchestrator" / "manifest.json"
    if not manifest_path.is_file():
        report.checks.append(
            DoctorCheck(
                name="manifest",
                status="WARN",
                detail=f"No build manifest at {manifest_path}; skipping installed target checks",
            )
        )
    else:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        target_roots: dict[str, str] = manifest.get("target_roots") or {
            "claude": manifest["target_root"]
        }
        install_agents_allowed = bool(manifest.get("install_agents", False))

        profile_name = manifest.get("profile")
        if profile_name:
            try:
                profile = load_profile(library_root, profile_name)
                install_agents_allowed = profile.install_agents
            except SchemaError as exc:
                report.checks.append(DoctorCheck(name="active-profile", status="FAIL", detail=str(exc)))

        drifted: list[str] = []
        missing_disable: list[str] = []
        for entry in manifest.get("files", []):
            fpath = Path(entry["path"])
            if not fpath.is_file():
                drifted.append(f"missing:{fpath.name}")
                continue
            text = fpath.read_text(encoding="utf-8")
            if entry.get("kind") in ("skill", "agent", "dispatcher"):
                ok_marker, _, _ = verify_marker_integrity(text)
                if not ok_marker:
                    drifted.append(f"modified:{fpath.name}")

            if entry.get("kind") in ("skill", "dispatcher") and entry.get("freestanding", True):
                eng = entry.get("engine", "claude")
                if eng == "codex":
                    if not _check_codex_policy(fpath):
                        missing_disable.append(f"codex:{fpath.parent.name}")
                else:
                    try:
                        fm, _ = parse_frontmatter_markdown(fpath)
                    except SchemaError:
                        missing_disable.append(fpath.name)
                        continue
                    if fm.get("disable-model-invocation") is not True:
                        missing_disable.append(f"{eng}:{fpath.parent.name}")

        report.checks.append(
            DoctorCheck(
                name="manifest-drift",
                status="WARN" if drifted else "PASS",
                detail="No file drift" if not drifted else f"Drifted/missing files: {drifted}",
            )
        )
        report.checks.append(
            DoctorCheck(
                name="opt-in-skills-static",
                status="FAIL" if missing_disable else "PASS",
                detail=(
                    "All free-standing compiled skills enforce manual invocation"
                    if not missing_disable
                    else f"Skills missing disable-auto flag -> {missing_disable}"
                ),
            )
        )

        # Check all engine skill dirs for leaked/auto-invocable skills
        leaked: list[str] = []
        for eng, root_str in target_roots.items():
            skills_dir = Path(root_str) / "skills"
            if not skills_dir.is_dir():
                continue
            for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
                folder_name = skill_md.parent.name
                if folder_name in catalog.skills and not folder_name.startswith("orch-"):
                    leaked.append(f"{eng}:{folder_name}")
                if folder_name.startswith("orch-"):
                    if eng == "codex":
                        if not _check_codex_policy(skill_md):
                            leaked.append(f"codex:{folder_name}(implicit-enabled)")
                    else:
                        try:
                            fm, _ = parse_frontmatter_markdown(skill_md)
                            if fm.get("disable-model-invocation") is not True:
                                leaked.append(f"{eng}:{folder_name}(auto-invocable)")
                        except SchemaError:
                            leaked.append(f"{eng}:{folder_name}(invalid-frontmatter)")

        report.checks.append(
            DoctorCheck(
                name="skill-auto-discovery-isolation",
                status="FAIL" if leaked else "PASS",
                detail=(
                    "No library skills leaked without manual-only guards"
                    if not leaked
                    else f"Leaked or auto-invocable skills found: {leaked}"
                ),
            )
        )

        # Check installed agents across engines
        agent_dirs: list[tuple[str, Path]] = []
        for eng, root_str in target_roots.items():
            if eng in ("claude", "antigravity"):
                agent_dirs.append((eng, Path(root_str) / "agents"))
        if global_home is not None:
            global_agents_dir = global_home.resolve() / ".claude" / "agents"
            if ("claude", global_agents_dir) not in agent_dirs:
                agent_dirs.append(("claude", global_agents_dir))

        unexpected_agents: list[str] = []
        invalid_agents: list[str] = []
        checked_agents = 0
        for _, adir in agent_dirs:
            if not adir.is_dir():
                continue
            for agent_md in sorted(adir.glob("orch-*.md")):
                checked_agents += 1
                if not install_agents_allowed:
                    unexpected_agents.append(str(agent_md))
                    continue
                try:
                    fm, _ = parse_frontmatter_markdown(agent_md)
                    if not fm.get("name") or not fm.get("description") or "tools" not in fm:
                        invalid_agents.append(agent_md.name)
                except SchemaError:
                    invalid_agents.append(agent_md.name)

        if unexpected_agents:
            report.checks.append(
                DoctorCheck(
                    name="agent-opt-in-policy",
                    status="FAIL",
                    detail=f"Installed orch-* agents exist while install_agents=false: {unexpected_agents}",
                )
            )
        elif invalid_agents:
            report.checks.append(
                DoctorCheck(
                    name="agent-opt-in-policy",
                    status="FAIL",
                    detail=f"Invalid compiled agent frontmatter: {invalid_agents}",
                )
            )
        else:
            report.checks.append(
                DoctorCheck(
                    name="agent-opt-in-policy",
                    status="PASS",
                    detail=f"Checked {checked_agents} installed orch-* agent(s); matches install_agents={install_agents_allowed}",
                )
            )

        if find_git_dir(target_repo) is not None and not manifest.get("is_global", False):
            excludes = read_managed_excludes(target_repo)
            has_orch = ".orchestrator/" in excludes
            report.checks.append(
                DoctorCheck(
                    name="git-exclude-clean",
                    status="PASS" if has_orch else "FAIL",
                    detail=(
                        "Managed .git/info/exclude rules active"
                        if has_orch
                        else "Missing .orchestrator/ in managed .git/info/exclude block"
                    ),
                )
            )

    baseline_path = target_repo / ".orchestrator" / "doctor-baseline.json"
    cli_checks, claude_ver = check_claude_cli_contract(
        claude_bin=claude_bin,
        runner=runner,
        require_cli=require_cli,
        baseline_path=baseline_path,
        record_baseline=record_baseline,
    )
    report.checks.extend(cli_checks)
    agy_bin = find_agy_binary()
    report.checks.append(
        DoctorCheck(
            name="antigravity-cli",
            status="PASS" if agy_bin else "WARN",
            detail=str(agy_bin) if agy_bin else "agy not found on PATH or at ~/.gemini/bin/agy",
        )
    )
    plugin_dir = (global_home / ".gemini/config/plugins/orch-team") if global_home else default_plugin_dir()
    installed = len(list((plugin_dir / "agents").glob("*.md")))
    report.checks.append(
        DoctorCheck(
            name="antigravity-plugin",
            status="PASS" if installed else "WARN",
            detail=f"{installed} subagent(s) in {plugin_dir}" if installed else "Not installed; run `agentmaxxing antigravity install`",
        )
    )
    from runner.sandbox import sandbox_problem

    problem = sandbox_problem()
    report.checks.append(
        DoctorCheck(
            name="sandbox",
            status="WARN" if problem else "PASS",
            detail=problem if problem else "bubblewrap sandbox available",
        )
    )
    report.claude_version = claude_ver
    return report
