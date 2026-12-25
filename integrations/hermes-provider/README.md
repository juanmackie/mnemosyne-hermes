# Mnemosyne Hermes provider

Native Hermes `MemoryProvider` for Mnemosyne, backed directly by the v4
`mnemosyne_lite` SQLite store (`PythonMemoryStorage`). Provider id:
**`mnemosyne`**, import package: `hermes_memory_provider`.

It is a zero-dependency provider: stdlib plus `mnemosyne_lite` (resolved from
the installed package, or from a sibling repo checkout's `src/` when the
provider is symlinked from a checkout).

## Files

| File | Role |
| --- | --- |
| `hermes_memory_provider/__init__.py` | `MnemosyneMemoryProvider`, `register(ctx)`, `register_memory_provider(ctx)` |
| `hermes_memory_provider/config.py` | Read-only `config.yaml` loader and DB path resolver |
| `hermes_memory_provider/cli.py` | `hermes mnemosyne` subcommands |
| `hermes_memory_provider/plugin.yaml` | Plugin manifest and hook list |

## Install

`./install.sh` (or `install.ps1` on native Windows) automates the install,
provider selection, registration check, doctor run and optional daily backup.
The equivalent manual steps are:

```bash
# Install mnemosyne-lite (editable) and the provider into the Hermes venv
uv pip install --python "$HERMES_VENV/bin/python" -e . ./integrations/hermes-provider

# Make Hermes discover it (target the directory containing __init__.py)
ln -sfn "$(pwd)/integrations/hermes-provider/hermes_memory_provider" \
        "$HERMES_HOME/plugins/mnemosyne"

hermes config set memory.provider mnemosyne
hermes mnemosyne doctor --no-fix   # exit 0 when healthy or a fresh install
```

## Database path precedence

First match wins:

1. `memory.mnemosyne.db_path` in `$HERMES_HOME/config.yaml`, or the `db_path`
   argument passed to `initialize()`
2. `MNEMOSYNE_DB_PATH` environment variable
3. `MNEMOSYNE_DATA_DIR` -> `<data_dir>/mnemosyne.db`
4. `$HERMES_HOME/mnemosyne/data/mnemosyne.db` (`$HERMES_HOME` defaults to `~/.hermes`)

When `profile_isolation` is true and `profile != "default"`, step 3/4 use
`<data_dir>/banks/<profile>/mnemosyne.db`. Profile names are lowercase ASCII
`[a-z0-9_-]`, at most 64 characters. An explicit `db_path` always wins over
`profile_isolation`.

## Configuration (`memory.mnemosyne`)

| Key | Default | Meaning |
| --- | --- | --- |
| `db_path` | unset | Explicit store path (wins over everything else) |
| `profile_isolation` | `false` | Per-profile bank directory under the data dir |
| `default_scope` | `session` | `session` or `global` when `remember` omits `scope` |
| `tools` | four core tools | `["*"]` for all six, `[]` for none, or an explicit list |
| `sync_roles` | `[user]` | Capture roles (`user` default; `assistant`, `tool`, `delegation` opt-in; delegation via `on_delegation`) |
| `skip_contexts` | `[cron, flush, subagent, background, skill_loop]` | Contexts that skip DB open/capture |
| `ignore_patterns` | `[]` | Regexes that exclude automatic capture |
| `prefetch_total_chars` | `8000` | Hard ceiling for `prefetch()` output (`MNEMOSYNE_PREFETCH_TOTAL_CHARS`) |
| `include_raw_tool_capture` | `false` | Opt in to injecting raw tool/delegation captures |
| `open_loops_max_age_days` | `30` | Age bound for proactive open-loop injection (`0` disables) |

Config reads are strictly read-only: the provider never creates or rewrites
`$HERMES_HOME/config.yaml`. When PyYAML is absent, a minimal stdlib YAML
subset parser reads the same file.

## Tools

Core (default): `mnemosyne_remember`, `mnemosyne_recall`, `mnemosyne_stats`,
`mnemosyne_forget`.

Opt-in (`tools: ["*"]` or explicit list): `mnemosyne_get`, `mnemosyne_update`.

Unknown tool names raise `ValueError` during provider startup. `importance`
accepts both 0-10 integers and 0.0-1.0 floats. All tool replies are JSON
strings; failures are `{"ok": false, "error": "..."}`.

## Prefetch and turn capture

`prefetch(query)` renders unfenced Markdown sections in priority order:
`## Identity`, `## Open Loops`, `## Relevant Memories`, `## Recent Context`.
It is read-only (no DB writes), bounded by `prefetch_total_chars` with a
visible `… [truncated]` marker, and records PII-free diagnostics via
`get_prefetch_diagnostics()` (`calls`, `returned_chars`, `truncated`,
`last_ms`, `errors`).

`sync_turn` captures user turns by default (skip contexts, `ignore_patterns`,
secret redaction and `find_sync_turn` deduplication apply). `on_memory_write`
mirrors native Hermes `MEMORY.md`/`USER.md` writes and retires only provider-
owned mirrors via `previous_content` or `entry_id` — never a broad text delete.

## CLI

```bash
hermes mnemosyne doctor [--no-fix] [--format json]   # read-only; exit 0/1/2
hermes mnemosyne stats [--format json]
hermes mnemosyne recall <query> [--limit N] [--format json|cards|text]
hermes mnemosyne inspect --id <id> [--format json]
hermes mnemosyne backup --output <path>
hermes mnemosyne migrate-from-beam --source <legacy.db> [--dry-run] [--format json]
```

`doctor` exits `0` for `current`/`missing`/`empty`, `1` for `legacy`, and `2`
for blocked states (`foreign`, `not-sqlite`, `newer`, `unrecognised`,
`locked`) or when the resolved store path is not writable. It never creates a
database, directory or config file.
