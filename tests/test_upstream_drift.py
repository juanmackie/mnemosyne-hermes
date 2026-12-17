"""Contract tests for the scheduled upstream drift probe."""

import importlib.util
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "upstream_drift_check", ROOT / "scripts" / "upstream-drift-check.py"
)
assert SPEC is not None and SPEC.loader is not None
DRIFT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRIFT)


def test_provider_drift_reports_sync_errors_instead_of_a_false_match(tmp_path):
    wheel = tmp_path / "provider.whl"
    package = tmp_path / "hermes_memory_provider"
    package.mkdir()
    result = SimpleNamespace(
        returncode=2,
        stdout="partial comparison output\n",
        stderr="invalid extraction\n",
    )
    with (
        patch.object(DRIFT, "download_wheel", return_value=wheel),
        patch.object(DRIFT, "extract_provider", return_value=package),
        patch.object(DRIFT.subprocess, "run", return_value=result),
        pytest.raises(RuntimeError, match="vendor sync failed with exit 2"),
    ):
        DRIFT.provider_drift("https://example.invalid/provider.whl")


def test_provider_drift_preserves_match_and_difference_status(tmp_path):
    wheel = tmp_path / "provider.whl"
    package = tmp_path / "hermes_memory_provider"
    package.mkdir()
    for code, expected in ((0, False), (1, True)):
        result = SimpleNamespace(returncode=code, stdout=f"status {code}\n", stderr="")
        with (
            patch.object(DRIFT, "download_wheel", return_value=wheel),
            patch.object(DRIFT, "extract_provider", return_value=package),
            patch.object(DRIFT.subprocess, "run", return_value=result),
        ):
            drift, report = DRIFT.provider_drift("https://example.invalid/provider.whl")
        assert drift is expected
        assert report == f"status {code}"


def test_download_wheel_rejects_non_pypi_urls(tmp_path):
    with (
        patch.object(DRIFT.urllib.request, "urlopen") as open_url,
        pytest.raises(RuntimeError, match="untrusted wheel URL"),
    ):
        DRIFT.download_wheel("https://attacker.example/provider.whl", tmp_path)
    open_url.assert_not_called()


def test_download_wheel_enforces_size_limit(tmp_path, monkeypatch):
    class Response:
        headers = {}
        received = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def geturl(self):
            return "https://files.pythonhosted.org/packages/provider.whl"

        def read(self, _size=-1):
            if self.received:
                return b""
            self.received = True
            return b"12345"

    monkeypatch.setattr(DRIFT, "MAX_WHEEL_BYTES", 4, raising=False)
    with (
        patch.object(DRIFT.urllib.request, "urlopen", return_value=Response()),
        pytest.raises(RuntimeError, match="wheel exceeds the size limit"),
    ):
        DRIFT.download_wheel("https://files.pythonhosted.org/packages/provider.whl", tmp_path)


def test_download_wheel_preserves_existing_path(tmp_path):
    wheel = tmp_path / "provider.whl"
    wheel.write_text("keep", encoding="utf-8")

    class Response:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def geturl(self):
            return "https://files.pythonhosted.org/packages/provider.whl"

    with (
        patch.object(DRIFT.urllib.request, "urlopen", return_value=Response()),
        pytest.raises(FileExistsError),
    ):
        DRIFT.download_wheel("https://files.pythonhosted.org/packages/provider.whl", tmp_path)
    assert wheel.read_text(encoding="utf-8") == "keep"


def test_extract_provider_rejects_zip_traversal(tmp_path):
    wheel = tmp_path / "unsafe.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("hermes_memory_provider/../../escaped.py", "payload")

    with pytest.raises(RuntimeError, match="unsafe provider path"):
        DRIFT.extract_provider(wheel, tmp_path / "extract")
    assert not (tmp_path / "escaped.py").exists()


def test_extract_provider_bounds_source_size(tmp_path, monkeypatch):
    wheel = tmp_path / "large.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("hermes_memory_provider/provider.py", "12345")
    monkeypatch.setattr(DRIFT, "MAX_PROVIDER_BYTES", 4, raising=False)

    with pytest.raises(RuntimeError, match="provider source exceeds the size limit"):
        DRIFT.extract_provider(wheel, tmp_path / "extract")


def _wheel(version: str) -> list[dict[str, str]]:
    filename = f"mnemosyne_memory-{version}-py3-none-any.whl"
    return [
        {
            "packagetype": "bdist_wheel",
            "url": f"https://files.pythonhosted.org/packages/{filename}",
            "filename": filename,
        }
    ]


def test_deferred_engine_policy_is_declared():
    assert DRIFT.deferred_engine_majors() == (4,)


def test_latest_supported_release_skips_deferred_majors_and_prereleases(monkeypatch):
    versions = ["3.15.1", "3.15.2", "3.15.3b1", "4.0.0b1", "4.0.0", "4.1.0"]
    payload = {
        "info": {"version": "4.0.0"},
        "urls": _wheel("4.0.0"),
        "releases": {version: _wheel(version) for version in versions},
    }
    monkeypatch.setattr(DRIFT, "_pypi_payload", lambda name: payload)
    assert DRIFT.latest_supported_release("mnemosyne-memory", (4,))["version"] == "3.15.2"
    assert DRIFT.latest_supported_release("mnemosyne-memory", ())["version"] == "4.1.0"


def test_latest_engine_flag_uses_newest_supported_release(monkeypatch, capsys):
    monkeypatch.setattr(DRIFT, "deferred_engine_majors", lambda: (4,))
    monkeypatch.setattr(
        DRIFT,
        "latest_supported_release",
        lambda name, majors: {
            "name": name,
            "version": "3.15.2",
            "wheel": "https://files.pythonhosted.org/packages/mnemosyne_memory-3.15.2-py3-none-any.whl",
        },
    )
    assert DRIFT.main(["--latest-engine"]) == 0
    assert capsys.readouterr().out.strip() == "3.15.2"


def test_main_treats_deferred_latest_as_informational(monkeypatch, capsys):
    def latest(name):
        version = "4.0.0" if name == "mnemosyne-memory" else "0.19.0"
        return {
            "name": name,
            "version": version,
            "wheel": "https://files.pythonhosted.org/packages/wheel.whl",
        }

    monkeypatch.setattr(DRIFT, "latest_release", latest)
    monkeypatch.setattr(
        DRIFT,
        "latest_supported_release",
        lambda name, majors: {
            "name": name,
            "version": "3.15.1",
            "wheel": "https://files.pythonhosted.org/packages/mnemosyne_memory-3.15.1-py3-none-any.whl",
        },
    )
    monkeypatch.setattr(
        DRIFT,
        "provider_drift",
        lambda url: pytest.fail("deferred latest must not trigger provider drift"),
    )
    assert DRIFT.main(["--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["engine"]["deferred"] is True
    assert report["engine"]["supported"] == "3.15.1"
    assert report["actions"] == []


def test_main_checks_newest_non_deferred_release_for_drift(monkeypatch, capsys):
    calls = []

    def latest(name):
        version = "4.0.0" if name == "mnemosyne-memory" else "0.19.0"
        return {
            "name": name,
            "version": version,
            "wheel": "https://files.pythonhosted.org/packages/wheel.whl",
        }

    def supported(name, majors):
        return {
            "name": name,
            "version": "3.15.2",
            "wheel": "https://files.pythonhosted.org/packages/mnemosyne_memory-3.15.2-py3-none-any.whl",
        }

    def drift(url):
        calls.append(url)
        return True, "DIFF REPORT"

    monkeypatch.setattr(DRIFT, "latest_release", latest)
    monkeypatch.setattr(DRIFT, "latest_supported_release", supported)
    monkeypatch.setattr(DRIFT, "provider_drift", drift)
    assert DRIFT.main([]) == 1
    out = capsys.readouterr().out
    assert "deferred major 4" in out
    assert "3.15.2 is newer than the vendored 3.15.1" in out
    assert "DIFF REPORT" in out
    assert calls == [
        "https://files.pythonhosted.org/packages/mnemosyne_memory-3.15.2-py3-none-any.whl"
    ]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
