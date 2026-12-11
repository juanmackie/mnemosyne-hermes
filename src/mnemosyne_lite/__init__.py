"""
mnemosyne-lite — the standalone SQLite memory surface of this repository.

Not to be confused with the engine (``mnemosyne-memory``), which owns the
``mnemosyne`` import package and the ``mnemosyne`` console script. This package
is deliberately named ``mnemosyne_lite`` so the two can never merge: installing
both under the same top-level name overwrote ``mnemosyne/__init__.py`` and
``mnemosyne/cli.py``, which broke ``from mnemosyne import Mnemosyne`` in the
provider's engine and replaced the engine's CLI.

This surface is a standalone keyword-recall store + CLI. It is NOT a Hermes
memory provider — that is ``integrations/hermes-provider/`` under the provider
id ``mnemosyne``.

Modules — load only the slice you change:

- ``state``: declared store lifecycle states, severity, exit codes, next
  actions. The only classifier; nothing else decides what a file is.
- ``schema``: schema-version edges (`MIGRATIONS`) and DDL constants.
- ``records``: `Query`/`ThreadState`/`ToolSpec` dataclasses (no behaviour).
- ``plan``: pure SQL planning (predicate, count, access fold, dedup plan).
  No SQLite dependency; safe to read in isolation.
- ``storage``: `PythonMemoryStorage`. Its header maps its sections by symbol.
- ``tools``: MCP tool dispatch and the `sync_turn` skip/dedup policy.
- ``tooltable``: tool schemas and name aliases only.
- ``cards``: recall-card rendering and size bounds.
- ``redact``: secret redaction applied before capture.
- ``db_path``: which file to open (explicit path, then `DATABASE_URL`,
  then the default under the home directory).
- ``cli``: argparse commands (`doctor`, `restore`, `maintenance`, ...).
- ``mcp``: stdio JSON-RPC server loop over `tools`.
"""

# The distribution's one version source: pyproject.toml reads this value
# dynamically and scripts/check_version_drift.sh gates it against the README.
__version__ = "3.1.0"

__all__ = []
