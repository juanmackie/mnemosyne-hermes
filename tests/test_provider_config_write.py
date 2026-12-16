"""Regressions for the local provider patches P73-P75.

Engine-free and Hermes-free: the provider is imported from the repo, and the
one Hermes module the pending store needs is injected. Run with:

    python tests/test_provider_config_write.py
    pytest tests/test_provider_config_write.py
"""

import argparse
import os
import pathlib
import sys
import tempfile
import types
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROVIDER_ROOT = ROOT / "integrations" / "hermes-provider"
if str(PROVIDER_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVIDER_ROOT))

import hermes_memory_provider as provider_mod  # noqa: E402
from hermes_memory_provider import cli as cli_mod  # noqa: E402
from hermes_memory_provider import configuration  # noqa: E402


def _provider_instance():
    # save_config touches no instance state; skip __init__, which needs Hermes.
    return provider_mod.MnemosyneMemoryProvider.__new__(provider_mod.MnemosyneMemoryProvider)


def _write_config(home, text):
    path = pathlib.Path(home) / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_save_config_round_trips_through_the_shipped_loader():
    with tempfile.TemporaryDirectory() as d:
        path = _write_config(d, "memory:\n  provider: mnemosyne\n  mnemosyne:\n    tools: ['*']\n")
        _provider_instance().save_config({"auto_sleep": False}, d)
        config = configuration._yaml_safe_load(path.read_text(encoding="utf-8"))
        assert config["memory"]["provider"] == "mnemosyne"
        assert config["memory"]["mnemosyne"]["tools"] == ["*"]
        assert config["memory"]["mnemosyne"]["auto_sleep"] is False
        assert list(pathlib.Path(d).glob(".config.yaml.*")) == []


def test_failed_save_keeps_the_original_file_and_no_stage():
    with tempfile.TemporaryDirectory() as d:
        path = _write_config(d, "memory:\n  mnemosyne:\n    auto_sleep: true\n")
        before = path.read_bytes()
        with patch.object(configuration, "_yaml_safe_dump", side_effect=RuntimeError("disk full")):
            _provider_instance().save_config({"auto_sleep": False}, d)
        assert path.read_bytes() == before
        assert list(pathlib.Path(d).glob(".config.yaml.*")) == []


def test_pending_records_are_owner_only():
    with tempfile.TemporaryDirectory() as d:
        fake = types.ModuleType("hermes_constants")
        fake.__dict__["get_hermes_home"] = lambda: pathlib.Path(d)
        with patch.dict(sys.modules, {"hermes_constants": fake}):
            pid = provider_mod._stage_pending_write({"content": "private memory"})
        pending_dir = pathlib.Path(d) / "pending" / "memory"
        record = pending_dir / f"{pid}.json"
        assert record.is_file()
        if os.name == "posix":
            assert (pending_dir.stat().st_mode & 0o777) == 0o700
            assert (record.stat().st_mode & 0o777) == 0o600


def test_cli_nonzero_return_becomes_an_exit_code():
    parser = argparse.ArgumentParser()
    cli_mod.register_cli(parser)
    args = parser.parse_args(["version"])
    args.mnemosyne_cmd = None  # the usage-error path returns 1
    try:
        args.func(args)
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("a non-zero handler return must exit non-zero")


if __name__ == "__main__":
    tests = [value for key, value in sorted(globals().items()) if key.startswith("test_")]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} checks passed")
