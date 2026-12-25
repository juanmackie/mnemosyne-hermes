# Troubleshooting

Two surfaces ship here and they fail differently:

- the **Hermes provider** (provider id `mnemosyne`, installed by `./install.sh`
  or `install.ps1`)
- the **lite surface** (`mnemosyne-lite` CLI and its MCP stdio server)

Neither one needs a cloud API key to store or search memory. If a step here
tells you to set one, that is a bug — report it.

## Hermes provider

### `hermes mnemosyne` is not a known command

The provider is not loaded. Either it is not installed, or the running gateway
was started before the install/update.

```bash
./install.sh --dry-run    # shows the venv, plugin target and resolved DB path
./install.sh --yes        # install packages, link/copy the plugin, select provider, run doctor
hermes memory status      # provider installed / available / active
```

Restart the gateway after installing or updating provider code: Hermes caches
the loaded module in `sys.modules` for the life of the process, so a running
gateway keeps executing the old code while a fresh CLI probe looks healthy.

### `hermes mnemosyne doctor` exits 1 or 2

`hermes mnemosyne doctor --no-fix` is read-only (plain `doctor` is also
read-only; there is no repair mode or `--dry-run`). It reports the resolved
`memory DB`, `provider package`, `State`, `Schema`, `Writable`, `Detail` and
`Next` commands:

```bash
hermes mnemosyne doctor --no-fix     # text report
hermes mnemosyne doctor --no-fix --format json
```

Exit codes: `0` for `current`, `missing` or `empty` with a writable path (a
fresh install has no DB yet and is healthy); `1` for `legacy` (the next open
backs it up to `<path>.pre-v4.<n>.bak` and upgrades it to v4); `2` for blocked
states (`foreign`, `not-sqlite`, `newer`, `unrecognised`, `locked`) or a path
that is not writable. Read `Detail` and follow `Next`; a blocked store is never
modified by the report.

`./install.sh` installs `mnemosyne-lite` editable and the provider together
into the Hermes venv; re-run it with `--python`/`--venv`/`--hermes-home` rather
than hand-installing one half.

### The provider loads but is unavailable

Check the plugin entry at `$HERMES_HOME/plugins/mnemosyne`. A symlink must point
at the directory containing `__init__.py` and `plugin.yaml` (for this checkout,
`integrations/hermes-provider/hermes_memory_provider`), not at the repository
root. On systems where directory symlinks are unavailable, the installer falls
back to a copy; run `./install.sh --copy` on Bash to force that mode.

```bash
ls -ld "$HERMES_HOME/plugins/mnemosyne"
hermes mnemosyne doctor --no-fix
```

The provider reports itself unavailable when `mnemosyne_lite` cannot be imported
in the Hermes interpreter. Re-run `./install.sh` with the intended Hermes
interpreter (`--python PATH --hermes-home DIR` or `--venv DIR`) so packages and
plugin deploy to the same environment. If a copied plugin was edited, re-run
the installer to refresh it.

### Memory is written somewhere unexpected

Print the resolved path and pin it if needed:

```bash
hermes mnemosyne doctor --no-fix   # prints memory DB path and writable state
hermes mnemosyne stats             # counts and namespaces
hermes mnemosyne stats --format json
```

Path precedence is `memory.mnemosyne.db_path` (or `db_path` passed to
`initialize()`) > `MNEMOSYNE_DB_PATH` > `MNEMOSYNE_DATA_DIR` >
`$HERMES_HOME/mnemosyne/data/mnemosyne.db` (`$HERMES_HOME` defaults to
`~/.hermes`). With `profile_isolation` enabled and a non-default profile,
`banks/<profile>/mnemosyne.db` is used under the data directory; an explicit
`db_path` always wins over isolation. The lite surface's store
(`~/.mnemosyne-lite/mnemosyne.db`) is a different file — seeing one and not the
other is expected.

### Hermes version

There is no supported `hermes-agent` range and no startup warning; the provider
has no Hermes version requirement. An upgrade problem shows up as a provider or
config error, not as a version warning.

### A tool returns `{"ok": false, "error": ...}`

Provider tool calls return a JSON string; a failure is `{"ok": false, "error":
"..."}`. Common causes are a tool name not exposed by the configured `tools`
list, an unavailable store (`system_prompt_block()` names an initialization
error), or a skipped `agent_context`. Run `hermes mnemosyne doctor --no-fix`
first, then restart the gateway after fixing the cause.

### `mnemosyne: configuration error: ...`

`$HERMES_HOME/config.yaml` is malformed or has an invalid `memory.mnemosyne`
value (for example a bad profile name, `default_scope` other than `session` or
`global`, a non-list for a list key, or an invalid `ignore_patterns` regex).
Config files are read as UTF-8 and never created or rewritten by a read. Fix the
key using [docs/HERMES_CONFIGURATION.md](docs/HERMES_CONFIGURATION.md), then
restart the gateway.

## Lite surface

### Which state is the store in?

`mnemosyne-lite doctor` answers without opening the store for use, so it works
exactly when every other command fails:

```bash
mnemosyne-lite doctor                 # state, schema, next command; exit 0 ok, 1 attention, 2 blocked
mnemosyne-lite doctor --format json   # same report, stable keys, for a script or agent
```

The state names are the contract: `missing`, `empty`, `legacy`, `current`,
`newer`, `unrecognised`, `foreign`, `not-sqlite`, `locked`. `attention` means
create or upgrade (`init`); `blocked` means this release will not open the file
and the report's `detail` says what was and was not modified. `diagnostics` adds
live counts and PRAGMAs to the same report; it never creates a store and never
upgrades one. See [docs/STATE_MACHINES.md](docs/STATE_MACHINES.md).

### `no Mnemosyne database at <path> (nothing was created)`

Read and maintenance commands refuse to invent a store, so a mistyped path
cannot answer "0 memories". Create it with `init` or `remember`, restore it from
an explicit backup, or point the command at an existing store:

```bash
mnemosyne-lite init
mnemosyne-lite --db-path /path/to/mnemosyne.db list
```

`mnemosyne-lite doctor` reports `missing` at the resolved path; `diagnostics`
prints that path plus live internals when the store is usable.

### `Unsupported DATABASE_URL scheme 'postgres'`

Storage is SQLite-only. `DATABASE_URL` is accepted for the `sqlite`, `sqlite3`
and `file` schemes (`sqlite:///var/lib/mnemosyne.db` and a plain path both work);
anything else is rejected loudly rather than used to create a file named after
the URL.

### The store is refused as foreign or unreadable

The path holds a database this project did not write (another tool's SQLite
database, or a file from a schema this release does not recognize). Use a path
you created with `mnemosyne-lite init`, or a backup made by `mnemosyne-lite
backup`. `mnemosyne-lite doctor` reports `foreign`, `not-sqlite` or `locked`,
which are different problems with different fixes.

### The MCP server exits immediately

It serves an **existing** store and never creates one, so a wrong or missing
path fails at startup instead of answering every request with an error. Run
`mnemosyne-lite init` first, or set `MNEMOSYNE_DB_PATH` / `--db-path` at the
client. Nothing but JSON-RPC goes to stdout, so a client that logs stray output
will show it as a protocol error.

### I need structured output

Pass `--format json` (before or after the subcommand). `init`, `remember`,
`describe`, `bootstrap`, `backup`, `restore`, `maintenance`, `diagnostics` and
`doctor` print one JSON object; `recall` and `list` print one JSON array. Text
mode preserves existing command-specific output.

```bash
mnemosyne-lite recall --query "race condition" --format json | jq -r '.[].content'
```

### `restore` did not do what I expected

`restore` replaces the file at `--db-path` (default
`~/.mnemosyne-lite/mnemosyne.db`), asks for confirmation unless `--yes` is given,
stages and validates the backup as a store, writes a
`<db>.pre-restore.<timestamp>` copy when the destination exists, then installs
the new store (`sqlite3.backup()` for an existing live destination, rename for a
new path). A refused or truncated backup leaves the old store untouched; look
for the pre-restore copy if you want to go back.

### `maintenance --auto-apply` deleted nothing

With no `--yes`, it asks before deleting exactly-identical duplicates, and a
closed or piped stdin counts as "no". Near-duplicate proposals are only reported.

### `mnemosyne-lite: command not found`

It is the console script of this repository's package. Install it in the
environment you are using:

```bash
pip install -e .
python -m mnemosyne_lite.cli --help
```

`./install.sh` installs it editable into the Hermes venv with the provider; a
standalone CLI/MCP environment can use `pip install -e .`. See
[integrations/hermes-provider/README.md](integrations/hermes-provider/README.md)
for provider setup.

## Repository checks

```bash
./test-all.sh --skip-llm     # unit + native provider pytest suite
bash scripts/checks.sh       # repo gates: version drift, secrets, exec bits, unified eval gates
pre-commit run --all-files   # ruff check/format, mypy, shellcheck, yamllint
```

`pre-commit` uses tools on `PATH`, not pinned downloads: install `ruff`, `mypy`,
`shellcheck-py`, `yamllint` and `pre-commit` first, or the hooks fail with
"command not found". `scripts/checks.sh` is the registry for gates that
`pytest tests` does not run; a gate in neither place is invisible in CI.

## Getting help

Open an issue at <https://github.com/juanmackie/mnemosyne-hermes/issues> and use
the bug report template — it asks for the version, the platform, the install
method and the output that made you look here. Redact paths and any credentials
before pasting output.
