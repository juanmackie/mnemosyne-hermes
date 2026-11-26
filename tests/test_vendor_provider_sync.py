"""Regression tests for scripts/vendor-provider-sync.sh.

A vendored file that never existed upstream must report as `LOCAL ADDITION`, not
as `REMOVED UPSTREAM`: the old label made a healthy snapshot look drifted and
misled triage (issue #58). The list is read from VENDORED_FROM.json
`local_additions`, so these tests also hold that list to the real snapshot.

    pytest tests/test_vendor_provider_sync.py -q
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "integrations" / "hermes-provider"
PACKAGE = VENDOR / "hermes_memory_provider"
MANIFEST = json.loads((VENDOR / "VENDORED_FROM.json").read_text(encoding="utf-8"))
LOCAL_ADDITIONS = [Path(rel).name for rel in MANIFEST["local_additions"]]
# Point the gate at another revision of the script to prove it fails there.
SCRIPT = Path(os.environ.get("VENDOR_SYNC_SCRIPT", ROOT / "scripts" / "vendor-provider-sync.sh"))

LABEL = re.compile(
    r"^\s*(?P<label>same|DIFFERS|LOCAL ADDITION|REMOVED UPSTREAM|NEW UPSTREAM)"
    r"\s+(?P<name>[\w.]+\.py)\b"
)


def _report(output: str) -> list[tuple[str, str]]:
    """(label, file name) for each per-file line the script printed."""
    entries = []
    for line in output.splitlines():
        match = LABEL.match(line)
        if match:
            entries.append((match.group("label"), match.group("name")))
    return entries


def _upstream(root: Path, *, extra: tuple[str, ...] = (), drop: tuple[str, ...] = ()) -> Path:
    """An upstream copy: the vendored tree minus local additions, plus `extra`."""
    package = root / "upstream" / "hermes_memory_provider"
    package.mkdir(parents=True)
    for path in PACKAGE.glob("*.py"):
        if path.name in LOCAL_ADDITIONS or path.name in drop:
            continue
        shutil.copyfile(path, package / path.name)
    for name in extra:
        (package / name).write_text("# upstream only\n", encoding="utf-8")
    return package.parent


def _run(script: Path, target: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_local_additions_report_as_local_additions_and_are_not_drift(tmp_path):
    result = _run(SCRIPT, _upstream(tmp_path))
    report = _report(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REMOVED UPSTREAM" not in [label for label, _ in report], result.stdout
    labels = {name: label for label, name in report}
    for name in LOCAL_ADDITIONS:
        assert labels[name] == "LOCAL ADDITION", result.stdout
    assert len(report) == len(MANIFEST["files"]), result.stdout
    assert set(labels.values()) == {"same", "LOCAL ADDITION"}, result.stdout


def test_removed_upstream_file_is_still_drift(tmp_path):
    result = _run(SCRIPT, _upstream(tmp_path, drop=("audit.py",)))
    report = _report(result.stdout)
    assert result.returncode == 1, result.stdout + result.stderr
    assert ("REMOVED UPSTREAM", "audit.py") in report
    assert ("LOCAL ADDITION", "configuration.py") in report


def test_new_upstream_file_is_still_drift(tmp_path):
    result = _run(SCRIPT, _upstream(tmp_path, extra=("brand_new.py",)))
    assert result.returncode == 1, result.stdout + result.stderr
    assert ("NEW UPSTREAM", "brand_new.py") in _report(result.stdout)


def test_unreadable_manifest_fails_loudly(tmp_path):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    vendor = root / "integrations" / "hermes-provider"
    package = vendor / "hermes_memory_provider"
    package.mkdir(parents=True)
    shutil.copyfile(SCRIPT, root / "scripts" / "vendor-provider-sync.sh")
    shutil.copyfile(PACKAGE / "audit.py", package / "audit.py")
    (vendor / "VENDORED_FROM.json").write_text("{not json", encoding="utf-8")

    result = _run(root / "scripts" / "vendor-provider-sync.sh", _upstream(tmp_path))
    assert result.returncode == 2, result.stdout + result.stderr
    assert "local_additions" in result.stderr
    assert result.stdout == ""
