#!/usr/bin/env bash
# One version source. The distribution has exactly one version literal —
# `mnemosyne_lite.__version__` — which pyproject.toml reads dynamically. This
# gate fails if a second literal appears, if that wiring breaks, or if the
# README drifts from it.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

fail=0
err() {
  echo "VERSION DRIFT: $*" >&2
  fail=1
}

LITE_VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' src/mnemosyne_lite/__init__.py | head -1)"
README_VERSION="$(sed -n 's/^\*\*Current Version\*\*: *\(.*\)$/\1/p' README.md | head -1)"

[[ -n "$LITE_VERSION" ]] || err "no __version__ in src/mnemosyne_lite/__init__.py"
if grep -qE '^version = ".+"' pyproject.toml; then
  err "pyproject.toml carries a literal version again; keep it dynamic"
fi
grep -qE '^dynamic = \["version"\]' pyproject.toml ||
  err "pyproject.toml does not declare dynamic version"
grep -qF 'attr = "mnemosyne_lite.__version__"' pyproject.toml ||
  err "pyproject.toml dynamic version does not read mnemosyne_lite.__version__"
[[ -n "$README_VERSION" ]] || err "README.md has no '**Current Version**:' line"
[[ "$LITE_VERSION" == "$README_VERSION" ]] ||
  err "mnemosyne_lite ($LITE_VERSION) != README Current Version ($README_VERSION)"

# The documented contract: the literal appears nowhere else under
# src/mnemosyne_lite/. A hardcoded copy in a module would be a second version
# source the dynamic pyproject wiring cannot see.
if [[ -n "$LITE_VERSION" ]]; then
  version_lines="$(grep -cE '^__version__ = "' src/mnemosyne_lite/__init__.py || true)"
  [[ "$version_lines" -eq 1 ]] || err "expected exactly one __version__ line, found $version_lines"
  hits="$(grep -rnIF -- "$LITE_VERSION" src/mnemosyne_lite || true)"
  unexpected="$(printf '%s\n' "$hits" | grep -v '^src/mnemosyne_lite/__init__.py:[0-9]*:__version__ = ' || true)"
  [[ -z "$unexpected" ]] || err "second version literal under src/mnemosyne_lite/: $unexpected"
fi

if [[ "$fail" -ne 0 ]]; then
  exit 1
fi
echo "version sources agree: v$LITE_VERSION"
