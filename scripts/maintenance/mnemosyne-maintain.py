#!/usr/bin/env python3
"""Deterministic maintenance for a Mnemosyne memory database.

Runs under plain CPython 3.11+ with the standard library only. Every command is
safe to run against a live Hermes install: no command here needs the engine
imported, and the ones that do call the engine's own CLI in a subprocess.

Design rules (learned in production, encoded here):

* Quiet on success. Cron with ``--no-agent`` delivers stdout verbatim, so an
  empty stdout is a clean run and anything printed is worth reading.
* Fail loudly. A non-zero exit is the only signal a scheduled job has that
  something needs a human; never swallow it.
* Never invent a database. Read-only paths (``verify``, ``compact``, ``hygiene``)
  refuse to create a missing file; only ``backup`` treats "no DB yet" as a
  no-op, because a fresh install legitimately has no memory. A config that
  cannot be read or parsed is a failure, never a silent fall back to whichever
  database the default would have picked.
* Back up before you rewrite. ``compact`` takes a verified checkpoint first and
  aborts if the checkpoint is not clean.
* One owner per destructive action. ``compact`` (VACUUM) is the only command
  that rewrites the file, and it only runs above a freelist threshold.

Commands
--------
``backup``      Consistent snapshot + integrity check + retention pruning.
``verify``      quick_check + size/WAL/freelist thresholds. Read-only.
``consolidate`` Engine consolidation (``hermes mnemosyne sleep``).
``hygiene``     Engine noise audit, report only. Never deletes.
``compact``     Threshold-gated VACUUM with a verified checkpoint. Reboots WAL.
``report``      One-screen health summary (what the daily job prints on trouble).
``sweep-orphans`` Delete embeddings whose memory row is gone. Idempotent.
``backfill``    Ask the engine to embed rows that have no vector yet.

Exit codes (cron branches on these, never on message wording)
------------------------------------------------------------
A deliberate skip is success, not failure — except where noted:

===========  ================================================================
command      0 (done or skipped)                       non-zero
===========  ================================================================
backup       done; no database yet (no-op)            1 snapshot integrity/write failure
verify       no fatal threshold crossed               1 fatal threshold or unreadable DB
consolidate  done; skipped (wrong DB name, engine     1 engine run failed
             tooling absent, engine reported skip)
hygiene      done; skipped (engine tooling absent)    1 audit run failed
compact      done; skipped (below threshold,           1 checkpoint/VACUUM/integrity failure,
             insufficient space, database busy)       missing DB
sweep-orphans done; skipped (database busy)            1 vec0 tables present but sqlite-vec
                                                       cannot load in this interpreter (those
                                                       tables were not inspected or cleaned),
                                                       missing DB, or a non-lock error
backfill     done                                     1 usage error; 127 engine CLI absent;
                                                       otherwise the engine's own exit code
report       healthy                                  1 any health check failed
===========  ================================================================

``verify`` and ``report`` also read content-level health counters (embedding
coverage, orphan vectors, embedding-model drift, consolidation backlog,
unverified sleep summaries) from a read-only connection. Each counter is
omitted when the store cannot answer it; ``sqlite-vec`` tables are counted only
when the extension is importable, never guessed.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

DEFAULT_KEEP = 14
FREELIST_COMPACT_THRESHOLD = 0.20
FREELIST_WARN_THRESHOLD = 0.35
WAL_WARN_BYTES = 512 * 1024 * 1024
BACKUP_PREFIX = "mnemosyne-"

# Snapshots are plain SQLite files. Retention deletes files, so it counts only
# a file it can prove is a finished, self-contained snapshot: an empty
# reservation, a header without pages, a symlink or a database with a hot
# sidecar is left where it is.
SQLITE_HEADER = b"SQLite format 3\x00"
SQLITE_HEADER_BYTES = 100
MIN_SQLITE_PAGE_BYTES = 512  # the smallest legal SQLite page
HOT_SIDECARS = ("-wal", "-journal")

# compact's checkpoint snapshots a live database: a writer can hold it for a
# moment, so retry for a bounded time before treating it as a busy skip.
CHECKPOINT_BUSY_WAIT = 30.0
CHECKPOINT_BUSY_TIMEOUT = 5.0

# Cap on the wait between SQLite backup attempts. Connection.backup retries a
# busy source on its own; only the progress callback can stop it, and this is
# the longest sleep it can insert between two attempts.
BACKUP_RETRY_SLEEP = 0.25

# Embedding coverage is only worth a warning when vectors are expected: some
# rows carry one, the store is big enough to be a real sample, and the rest do
# not. A store with no vectors at all is a valid keyless install, not drift.
# The bar is 0.99 because one unembedded row is one silent recall miss.
EMBEDDING_COVERAGE_WARN = 0.99
EMBEDDING_COVERAGE_MIN_ROWS = 100
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"

# Telemetry keys for vector rows that outlived the memory they point at, and the
# label each one prints under. ``sweep-orphans`` deletes exactly these.
ORPHAN_LABELS = (
    ("orphan_memory_embeddings", "memory_embeddings"),
    ("vec_working_orphans", "vec_working"),
    ("vec_episodes_orphans", "vec_episodes"),
    ("gists_orphan_memory_id", "gists"),
)
ORPHAN_SWEEP_TABLES = (("vec_working", "working_memory"), ("vec_episodes", "episodic_memory"))


class ConfigError(RuntimeError):
    """``config.yaml`` exists but its ``db_path`` cannot be honoured."""


# --------------------------------------------------------------------------- #
# Path resolution
# --------------------------------------------------------------------------- #
def hermes_home(explicit: str | None = None) -> Path:
    for candidate in (explicit, os.environ.get("HERMES_HOME")):
        if candidate:
            return Path(candidate).expanduser()
    return Path.home() / ".hermes"


def _provider_resolver(home: Path):
    """Import the provider's own resolver so precedence can never drift.

    The repository ships the provider under ``integrations/hermes-provider``;
    an installed host keeps it at ``$HERMES_HOME/plugins/mnemosyne``. Either is
    fine — both are the same package. Returning ``None`` means the provider is
    not importable here (lite-only install), and the caller falls back.
    """
    repo_root = Path(__file__).resolve().parents[2]
    for candidate in (
        repo_root / "integrations" / "hermes-provider",
        home / "plugins" / "mnemosyne",
    ):
        if (candidate / "hermes_memory_provider" / "__init__.py").exists():
            sys_path = str(candidate)
        elif (candidate / "__init__.py").exists():  # symlinked package itself
            sys_path = str(candidate.parent)
        else:
            continue
        if sys_path not in sys.path:
            sys.path.insert(0, sys_path)
        break
    try:
        from hermes_memory_provider.configuration import resolve_db_path as resolve
    except Exception:
        return None
    return resolve


def _strip_yaml_comment(value: str) -> str:
    """Drop a trailing ``#`` comment. A ``#`` inside a quoted scalar is data.

    YAML starts a comment only at a ``#`` preceded by whitespace, so an unquoted
    ``a#b.db`` also survives. The previous first-``#`` split truncated real
    paths, and a truncated path is a different (or new) database.
    """
    quote = ""
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or value[index - 1] in " \t"):
            return value[:index].strip()
    return value.strip()


def _yaml_scalar(raw: str) -> str:
    """Comment-stripped, quote-stripped scalar text (no escape handling)."""
    value = _strip_yaml_comment(raw)
    if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
        return value[1:-1]
    return value


def _config_db_path(home: Path) -> str | None:
    """Read ``memory.mnemosyne.db_path`` without a YAML dependency.

    Deliberately independent of the provider's resolver: that resolver needs a
    YAML loader, and a plain interpreter (the one a cron wrapper may use) often
    has none. Failing over to the engine default in that case resolves a
    *different* database, which is the one failure mode this whole script exists
    to prevent. A tiny indentation-aware reader cannot disagree with the config.

    ``None`` means "no config file, or no db_path in it"; a config that exists
    but cannot be read or whose db_path cannot be parsed raises ``ConfigError``,
    because guessing in that case means maintaining the wrong database.
    """
    config = home / "config.yaml"
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot read {config} ({exc}); refusing to guess the database") from exc
    stack: list[tuple[int, str]] = []
    for number, raw in enumerate(lines, 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        key, separator, tail = stripped.partition(":")
        if not separator:
            continue
        key = key.strip()
        value = _yaml_scalar(tail)
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not value:
            stack.append((indent, key))
            continue
        path_keys = [name for _, name in stack]
        if key == "db_path" and path_keys[-2:] == ["memory", "mnemosyne"]:
            if value[:1] in ("'", '"'):
                raise ConfigError(
                    f"{config}:{number}: unterminated quoted db_path; refusing to guess the database"
                )
            return value
    return None


def resolve_db_path(explicit: str | None, home: Path) -> Path:
    """Same precedence the provider uses: flag > config > env > engine default."""
    if explicit:
        return Path(explicit).expanduser()
    configured = _config_db_path(home)
    if configured:
        return Path(configured).expanduser()
    env = os.environ.get("MNEMOSYNE_DB_PATH")
    if env:
        return Path(env).expanduser()
    resolver = _provider_resolver(home)
    if resolver is not None:
        try:
            return Path(resolver(home))
        except Exception:
            pass
    data_dir = os.environ.get("MNEMOSYNE_DATA_DIR")
    base = Path(data_dir).expanduser() if data_dir else home / "mnemosyne" / "data"
    return base / "mnemosyne.db"


def backup_dir(explicit: str | None, home: Path) -> Path:
    for value in (explicit, os.environ.get("MNEMOSYNE_BACKUP_DIR")):
        if value:
            return Path(value).expanduser()
    return home / "backups" / "mnemosyne"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def say(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def ro_uri(path: Path) -> str:
    """Read-only SQLite URI that works on POSIX and Windows paths.

    The path is percent-encoded because SQLite ends a URI filename at ``?`` and
    ``#``: an unencoded ``#`` retargets the connection at a truncated name, and
    with the ``?mode=ro`` swallowed by the fragment that name is created empty.
    A store under ``db#archive/`` would then be reported healthy while never
    being opened.
    """
    resolved = path.resolve().as_posix()
    if not resolved.startswith("/"):
        resolved = "/" + resolved  # C:/... -> /C:/... for the file: URI form
    return f"file:{quote(resolved, safe='/:')}?mode=ro"


def connect_readonly(db: Path, timeout: float = 30) -> sqlite3.Connection:
    if not db.exists():
        raise FileNotFoundError(db)
    return sqlite3.connect(ro_uri(db), uri=True, timeout=timeout)


def is_lock_error(exc: sqlite3.OperationalError) -> bool:
    """True when SQLite refused because another connection held the database."""
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def integrity(con: sqlite3.Connection, full: bool = False) -> tuple[bool, str]:
    pragma = "integrity_check" if full else "quick_check"
    row = con.execute(f"PRAGMA {pragma}").fetchone()
    result = row[0] if row else "no result"
    return result == "ok", result


def embedding_coverage_warn() -> float:
    """Coverage warning bar, overridable per install."""
    raw = os.environ.get("MNEMOSYNE_EMBEDDING_COVERAGE_WARN", "").strip()
    if not raw:
        return EMBEDDING_COVERAGE_WARN
    try:
        value = float(raw)
    except ValueError:
        warn(f"ignoring MNEMOSYNE_EMBEDDING_COVERAGE_WARN={raw!r}: not a number")
        return EMBEDDING_COVERAGE_WARN
    if not 0 < value <= 1:
        warn(f"ignoring MNEMOSYNE_EMBEDDING_COVERAGE_WARN={raw!r}: not a fraction in (0, 1]")
        return EMBEDDING_COVERAGE_WARN
    return value


def embedding_gap_error() -> int | None:
    """Absolute unembedded-row count that must fail ``verify``, or None.

    Unset means "warn only": a store mid-reindex should nag, not page. Set it
    (e.g. ``50``) and a real gap becomes a cron failure instead of a line
    nobody reads.
    """
    raw = os.environ.get("MNEMOSYNE_EMBEDDING_GAP_ERROR", "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        warn(f"ignoring MNEMOSYNE_EMBEDDING_GAP_ERROR={raw!r}: not an integer")
        return None
    if value <= 0:
        warn(f"ignoring MNEMOSYNE_EMBEDDING_GAP_ERROR={raw!r}: must be positive")
        return None
    return value


def _tables(con: sqlite3.Connection) -> set[str]:
    try:
        return _tables_strict(con)
    except sqlite3.Error:
        return set()


def _tables_strict(con: sqlite3.Connection) -> set[str]:
    """The store's table names, letting a read failure surface.

    ``_tables`` answers "best effort" for reporting; callers that delete rows
    must be able to tell an unreadable schema (a held lock, a foreign file)
    from a store that genuinely has no tables.
    """
    return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _count(con: sqlite3.Connection, sql: str, params: tuple = ()) -> int | None:
    try:
        return _count_strict(con, sql, params)
    except sqlite3.Error:
        return None


def _count_strict(con: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    """A count that surfaces a read error instead of answering ``None``."""
    return int(con.execute(sql, params).fetchone()[0])


def load_sqlite_vec(con: sqlite3.Connection, tables: set[str]) -> bool:
    """Load the vec0 extension on ``con`` when the store has vector tables.

    ``sqlite_vec`` is optional on purpose: this script must run under a plain
    stdlib interpreter, where a vec0 table is unreadable (``no such module:
    vec0``). Reporting nothing is honest; reporting 0/N is a false alarm.
    The load needs ``enable_load_extension`` on interpreters that do not allow
    it by default, and is turned back off immediately after the load.
    """
    if not tables & {"vec_working", "vec_episodes"}:
        return False
    try:
        import sqlite_vec
    except Exception:
        return False
    # Some interpreters only permit an extension load after the connection opts
    # in (uv's standalone CPython raises "not authorized" otherwise). Without
    # this, vec coverage was silently reported as unavailable on those builds.
    try:
        con.enable_load_extension(True)
        try:
            sqlite_vec.load(con)
        finally:
            con.enable_load_extension(False)
    except Exception:
        return False
    return True


def _db_file(con: sqlite3.Connection) -> Path | None:
    """The file this connection is actually reading (``PRAGMA database_list``)."""
    try:
        for _seq, name, file in con.execute("PRAGMA database_list"):
            if name == "main" and file:
                return Path(file)
    except sqlite3.Error:
        return None
    return None


def _config_embedding_model(config: Path) -> str | None:
    """Top-level ``embedding_model`` from the engine config, without a YAML library."""
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or raw[:1].isspace():
            continue
        key, separator, tail = stripped.partition(":")
        if separator and key.strip() == "embedding_model":
            value = _yaml_scalar(tail)
            if value:
                return value
    return None


def active_embedding_model(db: Path | None) -> str:
    """Engine precedence: env > config.yaml > engine default.

    Order matters for the same reason ``resolve_db_path`` documents: reading the
    wrong file makes every comparable row look mismatched.
    """
    env = os.environ.get("MNEMOSYNE_EMBEDDING_MODEL", "").strip()
    if env:
        return env
    candidates = []
    if db is not None:
        candidates.append(db.parent.parent / "config.yaml")
    data_dir = os.environ.get("MNEMOSYNE_DATA_DIR", "").strip()
    if data_dir:
        candidates.append(Path(data_dir).expanduser() / "config.yaml")
    for config in candidates:
        value = _config_embedding_model(config)
        if value:
            return value
    return DEFAULT_EMBEDDING_MODEL


def _embedding_model_mismatch(con: sqlite3.Connection, db: Path | None) -> dict | None:
    """Report a store whose stored vectors mostly predate the active model."""
    try:
        rows = con.execute(
            "SELECT model, COUNT(*) FROM memory_embeddings "
            "WHERE model IS NOT NULL AND model != '' GROUP BY model"
        ).fetchall()
    except sqlite3.Error:
        return None
    counts = {str(model): int(count) for model, count in rows}
    total = sum(counts.values())
    if not total:
        return None
    active = active_embedding_model(db)
    matching = counts.get(active, 0)
    if total - matching <= matching:
        return None
    majority = max(counts, key=lambda name: counts[name])
    return {
        "active_model": active,
        "majority_model": majority,
        "mismatched": total - matching,
        "total": total,
    }


def _has_column(con: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        return any(row[1] == column for row in con.execute(f"PRAGMA table_info({table})"))
    except sqlite3.Error:
        return False


def memory_telemetry(con: sqlite3.Connection) -> dict:
    """Content-level health counters from an open read-only connection.

    Every metric is optional: a store from an older engine, a lite-only store or
    a half-migrated schema omits what it cannot answer. Counts only, so nothing
    here can leak memory content into a cron mail. Never raises: a diagnostic
    must not replace the integrity result that the caller is reporting.
    """
    telemetry: dict = {}
    tables = _tables(con)
    if not tables:
        return telemetry

    # Embeddings live in ``memory_embeddings`` keyed by memory id, but that is
    # only the working-memory store and the *fallback* for episodic rows: with
    # sqlite-vec available the engine writes episodic vectors to ``vec_episodes``
    # and skips ``memory_embeddings`` entirely. A vec0 row count needs the
    # extension loaded, so a healthy store would otherwise read as 0/N (or as
    # partial when a few stale fallback rows remain) and raise a false alarm.
    vec_ready = load_sqlite_vec(con, tables)
    coverage: dict = {}
    if "memory_embeddings" in tables:
        for table in ("working_memory", "episodic_memory"):
            if table not in tables:
                continue
            if table == "episodic_memory" and "vec_episodes" in tables:
                continue  # counted from vec_episodes below, when readable
            embeddable = (
                "WHERE content IS NOT NULL AND length(content) > 0"
                if _has_column(con, table, "content")
                else ""
            )
            join_filter = (
                "WHERE t.content IS NOT NULL AND length(t.content) > 0"
                if _has_column(con, table, "content")
                else ""
            )
            total = _count(con, f"SELECT COUNT(*) FROM {table} {embeddable}")
            if not total:
                continue
            covered = (
                _count(
                    con,
                    f"SELECT COUNT(DISTINCT t.id) FROM {table} AS t "
                    f"JOIN memory_embeddings AS me ON me.memory_id = t.id {join_filter}",
                )
                or 0
            )
            coverage[table] = {
                "covered": covered,
                "total": total,
                "unembedded": max(0, total - covered),
            }
    if vec_ready and "episodic_memory" in tables and "vec_episodes" in tables:
        ep_has_content = _has_column(con, "episodic_memory", "content")
        ep_where = "WHERE content IS NOT NULL AND length(content) > 0" if ep_has_content else ""
        ep_join_where = (
            "WHERE em.content IS NOT NULL AND length(em.content) > 0" if ep_has_content else ""
        )
        ep_total = _count(con, f"SELECT COUNT(*) FROM episodic_memory {ep_where}")
        ep_covered = _count(
            con,
            "SELECT COUNT(*) FROM episodic_memory AS em "
            f"JOIN vec_episodes AS ve ON ve.rowid = em.rowid {ep_join_where}",
        )
        if ep_total and ep_covered is not None:
            orphans = _count(
                con,
                "SELECT COUNT(*) FROM vec_episodes AS ve "
                "LEFT JOIN episodic_memory AS em ON em.rowid = ve.rowid "
                "WHERE em.rowid IS NULL",
            )
            coverage["episodic_memory"] = {
                "covered": ep_covered,
                "total": ep_total,
                "unembedded": max(0, ep_total - ep_covered),
                "orphans": orphans or 0,
            }
            if orphans:
                telemetry["vec_episodes_orphans"] = orphans
    if coverage:
        telemetry["embedding_coverage"] = coverage

    if "memory_embeddings" in tables:
        owners = [table for table in ("working_memory", "episodic_memory") if table in tables]
        if owners:
            clauses = " AND ".join(
                f"NOT EXISTS (SELECT 1 FROM {table} AS live "
                "WHERE live.id = memory_embeddings.memory_id)"
                for table in owners
            )
            orphans = _count(con, f"SELECT COUNT(*) FROM memory_embeddings WHERE {clauses}")
            if orphans:
                telemetry["orphan_memory_embeddings"] = orphans

    # Gists are derived summaries keyed by memory_id, exactly as upstream
    # mnemosyne/diagnose.py (v3.15.1) counts them: the owner set is
    # working_memory, memories and episodic_memory (live_ids), and a gist is
    # orphaned when its memory_id is in none of them. A gist with a NULL
    # memory_id has no owner to lose, so it is never counted.
    if "gists" in tables:
        gist_owners = [
            table for table in ("working_memory", "memories", "episodic_memory") if table in tables
        ]
        if gist_owners:
            clauses = " AND ".join(
                f"NOT EXISTS (SELECT 1 FROM {table} AS live WHERE live.id = gists.memory_id)"
                for table in gist_owners
            )
            orphans = _count(
                con,
                f"SELECT COUNT(*) FROM gists WHERE memory_id IS NOT NULL AND {clauses}",
            )
            if orphans:
                telemetry["gists_orphan_memory_id"] = orphans

    if vec_ready and "vec_working" in tables and "working_memory" in tables:
        orphan_vec = _count(
            con,
            "SELECT COUNT(*) FROM vec_working AS vw "
            "LEFT JOIN working_memory AS wm ON wm.rowid = vw.rowid "
            "WHERE wm.rowid IS NULL",
        )
        if orphan_vec:
            telemetry["vec_working_orphans"] = orphan_vec
        if "memory_embeddings" in tables:
            missing = _count(
                con,
                "SELECT COUNT(*) FROM working_memory AS wm "
                "JOIN memory_embeddings AS me ON me.memory_id = wm.id "
                "LEFT JOIN vec_working AS vw ON vw.rowid = wm.rowid "
                "WHERE vw.rowid IS NULL",
            )
            if missing:
                telemetry["vec_working_missing"] = missing

    if "memory_embeddings" in tables:
        mismatch = _embedding_model_mismatch(con, _db_file(con))
        if mismatch:
            telemetry["embedding_model_mismatch"] = mismatch

    if "working_memory" in tables and _has_column(con, "working_memory", "consolidated_at"):
        with contextlib.suppress(sqlite3.Error):
            telemetry["unconsolidated"] = con.execute(
                "SELECT COUNT(*) FROM working_memory WHERE consolidated_at IS NULL"
            ).fetchone()[0]

    if "episodic_memory" in tables and all(
        _has_column(con, "episodic_memory", column) for column in ("source", "metadata_json")
    ):
        try:
            rows = con.execute(
                "SELECT metadata_json FROM episodic_memory WHERE source = 'sleep_consolidation'"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        unverified = 0
        for (payload,) in rows:
            try:
                metadata = json.loads(payload or "{}")
            except (TypeError, ValueError):
                continue  # unparsable metadata cannot claim verification
            if isinstance(metadata, dict) and metadata.get("verified") is False:
                unverified += 1
        telemetry["unverified_sleep_summaries"] = unverified
    return telemetry


def file_stats(db: Path, timeout: float = 30) -> dict:
    """Read-only database facts. Never creates sidecars (URI mode=ro)."""
    stats: dict = {"db": str(db), "size_bytes": db.stat().st_size}
    wal = db.with_name(db.name + "-wal")
    stats["wal_bytes"] = wal.stat().st_size if wal.exists() else 0
    con = connect_readonly(db, timeout=timeout)
    try:
        page_count = con.execute("PRAGMA page_count").fetchone()[0]
        freelist = con.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = con.execute("PRAGMA page_size").fetchone()[0]
        journal = con.execute("PRAGMA journal_mode").fetchone()[0]
        telemetry = memory_telemetry(con)
    finally:
        con.close()
    stats.update(
        page_count=page_count,
        freelist_count=freelist,
        page_size=page_size,
        journal_mode=journal,
        freelist_ratio=(freelist / page_count) if page_count else 0.0,
        telemetry=telemetry,
    )
    return stats


def telemetry_summary(telemetry: dict) -> str:
    """Compact ``key=value`` suffix for the one-line report; empty when unknown."""
    parts = []
    for table, label in (("working_memory", "working"), ("episodic_memory", "episodic")):
        entry = (telemetry.get("embedding_coverage") or {}).get(table)
        if entry:
            parts.append(
                f"{label}-embeddings={entry['covered']}/{entry['total']}"
                f"({entry['covered'] / entry['total']:.0%})"
            )
            if entry.get("unembedded"):
                parts.append(f"{label}-unembedded={entry['unembedded']}")
    for key, label in ORPHAN_LABELS:
        value = telemetry.get(key)
        if value:
            parts.append(f"{label}={value}")
    mismatch = telemetry.get("embedding_model_mismatch")
    if mismatch:
        parts.append(
            f"embedding-model-mismatch={mismatch['mismatched']}/{mismatch['total']}"
            f"({mismatch['majority_model']})"
        )
    if "unconsolidated" in telemetry:
        parts.append(f"unconsolidated={telemetry['unconsolidated']}")
    if "unverified_sleep_summaries" in telemetry:
        parts.append(f"unverified-sleep={telemetry['unverified_sleep_summaries']}")
    return " ".join(parts)


def coverage_problem(telemetry: dict) -> str | None:
    """Partial embedding coverage is fixable drift; no vectors at all is a config."""
    for table, entry in (telemetry.get("embedding_coverage") or {}).items():
        covered, total = entry["covered"], entry["total"]
        if (
            covered
            and total >= EMBEDDING_COVERAGE_MIN_ROWS
            and covered / total < embedding_coverage_warn()
        ):
            return (
                f"{table} embeddings cover {covered}/{total} rows "
                f"({covered / total:.0%}), {entry['unembedded']} unembedded "
                "— vector recall misses the rest"
            )
    return None


def telemetry_problems(telemetry: dict) -> list[str]:
    """Every content-level problem the daily job should print. Counts only."""
    problems = []
    coverage_issue = coverage_problem(telemetry)
    if coverage_issue:
        problems.append(coverage_issue)
    mismatch = telemetry.get("embedding_model_mismatch")
    if mismatch:
        problems.append(
            f"{mismatch['mismatched']}/{mismatch['total']} stored embeddings use a model other "
            f"than the active '{mismatch['active_model']}' "
            f"(majority '{mismatch['majority_model']}') — run `mnemosyne reindex`"
        )
    for key, label in ORPHAN_LABELS:
        value = telemetry.get(key)
        if value:
            problems.append(
                f"{value} orphan {label} row(s) — run `mnemosyne-maintain.py sweep-orphans --dry-run`"
            )
    return problems


def engine_cmd(home: Path, *, windows: bool | None = None) -> list[str] | None:
    """Locate the engine CLI without importing it into this process.

    Order matters: an explicit override, then PATH, then the interpreter's own
    venv, then the venv Hermes itself lives in, then a bounded search of common
    virtualenv layouts. The engine is deliberately resolved as a binary: the
    maintenance script must keep working when the engine cannot be imported by
    whichever Python the scheduler happens to run it with. Windows installs the
    console script as ``mnemosyne.exe`` under ``Scripts/``; POSIX uses
    ``mnemosyne`` under ``bin/``.
    """
    explicit = os.environ.get("MNEMOSYNE_CLI")
    if explicit and Path(explicit).is_file():
        return [explicit]

    windows = os.name == "nt" if windows is None else windows
    names = ("mnemosyne.exe", "mnemosyne") if windows else ("mnemosyne",)
    script_dirs = ("Scripts", "bin") if windows else ("bin",)

    candidates: list[Path] = []
    which = shutil.which("mnemosyne")
    if which:
        candidates.append(Path(which))
    for name in names:
        candidates.append(Path(sys.executable).parent / name)
    hermes = shutil.which("hermes")
    if hermes:
        hermes_parent = Path(os.path.realpath(hermes)).parent
        candidates.extend(hermes_parent / name for name in names)
    for base in (
        Path.home() / "mnemosyne-venv",
        Path.home() / ".venvs" / "*",
        home.parent / "*venv*",
        home / "*venv*",
    ):
        for script_dir in script_dirs:
            for name in names:
                candidates.extend(
                    Path(path) for path in sorted(glob.glob(str(base / script_dir / name)))
                )

    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return [str(path)]
    return None


def run_engine(home: Path, args: list[str], db: Path) -> tuple[int, str]:
    """Run an engine CLI command against exactly one database, or refuse.

    The engine CLI resolves its target from ``MNEMOSYNE_DATA_DIR`` as
    ``<data_dir>/mnemosyne.db`` and ignores ``MNEMOSYNE_DB_PATH``. Two guards
    follow from that, and both exist because the failure they prevent is silent:

    * a database not named ``mnemosyne.db`` cannot be targeted by the CLI at all;
    * if ``<dir>/mnemosyne.db`` does not exist, the CLI will *create* an empty one
      and report success — consolidating nothing while looking healthy.
    """
    cmd = engine_cmd(home)
    if cmd is None:
        return 127, "engine CLI (mnemosyne) not found on PATH or next to this interpreter"
    if db.name != "mnemosyne.db":
        return 78, (
            f"engine CLI can only target a database named 'mnemosyne.db' (resolved '{db.name}'); "
            "use the standard layout or run the engine yourself"
        )
    if not db.exists():
        return 78, f"no database at {db}; refusing to let the engine create an empty one"
    env = dict(os.environ)
    # Pin the data directory so the CLI cannot fall back to its own default and
    # operate on a different (or brand new) database.
    env["MNEMOSYNE_DATA_DIR"] = str(db.parent)
    env["MNEMOSYNE_DB_PATH"] = str(db)
    proc = subprocess.run(
        cmd + args,
        capture_output=True,
        text=True,
        env=env,
        timeout=1800,
        check=False,
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def unique_path(target: Path) -> Path:
    """Never overwrite an existing snapshot.

    Snapshot names carry whole seconds, and a fast host can produce several in
    the same second (a test loop, or two jobs firing together). Overwriting would
    silently destroy the older backup the caller was relying on.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    for index in range(1, 1000):
        candidate = (
            target if index == 1 else target.with_name(f"{target.stem}-{index}{target.suffix}")
        )
        try:
            # exists()+return had a TOCTOU race: concurrent backup and
            # compaction could both select and overwrite the same snapshot.
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        else:
            _owner_only(fd)
            os.close(fd)
            return candidate
    raise FileExistsError(f"no free snapshot name near {target}")


def _owner_only(fd: int) -> None:
    """Best-effort 0600 on a freshly created file descriptor.

    The creation modes already ask for 0600; this only removes the effect of a
    permissive umask. Windows has no POSIX mode bits, so the call is optional.
    """
    with contextlib.suppress(AttributeError, OSError):
        os.fchmod(fd, 0o600)


def _unlink_snapshot_sidecars(path: Path) -> None:
    """Remove the transient SQLite sidecars of a snapshot we own."""
    for suffix in ("-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def _busy_deadline(deadline: float):
    """Progress callback that ends SQLite's unbounded backup retry at ``deadline``.

    ``Connection.backup`` loops on ``SQLITE_BUSY``/``SQLITE_LOCKED`` forever: the
    source connection's busy timeout does not apply to backup steps, and the
    callback's return value is ignored. Raising is the only lever, so a source
    still locked at the deadline raises the same error a busy connect would.
    Any other status is progress and returns silently.
    """

    def progress(status: int, remaining: int, total: int) -> None:
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() >= deadline:
            raise sqlite3.OperationalError("database is locked")

    return progress


def snapshot(
    db: Path,
    dest: Path,
    *,
    timeout: float = 30,
    deadline: float | None = None,
) -> tuple[bool, str]:
    """Self-contained, verified copy of ``db`` at ``dest``.

    The copy inherits WAL mode from page 1; flattening it to ``DELETE`` makes
    the file usable on its own, which matters because a renamed ``.db`` without
    its ``-wal`` is a silently truncated snapshot.

    A locked source is retried by SQLite itself until ``deadline`` (default:
    ``timeout`` seconds from now), then raises ``OperationalError``. Without the
    deadline bound the retry never ends, however small the connect timeout is.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    busy_deadline = time.monotonic() + timeout if deadline is None else deadline
    # The first backup step can sit in the source's busy handler for the whole
    # connect timeout before it ever reports SQLITE_BUSY, so that timeout must
    # fit inside the deadline too. Otherwise busy_wait=0 still waits 30s.
    connect_timeout = min(timeout, max(0.0, busy_deadline - time.monotonic()))
    try:
        src = connect_readonly(db, timeout=connect_timeout)
        try:
            dst = sqlite3.connect(dest)
            try:
                src.backup(
                    dst,
                    progress=_busy_deadline(busy_deadline),
                    sleep=BACKUP_RETRY_SLEEP,
                )
                dst.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst.close()
        finally:
            src.close()
        check = sqlite3.connect(ro_uri(dest), uri=True)
        try:
            return integrity(check, full=True)
        finally:
            check.close()
    finally:
        # A failed or interrupted copy can leave a WAL behind; a later attempt
        # opening the same name must never inherit it.
        _unlink_snapshot_sidecars(dest)


def _reserve_partial(final: Path) -> Path:
    """Exclusive, randomized, same-directory temp file for one snapshot attempt.

    ``mkstemp`` opens with ``O_CREAT | O_EXCL`` under a name no other run can
    predict, so a retry never reuses a name and this process never touches
    another run's file. The same directory keeps the final rename atomic.
    """
    fd, name = tempfile.mkstemp(prefix=f".{final.name}.", suffix=".partial", dir=final.parent)
    try:
        _owner_only(fd)
    finally:
        os.close(fd)
    return Path(name)


def _discard_partial(partial: Path) -> None:
    """Remove the temp snapshot this run created, and nothing else."""
    _unlink_snapshot_sidecars(partial)
    partial.unlink(missing_ok=True)


def _drop_reservation(final: Path) -> None:
    """Remove ``final`` only while it is still our empty reservation.

    The name was reserved with ``O_EXCL`` before the snapshot was written; a
    file that now has content is not ours to delete. Sidecars next to it are
    never touched: this tool creates none there.
    """
    try:
        if final.is_file() and not final.is_symlink() and final.stat().st_size == 0:
            final.unlink()
    except OSError:
        pass


def write_snapshot(
    db: Path,
    final: Path,
    *,
    busy_wait: float = 0.0,
    timeout: float = 30,
) -> tuple[bool, str]:
    """Write a verified snapshot to a reserved ``final`` path, atomically.

    ``final`` must come from :func:`unique_path`: the empty file it creates is
    an ``O_EXCL`` reservation that stops concurrent runs from choosing the
    same name. Each attempt writes to its own randomized temp file (mode 0600)
    and is renamed over the reservation only after its full integrity check
    passed, so an interrupted run never leaves a truncated file under a real
    backup name and never reuses another run's temp name.

    A writer holding the database keeps the SQLite backup step busy; the retry
    is bounded by ``busy_wait`` seconds, after which the error is re-raised.
    Any other error is re-raised at once: whether that is a skip or a failure
    is the caller's decision.
    """
    deadline = time.monotonic() + max(0.0, busy_wait)
    delay = 1.0
    finished = False
    partial: Path | None = None
    try:
        while True:
            partial = _reserve_partial(final)
            try:
                ok, result = snapshot(db, partial, timeout=timeout, deadline=deadline)
            except sqlite3.OperationalError as exc:
                _discard_partial(partial)
                partial = None
                if not is_lock_error(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
                delay = min(delay * 2, 5.0)
                continue
            if not ok:
                return False, result
            partial.replace(final)
            finished = True
            partial = None
            return True, result
    finally:
        if partial is not None:
            _discard_partial(partial)
        if not finished:
            _drop_reservation(final)


def cmd_backup(args) -> int:
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        if args.verbose:
            say(f"backup: no database at {db}; nothing to do")
        return 0
    target_dir = backup_dir(args.backup_dir, hermes_home(args.hermes_home))
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    label = f"-{args.label}" if args.label else ""
    final = unique_path(target_dir / f"{BACKUP_PREFIX}{stamp}{label}.db")
    ok, result = write_snapshot(db, final)
    if not ok:
        warn(f"backup FAILED: snapshot integrity check returned {result}")
        return 1
    pruned = _prune(target_dir, args.keep) if not args.no_prune else []
    if args.verbose:
        say(
            f"backup: {final} ({final.stat().st_size} bytes)"
            + (f"; pruned {len(pruned)}" if pruned else "")
        )
    return 0


def _is_complete_snapshot(path: Path) -> bool:
    """True only for a regular, self-contained SQLite file this tool finished.

    Retention deletes files, so the test is deliberately conservative: a
    false positive destroys a real backup, a false negative only keeps a
    stray. Rejected, and therefore never deleted: a symlink (unlinking it is
    not the same as deleting the file it names), an empty reservation left by
    an interrupted ``unique_path``, a header without any page behind it, and
    a database with a hot ``-wal`` or ``-journal`` (its .db alone is not the
    snapshot).
    """
    try:
        if path.is_symlink() or not path.is_file():
            return False
        size = path.stat().st_size
        if size < MIN_SQLITE_PAGE_BYTES:
            return False
        for suffix in HOT_SIDECARS:
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists() and sidecar.stat().st_size > 0:
                return False
        with path.open("rb") as handle:
            header = handle.read(SQLITE_HEADER_BYTES)
    except OSError:
        return False
    if len(header) < SQLITE_HEADER_BYTES or not header.startswith(SQLITE_HEADER):
        return False
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:  # 65536 does not fit in two bytes; 1 is its encoding
        page_size = 65536
    if page_size < MIN_SQLITE_PAGE_BYTES or page_size & (page_size - 1):
        return False
    # SQLite only trusts the in-header page count when the change counter
    # (offset 24) matches the version-valid-for number (offset 92); a file
    # copied mid-write may carry neither. A truncated copy keeps the original
    # header, so it declares more pages than it actually has: requiring the
    # real length to match the declared count is what rejects it. A file that
    # fails this is left alone, never deleted.
    page_count = int.from_bytes(header[28:32], "big")
    if page_count == 0 or header[24:28] != header[92:96]:
        return False
    return size == page_count * page_size


def _prune(target_dir: Path, keep: int) -> list[Path]:
    """Delete only snapshots this tool wrote, newest ``keep`` retained."""
    if keep <= 0:
        return []

    def mtime(path: Path) -> float:
        # A concurrent run may prune between the filter and the sort; a
        # vanished file must not turn a successful backup into a failure.
        try:
            return path.stat().st_mtime
        except OSError:
            return float("-inf")

    owned = sorted(
        (p for p in target_dir.glob(f"{BACKUP_PREFIX}*.db") if _is_complete_snapshot(p)),
        key=mtime,
        reverse=True,
    )
    removed = []
    for path in owned[keep:]:
        # Re-check: the file may have been swapped or gained a sidecar since
        # the listing. Skipping an unproven file keeps one more than asked;
        # deleting it could destroy the only copy.
        if not _is_complete_snapshot(path):
            continue
        path.unlink(missing_ok=True)
        removed.append(path)
    return removed


def cmd_verify(args) -> int:
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        warn(f"verify FAILED: no database at {db}")
        return 1
    con = connect_readonly(db)
    try:
        ok, result = integrity(con, full=args.full)
    finally:
        con.close()
    stats = file_stats(db)
    telemetry = stats["telemetry"]
    fatal = not ok
    problems = []
    if not ok:
        problems.append(f"integrity check returned {result}")
    if stats["freelist_ratio"] > FREELIST_WARN_THRESHOLD:
        problems.append(
            f"freelist {stats['freelist_ratio']:.1%} of {stats['page_count']} pages — run `compact`"
        )
    if stats["wal_bytes"] > WAL_WARN_BYTES:
        problems.append(f"WAL is {stats['wal_bytes'] / 1024**2:.0f} MiB — checkpoint it")
    problems.extend(telemetry_problems(telemetry))
    orphan_count = sum(int(telemetry.get(key) or 0) for key, _ in ORPHAN_LABELS)
    if args.fail_on_orphans and orphan_count:
        problems.append(
            f"{orphan_count} orphan row(s) total — run `mnemosyne-maintain.py sweep-orphans`"
        )
        fatal = True
    if telemetry.get("embedding_model_mismatch"):
        # A majority of stored vectors were built by another model: every recall
        # is scoring apples against oranges, so this one fails the run.
        fatal = True
    gap_error = embedding_gap_error()
    if gap_error is not None:
        for table, entry in (telemetry.get("embedding_coverage") or {}).items():
            if entry["unembedded"] >= gap_error:
                problems.append(
                    f"{table} has {entry['unembedded']} unembedded rows "
                    f"(>= MNEMOSYNE_EMBEDDING_GAP_ERROR={gap_error})"
                )
                fatal = True
                break
    if args.json:
        say(
            json.dumps(
                {
                    **stats,
                    "integrity": result,
                    "problems": problems,
                },
                indent=2,
            )
        )
    elif problems:
        for problem in problems:
            say(f"verify: {problem}")
    elif args.verbose:
        say(
            f"verify: ok — {stats['size_bytes'] / 1024**2:.1f} MiB, "
            f"freelist {stats['freelist_ratio']:.1%}, WAL {stats['wal_bytes'] / 1024**2:.1f} MiB"
        )
    return 1 if fatal else 0


def cmd_consolidate(args) -> int:
    """Engine consolidation: working -> episodic -> BEAM tiers.

    The engine CLI runs database-wide, which is what a scheduled job needs. The
    Hermes wrapper is session-scoped, so it is only a fallback and must be told
    ``--all-sessions`` explicitly.
    """
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        if args.verbose:
            say(f"consolidate: no database at {db}; nothing to do")
        return 0
    if db.name != "mnemosyne.db":
        say(
            f"consolidate: skipped — engine tooling only targets a database named 'mnemosyne.db' "
            f"(resolved '{db.name}')"
        )
        return 0
    cmd = engine_cmd(hermes_home(args.hermes_home))
    if cmd is not None:
        rc, output = run_engine(hermes_home(args.hermes_home), ["sleep", "--all-sessions"], db)
    else:
        hermes = shutil.which("hermes")
        if not hermes:
            say("consolidate: skipped, neither the engine CLI nor hermes was found on PATH")
            return 0
        proc = subprocess.run(
            [hermes, "mnemosyne", "sleep", "--all-sessions"],
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        rc, output = proc.returncode, (proc.stdout + proc.stderr).strip()
    if rc in (78, 127):
        # Reachability problem, not a memory problem: report it in the delivered
        # output but do not page every night for it.
        say(f"consolidate: skipped — {output}")
        return 0
    if rc != 0:
        warn("consolidate FAILED:")
        warn("\n".join(output.splitlines()[-8:]))
        return 1
    if args.verbose and output:
        say(f"consolidate: {output.splitlines()[-1]}")
    return 0


def cmd_hygiene(args) -> int:
    """Noise audit only. Never call ``hygiene clean`` from a scheduled job."""
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        if args.verbose:
            say(f"hygiene: no database at {db}; nothing to do")
        return 0
    rc, output = run_engine(hermes_home(args.hermes_home), ["hygiene", "audit", "--json"], db)
    if rc in (78, 127):
        say(f"hygiene: skipped — {output}")
        return 0
    if rc != 0:
        warn("hygiene FAILED:")
        warn("\n".join(output.splitlines()[-8:]))
        return 1
    candidates = _hygiene_count(output)
    if candidates is None:
        if args.verbose:
            say("hygiene: audit ran, summary not parsable")
        return 0
    if candidates > 0 or args.verbose:
        say(f"hygiene: {candidates} noise candidate(s) — review with `mnemosyne hygiene audit`")
    return 0


def _hygiene_count(output: str) -> int | None:
    """Pull a candidate count out of JSON, falling back to the text line."""
    try:
        payload = json.loads(output)
    except Exception:
        for line in output.splitlines():
            if "noise candidate" in line:
                for token in line.replace(",", " ").split():
                    if token.isdigit():
                        return int(token)
        return None
    for key in ("candidates", "total_candidates", "noise_candidates", "count"):
        value = payload.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, list):
            return len(value)
        if isinstance(value, dict):
            for inner in value.values():
                if isinstance(inner, int):
                    return inner
    return None


def cmd_compact(args) -> int:
    """VACUUM only above the freelist threshold, with a verified checkpoint."""
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        warn(f"compact FAILED: no database at {db}")
        return 1
    # A writer can hold an exclusive lock that even a read-only connection
    # cannot pass. Probe without a busy timeout: a locked database is a
    # documented skip, not a 30-second wait followed by a failure. Nothing has
    # been written yet (no checkpoint), so skipping here is safe.
    try:
        stats = file_stats(db, timeout=0)
    except sqlite3.OperationalError as exc:
        if is_lock_error(exc):
            say("compact: skipped, database busy (a writer held it); will retry next run")
            return 0
        raise
    ratio = stats["freelist_ratio"]
    if ratio < args.threshold and not args.force:
        if args.verbose:
            say(f"compact: skipped, freelist {ratio:.1%} below {args.threshold:.0%}")
        return 0

    free_bytes = shutil.disk_usage(db.parent).free
    needed = stats["size_bytes"] * 2
    if free_bytes < needed:
        say(
            f"compact: skipped, needs ~{needed / 1024**2:.0f} MiB free, {free_bytes / 1024**2:.0f} MiB available"
        )
        return 0

    # 1. Verified checkpoint before touching the live file.
    checkpoint = Path(args.backup_dir or backup_dir(None, hermes_home(args.hermes_home)))
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    snapshot_path = unique_path(checkpoint / f"{BACKUP_PREFIX}{stamp}-precompact.db")
    try:
        ok, result = write_snapshot(
            db,
            snapshot_path,
            busy_wait=CHECKPOINT_BUSY_WAIT,
            timeout=CHECKPOINT_BUSY_TIMEOUT,
        )
    except sqlite3.OperationalError as exc:
        if is_lock_error(exc):
            say("compact: skipped, database busy (a writer held it); will retry next run")
            return 0
        warn(f"compact ABORTED: checkpoint failed ({exc})")
        return 1
    except Exception as exc:
        warn(f"compact ABORTED: checkpoint failed ({exc})")
        return 1
    if not ok:
        warn(f"compact ABORTED: checkpoint failed integrity ({result})")
        return 1

    # 2. VACUUM. It needs an exclusive moment; a busy live DB fails cleanly and
    #    the next scheduled run picks it up. That is a skip, not an error.
    try:
        con = sqlite3.connect(db, timeout=30, isolation_level=None)
        try:
            con.execute("PRAGMA busy_timeout=30000")
            con.execute("VACUUM")
            ok, result = integrity(con, full=True)
        finally:
            con.close()
    except sqlite3.OperationalError as exc:
        if is_lock_error(exc):
            say("compact: skipped, database busy (a writer held it); will retry next run")
            return 0
        warn(f"compact FAILED: {exc}")
        return 1
    if not ok:
        warn(f"compact FAILED: integrity after VACUUM returned {result} — restore {snapshot_path}")
        return 1
    after = file_stats(db)
    say(
        f"compact: {stats['size_bytes'] / 1024**2:.1f} MiB -> {after['size_bytes'] / 1024**2:.1f} MiB, "
        f"freelist {ratio:.1%} -> {after['freelist_ratio']:.1%}; checkpoint {snapshot_path.name}"
    )
    if not args.no_prune:
        _prune(checkpoint, args.keep)
    return 0


def orphan_counts(
    con: sqlite3.Connection,
    tables: set[str] | None = None,
    *,
    strict: bool = False,
) -> dict[str, int]:
    """Count vector rows whose memory row no longer exists (read-only).

    Best effort by default (telemetry must not crash a report). ``strict`` is
    for the sweep path: there, a failed read must surface instead of shrinking
    the counts to "clean".
    """
    tables = _tables(con) if tables is None else tables
    count = _count_strict if strict else _count
    counts: dict[str, int] = {}
    if "memory_embeddings" in tables:
        owners = [table for table in ("working_memory", "episodic_memory") if table in tables]
        if owners:
            clauses = " AND ".join(
                f"NOT EXISTS (SELECT 1 FROM {table} AS live "
                "WHERE live.id = memory_embeddings.memory_id)"
                for table in owners
            )
            value = count(con, f"SELECT COUNT(*) FROM memory_embeddings WHERE {clauses}")
            if value:
                counts["memory_embeddings"] = value
    if "gists" in tables:
        gist_owners = [
            table for table in ("working_memory", "memories", "episodic_memory") if table in tables
        ]
        if gist_owners:
            clauses = " AND ".join(
                f"NOT EXISTS (SELECT 1 FROM {table} AS live WHERE live.id = gists.memory_id)"
                for table in gist_owners
            )
            value = count(
                con,
                f"SELECT COUNT(*) FROM gists WHERE memory_id IS NOT NULL AND {clauses}",
            )
            if value:
                counts["gists"] = value
    if load_sqlite_vec(con, tables):
        for table, owner in ORPHAN_SWEEP_TABLES:
            if table not in tables or owner not in tables:
                continue
            rowids = _orphan_rowids(con, table, owner, strict=strict)
            if rowids:
                counts[table] = len(rowids)
    return counts


def _orphan_rowids(
    con: sqlite3.Connection, table: str, owner: str, *, strict: bool = False
) -> list[int]:
    """Rowids in ``table`` with no matching ``owner.rowid``.

    Best effort by default; ``strict`` lets the sweep path tell an unreadable
    table from one with no orphans.
    """
    sql = (
        f"SELECT v.rowid FROM {table} AS v "
        f"LEFT JOIN {owner} AS o ON o.rowid = v.rowid "
        "WHERE o.rowid IS NULL"
    )
    if strict:
        return [int(row[0]) for row in con.execute(sql)]
    try:
        return [int(row[0]) for row in con.execute(sql)]
    except sqlite3.Error:
        return []


def _delete_orphans(con: sqlite3.Connection, tables: set[str] | None = None) -> dict[str, int]:
    """Delete orphan rows only. Caller owns the transaction."""
    deleted: dict[str, int] = {}
    tables = _tables(con) if tables is None else tables
    owners = [table for table in ("working_memory", "episodic_memory") if table in tables]
    if "memory_embeddings" in tables and owners:
        clauses = " AND ".join(
            f"NOT EXISTS (SELECT 1 FROM {table} AS live "
            "WHERE live.id = memory_embeddings.memory_id)"
            for table in owners
        )
        removed = con.execute(f"DELETE FROM memory_embeddings WHERE {clauses}").rowcount
        if removed:
            deleted["memory_embeddings"] = removed
    # Gists: same owner set as upstream mnemosyne/diagnose.py live_ids
    # (working_memory, memories, episodic_memory). Delete only gists whose
    # memory_id is set and matches no live row; NULL-memory_id gists survive.
    if "gists" in tables:
        gist_owners = [
            table for table in ("working_memory", "memories", "episodic_memory") if table in tables
        ]
        if gist_owners:
            clauses = " AND ".join(
                f"NOT EXISTS (SELECT 1 FROM {table} AS live WHERE live.id = gists.memory_id)"
                for table in gist_owners
            )
            removed = con.execute(
                f"DELETE FROM gists WHERE memory_id IS NOT NULL AND {clauses}"
            ).rowcount
            if removed:
                deleted["gists"] = removed
    if load_sqlite_vec(con, tables):
        for table, owner in ORPHAN_SWEEP_TABLES:
            if table not in tables or owner not in tables:
                continue
            # vec0 deletes by rowid; the list is bounded by the orphan count.
            # Strict: this runs inside the delete transaction, where a failed
            # read must roll back instead of looking like "nothing to do".
            rowids = _orphan_rowids(con, table, owner, strict=True)
            for rowid in rowids:
                con.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))
            if rowids:
                deleted[table] = len(rowids)
    return deleted


def _counts_line(counts: dict[str, int]) -> str:
    return " ".join(f"{key}={value}" for key, value in sorted(counts.items()))


def _unreadable_vec_tables(con: sqlite3.Connection, tables: set[str] | None = None) -> list[str]:
    """Return vec0 tables present in the store when sqlite-vec cannot load."""
    tables = _tables(con) if tables is None else tables
    present = sorted(
        table for table, owner in ORPHAN_SWEEP_TABLES if table in tables and owner in tables
    )
    if not present or load_sqlite_vec(con, tables):
        return []
    return present


def _sweep_busy(args, db: Path, counts: dict[str, int] | None = None) -> int:
    """A held database is a documented skip, not a failure (exit 0)."""
    if args.json:
        payload: dict = {"db": str(db), "skipped": "busy"}
        if counts is not None:
            payload["orphans"] = counts
        say(json.dumps(payload, indent=2))
    else:
        say("sweep-orphans: skipped, database busy (a writer held it); will retry next run")
    return 0


def _sweep_failed(args, db: Path, message: str) -> int:
    """A real failure: stderr for humans, a JSON error for --json callers."""
    warn(f"sweep-orphans FAILED: {message}")
    if args.json:
        say(json.dumps({"db": str(db), "error": message}, indent=2))
    return 1


def cmd_sweep_orphans(args) -> int:
    """Delete embeddings and gists that point at a memory row which no longer exists.

    Orphan rows are pure waste: they slow vec0 scans and can surface as recall
    hits for a memory the user already deleted. Deletion is idempotent, scoped
    to rows with no owner, and skipped (not failed) when a writer holds the DB.
    When vec0 tables exist but ``sqlite_vec`` cannot load in this interpreter,
    fail loudly instead of pretending those tables are clean.
    """
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        warn(f"sweep-orphans FAILED: no database at {db}")
        return 1
    try:
        # A short probe: a write lock that blocks even a read cannot be waited
        # out usefully here, and nothing has been written yet. Busy is a skip.
        con = connect_readonly(db, timeout=0)
    except sqlite3.Error as exc:
        if isinstance(exc, sqlite3.OperationalError) and is_lock_error(exc):
            return _sweep_busy(args, db)
        return _sweep_failed(args, db, str(exc))
    tables: set[str] = set()
    counts: dict[str, int] = {}
    skipped_vec: list[str] = []
    try:
        try:
            # One read transaction: the schema probe, the counts and the vec
            # check must see the same snapshot, or a migration in between
            # turns "table vanished" into a silently clean report.
            con.execute("BEGIN")
            # Strict on purpose: ``_tables`` answers an empty set for a
            # schema it could not read, which made an exclusively locked
            # store look clean. "No tables" and "unreadable" differ.
            tables = _tables_strict(con)
            counts = orphan_counts(con, tables, strict=True)
            skipped_vec = _unreadable_vec_tables(con, tables)
            con.execute("COMMIT")
        except sqlite3.Error as exc:
            if isinstance(exc, sqlite3.OperationalError) and is_lock_error(exc):
                return _sweep_busy(args, db)
            return _sweep_failed(args, db, str(exc))
    finally:
        con.close()
    if skipped_vec and not os.environ.get("MNEMOSYNE_SWEEP_REEXEC"):
        # A vec0 store cannot be inspected without sqlite-vec. The maintain
        # wrappers run under whatever interpreter Hermes chose, which often
        # lacks the extension; re-exec once under the engine's own python so
        # a scheduled sweep does not fail every week on vec tables that are
        # in fact clean. The env marker stops a re-exec loop.
        interpreter = engine_python(hermes_home(args.hermes_home))
        if interpreter and os.path.abspath(interpreter) != os.path.abspath(sys.executable):
            env = dict(os.environ)
            env["MNEMOSYNE_SWEEP_REEXEC"] = "1"
            os.execve(interpreter, [interpreter, *sys.argv], env)
    deleted: dict[str, int] = {}
    if counts and not args.dry_run:
        try:
            con = sqlite3.connect(db, timeout=30, isolation_level=None)
            try:
                con.execute("PRAGMA busy_timeout=30000")
                con.execute("BEGIN IMMEDIATE")
                # Fresh schema inside the transaction: the read above may be
                # stale if the engine migrated meanwhile, and a failed read
                # here must surface instead of looking like "no tables".
                deleted = _delete_orphans(con, _tables_strict(con))
                con.execute("COMMIT")
            finally:
                con.close()
        except sqlite3.Error as exc:
            if isinstance(exc, sqlite3.OperationalError) and is_lock_error(exc):
                return _sweep_busy(args, db, counts)
            return _sweep_failed(args, db, str(exc))
    if skipped_vec:
        warn(
            "sweep-orphans FAILED: cannot inspect or clean vec0 table(s) "
            f"{', '.join(skipped_vec)} without sqlite-vec; run with the engine Python interpreter"
        )
    if args.json:
        payload: dict = {
            "db": str(db),
            "dry_run": bool(args.dry_run),
            "orphans": counts,
            "deleted": deleted,
        }
        if skipped_vec:
            payload["skipped_vec_tables"] = skipped_vec
        say(json.dumps(payload, indent=2))
        return 1 if skipped_vec else 0
    if args.dry_run:
        if counts or args.verbose:
            say(f"sweep-orphans: dry-run, {_counts_line(counts) or 'no orphan rows'}")
        return 1 if skipped_vec else 0
    if deleted or args.verbose:
        say(f"sweep-orphans: deleted {_counts_line(deleted) or 'no orphan rows'}")
    return 1 if skipped_vec else 0


# Runs inside the engine interpreter: the model, the DB and the vector store all
# live there. Passed as ``-c`` so no helper file has to stay importable.
BACKFILL_PROBE = r"""
import inspect, json, sys

try:
    from mnemosyne.core import beam
except Exception as exc:
    print(f"cannot import the engine ({type(exc).__name__}: {exc})", file=sys.stderr)
    raise SystemExit(78)

backfill = getattr(beam, "backfill_missing_embeddings", None)
if backfill is None:
    print(
        "the installed engine has no mnemosyne.core.beam.backfill_missing_embeddings; "
        "install a build that provides it, or run `mnemosyne reindex` instead",
        file=sys.stderr,
    )
    raise SystemExit(78)

options = json.loads(sys.argv[1])
params = inspect.signature(backfill).parameters
if options.get("include_mismatched_model") and "include_mismatched_model" not in params:
    print(
        "this engine's backfill_missing_embeddings has no include_mismatched_model option",
        file=sys.stderr,
    )
    raise SystemExit(78)
result = backfill(**{key: value for key, value in options.items() if key in params})
print(json.dumps({"result": result}, default=str))
"""


def engine_python(home: Path, *, windows: bool | None = None) -> str | None:
    """The interpreter that owns the engine, next to its console script."""
    windows = os.name == "nt" if windows is None else windows
    cmd = engine_cmd(home, windows=windows)
    if cmd is None:
        return None
    names = ("python.exe", "python3.exe", "python", "python3") if windows else ("python", "python3")
    for name in names:
        sibling = Path(cmd[0]).with_name(name)
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return str(sibling)
    return None


def _probe_payload(output: str) -> str:
    """The probe's JSON line, which is not always the last line it wrote.

    ``output`` concatenates stdout and stderr, and the engine's native
    libraries log after the payload, so position says nothing about which line
    is the result. Pick the last line that parses as a JSON object; fall back to
    the final line so a crash still shows something.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in reversed(lines):
        if not line.startswith("{"):
            continue
        try:
            json.loads(line)
        except ValueError:
            continue
        return line
    return lines[-1] if lines else ""


def cmd_backfill(args) -> int:
    """Embed rows that have no vector yet, using the engine's own model."""
    home = hermes_home(args.hermes_home)
    db = resolve_db_path(args.db_path, home)
    if not db.exists():
        warn(f"backfill FAILED: no database at {db}; run the provider once or pass --db-path")
        return 1
    interpreter = engine_python(home)
    if interpreter is None:
        warn("backfill FAILED: no engine interpreter beside the engine CLI (set MNEMOSYNE_CLI)")
        return 127
    options = {
        "db_path": str(db),
        "dry_run": bool(args.dry_run),
        "batch_size": args.batch_size,
        "include_mismatched_model": bool(args.include_mismatched_model),
    }
    env = dict(os.environ)
    # Same pinning as ``run_engine``: never let the engine resolve another store.
    env["MNEMOSYNE_DATA_DIR"] = str(db.parent)
    env["MNEMOSYNE_DB_PATH"] = str(db)
    proc = subprocess.run(
        [interpreter, "-c", BACKFILL_PROBE, json.dumps(options)],
        capture_output=True,
        text=True,
        env=env,
        timeout=3600,
        check=False,
    )
    output = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0:
        warn(f"backfill FAILED ({proc.returncode}):")
        warn("\n".join(output.splitlines()[-8:] or ["no output"]))
        return proc.returncode
    if (args.dry_run or args.verbose) and output:
        say(f"backfill: {_probe_payload(output)}")
    return 0


def cmd_report(args) -> int:
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        say(f"mnemosyne: no database at {db} (nothing stored yet)")
        return 0
    con = connect_readonly(db)
    try:
        ok, result = integrity(con)
        counts = {}
        for table in ("memories", "working_memory", "episodic_memory"):
            try:
                counts[table] = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                continue
    finally:
        con.close()
    stats = file_stats(db)
    rows = ", ".join(f"{name}={count}" for name, count in counts.items()) or "no known tables"
    summary = telemetry_summary(stats["telemetry"])
    say(
        f"mnemosyne db={db} size={stats['size_bytes'] / 1024**2:.1f}MiB "
        f"freelist={stats['freelist_ratio']:.1%} wal={stats['wal_bytes'] / 1024**2:.1f}MiB "
        f"integrity={result} rows({rows})" + (f" {summary}" if summary else "")
    )
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--db-path", help="explicit database path (default: provider resolution)")
    parser.add_argument("--hermes-home", help="Hermes home (default: $HERMES_HOME or ~/.hermes)")
    parser.add_argument(
        "--backup-dir", help="backup directory (default: $HERMES_HOME/backups/mnemosyne)"
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP,
        help=f"snapshots to retain (default {DEFAULT_KEEP})",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="print success detail too")
    # Repeat the common flags on every subcommand so both `script -v verify` and
    # `script verify -v` work. SUPPRESS keeps the top-level value from being reset.
    common = argparse.ArgumentParser(add_help=False)
    for flags, kwargs in (
        (("--db-path",), {"help": argparse.SUPPRESS}),
        (("--hermes-home",), {"help": argparse.SUPPRESS}),
        (("--backup-dir",), {"help": argparse.SUPPRESS}),
        (("--keep",), {"type": int, "help": argparse.SUPPRESS}),
        (("--verbose", "-v"), {"action": "store_true", "help": argparse.SUPPRESS}),
    ):
        common.add_argument(*flags, default=argparse.SUPPRESS, **kwargs)
    sub = parser.add_subparsers(dest="command", required=True)

    backup = sub.add_parser(
        "backup", parents=[common], help="consistent snapshot + integrity check + retention"
    )
    backup.add_argument("--label", help="suffix for the snapshot name, e.g. daily")
    backup.add_argument("--no-prune", action="store_true", help="keep every snapshot")

    verify = sub.add_parser(
        "verify", parents=[common], help="integrity and size thresholds (read-only)"
    )
    verify.add_argument(
        "--full", action="store_true", help="full integrity_check instead of quick_check"
    )
    verify.add_argument("--json", action="store_true")
    verify.add_argument(
        "--fail-on-orphans",
        action="store_true",
        help="exit 1 while orphan rows exist (default: warn only)",
    )

    sub.add_parser(
        "consolidate", parents=[common], help="engine consolidation (tiers, dedup indexes)"
    )

    sub.add_parser("hygiene", parents=[common], help="engine noise audit (report only)")

    compact = sub.add_parser(
        "compact", parents=[common], help="threshold-gated VACUUM with checkpoint"
    )
    compact.add_argument("--threshold", type=float, default=FREELIST_COMPACT_THRESHOLD)
    compact.add_argument("--force", action="store_true", help="compact regardless of freelist")
    compact.add_argument("--no-prune", action="store_true")

    sub.add_parser("report", parents=[common], help="one-screen health summary")

    sweep = sub.add_parser(
        "sweep-orphans",
        parents=[common],
        help="delete embeddings whose memory row is gone (idempotent)",
    )
    sweep.add_argument("--dry-run", action="store_true", help="report counts, delete nothing")
    sweep.add_argument("--json", action="store_true")
    sweep.set_defaults(func=cmd_sweep_orphans)

    backfill = sub.add_parser(
        "backfill", parents=[common], help="ask the engine to embed rows with no vector"
    )
    backfill.add_argument("--dry-run", action="store_true", help="report, embed nothing")
    backfill.add_argument("--batch-size", type=int, default=64, help="rows per engine batch")
    backfill.add_argument(
        "--include-mismatched-model",
        action="store_true",
        help="also re-embed rows whose stored model differs from the active one",
    )
    backfill.set_defaults(func=cmd_backfill)

    for name in ("backup", "verify", "consolidate", "hygiene", "compact", "report"):
        sub.choices[name].set_defaults(func=globals()[f"cmd_{name}"])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # An explicit home that does not exist is a typo, not an empty install: the
    # provider resolver would otherwise fall through to MNEMOSYNE_DATA_DIR and
    # silently maintain a different database.
    if args.hermes_home and not Path(args.hermes_home).expanduser().is_dir():
        warn(f"{args.command} FAILED: --hermes-home {args.hermes_home} is not a directory")
        return 2
    try:
        return args.func(args)
    except ConfigError as exc:
        warn(f"{args.command} FAILED: {exc}")
        return 2
    except FileNotFoundError as exc:
        warn(f"{args.command} FAILED: no database at {exc}")
        return 1
    except sqlite3.Error as exc:
        warn(f"{args.command} FAILED: sqlite error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
