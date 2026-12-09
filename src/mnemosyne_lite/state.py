"""Declared lifecycle states for the lite SQLite store.

Before this module the store's states existed only as control flow: the
classifier returned ``"fresh"`` or ``"ours"`` and encoded every refusal as an
exception message. That left the machine unlistable (no set of states), invisible
(a user had to parse stderr to learn which one applied) and risky to extend (a
new refusal meant one more string in one more place).

This module is the only place that decides what a file *is*. Two adapters feed
the same policy:

* :meth:`mnemosyne_lite.storage.PythonMemoryStorage._classify_schema` reads
  through the connection it is about to use and raises for a state it cannot
  open. That is the open-for-use path every command takes.
* :func:`inspect` opens the file read-only and returns a report without raising.
  That is the report-only path behind ``mnemosyne-lite doctor``.

Neither writes. Classification runs before any DDL, DML or persistent pragma, so
a refusal leaves the file byte-identical.

Adding a state means adding it to :class:`StoreState`, :data:`SEVERITY` and
:data:`NEXT_ACTIONS`; ``tests/test_lite_state.py`` fails until all three agree
and until the storage open path agrees with the report.
"""

from __future__ import annotations

import dataclasses
import enum
import os
import pathlib
import shlex
import sqlite3
from dataclasses import dataclass

from .schema import (
    MEMORY_COLUMNS,
    MIGRATABLE_SCHEMA_VERSIONS,
    PRE_V3_MEMORY_COLUMNS,
    SCHEMA_VERSION,
    actions_from,
)

# How long `inspect` waits for a lock before reporting `locked` rather than
# blocking a diagnostic behind a writer. Opening for use keeps its own, longer
# timeout: a command may legitimately wait, a health report may not.
INSPECT_BUSY_TIMEOUT_MS = 250


class StoreState(enum.StrEnum):
    """Every state a path passed to this package can be in."""

    # No file at the path. `init` creates one; nothing else may.
    MISSING = "missing"
    # A readable SQLite file with no tables: `init` has never run here.
    EMPTY = "empty"
    # Ours, below SCHEMA_VERSION. The next open backs it up and upgrades it.
    LEGACY = "legacy"
    # Ours at SCHEMA_VERSION. Usable as-is.
    CURRENT = "current"
    # Stamped by a newer release than this one. Refused, never downgraded.
    NEWER = "newer"
    # A version sentinel this release neither writes nor migrates.
    UNRECOGNISED = "unrecognised"
    # Valid SQLite, but not this store's schema (engine bank, other tool).
    FOREIGN = "foreign"
    # Not readable as SQLite at all: not a database, a directory, or corrupt.
    NOT_SQLITE = "not-sqlite"
    # Held by another connection. Transient: retry, do not diagnose.
    LOCKED = "locked"


class Severity(enum.StrEnum):
    """What the state means for the next command."""

    OK = "ok"
    ATTENTION = "attention"
    BLOCKED = "blocked"


SEVERITY: dict[StoreState, Severity] = {
    StoreState.MISSING: Severity.ATTENTION,
    StoreState.EMPTY: Severity.ATTENTION,
    StoreState.LEGACY: Severity.ATTENTION,
    StoreState.CURRENT: Severity.OK,
    StoreState.NEWER: Severity.BLOCKED,
    StoreState.UNRECOGNISED: Severity.BLOCKED,
    StoreState.FOREIGN: Severity.BLOCKED,
    StoreState.NOT_SQLITE: Severity.BLOCKED,
    StoreState.LOCKED: Severity.BLOCKED,
}

# Path-independent remedies. The store-path ones are built by `next_actions_for`
# so a printed hint is a command you can paste even when `--db-path` points away
# from the default store.
_PATH_FREE_ACTIONS: dict[StoreState, tuple[str, ...]] = {
    StoreState.NEWER: ("scripts/update.sh --apply",),
    StoreState.UNRECOGNISED: ("point --db-path at a lite store",),
    StoreState.FOREIGN: (
        "point --db-path at a lite store",
        "mnemosyne-lite init --db-path <new-path>",
    ),
    # Two causes, two remedies: a wrong file, or a damaged one to restore. The
    # restore goes to a new path because `restore` refuses a destination it
    # cannot classify.
    StoreState.NOT_SQLITE: (
        "point --db-path at a SQLite file",
        "mnemosyne-lite restore --backup <file> --db-path <new-path>",
    ),
    StoreState.LOCKED: ("retry when the other process finishes",),
}


def _quote_path(path: str) -> str:
    """Quote a path for the shell the suggested command will run in.

    shlex quotes for a POSIX shell: on Windows it wraps a backslash path in
    single quotes, which cmd.exe neither strips nor understands.
    """
    if os.name == "nt":
        return f'"{path}"' if any(c.isspace() or c == '"' for c in path) else path
    return shlex.quote(path)


def next_actions_for(state: StoreState, path: str) -> tuple[str, ...]:
    """Runnable next steps for this store, quoted for the local shell.

    The path is always spelled out: a hint that omitted `--db-path` would act on
    the default store while the report described a different one.
    """
    base = f"mnemosyne-lite --db-path {_quote_path(path)}"
    store_actions: dict[StoreState, tuple[str, ...]] = {
        StoreState.MISSING: (f"{base} init",),
        StoreState.EMPTY: (f"{base} init",),
        StoreState.LEGACY: (f"{base} init",),
        StoreState.CURRENT: (f"{base} describe", f"{base} recall --query <words>"),
    }
    return store_actions.get(state) or _PATH_FREE_ACTIONS[state]


# Exit codes for a health command. Documented in `doctor --help`,
# TROUBLESHOOTING.md and AGENTS.md; scripts branch on these, not on stderr.
EXIT_CODES: dict[Severity, int] = {
    Severity.OK: 0,
    Severity.ATTENTION: 1,
    Severity.BLOCKED: 2,
}


def is_lock_error(error: object) -> bool:
    """True for SQLITE_BUSY / SQLITE_LOCKED text, which are worth retrying."""
    text = str(error).lower()
    return "locked" in text or "busy" in text


@dataclass(frozen=True, slots=True)
class SchemaFacts:
    """What a connection could read, without judging it."""

    version: int | None = None
    tables: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    # The sqlite message when the read failed. Kept verbatim because the open
    # path re-raises it, and callers recognise lock errors by its text.
    error: str | None = None


@dataclass(frozen=True, slots=True)
class StoreReport:
    """One classified path: the state plus the evidence for it."""

    path: str
    state: StoreState
    detail: str
    exists: bool = False
    size_bytes: int = 0
    schema_version: int | None = None
    sqlite_error: str | None = None

    @property
    def severity(self) -> Severity:
        return SEVERITY[self.state]

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.severity]

    @property
    def readable(self) -> bool:
        """True when the file could be read as SQLite (refusal may still follow)."""
        return self.state not in (StoreState.NOT_SQLITE, StoreState.LOCKED)

    @property
    def migrations(self) -> tuple[str, ...]:
        """Actions the next open applies. Empty for a current or refused file."""
        if self.state is not StoreState.LEGACY or self.schema_version is None:
            return ()
        return actions_from(self.schema_version)

    @property
    def next_actions(self) -> tuple[str, ...]:
        return next_actions_for(self.state, self.path)

    def to_dict(self) -> dict[str, object]:
        """Stable machine-readable shape. Keys do not change with the state."""
        return {
            "db_path": self.path,
            "state": self.state.value,
            "severity": self.severity.value,
            "exit_code": self.exit_code,
            "detail": self.detail,
            "exists": self.exists,
            "size_bytes": self.size_bytes,
            "readable": self.readable,
            "schema_version": self.schema_version,
            "schema_target": SCHEMA_VERSION,
            "migrations": list(self.migrations),
            "next_actions": list(self.next_actions),
            "sqlite_error": self.sqlite_error,
        }


def read_facts(conn: sqlite3.Connection) -> SchemaFacts:
    """Read the sentinel, tables and columns. Never writes, never raises.

    A database error becomes ``SchemaFacts.error`` so the caller decides whether
    it is transient (lock) or a verdict (not a database).
    """
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = tuple(
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        )
    except sqlite3.DatabaseError as exc:
        return SchemaFacts(error=str(exc))
    columns: tuple[str, ...] = ()
    if "memories" in tables:
        try:
            columns = tuple(row[1] for row in conn.execute("PRAGMA table_info(memories)"))
        except sqlite3.DatabaseError as exc:
            return SchemaFacts(error=str(exc))
    return SchemaFacts(version=int(version), tables=tables, columns=columns)


def classify_facts(facts: SchemaFacts, path: str) -> StoreReport:
    """Apply the one policy: what a file is, and why. No I/O."""
    if facts.error is not None:
        if is_lock_error(facts.error):
            return StoreReport(
                path=path,
                state=StoreState.LOCKED,
                detail=(
                    f"{path} is locked by another process; retry when it finishes "
                    f"({facts.error}). Nothing was modified."
                ),
                sqlite_error=facts.error,
            )
        return StoreReport(
            path=path,
            state=StoreState.NOT_SQLITE,
            detail=f"{path} is not a SQLite database ({facts.error}). Nothing was modified.",
            sqlite_error=facts.error,
        )
    version = facts.version or 0
    if version > SCHEMA_VERSION:
        return StoreReport(
            path=path,
            state=StoreState.NEWER,
            detail=(
                f"{path} was written by a newer Mnemosyne "
                f"(user_version={version} > {SCHEMA_VERSION}). "
                "Refusing to downgrade it; nothing was modified."
            ),
            schema_version=version,
        )
    if version not in (*MIGRATABLE_SCHEMA_VERSIONS, SCHEMA_VERSION):
        return StoreReport(
            path=path,
            state=StoreState.UNRECOGNISED,
            detail=(
                f"{path} carries an unrecognised user_version={version}. Nothing was modified."
            ),
            schema_version=version,
        )
    if not facts.tables:
        return StoreReport(
            path=path,
            state=StoreState.EMPTY,
            detail=f"{path} holds no schema yet; `init` creates it. Nothing was modified.",
            schema_version=version,
        )
    if "memories" not in facts.tables:
        return StoreReport(
            path=path,
            state=StoreState.FOREIGN,
            detail=(
                f"{path} is not a Mnemosyne store: it has tables "
                f"{sorted(facts.tables)[:5]} but no 'memories' table. "
                "Nothing was modified."
            ),
            schema_version=version,
        )
    accepted = (
        (MEMORY_COLUMNS,) if version == SCHEMA_VERSION else (MEMORY_COLUMNS, PRE_V3_MEMORY_COLUMNS)
    )
    if facts.columns not in accepted:
        extra = sorted(set(facts.columns) - set(PRE_V3_MEMORY_COLUMNS))
        missing = sorted(set(MEMORY_COLUMNS) - set(facts.columns))
        problem = f"unexpected columns {extra}" if extra else f"missing columns {missing}"
        return StoreReport(
            path=path,
            state=StoreState.FOREIGN,
            detail=(
                f"{path} is not a Mnemosyne store: 'memories' has "
                f"{len(facts.columns)} columns ({problem}). Nothing was modified."
            ),
            schema_version=version,
        )
    if version < SCHEMA_VERSION:
        return StoreReport(
            path=path,
            state=StoreState.LEGACY,
            detail=(
                f"{path} is at schema v{version}; the next open backs it up to "
                f"{path}.pre-v3.<n>.bak and upgrades it to v{SCHEMA_VERSION}."
            ),
            schema_version=version,
        )
    return StoreReport(
        path=path,
        state=StoreState.CURRENT,
        detail=f"{path} is at schema v{SCHEMA_VERSION}, the current schema.",
        schema_version=version,
    )


def classify_connection(conn: sqlite3.Connection, path: str) -> StoreReport:
    """Classify an already-open connection. The open-for-use path uses this."""
    return classify_facts(read_facts(conn), path)


_READ_ERRORS = (sqlite3.Error, OSError, RuntimeError, ValueError)


def _journal_is_wal(path: str) -> bool:
    """Read the SQLite header's file-format version: 2 means WAL.

    A WAL store needs `-shm`/`-wal` sidecars, which a read-only connection to a
    cleanly closed store would create and leave behind. When there are no WAL
    frames to read, `immutable=1` gives the same answer without touching the
    directory (and works on a read-only filesystem).
    """
    try:
        with open(path, "rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    return len(header) >= 20 and header[18:20] == b"\x02\x02"


def _read_report(path: str, busy_timeout_ms: int, *, immutable: bool) -> StoreReport:
    """Open read-only and classify. Raises only if the file cannot be opened."""
    query = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    uri = pathlib.Path(path).resolve().as_uri() + query
    conn = sqlite3.connect(uri, uri=True, timeout=busy_timeout_ms / 1000)
    try:
        return classify_connection(conn, path)
    finally:
        conn.close()


def inspect(path: str, *, busy_timeout_ms: int = INSPECT_BUSY_TIMEOUT_MS) -> StoreReport:
    """Classify a path read-only, answering for every state instead of raising.

    ``mnemosyne-lite doctor`` calls this. It never creates, migrates or rewrites
    a store, and a missing file gets a report instead of an exception, because
    "no store here" is a state. A cleanly checkpointed WAL store is read with
    ``immutable=1``, which leaves no sidecar; a store with pending WAL frames is
    read through them, and SQLite may then create its transient ``-shm`` index.
    """
    path = os.path.expanduser(str(path))
    exists = os.path.exists(path)
    size_bytes = 0
    if exists:
        try:
            size_bytes = os.path.getsize(path)
        except OSError:
            size_bytes = 0
    if not exists:
        return StoreReport(
            path=path,
            state=StoreState.MISSING,
            detail="no file at this path; nothing was created",
        )
    if os.path.isdir(path):
        return StoreReport(
            path=path,
            state=StoreState.NOT_SQLITE,
            detail=f"{path} is a directory, not a SQLite file. Nothing was modified.",
            exists=True,
            size_bytes=size_bytes,
        )
    has_wal_frames = os.path.exists(path + "-wal")
    immutable = _journal_is_wal(path) and not has_wal_frames
    try:
        report = _read_report(path, busy_timeout_ms, immutable=immutable)
    except _READ_ERRORS as exc:
        return StoreReport(
            path=path,
            state=StoreState.NOT_SQLITE,
            detail=f"could not open {path}: {exc}. Nothing was modified.",
            exists=True,
            size_bytes=size_bytes,
            sqlite_error=str(exc),
        )
    if report.state is StoreState.NOT_SQLITE and has_wal_frames:
        # Pending WAL frames need the -shm index, which a read-only open cannot
        # create on a read-only filesystem. Without this fallback the file is
        # reported as "not a database" although only the index is missing. Read
        # the last checkpoint instead and say so; a false verdict is worse than
        # a stated caveat. Checkpoints hold committed frames only, so this never
        # shows uncommitted data.
        try:
            checkpointed = _read_report(path, busy_timeout_ms, immutable=True)
        except _READ_ERRORS:
            checkpointed = None
        if checkpointed is not None and checkpointed.state is not StoreState.NOT_SQLITE:
            report = dataclasses.replace(
                checkpointed,
                detail=(
                    f"{checkpointed.detail} The pending WAL could not be read "
                    f"({report.sqlite_error}), so this state is from the last checkpoint."
                ),
            )
    return dataclasses.replace(report, exists=True, size_bytes=size_bytes)
