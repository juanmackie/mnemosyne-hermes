# mnemosyne-hermes agent contract

Nearest-owning contract for this repository. It refines the parent policy with
repository-specific facts and cannot weaken a mandatory parent rule; conflicts
resolve to the parent.

## Architecture

One unified, zero-dependency Python stdlib SQLite + FTS5 core (`src/mnemosyne_lite/`)
serves two thin surfaces:

1. **Native Hermes memory provider** (`integrations/hermes-provider/hermes_memory_provider/`,
   provider id `mnemosyne`), installed by `./install.sh` or `install.ps1`.
2. **Standalone CLI & MCP stdio server** (`mnemosyne-lite`), installed by `pip install -e .`.

The legacy `mnemosyne-memory 3.15.1` external wheel, `engine-patches/`, and
vendored provider snapshot are retired (archived at git tag `archive/pre-50x-beam-3.15`).
`src/mnemosyne_lite/migrate_beam.py` and `hermes mnemosyne migrate-from-beam`
provide read-only lossless migration from legacy 3.15.1 BEAM stores.

## Scope and ownership

| Path | Owns |
| --- | --- |
| `src/mnemosyne_lite/` | Unified schema v4 SQLite+FTS5 engine: `storage.py`, `schema.py`, `state.py`, `plan.py`, `records.py`, `guards.py`, `redact.py`, `vectors.py` (lazy), `migrate_beam.py`, `cards.py`, `db_path.py`, `cli.py`, `tools.py`, `tooltable.py`, `mcp.py`, `ops.py` |
| `integrations/hermes-provider/` | Native Hermes `MemoryProvider` (`__init__.py`), config/DB resolver (`config.py`), CLI (`cli.py`), `plugin.yaml`, `pyproject.toml`, `README.md` |
| `install.sh`, `install.ps1` | Provider install/uninstall (`--dry-run`, `--yes`, `--uninstall`, `--purge`, venv/home/DB overrides; Bash adds `--copy` and `--no-crons`) |
| `scripts/` | Repo gates and ops: `checks.sh`, `check_version_drift.sh`, `check_no_secrets.sh`, `smoke-hermes-onboarding.sh`, `update.sh`/`update.ps1`, `maintenance/mnemosyne-maintain.py`, `maintenance/install-crons.sh` |
| `bench/` | Unified fast benchmark & quality gate (`eval.py`), microbenchmark (`measure.sh`), `README.md` |
| `tests/` | Core, hardening, migration, native provider, eval, install, and maintenance suites |
| `skills/mnemosyne-lite/` | Agent runbook (`SKILL.md`) |
| `docs/` | `AGENT_SETUP.md`, `HERMES_INTEGRATION.md`, `HERMES_CONFIGURATION.md`, `MAINTENANCE.md`, `MCP_CLIENT_CONFIGS.md`, `STATE_MACHINES.md` |

## Invariants that must not drift

- **Provider id `mnemosyne`**, single registration, one `mnemosyne` CLI command.
- **Zero required runtime dependencies** for core memory and the Hermes provider
  (Python 3.11+ stdlib + SQLite FTS5 only). Keep `vectors.py` lazy-imported only
  when vector methods are explicitly called.
- **No Hermes version requirement.**
- **DB path precedence:** `memory.mnemosyne.db_path` > `MNEMOSYNE_DB_PATH` >
  `MNEMOSYNE_DATA_DIR` > `$HERMES_HOME/mnemosyne/data/mnemosyne.db` >
  `~/.hermes/mnemosyne/data/mnemosyne.db`. `db_path` wins over `profile_isolation`.
- **Provider tools:** 4 core defaults (`mnemosyne_remember`, `mnemosyne_recall`,
  `mnemosyne_stats`, `mnemosyne_forget`); `mnemosyne_get` and `mnemosyne_update`
  are opt-in (`tools: ["*"]` or explicit list). Unknown tool names fail loudly.
- **Lite MCP tools:** `mnemosyne_memory_search`, `mnemosyne_memory_remember`,
  `mnemosyne_prefetch`, `mnemosyne_sync_turn`; `mnemosyne.recall` /
  `mnemosyne.remember` aliases; `sync_turn` skip semantics (`status: "skipped"` +
  stable `reason`).
- **Schema v4 & safe upgrades:** v0–v3 stores receive a timestamped `.pre-v4.*.bak`
  backup before upgrading; newer schema versions are refused unchanged.
  Reject content > 100,000 chars, unknown `sort_by`, and `:memory:` paths.
- **Declared store states:** `src/mnemosyne_lite/state.py` is the single classifier
  (`missing`, `empty`, `legacy`, `current`, `newer`, `unrecognised`, `foreign`,
  `not-sqlite`, `locked`). Classification runs before any DDL/DML/pragma and
  leaves refused files byte-identical.
- **Zero DB writes during reads:** `recall()`, `prefetch_context()`, `vector_search()`,
  and `doctor --no-fix` never write to SQLite. Access accounting is buffered per
  thread and flushed on writes/close.
- **Precision & safety guards:** Secret redaction on every write boundary,
  boundary-aware identifier abstention, explicit temporal expiration (`valid_until`),
  and correction priority with historical-query bypass.
- **Fail loud:** Unreadable/corrupt stores raise `StorageError` (MCP returns
  `isError: true`), never empty `[]` / `0`.
- **Keyless by design & no secrets in repo:** `scripts/check_no_secrets.sh` enforces
  this. Never commit `.env*`, keys, tokens, or scratch artifacts.
- **One version source:** `src/mnemosyne_lite/__init__.py` == dynamic
  `pyproject.toml` == `README.md` `**Current Version**`. Enforced by
  `scripts/check_version_drift.sh`.

## Verification

```bash
./test-all.sh --skip-llm         # full unit + native provider test suite
bash scripts/checks.sh           # version drift, secrets, exec bits, unified eval gates (lite + provider)
pre-commit run --all-files       # ruff, ruff format, mypy, shellcheck, yamllint
bash scripts/smoke-hermes-onboarding.sh   # clean-user acceptance (Linux/macOS)
```
