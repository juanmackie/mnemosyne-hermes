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
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="vendor-provider-sync.sh is a POSIX shell script; Windows cannot exec it",
)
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


def _stub_repo(root: Path, manifest_text: str) -> Path:
    """A copy of the script next to a snapshot and the given manifest text."""
    (root / "scripts").mkdir(parents=True)
    vendor = root / "integrations" / "hermes-provider"
    package = vendor / "hermes_memory_provider"
    package.mkdir(parents=True)
    script = root / "scripts" / "vendor-provider-sync.sh"
    shutil.copyfile(SCRIPT, script)
    for path in PACKAGE.glob("*.py"):
        shutil.copyfile(path, package / path.name)
    (vendor / "VENDORED_FROM.json").write_text(manifest_text, encoding="utf-8")
    return script


def test_unreadable_manifest_fails_loudly(tmp_path):
    script = _stub_repo(tmp_path / "repo", "{not json")

    result = _run(script, _upstream(tmp_path))
    assert result.returncode == 2, result.stdout + result.stderr
    assert "local_additions" in result.stderr
    assert result.stdout == ""


def test_manifest_without_local_additions_fails_loudly(tmp_path):
    # A missing key is not "no local additions": reading it as empty would
    # report every local addition as a removal. Only an explicit [] says that.
    script = _stub_repo(tmp_path / "repo", json.dumps({"files": {}}))

    result = _run(script, _upstream(tmp_path))
    assert result.returncode == 2, result.stdout + result.stderr
    assert "local_additions" in result.stderr
    assert result.stdout == ""


def test_empty_local_additions_list_is_accepted(tmp_path):
    script = _stub_repo(tmp_path / "repo", json.dumps({"files": {}, "local_additions": []}))
    upstream = _upstream(tmp_path)
    # Every vendored file is upstream once the local additions are dropped.
    for name in LOCAL_ADDITIONS:
        shutil.copyfile(PACKAGE / name, upstream / "hermes_memory_provider" / name)

    result = _run(script, upstream)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REMOVED UPSTREAM" not in result.stdout
    assert "LOCAL ADDITION" not in result.stdout
