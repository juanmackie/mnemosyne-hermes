"""Cross-surface workflows shared by the lite CLI, MCP tools, provider and maintenance.

Every surface used to carry its own copy of the same policy: read-only URI
building, backup verification, staged restore, importance/date normalization,
turn-capture skip rules and text-table rendering. This module is the single
home for those operations. It is stdlib-only and imports heavy stdlib modules
only when a function that needs them runs, so importing it stays cheap.

Load only the section you change:

- Constants: ``DEFAULT_SKIP_CONTEXTS``, ``SQLITE_HEADER``
- Store access: ``ro_uri``, ``open_readonly_sqlite``, ``open_existing``,
  ``check_db_writable``
- Backup/restore: ``verify_snapshot_file``, ``check_integrity``,
  ``backup_store``, ``restore_store`` (plus private ``_install_staged_database``)
- Capture policy: ``normalize_importance``, ``parse_valid_until``,
  ``normalize_kinds``, ``skip_result``, ``capture_turn``
- Text output: ``format_rows_table``
"""

from __future__ import annotations

import os

TYPE_CHECKING = False
if TYPE_CHECKING:
    import sqlite3
    from typing import Any

    from .storage import PythonMemoryStorage

DEFAULT_SKIP_CONTEXTS = frozenset({"cron", "flush", "subagent", "background", "skill_loop"})
SQLITE_HEADER = b"SQLite format 3\x00"


def _remove_quietly(path: str) -> None:
    try:  # noqa: SIM105 - avoid importing contextlib on cold startup
        os.remove(path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Store access
# --------------------------------------------------------------------------- #


def ro_uri(path: str) -> str:
    """Build a read-only SQLite file URI that survives spaces, '#' and '?'.

    `f"file:{path}?mode=ro"` broke for paths containing '#', '?' or a percent
    sign: SQLite parsed the first '?' as the query start and '#' as a fragment.
    Percent-encode the resolved POSIX path instead. Windows drive paths are
    prefixed with '/' so the URI is absolute on every platform.
    """
    import pathlib
    from urllib.parse import quote

    resolved = pathlib.Path(os.path.expanduser(str(path))).resolve().as_posix()
    if not resolved.startswith("/"):
        resolved = "/" + resolved
    return f"file:{quote(resolved, safe='/:')}?mode=ro"


def open_readonly_sqlite(db_path: str, *, timeout: float = 30.0) -> sqlite3.Connection:
    """Open an existing SQLite file read-only. Refuses missing files."""
    import sqlite3

    path = os.path.expanduser(str(db_path))
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    return sqlite3.connect(ro_uri(path), uri=True, timeout=timeout)


def _missing_store_message(path: str) -> str:
    return (
        f"no Mnemosyne database at {path} (nothing was created). "
        "Run 'mnemosyne-lite init' first, or point --db-path at an existing store."
    )


def _raise_if_blocked(report: Any) -> None:
    from . import state
    from .storage import StorageError, StorageSchemaError

    if report.state is state.StoreState.MISSING:
        raise StorageError(_missing_store_message(report.path))
    if report.severity is state.Severity.BLOCKED and report.state is not state.StoreState.LOCKED:
        raise StorageSchemaError(report.detail)


def open_existing(db_path: str) -> PythonMemoryStorage:
    """Open an existing store for use without fabricating one.

    Classification runs first: a missing path or a blocked state is refused
    before `PythonMemoryStorage` could create, migrate or rewrite anything.
    """
    from . import state
    from .storage import PythonMemoryStorage

    path = os.path.expanduser(str(db_path))
    _raise_if_blocked(state.inspect(path))
    return PythonMemoryStorage(path)


def check_db_writable(db_path: str) -> tuple[bool, str]:
    """Check writability without creating anything; walks up to an existing ancestor."""
    if not db_path:
        return False, "DB path could not be resolved"
    path = os.path.expanduser(str(db_path))
    try:
        if os.path.exists(path):
            if os.path.isdir(path):
                return False, f"{path} is a directory, not a SQLite file"
            return os.access(path, os.W_OK), f"{path} (existing file)"
        parent = os.path.dirname(os.path.abspath(path)) or os.path.sep
        ancestor = parent
        while not os.path.exists(ancestor):
            next_parent = os.path.dirname(ancestor)
            if next_parent == ancestor:
                break
            ancestor = next_parent
        if not os.path.exists(ancestor):
            return False, f"{path} (no existing ancestor directory)"
        if not os.path.isdir(ancestor):
            return False, f"{path} (nearest existing ancestor {ancestor} is not a directory)"
        writable = os.access(ancestor, os.W_OK)
        if ancestor == parent:
            return writable, f"{path} (parent directory {parent} writable; not created yet)"
        return writable, f"{path} (will be created; nearest existing ancestor {ancestor})"
    except (OSError, ValueError) as exc:
        return False, f"{path} (not writable: {exc})"


# --------------------------------------------------------------------------- #
# Backup, verification and staged restore
# --------------------------------------------------------------------------- #


def verify_snapshot_file(path: str) -> bool:
    """True only for a complete, standalone SQLite snapshot file.

    Mirrors the maintenance gate: regular non-symlink file, at least 512 bytes,
    no non-empty -wal/-journal sidecars, a real SQLite header, a power-of-two
    page size, matching change counter / version-valid-for, and a byte size
    that equals page_count * page_size.
    """
    candidate = os.path.expanduser(str(path))
    try:
        if os.path.islink(candidate) or not os.path.isfile(candidate):
            return False
        size = os.path.getsize(candidate)
        if size < 512:
            return False
        for suffix in ("-wal", "-journal"):
            sidecar = candidate + suffix
            if os.path.exists(sidecar) and os.path.getsize(sidecar) > 0:
                return False
        with open(candidate, "rb") as handle:
            header = handle.read(100)
    except OSError:
        return False
    if len(header) < 100 or not header.startswith(SQLITE_HEADER):
        return False
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    page_count = int.from_bytes(header[28:32], "big")
    if page_size < 512 or page_size & (page_size - 1) or page_count == 0:
        return False
    if header[24:28] != header[92:96]:
        return False
    return size == page_count * page_size


def check_integrity(
    db_path: str, *, pragma: str = "integrity_check", timeout: float = 30.0
) -> tuple[bool, str]:
    """Run a read-only SQLite integrity pragma and report (ok, result)."""
    if pragma not in ("integrity_check", "quick_check"):
        raise ValueError(f"unknown integrity pragma: {pragma!r}")
    conn = open_readonly_sqlite(db_path, timeout=timeout)
    try:
        row = conn.execute(f"PRAGMA {pragma}").fetchone()
        result = row[0] if row else "no result"
        return result == "ok", str(result)
    finally:
        conn.close()


def backup_store(db_path: str, destination: str, *, verify: bool = True) -> dict[str, Any]:
    """Write a consistent SQLite backup of an existing store.

    The source is opened read-only and copied with SQLite's backup API, so a
    backup never mutates or migrates the live store. With `verify=True` the
    snapshot must pass header/size verification and `PRAGMA quick_check`; a
    failed verification removes the destination and raises `StorageError`.
    """
    import sqlite3

    from . import state
    from .storage import StorageError

    source_path = os.path.expanduser(str(db_path))
    destination_path = os.path.expanduser(str(destination))
    _raise_if_blocked(state.inspect(source_path))
    if os.path.abspath(destination_path) == os.path.abspath(source_path):
        raise ValueError("backup destination must differ from the database path")
    parent = os.path.dirname(os.path.abspath(destination_path)) or os.path.sep
    if not os.path.isdir(parent):
        raise FileNotFoundError(f"backup directory does not exist: {parent}")
    staged = f"{destination_path}.backup-tmp.{os.getpid()}"
    try:
        source = open_readonly_sqlite(source_path)
        try:
            target = sqlite3.connect(staged)
            try:
                source.backup(target)
                # Snapshots are standalone files: leave no -wal/-shm beside
                # them, or verify_snapshot_file rightly refuses them.
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
        finally:
            source.close()
        if verify:
            ok = False
            detail = ""
            try:
                if not verify_snapshot_file(staged):
                    detail = "snapshot header/size verification failed"
                else:
                    integrity_ok, result = check_integrity(staged, pragma="quick_check")
                    if integrity_ok:
                        ok = True
                    else:
                        detail = f"quick_check returned {result}"
            except Exception as exc:
                detail = str(exc)
            if not ok:
                raise StorageError(f"backup verification failed for {destination_path}: {detail}")
        os.replace(staged, destination_path)
    finally:
        for leftover in (staged, staged + "-wal", staged + "-shm", staged + "-journal"):
            _remove_quietly(leftover)
    return {
        "ok": True,
        "source": source_path,
        "backup": destination_path,
        "bytes": os.path.getsize(destination_path),
    }


def _install_staged_database(staged: str, dest: str) -> None:
    """Install a validated stage while preserving SQLite live-connection semantics."""
    import sqlite3

    if not os.path.exists(dest):
        os.replace(staged, dest)
        return
    src = sqlite3.connect(staged)
    dst = sqlite3.connect(dest)
    try:
        target_page_size = dst.execute("PRAGMA page_size").fetchone()[0]
        if src.execute("PRAGMA page_size").fetchone()[0] != target_page_size:
            # SQLite cannot change the page size of a WAL destination. Convert
            # the disposable stage and rebuild rowid-dependent indexes.
            src.execute("PRAGMA journal_mode=DELETE")
            src.execute(f"PRAGMA page_size={target_page_size}")
            src.execute("VACUUM")
            src.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
            from .schema import RECALL_KEYS_COLUMN_LIST

            src.execute("DELETE FROM recall_keys")
            src.execute(
                f"INSERT INTO recall_keys ({RECALL_KEYS_COLUMN_LIST}) "
                f"SELECT {RECALL_KEYS_COLUMN_LIST} FROM memories"
            )
            src.commit()
        # The backup API coordinates replacement with active SQLite connections.
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def restore_store(
    backup_path: str, dest: str, *, create_safety_backup: bool = True
) -> dict[str, Any]:
    """Restore a store from a SQLite backup or a gzipped SQL dump, staged.

    The source is replayed into a temporary file next to the destination, that
    file is opened as a store to prove it really is one, and only then is it
    copied into an existing destination with SQLite's backup API (or moved to a
    new path). A dangerous destination (foreign, corrupt, newer or locked) is
    refused before a safety copy or staged file is written.
    """
    import gzip
    import sqlite3
    import time

    from .storage import PythonMemoryStorage, StorageError

    backup_file = os.path.expanduser(str(backup_path))
    dest_path = os.path.expanduser(str(dest))
    if not os.path.exists(backup_file):
        raise FileNotFoundError(backup_file)
    if os.path.abspath(backup_file) == os.path.abspath(dest_path):
        raise ValueError("restore source must differ from the destination path")
    if os.path.exists(dest_path):
        PythonMemoryStorage.validate_existing_file(dest_path)
    dest_dir = os.path.dirname(dest_path)
    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)

    safety_backup: str | None = None
    staged = f"{dest_path}.restore-tmp.{os.getpid()}"
    try:
        with open(backup_file, "rb") as handle:
            gzipped = handle.read(2) == b"\x1f\x8b"
        try:
            if gzipped or backup_file.endswith(".gz"):
                with gzip.open(backup_file, "rt", encoding="utf-8", errors="replace") as handle:
                    sql = handle.read()
                conn = sqlite3.connect(staged)
                try:
                    # A `sqlite3 .dump` file carries BEGIN/COMMIT, so the script is
                    # applied atomically; a truncated dump rolls back.
                    conn.executescript(sql)
                    conn.commit()
                finally:
                    conn.close()
            else:
                # mode=ro: validating must not rewrite the backup itself.
                source = open_readonly_sqlite(backup_file)
                try:
                    target = sqlite3.connect(staged)
                    try:
                        source.backup(target)
                    finally:
                        target.close()
                finally:
                    source.close()
        except (sqlite3.Error, gzip.BadGzipFile, EOFError, OSError) as exc:
            raise StorageError(f"{backup_file} is not a valid Mnemosyne backup: {exc}") from exc
        # Proves the staged file is a store this project can open: a foreign or
        # truncated source is refused here, before the destination or safety
        # backup is touched. Older stores still get their required pre-upgrade
        # backup named after the permanent destination.
        PythonMemoryStorage(staged, migration_backup_base=dest_path).close()
        if create_safety_backup and os.path.exists(dest_path):
            safety_backup = f"{dest_path}.pre-restore.{int(time.time())}"
            try:
                source = open_readonly_sqlite(dest_path)
                try:
                    target = sqlite3.connect(safety_backup)
                    try:
                        source.backup(target)
                    finally:
                        target.close()
                finally:
                    source.close()
            except Exception as exc:
                raise StorageError(
                    f"could not write the safety backup {safety_backup}: {exc}"
                ) from exc
        _install_staged_database(staged, dest_path)
    finally:
        for leftover in (staged, staged + "-wal", staged + "-shm", staged + "-journal"):
            _remove_quietly(leftover)
    return {
        "ok": True,
        "restored": dest_path,
        "backup": backup_file,
        "safety_backup": safety_backup,
    }


# --------------------------------------------------------------------------- #
# Shared normalization and turn capture
# --------------------------------------------------------------------------- #


def normalize_importance(value: Any) -> int:
    """Accept a 0-10 int or 0.0-1.0 float as a 0-10 int; reject bools and ranges."""
    if value is None:
        return 5
    if isinstance(value, bool):
        raise ValueError("importance must be a number")
    if isinstance(value, int):
        if 0 <= value <= 10:
            return value
        raise ValueError(f"importance must be 0-10 or 0.0-1.0, got {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"importance must be a number, got {value!r}") from exc
    if 0.0 <= number <= 1.0:
        return int(round(number * 10))
    if 0.0 <= number <= 10.0:
        return int(round(number))
    raise ValueError(f"importance must be 0-10 or 0.0-1.0, got {value!r}")


def parse_valid_until(value: Any) -> float | None:
    """Parse ISO-8601 or epoch seconds into epoch seconds; date-only means 23:59:59 UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("valid_until must be ISO-8601 or epoch seconds")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    from datetime import UTC, datetime

    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        if len(iso) == 10 and iso[4] == "-" and iso[7] == "-":
            day = datetime.strptime(iso, "%Y-%m-%d").replace(tzinfo=UTC)
            return day.replace(hour=23, minute=59, second=59).timestamp()
        moment = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"valid_until must be ISO-8601 or epoch seconds, got {value!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def normalize_kinds(value: Any) -> Any:
    """Split a comma-separated kind string into a list; other inputs pass through."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()] or None
    return value


def skip_result(reason: str, detail: Any = None) -> dict[str, Any]:
    """A capture that policy declined, with the rule that declined it."""
    payload = {"ok": True, "synced": False, "status": "skipped", "reason": reason}
    if detail is not None:
        payload["detail"] = detail
    return payload


def capture_turn(
    storage: PythonMemoryStorage,
    text: Any,
    *,
    namespace: str = "default",
    session_id: str = "",
    scope: str = "session",
    source: str = "sync_turn",
    importance: Any = 5,
    context: str = "sync_turn",
    execution_context: Any = None,
    skip_contexts: Any = DEFAULT_SKIP_CONTEXTS,
    speaker: Any = "user",
    policy_owner: Any = "mnemosyne",
    ignore_patterns: Any = (),
) -> dict[str, Any]:
    """Capture one turn under the shared deterministic skip and dedup policy.

    Checks run in a fixed order so a turn with several skip causes always
    reports the first one: execution context, speaker, policy owner, blank
    text, then ignore-pattern matches. Surviving text is redacted before the
    duplicate lookup and the write, so a retried turn never becomes a second
    memory and a stored secret never persists.
    """
    if execution_context in skip_contexts:
        return skip_result("execution_context", execution_context)
    if speaker != "user":
        return skip_result("speaker", speaker)
    # "mnemosyne-rust" was the retired Rust policy owner; accepting it would let
    # a client that no longer exists capture turns here.
    if policy_owner not in ("", "mnemosyne"):
        return skip_result("policy_owner", policy_owner)
    if not isinstance(text, str) or not text.strip():
        return skip_result("blank_text")
    if isinstance(ignore_patterns, str) or hasattr(ignore_patterns, "search"):
        patterns = (ignore_patterns,)
    else:
        patterns = ignore_patterns
    if patterns:
        import re

        for pattern in patterns:
            if hasattr(pattern, "search"):
                matched = pattern.search(text)
            else:
                matched = re.search(pattern, text, re.IGNORECASE)
            if matched:
                return skip_result("ignore_pattern")
    from .redact import redact_capture_secrets

    redacted = redact_capture_secrets(text)
    # A retried turn must not become a second memory. The stored row holds the
    # redacted text, so the comparison runs in that form; the same turn written
    # to another namespace is a different row.
    existing = storage.find_sync_turn(redacted, namespace)
    if existing is not None:
        return {
            "ok": True,
            "synced": False,
            "status": "duplicate",
            "source_memory_id": existing,
        }
    result = storage.remember(
        redacted,
        namespace,
        normalize_importance(importance),
        context=context,
        kind="turn",
        scope=scope,
        session_id=session_id,
        source=source,
    )
    return {
        "ok": True,
        "synced": True,
        "status": "captured",
        "source_memory_id": result["id"],
    }


# --------------------------------------------------------------------------- #
# Text table formatting
# --------------------------------------------------------------------------- #


def format_rows_table(
    rows: list[dict[str, Any]],
    columns: tuple[str, ...] | list[str] | None = None,
) -> str:
    """Format rows as an aligned text table; empty rows say so instead of blank output."""
    if not rows:
        return "No memories found."
    column_list = list(rows[0]) if columns is None else [str(column) for column in columns]
    labels = [column.replace("_", " ").upper() for column in column_list]
    values = [
        [
            str(row.get(column) if row.get(column) not in (None, "") else "-")
            .replace("\r", " ")
            .replace("\n", " ")
            .replace("\t", " ")
            for column in column_list
        ]
        for row in rows
    ]
    widths = [
        max(len(label), max((len(row[i]) for row in values), default=0))
        for i, label in enumerate(labels)
    ]
    lines = [
        "  ".join(label.ljust(width) for label, width in zip(labels, widths, strict=True)),
        "  ".join("-" * width for width in widths),
    ]
    lines.extend(
        "  ".join(row[i].ljust(widths[i]) for i in range(len(column_list))) for row in values
    )
    return "\n".join(lines)
