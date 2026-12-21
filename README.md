# mnemosyne-hermes

[![Release](https://img.shields.io/github/v/release/juanmackie/mnemosyne-hermes)](https://github.com/juanmackie/mnemosyne-hermes/releases)
[![Python CI](https://github.com/juanmackie/mnemosyne-hermes/actions/workflows/python-ci.yml/badge.svg)](https://github.com/juanmackie/mnemosyne-hermes/actions/workflows/python-ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Current Version**: 3.1.0

A lightweight, zero-dependency, SQLite + FTS5 personal AI agent memory system.
One unified stdlib core (`src/mnemosyne_lite/`) powers both:

1. **The native Hermes memory provider** — `integrations/hermes-provider/` (provider id `mnemosyne`), installed by `./install.sh` or `install.ps1`.
2. **The standalone CLI & MCP stdio server** — `mnemosyne-lite` (`pip install -e .`).

No cloud API key, no external engine wheel, no mandatory ONNX/vector daemon, and
no background patch overlay. Core memory needs only Python 3.11+ and SQLite FTS5.

## Quickstart — Hermes provider

```bash
git clone https://github.com/juanmackie/mnemosyne-hermes.git
cd mnemosyne-hermes
./install.sh --dry-run     # inspect resolved venv, DB path, and plugin target
./install.sh --yes         # install packages, link plugin, select provider, run doctor
```

On native Windows:

```powershell
.\install.ps1 -DryRun
.\install.ps1 -Yes
```

Verify after install:

```bash
hermes mnemosyne doctor --no-fix   # must exit 0
hermes memory status               # mnemosyne installed / available / active
```

Restart the Hermes gateway after install or updates so the running process loads
the updated plugin.

### Migrating from a legacy `mnemosyne-memory 3.15.1` BEAM database

Existing BEAM stores are migrated read-only (source file and WAL stay
byte-identical):

```bash
hermes mnemosyne migrate-from-beam --source /path/to/old-mnemosyne.db --dry-run
hermes mnemosyne migrate-from-beam --source /path/to/old-mnemosyne.db
```

Or standalone:

```bash
python -m mnemosyne_lite.migrate_beam --source /path/to/old.db --target ~/.hermes/mnemosyne/data/mnemosyne.db --dry-run
```

## Architecture & Performance

Everything runs on one self-maintaining SQLite schema v4 database:

- **4 core tables:** `memories`, external-content `memories_fts` (FTS5 + BM25),
  covering `recall_keys` (filters namespace, scope, session, kind, importance,
  expiry, and supersession without joining full memory text), and lazy optional
  `memory_vectors` (compact `int8` binary BLOBs created only if vectors are used).
- **Built-in precision & safety guards (`guards.py`, `redact.py`):**
  - Capture-time secret redaction (API tokens, private keys, Bearer tokens, URL
    userinfo, labeled credentials, high-entropy blobs, recursive metadata).
  - Boundary-aware identifier abstention (unknown identifiers return `[]`
    instead of topical guesses).
  - Explicit temporal expiration (`until YYYY-MM-DD`, `valid through ...`,
    `expires on ...`).
  - Correction priority (`Correction:`, `Actually,`, `Update:`) with historical
    query bypass (`previously`, `before`, `originally`, `used to`).
  - Zero DB writes during reads (per-thread buffered access accounting +
    `PRAGMA data_version` memoization + bounded WAL checkpoint & incremental FTS5 merge).
- **Measured on this repo (`python bench/eval.py --target provider --gate --strict-v4`):**
  - Cold provider import: **~3 ms** | `VmRSS`: **~18 MB** | Cold DB init: **~2.8 ms**
  - Durable write: **~0.19 ms/row** | Recall SQL miss p50: **~0.37 ms** | Memo hit: **~0.015 ms** (core)
  - Quality gates: `answerable_recall=1.0`, `fabricated_abstention=1.0`,
    `expired_served=0`, `correction_priority=1.0`, `secrets_stored=0`.

## Standalone CLI & MCP over stdio

```bash
pip install -e .
mnemosyne-lite init
mnemosyne-lite remember --content "decided to use SQLite" --importance 8
mnemosyne-lite describe
mnemosyne-lite recall --query SQLite --format cards
mnemosyne-lite doctor
mnemosyne-lite diagnostics
```

Run as an MCP stdio server:

```bash
MNEMOSYNE_DB_PATH=~/.mnemosyne-lite/mnemosyne.db mnemosyne-lite mcp
```

Tools: `mnemosyne_memory_search`, `mnemosyne_memory_remember`,
`mnemosyne_prefetch`, `mnemosyne_sync_turn` (plus `mnemosyne.recall` /
`mnemosyne.remember` aliases). See [MCP_SERVER.md](MCP_SERVER.md) and
[docs/MCP_CLIENT_CONFIGS.md](docs/MCP_CLIENT_CONFIGS.md).

## Maintenance & Updates

SQLite WAL checkpoints and FTS5 merges run automatically on the write path.
For scheduled verified backups, `./install.sh` registers one optional daily job
(`mnemosyne-backup`, 02:30, 14 snapshots retained):

```bash
scripts/maintenance/install-crons.sh --list
python3 scripts/maintenance/mnemosyne-maintain.py report
python3 scripts/maintenance/mnemosyne-maintain.py verify
python3 scripts/maintenance/mnemosyne-maintain.py backup --keep 14
```

Updates ship as commits on `main`:

```bash
scripts/update.sh --check     # exit 10 when updates exist; changes nothing
scripts/update.sh --apply     # fast-forward, reinstall, verify doctor; rolls back on failure
```

Uninstall (memory is kept unless `--purge` is passed):

```bash
./install.sh --uninstall
./install.sh --uninstall --purge
```

## Contributing & Verification

```bash
./test-all.sh --skip-llm      # full unit & native provider test suite
bash scripts/checks.sh        # version drift, secrets, exec bits, unified eval gates (lite + provider)
pre-commit run --all-files    # ruff, ruff format, mypy, shellcheck, yamllint
```

See [CONTRIBUTING.md](CONTRIBUTING.md), [docs/HERMES_INTEGRATION.md](docs/HERMES_INTEGRATION.md),
[docs/HERMES_CONFIGURATION.md](docs/HERMES_CONFIGURATION.md),
[docs/MAINTENANCE.md](docs/MAINTENANCE.md), and [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
