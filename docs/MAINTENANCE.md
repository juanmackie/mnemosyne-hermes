# Maintenance

The unified v4 SQLite store self-maintains WAL checkpoints and incremental FTS5
merges on the write path. No consolidation daemon or orphan-vector sweeper is
needed.

## Scheduled Backup

`./install.sh` registers one optional daily Hermes cron job (`mnemosyne-backup`,
02:30, verified SQLite snapshot with 14 retained). Manage it with:

```bash
scripts/maintenance/install-crons.sh --dry-run
scripts/maintenance/install-crons.sh
scripts/maintenance/install-crons.sh --list
scripts/maintenance/install-crons.sh --uninstall
```

## Manual Commands

```bash
python3 scripts/maintenance/mnemosyne-maintain.py report
python3 scripts/maintenance/mnemosyne-maintain.py verify --verbose
python3 scripts/maintenance/mnemosyne-maintain.py backup --keep 14 --verbose
```

Safety guarantees:
- No command ever creates a missing database.
- `verify` and `report` are strictly read-only (`mode=ro` + `state.inspect()`).
- `backup` writes an atomic `sqlite3.backup()` snapshot, runs `PRAGMA quick_check`
  before promoting it, and prunes only verified snapshots older than `--keep`.
