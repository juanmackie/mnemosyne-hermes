#!/bin/bash
# checks.sh — registry of repo gates that `pytest tests` does not run.
#
# The rule: if a check is a pytest test under tests/, `./test-all.sh` already
# runs it, and listing it here too would run it twice in CI. Only non-pytest
# gates (shell/version/secret checks, a test module pytest cannot collect, and
# the engine-contract wrapper that must honour MNEMOSYNE_REQUIRE_ENGINE) belong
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
# Every tracked shell entrypoint must be executable in the index (#87).
# Callers run these by path (cron wrappers, ./scripts/update.sh, the MCP
# wrapper), so a 100644 mode fails with Permission denied on a fresh checkout
# while `bash script.sh` masks it locally. The index mode is what ships; a
# local chmod +x is not evidence. Every *.sh is checked, plus extensionless
# entrypoints whose shebang names a shell (the MCP wrapper has no extension).
check_exec_bits() {
    local entry mode path first count=0 bad=0
    while IFS= read -r -d '' entry; do
        mode="${entry%% *}"
        path="${entry#*$'\t'}"
        first="$(head -n 1 -- "$path" 2>/dev/null || true)"
        if [[ "$path" != *.sh ]]; then
            # Extensionless entrypoints: select by shell shebang only, so the
            # MCP wrapper is covered without touching python scripts. Every
            # *.sh stays in scope regardless of its shebang, as before.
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
# The Self-Improvement Memory ledger (research/sim.json): schema shape, unique
# ids, aliases that point at real problems, predictions written before their
# evaluation, and fixed/missed as subsets of the prediction. A ledger the gate
# cannot parse fails; it is never read as empty. The loop's own mechanics
# (predict -> evaluate -> record) are pytest cases in tests/test_sim_ledger.py.
run "$PYTHON_BIN" scripts/sim.py validate
# Strict when MNEMOSYNE_REQUIRE_ENGINE=1: a missing engine fails instead of
# skipping. The plain test file is also collected by `pytest tests`; this
# wrapper is what the engine-contract CI job depends on.
run "$PYTHON_BIN" scripts/check_engine_contract.py
# The MCP server imports whatever its own interpreter resolves, not the
# provider engine doctor gates: hash that engine against the manifest and
# fail loudly if the wrapper puts the stale overlay back on PYTHONPATH.
# Skips (loudly) without the engine, like the other engine-backed lanes.
run "$PYTHON_BIN" scripts/check_mcp_engine.py
# Memory-quality scorecard: proves the instrument (deterministic corpus, A/A
# control, admission-floor revert detection) on a small held-out split. It is a
# gate on the *instrument*, not on product quality; quality is reported weekly
# by the upstream-drift workflow. Skips (loudly) without the engine, like the
# other engine-backed lanes.
run bash scripts/check_scorecard.sh

if [ "$failed" -gt 0 ]; then
    echo "FAILED: $failed gate(s)"
    exit 1
fi
echo "ALL PASS"
