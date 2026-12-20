# Memory maintenance

A memory system that is never maintained does not fail loudly. It gets slower,
its file grows a freelist it never reuses, its consolidation tiers stop moving,
and one day an interrupted write leaves a file that no longer opens. This page
is the scheduled work that prevents that, and the rules that make it safe to run
unattended.

Everything here is deterministic, local, and keyless. The jobs run with
`--no-agent`, so they cost no model tokens and cannot be talked into doing
something else.

## Install it

`./install.sh` registers these jobs by default. Standalone, or to repair them
after moving the checkout:

```bash
git clone https://github.com/juanmackie/mnemosyne-hermes.git
cd mnemosyne-hermes
scripts/maintenance/install-crons.sh --dry-run   # print the plan, change nothing
scripts/maintenance/install-crons.sh             # register what is missing
scripts/maintenance/install-crons.sh --list      # present / MISSING per job
```

The installer is idempotent: it looks each job up by name before creating it, so
re-running after an update repairs missing jobs and never duplicates the ones
already registered. It also rewrites the wrapper scripts under
`$HERMES_HOME/scripts/`, which is how a moved checkout or a changed interpreter
gets fixed. To back it out:

```bash
scripts/maintenance/install-crons.sh --uninstall
```

Nothing is deleted except the cron entries and their wrappers; your memory
database and its backups are untouched.

The plan prints the **Database** the jobs will maintain. Check that line before
you leave it unattended — a gateway that does not use `~/.hermes` (Docker images
and multi-profile hosts often do not) needs `HERMES_HOME` exported first,
because the resolved home is baked into every wrapper:

```bash
HERMES_HOME=/path/to/hermes-home scripts/maintenance/install-crons.sh
```

### Updating an existing install

Re-running the installer adds missing jobs, repairs their wrapper scripts, and
leaves existing jobs exactly as they are — including their schedule. That is
deliberate: a schedule you changed by hand stays yours.

Schedules can change between releases. This release moved
`mnemosyne-sweep-orphans` from **Saturday 03:00** to **Saturday 03:05**, so it
no longer starts in the same minute as the daily `mnemosyne-doctor-check`
(03:00). An install that already registered the old job keeps running it at
03:00 until you replace that one job yourself:

```bash
hermes cron list                        # note the id next to mnemosyne-sweep-orphans
hermes cron remove <id>                 # removes only that job
scripts/maintenance/install-crons.sh    # re-registers it at the new time
```

The sweep is idempotent, so skipping a week while you do this is harmless.
`install-crons.sh --uninstall` also works, but it removes every Mnemosyne job,
not just the moved one. Do not edit the cron state files by hand.

## What runs

| Job | Schedule | Command | What it does |
| --- | --- | --- | --- |
| `mnemosyne-backup` | daily 02:30 | `backup --keep 14` | Consistent snapshot, full integrity check, prunes to 14 |
| `mnemosyne-consolidate` | daily 21:20 | `consolidate` | Engine consolidation: working → episodic → BEAM tiers |
| `mnemosyne-sweep-orphans` | Saturday 03:05 | `sweep-orphans` | Deletes vectors and gists whose memory row is gone; idempotent, skipped while a writer holds the database |
| `mnemosyne-verify` | Sunday 03:10 | `verify --full --fail-on-orphans` | Full `integrity_check` + WAL/freelist thresholds; fails while orphan rows exist |
| `mnemosyne-hygiene` | Sunday 03:40 | `hygiene` | Noise audit — reports candidates, deletes nothing |
| `mnemosyne-compact` | 1st of month 03:30 | `compact` | `VACUUM`, only above a 20% freelist, after a verified checkpoint |
| `mnemosyne-update-check` | daily 09:00 | `update.sh --check --quiet` | Notify-only update check — prints the new commits when an update exists, nothing when current; never applies anything |
| `mnemosyne-doctor-check` | daily 03:00 | `hermes mnemosyne doctor --no-fix` | Read-only drift check. A failure calls for `hermes mnemosyne doctor`. The symlinked provider also checks and repairs audited engine drift at [gateway startup](../integrations/hermes-provider/README.md#gateway-startup-after-a-pm-rebuild). |

The schedules are deliberately spread out across the day and the week (the
weekly sweep starts five minutes after the daily doctor check, not with it),
and compaction is monthly because it is the only command that rewrites the
file.

### Output policy

Cron with `--no-agent` delivers stdout verbatim, and **empty stdout is silent**.
That is the whole contract:

- a clean run prints nothing;
- a threshold breach, a compaction, or a skipped engine call prints one line;
- a real failure writes to stderr and exits non-zero, which Hermes surfaces as a
  failed job.

If you never hear from these jobs, that is the intended state. `hermes cron runs
<name>` shows history.

## The commands, by hand

The installer schedules `scripts/maintenance/mnemosyne-maintain.py` for the
six maintenance jobs, `scripts/update.sh --check --quiet` for the daily
update check, and `hermes mnemosyne doctor --no-fix` for the daily doctor
check. You can run the same commands yourself at any time.

```bash
S=scripts/maintenance/mnemosyne-maintain.py

python3 $S report                      # one line: size, freelist, WAL, integrity, row counts
python3 $S verify                      # quick_check; -v for detail; --json for machines
python3 $S backup -v                   # snapshot + integrity check + retention
python3 $S consolidate -v              # tier consolidation, database-wide (passes --all-sessions to the engine CLI)
python3 $S hygiene -v                  # noise audit, report only
python3 $S compact -v                  # VACUUM if freelist > 20%; --force to test
python3 $S sweep-orphans -v            # delete vectors and gists whose memory row is gone
python3 $S backfill -v                 # embed rows that have no vector yet
```

`sweep-orphans` deletes only vector rows and gists whose memory row no longer exists,
in `vec_working`, `vec_episodes`, `memory_embeddings` and `gists`, and nothing else. A
second run deletes zero. When the store contains `vec_working` or
`vec_episodes`, run `sweep-orphans` under the engine Python interpreter (with
`sqlite-vec` installed) — running it without `sqlite-vec` exits non-zero rather
than reporting unreadable vec0 tables as clean. The schema probe and the orphan
counts run in one read transaction, and a store that cannot be read fails the
run (exit 1, with a JSON `error` for `--json`) instead of reporting zero
orphans; a writer holding the database is still a documented skip (exit 0,
JSON `skipped: busy`). `backfill` asks the engine to
embed rows with non-empty content that have no vector yet and to mirror the
vectors it already has; it works on any resolved database path, never rewrites
a row's content, skips a row that changed while its batch was embedding, and
commits per batch (`--batch-size`, default 64) so an interrupted run resumes
where it stopped. `--dry-run` prints the plan and loads no model;
`--include-mismatched-model` also re-embeds vectors left behind by a previous
embedding model. Neither command can create a database, and neither summarises
or reindexes every row — that stays the deliberate `mnemosyne reindex`.

`verify` warns when working or episodic embedding coverage drops below 99%
(configurable via `MNEMOSYNE_EMBEDDING_COVERAGE_WARN`), fails (exit 1) when an
unembedded gap reaches `MNEMOSYNE_EMBEDDING_GAP_ERROR` (optional integer), and
fails (exit 1) when a majority of stored embeddings were built by a different
model than `MNEMOSYNE_EMBEDDING_MODEL` (or the default `BAAI/bge-small-en-v1.5`).
Orphan rows — embeddings, vector rows and gists whose owning memory is gone —
are printed as warnings; `verify --fail-on-orphans` (what the weekly job runs)
exits 1 while any remain, and `sweep-orphans` removes them.

The database is resolved exactly as the provider resolves it: `--db-path`, then
`memory.mnemosyne.db_path` in the Hermes config, then `MNEMOSYNE_DB_PATH`, then
the engine default under `$HERMES_HOME`. The config is read by a small
indentation-aware parser rather than a YAML library, because a cron interpreter
without PyYAML would otherwise fall through to the engine default and maintain a
different database; when `--hermes-home` is given explicitly and is not a
directory, the script refuses instead of guessing.

## Safety rules (and why each exists)

These are not style preferences. Each one is a failure that was observed before
it was encoded.

**Read-only commands never invent a database.** `verify`, `hygiene`, and
`compact` refuse a path that does not exist. A typo in `--db-path` must fail, not
create an empty database that looks healthy.

**The engine is never allowed to pick its own target.** The engine CLI resolves
its database from `MNEMOSYNE_DATA_DIR` as `<data_dir>/mnemosyne.db` and ignores
`MNEMOSYNE_DB_PATH`. Left alone it will happily create an empty database and
report a successful consolidation. The runner pins the data directory, refuses a
database whose filename is not `mnemosyne.db`, and refuses to run if the target
is missing. When it cannot target the resolved database it prints a `skipped`
line instead of pretending to work.

**Snapshots are self-contained and land atomically.** SQLite's backup API
writes a copy that inherits WAL mode from page 1. The snapshot is flattened to
`journal_mode=DELETE` before it is renamed, because a `.db` moved away from its
`-wal` is a silently truncated backup. Backups and the pre-compaction checkpoint
both reserve their final name, write to an exclusive randomized temp file in
the same directory (mode 0600, kept through the rename), run a full
`integrity_check`, and only then rename over the reservation. An interrupted run
leaves the reservation and its own temp file at worst, never a truncated file
under a real backup name. Cleanup removes only the temp file this run created:
a pre-existing `*.partial` or sidecar next to the target is never deleted.

**Pruning only touches proven snapshots.** Retention matches the
`mnemosyne-*.db` pattern this tool writes, and then only counts a file that is
a regular SQLite database whose header page count agrees with its change
counter/version-valid-for numbers and with the actual file length, with no hot
`-wal`/`-journal`. Empty reservations, header-only fragments, whole-page
truncations and symlinks are left alone rather than deleted. Set `--keep 0` to
disable pruning, or `--no-prune` for a single run.

**Only compaction rewrites the file, and only with a way back.** `compact`:

1. skips unless `freelist_count / page_count > 0.20` (or `--force`);
2. checks there is at least 2× the database size free on disk;
3. writes a full, verified `*-precompact.db` checkpoint;
4. `VACUUM`s in autocommit mode;
5. re-runs `integrity_check` and reports the before/after size.

If a live writer holds the database, `VACUUM` fails as `locked`/`busy`; that is
treated as a skip, not an error, and the next scheduled run retries. The
checkpoint snapshot retries a busy database for a bounded time first, then
skips the run; any other checkpoint error aborts loudly. `backup` has no retry
budget: a locked source fails the run (exit 1) instead of waiting.

**Hygiene is report-only.** `hygiene` calls the engine's `audit`, never
`clean`. Deciding that a memory is noise is a judgement call, and automated
deletion of memories is not something a cron job should be allowed to do.

## Restore from a snapshot

Snapshots are plain SQLite files in `$HERMES_HOME/backups/mnemosyne/`
(override with `--backup-dir` or `MNEMOSYNE_BACKUP_DIR`).

1. Stop the Hermes gateway so nothing holds the database.
2. Move the current database aside — do not delete it.
3. Copy the snapshot to the resolved database path.
4. Remove the stale `-wal` and `-shm` files next to the old database.
5. Start the gateway and run `hermes mnemosyne doctor --no-fix`.

```bash
systemctl --user stop hermes          # or however your install runs the gateway
DB=~/.hermes/mnemosyne/data/mnemosyne.db
mv "$DB" "$DB.broken-$(date +%s)"
cp ~/.hermes/backups/mnemosyne/mnemosyne-<stamp>.db "$DB"
rm -f "$DB-wal" "$DB-shm"
```

The engine also has `mnemosyne backup` / `mnemosyne restore` for gzipped
archives; this suite keeps plain `.db` files because they are inspectable with
any SQLite client, which matters more during an incident than a compression win.

## Tuning

| Knob | Default | Where |
| --- | --- | --- |
| Snapshots retained | 14 | `--keep` / the installer's job definition |
| Compaction threshold | 0.20 freelist | `--threshold` |
| WAL warning | 512 MiB | `WAL_WARN_BYTES` in the script |
| Freelist warning | 35% | `FREELIST_WARN_THRESHOLD` |
| Delivery target | Hermes default | `MNEMOSYNE_CRON_DELIVER` |
| Interpreter | Hermes' own venv | `PYTHON_BIN` |

Hourly or half-hourly memory churn on a busy agent produces a WAL that looks
alarming but is normal; the warning is a checkpoint hint, not corruption.

## What this suite deliberately does not do

- **No LLM in the loop.** No summarisation, dedup, or "cleanup" by a model.
- **No automatic memory deletion.** Deduplication and decay belong to the engine
  or to an agent with the user in the loop.
- **No vector reindex.** `mnemosyne reindex` is expensive and model-dependent;
  run it deliberately when the embedding model changes.
  `backfill` is the bounded alternative: it fills the gaps it can see and leaves
  every stored vector it cannot improve, with the content and rows untouched.
- **No network calls.** Nothing is uploaded, and no key is required.

## Windows

The maintenance script is pure Python and runs on native Windows. The cron
installer is bash; on Windows, register the same six maintenance commands with
Task Scheduler, pointing at `python` and
`<repo>\scripts\maintenance\mnemosyne-maintain.py` with the arguments shown in
the table above.

## Troubleshooting

| Symptom | Meaning |
| --- | --- |
| `skipped — engine tooling only targets a database named 'mnemosyne.db'` | The provider is configured with a non-standard filename; move the database to `.../data/mnemosyne.db` or run consolidation yourself. |
| `hygiene: skipped — engine CLI (mnemosyne) not found` | The pinned engine is not reachable from the interpreter the job uses. Re-run `./install.sh`, or set `MNEMOSYNE_CLI` to its full path. |
| `compact: skipped, database busy` | A writer held the database for the whole 30 s window. Harmless; it retries next month. |
| `verify: freelist …% — run compact` | The file has grown but not shrunk. Next monthly run will compact it, or run `compact` now. |
| `consolidate FAILED` with engine output | Read the last lines; usually a schema migration the engine wants to run. Run `hermes mnemosyne doctor --no-fix`. |
