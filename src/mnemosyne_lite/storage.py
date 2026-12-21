"""Python-native memory storage backend for the lite store.

Direct SQLite access (stdlib sqlite3, no external dependencies). This
replaced a Rust CLI subprocess approach. There is no async code: calls block
on SQLite. One connection is cached per thread in `records.ThreadState`;
concurrent access relies on WAL mode and a busy timeout, not on opening a
connection per operation.

Sections, by symbol — load only the section you change:

- Connection/thread state: `_connect`, `_configure`, `_conn`, `_state`, `close`
- Classification adapter: `_classify_schema` (policy in `state.py`),
  `validate_existing_file`
- Schema init/migration: `_init_schema`, `_init_schema_resilient`,
  `_remove_content_lower`
- WAL drain/fold: `_ensure_drain`, `_drain_wal`, `_fold`, `_maybe_checkpoint`
- Access accounting: `_record_access`, `_flush_accesses`, `_pending`
- Recall/search: `recall`, `_recall_fulltext`, `_recall_substring`,
  `list_memories`, `count`, `count_matching`
- Unified memory API: `get_memory`, `update_memory`, `forget_memory`,
  `supersede_memory`, `prefetch_context`
- Writes: `remember`, `find_sync_turn`
- Optional vectors: `store_vector`, `vector_search` (lazy `vectors` import)
- Dedup maintenance: `consolidate`
- Diagnostics data: `describe`
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time

from . import schema as _schema
from .guards import (
    apply_correction_priority,
    extract_correction_group,
    extract_nl_content_terms,
    extract_valid_until,
    matches_all_identifiers,
)
from .plan import count_sql, filters, fold_accesses, plan_consolidation, predicate
from .records import Query, ThreadState
from .redact import redact_capture_secrets, redact_metadata
from .schema import actions_from
from .state import Severity, StoreState, classify_connection
from .state import is_lock_error as _is_lock_error

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

_logger = None


def _log():
    """Lazily import logging: it is ~17 ms of cold-import time and rarely runs."""
    global _logger
    if _logger is None:
        import logging

        _logger = logging.getLogger(__name__)
    return _logger


_UNSET = object()


def _dump_metadata(metadata: object) -> str | None:
    if metadata is None:
        return None
    import json

    return json.dumps(redact_metadata(metadata), sort_keys=True, separators=(",", ":"), default=str)


# A character FTS5's unicode61 tokenizer would keep: a letter or a digit. `_` is
# deliberately excluded because that tokenizer treats it as a separator.
_FTS_TOKEN_CHAR = re.compile(r"[^\W_]")


def _fts_match_expression(query: str) -> str | None:
    """Build an FTS5 MATCH expression from user text, or None to fall back.

    Every whitespace-separated token is emitted as a quoted phrase, so FTS5
    operators in the input (`AND`, `OR`, `NEAR`, `*`, `^`, `:`, `-`) are read as
    text rather than syntax, and a double quote in the input is doubled instead
    of ending the phrase.

    None means the query has no letter or digit at all. FTS5's tokenizer would
    find nothing to match and return an empty result, which is
    indistinguishable from a real miss, so the caller searches it literally.
    """
    if not _FTS_TOKEN_CHAR.search(query):
        return None
    return " ".join('"' + token.replace('"', '""') + '"' for token in query.split())


class StorageError(RuntimeError):
    """Raised when the store cannot be opened at all (locked, unreadable)."""


class StorageSchemaError(StorageError):
    """Raised when a database file is not a Mnemosyne lite store.

    The file is left byte-identical: this is raised by a read-only
    classification that runs before any DDL, DML or persistent pragma.
    """


class PythonMemoryStorage:
    """
    Python-native memory storage using SQLite.

    Drop-in replacement for the Rust CLI backend.
    Provides the same interface as MnemosyneClient but with
    direct database access — no subprocess overhead.

    Thread safety: Each thread gets its own connection, cached thread-locally.
    For concurrent writes, enable WAL mode (default).
    """

    # Schema generation recorded in PRAGMA user_version. A store carrying a
    # HIGHER version was written by a newer release: refuse it rather than
    # downgrade-migrate it.
    #
    # 1 -> 2 added FTS5; 2 -> 3 removes content_lower and its redundant indexes;
    # 3 -> 4 adds unified-memory columns and the covering recall_keys mirror.
    SCHEMA_VERSION = _schema.SCHEMA_VERSION
    # Versions this release opens and migrates forward. 0 is a legacy lite
    # store written before the sentinel existed, or an empty file.
    MIGRATABLE_SCHEMA_VERSIONS = _schema.MIGRATABLE_SCHEMA_VERSIONS

    # The exact column set this store writes to `memories`. Anything else is
    # not ours and is refused untouched.
    #
    # This is an allowlist, not a "required columns" check, on purpose: the
    # mnemosyne-memory engine's own `memories` table has 24 columns *including*
    # namespace, so a namespace check adopts a live engine bank and rewrites
    # every row (measured: 137 engine DBs in ~/.mnemosyne, all silently mutated).
    V3_MEMORY_COLUMNS = _schema.V3_MEMORY_COLUMNS
    MEMORY_COLUMNS = _schema.MEMORY_COLUMNS
    PRE_V3_MEMORY_COLUMNS = _schema.PRE_V3_MEMORY_COLUMNS
    V4_COLUMN_DEFINITIONS = _schema.V4_COLUMN_DEFINITIONS
    MEMORY_KINDS = _schema.MEMORY_KINDS
    MEMORY_SCOPES = _schema.MEMORY_SCOPES

    SCHEMA = _schema.SCHEMA

    # Full-text index over `memories.content`, plus the triggers that keep it in
    # sync. This is an external-content FTS5 table: it stores the index only and
    # reads the text back from `memories`, so the corpus is not duplicated.
    #
    # `AFTER UPDATE OF content` (not plain AFTER UPDATE) matters: the buffered
    # access-count flush UPDATEs access_count/last_accessed on every recall
    # batch, and reindexing the row for that would be pure churn.
    FTS_DDL = _schema.FTS_DDL

    # Rowid-aligned mirror of the BM25 tie-break columns. The recall ranking
    # joins this narrow table (~48 bytes/row) instead of `memories` (whose rows
    # carry the full content text), so the ORDER BY sorter and its rowid probes
    # touch far fewer cache lines than full memory rows. Kept in lockstep with
    # every write via the AFTER triggers below, inside the same transaction;
    # the id/created_at/importance columns are exactly recall's ORDER BY key.
    # `AFTER UPDATE OF importance, created_at, id` (not plain AFTER UPDATE) so
    # the buffered access-count flush UPDATEs access_count/last_accessed
    # without touching the mirror.
    RECALL_KEYS_COLUMNS = _schema.RECALL_KEYS_COLUMNS
    RECALL_KEYS_COLUMN_LIST = _schema.RECALL_KEYS_COLUMN_LIST
    RECALL_KEYS_SCHEMA = _schema.RECALL_KEYS_SCHEMA
    RECALL_KEYS_TRIGGERS = _schema.RECALL_KEYS_TRIGGERS

    # Tuples, not lists: shared class-level constants must not be mutable.
    # idx_memories_namespace(namespace) used to sit here. It is a strict PREFIX
    # of idx_memories_ns_created(namespace, created_at) below, so it stored a
    # second copy of the same key and every remember() dirtied one more b-tree
    # leaf to keep it current -- pure WAL traffic that the checkpoint then
    # copies back. It is plan-neutral: count(namespace=?) and
    # list_memories(namespace, "recent") both reach the same rows through the
    # composite, and list_memories(namespace, "access") already had to add a
    # temp b-tree sort. Retired to DROPPED_INDEXES so a migrated store
    # converges on the same index set a fresh one gets.
    #
    # This matters because a WAL commit bills `pages dirtied x page size`, and
    # wal_checkpoint pays that bill a second time when it copies the frames
    # back into the database: total ingest cost is ~linear in dirty pages per
    # remember(). Measured at 1 KiB pages / 5000 rows: 12.3 KiB and ~12 dirty
    # pages per row with the index, 8.5 KiB and ~8 without.
    #
    # The obvious next step in that direction -- retiring
    # idx_memories_created(created_at) as well, to go to a single secondary
    # b-tree -- was MEASURED in this workspace and REJECTED: it moves the same
    # predicted ~1 of ~8 dirty pages per row (smaller database, 1.13 -> 1.04
    # MiB after 5000 rows) and yet the interleaved A/B of the store's own
    # 5000-row cold write came out slower with the index gone (2427 / 2727 ms)
    # than with it (2279 / 2217 ms), twice in a row. Fewer dirty pages is not
    # the whole cost: an append-ordered created_at index costs one hot tail
    # page, and paying for a b-tree the checkpoint re-copies turns out to
    # buy back more than it bills on this schema. Not shipped.
    INDEXES = _schema.INDEXES

    # Obsolete indexes, dropped by name on open. Indexes whose *columns* change
    # are handled in _init_schema instead (it compares the stored DDL and
    # rebuilds), because IF NOT EXISTS matches on the name only.
    DROPPED_INDEXES = _schema.DROPPED_INDEXES

    def __init__(self, db_path: str, *, migration_backup_base: str | None = None):
        """
        Initialize storage with database path.

        Args:
            db_path: Path to SQLite database file
            migration_backup_base: Permanent path used to name pre-upgrade
                backups when opening a staged restore. Defaults to db_path.

        Raises:
            StorageError: If the database directory cannot be created, or the
                file cannot be opened (locked, unreadable, or not a store).
            StorageSchemaError: If the file exists but is not a lite store; the
                file is left byte-identical in that case.
        """
        if not db_path:
            raise ValueError("db_path is required")
        if db_path == ":memory:":
            raise ValueError(":memory: databases are not supported; use a filesystem path")
        self.db_path = db_path
        self._migration_backup_base = migration_backup_base or db_path
        self._ensure_db_dir()
        self._local = threading.local()
        self._local.state = ThreadState()
        # Background WAL drain (see _drain_wal). Started lazily from the WRITE
        # path, so a read-only store never spawns a thread or a second
        # connection. _fold_now is the writer's side of the handshake: the drain
        # stands down while it is set.
        self._drain_guard = threading.Lock()
        self._drain_thread: threading.Thread | None = None
        self._drain_stop: threading.Event | None = None
        self._write_signal = threading.Event()
        self._fold_now = threading.Event()
        self._committed_writes = 0
        self._init_schema_resilient()

    @classmethod
    def validate_existing_file(cls, db_path: str) -> tuple[StoreState, int]:
        """Classify an existing database without changing its bytes.

        Restore uses this before replacing a destination. Constructing a normal
        storage object here would migrate or initialize the file, which would
        defeat the purpose of a preflight check.
        """
        import pathlib

        candidate = cls.__new__(cls)
        candidate.db_path = db_path
        try:
            uri = pathlib.Path(db_path).resolve().as_uri() + "?mode=ro"
        except (OSError, RuntimeError, ValueError) as exc:
            raise StorageError(f"could not inspect {db_path}: {exc}") from exc
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=cls.CLASSIFY_BUSY_TIMEOUT_MS / 1000)
        except sqlite3.Error as exc:
            raise StorageError(f"could not inspect {db_path}: {exc}") from exc
        try:
            return candidate._classify_schema(conn)
        except StorageError:
            raise
        except sqlite3.Error as exc:
            raise StorageError(f"could not inspect {db_path}: {exc}") from exc
        finally:
            conn.close()

    @property
    def _recall_cache(self):
        """The store's only cache: recall results, per thread.

        key -> (version, rows, ids), validated against `_search_version`, so a
        local write or another connection's commit invalidates it, and
        `_flush_accesses` patches the rows whose access_count it changed.

        Per thread, not shared: the version an entry is validated against is
        built from the calling thread's own connection (`PRAGMA data_version`
        plus that connection's `total_changes`), so an entry is only meaningful
        beside the connection that wrote it. With one shared dict, two
        connections whose version tuples happened to agree read each other's
        rows, and a thread could serve a result from a DB state it had never
        observed while `count()` already saw the write.

        The pre-FTS5 design also cached a full copy of every memory's text per
        thread, so memory grew with the corpus times the thread count. The
        full-text index made that snapshot unnecessary: this memo only holds the
        rows a thread actually asked for.
        """
        state = self._state()
        cache = state.recall_cache
        if cache is None:
            cache = state.recall_cache = {}
        return cache

    def _state(self) -> ThreadState:
        """Return the current thread's explicitly initialized state bundle."""
        state = getattr(self._local, "state", None)
        if state is None:
            state = self._local.state = ThreadState()
        return state

    # Cold start used to die here: 9/16 simultaneous opens crashed on the review
    # host (journal_mode=WAL returns SQLITE_BUSY when another connection holds an
    # incompatible mode, and a long-lived server constructs storage outside its
    # request loop, so the whole process failed at startup). Retry the whole
    # schema/migration step, then fail with a message that names the cause.
    # ponytail: each attempt can wait the 5s busy timeout, so a sustained
    # exclusive lock takes ~15s to fail — fine for a cold start; lower
    # WAL/classification busy timeouts if a server must start faster under
    # contention.
    OPEN_ATTEMPTS = 2
    OPEN_DELAY = 0.1

    def _init_schema_resilient(self):
        """Run _init_schema, retrying while another process holds the file."""
        last: Exception | None = None
        for attempt in range(self.OPEN_ATTEMPTS):
            try:
                self._init_schema()
                return
            except sqlite3.OperationalError as e:
                if not _is_lock_error(e):
                    raise
                last = e
                time.sleep(self.OPEN_DELAY * (attempt + 1))
        raise StorageError(
            f"could not open {self.db_path}: the database stayed locked after "
            f"{self.OPEN_ATTEMPTS} attempts (last error: {last}). Another Mnemosyne "
            "process may be mid-migration; retry, or remove a stale -wal/-shm pair."
        ) from last

    def _ensure_db_dir(self):
        """Ensure the database directory exists.

        A bare OSError here reached the CLI as a traceback, because `main()`
        only catches StorageError/ValueError. Name the directory and the cause
        instead, and keep the refusal style the rest of the store uses.
        """
        db_dir = os.path.dirname(self.db_path)
        if not db_dir:
            return
        try:
            os.makedirs(db_dir, exist_ok=True)
        except OSError as e:
            raise StorageError(
                f"cannot create the database directory {db_dir}: {e}. "
                "Point --db-path at a writable location."
            ) from e

    def _connect(self, busy_timeout_ms: int | None = None) -> sqlite3.Connection:
        """Open a connection WITHOUT changing any persistent database state.

        Only per-connection settings are applied, so this is safe to run
        against a file we may end up refusing (the journal mode is persistent
        and therefore deliberately left untouched here: see _configure).
        """
        try:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
        except sqlite3.Error as e:
            # A lock stays an OperationalError so _init_schema_resilient can
            # retry it; every other open failure (a directory, an unreadable
            # file) becomes the StorageError the CLI reports as one line.
            if _is_lock_error(e):
                raise
            raise StorageError(f"cannot open {self.db_path}: {e}") from e
        # Named access for _row_to_dict; Row still supports row[0] indexing, so
        # the index-based callers keep working.
        conn.row_factory = sqlite3.Row
        # Set the busy timeout before anything that can take a lock. SQLite's
        # connect() timeout covers it, but making it explicit keeps the retry
        # path in _configure honest.
        conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms or self.BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    BUSY_TIMEOUT_MS = 5000
    # Classification is a cheap read that must not stall a cold start, so it
    # waits less than a real query would.
    CLASSIFY_BUSY_TIMEOUT_MS = 1000
    # How long to keep retrying the one-off journal_mode=WAL switch. A
    # concurrent connection holding an incompatible mode makes it return
    # SQLITE_BUSY, and 16 simultaneous cold opens were measured crashing on the
    # review host. The switch is persistent and only needed once, so a bounded
    # retry (then tolerance if the file is already WAL) is enough. Each attempt
    # uses a SHORT busy timeout, or the retry loop would multiply the 5s wait.
    WAL_SWITCH_ATTEMPTS = 10
    WAL_SWITCH_DELAY = 0.05
    WAL_SWITCH_BUSY_TIMEOUT_MS = 500

    def _configure(self, conn: sqlite3.Connection) -> None:
        """Apply the persistent + per-connection settings of a live store."""
        mode = None
        conn.execute(f"PRAGMA busy_timeout={self.WAL_SWITCH_BUSY_TIMEOUT_MS}")
        for attempt in range(self.WAL_SWITCH_ATTEMPTS):
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                break
            except sqlite3.Error:
                if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                    # Another connection already converted the file; nothing to do.
                    mode = "wal"
                    break
                if attempt == self.WAL_SWITCH_ATTEMPTS - 1:
                    raise
                time.sleep(self.WAL_SWITCH_DELAY)
        if mode is not None and mode.lower() != "wal":
            _log().warning("Could not enable WAL on %s (mode=%s)", self.db_path, mode)
        conn.execute(f"PRAGMA busy_timeout={self.BUSY_TIMEOUT_MS}")
        # WAL + NORMAL skips an fsync per commit (only at checkpoint). Still
        # crash-safe for this store, and commits were the bulk of warm recall
        # cost once connection setup was cached.
        # NORMAL: in WAL mode, commits skip fsync (still crash-safe via WAL).
        # FULL was the dominant cost in remember p99 (~1.8ms → target <1ms).
        conn.execute("PRAGMA synchronous=NORMAL")
        # Memory-mapped I/O for faster reads.
        conn.execute("PRAGMA mmap_size=268435456")
        # Auto-checkpoint runs a PASSIVE checkpoint *inside* whichever commit
        # crosses the page threshold -- and recall commits (the access-count
        # bump), so a read could stall for 12-481ms (measured p99 11.3ms, max
        # 481ms over 300 recalls). Checking in on the write path instead keeps
        # the WAL bounded without ever paying that cost on a read.
        conn.execute("PRAGMA wal_autocheckpoint=0")

    def _new_conn(self) -> sqlite3.Connection:
        """Open a fresh connection with WAL mode and safe settings."""
        conn = self._connect()
        self._configure(conn)
        return conn

    def _conn(self) -> sqlite3.Connection:
        """Return this thread's cached connection, opening it on first use.

        Opening a connection costs a WAL pragma round-trip, and the old code
        did it (twice) on every recall -- that dominated warm recall latency.
        SQLite connections are not shareable across threads, so cache one per
        thread. Use close() to release it.
        """
        conn = self._state().conn
        if conn is not None:
            return conn
        conn = self._new_conn()
        self._state().conn = conn
        # A reconnect resets both numbers a version is built from, so an entry
        # left by the previous connection could otherwise match the new one.
        self._state().recall_cache = None
        return conn

    def close(self) -> None:
        """Flush buffered access counts, stop the reaper, close this connection."""
        self._flush_accesses()
        self._stop_drain()
        conn = self._state().conn
        if conn is not None:
            conn.close()
            self._state().conn = None

    # Checkpoint when the WAL outgrows this. Called from the write paths only.
    #
    # Budget the checkpoint against the write path instead of the disk. A
    # checkpoint costs roughly (WAL bytes copied + one fsync), so firing one
    # every 4 MiB charged ~82% of a 5000-row bulk ingest to TRUNCATE: measured
    # ~5500 ms of 6700 ms, against a ~15 ms floor for the inserts themselves.
    # Raising the bound amortises the fixed cost over ~4x more bytes per
    # checkpoint. Measured here at 5000 rows: 6717 ms -> 4297 ms (1.56x) with a
    # 20.3 MiB peak WAL, recall assertions and synchronous=NORMAL unchanged.
    #
    # That is the fold POINT, and with the background drain below it is also
    # the log's footprint ceiling: the drain copies frames while remember()
    # commits, so what a remember() finally pays is the reset, and the file
    # never passes this number by more than the frames written since the last
    # test (100 writes, ~1.1 MiB here) plus one reset's residual.
    WAL_CHECKPOINT_BYTES = 20 * 1024 * 1024
    # Only check WAL size every N writes to avoid expensive stat calls on every remember.
    # Paired with the bound above: at every-10 the WAL never reaches 20 MiB
    # between stat calls, so the check fires but mostly finds nothing to fold.
    # Every-100 is also the right cadence now that the fold BLOCKS until it
    # lands (see _fold): a fold that lost its first attempt is retried in place,
    # so the writer does not need to re-test the size on every single write to
    # come back for it. The worst a missed test can do is overshoot the bound by
    # 100 writes of frames (~1.1 MiB at this schema's ~11.4 frames/row).
    WAL_CHECKPOINT_INTERVAL = 100

    # Page geometry for a database file this store creates.
    #
    # A WAL commit bills `pages dirtied x page size`, and `wal_checkpoint`
    # pays that same bill a second time when it copies every frame back. The
    # dirty set is fixed by the schema (one page in the table, one per index
    # leaf, one per FTS posting list the row's terms land in), so the only
    # multiplier left is the page size -- and SQLite's 4096 default is sized
    # for blobs, not for the sentence-or-paragraph rows this store holds. A
    # row that fits in a quarter of a page still costs a whole 4 KiB frame,
    # written once and copied once.
    #
    # 1024, not 512: below it the byte saving stops converting into time --
    # each structure grows another b-tree level, so frames per commit rise
    # faster than frames get cheaper, and scans walk more pages for the same
    # rows.
    #
    # Only applied while the file still has no pages (`page_count == 0`),
    # because that is the only moment SQLite honours it. An existing store
    # keeps whatever geometry it was created with: silently rewriting a
    # user's whole database on open would be a far worse surprise than a
    # slower ingest. No VACUUM is issued to force it.
    PAGE_SIZE_BYTES = 1024

    def _apply_page_size(self, conn: sqlite3.Connection) -> None:
        """Choose the page geometry of a still-empty file. No-op once it has pages.

        Must run BEFORE `journal_mode=WAL`: the switch creates the first page
        of the file, after which `PRAGMA page_size` is silently ignored.
        """
        try:
            if conn.execute("PRAGMA page_count").fetchone()[0]:
                return
            conn.execute(f"PRAGMA page_size={self.PAGE_SIZE_BYTES}")
        except sqlite3.Error:
            # Geometry is an optimisation, never a correctness requirement: a
            # store that cannot take it still opens and still writes.
            _log().debug("page size not applied", exc_info=True)

    # ---- background WAL drain + writer-side reset --------------------------
    #
    # A checkpoint has two halves. The COPY puts frames back into the database
    # file; the RESET makes the log reusable. Measured on this store's own
    # 5000-row ingest, the whole `wal_checkpoint(TRUNCATE)` is ~82% of the
    # write phase, and a bulk ingest is charged the entire bill in one lump to
    # whichever remember() happens to cross the bound.
    #
    # The two halves are not equally movable, and this file splits them:
    #
    #   * The COPY is any connection's job and needs no lock a writer wants.
    #     It runs on a daemon thread (`_drain_wal`) from a short-lived
    #     connection while `remember()` keeps committing; the sqlite3 call
    #     releases the GIL, so the copy overlaps the insert loop instead of
    #     delaying it.
    #   * The RESET is the writing connection's: it needs the log's exclusive
    #     checkpoint lock, and a live writer holds it almost continuously.
    #     Measured on this host: a background thread attempting FULL/RESTART
    #     came back SQLITE_BUSY in 85 of 103 attempts and the log only grew
    #     (to 45 MiB). So the reset stays here -- but it is all that is left
    #     of the checkpoint by the time it runs, which is the whole point.
    #
    # What is new relative to "drain in the background and hope the writer's
    # single TRUNCATE wins the lock": the fold is now a *negotiated* operation.
    # (1) The writer sets a flag the drain checks before every pass, so the
    # copy thread stands down instead of racing the reset -- but the writer
    # never WAITS on it; an in-flight pass simply finishes. (2) The writer
    # drains the residual itself (PASSIVE, on its own connection, so the
    # blocking step below has nothing left to copy), then (3) issues TRUNCATE
    # and re-issues it while SQLite reports busy, up to a bounded deadline.
    # A single best-effort TRUNCATE under a live drain is a coin flip against
    # a 2 ms poll and a copy that runs for tens of milliseconds -- measured in
    # 1441 of 1443 attempts it came back busy, copied nothing, resized
    # nothing, and the log kept growing. Re-issuing is what makes the bound
    # bind instead of being hoped for.
    #
    # Bounded by construction: WAL_CHECKPOINT_BYTES is the same hard ceiling
    # the seed used, the drain stands down *at* it (a copy that keeps running
    # past the writer's bound holds the log for a whole pass and starves the
    # reset -- measured as a 16 MiB bound overshooting to 29 MiB), and if the
    # drain thread never starts (fork without exec, a host that forbids it) or
    # never wins, `_maybe_checkpoint` still folds inline exactly as the seed
    # does. Worst case is the old code, not an unbounded log.

    # Drain cadence, in WRITES rather than bytes: between two resets the log
    # never shrinks, so size alone cannot tell "the log is filling again" from
    # "the drain already copied everything and the log is idle until the next
    # reset". A write counter says what is actually true -- "there is new work
    # to copy" -- and doubles as the anti-spin backoff after a busy pass.
    WAL_DRAIN_WRITES = 16
    # ...but only once there is at least this much log on disk, or the drain
    # would churn the database file for a handful of frames.
    WAL_DRAIN_BYTES = 4 * 1024 * 1024
    # Idle poll. Reached only when nothing has been written, or when the drain
    # is standing down for the writer's reset. A write wakes the drain through
    # `_write_signal` instead, because a fixed short poll is not free: a store
    # that was written to once keeps its drain thread alive, and a 2ms poll was
    # measured burning 27-31ms of CPU per idle second (about 3% of a core,
    # forever, per open store -- an embedded store must cost nothing between
    # turns). This long timeout only exists so the drain still re-checks a log
    # another process may have written to.
    WAL_DRAIN_POLL = 1.0
    # How often the writer wakes the drain. Coarser than the drain's own gate on
    # purpose: every wakeup hands the GIL back and forth, and a wakeup the gate
    # then turns away is pure loss -- one per WAL_DRAIN_WRITES writes was
    # measured costing 5% of a 5000-row ingest. Batching the wakeup only delays
    # a copy by a few writes, and the writer's own fold is the hard bound.
    WAL_DRAIN_SIGNAL_WRITES = 64
    # The writer's fold blocks until the reset lands or this long has passed.
    # Generous, because the alternative is a log that is not bounded by
    # anything but luck; it is bounded because a `remember()` must never hang.
    WAL_FOLD_DEADLINE = 10.0
    # Pause between TRUNCATE re-issues. Each attempt is a real attempt, so this
    # is only there to keep a losing fold from spinning a core.
    WAL_FOLD_RETRY_SLEEP = 0.0005
    # close() waits this long for the drain, so the last pass lands before the
    # caller walks away from the store.
    WAL_DRAIN_JOIN_TIMEOUT = 30.0

    def _ensure_drain(self) -> None:
        """Start the drain on the first write. Idempotent, thread-safe."""
        if self._drain_thread is not None:
            return
        with self._drain_guard:
            if self._drain_thread is None:
                stop = self._drain_stop = threading.Event()
                thread = self._drain_thread = threading.Thread(
                    target=self._drain_wal,
                    args=(stop,),
                    name="mnemosyne-wal-drain",
                    daemon=True,
                )
                thread.start()

    def _stop_drain(self) -> None:
        """Stop the drain thread and wait for its last pass."""
        thread, stop = self._drain_thread, self._drain_stop
        self._drain_thread = self._drain_stop = None
        if thread is None or stop is None:
            return
        stop.set()
        # The drain waits on the write signal, not on `stop`, so close() must
        # wake it for the join below to be prompt.
        self._write_signal.set()
        # Daemon thread: a store that is never closed cannot wedge the process.
        # A join that runs out of patience only means the copy outlived its
        # grace period -- SQLite still checkpoints when the last connection to
        # the file closes.
        thread.join(self.WAL_DRAIN_JOIN_TIMEOUT)

    def _note_write(self) -> None:
        """Count one committed write. The drain's trigger, nothing else.

        Deliberately three cheap operations and no lock: a lost increment under
        a race only delays a copy by one slice, and WAL_CHECKPOINT_BYTES
        remains the guarantee that bounds the log.
        """
        self._committed_writes += 1
        self._ensure_drain()
        # Wake the drain once per WAL_DRAIN_WRITES writes, which is exactly the
        # cadence it acts on. Signalling every write instead cost 23% of the
        # 5000-row ingest: each wakeup takes the GIL away from the writer for
        # nothing, because the drain's own gate would turn the pass away. The
        # drain clears the signal before it reads the counter, so a write can
        # never be slept through.
        if self._committed_writes % self.WAL_DRAIN_SIGNAL_WRITES == 0:
            self._write_signal.set()

    def _drain_wal(self, stop: threading.Event) -> None:
        """Copy the log back into the database, off the write path.

        PASSIVE only, and never a reset: PASSIVE takes no lock a writer or a
        reader needs, so this can run for the whole ingest while `remember()`
        keeps committing.

        The connection is opened and closed per pass. A checkpointer that stays
        connected keeps a read mark on the log, and while any reader holds one
        the writer's TRUNCATE returns busy -- which would turn the writer's
        reset into the coin flip this mechanism exists to remove.

        busy_timeout is 0, so a pass can never wait on -- or hold up -- a real
        writer or reader. Losing that race costs one poll, not correctness.
        """
        wal = self.db_path + "-wal"
        copied_at = 0
        ceiling = self.WAL_CHECKPOINT_BYTES
        poll = self.WAL_DRAIN_POLL
        try:
            while not stop.is_set():
                # Clear before reading the counter, so a write that lands while
                # this pass runs leaves the signal set and the next wait returns
                # at once. Clearing after the wait would drop that write.
                self._write_signal.clear()
                try:
                    committed = self._committed_writes
                    # Two ways to stand down: the writer has signalled that it
                    # is folding (do not compete for the checkpoint lock), or
                    # not enough new writes have landed since the last pass.
                    if (
                        not self._fold_now.is_set()
                        and committed - copied_at >= self.WAL_DRAIN_WRITES
                    ):
                        try:
                            size = os.path.getsize(wal)
                        except OSError:
                            size = 0
                        # Inside the band BELOW the writer's own fold point, and
                        # stand down at it: see the header note on why.
                        if self.WAL_DRAIN_BYTES <= size < ceiling:
                            conn = self._connect(busy_timeout_ms=0)
                            try:
                                row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                            finally:
                                conn.close()
                            # A busy pass copied nothing. Back off by a further
                            # slice rather than re-issuing on the next poll:
                            # the file size does not shrink between resets, so a
                            # size-gated drain re-enters this branch forever.
                            copied_at = (
                                committed - self.WAL_DRAIN_WRITES if row and row[0] else committed
                            )
                except (OSError, sqlite3.Error):
                    # A locked, closing or unreadable file is not fatal: the next
                    # pass reopens. The writer's own bound is the backstop.
                    pass
                # Sleep until a write lands (or the idle safety poll expires).
                # `stop` is a second Event, so it only wakes this loop indirectly
                # -- _stop_drain sets this signal as well.
                self._write_signal.wait(poll)
        except Exception:  # pragma: no cover - a drain must never escape
            _log().debug("WAL drain stopped", exc_info=True)

    def _fold(self) -> None:
        """Reset the log: the one half of a checkpoint the writer must pay.

        Three steps, in this order, on the writing connection:

        1. tell the drain to stand down, so nothing new competes for the log;
        2. drain the residual ourselves, so the blocking call below has almost
           nothing left to copy -- the drain thread may simply be behind;
        3. TRUNCATE, re-issued while SQLite reports busy, until it lands or
           WAL_FOLD_DEADLINE expires.

        Step 3 is the difference between a bound and a hope. TRUNCATE needs the
        log's exclusive checkpoint lock; with a copy thread running, a single
        attempt was measured busy in 1441 of 1443 tries. Re-issuing costs a
        pragma while it loses and nothing when it wins, and a reset that does
        not land leaves the log exactly where it was.

        Bounded, not open-ended: on giving up the flag is cleared, the next
        write re-tests the size, and the log is still under
        WAL_CHECKPOINT_BYTES + the frames written since.
        """
        conn = self._conn()
        self._fold_now.set()
        try:
            # Best effort: the TRUNCATE below copies whatever is left.
            try:  # noqa: SIM105 - avoid importing contextlib on cold startup
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            except sqlite3.Error:
                pass
            deadline = time.monotonic() + self.WAL_FOLD_DEADLINE
            while True:
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                # (busy, frames-in-log, frames-backfilled): busy == 0 means the
                # reset landed and the file is back to zero bytes.
                if not row or not row[0]:
                    return
                if time.monotonic() >= deadline:
                    _log().debug("WAL fold gave up: log still busy")
                    return
                time.sleep(self.WAL_FOLD_RETRY_SLEEP)
        finally:
            self._fold_now.clear()

    def _maybe_checkpoint(self) -> None:
        """Fold a large WAL back into the database once it outgrows a bound.

        With wal_autocheckpoint off, nothing would checkpoint until close(),
        and an ingest of a few thousand memories was measured leaving a 71MB
        WAL next to a 700KB database. Checkpointing is called from the write
        paths and from a flush, never from the read work itself, so a recall
        only ever pays it once per several thousand calls.
        """
        try:
            # The counter lives on the thread-local (one per connection), NOT on
            # self: reading `self._checkpoint_counter` cross-thread never matched
            # the value just written, so with wal_autocheckpoint=0 nothing was
            # ever checkpointed until close() and the WAL grew unbounded
            # (281MB WAL next to a 36KB database, measured).
            state = self._state()
            counter = state.checkpoint_counter + 1
            state.checkpoint_counter = counter
            if counter % self.WAL_CHECKPOINT_INTERVAL != 0:
                return
            wal = self.db_path + "-wal"
            if os.path.exists(wal) and os.path.getsize(wal) >= self.WAL_CHECKPOINT_BYTES:
                # The drain has already copied the frames; what is left is the
                # reset. See _fold and the header note on why the reset is the
                # writer's job and the copy is not.
                self._fold()
        except (OSError, sqlite3.Error):
            _log().warning("WAL checkpoint skipped", exc_info=True)

    # FTS5 writes one b-tree ("segment") per committed transaction, and every
    # query must open, scan and merge each of them before it can rank a row
    # (sqlite.org/fts5.html section 6.1). A store written one memory at a time
    # therefore holds as many segments as its automerge ratio allows -- 19
    # after 3000 single-row commits, measured -- and query cost grows with that
    # count: the fixed per-segment term-index probes dominate a *selective*
    # query. Measured on the benchmark corpus, one phrase matching 7 rows:
    # 147us at 19 segments, 54us at 1; a 3-phrase query: 307us -> 54us.
    #
    # 'optimize' collapses the index to one b-tree, but it rewrites the whole
    # index in one transaction (7ms on 3000 rows, seconds on a large store),
    # which a remember() must not pay. Its documented incremental form is a
    # bounded number of pages per call ('merge', -N; sections 6.8/6.9), so this
    # bounds the segment count the way the constants below bound the log: a
    # small, frequent, amortised pass on the write path, never on a read.
    #
    # Measured at 64 pages every 250 writes over a 3000-row ingest: 1 segment,
    # ingest 450 -> 432ms (fewer segments also makes each INSERT cheaper),
    # selective recall 73 -> 19us, index 74 -> 58 pages of 1KiB. A 256-page
    # budget every 1000 writes also ends at one segment but cost 14% more
    # ingest, and the default 4-automerge/16-crisismerge left 18-19 segments.
    FTS_MERGE_PAGES = 64
    FTS_MERGE_INTERVAL = 250

    def _maybe_merge_fts(self) -> None:
        """Merge FTS segments incrementally: remember() and consolidate() only.

        Deliberately not called from _flush_accesses: that runs from recall()
        when the access buffer fills, and a merge there would put a bounded but
        real write (tens of milliseconds) on a read's p99. Access-count updates
        do not add segments anyway -- they touch no indexed column.

        Bounded by construction: FTS_MERGE_PAGES caps the pages one pass may
        write, and a pass runs once every FTS_MERGE_INTERVAL calls, so the merge
        work stays proportional to the rows being written. A pass that finds
        nothing to merge is a no-op; the index is still correct when it never
        runs, only slower to query.
        """
        try:
            counter = self._state().merge_counter + 1
            self._state().merge_counter = counter
            if counter % self.FTS_MERGE_INTERVAL != 0:
                return
            conn = self._conn()
            before = conn.total_changes
            # Negative: assign every b-tree to one level first and ignore
            # usermerge, so as few as two merge and the budget is spent on the
            # oldest/smallest structures. total_changes then reports whether
            # any work was done (>=2) or the pass was a no-op (<2).
            conn.execute(
                "INSERT INTO memories_fts(memories_fts, rank) VALUES('merge', ?)",
                (-self.FTS_MERGE_PAGES,),
            )
            conn.commit()
            # A merge rewrites the index, never a row: which memories match and
            # in what order is unchanged, so the memo entries stay exactly
            # right and must not be invalidated by it.
            self._state().ignored_changes += conn.total_changes - before
            # Committed frames count towards the drain's fold cadence like any
            # other write.
            self._note_write()
        except (OSError, sqlite3.Error):
            _log().warning("FTS index merge skipped", exc_info=True)

    # Apply buffered access counts once this many id-tuple batches are
    # pending, or once this many hits are pending (a workload that recalls
    # the same few memories forever would never reach the batch cap — the
    # hits cap catches it). Batches, not distinct ids: per-id bookkeeping
    # was removed from the recall hot path and is expanded only at flush.
    # Single-id recalls give identical cadence to the old distinct-id cap;
    # multi-id recalls bound earlier via ACCESS_FLUSH_HITS.
    ACCESS_FLUSH_DISTINCT = 256
    ACCESS_FLUSH_HITS = 1024

    # Bound on the recall result memo (entries, not bytes).
    RECALL_CACHE_MAX = 256

    def _pending(self) -> list[tuple[str, ...]]:
        """This thread's not-yet-written access counts, as a list of id tuples.

        Each recall appends its result-id tuple (increment of +1 per id);
        per-id totals are expanded only when a flush runs. Appending a tuple
        is ~0.1us on the memo-hit path where a per-id Counter.update cost
        ~0.9us — and warm recall p50 lives entirely on that path.
        """
        # ThreadState.pending starts as None; a flush swaps in a fresh list,
        # so the None check is the only miss case.
        state = self._state()
        if state.pending is None:
            state.pending = []
        return state.pending

    def _record_access(self, ids: tuple[str, ...]) -> None:
        """Buffer one recall's ids in memory — never writes to SQLite on reads.

        When the raw batch list hits the memory bound, fold batches in-memory
        into `state.folded_accesses` (bounded by distinct memory ids) so reads
        remain strictly zero-write while memory stays O(distinct ids). Actual
        SQLite persistence happens on write paths, `list_memories()`, and
        `close()`.
        """
        state = self._state()
        pending = self._pending()
        pending.append(ids)
        hits = state.pending_hits + len(ids)
        state.pending_hits = hits
        if len(pending) >= self.ACCESS_FLUSH_DISTINCT or hits >= self.ACCESS_FLUSH_HITS:
            folded = state.folded_accesses
            if folded is None:
                folded = {}
                state.folded_accesses = folded
            for batch in pending:
                for mem_id in batch:
                    folded[mem_id] = folded.get(mem_id, 0) + 1
            state.pending = []
            state.pending_hits = 0

    def _flush_accesses(self) -> None:
        """Write out buffered recall access counts. Best effort by design.

        Called from the write paths, from readers of access_count, and from
        close(). On error the batch is dropped: a stale popularity count is
        not worth retrying, and retrying would let the buffer grow unbounded.
        """
        state = self._state()
        pending = self._pending()
        folded = state.folded_accesses
        if not pending and not folded:
            return
        batch, state.pending = pending, []
        state.pending_hits = 0
        state.folded_accesses = None
        counts = fold_accesses(batch)
        if folded:
            for mem_id, hits in folded.items():
                counts[mem_id] = counts.get(mem_id, 0) + hits
        now = time.time()
        try:
            conn = self._conn()
            before = conn.total_changes
            conn.execute("SAVEPOINT access_batch")
            conn.executemany(
                "UPDATE memories SET access_count = access_count + ?, last_accessed = ? WHERE id = ?",
                [(hits, now, mem_id) for mem_id, hits in counts.items()],
            )
            conn.execute("RELEASE SAVEPOINT access_batch")
            conn.commit()
            # Record how many rows this flush touched so _search_version can
            # ignore them: access-count writes do not change searchable content.
            # _conn() ran above on this thread, so ignored_changes exists.
            self._state().ignored_changes += conn.total_changes - before
            committed = True
        except sqlite3.Error:
            if "conn" in locals() and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT access_batch")
                    conn.execute("RELEASE SAVEPOINT access_batch")
                except sqlite3.Error:
                    conn.rollback()
            _log().warning("Failed to apply buffered access counts", exc_info=True)
            committed = False
        if committed:
            # An access-count flush is a real write to the log, so it counts
            # towards the reaper's fold cadence like any other commit.
            self._note_write()
            # Patch memoized rows in place instead of clearing the memo.
            # The flush knows exactly which ids changed and by how much, and
            # a version-valid row was read from this same DB state: a local
            # flush does not bump _search_version (ignored_changes cancels
            # total_changes, and PRAGMA data_version only moves on OTHER
            # connections' commits). Clearing forced a full re-query on the
            # next recall per shape — those post-flush misses are what kept
            # the flush-heavy shapes' p50 1.5-2x above the pure-memo shapes.
            # Entries already stale for other reasons stay stale (their
            # entry[0] no longer matches) and are discarded on next read.
            # Only this thread's memo is patched (it is per-thread); other
            # threads' entries are discarded on their next read because this
            # commit moves their PRAGMA data_version.
            try:
                for entry in self._recall_cache.values():
                    for r in entry[1]:
                        inc = counts.get(r["id"])
                        if inc is not None:
                            r["access_count"] = r["access_count"] + inc
                            r["last_accessed"] = now
            except Exception:
                # Best effort: never risk serving stale rows if patching
                # fails — fall back to the old invalidation.
                self._recall_cache.clear()
        else:
            # Failed UPDATE: the DB may hold partial work — old conservative
            # invalidation applies.
            self._recall_cache.clear()
        self._maybe_checkpoint()

    def _classify_schema(self, conn: sqlite3.Connection) -> tuple[StoreState, int]:
        """Return (state, user_version) for this file, or raise.

        All policy lives in `state.classify_connection`; this method only turns
        a blocked report into the exception the caller expects, so the open path
        and `mnemosyne-lite doctor` can never disagree about what a file is.

        Reads only — no DDL, no DML, no persistent pragma — so a refusal leaves
        the file byte-identical. Runs BEFORE the WAL switch in _init_schema,
        because changing the journal mode is itself a write.

        The version is returned because the migration needs it: a store from
        before the full-text index must rebuild it once, while a current one
        must not.
        """
        report = classify_connection(conn, self.db_path)
        if report.state is StoreState.LOCKED:
            # A lock is transient, not a schema verdict: re-raise it as
            # OperationalError so _init_schema_resilient retries instead of
            # telling the user their file is not SQLite. The sqlite text is kept
            # verbatim because `is_lock_error` recognises it by that text.
            raise sqlite3.OperationalError(report.sqlite_error or report.detail)
        if report.severity is Severity.BLOCKED:
            raise StorageSchemaError(report.detail)
        return report.state, int(report.schema_version or 0)

    def _remove_content_lower(self, conn: sqlite3.Connection) -> None:
        """Rebuild the table without relying on SQLite's DROP COLUMN parser.

        The v2 CREATE TABLE contains comments before its final column, which
        older SQLite versions rewrite into invalid SQL when dropping it.
        Preserve rowids and associated objects while swapping in the v3 table;
        the caller's transaction makes the swap atomic.
        """
        objects = [
            row[0]
            for row in conn.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name = 'memories' "
                "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
            )
        ]
        conn.execute(self.SCHEMA.replace("IF NOT EXISTS memories", "memories_v3", 1))
        columns = ", ".join(("rowid", *self.V3_MEMORY_COLUMNS))
        conn.execute(f"INSERT INTO memories_v3 ({columns}) SELECT {columns} FROM memories")
        conn.execute("DROP TABLE memories")
        conn.execute("ALTER TABLE memories_v3 RENAME TO memories")
        for ddl in objects:
            conn.execute(ddl)

    def _init_schema(self):
        """Create or migrate the store in ONE transaction, or change nothing.

        Ordering matters. The classification reads first (so a foreign file is
        refused before the persistent WAL switch). Older lite stores receive an
        automatic backup before any write; schema DDL and the version bump then
        commit together.
        """
        init_conn = self._connect(self.CLASSIFY_BUSY_TIMEOUT_MS)
        try:
            state, classified_version = self._classify_schema(init_conn)
            migration_actions = actions_from(classified_version)
            if state is StoreState.LEGACY:
                backup_path = f"{self._migration_backup_base}.pre-v4.{time.time_ns()}.bak"
                backup_conn = sqlite3.connect(backup_path)
                try:
                    init_conn.backup(backup_conn)
                finally:
                    backup_conn.close()
            self._apply_page_size(init_conn)
            self._configure(init_conn)
            if classified_version < self.SCHEMA_VERSION:
                # Table replacement must not cascade into referencing tables.
                # This connection closes after migration; live connections
                # enable foreign keys in _connect. Check them before commit.
                init_conn.execute("PRAGMA foreign_keys=OFF")
            init_conn.execute("BEGIN IMMEDIATE")
            compact_after_migration = False
            rebuild_after_recovery = False
            try:
                init_conn.execute(self.SCHEMA)
                for ddl in self.FTS_DDL:
                    init_conn.execute(ddl)
                if "rebuild_fts" in migration_actions:
                    # A store from before the index (or a legacy one from before
                    # the sentinel) has no indexed rows: build it now, inside
                    # the same transaction, so the corpus is never searchable
                    # through a half-built index.
                    init_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                for drop_sql in self.DROPPED_INDEXES:
                    init_conn.execute(drop_sql)
                columns = {row[1] for row in init_conn.execute("PRAGMA table_info(memories)")}
                if "remove_content_lower" in migration_actions:
                    if "content_lower" in columns:
                        compact_after_migration = True
                        self._remove_content_lower(init_conn)
                        columns = {
                            row[1] for row in init_conn.execute("PRAGMA table_info(memories)")
                        }
                    elif classified_version == 2:
                        # An earlier v2->v3 open swapped the table but stopped
                        # before finishing (crash between the two commits below).
                        # Its FTS rowids may be stale: rebuild before declaring
                        # the new version. v0/v1 stores never had content_lower
                        # to remove.
                        rebuild_after_recovery = True
                # v3 -> v4: append the unified-memory columns in place. ALTER
                # TABLE ADD COLUMN preserves rowids, FTS rowids, indexes and
                # foreign-key references; a pre-v3 table already got them from
                # the v4 SCHEMA in _remove_content_lower above.
                for name, definition in self.V4_COLUMN_DEFINITIONS:
                    if name not in columns:
                        init_conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {definition}")
                for ddl in self.INDEXES:
                    name = ddl.split("IF NOT EXISTS", 1)[1].split()[0]
                    row = init_conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
                    ).fetchone()
                    # IF NOT EXISTS matches on the name only, so an index created
                    # by an older version keeps its old column list. Compare the
                    # stored DDL (SQLite drops the IF NOT EXISTS phrase) and
                    # rebuild when the columns changed.
                    desired = " ".join(ddl.replace("IF NOT EXISTS ", "").split())
                    if row and " ".join((row[0] or "").split()) != desired:
                        init_conn.execute(f"DROP INDEX {name}")
                    init_conn.execute(ddl)
                if (
                    compact_after_migration
                    and init_conn.execute("PRAGMA foreign_key_check").fetchone()
                ):
                    raise sqlite3.IntegrityError("schema migration would violate a foreign key")
                if rebuild_after_recovery:
                    init_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                if not compact_after_migration:
                    init_conn.execute(f"PRAGMA user_version = {self.SCHEMA_VERSION}")
                init_conn.commit()
                if compact_after_migration:
                    # Table replacement releases old pages to SQLite's freelist.
                    # VACUUM returns them to the filesystem, but it can renumber
                    # hidden rowids and cannot run inside a transaction, so the
                    # version stays at the old value until the rebuild commits: a
                    # crash in this window is recovered by the next open, which
                    # sees the swapped table and rebuilds the index.
                    try:
                        init_conn.execute("VACUUM")
                    except sqlite3.Error:
                        _log().warning(
                            "VACUUM after migration failed; the free pages stay for reuse",
                            exc_info=True,
                        )
                    init_conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                    init_conn.execute(f"PRAGMA user_version = {self.SCHEMA_VERSION}")
                    init_conn.commit()
            except Exception:
                init_conn.rollback()
                raise
            # recall_keys covering mirror. Created/refreshed after the
            # (possibly compacting) migration so its rowids are final — VACUUM
            # may renumber hidden rowids. Rebuilt whenever the table shape
            # changed or the store was upgraded, then backfilled from memories.
            # INSERT OR IGNORE lets concurrent cold opens converge.
            init_conn.execute("BEGIN IMMEDIATE")
            try:
                existing = tuple(
                    row[1] for row in init_conn.execute("PRAGMA table_info(recall_keys)")
                )
                if existing and (
                    existing != self.RECALL_KEYS_COLUMNS or classified_version < self.SCHEMA_VERSION
                ):
                    for name in ("recall_keys_ai", "recall_keys_ad", "recall_keys_au"):
                        init_conn.execute(f"DROP TRIGGER IF EXISTS {name}")
                    init_conn.execute("DROP TABLE recall_keys")
                    existing = ()
                init_conn.execute(self.RECALL_KEYS_SCHEMA)
                for ddl in self.RECALL_KEYS_TRIGGERS:
                    init_conn.execute(ddl)
                if (
                    not existing
                    or init_conn.execute("SELECT COUNT(*) FROM recall_keys").fetchone()[0] == 0
                ):
                    init_conn.execute(
                        f"INSERT OR IGNORE INTO recall_keys ({self.RECALL_KEYS_COLUMN_LIST}) "
                        f"SELECT {self.RECALL_KEYS_COLUMN_LIST} FROM memories"
                    )
                init_conn.commit()
            except Exception:
                init_conn.rollback()
                raise
        finally:
            init_conn.close()

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        """Convert a database row to a memory dict, by column NAME.

        This used to map row[0]..row[9] positionally, so any migration that
        reordered or inserted a column would silently shift every field into
        the wrong key. sqlite3.Row addresses columns by name; the classification
        in _classify_schema guarantees these columns are present.
        """
        return {key: row[key] for key in self.MEMORY_COLUMNS}

    def _validate_kind_scope(self, kind: str, scope: str) -> tuple[str, str]:
        kind_value = kind.lower() if isinstance(kind, str) else kind
        if kind_value not in self.MEMORY_KINDS:
            raise ValueError(f"unknown kind {kind!r}; choose one of {', '.join(self.MEMORY_KINDS)}")
        scope_value = scope.lower() if isinstance(scope, str) else scope
        if scope_value not in self.MEMORY_SCOPES:
            raise ValueError(
                f"unknown scope {scope!r}; choose one of {', '.join(self.MEMORY_SCOPES)}"
            )
        return str(kind_value), str(scope_value)

    def _normalize_kinds(self, kinds) -> tuple[str, ...] | None:
        if kinds is None:
            return None
        items = (kinds,) if isinstance(kinds, str) else tuple(kinds)
        normalized: list[str] = []
        for item in items:
            value = item.lower() if isinstance(item, str) else item
            if value not in self.MEMORY_KINDS:
                raise ValueError(
                    f"unknown kind {item!r}; choose one of {', '.join(self.MEMORY_KINDS)}"
                )
            if value not in normalized:
                normalized.append(str(value))
        return tuple(normalized)

    def remember(
        self,
        content: str,
        namespace: str,
        importance: int,
        context: str | None = None,
        *,
        kind: str = "fact",
        scope: str = "session",
        session_id: str = "",
        valid_until: float | None = None,
        source: str = "",
        metadata=None,
        supersedes: str | None = None,
        superseded_by: str | None = None,
        created_at: float | None = None,
        access_count: int | None = None,
        last_accessed: float | None = None,
    ) -> dict[str, Any]:
        """
        Store a memory.

        Args:
            content: Memory content (required, max 100K chars)
            namespace: Namespace (required)
            importance: Importance score 0-10
            context: Optional context information
            kind: fact, identity, turn, open_loop or summary
            scope: session or global
            session_id: Session that owns a session-scoped row
            valid_until: Epoch seconds; None extracts an explicit end date
                from the content when one is written
            source: Provenance label
            metadata: JSON-serializable metadata (redacted before storage)
            supersedes: Id of the row this one replaces; marked in the same
                transaction

        Returns:
            dict: Memory metadata (id, success, and the v4 fields)

        Raises:
            ValueError: If content or namespace is empty, a value is invalid,
                or `supersedes` names no stored row
            sqlite3.Error: If database write fails
        """
        if not content or not content.strip():
            raise ValueError("content cannot be empty")
        if not namespace or not namespace.strip():
            raise ValueError("namespace cannot be empty")
        if len(content) > 100_000:
            raise ValueError("content cannot exceed 100000 characters")
        if not (0 <= importance <= 10):
            raise ValueError(f"importance must be 0-10, got {importance}")
        kind_value, scope_value = self._validate_kind_scope(kind, scope)
        session_value = "" if session_id is None else str(session_id)
        source_value = str(redact_metadata(str(source))) if source else ""
        if supersedes is not None and (not isinstance(supersedes, str) or not supersedes):
            raise ValueError("supersedes must be a memory id")

        if valid_until is None:
            valid_until_value = extract_valid_until(content)
        else:
            try:
                valid_until_value = float(valid_until)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"valid_until must be epoch seconds, got {valid_until!r}") from exc

        # Credentials must never enter persistent memory. This runs after the
        # caller's input is validated (each replacement is shorter than the span
        # it replaces, so the length limit still measures the caller's own text)
        # and before the INSERT, so neither the row, the full-text index, nor the
        # returned preview below can carry the secret.
        content = redact_capture_secrets(content)
        if context is not None:
            context = redact_capture_secrets(str(context))
        metadata_json = _dump_metadata(metadata)
        correction_group = extract_correction_group(content)
        mem_id = os.urandom(8).hex()
        now = time.time()
        created_at_value = now if created_at is None else float(created_at)
        access_count_value = 0 if access_count is None else max(0, int(access_count))
        last_accessed_value = None if last_accessed is None else float(last_accessed)
        superseded_by_value = str(superseded_by) if superseded_by else None

        conn = self._conn()
        try:
            conn.execute(
                """INSERT INTO memories
                   (id, content, namespace, importance, context, created_at,
                    access_count, last_accessed, kind, scope, session_id,
                    valid_until, superseded_by, correction_group,
                    source, metadata_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    mem_id,
                    content,
                    namespace,
                    importance,
                    context,
                    created_at_value,
                    access_count_value,
                    last_accessed_value,
                    kind_value,
                    scope_value,
                    session_value,
                    valid_until_value,
                    superseded_by_value,
                    correction_group,
                    source_value,
                    metadata_json,
                    now,
                ),
            )
            if supersedes is not None:
                cursor = conn.execute(
                    "UPDATE memories SET superseded_by = ?, updated_at = ? WHERE id = ?",
                    (mem_id, now, supersedes),
                )
                if cursor.rowcount == 0:
                    raise ValueError(f"supersedes target not found: {supersedes}")
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            _log().exception("Failed to store memory")
            raise
        except Exception:
            conn.rollback()
            raise

        self._note_write()
        self._flush_accesses()
        self._maybe_checkpoint()
        self._maybe_merge_fts()

        return {
            "id": mem_id,
            "content": content[:200],  # Truncate in response
            "namespace": namespace,
            "importance": importance,
            "kind": kind_value,
            "scope": scope_value,
            "session_id": session_value,
            "valid_until": valid_until_value,
            "correction_group": correction_group,
            "source": source_value,
            "metadata_json": metadata_json,
            "superseded_by": superseded_by_value,
            "success": True,
        }

    def find_sync_turn(self, content: str, namespace: str) -> str | None:
        """Return the id of an identical already-captured turn, or None.

        Clients retry `sync_turn` after a transport hiccup, so it asks this
        before writing: one row per distinct turn. The comparison is against the
        stored form, which is the redacted one, so `content` must already have
        been through `redact_capture_secrets`.
        """
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT id FROM memories "
                "WHERE namespace = ? AND context = 'sync_turn' AND content = ? "
                "ORDER BY created_at, id LIMIT 1",
                (namespace, content),
            ).fetchone()
            return row[0] if row else None
        except sqlite3.Error as e:
            _log().exception("sync_turn lookup failed")
            raise StorageError(f"sync_turn lookup failed on {self.db_path}: {e}") from e

    def _search_version(self, conn):
        # data_version detects other connections; total_changes detects this
        # one, minus changes already attributed to access-count flushes (see
        # _flush_accesses): UPDATEs of access_count/last_accessed change no
        # searchable text, so they must not invalidate the recall memo.
        # Callers all hold a connection from _conn() on this thread, which
        # seeds ignored_changes — direct read, no getattr.
        return (
            conn.execute("PRAGMA data_version").fetchone()[0],
            conn.total_changes - self._state().ignored_changes,
        )

    def _recall_fulltext(
        self,
        conn,
        match,
        namespace,
        max_results,
        min_importance,
        *,
        session_id=None,
        include_global=True,
        scope=None,
        kinds=None,
        include_expired=False,
        include_superseded=False,
        now=None,
    ):
        """FTS5 MATCH, ordered by BM25 with a stable tie-break.

        BM25 alone leaves equally-scoring rows in an arbitrary order, so a
        `LIMIT` could drop a different row between two identical queries. The
        tie-break is the store's own importance/recency order.

        Every filter (namespace, importance, session visibility, kind, expiry,
        superseded) is applied to the covering `recall_keys` mirror, never to
        `memories`: the ranking row stays narrow and the full `memories` rows
        are fetched only for the rows the LIMIT keeps. A LIMIT disables
        SQLite's sorter-reference optimisation, so ranking `m.*` directly
        would make the ORDER BY b-tree carry every row's full content.

        `id` is the last ORDER BY key because without a unique final key
        `LIMIT` can drop a different row between two identical queries.
        """
        query = Query(
            match,
            "",
            namespace,
            min_importance,
            session_id=session_id,
            include_global=include_global,
            scope=scope,
            kinds=kinds,
            include_expired=include_expired,
            include_superseded=include_superseded,
            now=time.time() if now is None else now,
        )
        where, params = predicate(query, alias="k")
        sql = (
            "SELECT m.* FROM ("
            "SELECT memories_fts.rowid AS rid, bm25(memories_fts) AS r "
            "FROM memories_fts JOIN recall_keys k ON k.rowid = memories_fts.rowid "
            f"WHERE {where} "
            "ORDER BY r, k.importance DESC, k.created_at DESC, k.id LIMIT ?) t "
            "JOIN memories m ON m.rowid = t.rid "
            "ORDER BY t.r, m.importance DESC, m.created_at DESC, m.id"
        )
        return conn.execute(sql, (*params, max_results)).fetchall()

    def _recall_substring(
        self,
        conn,
        query,
        namespace,
        max_results,
        min_importance,
        *,
        session_id=None,
        include_global=True,
        scope=None,
        kinds=None,
        include_expired=False,
        include_superseded=False,
        now=None,
    ):
        """Literal substring scan, for queries FTS5 cannot tokenize.

        A query with no letters or digits (`%`, `_`, `***`) has no FTS token to
        match, and FTS5 answers it with an empty result rather than an error —
        indistinguishable from a real miss. `instr(lower(content), lower(?))`
        takes the punctuation literally while folding ASCII case without a
        duplicated text column.
        """
        query_plan = Query(
            None,
            query,
            namespace,
            min_importance,
            session_id=session_id,
            include_global=include_global,
            scope=scope,
            kinds=kinds,
            include_expired=include_expired,
            include_superseded=include_superseded,
            now=time.time() if now is None else now,
        )
        where, base_params = predicate(query_plan)
        sql = f"SELECT * FROM memories m WHERE {where}"
        params: list[Any] = list(base_params)
        # `id` last for the same reason as the full-text path: without a unique
        # final key, equally-ranked rows come back in an arbitrary order and
        # `LIMIT` can drop a different one between two identical queries.
        sql += " ORDER BY importance DESC, created_at DESC, id LIMIT ?"
        params.append(max_results)
        return conn.execute(sql, params).fetchall()

    def recall(
        self,
        query: str,
        namespace: str | None = None,
        max_results: int = 10,
        min_importance: int | None = None,
        *,
        session_id: str | None = None,
        include_global: bool = True,
        scope: str | None = None,
        kinds=None,
        include_expired: bool = False,
        include_superseded: bool = False,
        apply_guards: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Search memories by keyword.

        Matching is SQLite full text (FTS5, ranked by BM25 with the store's
        importance/recency order as the tie-break). A query containing no
        letters or digits is searched literally as a substring instead, because
        it has no token for FTS5 to match.

        Args:
            query: Search term (required)
            namespace: Optional namespace filter
            max_results: Max results (1-100)
            min_importance: Minimum importance filter
            session_id: When given, limit visibility to rows of this session
                (plus global rows when `include_global` is true)
            include_global: Include scope='global' rows alongside the session
            kinds: Optional kind or iterable of kinds to filter
            include_expired: Include rows whose valid_until is in the past
            include_superseded: Include rows marked superseded_by
            apply_guards: Apply identifier abstention and correction priority

        Returns:
            List of matching memories, best match first

        Raises:
            ValueError: If query is empty or a kind is unknown
            StorageError: If the store cannot be read
        """
        # isspace() answers the same emptiness question as strip() without
        # allocating a copy of the query on every recall.
        if not query or query.isspace():
            raise ValueError("query cannot be empty")

        # Two compares instead of two builtin calls; same clamp semantics.
        if max_results < 1:
            max_results = 1
        elif max_results > 100:
            max_results = 100
        scope_filter = None
        if scope is not None:
            scope_filter = scope.lower() if isinstance(scope, str) else scope
            if scope_filter not in self.MEMORY_SCOPES:
                raise ValueError(
                    f"unknown scope {scope!r}; choose one of {', '.join(self.MEMORY_SCOPES)}"
                )
        kind_filter = self._normalize_kinds(kinds)
        now = time.time()

        conn = self._conn()
        memo_version = self._search_version(conn)
        # The default shape keeps the historical 4-tuple key (bench/measure.sh
        # evicts exactly that key to force SQL misses); every non-default
        # filter extends the key.
        key: tuple[Any, ...]
        if (
            session_id is None
            and include_global is True
            and scope_filter is None
            and kind_filter is None
            and not include_expired
            and not include_superseded
            and apply_guards is True
        ):
            key = (query, namespace, max_results, min_importance)
        else:
            key = (
                query,
                namespace,
                max_results,
                min_importance,
                session_id,
                include_global,
                scope_filter,
                kind_filter,
                include_expired,
                include_superseded,
                apply_guards,
            )
        entry = self._recall_cache.get(key)
        if entry is not None and entry[0] == memo_version:
            cached, ids = entry[1], entry[2]
            # Expiry is validated on every hit, so no stale row is served even
            # between minute boundaries; valid_until can only move into the past.
            if include_expired or all(
                r["valid_until"] is None or r["valid_until"] > now for r in cached
            ):
                if cached:
                    self._record_access(ids)
                # r.copy() == dict(r) (same shallow copy) but ~20% cheaper —
                # this return is the hot path of every memo hit.
                return [r.copy() for r in cached]
            self._recall_cache.pop(key, None)
        try:
            match = _fts_match_expression(query)
            guard_args = {
                "session_id": session_id,
                "include_global": include_global,
                "scope": scope_filter,
                "kinds": kind_filter,
                "include_expired": include_expired,
                "include_superseded": include_superseded,
                "now": now,
            }
            if match is None:
                rows = self._recall_substring(
                    conn, query, namespace, max_results, min_importance, **guard_args
                )
            else:
                rows = self._recall_fulltext(
                    conn, match, namespace, max_results, min_importance, **guard_args
                )
                if not rows:
                    nl_terms = extract_nl_content_terms(query)
                    if nl_terms:
                        and_match = " ".join('"' + t.replace('"', '""') + '"' for t in nl_terms)
                        if and_match != match:
                            rows = self._recall_fulltext(
                                conn,
                                and_match,
                                namespace,
                                max_results,
                                min_importance,
                                **guard_args,
                            )
                        if not rows and len(nl_terms) >= 2:
                            or_match = " OR ".join(
                                '"' + t.replace('"', '""') + '"' for t in nl_terms
                            )
                            rows = self._recall_fulltext(
                                conn,
                                or_match,
                                namespace,
                                max_results,
                                min_importance,
                                **guard_args,
                            )
        except sqlite3.Error as e:
            # Fail closed: "no match" and "store broken" must not look the same.
            # Returning [] here contradicted the refusal path (a foreign or
            # unreadable store is refused loudly everywhere else).
            _log().exception("Recall query failed")
            raise StorageError(f"recall failed on {self.db_path}: {e}") from e

        results = [self._row_to_dict(row) for row in rows]
        if apply_guards and results:
            if not matches_all_identifiers(
                query, (str(row.get("content") or "") for row in results)
            ):
                results = []
            else:
                results = apply_correction_priority(results, query)
        ids = tuple(r["id"] for r in results)
        cache = self._recall_cache
        if len(cache) >= self.RECALL_CACHE_MAX:
            try:  # noqa: SIM105 - hot path, avoid contextlib overhead
                cache.pop(next(iter(cache)))
            except (StopIteration, KeyError):
                pass
        cache[key] = (memo_version, results, ids)

        # Record the access in memory instead of writing it here: the UPDATE +
        # commit was 60% of a median recall (p50 0.310 -> 0.119ms) and it was
        # the write that let a WAL checkpoint stall a read. See _flush_accesses().
        if results:
            self._record_access(ids)

        # Fresh copies: the memo must keep pristine rows. r.copy() over
        # dict(r): identical shallow copy, measurably cheaper (50-row:
        # 4.07us vs 5.64us).
        return [r.copy() for r in results]

    @staticmethod
    def _visibility_filter(
        alias: str, session_id: str | None, include_global: bool
    ) -> tuple[str, tuple[object, ...]]:
        if session_id is None:
            return "", ()
        return (
            f" AND ({alias}.session_id = ? OR ({alias}.scope = 'global' AND ?))",
            (session_id, 1 if include_global else 0),
        )

    def get_memory(
        self, memory_id: str, *, session_id: str | None = None, include_global: bool = True
    ) -> dict[str, Any] | None:
        """Fetch one memory by id, applying optional session visibility."""
        if not memory_id:
            return None
        sql = "SELECT * FROM memories WHERE id = ?"
        extra, extra_params = self._visibility_filter("memories", session_id, include_global)
        sql += extra
        conn = self._conn()
        try:
            row = conn.execute(sql, (memory_id, *extra_params)).fetchone()
        except sqlite3.Error as e:
            _log().exception("Get query failed")
            raise StorageError(f"get failed on {self.db_path}: {e}") from e
        return self._row_to_dict(row) if row is not None else None

    def update_memory(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        importance: int | None = None,
        scope: str | None = None,
        valid_until: object = _UNSET,
        metadata=None,
        session_id: str | None = None,
        include_global: bool = True,
    ) -> dict[str, Any] | None:
        """Update fields on one visible memory and return the updated row.

        `valid_until` uses a sentinel so an omitted argument leaves the value
        unchanged while an explicit ``None`` clears the expiry. `metadata=None`
        leaves metadata unchanged; pass a dict (including ``{}``) to replace it.
        A missing or invisible row returns None without writing.
        """
        if not memory_id:
            return None
        updates: list[str] = []
        params: list[Any] = []
        if content is not None:
            if not isinstance(content, str) or not content.strip():
                raise ValueError("content cannot be empty")
            if len(content) > 100_000:
                raise ValueError("content cannot exceed 100000 characters")
            redacted = redact_capture_secrets(content)
            updates.append("content = ?")
            params.append(redacted)
            updates.append("correction_group = ?")
            params.append(extract_correction_group(redacted))
        if importance is not None:
            if not (0 <= importance <= 10):
                raise ValueError(f"importance must be 0-10, got {importance}")
            updates.append("importance = ?")
            params.append(importance)
        if scope is not None:
            scope_value = scope.lower() if isinstance(scope, str) else scope
            if scope_value not in self.MEMORY_SCOPES:
                raise ValueError(
                    f"unknown scope {scope!r}; choose one of {', '.join(self.MEMORY_SCOPES)}"
                )
            updates.append("scope = ?")
            params.append(scope_value)
        if valid_until is not _UNSET:
            if valid_until is None:
                updates.append("valid_until = ?")
                params.append(None)
            elif isinstance(valid_until, (int, float, str)):
                try:
                    expiry = float(valid_until)
                except ValueError as exc:
                    raise ValueError(
                        f"valid_until must be epoch seconds, got {valid_until!r}"
                    ) from exc
                updates.append("valid_until = ?")
                params.append(expiry)
            else:
                raise ValueError(f"valid_until must be epoch seconds, got {valid_until!r}")
        if metadata is not None:
            updates.append("metadata_json = ?")
            params.append(_dump_metadata(metadata))
        if not updates:
            return self.get_memory(memory_id, session_id=session_id, include_global=include_global)
        updates.append("updated_at = ?")
        params.append(time.time())
        sql = f"UPDATE memories SET {', '.join(updates)} WHERE id = ?"
        params.append(memory_id)
        extra, extra_params = self._visibility_filter("memories", session_id, include_global)
        sql += extra
        params.extend(extra_params)
        conn = self._conn()
        try:
            cursor = conn.execute(sql, params)
            if cursor.rowcount == 0:
                conn.rollback()
                return None
            conn.commit()
        except sqlite3.Error as e:
            conn.rollback()
            _log().exception("Update failed")
            raise StorageError(f"update failed on {self.db_path}: {e}") from e
        self._note_write()
        # The update was authorized against the visible row; return the stored
        # row even if a scope change just moved it out of that session.
        return self.get_memory(memory_id)

    def forget_memory(
        self, memory_id: str, *, session_id: str | None = None, include_global: bool = True
    ) -> bool:
        """Delete one visible memory. Returns True when a row was deleted."""
        if not memory_id:
            return False
        sql = "DELETE FROM memories WHERE id = ?"
        extra, extra_params = self._visibility_filter("memories", session_id, include_global)
        sql += extra
        conn = self._conn()
        try:
            cursor = conn.execute(sql, (memory_id, *extra_params))
            if cursor.rowcount == 0:
                conn.rollback()
                return False
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_vectors'"
            ).fetchone():
                conn.execute("DELETE FROM memory_vectors WHERE memory_id = ?", (memory_id,))
            conn.commit()
        except sqlite3.Error as e:
            conn.rollback()
            _log().exception("Forget failed")
            raise StorageError(f"forget failed on {self.db_path}: {e}") from e
        self._note_write()
        return True

    def supersede_memory(self, old_id: str, new_id: str) -> bool:
        """Mark *old_id* as superseded by *new_id*. Returns True if found."""
        if not old_id or not new_id or old_id == new_id:
            return False
        conn = self._conn()
        try:
            cursor = conn.execute(
                "UPDATE memories SET superseded_by = ?, updated_at = ? WHERE id = ?",
                (new_id, time.time(), old_id),
            )
            if cursor.rowcount == 0:
                conn.rollback()
                return False
            conn.commit()
        except sqlite3.Error as e:
            conn.rollback()
            _log().exception("Supersede failed")
            raise StorageError(f"supersede failed on {self.db_path}: {e}") from e
        self._note_write()
        return True

    def prefetch_context(
        self,
        query: str,
        *,
        session_id: str = "",
        namespace: str | None = None,
        max_results: int = 8,
        include_raw_tool: bool = False,
        open_loops_max_age_days: int = 30,
        recent_user_limit: int = 2,
    ) -> dict[str, Any]:
        """Gather session context in one SQL query plus ranked recall.

        The single query returns active `identity` rows, active `open_loop`
        rows (bounded by age unless disabled) and the newest session `turn`
        rows (bounded by `recent_user_limit`). Expired and superseded rows are
        excluded, exactly as in `recall`. `results` is `recall(query, ...)`
        with guards enabled. No writes are performed beyond the store's normal
        buffered access accounting.
        """
        if not query or query.isspace():
            raise ValueError("query cannot be empty")
        now = time.time()
        recent_limit = max(0, int(recent_user_limit))
        max_age_days = open_loops_max_age_days
        query_plan = Query(
            None,
            "",
            namespace,
            None,
            session_id=session_id,
            include_global=True,
            include_expired=False,
            include_superseded=False,
            now=now,
        )
        where, where_params = filters(query_plan, alias="m")
        raw_clause = ""
        if not include_raw_tool:
            raw_clause = (
                " AND COALESCE(m.context, '') NOT IN "
                "('tool', 'raw_tool', 'tool_result', 'delegation', "
                "'conversation_tool', 'conversation_delegation')"
                " AND COALESCE(m.source, '') NOT IN "
                "('tool', 'raw_tool', 'tool_result', 'delegation', "
                "'conversation_tool', 'conversation_delegation')"
            )
        branches: list[str] = []
        branch_params: list[object] = []
        branches.append("(m.kind = 'identity')")
        open_clause = "(m.kind = 'open_loop'"
        if max_age_days and max_age_days > 0:
            open_clause += " AND (m.created_at IS NULL OR m.created_at >= ?)"
            branch_params.append(now - max_age_days * 86400.0)
        open_clause += ")"
        branches.append(open_clause)
        if recent_limit > 0:
            branches.append(f"(m.kind = 'turn' AND m.session_id = ?{raw_clause})")
            branch_params.append(session_id)
        category_filter = " OR ".join(branches)
        sql = (
            "WITH scoped AS ("
            "SELECT m.* FROM memories m "
            f"WHERE {where} AND ({category_filter})"
            "), ranked AS ("
            "SELECT scoped.*, "
            "CASE scoped.kind WHEN 'identity' THEN 0 "
            "WHEN 'open_loop' THEN 1 ELSE 2 END AS _category, "
            "ROW_NUMBER() OVER (PARTITION BY scoped.kind "
            "ORDER BY scoped.created_at DESC, scoped.id DESC) AS _rank "
            "FROM scoped) "
            "SELECT * FROM ranked "
            "WHERE kind != 'turn' OR _rank <= ? "
            "ORDER BY _category, created_at DESC, id DESC"
        )
        conn = self._conn()
        try:
            rows = conn.execute(sql, (*where_params, *branch_params, recent_limit)).fetchall()
        except sqlite3.Error as e:
            _log().exception("Prefetch query failed")
            raise StorageError(f"prefetch failed on {self.db_path}: {e}") from e
        identity: list[dict[str, Any]] = []
        open_loops: list[dict[str, Any]] = []
        recent_turns: list[dict[str, Any]] = []
        for row in rows:
            category = row["_category"]
            item = self._row_to_dict(row)
            if category == 0:
                identity.append(item)
            elif category == 1:
                open_loops.append(item)
            else:
                recent_turns.append(item)
        results = self.recall(
            query,
            namespace=namespace,
            max_results=max_results,
            session_id=session_id,
            include_global=True,
            include_expired=False,
            include_superseded=False,
            apply_guards=True,
        )
        return {
            "identity": identity,
            "open_loops": open_loops,
            "recent_turns": recent_turns,
            "results": results,
        }

    def list_memories(
        self, namespace: str | None = None, limit: int = 20, sort_by: str = "recent"
    ) -> list[dict[str, Any]]:
        """
        List memories.

        Args:
            namespace: Optional namespace filter
            limit: Max results (1-1000)
            sort_by: Sort order (recent, importance, access)

        Returns:
            List of memories
        """
        sort_map = {
            "recent": "created_at DESC",
            "importance": "importance DESC",
            "access": "access_count DESC",
        }
        if sort_by not in sort_map:
            raise ValueError(f"unknown sort_by {sort_by!r}; choose recent, importance, or access")
        limit = max(1, min(1000, limit))
        # This is where buffered access counts become visible (sort_by="access").
        self._flush_accesses()

        conn = self._conn()
        try:
            sql = "SELECT * FROM memories"
            params: list[Any] = []

            if namespace:
                sql += " WHERE namespace = ?"
                params.append(namespace)

            sql += f" ORDER BY {sort_map[sort_by]}"

            sql += " LIMIT ?"
            params.append(limit)

            rows = conn.execute(sql, params).fetchall()
        except sqlite3.Error as e:
            _log().exception("List query failed")
            raise StorageError(f"list failed on {self.db_path}: {e}") from e

        return [self._row_to_dict(row) for row in rows]

    def consolidate(self, namespace: str | None = None, auto_apply: bool = False) -> dict[str, Any]:
        """
        Consolidate similar memories (dedup by content prefix).

        Args:
            namespace: Optional namespace filter
            auto_apply: Actually delete duplicates if True

        Returns:
            Consolidation results

        Two different rules, deliberately kept apart:

        * ``duplicate_groups`` is a HEURISTIC proposal — rows sharing a
          namespace and the first 50 lowercased characters. Useful to review,
          never a delete criterion.
        * ``exact_duplicate_groups`` is the DELETE rule — rows whose FULL
          content is byte-identical within one namespace. The prefix rule used
          to drive deletion, which removed real memories that merely started
          alike ("Q3 revenue was 12%" vs "Q3 revenue was 13%").
        """
        conn = self._conn()
        try:
            where = " WHERE namespace = ?" if namespace else ""
            params = (namespace,) if namespace else ()
            total = conn.execute("SELECT COUNT(*) FROM memories" + where, params).fetchone()[0]
            # SQLite lower() folds ASCII without ICU; non-ASCII proposal-prefix
            # grouping can differ from Python str.lower(). This is only a
            # review hint count: exact duplicate detection/deletion below uses
            # the full SQLite text value and remains byte-exact.
            proposal_groups = conn.execute(
                "SELECT COUNT(*) FROM (SELECT namespace, substr(lower(content), 1, 50) "
                "FROM memories" + where + " GROUP BY namespace, substr(lower(content), 1, 50) "
                "HAVING COUNT(*) > 1)",
                params,
            ).fetchone()[0]
            exact_groups = conn.execute(
                "SELECT COUNT(*) FROM (SELECT namespace, content FROM memories"
                + where
                + " GROUP BY namespace, content HAVING COUNT(*) > 1)",
                params,
            ).fetchone()[0]
            duplicates = conn.execute(
                "SELECT id, namespace, substr(content, 1, 80) FROM memories WHERE "
                "(namespace, content) IN (SELECT namespace, content FROM memories"
                + where
                + " GROUP BY namespace, content HAVING COUNT(*) > 1)",
                params,
            ).fetchall()
        except sqlite3.Error as e:
            # A failed read used to report "0 duplicate groups", i.e. a clean
            # bill of health for a store it could not read.
            _log().exception("Consolidate read failed")
            raise StorageError(f"consolidate read failed on {self.db_path}: {e}") from e

        removed = 0

        if auto_apply and duplicates:
            try:
                conn.execute("BEGIN IMMEDIATE")
                ranked_losers = [
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM (SELECT id, ROW_NUMBER() OVER "
                        "(PARTITION BY namespace, content ORDER BY importance DESC, "
                        "created_at ASC, id ASC) AS rank FROM memories WHERE "
                        "(namespace, content) IN (SELECT namespace, content FROM memories"
                        + where
                        + " GROUP BY namespace, content HAVING COUNT(*) > 1)) "
                        "WHERE rank > 1",
                        params,
                    )
                ]
                delete_ids = plan_consolidation(ranked_losers).delete_ids
                conn.executemany(
                    "DELETE FROM memories WHERE id = ?", ((item,) for item in delete_ids)
                )
                removed = len(delete_ids)
                conn.commit()
            except sqlite3.Error as e:
                conn.rollback()
                _log().exception("Consolidate delete failed")
                raise StorageError(f"consolidate delete failed on {self.db_path}: {e}") from e
            self._flush_accesses()
            self._maybe_checkpoint()
            self._maybe_merge_fts()

        return {
            "total": total,
            "duplicate_groups": proposal_groups,
            "exact_duplicate_groups": exact_groups,
            # Bounded preview so a caller can show what --auto-apply would
            # remove before confirming.
            "candidates": []
            if auto_apply
            else [{"id": row[0], "namespace": row[1], "preview": row[2]} for row in duplicates][
                :50
            ],
            "removed": removed,
            "auto_applied": auto_apply,
        }

    def reconcile_indexes(self) -> dict[str, Any]:
        """Re-derive the FTS index and recall_keys mirror from memories.

        Both are derived state: a crash can leave them disagreeing with the
        rows they index (the v2->v3 migration had exactly that window), and a
        stale index is silently wrong, not broken. Runs as an explicit
        maintenance step, never on open, because the check reads the corpus.
        """
        conn = self._conn()
        fts_ok = True
        try:
            try:
                conn.execute(
                    "INSERT INTO memories_fts(memories_fts, rank) VALUES('integrity-check', 1)"
                )
            except sqlite3.Error:
                fts_ok = False
                conn.rollback()
                conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
            conn.execute("DELETE FROM recall_keys")
            columns = self.RECALL_KEYS_COLUMN_LIST
            mirrored = conn.execute(
                f"INSERT INTO recall_keys ({columns}) SELECT {columns} FROM memories"
            ).rowcount
            conn.commit()
        except sqlite3.Error as e:
            conn.rollback()
            _log().exception("Index reconciliation failed")
            raise StorageError(f"index reconciliation failed on {self.db_path}: {e}") from e
        return {"fts_verified": fts_ok, "recall_keys": mirrored}

    def count(self, namespace: str | None = None) -> int:
        """
        Count memories.

        Args:
            namespace: Optional namespace filter

        Returns:
            Number of memories
        """
        conn = self._conn()
        try:
            sql: str = "SELECT COUNT(*) FROM memories"
            params: tuple[str, ...] = ()
            if namespace:
                sql, params = sql + " WHERE namespace = ?", (namespace,)
            return conn.execute(sql, params).fetchone()[0]
        except sqlite3.Error as e:
            _log().exception("Count query failed")
            raise StorageError(f"count failed on {self.db_path}: {e}") from e

    def count_matching(
        self,
        query: str,
        namespace: str | None = None,
        min_importance: int | None = None,
        *,
        session_id: str | None = None,
        include_global: bool = True,
        kinds=None,
        include_expired: bool = False,
        include_superseded: bool = False,
    ) -> int:
        """Count all rows `recall` would find, without the LIMIT.

        The header of a card answer reports `shown N of M`: N is
        `len(recall(...))` and M is this. Keeping the predicates identical
        to `_recall_fulltext` / `_recall_substring` is what keeps the two
        consistent.
        """
        if not query or query.isspace():
            raise ValueError("query cannot be empty")
        kind_filter = self._normalize_kinds(kinds)
        now = time.time()
        conn = self._conn()
        try:
            query_plan = Query(
                _fts_match_expression(query),
                query,
                namespace,
                min_importance,
                session_id=session_id,
                include_global=include_global,
                kinds=kind_filter,
                include_expired=include_expired,
                include_superseded=include_superseded,
                now=now,
            )
            sql, params = count_sql(query_plan)
            row = conn.execute(sql, params).fetchone()
            return row[0]
        except sqlite3.Error as e:
            _log().exception("Count-matching query failed")
            raise StorageError(f"count failed on {self.db_path}: {e}") from e

    def store_vector(self, memory_id: str, vector) -> bool:
        """Store an int8-quantized vector for one memory.

        The optional `memory_vectors` table is created lazily on first use;
        `vectors` is imported here, never at module import time. Returns False
        when *memory_id* does not exist.
        """
        from .vectors import ensure_memory_vectors_table, pack_int8

        if not memory_id:
            raise ValueError("memory_id is required")
        packed, scale = pack_int8(vector)
        conn = self._conn()
        try:
            if conn.execute("SELECT 1 FROM memories WHERE id = ?", (memory_id,)).fetchone() is None:
                return False
            ensure_memory_vectors_table(conn)
            conn.execute(
                "INSERT INTO memory_vectors "
                "(memory_id, dim, vector, scale, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(memory_id) DO UPDATE SET dim = excluded.dim, "
                "vector = excluded.vector, scale = excluded.scale, "
                "created_at = excluded.created_at",
                (memory_id, len(packed), packed, scale, time.time()),
            )
            conn.commit()
        except sqlite3.Error as e:
            conn.rollback()
            _log().exception("Store vector failed")
            raise StorageError(f"store_vector failed on {self.db_path}: {e}") from e
        self._note_write()
        return True

    def vector_search(
        self,
        vector,
        max_results: int = 10,
        *,
        namespace: str | None = None,
        session_id: str | None = None,
        include_global: bool = True,
        kinds=None,
        include_expired: bool = False,
        include_superseded: bool = False,
    ) -> list[dict[str, Any]]:
        """Rank memories by cosine similarity to *vector*.

        The optional `memory_vectors` table is created lazily here too;
        `vectors` is imported inside this method only. Filters match `recall`'s
        visibility and currency filters. Each returned dict carries a `score`
        key (calibrated cosine in [-1, 1]).
        """
        from .vectors import cosine_int8, pack_int8

        packed, scale = pack_int8(vector)
        if max_results < 1:
            max_results = 1
        elif max_results > 100:
            max_results = 100
        kind_filter = self._normalize_kinds(kinds)
        now = time.time()
        query_plan = Query(
            None,
            "",
            namespace,
            None,
            session_id=session_id,
            include_global=include_global,
            kinds=kind_filter,
            include_expired=include_expired,
            include_superseded=include_superseded,
            now=now,
        )
        where, params = filters(query_plan, alias="m")
        conn = self._conn()
        try:
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_vectors'"
                ).fetchone()
                is None
            ):
                return []
            sql = (
                "SELECT m.*, v.vector AS _vector, v.scale AS _scale "
                "FROM memories m JOIN memory_vectors v ON v.memory_id = m.id "
                f"WHERE {where} AND v.dim = ?"
            )
            rows = conn.execute(sql, (*params, len(packed))).fetchall()
        except sqlite3.Error as e:
            _log().exception("Vector search failed")
            raise StorageError(f"vector_search failed on {self.db_path}: {e}") from e
        scored: list[dict[str, Any]] = []
        for row in rows:
            item = self._row_to_dict(row)
            item["score"] = cosine_int8(packed, scale, row["_vector"], row["_scale"])
            scored.append(item)
        scored.sort(key=lambda item: (-item["score"], str(item["id"])))
        return scored[:max_results]

    def describe(self) -> dict[str, Any]:
        """Summarise the store for an agent that has not searched it yet.

        Read-only: no flush, no checkpoint. A broken store raises
        `StorageError` instead of reporting a healthy empty store.
        """
        conn = self._conn()
        try:
            total_row = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
            total = total_row[0]
            namespaces: dict[str, int] = {
                row[0]: row[1]
                for row in conn.execute(
                    "SELECT namespace, COUNT(*) FROM memories GROUP BY namespace ORDER BY 2 DESC"
                ).fetchall()
            }
            range_row = conn.execute(
                "SELECT MIN(created_at), MAX(created_at) FROM memories"
            ).fetchone()
            lo, hi = range_row[0], range_row[1]
        except sqlite3.Error as e:
            _log().exception("Describe query failed")
            raise StorageError(f"describe failed on {self.db_path}: {e}") from e
        return {
            "memory_count": total,
            "namespaces": namespaces,
            "date_range": {"min_created_at": lo, "max_created_at": hi},
            "example_calls": [
                "mnemosyne-lite recall --query <words>",
                "mnemosyne-lite recall --query <words> --format cards",
                "mnemosyne-lite list --limit 20",
            ],
        }
