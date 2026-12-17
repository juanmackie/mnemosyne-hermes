#!/usr/bin/env python3
"""Check PyPI for upstream releases this repo cares about, and report drift.

Two upstreams matter here:

* ``mnemosyne-memory`` — the engine, and the source of the vendored
  ``hermes_memory_provider`` snapshot. A new release means the snapshot should
  be re-checked with ``scripts/vendor-provider-sync.sh``. A major version
  declared in ``VENDORED_FROM.json``'s ``upstream_policy.deferred_engine_majors``
  is reported informationally; the drift check and latest-engine contract
  resolve the newest non-deferred release instead.
* ``hermes-agent`` — Hermes itself. There is no supported version range; the
  newest release is reported for information, and the upstream-drift workflow
  runs the onboarding smoke against it.

The script is stdlib-only, so it runs anywhere Python does. It downloads the
new wheel directly from the PyPI JSON API rather than shelling out to pip.

    python scripts/upstream-drift-check.py
    python scripts/upstream-drift-check.py --json      # machine-readable

Exit status:
    0  nothing to do: both upstreams are at the versions this repo expects
    1  something to look at (the report says what)
    2  the check itself could not run (network, malformed response)
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

ROOT = pathlib.Path(__file__).resolve().parent.parent
VENDORED = ROOT / "integrations" / "hermes-provider" / "hermes_memory_provider"
MANIFEST = ROOT / "integrations" / "hermes-provider" / "VENDORED_FROM.json"
SYNC_SCRIPT = ROOT / "scripts" / "vendor-provider-sync.sh"
MAX_WHEEL_BYTES = 256 * 1024 * 1024
MAX_PROVIDER_BYTES = 16 * 1024 * 1024
MAX_PROVIDER_FILES = 512

PYPI = "https://pypi.org/pypi/{name}/json"


def _pypi_payload(name: str) -> dict:
    try:
        with urllib.request.urlopen(PYPI.format(name=name), timeout=30) as response:
            payload = json.load(response)
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        raise RuntimeError(f"could not read {name} from PyPI: {e}") from e
    if not isinstance(payload, dict) or not isinstance(payload.get("info"), dict):
        raise RuntimeError(f"{name} returned an invalid PyPI response")
    return payload


def _choose_wheel(name: str, version: str, urls: object) -> str:
    if not isinstance(urls, list):
        raise RuntimeError(f"{name} {version} returned an invalid file list")
    wheels = [
        entry
        for entry in urls
        if isinstance(entry, dict)
        and entry.get("packagetype") == "bdist_wheel"
        and isinstance(entry.get("url"), str)
        and isinstance(entry.get("filename"), str)
    ]
    if not wheels:
        raise RuntimeError(f"{name} {version} publishes no wheel")
    # Prefer a pure-Python wheel; the provider package is not compiled.
    wheels.sort(key=lambda entry: "py3-none-any" not in entry["filename"])
    return wheels[0]["url"]


def latest_release(name: str) -> dict:
    """Latest version and its wheel URL, from the PyPI JSON API."""
    payload = _pypi_payload(name)
    version = payload["info"].get("version")
    if (
        not isinstance(version, str)
        or re.fullmatch(r"[0-9][A-Za-z0-9.!+_-]{0,127}", version) is None
    ):
        raise RuntimeError(f"{name} returned an invalid PyPI version")
    return {
        "name": name,
        "version": version,
        "wheel": _choose_wheel(name, version, payload.get("urls")),
    }


def stable_release_version(version: str) -> bool:
    """True for a plain numeric stable version (no pre/post suffixes)."""
    return re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version) is not None


def latest_supported_release(name: str, deferred_majors: tuple[int, ...]) -> dict:
    """Newest stable wheel whose major version is not deferred by policy."""
    payload = _pypi_payload(name)
    releases = payload.get("releases")
    if not isinstance(releases, dict):
        raise RuntimeError(f"{name} returned no release index")
    candidates: list[tuple[tuple[int, ...], str, object]] = []
    for version, files in releases.items():
        if (
            not isinstance(version, str)
            or not stable_release_version(version)
            or _version_tuple(version)[0] in deferred_majors
            or not isinstance(files, list)
        ):
            continue
        candidates.append((_version_tuple(version), version, files))
    if not candidates:
        raise RuntimeError(
            f"{name} publishes no stable wheel outside deferred majors {deferred_majors}"
        )
    _, version, files = max(candidates, key=lambda item: item[0])
    return {"name": name, "version": version, "wheel": _choose_wheel(name, version, files)}


def vendored_engine_version() -> str:
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        return manifest["source"]["version"]
    except (OSError, json.JSONDecodeError, KeyError) as e:
        raise RuntimeError(f"could not read {MANIFEST}: {e}") from e


def deferred_engine_majors() -> tuple[int, ...]:
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        majors = manifest["upstream_policy"]["deferred_engine_majors"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as e:
        raise RuntimeError(f"could not read upstream_policy from {MANIFEST}: {e}") from e
    if not isinstance(majors, list) or any(
        not isinstance(major, int) or isinstance(major, bool) or major < 0 for major in majors
    ):
        raise RuntimeError(
            f"{MANIFEST} upstream_policy.deferred_engine_majors must be a list of "
            "non-negative integers"
        )
    return tuple(majors)


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", version)
    return tuple(int(part) for part in parts) or (0,)


def download_wheel(url: str, into: pathlib.Path) -> pathlib.Path:
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise RuntimeError("PyPI returned an invalid wheel URL") from exc
    if (
        parsed.scheme != "https"
        or parsed.hostname != "files.pythonhosted.org"
        or parsed.port is not None
        or not parsed.path.endswith(".whl")
    ):
        raise RuntimeError("untrusted wheel URL; expected an HTTPS PyPI file URL")
    filename = PurePosixPath(parsed.path).name
    if filename in {"", ".", ".."}:
        raise RuntimeError("PyPI wheel URL has no safe filename")

    wheel = into / filename
    created = False
    try:
        with urllib.request.urlopen(url, timeout=120) as response:
            try:
                final_url = urlsplit(response.geturl())
            except ValueError as exc:
                raise RuntimeError("PyPI returned an invalid redirect URL") from exc
            if final_url.scheme != "https" or final_url.hostname != "files.pythonhosted.org":
                raise RuntimeError("PyPI wheel download redirected outside files.pythonhosted.org")
            content_length = response.headers.get("Content-Length")
            if content_length is not None:
                try:
                    declared_size = int(content_length)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError("PyPI returned an invalid wheel size") from exc
                if declared_size < 0 or declared_size > MAX_WHEEL_BYTES:
                    raise RuntimeError("wheel exceeds the size limit")
            downloaded = 0
            with wheel.open("xb") as output:
                created = True
                while chunk := response.read(1024 * 1024):
                    downloaded += len(chunk)
                    if downloaded > MAX_WHEEL_BYTES:
                        raise RuntimeError("wheel exceeds the size limit")
                    output.write(chunk)
    except Exception:
        if created:
            wheel.unlink(missing_ok=True)
        raise
    return wheel


def extract_provider(wheel: pathlib.Path, into: pathlib.Path) -> pathlib.Path:
    """Safely extract bounded Python sources from hermes_memory_provider/."""
    members = []
    total_size = 0
    seen = set()
    with zipfile.ZipFile(wheel) as archive:
        for info in archive.infolist():
            name = info.filename
            if not name.startswith("hermes_memory_provider/") or not name.endswith(".py"):
                continue
            parts = name.split("/")
            if (
                "\\" in name
                or any(part in {"", ".", ".."} or ":" in part for part in parts)
                or parts[0] != "hermes_memory_provider"
            ):
                raise RuntimeError(f"unsafe provider path in wheel: {name!r}")
            mode = info.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if file_type not in (0, stat.S_IFREG):
                raise RuntimeError(f"provider wheel contains a non-regular file: {name!r}")
            if name in seen:
                raise RuntimeError(f"provider wheel contains a duplicate path: {name!r}")
            seen.add(name)
            if info.file_size < 0:
                raise RuntimeError(f"provider wheel contains an invalid file size: {name!r}")
            total_size += info.file_size
            if total_size > MAX_PROVIDER_BYTES:
                raise RuntimeError("provider source exceeds the size limit")
            members.append((info, parts))
            if len(members) > MAX_PROVIDER_FILES:
                raise RuntimeError("provider source exceeds the file-count limit")

        if not members:
            raise RuntimeError(f"{wheel.name} carries no hermes_memory_provider/*.py")

        package = into / "hermes_memory_provider"
        if package.exists() or package.is_symlink():
            raise RuntimeError(f"provider extraction destination already exists: {package}")
        package.mkdir(parents=True)
        extracted = 0
        for info, parts in members:
            target = into.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("xb") as output:
                while chunk := source.read(64 * 1024):
                    extracted += len(chunk)
                    if extracted > MAX_PROVIDER_BYTES:
                        raise RuntimeError("provider source exceeds the size limit")
                    output.write(chunk)
    return into / "hermes_memory_provider"


def provider_drift(wheel_url: str) -> tuple[bool, str]:
    """(drift found, report) for a newer engine wheel."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        package = extract_provider(download_wheel(wheel_url, tmp_path), tmp_path)
        result = subprocess.run(
            ["bash", str(SYNC_SCRIPT), str(package)],
            capture_output=True,
            text=True,
            check=False,
        )
        report = (result.stdout + result.stderr).strip()
        if result.returncode not in (0, 1):
            raise RuntimeError(
                f"vendor sync failed with exit {result.returncode}: {report or 'no output'}"
            )
        return result.returncode == 1, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check PyPI for upstream releases and report vendored drift"
    )
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    parser.add_argument(
        "--latest-hermes",
        action="store_true",
        help="print only the newest hermes-agent version and exit",
    )
    parser.add_argument(
        "--latest-engine",
        action="store_true",
        help="print only the newest mnemosyne-memory version and exit",
    )
    args = parser.parse_args(argv)

    if args.latest_hermes:
        # Used by .github/workflows/upstream-drift.yml, which runs the smoke
        # lane against whatever is newest on PyPI.
        try:
            print(latest_release("hermes-agent")["version"])
        except RuntimeError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        return 0

    if args.latest_engine:
        # Used by .github/workflows/upstream-drift.yml, which runs the
        # engine-backed provider contract against the newest non-deferred
        # engine release so a pin bump becomes a checked decision while a
        # documented deferred major does not keep the workflow red.
        try:
            deferred = deferred_engine_majors()
            print(latest_supported_release("mnemosyne-memory", deferred)["version"])
        except RuntimeError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 2
        return 0

    try:
        engine = latest_release("mnemosyne-memory")
        hermes = latest_release("hermes-agent")
        pinned = vendored_engine_version()
        deferred_majors = deferred_engine_majors()
        supported = latest_supported_release("mnemosyne-memory", deferred_majors)
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    actions: list[str] = []
    deferred_latest = _version_tuple(engine["version"])[0] in deferred_majors
    engine_report: dict[str, Any] = {
        "latest": engine["version"],
        "vendored": pinned,
        "supported": supported["version"],
    }
    if deferred_latest:
        engine_report["deferred"] = True
    hermes_report: dict[str, Any] = {
        "latest": hermes["version"],
    }
    report: dict[str, Any] = {"engine": engine_report, "hermes": hermes_report}

    engine_newer = _version_tuple(supported["version"]) > _version_tuple(pinned)
    if engine_newer:
        actions.append(
            f"mnemosyne-memory {supported['version']} is newer than the vendored "
            f"{pinned}. Re-vendor per PATCHES.md."
        )
        try:
            drift, drift_report = provider_drift(supported["wheel"])
        except (OSError, RuntimeError, ValueError, TypeError, zipfile.BadZipFile) as e:
            actions.append(f"could not compare the new wheel: {e}")
        else:
            engine_report["drift_report"] = drift_report
            if drift:
                actions.append("the new wheel differs from the vendored snapshot")
            else:
                actions.append("the new wheel matches the vendored snapshot")
    else:
        engine_report["status"] = "current"

    if args.json:
        report["actions"] = actions
        print(json.dumps(report, indent=2))
    else:
        print(f"mnemosyne-memory: vendored {pinned}, latest {engine['version']}")
        if deferred_latest:
            print(
                f"  deferred major {_version_tuple(engine['version'])[0]}: "
                f"{engine['version']} is outside the supported pin; "
                f"testing newest non-deferred release {supported['version']}"
            )
        print(f"hermes-agent:     latest {hermes['version']}")
        if "drift_report" in engine_report:
            print()
            print(engine_report["drift_report"])
        print()
        if actions:
            print("ACTION:")
            for action in actions:
                print(f"  - {action}")
        else:
            print("Nothing to do.")

    return 1 if actions else 0


if __name__ == "__main__":
    sys.exit(main())
