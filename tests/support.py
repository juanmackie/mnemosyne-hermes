"""Helpers shared by test modules (not a test module itself).

The engine is optional in a bare venv, but the strict lane
(``MNEMOSYNE_REQUIRE_ENGINE=1``) must fail, never skip, when it is missing.
One helper keeps that decision out of every module's own copy.
"""

import os

REQUIRE_ENGINE = os.environ.get("MNEMOSYNE_REQUIRE_ENGINE", "0") == "1"


def _skip(reason: str) -> None:
    """Skip under pytest; in a direct script run print the skip and return."""
    import sys

    if "pytest" in sys.modules:
        import pytest

        pytest.skip(reason)
    print(f"skip: {reason}")


def require(condition, reason: str) -> bool:
    """Return True when `condition` holds; otherwise skip or fail strictly."""
    if condition:
        return True
    if REQUIRE_ENGINE:
        raise AssertionError(f"MNEMOSYNE_REQUIRE_ENGINE=1 but {reason}")
    _skip(reason)
    return False


def import_engine(*modules):
    """Import engine modules and return them, or skip/fail when absent."""
    try:
        return tuple(__import__(name, fromlist=["*"]) for name in modules)
    except ImportError:
        if REQUIRE_ENGINE:
            raise AssertionError(
                "MNEMOSYNE_REQUIRE_ENGINE=1 but the mnemosyne-memory engine is not "
                "importable. Install it with: uv pip install ./integrations/hermes-provider"
            ) from None
        _skip("mnemosyne-memory engine not importable")
        return None
