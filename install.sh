#!/usr/bin/env bash
# Install or remove the native Mnemosyne Hermes memory provider.
# The memory database is never created or opened here; only
# `--uninstall --purge` deletes the data directory or the resolved database.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROVIDER_SRC="$ROOT/integrations/hermes-provider"
PROVIDER_PKG="$PROVIDER_SRC/hermes_memory_provider"
DRY_RUN=false ASSUME_YES=false UNINSTALL=false PURGE=false COPY_MODE=false NO_CRONS=false
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
VENV="${HERMES_VENV:-}" PY_OVERRIDE="" DB_PATH="${MNEMOSYNE_DB_PATH:-}" HERMES_CLI=""

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
note() { printf '  %s\n' "$*"; }
need_value() { [[ $# -ge 2 ]] || { printf 'Missing value for %s\n' "$1" >&2; exit 2; }; }
confirm() {
  [[ "$ASSUME_YES" == true ]] && return 0
  [[ -t 0 ]] || fail "refusing to $1 without confirmation (pass --yes, or --dry-run to inspect)"
  read -r -p "Proceed? [y/N]: " reply
  [[ "$reply" =~ ^[Yy] ]] || { echo "Cancelled; nothing changed."; exit 1; }
}

usage() {
  cat <<'EOF'
Install or remove the native Mnemosyne Hermes memory provider (zero-dependency).

  ./install.sh [--dry-run] [--yes] [--copy] [--venv DIR | --python PATH]
               [--hermes-home DIR] [--db-path PATH] [--no-crons]
  ./install.sh --uninstall [--purge] [--yes] [--venv DIR | --python PATH]
               [--hermes-home DIR] [--db-path PATH]

Install installs this checkout editable (mnemosyne-lite) and
./integrations/hermes-provider, links (or copies) $HERMES_HOME/plugins/mnemosyne,
sets memory.provider=mnemosyne via `hermes config set` when available, verifies
registration and the read-only `hermes mnemosyne doctor --no-fix`, then
registers the daily backup job. It never creates or opens the memory database.
Uninstall keeps memory unless --purge is given (removes data dir + resolved DB).
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
  --dry-run) DRY_RUN=true; shift ;;
  --yes | -y) ASSUME_YES=true; shift ;;
  --uninstall) UNINSTALL=true; shift ;;
  --purge) PURGE=true; shift ;;
  --copy) COPY_MODE=true; shift ;;
  --no-crons) NO_CRONS=true; shift ;;
  --venv) need_value "$@"; VENV="$2"; shift 2 ;;
  --python) need_value "$@"; PY_OVERRIDE="$2"; shift 2 ;;
  --hermes-home) need_value "$@"; HERMES_HOME="$2"; shift 2 ;;
  --db-path) need_value "$@"; DB_PATH="$2"; shift 2 ;;
  --help | -h) usage; exit 0 ;;
  *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
export HERMES_HOME
PLUGIN_LINK="$HERMES_HOME/plugins/mnemosyne"
CONFIG_FILE="$HERMES_HOME/config.yaml"
DATA_ROOT="$HERMES_HOME/mnemosyne"

venv_python() {
  if [[ -x "$1/bin/python" ]]; then printf '%s' "$1/bin/python"; elif [[ -x "$1/Scripts/python.exe" ]]; then printf '%s' "$1/Scripts/python.exe"; fi
}
if [[ -n "$PY_OVERRIDE" ]]; then
  [[ -x "$PY_OVERRIDE" ]] || fail "--python must point at an executable python: $PY_OVERRIDE"
  VENV_PY="$PY_OVERRIDE" VENV="$(cd "$(dirname "$PY_OVERRIDE")/.." && pwd)"
else
  if [[ -z "$VENV" ]]; then
    hermes_on_path="$(command -v hermes 2>/dev/null || true)"
    hermes_venv=""
    if [[ -n "$hermes_on_path" ]]; then
      hermes_venv="$(dirname "$(dirname "$hermes_on_path")")"
    fi
    for candidate in \
      "${HERMES_VENV:-}" "/opt/hermes/.venv" "$HERMES_HOME/venv" \
      "$HERMES_HOME/hermes-agent/venv" "/usr/local/lib/hermes-agent/venv" \
      "$hermes_venv"; do
      [[ -n "$candidate" && -n "$(venv_python "$candidate")" ]] || continue
      VENV="$candidate"; break
    done
  fi
  [[ -n "$VENV" ]] || fail "could not find the Hermes venv; pass --venv DIR or --python PATH"
  VENV_PY="$(venv_python "$VENV")"
fi
[[ -n "${VENV_PY:-}" ]] || fail "$VENV has no python (looked for bin/python and Scripts/python.exe)"
for candidate in "$VENV/bin/hermes" "$VENV/Scripts/hermes.exe"; do
  if [[ -x "$candidate" ]]; then HERMES_CLI="$candidate"; break; fi
done
[[ -n "$HERMES_CLI" ]] || HERMES_CLI="$(command -v hermes 2>/dev/null || true)"

# Reads the provider's own config, so the installer cannot disagree with the
# provider's database-path precedence.
config_py() {
  # Git Bash converts individual path arguments for native Windows Python.
  "$VENV_PY" - "$HERMES_HOME" "$1" "$PROVIDER_SRC" "$ROOT/src" <<'PY'
import sys
sys.path[:0] = sys.argv[3:]
from hermes_memory_provider.config import read_config, resolve_db_path
home, mode = sys.argv[1], sys.argv[2]
if mode == "check":
    raise SystemExit(0 if ((read_config(home).get("memory") or {}).get("provider") == "mnemosyne") else 1)
sys.stdout.write(resolve_db_path(home))
PY
}

uninstall_pkg() {
  if command -v uv >/dev/null 2>&1; then
    uv pip uninstall --python "$VENV_PY" "$1" >/dev/null 2>&1 || true
  elif "$VENV_PY" -m pip --version >/dev/null 2>&1; then
    "$VENV_PY" -m pip uninstall -y "$1" >/dev/null 2>&1 || true
  fi
  if "$VENV_PY" -c 'import importlib.metadata, sys; importlib.metadata.distribution(sys.argv[1])' "$1" >/dev/null 2>&1; then
    fail "$1 is still installed in $VENV"
  fi
  note "uninstalled $1 from $VENV (if present)"
}

is_provider_dir() { [[ -f "$1/__init__.py" && -f "$1/plugin.yaml" ]]; }
safe_to_remove() {
  local target="$1"
  [[ -n "$target" && "$target" != "/" && "$target" != "$HOME" && "$target" != "$HERMES_HOME" ]] || return 1
  [[ "$(dirname "$target")" != "/" ]]
}

if [[ -z "$DB_PATH" ]]; then DB_PATH="$(config_py db 2>/dev/null || true)"; fi
[[ -n "$DB_PATH" ]] || DB_PATH="$HERMES_HOME/mnemosyne/data/mnemosyne.db"

if [[ "$UNINSTALL" == true ]]; then
  if [[ -e "$PLUGIN_LINK" && ! -L "$PLUGIN_LINK" ]] && ! is_provider_dir "$PLUGIN_LINK"; then
    fail "refusing to remove $PLUGIN_LINK: not a Mnemosyne provider directory"
  fi
  echo "Hermes provider uninstall plan"
  echo "  venv              : $VENV"
  echo "  plugin link       : $PLUGIN_LINK   (removed)"
  echo "  provider packages : mnemosyne-hermes-provider, mnemosyne-lite (uninstalled)"
  echo "  memory DB path    : $DB_PATH   ($([[ "$PURGE" == true ]] && echo removed || echo kept))"
  if [[ "$PURGE" == true ]]; then echo "  --purge           : ALSO removes $DATA_ROOT"; fi
  if [[ "$DRY_RUN" == true ]]; then echo; echo "--dry-run: no changes made."; exit 0; fi
  confirm uninstall
  if [[ -L "$PLUGIN_LINK" ]]; then
    rm -f "$PLUGIN_LINK"; note "removed plugin link $PLUGIN_LINK"
  elif [[ -e "$PLUGIN_LINK" ]]; then
    is_provider_dir "$PLUGIN_LINK" || fail "refusing to remove $PLUGIN_LINK: it changed after preflight"
    rm -rf "$PLUGIN_LINK"; note "removed plugin copy $PLUGIN_LINK"
  else
    note "no plugin entry at $PLUGIN_LINK"
  fi
  uninstall_pkg mnemosyne-hermes-provider
  uninstall_pkg mnemosyne-lite
  note "scheduled jobs were left in place; remove them with scripts/maintenance/install-crons.sh --uninstall"
  if [[ "$PURGE" == true ]]; then
    if [[ -d "$DATA_ROOT" ]]; then
      safe_to_remove "$DATA_ROOT" || fail "refusing to remove '$DATA_ROOT'"
      rm -rf "$DATA_ROOT"; note "removed data directory $DATA_ROOT"
    fi
    if [[ -e "$DB_PATH" || -L "$DB_PATH" ]] && [[ "$DB_PATH" != "$DATA_ROOT"/* ]]; then
      safe_to_remove "$DB_PATH" || fail "refusing to remove '$DB_PATH'"
      [[ -f "$DB_PATH" || -L "$DB_PATH" ]] || fail "refusing to remove $DB_PATH: not a regular file or symlink"
      rm -f "$DB_PATH" "$DB_PATH-wal" "$DB_PATH-shm"; note "removed memory database $DB_PATH"
    fi
  fi
  note "NOTE: if $CONFIG_FILE still selects memory.provider=mnemosyne, point it elsewhere before restarting Hermes."
  echo
  echo "Uninstalled. Restart the gateway so it stops running the provider module."
  exit 0
fi

[[ -d "$PROVIDER_PKG" ]] || fail "provider package missing at $PROVIDER_PKG"
if [[ -z "$HERMES_CLI" && -f "$CONFIG_FILE" && "$DRY_RUN" != true ]]; then
  fail "cannot select memory.provider: no Hermes CLI found in $VENV or on PATH; add it to PATH or pass the correct --venv/--python"
fi
if [[ "$COPY_MODE" == true ]]; then PLUGIN_MODE="copy (forced)"; else PLUGIN_MODE="symlink with copy fallback"; fi
if [[ "$NO_CRONS" == true ]]; then JOBS_PLAN="skipped (--no-crons)"; else JOBS_PLAN="daily backup job (scripts/maintenance/install-crons.sh)"; fi
cat <<EOF
Hermes provider install plan
  repo             : $ROOT
  provider source  : $PROVIDER_PKG
  venv             : $VENV
  packages         : mnemosyne-lite (editable) + ./integrations/hermes-provider
  plugin install   : $PLUGIN_LINK ($PLUGIN_MODE)
  config           : $CONFIG_FILE   (memory.provider=mnemosyne)
  memory DB path   : $DB_PATH
  scheduled jobs   : $JOBS_PLAN
  doctor           : hermes mnemosyne doctor --no-fix
EOF
if [[ "$DRY_RUN" == true ]]; then echo; echo "--dry-run: no changes made."; exit 0; fi
confirm install
if [[ -e "$PLUGIN_LINK" && ! -L "$PLUGIN_LINK" ]] && ! is_provider_dir "$PLUGIN_LINK"; then
  fail "$PLUGIN_LINK exists but is not a Mnemosyne provider directory; refusing to overwrite it"
fi

STAGE_ROOT="" DEPLOYED=false COMMITTED=false PREVIOUS="" CONFIG_BACKUP="" CONFIG_CREATED=false
cleanup_deploy() {
  local status=$?
  if [[ "$status" -ne 0 && "$COMMITTED" != true ]]; then
    if [[ "$DEPLOYED" == true ]]; then
      rm -rf "$PLUGIN_LINK"
      if [[ -e "$PREVIOUS" || -L "$PREVIOUS" ]]; then mv "$PREVIOUS" "$PLUGIN_LINK" || true; fi
    fi
    if [[ -n "$CONFIG_BACKUP" && -f "$CONFIG_BACKUP" ]]; then
      mv "$CONFIG_BACKUP" "$CONFIG_FILE" || true
    elif [[ "$CONFIG_CREATED" == true ]]; then
      rm -f "$CONFIG_FILE" || true
    fi
  fi
  if [[ -n "$STAGE_ROOT" && -d "$STAGE_ROOT" ]]; then
    if [[ -e "$PREVIOUS" || -L "$PREVIOUS" ]]; then note "preserving provider recovery copy at $PREVIOUS"; else rm -rf "$STAGE_ROOT"; fi
  fi
}
trap cleanup_deploy EXIT

echo "== Installing mnemosyne-lite and the Hermes provider into $VENV"
if command -v uv >/dev/null 2>&1; then
  uv pip install --python "$VENV_PY" -e "$ROOT" "$PROVIDER_SRC"
elif "$VENV_PY" -m pip --version >/dev/null 2>&1; then
  "$VENV_PY" -m pip install -e "$ROOT" "$PROVIDER_SRC"
else
  fail "neither uv nor pip is usable for $VENV; install uv (https://docs.astral.sh/uv/)"
fi

echo "== Installing the plugin directory"
mkdir -p "$(dirname "$PLUGIN_LINK")"
STAGE_ROOT="$(mktemp -d "$(dirname "$PLUGIN_LINK")/.mnemosyne-install.XXXXXX")"
STAGE="$STAGE_ROOT/plugin"
PREVIOUS="$STAGE_ROOT/previous"
DEPLOY_LINKED=false
if [[ "$COPY_MODE" != true ]]; then
  ln -s "$PROVIDER_PKG" "$STAGE" 2>/dev/null || true
  [[ -L "$STAGE" ]] && DEPLOY_LINKED=true
fi
if [[ "$DEPLOY_LINKED" != true ]]; then rm -rf "$STAGE"; cp -R "$PROVIDER_PKG" "$STAGE"; fi
[[ -f "$STAGE/__init__.py" ]] || fail "staged provider has no __init__.py; refusing deployment"
if [[ -e "$PLUGIN_LINK" || -L "$PLUGIN_LINK" ]]; then mv "$PLUGIN_LINK" "$PREVIOUS"; fi
if ! mv "$STAGE" "$PLUGIN_LINK"; then
  if [[ -e "$PREVIOUS" || -L "$PREVIOUS" ]]; then mv "$PREVIOUS" "$PLUGIN_LINK" || true; fi
  fail "could not promote staged provider into $PLUGIN_LINK"
fi
DEPLOYED=true
if [[ "$DEPLOY_LINKED" == true ]]; then note "linked $PLUGIN_LINK -> $PROVIDER_PKG"; else note "copied $PLUGIN_LINK from $PROVIDER_PKG"; fi

echo "== Selecting the provider"
if [[ -f "$CONFIG_FILE" ]]; then
  CONFIG_BACKUP="$STAGE_ROOT/config.yaml.previous"
  cp "$CONFIG_FILE" "$CONFIG_BACKUP"
else
  CONFIG_CREATED=true
fi
if [[ -n "$HERMES_CLI" ]]; then
  "$HERMES_CLI" config set memory.provider mnemosyne
elif [[ ! -f "$CONFIG_FILE" ]]; then
  mkdir -p "$(dirname "$CONFIG_FILE")"
  printf 'memory:\n  provider: mnemosyne\n' >"$CONFIG_FILE"
  note "created $CONFIG_FILE with memory.provider=mnemosyne"
fi
config_py check || fail "Hermes config does not select memory.provider=mnemosyne; refusing to report a successful install"

echo "== Verifying the provider registers"
"$VENV_PY" - "$PLUGIN_LINK" <<'PY' || fail "provider registration verification failed"
import importlib.util, pathlib, sys
path = pathlib.Path(sys.argv[1]).resolve()
spec = importlib.util.spec_from_file_location("_mnemosyne_install_verify", path / "__init__.py", submodule_search_locations=[str(path)])
mod = importlib.util.module_from_spec(spec); sys.modules[spec.name] = mod; spec.loader.exec_module(mod)
providers, commands = [], []
class Ctx:
    def register_memory_provider(self, p): providers.append(p)
    def register_cli_command(self, **kw): commands.append(kw)
    def register_tool(self, *a, **k): pass
    def register_hook(self, *a, **k): pass
mod.register(Ctx())
if len(providers) != 1 or providers[0].name != "mnemosyne":
    raise SystemExit(f"expected exactly one 'mnemosyne' provider, got {providers}")
if [c.get("name") for c in commands] != ["mnemosyne"]:
    raise SystemExit(f"expected exactly one 'mnemosyne' CLI command, got {commands}")
if not providers[0].is_available():
    raise SystemExit("provider is unavailable")
print(f"provider registered: {providers[0].name} (available)")
PY

if [[ -n "$HERMES_CLI" ]]; then
  echo "== Running doctor"
  "$HERMES_CLI" mnemosyne doctor --no-fix ||
    fail "hermes mnemosyne doctor --no-fix failed; refusing to report a successful install"
  DOCTOR_STATUS="passed"
else
  note "NOTE: no Hermes CLI was found; run 'hermes mnemosyne doctor --no-fix' yourself (it must exit 0)."
  DOCTOR_STATUS="not run (no Hermes CLI)"
fi
COMMITTED=true
rm -rf "$STAGE_ROOT"
STAGE_ROOT=""

echo "== Installing scheduled jobs"
if [[ "$NO_CRONS" == true ]]; then
  note "skipped (--no-crons); run scripts/maintenance/install-crons.sh later to add the daily backup job"
  CRONS_STATUS="skipped (--no-crons)"
elif [[ ! -f "$ROOT/scripts/maintenance/install-crons.sh" ]]; then
  note "NOTE: scripts/maintenance/install-crons.sh is missing from this checkout; skipping"
  CRONS_STATUS="skipped (install-crons.sh missing)"
elif HERMES_BIN="${HERMES_CLI:-hermes}" PYTHON_BIN="$VENV_PY" bash "$ROOT/scripts/maintenance/install-crons.sh"; then
  CRONS_STATUS="registered (scripts/maintenance/install-crons.sh --list)"
else
  note "WARNING: scheduled jobs could not be installed; run scripts/maintenance/install-crons.sh yourself"
  CRONS_STATUS="could not be installed (see above)"
fi

cat <<EOF

Installed.
  provider : mnemosyne active (doctor $DOCTOR_STATUS)
  jobs     : $CRONS_STATUS

Next:
  hermes mnemosyne stats
  # restart the gateway: provider code is cached per process
  # confirm the backup job: scripts/maintenance/install-crons.sh --list
Database (created on first write, not by this script): $DB_PATH
EOF
