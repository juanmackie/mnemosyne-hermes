"""Gate regression: scripts/check_mcp_engine.py on fake engines.

The gate hashes the engine the MCP interpreter actually imports against the
manifest, and fails when the wrapper puts the stale overlay back on
PYTHONPATH. All fixtures here are fake: a stub interpreter that prints a
chosen ``mnemosyne.__file__`` and a manifest built from the fake files'
real hashes, so the test never needs the engine installed.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the stub interpreter is a POSIX shell script; Windows cannot exec it",
)
GATE = ROOT / "scripts" / "check_mcp_engine.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("check_mcp_engine", GATE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _fake_engine(tmp_path, *, files):
    """A fake mnemosyne package dir and a manifest matching its hashes."""
    package = tmp_path / "fakeengine" / "mnemosyne"
    manifest = {"distribution": "mnemosyne-memory", "version": "3.15.1", "files": {}}
    for relative, content in files.items():
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        manifest["files"][relative] = {
            "original_sha256": "0" * 64,
            "patch": "x.patch",
            "patch_sha256": "0" * 64,
            "patched_sha256": hashlib.sha256(content).hexdigest(),
        }
    (package / "__init__.py").write_text("", encoding="utf-8")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return package, manifest_path


def _stub_python(tmp_path, *, engine_file):
    """A stub interpreter: answers the gate's import probe, nothing else."""
    stub = tmp_path / "fake-python"
    stub.write_text(
        f'#!/bin/bash\nif [ "$1" = "-c" ]; then\n  echo "{engine_file}"\n  exit 0\nfi\nexit 1\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def _good_wrapper(tmp_path):
    wrapper = tmp_path / "wrapper"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "# Strip /opt/data/runtime-overlay from the inherited PYTHONPATH.\n"
        'if [ -n "${PYTHONPATH:-}" ]; then\n'
        '  _cleaned=""\n'
        "  for _entry in ${PYTHONPATH//:/ }; do\n"
        '    case "$_entry" in\n'
        "      /opt/data/runtime-overlay|/opt/data/runtime-overlay/) ;;\n"
        '      *) _cleaned="${_cleaned:+$_cleaned:}$_entry" ;;\n'
        "    esac\n"
        "  done\n"
        "fi\n",
        encoding="utf-8",
    )
    return wrapper


def test_gate_passes_on_matching_hashes(tmp_path, capsys):
    module = _load_gate()
    package, manifest_path = _fake_engine(
        tmp_path,
        files={"core/beam.py": b"beam patched\n", "core/config.py": b"config patched\n"},
    )
    stub = _stub_python(tmp_path, engine_file=str(package / "__init__.py"))
    rc = module.main(
        [
            "--python",
            str(stub),
            "--manifest",
            str(manifest_path),
            "--wrapper",
            str(_good_wrapper(tmp_path)),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "OK" in out
    assert "2 manifest files match" in out


def test_gate_fails_on_a_mismatched_file(tmp_path, capsys):
    module = _load_gate()
    package, manifest_path = _fake_engine(tmp_path, files={"core/beam.py": b"beam patched\n"})
    (package / "core" / "beam.py").write_bytes(b"beam STALE\n")
    stub = _stub_python(tmp_path, engine_file=str(package / "__init__.py"))
    rc = module.main(
        [
            "--python",
            str(stub),
            "--manifest",
            str(manifest_path),
            "--wrapper",
            str(_good_wrapper(tmp_path)),
        ]
    )
    assert rc == 1
    assert "core/beam.py" in capsys.readouterr().err


def test_gate_fails_on_a_missing_engine_file(tmp_path, capsys):
    module = _load_gate()
    package, manifest_path = _fake_engine(tmp_path, files={"core/beam.py": b"beam patched\n"})
    (package / "core" / "beam.py").unlink()
    stub = _stub_python(tmp_path, engine_file=str(package / "__init__.py"))
    rc = module.main(
        [
            "--python",
            str(stub),
            "--manifest",
            str(manifest_path),
            "--wrapper",
            str(_good_wrapper(tmp_path)),
        ]
    )
    assert rc == 1
    assert "missing" in capsys.readouterr().err


def test_gate_fails_when_the_wrapper_adds_the_overlay(tmp_path, capsys):
    module = _load_gate()
    package, manifest_path = _fake_engine(tmp_path, files={"core/beam.py": b"beam patched\n"})
    stub = _stub_python(tmp_path, engine_file=str(package / "__init__.py"))
    bad_wrapper = tmp_path / "wrapper-bad"
    bad_wrapper.write_text(
        '#!/usr/bin/env bash\nexport PYTHONPATH="/opt/data/runtime-overlay:/opt/hermes"\n',
        encoding="utf-8",
    )
    rc = module.main(
        ["--python", str(stub), "--manifest", str(manifest_path), "--wrapper", str(bad_wrapper)]
    )
    assert rc == 1
    assert "runtime-overlay" in capsys.readouterr().err


def test_gate_skips_when_the_engine_is_absent(tmp_path, capsys, monkeypatch):
    module = _load_gate()
    monkeypatch.setattr(module, "REQUIRE_ENGINE", False)
    _, manifest_path = _fake_engine(tmp_path, files={"core/beam.py": b"beam patched\n"})
    stub = tmp_path / "no-engine"
    stub.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    rc = module.main(
        [
            "--python",
            str(stub),
            "--manifest",
            str(manifest_path),
            "--wrapper",
            str(_good_wrapper(tmp_path)),
        ]
    )
    assert rc == 0
    assert "SKIP" in capsys.readouterr().out


def test_gate_skips_when_the_manifest_is_absent(tmp_path, capsys):
    module = _load_gate()
    package, _ = _fake_engine(tmp_path, files={"core/beam.py": b"beam patched\n"})
    stub = _stub_python(tmp_path, engine_file=str(package / "__init__.py"))
    rc = module.main(
        [
            "--python",
            str(stub),
            "--manifest",
            str(tmp_path / "nope.json"),
            "--wrapper",
            str(_good_wrapper(tmp_path)),
        ]
    )
    assert rc == 0
    assert "SKIP" in capsys.readouterr().out


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
