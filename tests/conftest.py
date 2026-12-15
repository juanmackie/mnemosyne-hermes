"""Shared pytest setup for this repository's tests.

The provider lives under integrations/hermes-provider, not in site-packages.
Put it on sys.path once here instead of relying on another test module's
import side effect: a single-module run used to fail at collection.
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROVIDER_ROOT = ROOT / "integrations" / "hermes-provider"
if str(PROVIDER_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVIDER_ROOT))
