#!/usr/bin/env bash
# Install or remove the canonical Hermes memory provider (vendored, engine-backed).
#
#   ./install.sh [--dry-run] [--yes] [--venv DIR | --python PATH] [--hermes-home DIR] [--db-path PATH] [--no-crons]
#   ./install.sh --uninstall [--purge] [--yes] [--venv DIR | --python PATH] [--hermes-home DIR]
#
# What it does, in order:
#   1. resolve the Hermes venv (works for pip-less and root-owned venvs)
#   2. install the vendored provider + the pinned engine with uv
#   3. install $HERMES_HOME/plugins/mnemosyne as a symlink or verified copy
#   4. set memory.provider=mnemosyne via `hermes config set` (never a blind
#      rewrite of config.yaml)
#   5. verify: engine importable, provider importable, exactly one registration
#   6. run `hermes mnemosyne doctor --no-fix` before the install is committed;
#      a doctor failure rolls back to the previous provider and config
#   7. install the MCP wrapper next to the `mnemosyne` console script, so MCP
#      clients get the patched engine and the measured recall flags
#   8. register the scheduled jobs (maintenance, update check and doctor check), unless
#      --no-crons; a missing Hermes cron warns loudly instead of failing
#      the install, because memory must work even where no scheduler exists
#
# Nothing here creates or opens the memory database. The resolved DB path is
# printed up front so you can check it before anything is written.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROVIDER_SRC="$ROOT/integrations/hermes-provider"
PROVIDER_PKG="$PROVIDER_SRC/hermes_memory_provider"
ENGINE_PIN='mnemosyne-memory[embeddings]>=3.15.1,<3.16'

DRY_RUN=false
ASSUME_YES=false
UNINSTALL=false
PURGE=false
COPY_MODE=false
NO_CRONS=false
MCP_WRAPPER_SRC="$ROOT/scripts/mcp-wrapper/mnemosyne-mcp-wrapper"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
VENV="${HERMES_VENV:-}"
PY_OVERRIDE=""
DB_PATH="${MNEMOSYNE_DB_PATH:-}"
HERMES_CLI=""
HERMES_PM=false

usage() {
  cat <<'EOF'
Install or remove the canonical Hermes memory provider (vendored, engine-backed).

  ./install.sh [--dry-run] [--yes] [--copy] [--venv DIR | --python PATH]
               [--hermes-home DIR] [--db-path PATH] [--no-crons]
  ./install.sh --uninstall [--purge] [--yes] [--venv DIR | --python PATH] [--hermes-home DIR]

Install, in order:
  1. resolve the Hermes venv (works for pip-less and root-owned venvs)
  2. install the vendored provider + the pinned engine with uv
  3. install $HERMES_HOME/plugins/mnemosyne as a symlink or verified copy
  4. set memory.provider=mnemosyne via `hermes config set` (never a blind
     rewrite of config.yaml)
  5. verify: engine importable, provider importable, exactly one registration
  6. run `hermes mnemosyne doctor --no-fix` before the install is committed
  7. install the MCP wrapper next to the `mnemosyne` console script
  8. register the scheduled jobs (maintenance, update check and doctor check)

Nothing here creates or opens the memory database. The resolved DB path is
printed up front so you can check it before anything is written.

Uninstall removes the plugin link/copy and provider package. Memory is kept
unless --purge is also given, which drops the engine package and the
$HERMES_HOME/mnemosyne data directory as well.

Options:
  --dry-run            print the plan; write nothing
  --yes                skip the confirmation prompt (required when not a TTY)
  --uninstall          remove the provider instead of installing it
  --purge              with --uninstall: also remove the engine and the data dir
  --copy               force a copy instead of a directory symlink. Useful on
                       Windows without Developer Mode; doctor verifies all package files
  --venv DIR           Hermes virtualenv (default: autodetect)
  --python PATH        the Hermes venv's python, when you know it exactly
  --hermes-home DIR    Hermes home (default: $HERMES_HOME or ~/.hermes)
  --db-path PATH       memory database path to report (default: env/MNEMOSYNE)
  --no-crons           skip step 8: do not register the scheduled jobs
                       (backup, consolidation, update check). Re-run
                       scripts/maintenance/install-crons.sh to add them later.
                       The MCP wrapper directory can be overridden with
                       MNEMOSYNE_MCP_WRAPPER_DIR when the MCP server runs
                       from a separate venv than the Hermes one.
EOF
}

need_value() {
  # An option that takes a value: refuse a bare flag instead of tripping
  # over `set -u` with an unbound $2 and an unclear message.
  [[ $# -ge 2 ]] || {
    printf 'Missing value for %s\n' "$1" >&2
    usage >&2
    exit 2
  }
}

while [[ $# -gt 0 ]]; do
  case "$1" in
  --dry-run)
    DRY_RUN=true
    shift
    ;;
  --yes | -y)
    ASSUME_YES=true
    shift
    ;;
  --uninstall)
    UNINSTALL=true
    shift
    ;;
  --purge)
    PURGE=true
    shift
    ;;
  --copy)
    COPY_MODE=true
    shift
    ;;
  --no-crons)
    NO_CRONS=true
    shift
    ;;
  --venv)
    need_value "$@"
    VENV="$2"
    shift 2
    ;;
  --python)
    need_value "$@"
    PY_OVERRIDE="$2"
    shift 2
    ;;
  --hermes-home)
    need_value "$@"
    HERMES_HOME="$2"
    shift 2
    ;;
  --db-path)
    need_value "$@"
    DB_PATH="$2"
    shift 2
    ;;
  --help | -h)
    usage
    exit 0
    ;;
  *)
    printf 'Unknown option: %s\n' "$1" >&2
    usage >&2
    exit 2
    ;;
  esac
done
export HERMES_HOME

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}
note() { printf '  %s\n' "$*"; }

# True when a process holding a lock is still running. MSYS/MinGW `kill` only
# knows emulated PIDs, and a separately launched bash is a different MSYS
# instance, so fall back to the process table: column 1 is the emulated PID and
# column 4 is the native Windows PID. A recycled PID fails closed (the installer
# refuses and names the lock) rather than overwriting a live owner.
pid_is_alive() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  if kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  ps -W 2>/dev/null | awk -v p="$pid" '$1 == p || $4 == p { found = 1 } END { exit !found }'
}

release_installer_lock() {
  if [[ -n "${INSTALL_LOCK:-}" && "$(cat "$INSTALL_LOCK/pid" 2>/dev/null || true)" == "$$" ]]; then
    rm -f "$INSTALL_LOCK/pid"
    rmdir "$INSTALL_LOCK" 2>/dev/null || true
  fi
}

acquire_installer_lock() {
  INSTALL_LOCK="$HERMES_HOME/.mnemosyne-installer.lock"
  mkdir -p "$HERMES_HOME"
  for _ in 1 2 3; do
    if mkdir "$INSTALL_LOCK" 2>/dev/null; then
      printf '%s\n' "$$" >"$INSTALL_LOCK/pid" 2>/dev/null || true
      if [[ "$(cat "$INSTALL_LOCK/pid" 2>/dev/null || true)" == "$$" ]]; then
        trap release_installer_lock EXIT
        return 0
      fi
      continue
    fi
    INSTALL_OWNER="$(cat "$INSTALL_LOCK/pid" 2>/dev/null || true)"
    if pid_is_alive "$INSTALL_OWNER"; then
      fail "another Mnemosyne installer is running (pid $INSTALL_OWNER, lock: $INSTALL_LOCK)"
    fi
    rm -f "$INSTALL_LOCK/pid" 2>/dev/null || true
    rmdir "$INSTALL_LOCK" 2>/dev/null || true
  done
  fail "could not acquire installer lock $INSTALL_LOCK"
}

PLUGIN_LINK="$HERMES_HOME/plugins/mnemosyne"
CONFIG_FILE="$HERMES_HOME/config.yaml"

# --- MCP wrapper + scheduled jobs (steps 7-8) --------------------------------
# The engine MCP server (`mnemosyne mcp`) reads its environment from the
# process that launches it. The shipped wrapper
# (scripts/mcp-wrapper/mnemosyne-mcp-wrapper) is what puts the patched
# engine and the measured recall flags on that process. It is installed
# next to the `mnemosyne` console script the engine install just placed,
# so any MCP client launching the wrapper gets the patched engine.
# MNEMOSYNE_MCP_WRAPPER_DIR overrides the target directory for hosts
# whose MCP server runs from a separate venv than the Hermes one
# (for example TrueNAS, where the MCP venv is /opt/data/mnemosyne-venv).
# A missing wrapper source (a partial checkout) or a missing console
# script only warns: the provider itself is installed either way, and the
# note names the exact manual copy.
mcp_wrapper_target_dir() {
  if [[ -n "${MNEMOSYNE_MCP_WRAPPER_DIR:-}" ]]; then
    printf '%s' "$MNEMOSYNE_MCP_WRAPPER_DIR"
    return 0
  fi
  local candidate
  for candidate in "$VENV/bin" "$VENV/Scripts"; do
    if [[ -x "$candidate/mnemosyne" || -x "$candidate/mnemosyne.exe" ]]; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  printf ''
}

install_mcp_wrapper() {
  local target_dir target tmp
  if [[ ! -f "$MCP_WRAPPER_SRC" ]]; then
    note "NOTE: MCP wrapper source missing at $MCP_WRAPPER_SRC; skipping wrapper install."
    note "      Copy scripts/mcp-wrapper/mnemosyne-mcp-wrapper next to the 'mnemosyne' binary yourself."
    WRAPPER_STATUS="skipped (wrapper source missing)"
    return 0
  fi
  target_dir="$(mcp_wrapper_target_dir)"
  if [[ -z "$target_dir" ]]; then
    note "NOTE: no 'mnemosyne' console script found in $VENV; skipping wrapper install."
    note "      Copy $MCP_WRAPPER_SRC next to the 'mnemosyne' binary your MCP server launches, then restart it."
    note "      Or set MNEMOSYNE_MCP_WRAPPER_DIR to that binary's directory and re-run this installer."
    WRAPPER_STATUS="skipped (no mnemosyne console script found)"
    return 0
  fi
  target="$target_dir/mnemosyne-mcp-wrapper"
  if [[ -f "$target" ]] && cmp -s "$MCP_WRAPPER_SRC" "$target"; then
    note "MCP wrapper already current at $target"
    WRAPPER_STATUS="already current at $target"
    return 0
  fi
  # Gate the engine the MCP process will actually import, when the gate is
  # shipped in this checkout — checked against the wrapper source BEFORE
  # anything is copied, so a mismatch fails the install with nothing left
  # behind. A wrapper pointing at an unpatched engine is worse than no wrapper.
  if [[ -f "$ROOT/scripts/check_mcp_engine.py" ]]; then
    if ! "$VENV_PY" "$ROOT/scripts/check_mcp_engine.py" --python "$VENV_PY" --wrapper "$MCP_WRAPPER_SRC"; then
      fail "MCP engine gate failed for $target_dir; see scripts/check_mcp_engine.py"
    fi
  fi
  mkdir -p "$target_dir"
  tmp="$target.tmp.$$"
  cp "$MCP_WRAPPER_SRC" "$tmp" && chmod +x "$tmp" && mv "$tmp" "$target" || {
    rm -f "$tmp"
    fail "could not install the MCP wrapper at $target"
  }
  note "installed MCP wrapper at $target"
  WRAPPER_STATUS="installed at $target"
}

remove_mcp_wrapper() {
  # Uninstall removes the wrapper only when it is byte-identical to the
  # shipped file: never delete a foreign script that happens to share the name.
  local dir target
  local dirs=("$VENV/bin" "$VENV/Scripts")
  [[ -n "${MNEMOSYNE_MCP_WRAPPER_DIR:-}" ]] && dirs+=("$MNEMOSYNE_MCP_WRAPPER_DIR")
  for dir in "${dirs[@]}"; do
    target="$dir/mnemosyne-mcp-wrapper"
    if [[ -f "$target" && -f "$MCP_WRAPPER_SRC" ]] && cmp -s "$MCP_WRAPPER_SRC" "$target"; then
      rm -f "$target"
      note "removed MCP wrapper $target"
    fi
  done
}

install_scheduled_jobs() {
  # Default on; --no-crons opts out. install-crons.sh is idempotent, so
  # re-running this installer (including update.sh --apply) repairs missing
  # jobs instead of duplicating them. A missing Hermes cron must not block
  # memory from working, so a failure here warns loudly with the manual
  # command instead of failing the install.
  if [[ "$NO_CRONS" == true ]]; then
    note "scheduled jobs skipped (--no-crons); run scripts/maintenance/install-crons.sh yourself for backup, consolidation and the daily update check."
    CRONS_STATUS="skipped (--no-crons)"
    return 0
  fi
  if [[ ! -f "$ROOT/scripts/maintenance/install-crons.sh" ]]; then
    note "NOTE: scripts/maintenance/install-crons.sh is missing from this checkout; skipping scheduled jobs."
    note "      Without them there is no backup, no consolidation and no update check."
    CRONS_STATUS="skipped (install-crons.sh missing)"
    return 0
  fi
  echo "== Installing scheduled jobs"
  if [[ -n "$HERMES_CLI" ]]; then
    HERMES_BIN="$HERMES_CLI"
    export HERMES_BIN
  fi
  if HERMES_HOME="$HERMES_HOME" bash "$ROOT/scripts/maintenance/install-crons.sh"; then
    CRONS_STATUS="7 jobs registered (backup, consolidate, verify, hygiene, compact, update-check, doctor-check)"
  else
    note "WARNING: scheduled jobs could not be installed (see above)."
    note "      Run it yourself: bash $ROOT/scripts/maintenance/install-crons.sh"
    note "      Without them there is no backup, no consolidation and no update check."
    CRONS_STATUS="could not be installed (see above)"
  fi
}

# Record every copied package file so doctor and installer can reject drift,
# including edits to helper modules or plugin metadata. Runtime bytecode caches
# and only the root marker are excluded; Hermes creates the caches after install.
write_provenance() {
  "$VENV_PY" - "$1" "$2" <<'PROVEOF'
import base64
import hashlib
import json
import os
import pathlib
import sys
import time

dest, src = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])


def digest(path):
    data = hashlib.sha256(path.read_bytes()).digest()
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


files = {}
for current, directories, names in os.walk(dest, followlinks=False):
    current_path = pathlib.Path(current)
    if any((current_path / name).is_symlink() for name in directories):
        raise SystemExit("provider copy contains a symlinked directory")
    directories[:] = [name for name in directories if name != "__pycache__"]
    for name in names:
        path = current_path / name
        if path.is_symlink() or not path.is_file():
            raise SystemExit(f"provider copy contains a non-regular file: {path}")
        relative = path.relative_to(dest).as_posix()
        if relative == "PROVENANCE.json":
            continue
        files[relative] = digest(path)

payload = {
    "format_version": 1,
    "copied_from": str(src.resolve()),
    "copied_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "hash_algorithm": "sha256, base64url without padding (wheel RECORD format)",
    "files": files,
}
(dest / "PROVENANCE.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PROVEOF
}

verify_installed_copy() {
  "$VENV_PY" - "$PROVIDER_PKG/cli.py" "$1" "$PROVIDER_PKG" <<'VERIFYEOF'
import importlib.util
import pathlib
import sys

module_path, plugin_path, expected_source = map(pathlib.Path, sys.argv[1:])
package_dir = module_path.parent
# cli.py imports its siblings relatively (`from .configuration import ...`), so
# it has to be loaded as part of a package. Loading it as a standalone module
# raises "attempted relative import with no known parent package" and made every
# uninstall of a copied install refuse. Bind the package first, then the module.
spec = importlib.util.spec_from_file_location(
    "_mnemosyne_copy_verifier",
    module_path,
    submodule_search_locations=[str(package_dir)],
)
if spec is None or spec.loader is None:
    raise SystemExit("cannot load the provider copy verifier")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
ok, detail = module._verified_copy(plugin_path, expected_source=expected_source)
if not ok:
    print(detail, file=sys.stderr)
    raise SystemExit(1)
VERIFYEOF
}

distribution_status() {
  "$VENV_PY" - "$1" <<'DISTEOF'
from importlib.metadata import PackageNotFoundError, distribution
import sys

try:
    distribution(sys.argv[1])
except PackageNotFoundError:
    raise SystemExit(2)
DISTEOF
}

uninstall_package() {
  local package="$1"
  local status=0
  distribution_status "$package" || status=$?
  case "$status" in
  0) ;;
  2)
    note "$package is not installed in $VENV; skipping"
    return 0
    ;;
  *) fail "could not inspect $package in $VENV (status $status)" ;;
  esac

  if command -v uv >/dev/null 2>&1; then
    uv pip uninstall --python "$VENV_PY" "$package" >/dev/null
  elif "$VENV_PY" -m pip --version >/dev/null 2>&1; then
    "$VENV_PY" -m pip uninstall -y "$package" >/dev/null
  else
    fail "neither uv nor pip is usable for $VENV"
  fi

  distribution_status "$package" && fail "$package still appears installed in $VENV after uninstall"
  status=$?
  [[ "$status" == 2 ]] || fail "could not verify removal of $package from $VENV (status $status)"
  note "uninstalled $package from $VENV"
}

pm_selected_python() {
  # Mirror Hermes' documented PM facts layout: installs/<install-key>/facts.json
  # names the selected generation. Validate both the state file and generation
  # boundary before using the path for engine patching. The key is derived from
  # the Hermes install root, which is independent of a separate MCP --venv.
  local project_root="${HERMES_INSTALL_ROOT:-}"
  [[ -n "$project_root" ]] || project_root="$(hermes_install_root 2>/dev/null || true)"
  [[ -n "$project_root" ]] || return 1
  "$VENV_PY" - "$project_root" <<'PMEOF'
import hashlib
import json
from pathlib import Path
import sys

project = Path(sys.argv[1]).resolve()
if not (project / "pm" / "environments.py").is_file():
    raise SystemExit(1)
home = Path(__import__("os").environ["HERMES_HOME"]).resolve()
key = hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:16]
state = home / "installs" / key
try:
    facts = json.loads((state / "facts.json").read_text(encoding="utf-8-sig"))
    environment = Path(facts["packages"]["venv"]["environment"]).resolve(strict=True)
    if not environment.is_relative_to((state / "environments").resolve()):
        raise ValueError("selected environment escaped Hermes install state")
    python = environment / "Scripts" / "python.exe" if __import__("os").name == "nt" else environment / "bin" / "python"
    if not python.is_file() or not (environment / "pyvenv.cfg").is_file():
        raise ValueError("selected Hermes generation is incomplete")
except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
    raise SystemExit(1)
print(python)
PMEOF
}

safe_purge_target() {
  "$VENV_PY" - "$1" <<'PURGEEOF'
from pathlib import Path
import sys

target = Path(sys.argv[1]).resolve()
anchor = Path(target.anchor)
if target == anchor or target.parent == anchor:
    raise SystemExit(1)
PURGEEOF
}

venv_python() {
  if [[ -x "$1/bin/python" ]]; then
    printf '%s' "$1/bin/python"
  elif [[ -x "$1/Scripts/python.exe" ]]; then
    printf '%s' "$1/Scripts/python.exe"
  else
    printf '%s' ""
  fi
}

hermes_install_root() {
  # Locate the Hermes install checkout (the directory holding
  # pm/environments.py). --venv may name a separate MCP venv (the TrueNAS
  # layout), so the venv's parent is only one candidate, never an assumption.
  local candidate parent start
  local -a candidates=()
  if [[ -n "${HERMES_INSTALL_DIR:-}" ]]; then candidates+=("$HERMES_INSTALL_DIR"); fi
  if [[ -n "${HERMES_INSTALL_ROOT:-}" ]]; then candidates+=("$HERMES_INSTALL_ROOT"); fi
  for start in "${VENV:-}" "${HERMES_CLI:-}"; do
    [[ -n "$start" ]] || continue
    candidate="$(dirname "$start")"
    while [[ -n "$candidate" ]]; do
      candidates+=("$candidate")
      parent="$(dirname "$candidate")"
      [[ "$parent" == "$candidate" ]] && break
      candidate="$parent"
    done
  done
  candidates+=("$HERMES_HOME/hermes-agent" "$HERMES_HOME" "/usr/local/lib/hermes-agent")
  for candidate in "${candidates[@]}"; do
    [[ -n "$candidate" && -f "$candidate/pm/environments.py" ]] || continue
    (cd "$candidate" && pwd -P)
    return 0
  done
  return 1
}

# --- 1. resolve the Hermes venv ---------------------------------------------
# --python wins: that is how a Hermes install knows its own interpreter, and it
# is unambiguous when several venvs exist on the machine.
if [[ -n "$PY_OVERRIDE" ]]; then
  [[ -x "$PY_OVERRIDE" ]] || fail "--python must point at an executable python: $PY_OVERRIDE"
  VENV_PY="$PY_OVERRIDE"
  VENV="$(cd "$(dirname "$PY_OVERRIDE")/.." && pwd)"
else
  if [[ -z "$VENV" ]]; then
    for candidate in \
      "${HERMES_VENV:-}" \
      "/opt/hermes/.venv" \
      "$HERMES_HOME/venv" \
      "${HERMES_INSTALL_DIR:-$HERMES_HOME/hermes-agent}/venv" \
      "/usr/local/lib/hermes-agent/venv" \
      "$(dirname "$(dirname "$(command -v hermes 2>/dev/null || true)")" 2>/dev/null || true)"; do
      [[ -n "$candidate" && -n "$(venv_python "$candidate")" ]] || continue
      VENV="$candidate"
      break
    done
  fi
fi
[[ -n "$VENV" ]] || fail "could not find the Hermes venv; pass --venv DIR or --python PATH"
if [[ -z "${VENV_PY:-}" ]]; then
  VENV_PY="$(venv_python "$VENV")"
fi
[[ -n "$VENV_PY" ]] || fail "$VENV has no python (looked for bin/python and Scripts/python.exe)"

# Prefer the CLI installed alongside the selected interpreter. A Hermes found
# earlier on PATH may belong to a different virtualenv or installation.
for candidate in "$VENV/bin/hermes" "$VENV/Scripts/hermes.exe"; do
  if [[ -x "$candidate" ]]; then
    HERMES_CLI="$candidate"
    break
  fi
done
if [[ -z "$HERMES_CLI" ]]; then
  HERMES_CLI="$(command -v hermes 2>/dev/null || true)"
fi

HERMES_INSTALL_ROOT="$(hermes_install_root 2>/dev/null || true)"

# Hermes' package manager owns its selected Python environment. Detect it via
# the supported read-only PM status command; callers must never inject packages
# into a generation with uv/pip when this succeeds.
if [[ -n "$HERMES_CLI" ]]; then
  if [[ -n "$HERMES_INSTALL_ROOT" && -f "$HERMES_INSTALL_ROOT/pm/environments.py" ]]; then
    HERMES_PM=true
  elif [[ -f "$(dirname "$VENV")/pm/cli.py" || -f "$HERMES_HOME/hermes-agent/pm/cli.py" ]]; then
    HERMES_PM=true
  elif [[ "$DRY_RUN" != true ]] && "$HERMES_CLI" pm status >/dev/null 2>&1; then
    HERMES_PM=true
  fi
fi

# --- uninstall: the inverse of install, memory kept unless --purge -------
if [[ "$UNINSTALL" == true ]]; then
  [[ -n "$DB_PATH" ]] || DB_PATH="$HERMES_HOME/mnemosyne/data/mnemosyne.db"
  DATA_ROOT="$HERMES_HOME/mnemosyne"
  if [[ -e "$PLUGIN_LINK" && ! -L "$PLUGIN_LINK" ]] && ! verify_installed_copy "$PLUGIN_LINK"; then
    fail "refusing to remove $PLUGIN_LINK: it is not an intact copy created by this installer"
  fi
  cat <<EOF
Hermes provider uninstall plan
  repo             : $ROOT
  venv             : $VENV
  plugin link      : $PLUGIN_LINK   (removed)
  provider package : mnemosyne-hermes-provider   (uninstalled)
  MCP wrapper      : removed when it matches the shipped file
  memory DB path   : $DB_PATH
EOF
  if [[ "$PURGE" == true ]]; then
    echo "  --purge          : ALSO removes the engine package and $DATA_ROOT"
  else
    echo "  memory data      : kept (pass --purge to remove the engine and $DATA_ROOT)"
  fi

  if [[ "$DRY_RUN" == true ]]; then
    echo
    echo "--dry-run: no changes made."
    exit 0
  fi
  if [[ "$PURGE" == true ]] && ! safe_purge_target "$DATA_ROOT"; then
    fail "refusing to remove '$DATA_ROOT'; remove it yourself"
  fi
  if [[ "$ASSUME_YES" != true ]]; then
    if [[ -t 0 ]]; then
      read -r -p "Proceed? [y/N]: " reply
      [[ "$reply" =~ ^[Yy] ]] || {
        echo "Cancelled; nothing changed."
        exit 1
      }
    else
      fail "refusing to uninstall without confirmation (pass --yes, or --dry-run to inspect)"
    fi
  fi

  # Serialize install/uninstall mutations for this Hermes home, then recheck
  # the mutable target after any earlier read-only preflight.
  acquire_installer_lock
  if [[ -e "$PLUGIN_LINK" && ! -L "$PLUGIN_LINK" ]] && ! verify_installed_copy "$PLUGIN_LINK"; then
    fail "refusing to remove $PLUGIN_LINK: it changed after preflight"
  fi

  # A real directory passed the complete-copy/source check above, so it is
  # safe to remove only after the explicit confirmation step.
  if [[ -L "$PLUGIN_LINK" ]]; then
    rm -f "$PLUGIN_LINK"
    note "removed plugin link $PLUGIN_LINK"
  elif [[ -e "$PLUGIN_LINK" ]]; then
    verify_installed_copy "$PLUGIN_LINK" || fail "plugin copy changed after preflight; refusing to remove it"
    rm -rf "$PLUGIN_LINK"
    note "removed verified plugin copy $PLUGIN_LINK (installed by --copy)"
  else
    note "no plugin entry at $PLUGIN_LINK"
  fi

  if [[ "$HERMES_PM" != true ]]; then
    uninstall_package mnemosyne-hermes-provider
  else
    note "Hermes PM owns provider dependencies; no packages were removed directly"
  fi

  remove_mcp_wrapper
  note "scheduled jobs were left in place; remove them with scripts/maintenance/install-crons.sh --uninstall"

  if [[ "$PURGE" == true ]]; then
    if [[ "$HERMES_PM" != true ]]; then
      uninstall_package mnemosyne-memory
    fi
    safe_purge_target "$DATA_ROOT" || fail "refusing to remove '$DATA_ROOT'; remove it yourself"
    if [[ -d "$DATA_ROOT" ]]; then
      rm -rf "$DATA_ROOT"
      note "removed data directory $DATA_ROOT"
    else
      note "no data directory at $DATA_ROOT"
    fi
  fi

  if [[ -f "$CONFIG_FILE" ]] && grep -qE 'provider:[[:space:]]*mnemosyne' "$CONFIG_FILE"; then
    note "NOTE: $CONFIG_FILE still selects memory.provider=mnemosyne."
    note "      Point it elsewhere (or clear it) before restarting Hermes."
  fi

  echo
  echo "Uninstalled. Restart the gateway so it stops running the provider module."
  exit 0
fi

[[ -d "$PROVIDER_PKG" ]] || fail "vendored provider missing at $PROVIDER_PKG"

# --- 2. work out the resolved DB path BEFORE writing anything ---------------
if [[ -z "$DB_PATH" ]]; then
  DB_PATH="$("$VENV_PY" -c '
from mnemosyne.core.beam import _default_db_path
print(_default_db_path())' 2>/dev/null || true)"
fi
[[ -n "$DB_PATH" ]] || DB_PATH="$HERMES_HOME/mnemosyne/data/mnemosyne.db"

if [[ "$COPY_MODE" == true ]]; then
  PLUGIN_INSTALL_MODE="copy (forced)"
else
  PLUGIN_INSTALL_MODE="symlink with copy fallback"
fi

# Existing config files must be changed through Hermes so comments and
# unrelated settings stay intact. Fail before installing anything if neither
# the selected venv nor PATH provides its config command.
if [[ -z "$HERMES_CLI" && -f "$CONFIG_FILE" ]]; then
  if [[ "$DRY_RUN" == true ]]; then
    note "NOTE: no Hermes CLI was found; this install cannot select memory.provider in the existing config"
  else
    fail "cannot select memory.provider: no Hermes CLI found in $VENV or on PATH; add it to PATH or pass the correct --venv/--python"
  fi
fi

# Keep the selected provider available for rollback if activation or final
# verification fails after the candidate plugin is promoted.
CONFIG_WAS_PRESENT=false
CONFIG_OLD_PROVIDER=""
if [[ -f "$CONFIG_FILE" ]]; then
  CONFIG_WAS_PRESENT=true
  if ! CONFIG_OLD_PROVIDER="$("$VENV_PY" - "$CONFIG_FILE" <<'CONFIGREAD'
import pathlib
import sys

def _strip_yaml_comment(value):
    quote = ""
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or value[index - 1] in " \t"):
            return value[:index].strip()
    return value.strip()


def _yaml_scalar(raw):
    value = _strip_yaml_comment(raw)
    if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
        return value[1:-1]
    return value


def _memory_provider(path):
    """Read memory.provider without a YAML dependency (stdlib only).

    Same indentation-aware scalar pattern as the maintenance script's
    _config_db_path: PyYAML is not part of the Hermes venv (Hermes 0.22
    dropped it), so importing it here blocked every install and update.
    Only the one scalar this installer needs is read; anything else in
    the file is ignored. An unreadable file or unterminated quote fails
    loudly instead of guessing.
    """
    try:
        lines = pathlib.Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        raise SystemExit(1)
    stack = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        key, separator, tail = stripped.partition(":")
        if not separator:
            continue
        key = key.strip()
        value = _yaml_scalar(tail)
        if value[:1] in ("'", '"'):
            raise SystemExit(1)  # unterminated quote: refuse to guess
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not value:
            stack.append((indent, key))
            continue
        if key == "provider" and [name for _, name in stack] == ["memory"]:
            return value
    return ""

print(_memory_provider(sys.argv[1]))
CONFIGREAD
)"; then
    fail "could not read the current memory.provider before installation"
  fi
fi

if [[ "$NO_CRONS" == true ]]; then
  JOBS_PLAN="skipped (--no-crons)"
else
  JOBS_PLAN="7 jobs (backup, consolidate, verify, hygiene, compact, update-check, doctor-check)"
fi

cat <<EOF
Hermes provider install plan
  repo             : $ROOT
  provider source  : $PROVIDER_PKG
  venv             : $VENV
  plugin install   : $PLUGIN_LINK ($PLUGIN_INSTALL_MODE)
  config           : $CONFIG_FILE   (memory.provider=mnemosyne)
  memory DB path   : $DB_PATH
                     (nothing is created or opened by this script)
  engine pin       : $ENGINE_PIN
  MCP wrapper      : ${MNEMOSYNE_MCP_WRAPPER_DIR:-$VENV/bin}/mnemosyne-mcp-wrapper
  scheduled jobs   : $JOBS_PLAN
  doctor           : hermes mnemosyne doctor --no-fix (runs before the install is committed)
EOF
if [[ "$HERMES_PM" == true ]]; then
  echo "  dependency owner : Hermes PM (provider pyproject declaration; hermes pm install)"
else
  echo "  dependency owner : installer (uv/pip in selected venv)"
fi

if [[ "$DRY_RUN" == true ]]; then
  echo
  echo "--dry-run: no changes made."
  exit 0
fi

if [[ "$ASSUME_YES" != true ]]; then
  if [[ -t 0 ]]; then
    read -r -p "Proceed? [y/N]: " reply
    [[ "$reply" =~ ^[Yy] ]] || {
      echo "Cancelled; nothing changed."
      exit 1
    }
  else
    fail "refusing to install without confirmation (pass --yes, or --dry-run to inspect)"
  fi
fi

# Serialize install/uninstall changes to the same Hermes home. Revalidate the
# plugin after acquiring the lock because the earlier plan/preflight was read-only.
acquire_installer_lock

# Never replace a real directory based only on a user-editable marker file.
# Validate its complete inventory and hashes before removing it later.
if [[ -e "$PLUGIN_LINK" && ! -L "$PLUGIN_LINK" ]] && ! verify_installed_copy "$PLUGIN_LINK"; then
  fail "$PLUGIN_LINK exists but is not an intact installer-created copy; refusing to overwrite it"
fi

# --- 3. install provider + engine -------------------------------------------
if [[ "$HERMES_PM" == true ]]; then
  echo "== Hermes PM owns the selected environment"
elif command -v uv >/dev/null 2>&1; then
  INSTALL=(uv pip install --python "$VENV_PY")
elif "$VENV_PY" -m pip --version >/dev/null 2>&1; then
  # Kept as a fallback; uv is preferred because it also works in the
  # pip-less/root-owned venvs used by the Docker installs.
  INSTALL=("$VENV_PY" -m pip install)
else
  fail "neither uv nor pip is usable for $VENV; install uv (https://docs.astral.sh/uv/)"
fi

if [[ "$HERMES_PM" != true ]]; then
  echo "== Installing the vendored provider and the pinned engine"
  "${INSTALL[@]}" "$PROVIDER_SRC" "$ENGINE_PIN"
fi

# Deploy the directory before PM resolves the provider dependency union. The
# selected memory.provider config names this directory's pyproject declaration.
echo "== Installing the plugin directory"
PLUGIN_PARENT="$(dirname "$PLUGIN_LINK")"
mkdir -p "$PLUGIN_PARENT"
if [[ -e "$PLUGIN_LINK" && ! -L "$PLUGIN_LINK" ]] && ! verify_installed_copy "$PLUGIN_LINK"; then
  fail "$PLUGIN_LINK changed after preflight; refusing to overwrite it"
fi
DEPLOY_ROOT="$(mktemp -d "$PLUGIN_PARENT/.mnemosyne-install.XXXXXX")"
DEPLOY_STAGE="$DEPLOY_ROOT/plugin"
DEPLOY_PREVIOUS="$DEPLOY_ROOT/previous"
DEPLOY_PROMOTED=false
DEPLOY_COMMITTED=false
CONFIG_CHANGE_STARTED=false
CONFIG_CREATED=false
cleanup_deploy() {
  local exit_status=$?
  if [[ "$exit_status" -ne 0 && "${DEPLOY_PROMOTED:-false}" == true && "${DEPLOY_COMMITTED:-false}" != true ]]; then
    if [[ "${CONFIG_CHANGE_STARTED:-false}" == true && -n "$HERMES_CLI" ]]; then
      if ! "$HERMES_CLI" config set memory.provider "$CONFIG_OLD_PROVIDER" >/dev/null 2>&1; then
        note "could not restore the previous memory.provider value '$CONFIG_OLD_PROVIDER'"
      elif [[ "$HERMES_PM" == true ]] && ! "$HERMES_CLI" pm install >/dev/null 2>&1; then
        note "could not restore Hermes PM's dependency selection after install failure"
      fi
    elif [[ "${CONFIG_CREATED:-false}" == true && "$CONFIG_WAS_PRESENT" != true ]]; then
      rm -f "$CONFIG_FILE"
    fi
    if [[ -e "$PLUGIN_LINK" || -L "$PLUGIN_LINK" ]]; then
      rm -rf "$PLUGIN_LINK" || note "could not remove the failed provider deployment at $PLUGIN_LINK"
    fi
    if [[ -e "$DEPLOY_PREVIOUS" || -L "$DEPLOY_PREVIOUS" ]]; then
      if ! mv "$DEPLOY_PREVIOUS" "$PLUGIN_LINK"; then
        note "could not restore the previous provider; recovery copy remains at $DEPLOY_PREVIOUS"
      fi
    fi
  fi
  if [[ -n "${DEPLOY_ROOT:-}" ]]; then
    if [[ -e "$DEPLOY_PREVIOUS" || -L "$DEPLOY_PREVIOUS" ]]; then
      note "preserving provider recovery copy at $DEPLOY_PREVIOUS"
    else
      rm -rf "$DEPLOY_ROOT"
    fi
  fi
  release_installer_lock
  return 0
}
trap cleanup_deploy EXIT

# A directory symlink is the default; a verified copy is the fallback. Decide
# from the staged artifact, not from `ln`'s exit status: MSYS `ln -s` reports
# success while creating a real directory, and an existing PLUGIN_LINK cannot
# be compared by realpath before it has been deployed.
DEPLOY_LINKED=false
if [[ "$COPY_MODE" != true ]]; then
  ln -s "$PROVIDER_PKG" "$DEPLOY_STAGE" 2>/dev/null || true
  [[ -L "$DEPLOY_STAGE" ]] && DEPLOY_LINKED=true
fi
if [[ "$DEPLOY_LINKED" != true ]]; then
  rm -rf "$DEPLOY_STAGE"
  cp -R "$PROVIDER_PKG" "$DEPLOY_STAGE"
  write_provenance "$DEPLOY_STAGE" "$PROVIDER_PKG"
  note "prepared a verified COPY at $PLUGIN_LINK"
else
  note "prepared a link to $PROVIDER_PKG"
fi
[[ -f "$DEPLOY_STAGE/__init__.py" ]] || fail "staged provider has no __init__.py; refusing deployment"

# Preserve the current verified installation until the replacement is complete.
# The stage is on the same filesystem, so the final rename is atomic for a new
# path; if replacing a directory requires two renames, restore the old directory
# immediately if promotion fails.
if [[ -e "$PLUGIN_LINK" || -L "$PLUGIN_LINK" ]]; then
  mv "$PLUGIN_LINK" "$DEPLOY_PREVIOUS"
fi
if ! mv "$DEPLOY_STAGE" "$PLUGIN_LINK"; then
  if [[ -e "$DEPLOY_PREVIOUS" || -L "$DEPLOY_PREVIOUS" ]]; then
    mv "$DEPLOY_PREVIOUS" "$PLUGIN_LINK" || true
  fi
  fail "could not promote staged provider into $PLUGIN_LINK"
fi
DEPLOY_PROMOTED=true
if [[ "$DEPLOY_LINKED" != true ]]; then
  note "installed a COPY at $PLUGIN_LINK (no symlink support here)"
  note "  re-run this script after changing provider code: a copy does not track it"
else
  note "linked $PLUGIN_LINK -> $(realpath "$PLUGIN_LINK" 2>/dev/null || printf '%s' "$PROVIDER_PKG")"
fi

# Patch the engine itself: the standalone `mnemosyne mcp` process bypasses
# hermes_memory_provider. Refuse unreviewed source drift before plugin/config
# changes; the applier keeps verified originals and is idempotent.
if [[ "$HERMES_PM" == true ]]; then
  # Setting the memory provider is the supported provider-selection input to
  # PM's dependency union. `pm install` resolves and selects that union.
  echo "== Selecting the provider so Hermes PM can admit its declared dependencies"
  CONFIG_CHANGE_STARTED=true
  "$HERMES_CLI" config set memory.provider mnemosyne
  "$HERMES_CLI" pm install
  # On PM-managed installs the selected generation can differ from the
  # bootstrap venv. Read Hermes' committed PM facts and validate its boundary.
  HERMES_RUNTIME_PY="$(pm_selected_python 2>/dev/null || true)"
  if [[ -n "$HERMES_RUNTIME_PY" && -x "$HERMES_RUNTIME_PY" ]]; then
    VENV_PY="$HERMES_RUNTIME_PY"
  else
    fail "Hermes PM admitted dependencies but its committed selected generation could not be verified; refusing to patch an unverified environment"
  fi
fi

echo "== Applying the audited engine visibility fixes"
if ! "$VENV_PY" "$ROOT/scripts/apply_engine_patches.py"; then
  "$VENV_PY" -c 'import mnemosyne; print("mnemosyne package:", getattr(mnemosyne, "__file__", None) or list(getattr(mnemosyne, "__path__", [])))' 2>&1 || true
  fail "could not patch the engine for $VENV_PY; check the installed distribution and any namespace/data-directory shadowing"
fi

# --- 3b. engine must stay the engine ----------------------------------------
# The engine owns the `mnemosyne` package. Two things can still break it here:
# this repo's lite distribution was once named `mnemosyne` too (it is
# `mnemosyne-lite`/`mnemosyne_lite` now, so a fresh install cannot collide), and
# any other `mnemosyne` distribution would shadow the engine's package. Check
# rather than assume.
if ! "$VENV_PY" -c 'import mnemosyne.core.beam'; then
  "$VENV_PY" -c 'import mnemosyne; print("mnemosyne package:", getattr(mnemosyne, "__file__", None) or list(getattr(mnemosyne, "__path__", [])))' 2>&1 || true
  fail "the engine is not importable by $VENV_PY after install (need $ENGINE_PIN).
       Check for a shadowing 'mnemosyne' package in this venv:
         $VENV_PY -m pip list | grep -i mnemosyne"
fi
ENGINE_FILE="$("$VENV_PY" -c 'import mnemosyne; print(getattr(mnemosyne, "__file__", None) or list(getattr(mnemosyne, "__path__", [])))')"
case "$ENGINE_FILE" in
"$ROOT"/src/*) fail "the engine import resolved to this repo ($ENGINE_FILE) instead of the
       installed engine; uninstall whatever put src/ ahead of site-packages in $VENV" ;;
esac
# An engine that imports is not necessarily the patched one: a different
# 'mnemosyne' copy earlier on the import path (another venv, a .pth file, a
# hand-installed build) imports cleanly and still breaks session startup with
# 'BeamMemory.__init__() got an unexpected keyword argument seed_config' —
# the reported desktop failure. The installer must not report success against it.
if ! "$VENV_PY" - <<'PYEOF'
import importlib.metadata, inspect, pathlib, sys
import mnemosyne
from mnemosyne.core.beam import BeamMemory
from mnemosyne.core.memory import Mnemosyne
expected = pathlib.Path(importlib.metadata.distribution("mnemosyne-memory").locate_file("mnemosyne")).resolve()
actual = getattr(mnemosyne, "__file__", None)
if not actual or pathlib.Path(actual).resolve().parent != expected:
    sys.exit(f"engine import {actual or list(mnemosyne.__path__)} differs from installed package {expected} in {sys.executable}")
missing = [cls.__name__ for cls in (BeamMemory, Mnemosyne)
           if "seed_config" not in inspect.signature(cls.__init__).parameters]
raise SystemExit(1 if missing else 0)
PYEOF
then
  fail "the engine at $ENGINE_FILE is not the installed engine or does not accept 'seed_config'.
       A different, unpatched 'mnemosyne' copy is shadowing the audited engine.
       Check $VENV_PY -m pip list | grep -i mnemosyne, PYTHONPATH and any .pth
       files under $VENV, then re-run: ./install.sh --python $VENV_PY"
fi
note "engine resolved : $ENGINE_FILE (accepts seed_config; audited patches applied)"

# --- 5. config --------------------------------------------------------------
echo "== Selecting the provider"
if [[ "$HERMES_PM" != true && -n "$HERMES_CLI" ]]; then
  CONFIG_CHANGE_STARTED=true
  "$HERMES_CLI" config set memory.provider mnemosyne
elif [[ ! -f "$CONFIG_FILE" ]]; then
  mkdir -p "$(dirname "$CONFIG_FILE")"
  CONFIG_CREATED=true
  printf 'memory:\n  provider: mnemosyne\n' >"$CONFIG_FILE"
  note "created $CONFIG_FILE with memory.provider=mnemosyne"
fi

# Check only the selected value; never print the full config, which can contain
# sensitive settings.
if ! "$VENV_PY" - "$CONFIG_FILE" <<'CONFIGEOF'
import pathlib
import sys

def _strip_yaml_comment(value):
    quote = ""
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or value[index - 1] in " \t"):
            return value[:index].strip()
    return value.strip()


def _yaml_scalar(raw):
    value = _strip_yaml_comment(raw)
    if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
        return value[1:-1]
    return value


def _memory_provider(path):
    """Read memory.provider without a YAML dependency (stdlib only).

    Same indentation-aware scalar pattern as the maintenance script's
    _config_db_path: PyYAML is not part of the Hermes venv (Hermes 0.22
    dropped it), so importing it here blocked every install and update.
    Only the one scalar this installer needs is read; anything else in
    the file is ignored. An unreadable file or unterminated quote fails
    loudly instead of guessing.
    """
    try:
        lines = pathlib.Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        raise SystemExit(1)
    stack = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        key, separator, tail = stripped.partition(":")
        if not separator:
            continue
        key = key.strip()
        value = _yaml_scalar(tail)
        if value[:1] in ("'", '"'):
            raise SystemExit(1)  # unterminated quote: refuse to guess
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not value:
            stack.append((indent, key))
            continue
        if key == "provider" and [name for _, name in stack] == ["memory"]:
            return value
    return ""

raise SystemExit(0 if _memory_provider(sys.argv[1]) == "mnemosyne" else 1)
CONFIGEOF
then
  fail "Hermes config does not select memory.provider=mnemosyne; refusing to report a successful install"
fi

# --- 6. verify --------------------------------------------------------------
echo "== Verifying"
"$VENV_PY" - "$PLUGIN_LINK" <<'PY'
import importlib, importlib.util, os, sys
provider_dir = os.path.realpath(sys.argv[1])
box = []
cli = []
spec = importlib.util.spec_from_file_location(
    "_hermes_user_memory.mnemosyne", os.path.join(provider_dir, "__init__.py"),
    submodule_search_locations=[provider_dir])
mod = importlib.util.module_from_spec(spec)
sys.modules["_hermes_user_memory.mnemosyne"] = mod
spec.loader.exec_module(mod)

# T7: the retired provider (integrations/hermes) had no register_cli and a
# keyword-only recall; Hermes' CLI discovery needs both handler names.
cli_path = os.path.join(provider_dir, "cli.py")
cli_src = open(cli_path, encoding="utf-8", errors="replace").read() if os.path.exists(cli_path) else ""
for fn in ("register_cli", "mnemosyne_command"):
    assert f"def {fn}" in cli_src, f"cli.py is missing {fn} (Hermes CLI handler contract)"

class Ctx:
    def register_memory_provider(self, p): box.append(p)
    def register_cli_command(self, **kw): cli.append(kw)
    def register_tool(self, *a, **k): pass
    def register_hook(self, *a, **k): pass

mod.register(Ctx())
assert len(box) == 1, f"expected exactly one provider, got {len(box)}"
names = [c.get("name") for c in cli]
assert names == ["mnemosyne"], f"expected exactly one 'mnemosyne' CLI command, got {names}"
assert callable(cli[0].get("setup_fn")) and callable(cli[0].get("handler_fn")), \
    "mnemosyne CLI command must declare setup_fn and handler_fn"
p = box[0]
assert p.name == "mnemosyne", p.name
if not p.is_available():
    print(f"unavailable: {p.unavailable_reason()}", file=sys.stderr)
    sys.exit(1)
print(f"provider registered: {p.name} (available); CLI handler contract OK")
PY

if [[ "$HERMES_PM" == true ]]; then
  # The provider loader gives a bundled same-name provider precedence over
  # this user plugin. Verify the resolved directory and instantiated class in
  # the PM-selected interpreter before calling the install successful.
  if ! "$VENV_PY" - "$PLUGIN_LINK" <<'LOADERPY'
import inspect
from pathlib import Path
import sys

try:
    from plugins.memory import find_provider_dir, load_memory_provider
except Exception as exc:
    raise SystemExit(f"cannot access Hermes memory-provider loader: {exc}")

expected = Path(sys.argv[1]).resolve()
selected = find_provider_dir("mnemosyne")
if selected is None or Path(selected).resolve() != expected:
    raise SystemExit(f"Hermes resolves mnemosyne to {selected}, expected deployed provider {expected}")
provider = load_memory_provider("mnemosyne")
if provider is None:
    raise SystemExit("Hermes loader could not instantiate mnemosyne")
provider_file = Path(inspect.getfile(type(provider))).resolve()
try:
    provider_file.relative_to(expected)
except ValueError:
    raise SystemExit(f"Hermes instantiated {provider_file}, outside deployed provider {expected}")
print(f"Hermes loader selected deployed provider class: {provider_file}")
LOADERPY
  then
    fail "Hermes memory-provider loader does not resolve mnemosyne to the deployed provider class"
  fi
fi

# --- 6. doctor: the acceptance gate, before the install is committed -------
# A doctor failure here still rolls back (cleanup_deploy restores the
# previous provider and config), so a broken install never reports success.
if [[ -n "$HERMES_CLI" ]]; then
  echo "== Running doctor"
  if ! "$HERMES_CLI" mnemosyne doctor --no-fix; then
    fail "hermes mnemosyne doctor --no-fix failed; refusing to report a successful install"
  fi
  DOCTOR_STATUS="passed"
else
  note "NOTE: no Hermes CLI was found; could not run 'hermes mnemosyne doctor --no-fix'."
  note "      Run it yourself after install; it must exit 0."
  DOCTOR_STATUS="not run (no Hermes CLI — run 'hermes mnemosyne doctor --no-fix' yourself)"
fi

# Keep the old plugin and config available until every activation check passed.
DEPLOY_COMMITTED=true
rm -rf "$DEPLOY_ROOT"
DEPLOY_ROOT=""

# --- 7. MCP wrapper ----------------------------------------------------------
echo "== Installing the MCP wrapper"
install_mcp_wrapper

# --- 8. scheduled jobs --------------------------------------------------------
install_scheduled_jobs

cat <<EOF

Installed.
  provider : mnemosyne active (doctor $DOCTOR_STATUS)
  MCP      : $WRAPPER_STATUS
  jobs     : $CRONS_STATUS

Next:
  hermes mnemosyne stats
  # restart the gateway: provider code is cached per process, so a running
  # gateway keeps executing the old module until it is restarted.
  # MCP clients: launch mnemosyne-mcp-wrapper (not bare 'mnemosyne') so the
  # recall flags are active; confirm with: python3 scripts/check_mcp_engine.py
  # confirm the jobs: scripts/maintenance/install-crons.sh --list
Database (created on first write, not by this script): $DB_PATH
EOF
