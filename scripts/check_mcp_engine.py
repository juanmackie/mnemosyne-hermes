#!/usr/bin/env python3
"""Gate: the engine the MCP interpreter actually imports must be patched.

The Hermes provider engine is gated by ``hermes mnemosyne doctor``, but the
MCP server imports whatever its own interpreter resolves — on TrueNAS that
used to be a stale mixed-revision overlay shadowing the venv's patched
engine, and nothing checked it. This gate resolves the engine the way the
MCP process does (``import mnemosyne`` under the chosen interpreter), hashes
the manifest files under that package directory, and compares them with the
``patched_sha256`` digests in ``integrations/engine-patches/manifest.json``.
It also checks the shipped MCP wrapper does not put the overlay back on
``PYTHONPATH``.

    python3 scripts/check_mcp_engine.py [--python PY] [--manifest PATH] [--wrapper PATH]

Exit 0 with a one-line summary on a pass. Exit 1 listing every mismatch on
a failure. Skips loudly (exit 0) when the engine is genuinely absent or the
manifest is absent, so bare-venv CI stays green; under
``MNEMOSYNE_REQUIRE_ENGINE=1`` a missing engine is a failure instead, the
same convention as ``scripts/check_engine_contract.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_MANIFEST = ROOT / "integrations" / "engine-patches" / "manifest.json"
DEFAULT_WRAPPER = ROOT / "scripts" / "mcp-wrapper" / "mnemosyne-mcp-wrapper"
OVERLAY = "/opt/data/runtime-overlay"
REQUIRE_ENGINE = os.environ.get("MNEMOSYNE_REQUIRE_ENGINE", "0") == "1"


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _resolve_engine(python: str) -> str | None:
    """The ``mnemosyne`` package file the MCP interpreter imports, or None."""
    proc = subprocess.run(
        [python, "-c", "import mnemosyne; print(mnemosyne.__file__)"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        return None
    location = proc.stdout.strip()
    return location or None


def _wrapper_adds_overlay(wrapper: pathlib.Path) -> list[str]:
    """Lines in the wrapper that put the overlay on PYTHONPATH.

    The strip logic itself mentions the overlay path (it has to name what it
    removes), so a bare substring search would false-positive on the fix.
    Only lines that actually set PYTHONPATH to a value containing the overlay
    count: an export/assignment naming PYTHONPATH, or a case-pattern line is
    not an assignment and is ignored.
    """
    problems: list[str] = []
    try:
        lines = wrapper.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return [f"cannot read wrapper {wrapper}: {exc}"]
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if OVERLAY not in line:
            continue
        if "PYTHONPATH" in line and ("=" in line or "export" in line):
            problems.append(f"{wrapper}:{number}: {stripped}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--manifest", type=pathlib.Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--wrapper", type=pathlib.Path, default=DEFAULT_WRAPPER)
    args = parser.parse_args(argv)

    if not args.manifest.is_file():
        print(f"SKIP: manifest absent: {args.manifest}")
        return 0
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"FAIL: cannot read manifest {args.manifest}: {exc}", file=sys.stderr)
        return 1

    engine_file = _resolve_engine(args.python)
    if engine_file is None:
        if REQUIRE_ENGINE:
            print(
                "FAIL: MNEMOSYNE_REQUIRE_ENGINE=1 but the mnemosyne-memory "
                f"engine is not importable by {args.python}",
                file=sys.stderr,
            )
            return 1
        print(
            f"SKIP: mnemosyne engine not importable by {args.python} "
            "(install ./integrations/hermes-provider to run)"
        )
        return 0

    package_dir = pathlib.Path(engine_file).resolve().parent
    failures: list[str] = []
    checked = 0
    for relative, entry in (manifest.get("files") or {}).items():
        checked += 1
        target = package_dir / relative
        expected = entry.get("patched_sha256", "")
        if not target.is_file():
            failures.append(f"{relative}: missing under {package_dir}")
            continue
        actual = _sha256(target)
        if actual != expected:
            failures.append(
                f"{relative}: {actual[:8]} != manifest patched {expected[:8]}"
            )

    if args.wrapper.is_file():
        failures.extend(_wrapper_adds_overlay(args.wrapper))
    else:
        failures.append(f"wrapper missing: {args.wrapper}")

    if failures:
        print(f"FAIL: MCP engine mismatch ({len(failures)} problem(s)):", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print(
        f"check_mcp_engine: OK — engine at {engine_file}, "
        f"{checked} manifest files match, wrapper clean"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
