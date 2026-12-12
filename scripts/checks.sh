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
# Every tracked shell script must be executable in the index (#87). Callers
# run these by path (cron wrappers, ./scripts/update.sh), so a 100644 mode
# fails with Permission denied on a fresh checkout while `bash script.sh`
# masks it locally. The index mode is what ships; a local chmod +x is not
# evidence. No exceptions: every tracked *.sh carries a shebang and none is
# sourced.
check_exec_bits() {
    local mode _sha _stage path count=0 bad=0
    while read -r mode _sha _stage path; do
        count=$((count + 1))
        if [[ "$mode" != "100755" ]]; then
            echo "NOT EXECUTABLE: $mode $path" >&2
            bad=1
        fi
    done < <(git ls-files -s -- '*.sh')
    if [[ "$count" -eq 0 ]]; then
        echo "EXEC-BIT GATE SAW NO .sh FILES: git pathspec broken or empty index" >&2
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
run "${PYTHON_BIN:-python3}" scripts/sim.py validate
# Strict when MNEMOSYNE_REQUIRE_ENGINE=1: a missing engine fails instead of
# skipping. The plain test file is also collected by `pytest tests`; this
# wrapper is what the engine-contract CI job depends on.
run "${PYTHON_BIN:-python3}" scripts/check_engine_contract.py
# The MCP server imports whatever its own interpreter resolves, not the
# provider engine doctor gates: hash that engine against the manifest and
# fail loudly if the wrapper puts the stale overlay back on PYTHONPATH.
# Skips (loudly) without the engine, like the other engine-backed lanes.
run "${PYTHON_BIN:-python3}" scripts/check_mcp_engine.py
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
