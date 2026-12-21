#!/usr/bin/env bash
# Python test runner: one pytest run over tests/.
#
# Sets PYTHONPATH to this checkout's src/ and integrations/hermes-provider/ so
# the tests exercise the working tree, not an installed copy.
#
# Usage:
#   ./test-all.sh [--skip-llm] [--require-engine]
#
# --skip-llm      apply the pytest `not llm` marker filter (kept for
#                  backwards compatibility; all current tests are local)
# --require-engine kept for backwards compatibility; sets
#                  MNEMOSYNE_REQUIRE_ENGINE=1

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -z "${PYTHON_BIN:-}" ]]; then
  # Prefer python3 (the Linux default) and fall back to python (Windows).
  if command -v python3 >/dev/null 2>&1; then PYTHON_BIN=python3; else PYTHON_BIN=python; fi
fi
SKIP_LLM=false

while [[ $# -gt 0 ]]; do
  case "$1" in
  --skip-llm)
    SKIP_LLM=true
    shift
    ;;
  --require-engine)
    export MNEMOSYNE_REQUIRE_ENGINE=1
    shift
    ;;
  --help | -h)
    sed -n '2,16p' "$0"
    exit 0
    ;;
  *)
    printf 'Unknown option: %s\n' "$1" >&2
    exit 2
    ;;
  esac
done

cd "$ROOT"
if [[ ! -f pyproject.toml ]]; then
  printf 'Error: pyproject.toml not found at %s\n' "$ROOT" >&2
  exit 1
fi

# Build PYTHONPATH with the configured interpreter's native path separator.
# In Git Bash, the shell is POSIX-like while a Windows Python expects a
# semicolon-separated path list. Passing ROOT as an argument also lets MSYS
# convert it for that Python process; exporting the resulting value avoids
# Git Bash rewriting it as one path when Python is launched later.
export PYTHONPATH
PYTHONPATH="$("$PYTHON_BIN" -c 'import os, sys; from pathlib import Path; root = Path(sys.argv[1]); parts = [str(root / "src"), str(root / "integrations" / "hermes-provider")]; inherited = os.environ.get("PYTHONPATH", ""); parts.extend(inherited.split(os.pathsep) if inherited else []); print(os.pathsep.join(parts))' "$ROOT")"
export PYTHONPATH

printf '\n== Python unit tests ==\n'
pytest_args=(tests -q)
if [[ "$SKIP_LLM" == true ]]; then
  pytest_args+=(-m "not llm")
fi
"$PYTHON_BIN" -m pytest "${pytest_args[@]}"

if [[ "$SKIP_LLM" == true ]]; then
  printf '\nLLM-marked test filter applied (--skip-llm).\n'
else
  printf '\nPython test suite completed.\n'
fi
