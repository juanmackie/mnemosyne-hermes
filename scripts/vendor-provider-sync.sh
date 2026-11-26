#!/usr/bin/env bash
# Diff the vendored Hermes provider against an upstream copy/wheel extraction.
#
# VENDORED_FROM.json lists the provider files that never existed upstream
# ("local_additions"). Those report as LOCAL ADDITION and are not drift. Every
# other vendored file absent upstream reports as REMOVED UPSTREAM and is drift.
#
# A re-vendor or engine pin change must pass ./test-all.sh --require-engine
# (the engine-backed contract lane) before it is accepted.
#
# Exit status:
#   0  no drift: each vendored file matches upstream or is a local addition
#   1  drift found (per-file report printed) — triage via PATCHES.md
#   2  usage error, unusable target, or unreadable VENDORED_FROM.json
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENDORED="$ROOT/integrations/hermes-provider/hermes_memory_provider"
MANIFEST="$ROOT/integrations/hermes-provider/VENDORED_FROM.json"
PYTHON_BIN="${PYTHON_BIN:-python3}"

usage() {
    cat <<'EOF'
Usage:
  scripts/vendor-provider-sync.sh /path/to/site-packages/hermes_memory_provider
  scripts/vendor-provider-sync.sh /path/to/extracted/wheel

Per-file labels:
  same              byte-identical to upstream
  DIFFERS           local patches, or an upstream change
  LOCAL ADDITION    declared in VENDORED_FROM.json "local_additions"; never upstream
  REMOVED UPSTREAM  absent upstream and not a declared local addition (drift)
  NEW UPSTREAM      upstream only, missing from the snapshot (drift)

Exit status:
  0  no drift
  1  drift found (triage via PATCHES.md)
  2  usage error, unusable target, or unreadable VENDORED_FROM.json
EOF
}

if [[ $# -ne 1 ]]; then
    usage
    exit 2
fi

TARGET="$1"
# Accept either the package dir itself or a tree containing it.
if [[ -d "$TARGET/hermes_memory_provider" && ! -f "$TARGET/__init__.py" ]]; then
    TARGET="$TARGET/hermes_memory_provider"
fi
if [[ ! -f "$TARGET/__init__.py" ]]; then
    printf 'Error: %s does not look like the hermes_memory_provider package\n' "$1" >&2
    exit 2
fi

# The local-addition list is owned by the manifest, so the report cannot hold a
# second copy of it. A manifest this script cannot read is a hard error: a clean
# report from an unread list would call every local addition a removal. The key
# is required: only an explicit empty list means "no local additions".
if [[ ! -f "$MANIFEST" ]]; then
    printf 'Error: manifest not found: %s\n' "$MANIFEST" >&2
    exit 2
fi
if ! additions="$(
    "$PYTHON_BIN" - "$MANIFEST" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        manifest = json.load(handle)
    if not isinstance(manifest, dict):
        raise ValueError("manifest is not a JSON object")
    if "local_additions" not in manifest:
        raise ValueError("missing local_additions")
    entries = manifest["local_additions"]
    if not isinstance(entries, list):
        raise ValueError("local_additions is not a list")
    for entry in entries:
        if not isinstance(entry, str) or not entry.endswith(".py"):
            raise ValueError(f"invalid local addition: {entry!r}")
        name = entry.rsplit("/", 1)[-1]
        if name in {"", ".", ".."}:
            raise ValueError(f"invalid local addition: {entry!r}")
        print(name)
except (OSError, ValueError) as error:  # json.JSONDecodeError is a ValueError
    sys.stderr.write(f"{error}\n")
    sys.exit(1)
PY
)"; then
    printf 'Error: cannot read local_additions from %s\n' "$MANIFEST" >&2
    exit 2
fi

is_local_addition() {
    printf '%s\n' "$additions" | grep -qxF -- "$1"
}

drift=0
printf 'vendored: %s\nupstream: %s\n\n' "$VENDORED" "$TARGET"

for f in "$VENDORED"/*.py; do
    name="$(basename "$f")"
    if [[ ! -f "$TARGET/$name" ]]; then
        if is_local_addition "$name"; then
            printf '  LOCAL ADDITION    %s\n' "$name"
        else
            printf '  REMOVED UPSTREAM  %s\n' "$name"
            drift=1
        fi
        continue
    fi
    if cmp -s "$f" "$TARGET/$name"; then
        printf '  same              %s\n' "$name"
    else
        printf '  DIFFERS           %s  (%s lines differ)\n' \
            "$name" "$(diff "$f" "$TARGET/$name" | grep -c '^[<>]' || true)"
        drift=1
    fi
done

for f in "$TARGET"/*.py; do
    name="$(basename "$f")"
    [[ -f "$VENDORED/$name" ]] || { printf '  NEW UPSTREAM      %s\n' "$name"; drift=1; }
done

if [[ "$drift" -eq 0 ]]; then
    printf '\nNo drift: the snapshot matches upstream, apart from declared local additions.\n'
    exit 0
fi

cat <<'EOF'

Drift found. For each line above:
  - upstream-only change   -> re-vendor the file and update VENDORED_FROM.json
  - local patch still needed -> re-apply it with '# LOCAL PATCH:' + a PATCHES.md entry
  - new local need          -> add the marker and the entry
  - a file that never existed upstream -> add it to VENDORED_FROM.json "local_additions"
Then run: python tests/test_vendored_provider.py
EOF
exit 1
