#!/bin/bash
# checks.sh — registry of repo gates that `pytest tests` does not run.
#
# The rule: if a check is a pytest test under tests/, `./test-all.sh` already
# runs it, and listing it here too would run it twice in CI. Only non-pytest
# gates (shell/version/secret checks and the two unified eval gates) belong
# in this file. A gate that is in neither place is invisible.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# One interpreter default for every gate, matching test-all.sh: python3 where
# it exists, python on Windows.
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || command -v python)}"

failed=0
run() {
    echo "=== $* ==="
    if "$@"; then
        echo "PASS: $*"
    else
        echo "FAIL: $*"
        failed=$((failed + 1))
    fi
}

run bash scripts/check_version_drift.sh
run bash scripts/check_no_secrets.sh

# Every tracked shell entrypoint must be executable in the index.
# Callers run these by path (cron wrappers, ./install.sh, ./scripts/update.sh,
# ./test-all.sh), so a 100644 mode fails with Permission denied on a fresh
# checkout while `bash script.sh` masks it locally. The index mode is what
# ships; a local chmod +x is not evidence.
check_exec_bits() {
    local entry mode path first count=0 bad=0
    while IFS= read -r -d '' entry; do
        mode="${entry%% *}"
        path="${entry#*$'\t'}"
        first="$(head -n 1 -- "$path" 2>/dev/null || true)"
        if [[ "$path" != *.sh ]]; then
            # Extensionless entrypoints: only files with a shell shebang.
            [[ "$first" == '#!'* ]] || continue
            [[ "$first" =~ [[:space:]/][a-zA-Z0-9._-]*sh([[:space:]]|$) ]] || continue
        fi
        count=$((count + 1))
        if [[ "$mode" != "100755" ]]; then
            echo "NOT EXECUTABLE: $mode $path" >&2
            bad=1
        fi
    done < <(git ls-files -s -z)
    if [[ "$count" -eq 0 ]]; then
        echo "EXEC-BIT GATE SAW NO SHELL FILES: git index empty or unreadable" >&2
        return 1
    fi
    return "$bad"
}
run check_exec_bits

# Unified eval gate for both targets: the lite surface and the native provider.
run "$PYTHON_BIN" bench/eval.py --target lite --gate --strict-v4
run "$PYTHON_BIN" bench/eval.py --target provider --gate --strict-v4

if [ "$failed" -gt 0 ]; then
    echo "FAILED: $failed gate(s)"
    exit 1
fi
echo "ALL PASS"
