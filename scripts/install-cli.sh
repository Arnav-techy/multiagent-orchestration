#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${HOME}/.local/bin"
CLI_BIN="${BIN_DIR}/agentmaxxing"
AGY_CFG="${HOME}/.gemini/config"
SKILLS_JSON="${AGY_CFG}/skills.json"
MODE="${1:-}"

if [[ "${MODE}" == "--uninstall-antigravity-dispatchers" ]]; then
  if [[ -x "${CLI_BIN}" ]]; then
    "${CLI_BIN}" antigravity uninstall
  elif [[ -x "${BIN_DIR}/orch" ]]; then
    "${BIN_DIR}/orch" antigravity uninstall
  fi
  if [[ -f "${SKILLS_JSON}" ]]; then
    python3 - "${SKILLS_JSON}" "${REPO_ROOT}/skills" <<'PYEOF'
import json, sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
skills_dir = sys.argv[2]
data = json.loads(cfg_path.read_text(encoding="utf-8"))
entries = [e for e in data.get("entries", []) if not (isinstance(e, dict) and e.get("path") == skills_dir)]
if entries:
    data["entries"] = entries
    cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
else:
    data.pop("entries", None)
    if data:
        cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    else:
        cfg_path.unlink()
print(f"Removed {skills_dir} from {cfg_path}")
PYEOF
  fi
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 (>= 3.11) is required." >&2
  exit 1
fi
if ! python3 -P -c '' 2>/dev/null; then
  echo "python3 >= 3.11 with -P support is required." >&2
  exit 1
fi
if ! python3 -P -c 'import yaml' 2>/dev/null; then
  echo "PyYAML is required: install python-yaml (or pip install PyYAML)" >&2
  exit 1
fi

if [[ -L "${CLI_BIN}" || ( -e "${CLI_BIN}" && ! -f "${CLI_BIN}" ) ]]; then
  echo "Refusing to overwrite non-regular file or symlink at ${CLI_BIN}" >&2
  exit 1
fi
if [[ -f "${CLI_BIN}" ]]; then
  existing_bin="$(<"${CLI_BIN}")"
  if [[ "${existing_bin}" != *"ORCH_LIBRARY="* || "${existing_bin}" != *"-m orchestrator.cli"* ]]; then
    echo "Refusing to overwrite unrelated file at ${CLI_BIN}" >&2
    exit 1
  fi
fi

mkdir -p "${BIN_DIR}"

cat > "${CLI_BIN}" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export ORCH_LIBRARY="\${ORCH_LIBRARY:-${REPO_ROOT}}"
clean_pp=""
if [[ -n "\${PYTHONPATH:-}" ]]; then
  IFS=':' read -r -a _pp_parts <<< "\${PYTHONPATH}"
  for _p in "\${_pp_parts[@]}"; do
    if [[ -n "\${_p}" ]]; then
      clean_pp="\${clean_pp:+\${clean_pp}:}\${_p}"
    fi
  done
fi
export PYTHONPATH="${REPO_ROOT}\${clean_pp:+:\${clean_pp}}"
exec python3 -P -m orchestrator.cli "\$@"
EOF

chmod +x "${CLI_BIN}"
echo "Installed agentmaxxing CLI at ${CLI_BIN} (library=${REPO_ROOT})"

LEGACY_BIN="${BIN_DIR}/orch"
if [[ -f "${LEGACY_BIN}" && ! -L "${LEGACY_BIN}" ]]; then
  existing_legacy="$(<"${LEGACY_BIN}")"
  if [[ "${existing_legacy}" == *"ORCH_LIBRARY="* && "${existing_legacy}" == *"-m orchestrator.cli"* ]]; then
    cat > "${LEGACY_BIN}" <<EOF
#!/usr/bin/env bash
exec "${CLI_BIN}" "\$@"
EOF
    chmod +x "${LEGACY_BIN}"
    echo "Replaced legacy ${LEGACY_BIN} with a wrapper that execs ${CLI_BIN}"
  fi
fi

missing_sandbox=""
for tool in bwrap dbus-daemon gnome-keyring-daemon; do
  if ! command -v "${tool}" >/dev/null 2>&1; then
    missing_sandbox="${missing_sandbox:+${missing_sandbox}, }${tool}"
  fi
done
if [[ -n "${missing_sandbox}" ]]; then
  echo "Notice: missing sandbox dependency (${missing_sandbox}). Agents that edit files refuse to run without the sandbox." >&2
fi

if [[ "${MODE}" == "--global-antigravity-dispatchers" ]]; then
  mkdir -p "${AGY_CFG}"
  python3 - "${SKILLS_JSON}" "${REPO_ROOT}/skills" <<'PYEOF'
import json, sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
skills_dir = sys.argv[2]
data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
entries = data.setdefault("entries", [])
if not any(isinstance(e, dict) and e.get("path") == skills_dir for e in entries):
    entries.append({"path": skills_dir})
cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
print(f"Registered framework /orch-* dispatchers in {cfg_path}")
PYEOF
  "${CLI_BIN}" antigravity install
fi
