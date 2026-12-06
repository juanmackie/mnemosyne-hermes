#!/usr/bin/env bash
# Check for, and optionally apply, a mnemosyne-hermes update.
#
#   scripts/update.sh [--check]                     tell me if an update exists (default; changes nothing)
#   scripts/update.sh --apply [-- INSTALL_ARGS...]  fast-forward the checkout, re-run ./install.sh --yes, verify
#
# Options:
#   --remote NAME   git remote to read (default: origin)
#   --quiet         print nothing when already up to date (for scheduled, deliver-stdout jobs)
#   --branch NAME   branch to follow (default: main); the checkout must be on it for --apply
#   INSTALL_ARGS    passed to ./install.sh after --yes, e.g. --venv DIR --hermes-home DIR
#
# Exit status:
#   0   up to date, or the update was applied and verified
#   10  --check only: an update is available (the commit list is printed)
#   1   failure; an --apply that fails after the fast-forward is rolled back
#   2   usage error
#
# --apply runs the installer from the fetched commits, so only schedule it for
# a remote you trust. It refuses to run on a dirty tree, never merges (fast-forward
# only), never touches the memory database, and restores the previous commit and
# install when the install or `hermes mnemosyne doctor --no-fix` fails.
# Restart the Hermes gateway after an applied update: Hermes caches the loaded
# provider module for the life of the process.
#
# Install-state stamp (issue #72): after a successful --apply, the installed
# revision is recorded in <git-dir>/mnemosyne-install-state.json (commit,
# manifest_sha256, timestamp). "Up to date" is not decided by git refs alone:
# a checkout that was fast-forwarded by hand (or by another tool) without
# running the installer still has the old engine installed, so --check
# reports the stamp delta and exits 10, and --apply installs the current
# checkout and writes the stamp. A checkout with no stamp at all (fresh clone
# or pre-stamp install) is treated as up to date by --check, and --apply
# installs once and stamps, so the next run can tell. The stamp is never
# committed; it lives beside the update lock in the git directory.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE=origin
BRANCH=main
MODE=check
QUIET=false
INSTALL_ARGS=()

usage() { sed -n '2,35p' "$0"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
  --check) MODE=check ;;
  --apply) MODE=apply ;;
  --quiet) QUIET=true ;;
  --remote)
    [[ $# -ge 2 ]] || { echo "ERROR: --remote needs a value" >&2; exit 2; }
    REMOTE="$2"
    shift
    ;;
  --branch)
    [[ $# -ge 2 ]] || { echo "ERROR: --branch needs a value" >&2; exit 2; }
    BRANCH="$2"
    shift
    ;;
  --)
    shift
    INSTALL_ARGS=("$@")
    break
    ;;
  -h | --help)
    usage
    exit 0
    ;;
  *)
    echo "ERROR: unknown option: $1" >&2
    usage >&2
    exit 2
    ;;
  esac
  shift
done

cd "$ROOT"
git rev-parse --git-dir >/dev/null 2>&1 || {
  echo "ERROR: $ROOT is not a git checkout; clone the repository to use updates" >&2
  exit 1
}

# One run at a time: a scheduler can fire again before a slow install finishes.
GIT_DIR="$(git rev-parse --git-dir)"
case "$GIT_DIR" in
  /*) ;;
  *) GIT_DIR="$ROOT/$GIT_DIR" ;;
esac
LOCK="$GIT_DIR/mnemosyne-update.lock"
STATE_FILE="$GIT_DIR/mnemosyne-install-state.json"

# Install-state stamp (issue #72). See the header comment.
manifest_sha256() {
  local manifest="$ROOT/integrations/engine-patches/manifest.json"
  [[ -f "$manifest" ]] || { printf ''; return 0; }
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$manifest" | awk '{ print $1 }'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$manifest" | awk '{ print $1 }'
  else
    printf ''
  fi
}

stamp_commit() {
  [[ -f "$STATE_FILE" ]] || return 1
  sed -n 's/.*"commit": *"\([0-9a-f]*\)".*/\1/p' "$STATE_FILE" | head -n 1
}

write_stamp() {
  local commit manifest timestamp
  commit="$(git rev-parse HEAD)"
  manifest="$(manifest_sha256)"
  timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || printf '')"
  printf '{"commit": "%s", "manifest_sha256": "%s", "timestamp": "%s"}\n' \
    "$commit" "$manifest" "$timestamp" >"$STATE_FILE"
}

# MSYS/MinGW `kill` only knows emulated PIDs, so consult the process table too
# (column 1 emulated PID, column 4 native Windows PID). Same rule as install.sh.
pid_is_alive() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  if kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  ps -W 2>/dev/null | awk -v p="$pid" '$1 == p || $4 == p { found = 1 } END { exit !found }'
}

LOCK_ACQUIRED=false
for _ in 1 2 3; do
  if mkdir "$LOCK" 2>/dev/null; then
    # A contender may have removed an empty stale directory between mkdir and
    # this write. Verify ownership before any fetch or checkout mutation.
    printf '%s\n' "$$" >"$LOCK/pid" 2>/dev/null || true
    if [[ "$(cat "$LOCK/pid" 2>/dev/null || true)" == "$$" ]]; then
      LOCK_ACQUIRED=true
      break
    fi
    continue
  fi

  OWNER="$(cat "$LOCK/pid" 2>/dev/null || true)"
  if pid_is_alive "$OWNER"; then
    echo "ERROR: another update is running (pid $OWNER, lock: $LOCK)" >&2
    exit 1
  fi
  # No live owner means a previous process died before its EXIT trap. Remove
  # only the known owner file and directory; rmdir arbitrates concurrent
  # reclaimers, and the ownership check above catches a lost mkdir race.
  rm -f "$LOCK/pid" 2>/dev/null || true
  rmdir "$LOCK" 2>/dev/null || true
done
if [[ "$LOCK_ACQUIRED" != true ]]; then
  echo "ERROR: could not acquire update lock (lock: $LOCK)" >&2
  exit 1
fi
trap 'if [[ "$(cat "$LOCK/pid" 2>/dev/null || true)" == "$$" ]]; then rm -f "$LOCK/pid"; rmdir "$LOCK" 2>/dev/null || true; fi' EXIT

git fetch --quiet "$REMOTE" "$BRANCH" || {
  echo "ERROR: could not fetch $REMOTE $BRANCH" >&2
  exit 1
}
HEAD_SHA="$(git rev-parse HEAD)"
REMOTE_SHA="$(git rev-parse FETCH_HEAD)"

# True when HEAD already matches the remote but the installer still has to
# run for this checkout (issue #72: stamp missing or behind). The
# fast-forward below is then a no-op and the install still happens.
NEED_INSTALL=false
if [[ "$HEAD_SHA" == "$REMOTE_SHA" ]] || git merge-base --is-ancestor "$REMOTE_SHA" "$HEAD_SHA"; then
  # Git refs alone cannot tell whether the installer ran for this checkout
  # (issue #72): a hand fast-forward leaves the old engine installed.
  STAMP_COMMIT="$(stamp_commit 2>/dev/null || true)"
  if [[ -n "$STAMP_COMMIT" && "$STAMP_COMMIT" != "$HEAD_SHA" ]]; then
    echo "Installed revision differs: installed $(git rev-parse --short "$STAMP_COMMIT" 2>/dev/null || printf '%s' "$STAMP_COMMIT"), checkout $(git rev-parse --short HEAD)."
    if [[ "$MODE" == check ]]; then
      echo "Apply it with: scripts/update.sh --apply"
      exit 10
    fi
    NEED_INSTALL=true
  elif [[ -z "$STAMP_COMMIT" ]]; then
    # No stamp: fresh clone or pre-stamp install. --check keeps reporting
    # up to date; --apply installs once and stamps, so the next run can tell.
    if [[ "$MODE" == check ]]; then
      [[ "$QUIET" == true ]] || echo "mnemosyne-hermes is up to date at $(git rev-parse --short HEAD)."
      exit 0
    fi
    NEED_INSTALL=true
  else
    [[ "$QUIET" == true ]] || echo "mnemosyne-hermes is up to date at $(git rev-parse --short HEAD)."
    exit 0
  fi
fi
if [[ "$NEED_INSTALL" != true ]]; then
  if ! git merge-base --is-ancestor "$HEAD_SHA" "$REMOTE_SHA"; then
    echo "ERROR: local history has diverged from $REMOTE/$BRANCH; resolve it by hand" >&2
    exit 1
  fi

  COUNT="$(git rev-list --count "$HEAD_SHA..$REMOTE_SHA")"
  echo "Update available: $COUNT new commit(s), $(git rev-parse --short "$HEAD_SHA") -> $(git rev-parse --short "$REMOTE_SHA")"
  git log --oneline --max-count=20 "$HEAD_SHA..$REMOTE_SHA"

  if [[ "$MODE" == check ]]; then
    echo "Apply it with: scripts/update.sh --apply"
    exit 10
  fi
fi

[[ "$(git rev-parse --abbrev-ref HEAD)" == "$BRANCH" ]] || {
  echo "ERROR: checkout is not on branch $BRANCH; refusing to update" >&2
  exit 1
}
[[ -z "$(git status --porcelain --untracked-files=no)" ]] || {
  echo "ERROR: tracked files have local changes; refusing to update" >&2
  exit 1
}

# Locate the Hermes CLI the installer targets: the --venv one, else PATH.
HERMES_BIN=""
for ((i = 0; i < ${#INSTALL_ARGS[@]}; i++)); do
  if [[ "${INSTALL_ARGS[i]}" == --venv && $((i + 1)) -lt ${#INSTALL_ARGS[@]} ]]; then
    for candidate in "${INSTALL_ARGS[i + 1]}/bin/hermes" "${INSTALL_ARGS[i + 1]}/Scripts/hermes.exe"; do
      if [[ -x "$candidate" ]]; then HERMES_BIN="$candidate"; fi
    done
  fi
done
[[ -n "$HERMES_BIN" ]] || HERMES_BIN="$(command -v hermes || true)"

install_and_verify() {
  # ${arr[@]+...}: an empty array is an unbound variable under `set -u` on bash < 4.4
  bash ./install.sh --yes ${INSTALL_ARGS[@]+"${INSTALL_ARGS[@]}"} || return 1
  if [[ -n "$HERMES_BIN" ]]; then
    "$HERMES_BIN" mnemosyne doctor --no-fix || return 1
  else
    echo "NOTE: hermes not found; run 'hermes mnemosyne doctor --no-fix' yourself"
  fi
}

git merge --ff-only --quiet "$REMOTE_SHA"
if install_and_verify; then
  write_stamp || echo "WARNING: installed, but could not write $STATE_FILE" >&2
  echo "Updated to $(git rev-parse --short HEAD). Restart the Hermes gateway to load it."
  exit 0
fi

echo "ERROR: install or verification failed; restoring $(git rev-parse --short "$HEAD_SHA")" >&2
git reset --hard --quiet "$HEAD_SHA"
if install_and_verify >&2; then
  write_stamp || echo "WARNING: restored install, but could not write $STATE_FILE" >&2
else
  echo "ERROR: the restored install also failed verification; run ./install.sh by hand" >&2
fi
exit 1
