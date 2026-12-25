# Mnemosyne + Hermes Agent

Native, zero-dependency Hermes memory provider backed by the unified v4
SQLite + FTS5 core (`src/mnemosyne_lite/`).

## 1. Install

```bash
git clone https://github.com/juanmackie/mnemosyne-hermes.git
cd mnemosyne-hermes
./install.sh --dry-run
./install.sh --yes
```

On native Windows:

```powershell
.\install.ps1 -DryRun
.\install.ps1 -Yes
```

## 2. Verify

```bash
hermes mnemosyne doctor --no-fix   # must exit 0
hermes memory status               # mnemosyne installed / available / active
```

Restart the Hermes gateway after installing or updating.

## 3. Database Resolution Precedence

| Order | Source | Notes |
| --- | --- | --- |
| 1 | `memory.mnemosyne.db_path` in `$HERMES_HOME/config.yaml` (or `db_path` passed to `initialize()`) | Wins over `profile_isolation` |
| 2 | `MNEMOSYNE_DB_PATH` | Environment override |
| 3 | `MNEMOSYNE_DATA_DIR` | `<data_dir>/mnemosyne.db` (or `banks/<profile>/mnemosyne.db`) |
| 4 | `$HERMES_HOME/mnemosyne/data/mnemosyne.db` | Default (`~/.hermes/mnemosyne/data/mnemosyne.db`) |

## 4. Tools

| Tool | Default | Purpose |
| --- | --- | --- |
| `mnemosyne_remember` | yes | Store a durable memory (redacted, optional expiry/supersede). |
| `mnemosyne_recall` | yes | Search memories with FTS5/BM25 + precision guards. |
| `mnemosyne_stats` | yes | Show store path, counts, and schema version. |
| `mnemosyne_forget` | yes | Delete a memory by ID (respects session visibility). |
| `mnemosyne_get` | opt-in | Fetch one memory by ID. |
| `mnemosyne_update` | opt-in | Update content, importance, scope, expiry, or metadata. |

Configure `memory.mnemosyne.tools: ["*"]` (or an explicit list) to expose opt-in
tools, or `[]` to disable tool exposure. Unknown tool names fail loudly at startup.

## 5. Migrating Legacy BEAM 3.15.1 Stores

```bash
hermes mnemosyne migrate-from-beam --source /path/to/legacy.db --dry-run
hermes mnemosyne migrate-from-beam --source /path/to/legacy.db
```

The source database is opened strictly read-only and stays byte-identical.

## 6. Uninstall

```bash
./install.sh --uninstall          # keeps memory database
./install.sh --uninstall --purge  # removes memory database and data dir
```
