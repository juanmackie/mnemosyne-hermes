# State machines

This report inventories the state machines in this repository. Two are declared
in code: the lite store's lifecycle (`src/mnemosyne_lite/state.py`, enforced by
`tests/test_lite_state.py`) and turn capture (`ops.capture_turn`'s `status` and
`reason`). The rest are behaviour spread across storage, the MCP server, the
native provider, the installers, the updater and the maintenance script.

## Observing a machine

| Machine | Ask this |
| --- | --- |
| Lite store state | `mnemosyne-lite doctor --format json` |
| Lite store internals | `mnemosyne-lite diagnostics --format json` |
| Lite WAL drain | the same diagnostics (`wal` flag); the drain itself has no report — see below |
| Lite turn capture | `mnemosyne_sync_turn` result: `status` + `reason` |
| Lite MCP server | the JSON-RPC reply; `isError` separates "no match" from "store broken" |
| Provider install / deployment | `./install.sh --dry-run`, then `hermes mnemosyne doctor --no-fix` |
| Provider runtime health | `hermes mnemosyne doctor --no-fix` (exit code, state and writable check) |
| Update | `scripts/update.sh --check` (exit 10 means an update or install is pending) |
| Maintenance backup / verify / report | `python3 scripts/maintenance/mnemosyne-maintain.py verify` |

## Lite store lifecycle (declared)

`StoreState` in `src/mnemosyne_lite/state.py` is the complete set. One policy
function (`classify_facts`) decides the state; the storage open path and
`mnemosyne-lite doctor` both call it, so the two cannot disagree.
`tests/test_lite_state.py` drives each state through the report, and through the
storage open path wherever one applies (`missing` and `locked` have none), then
checks that classification changes no bytes and creates no files.

| State | Severity | Meaning | Next |
| --- | --- | --- | --- |
| `missing` | attention | no file at the path | `mnemosyne-lite init` |
| `empty` | attention | a SQLite file with no tables | `mnemosyne-lite init` |
| `legacy` | attention | ours at v0-v3; the next open backs it up to `<path>.pre-v4.<n>.bak` and upgrades it to v4 | `mnemosyne-lite init` |
| `current` | ok | ours at v4, the shipped schema | `describe`, `recall` |
| `newer` | blocked | stamped by a newer release; never downgraded | update the checkout: `scripts/update.sh --apply` |
| `unrecognised` | blocked | a sentinel this release neither writes nor migrates (for example a negative value) | point `--db-path` at a lite store |
| `foreign` | blocked | valid SQLite, not this store's schema (another tool or schema) | point `--db-path` at a lite store |
| `not-sqlite` | blocked | cannot be read as SQLite: wrong file, damaged file, or a directory | point `--db-path` at a SQLite file, or restore a backup into a new path |
| `locked` | blocked, transient | another connection holds the file | retry; do not diagnose |

`doctor` prints the `Next` column with `--db-path` filled in, so each hint is a
command you can paste (and it targets the store the report described, not the
default one).

Exit codes: `0` ok, `1` attention (create or upgrade), `2` blocked. Both
`doctor` and `diagnostics` return them, but only `doctor` promises to answer
without opening the store for use, and `diagnostics` adds live counts and
PRAGMAs to the same report. Classification reads only (no DDL, no DML, no
persistent pragma) and opens a cleanly checkpointed WAL store with
`immutable=1`, so it creates no `-shm`/`-wal` sidecar and needs no write access
to the directory. A store with pending WAL frames is read through them, so
SQLite may create its transient `-shm` index; if write access is impossible, the
report falls back to the last checkpoint and says the WAL was not read.

Opening for use is a separate sequence with its own states: construct and
classify, refuse before any write, back up an older store, migrate inside one
transaction, configure, then commit. A lock during that sequence is retried
`OPEN_ATTEMPTS` times before it fails. See `PythonMemoryStorage._init_schema`
and `_init_schema_resilient`.

SQLite serializes migration writes; classification and backup occur before the
write lock, so concurrent migration and retry behavior needs further
investigation.

## Lite memory and access accounting

| State | Event | Next state / effect |
| --- | --- | --- |
| Absent | Valid remember | Insert and commit, return ID |
| Insert collision | Integrity error | Raises; a 64-bit random id makes a collision negligible |
| Present | Recall | Return matching rows and buffer access IDs per thread |
| Buffered | Flush succeeds | Commit counts, clear buffer and patch local cache |
| Buffered | Flush fails | Drop batch, roll back its partial updates (savepoint), invalidate cache |

Each thread owns its connection, pending buffer and recall cache. Other
connections' commits invalidate cached search results through SQLite's
`data_version`; local changes use `total_changes`. Access counts are explicitly
best effort. A remember retry is not an idempotency mechanism: repeating a
successful call creates another memory.

## Lite WAL drain and writer fold

The checkpoint is split across two actors that must not compete. The drain
thread copies WAL frames back into the database file (PASSIVE only, never a
reset) while writes continue. The writing connection performs the reset. The
writer's fold is the hard bound; the drain only moves work off the write path.

| State | Event | Next state / effect |
| --- | --- | --- |
| No drain thread | First committed write (`_note_write`) | Drain starts lazily; a read-only store never spawns it |
| Drain running | ≥16 writes since last pass and 4 MiB ≤ WAL < 20 MiB | One PASSIVE copy pass on a short-lived connection (busy timeout 0) |
| Drain running | PASSIVE pass reports busy | Back off by one write slice; do not spin |
| Drain running | Writer sets `_fold_now` | Drain stands down before its next pass |
| Folding (writer) | Writer folds | PASSIVE residual on own connection, then TRUNCATE re-issued while busy, up to a 10 s deadline |
| Folding | Deadline expires | Log stays where it was; next write re-tests the size |
| Drain running | `close()` | Signal stop, wake, join up to 30 s; daemon thread cannot wedge exit |

`_maybe_checkpoint` runs from write paths; every 100th check per thread folds
when the WAL is at least 20 MiB. `_drain_guard`
double-checks thread creation. `_stop_drain` clears the thread fields before
joining, so a write racing `close()` can start a fresh drain on a closing store;
no test establishes that interleaving safe. The signal is cleared before the
write counter is read, so a write landing during a pass is not slept through.
See `_drain_wal`, `_fold`, `_maybe_checkpoint` in `src/mnemosyne_lite/storage.py`.

## Lite sync turn

`ops.capture_turn` decides every turn captured by the lite MCP server and the
provider. Skip rules run in fixed order; the first match is reported.

| State | Event | Next state / effect |
| --- | --- | --- |
| Received | `execution_context` is a skip context (`cron`, `flush`, `subagent`, `background`, `skill_loop`) | `status: skipped`, `reason: execution_context`, no write |
| Received | `speaker` is not `user` | `status: skipped`, `reason: speaker`, no write |
| Received | `policy_owner` is neither `mnemosyne` nor empty | `status: skipped`, `reason: policy_owner`, no write |
| Received | blank text | `status: skipped`, `reason: blank_text`, no write |
| Received | an `ignore_patterns` regex matches (provider path) | `status: skipped`, `reason: ignore_pattern`, no write |
| Surviving | redacted text already stored in the namespace | `status: duplicate` and `source_memory_id`; no second row |
| Surviving | otherwise | `status: captured`; one memory with `context: sync_turn` and redacted content |

Input validation precedes dispatch. The deduplication key is the redacted text
plus the namespace; `session_id` is accepted but is not part of the key. MCP
callers do not pass `ignore_patterns`, so the lite MCP server reports the first
four reasons only. See `ops.capture_turn` and `tools._sync_turn`.

## Lite restore

`mnemosyne-lite restore` confirms, then calls `ops.restore_store`.

| State | Event | Next state / effect |
| --- | --- | --- |
| Requested | Source missing, or existing destination fails classification | Refused; destination unchanged |
| Requested | Confirmation declined | Cancelled; destination unchanged |
| Preflight passed | Source replayed/copied into a staged temp file next to the destination | Staging; SQLite backup or gzip SQL dump accepted |
| Staging | Staged file opens as a Mnemosyne store | Valid stage (legacy stores get their pre-v4 backup named after the destination) |
| Staging | Validation fails | Error; staging cleaned up; destination unchanged |
| Validated | Destination exists | Write `<dest>.pre-restore.<epoch>` safety backup via SQLite backup API |
| Validated | Destination exists | Copy stage into destination with SQLite backup API (converting page size and rebuilding FTS/recall-key indexes if needed) |
| Validated | Destination absent | Rename stage to destination |
| Installed | Success | Return destination, backup and safety backup path |

The destination must classify as a store before persistent writes; the source is
validated before installation. The safety snapshot is taken after staging and
validation, before installation, so writes committed between the snapshot and
installation can be overwritten by the restore and are not in that snapshot.
Restore is an explicit replacement, not a merge. It has no cross-process
application-level lock preventing two restores or a destination path replacement
during preflight; those interleavings are not established safe by the
regression tests. `tests/test_restore_live.py` covers live-destination restore;
`tests/test_lite_cli.py` covers refusals, confirmation and gzip dumps.

## Lite MCP server

| State | Event | Next state / effect |
| --- | --- | --- |
| Starting | Database missing or blocked | Raise `StorageError`; create nothing |
| Starting | Existing store opens | Enter request loop with one storage object |
| Request line | Invalid JSON-RPC envelope or params | Return invalid-request / parse error when an ID can be read |
| Request line | Notification without ID | Ignore without response |
| Request line | `initialize`, `ping`, or `tools/list` | Return method result |
| Tool call | Tool succeeds | Return structured content and `isError: false` |
| Tool call | Tool raises | Return text error and `isError: true` |
| Request line | Unknown method | Return method-not-found |
| EOF or loop exit | Finally | Close storage and its connection |

The stdio channel carries only newline-delimited JSON; storage exceptions stay
separate from "no match," and shutdown closes the thread-local storage
connection. See `src/mnemosyne_lite/mcp.py` and `tests/test_lite_mcp.py`.

## Native provider lifecycle

Source: `MnemosyneMemoryProvider` in
`integrations/hermes-provider/hermes_memory_provider/__init__.py`.

| State | Event | Next state / effect |
| --- | --- | --- |
| New / inactive | `is_available()` | Imports `mnemosyne_lite` and `PythonMemoryStorage`; records `unavailable_reason` on failure |
| New / inactive | `initialize()` | Closes prior storage, resets flags/prefetch state, loads settings, resolves tools and DB path, validates `ignore_patterns` regex; then marks initialized |
| Initializing | Config/tool/regex/db-path error | Raises `ConfigError`/`ValueError`; storage not opened |
| Initialized | `agent_context` in `skip_contexts` | Returns without opening storage (`_storage is None`) |
| Initialized | Otherwise | Opens `PythonMemoryStorage(db_path)`; on failure records `_init_error` and leaves storage unavailable |
| Active | `shutdown()` | Closes storage, suppressing close errors |
| Active | Re-`initialize()` | Prior storage is closed first; new state is loaded and opened (or recorded unavailable) |
| Unavailable | Tool call | Returns `{"ok": false, "error": "Mnemosyne is unavailable: ..."}` |
| Unavailable | `system_prompt_block()` | Names the initialization error or reports unavailable configuration |

`queue_prefetch()` is a no-op; the provider has no consolidation worker or
background writer thread. `identity_signature()` hashes the effective config,
and `backup_paths()` resolves the configured store path read-only without
opening the database.

## Provider prefetch

| State | Event | Next state / effect |
| --- | --- | --- |
| Call begins | No storage or skipped context | Return empty string |
| Call begins | Otherwise | Read `storage.prefetch_context(...)` (read-only), render Identity / Open Loops / Relevant Memories / Recent Context, bound to `prefetch_total_chars` with `… [truncated]` |
| Assembling | Raw tool/delegation rows | Filtered out unless `include_raw_tool_capture` is true |
| Assembling | Source returns rows | Skip rows already shown in other sections (deduplicate by id) |
| Assembling | Exception | Increment `errors`, set last error, return empty string |
| Complete | `get_prefetch_diagnostics()` | Reports `calls`, `returned_chars`, `truncated`, `last_ms`, `errors` |
| Complete | `recall_status()` | Returns `Mnemosyne: <count> memories` only when the last context was non-empty, had items and no error |

## Provider turn capture and native mirrors

| State | Event | Next state / effect |
| --- | --- | --- |
| `sync_turn` | No storage or skipped `agent_context` | No capture |
| `sync_turn` | Configured `sync_roles` include `user`/`assistant` | Capture via `ops.capture_turn` (`source: sync_turn`, importance 5/4) |
| `sync_turn` | `tool` role enabled and `messages` present | Last 5 non-empty tool/function messages captured (8000-char cap, `source: conversation_tool`, importance 2) |
| `sync_turn` | Capture raises | Logged at debug, not propagated to the caller |
| `on_delegation` | `delegation` role enabled and context not skipped | Task/result captured only if not `ignore_patterns`-matched; bounded to 4096 chars, `source: conversation_delegation` |
| `on_memory_write` | `add` or `replace` | Store a mirror with marker metadata (`target`, `session_id`, `entry_id`, `content_sha256`); `remove` retires matching owned mirrors |
| `on_memory_write` | `replace` with `previous_content` or `entry_id` | Retire owned mirrors matching that entry/hash or session+previous-content hash, excluding the new row |
| Native mirror | Retire attempt | Only rows carrying `hermes_native_mirror` metadata are considered; other memories are untouched |
| `on_pre_compress` | Messages list | Return bounded excerpt of last up to 6 user/assistant contents (4000 chars) |
| `on_session_switch` | New session | Update id, clear last prefetch context/count; reset turn count on reset/rewound |
| `on_session_end` | End | No-op |

Mirror examples: user native memory is stored with prefix `[HERMES NATIVE USER]`,
importance 7 and global scope; memory mirror uses importance 5 and session scope.
See `MnemosyneMemoryProvider` in the provider package and
`tests/test_native_provider.py`.

## Provider installer deployment

Both installers never create or open the memory database; only
`--uninstall --purge` removes it.

| State | Event | Next state / effect |
| --- | --- | --- |
| Preflight | Provider package, venv/python or plugin path invalid; missing Hermes CLI with existing config | Refuse before mutation (`--dry-run` prints the plan and exits) |
| Installing | Bash: install `mnemosyne-lite` editable and provider into venv | Failure fails install |
| Staging | Bash: stage plugin link (or copy with `--copy`/fallback) in sibling temp directory; move existing plugin aside; promote stage | Previous plugin kept as recovery copy until commit |
| Selecting | Configure `memory.provider=mnemosyne` via Hermes CLI (or create config when absent) | Verify config selects provider; existing config backed up by Bash |
| Verifying | Check one `mnemosyne` provider registration, one CLI command, provider `is_available()`; run `hermes mnemosyne doctor --no-fix` when CLI exists | Pass -> commit; Bash failure restores previous plugin/config (or preserves recovery copy if restore fails) |
| Scheduled jobs | Bash install (unless `--no-crons`) | Register daily backup job; failure warns but install succeeds |
| PowerShell install | Any failure after copy/doctor | Exits non-zero; previous plugin/config is not restored (PowerShell installs by copying directly) |
| Uninstall | Preflight valid plugin link/provider directory | Remove plugin, uninstall packages; keep memory unless `--purge` |
| Uninstall `--purge` | Confirmed | Remove data directory and resolved DB files (Bash checks safe path; PowerShell removes `DbPath`, `-wal`, `-shm`) |

Bash holds no lock across install; the PowerShell installer is a direct copy
flow and has no runtime test suite in this checkout. Installer test coverage is
`tests/test_install.py` (Bash).

## Update and maintenance

| Machine / state | Event | Next state / effect |
| --- | --- | --- |
| Update lock | Start | Acquire `<git-dir>/mnemosyne-update.lock` directory with pid file; refuse a live owner; reclaim a dead owner after verification; remove on exit |
| Update check | Fetch failure or divergence | Error (exit 1) |
| Update check | Equal/local ahead | Up to date (exit 0); exit 10 when the install-state stamp records a different commit (a missing stamp counts as up to date for `--check`) |
| Update check | Remote ahead | Print commits; exit 10; changes nothing |
| Update apply | Wrong branch or tracked changes | Refuse |
| Update apply | Fast-forward, install and doctor succeed | Updated; write `<git-dir>/mnemosyne-install-state.json` |
| Update apply | Install or doctor fails | Reset checkout to previous HEAD, attempt previous install/verify, report failure (exit 1) |
| Backup | Database missing | Warn `backup FAILED` and exit 1; create nothing |
| Backup | Snapshot passes verification | Publish atomically named snapshot (`mnemosyne-<UTC>.db`), prune old verified snapshots beyond `--keep` |
| Backup | Snapshot fails verification or write error | Remove partial snapshot; exit 1 |
| Verify / report | Database missing or state not `current` | Fail with warning |
| Verify | `integrity_check` passes | Exit 0 (read-only) |
| Report | Count + `quick_check` pass | Print size/WAL/rows; exit 0 (read-only) |

`update.sh` serializes its own runs with the directory lock and never touches
the memory database; external git operations are not covered by that lock.
Maintenance snapshot names are reserved atomically with `O_CREAT | O_EXCL`,
preventing concurrent backup processes from overwriting the same file. See
`scripts/update.sh`, `scripts/maintenance/mnemosyne-maintain.py` and
`tests/test_update.py`, `tests/test_maintenance_script.py`.

## Verification and scope

Documentation-level verification runs the standard checks:

```bash
./test-all.sh --skip-llm      # full pytest suite (lite, provider, installer, updater, maintenance, eval)
bash scripts/checks.sh        # version drift, secrets, exec bits, unified eval gates
pre-commit run --all-files    # ruff check/format, mypy, shellcheck, yamllint
```

State-machine regressions live in `tests/test_lite_state.py`,
`tests/test_access_transaction.py`, `tests/test_restore_live.py`,
`tests/test_lite_mcp.py`, `tests/test_native_provider.py`,
`tests/test_install.py`, `tests/test_update.py` and
`tests/test_maintenance_script.py`. Remaining limits are live Hermes gateway
behaviour, Windows PowerShell execution and concurrent migration/restore
interleavings not covered by those tests. The report does not claim those
unverified paths safe.
