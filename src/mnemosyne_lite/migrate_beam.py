"""Lossless, read-only migration from a legacy mnemosyne-memory 3.15.1 BEAM store.

The source is opened read-only: clean WAL files use ``immutable=1`` so SQLite
creates no sidecars, and a database with pending WAL frames is copied to a
private temp directory and read there. The source file, WAL and directory stay
byte-identical.

Public API:
    extract_beam_records(source_db) -> BeamExtraction
    migrate_beam_to_storage(source_db, target_storage, *, namespace, dry_run)
    main(argv)  # ``python -m mnemosyne_lite.migrate_beam --source ... --target ...``

``target_storage.remember`` is duck-typed: v4 keywords are passed when the
signature accepts them, otherwise the v3 ``(content, namespace, importance,
context=...)`` surface is used and the migration envelope in ``context`` keeps
lineage, kind, session and importance_raw.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import inspect
import json
import math
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .redact import redact_capture_secrets

ENVELOPE_FORMAT = "mnemosyne.beam-migration/v1"
BEAM_TABLES = ("working_memory", "episodic_memory", "canonical_facts")
_V4_FIELDS = (
    "kind",
    "scope",
    "session_id",
    "source",
    "metadata",
    "valid_until",
    "superseded_by",
    "created_at",
    "access_count",
    "last_accessed",
)
_OPEN_LOOP_VALUES = {"task:progress", "open_loop", "open-loop", "openloop"}


@dataclasses.dataclass(frozen=True, slots=True)
class BeamRecord:
    """One normalized memory extracted from a legacy BEAM database."""

    id: str
    content: str
    kind: str
    scope: str
    session_id: str | None
    source: str | None
    importance: int
    importance_raw: float | None
    valid_until: float | None
    superseded_by: str | None
    created_at: float | None
    access_count: int
    last_accessed: float | None
    metadata: dict[str, Any]
    source_table: str
    summary_of: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(slots=True)
class BeamExtraction:
    """Extracted records plus the source integrity report."""

    source_path: str
    source_sha256: str
    source_size_bytes: int
    source_mtime_ns: int
    tables: tuple[str, ...]
    counts: dict[str, int]
    skipped: dict[str, int]
    warnings: dict[str, int]
    records: list[BeamRecord]
    source_fingerprint: dict[str, dict[str, Any]] = dataclasses.field(
        default_factory=dict, repr=False
    )

    @property
    def extracted(self) -> int:
        return len(self.records)

    @property
    def skipped_total(self) -> int:
        return sum(self.skipped.values())

    def to_dict(self, *, include_records: bool = True) -> dict[str, Any]:
        report: dict[str, Any] = {
            "source_path": self.source_path,
            "source_sha256": self.source_sha256,
            "source_size_bytes": self.source_size_bytes,
            "source_mtime_ns": self.source_mtime_ns,
            "tables": list(self.tables),
            "counts": dict(self.counts),
            "skipped": dict(self.skipped),
            "skipped_total": self.skipped_total,
            "warnings": dict(self.warnings),
            "extracted": len(self.records),
        }
        if include_records:
            report["records"] = [record.to_dict() for record in self.records]
        return report


# --------------------------------------------------------------------------- #
# Read-only source access and row normalization
# --------------------------------------------------------------------------- #


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_fingerprint(path: Path) -> dict[str, dict[str, Any]]:
    """Hash the database and any sidecars that exist, before or after a read."""
    fingerprint: dict[str, dict[str, Any]] = {}
    for label, candidate in (
        ("main", path),
        ("wal", Path(f"{path}-wal")),
        ("shm", Path(f"{path}-shm")),
        ("journal", Path(f"{path}-journal")),
    ):
        if candidate.is_file():
            fingerprint[label] = {
                "path": str(candidate),
                "size": candidate.stat().st_size,
                "sha256": _sha256_file(candidate),
            }
    return fingerprint


def _journal_is_wal(path: Path) -> bool:
    """True when SQLite's header marks the file as WAL-mode (format version 2)."""
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    return len(header) >= 20 and header[18:20] == b"\x02\x02"


@contextlib.contextmanager
def _open_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Yield a read-only connection without creating or touching source sidecars."""
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        wal = Path(f"{path}-wal")
        if wal.is_file() and wal.stat().st_size > 0:
            temp_dir = tempfile.TemporaryDirectory(prefix="mnemosyne-beam-migrate-")
            copy_path = Path(temp_dir.name) / path.name
            shutil.copyfile(path, copy_path)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{path}{suffix}")
                if sidecar.is_file():
                    shutil.copyfile(sidecar, Path(f"{copy_path}{suffix}"))
            connect_path, query = copy_path, "?mode=ro"
        else:
            connect_path = path
            query = "?mode=ro&immutable=1" if _journal_is_wal(path) else "?mode=ro"
        try:
            conn = sqlite3.connect(connect_path.resolve().as_uri() + query, uri=True)
        except sqlite3.Error as exc:
            raise ValueError(f"cannot open legacy BEAM database {path} read-only: {exc}") from exc
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            yield conn
        finally:
            conn.close()
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def _bump(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _text(value: Any) -> str | None:
    """Preserve text verbatim, returning None for absent or blank values."""
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = str(value)
    return text if text.strip() else None


def _label(value: Any) -> str | None:
    text = _text(value)
    return text.strip() if text is not None else None


def _parse_timestamp(value: Any) -> float | None:
    """Parse ISO-8601 (naive means UTC) or numeric epoch to UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return moment.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _convert_importance(value: Any) -> tuple[int, float | None]:
    """BEAM 0.0-1.0 importance -> 0..10 int via ``round(clamp(v, 0, 1) * 10)``."""
    if value is None or isinstance(value, bool):
        return 5, None
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return 5, None
    if not math.isfinite(raw):
        return 5, None
    return int(round(min(1.0, max(0.0, raw)) * 10)), raw


def _parse_metadata(raw: Any) -> tuple[dict[str, Any], bool]:
    if raw is None:
        return {}, True
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, dict):
        return dict(raw), True
    text = str(raw).strip()
    if not text:
        return {}, True
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return {"_raw_metadata_json": text}, False
    if parsed is None:
        return {}, True
    return (parsed if isinstance(parsed, dict) else {"value": parsed}), True


def _normalize_scope(value: Any, default: str = "session") -> str:
    text = _label(value)
    if text is None:
        return default
    lowered = text.lower()
    return lowered if lowered in {"session", "global"} else default


def _parse_count(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _working_kind(source: str | None, metadata: dict[str, Any]) -> str:
    lowered = (source or "").strip().lower()
    if lowered == "identity":
        return "identity"
    if lowered.startswith("conversation"):
        return "turn"
    if (
        "task:progress" in lowered
        or "open_loop" in lowered
        or "open-loop" in lowered
        or any(metadata.get(key) for key in ("open_loop", "open_loop_id", "task_progress"))
        or any(
            isinstance(metadata.get(key), str)
            and metadata[key].strip().lower() in _OPEN_LOOP_VALUES
            for key in ("category", "kind", "type", "memory_type")
        )
        or (
            str(metadata.get("status", "")).strip().lower() == "open"
            and any(key in metadata for key in ("task", "task_id", "due", "due_date", "next_step"))
        )
    ):
        return "open_loop"
    return "fact"


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _row_fields(
    row: dict[str, Any], skipped: dict[str, int], warnings: dict[str, int]
) -> dict[str, Any] | None:
    content = _text(row.get("content"))
    if content is None:
        _bump(skipped, "blank_content")
        return None
    metadata, metadata_ok = _parse_metadata(row.get("metadata_json"))
    if not metadata_ok:
        _bump(warnings, "invalid_metadata")
    raw_importance = row.get("importance")
    importance, importance_raw = _convert_importance(raw_importance)
    if raw_importance is not None and importance_raw is None:
        _bump(warnings, "invalid_importance")
    raw_valid_until = row.get("valid_until")
    valid_until = _parse_timestamp(raw_valid_until)
    if _label(raw_valid_until) is not None and valid_until is None:
        _bump(warnings, "invalid_valid_until")
    created_at = _parse_timestamp(row.get("timestamp"))
    if created_at is None:
        created_at = _parse_timestamp(row.get("created_at"))
    if created_at is None:
        _bump(warnings, "invalid_timestamp")
    return {
        "content": content,
        "metadata": metadata,
        "importance": importance,
        "importance_raw": importance_raw,
        "valid_until": valid_until,
        "superseded_by": _label(row.get("superseded_by")),
        "created_at": created_at,
        "access_count": _parse_count(row.get("recall_count")),
        "last_accessed": _parse_timestamp(row.get("last_recalled")),
    }


def _is_deleted(row: dict[str, Any]) -> bool:
    if _label(row.get("deleted_at")) is not None:
        return True
    return row.get("is_deleted") not in (None, 0, False, "", "0", "false", "False")


def _extract_table(
    conn: sqlite3.Connection,
    table: str,
    counts: dict[str, int],
    skipped: dict[str, int],
    warnings: dict[str, int],
) -> list[BeamRecord]:
    records: list[BeamRecord] = []
    for index, raw in enumerate(conn.execute(f"SELECT * FROM {table}")):
        row = dict(raw)
        if table == "episodic_memory" and _is_deleted(row):
            _bump(skipped, "deleted")
            continue
        fields = _row_fields(row, skipped, warnings)
        if fields is None:
            continue
        source = _label(row.get("source"))
        records.append(
            BeamRecord(
                id=_label(row.get("id")) or f"{table}:{index}",
                content=fields["content"],
                kind=(
                    "summary"
                    if table == "episodic_memory"
                    else _working_kind(source, fields["metadata"])
                ),
                scope=_normalize_scope(row.get("scope")),
                session_id=_label(row.get("session_id")),
                source=source,
                importance=fields["importance"],
                importance_raw=fields["importance_raw"],
                valid_until=fields["valid_until"],
                superseded_by=fields["superseded_by"],
                created_at=fields["created_at"],
                access_count=fields["access_count"],
                last_accessed=fields["last_accessed"],
                metadata=fields["metadata"],
                source_table=table,
                summary_of=(_label(row.get("summary_of")) if table == "episodic_memory" else None),
            )
        )
        _bump(counts, table)
    return records


def _canonical_created_at(row: dict[str, Any]) -> float | None:
    created_at = _parse_timestamp(row.get("created_at"))
    return created_at if created_at is not None else _parse_timestamp(row.get("valid_from"))


def _extract_canonical(
    conn: sqlite3.Connection,
    counts: dict[str, int],
    skipped: dict[str, int],
    warnings: dict[str, int],
) -> list[BeamRecord]:
    now = time.time()
    records: list[BeamRecord] = []
    for index, raw in enumerate(conn.execute("SELECT * FROM canonical_facts")):
        row = dict(raw)
        raw_valid_until = row.get("valid_until")
        valid_until = _parse_timestamp(raw_valid_until)
        if _label(raw_valid_until) is not None:
            if valid_until is None:
                _bump(warnings, "invalid_valid_until")
            elif valid_until <= now:
                _bump(skipped, "retired_canonical")
                continue
        category = _label(row.get("category")) or ""
        name = _label(row.get("name")) or ""
        body = row.get("body")
        if body is None:
            body = row.get("value")
        value_text = _text(body)
        if value_text is None:
            _bump(skipped, "blank_content")
            continue
        label = "/".join(part for part in (category, name) if part)
        content = f"{label}: {value_text}" if label else value_text
        metadata: dict[str, Any] = {
            "category": category or None,
            "name": name or None,
            "body": value_text,
            "value": value_text,
        }
        for column in (
            "owner_id",
            "confidence",
            "version",
            "valid_from",
            "valid_until",
            "source",
            "writer_id",
            "writer_home",
        ):
            if row.get(column) is not None:
                metadata[column] = row[column]
        raw_confidence = row.get("confidence")
        importance: int
        importance_raw: float | None
        if raw_confidence is None:
            importance, importance_raw = 10, 1.0
        else:
            importance, importance_raw = _convert_importance(raw_confidence)
            if importance_raw is None:
                _bump(warnings, "invalid_importance")
                importance, importance_raw = 10, 1.0
        records.append(
            BeamRecord(
                id=_label(row.get("id")) or f"canonical_facts:{index}",
                content=content,
                kind="identity",
                scope="global",
                session_id=None,
                source="canonical",
                importance=importance,
                importance_raw=importance_raw,
                valid_until=valid_until,
                superseded_by=None,
                created_at=_canonical_created_at(row),
                access_count=0,
                last_accessed=None,
                metadata=metadata,
                source_table="canonical_facts",
            )
        )
        _bump(counts, "canonical_facts")
    return records


# --------------------------------------------------------------------------- #
# Public extraction
# --------------------------------------------------------------------------- #


def extract_beam_records(source_db: Path) -> BeamExtraction:
    """Extract every reusable memory from a legacy mnemosyne-memory 3.15.1 DB.

    Raises ValueError for a missing/non-file source, a non-SQLite file, or a
    SQLite file without ``working_memory``. Raises RuntimeError if the source
    changes while it is being read.
    """
    path = Path(source_db).expanduser()
    if not path.exists():
        raise ValueError(f"legacy BEAM database not found: {path}")
    if not path.is_file():
        raise ValueError(f"legacy BEAM source is not a file: {path}")
    before = _source_fingerprint(path)
    if "main" not in before:
        raise ValueError(f"legacy BEAM source is not readable: {path}")
    counts = {table: 0 for table in BEAM_TABLES}
    skipped = {"blank_content": 0, "deleted": 0, "retired_canonical": 0}
    warnings = {
        "invalid_metadata": 0,
        "invalid_importance": 0,
        "invalid_timestamp": 0,
        "invalid_valid_until": 0,
    }
    records: list[BeamRecord] = []
    present: list[str] = []
    try:
        with _open_readonly(path) as conn:
            try:
                tables = _table_names(conn)
            except sqlite3.DatabaseError as exc:
                raise ValueError(f"{path} is not a SQLite database: {exc}") from exc
            if "working_memory" not in tables:
                raise ValueError(
                    f"{path} is not a legacy BEAM database: missing working_memory table"
                )
            for table in BEAM_TABLES:
                if table not in tables:
                    continue
                present.append(table)
                if table == "canonical_facts":
                    records.extend(_extract_canonical(conn, counts, skipped, warnings))
                else:
                    records.extend(_extract_table(conn, table, counts, skipped, warnings))
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"failed to read legacy BEAM database {path}: {exc}") from exc
    after = _source_fingerprint(path)
    if after != before:
        raise RuntimeError(f"source database changed during read: {path}")
    return BeamExtraction(
        source_path=str(path),
        source_sha256=before["main"]["sha256"],
        source_size_bytes=int(before["main"]["size"]),
        source_mtime_ns=path.stat().st_mtime_ns,
        tables=tuple(present),
        counts=counts,
        skipped=skipped,
        warnings=warnings,
        records=records,
        source_fingerprint=before,
    )


# --------------------------------------------------------------------------- #
# Migration into a v3/v4 target store
# --------------------------------------------------------------------------- #


def _context_envelope(record: BeamRecord) -> str:
    return json.dumps(
        {
            "format": ENVELOPE_FORMAT,
            "beam_id": record.id,
            "source_table": record.source_table,
            "kind": record.kind,
            "scope": record.scope,
            "session_id": record.session_id,
            "source": record.source,
            "importance_raw": record.importance_raw,
            "valid_until": record.valid_until,
            "superseded_by": record.superseded_by,
            "created_at": record.created_at,
            "access_count": record.access_count,
            "last_accessed": record.last_accessed,
            "metadata": record.metadata,
            "summary_of": record.summary_of,
        },
        sort_keys=True,
        default=str,
    )


def _parse_envelope(context: Any) -> dict[str, Any] | None:
    if not isinstance(context, str) or not context.startswith("{"):
        return None
    try:
        data = json.loads(context)
    except (TypeError, ValueError):
        return None
    if isinstance(data, dict) and data.get("format") == ENVELOPE_FORMAT:
        return data
    return None


def _callable_signature(fn: Any) -> tuple[set[str], bool]:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return set(), False
    names: set[str] = set()
    var_keyword = False
    for name, parameter in signature.parameters.items():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            var_keyword = True
        else:
            names.add(name)
    return names, var_keyword


def _key_part(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None


def _row_dict(row: Any, columns: Sequence[str]) -> dict[str, Any]:
    if isinstance(row, dict):
        return row
    keys = getattr(row, "keys", None)
    if callable(keys):
        return {key: row[key] for key in keys()}
    return dict(zip(columns, row, strict=False))


class _PreloadedTarget:
    """Read-only row source used by ``--dry-run`` so no target is created or opened."""

    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def list_memories(
        self, namespace: str | None = None, limit: int = 20, sort_by: str = "recent"
    ) -> list[dict[str, Any]]:
        rows = [row for row in self._rows if namespace is None or row.get("namespace") == namespace]
        return rows[:limit]


def _preload_target(path: Path, namespace: str) -> _PreloadedTarget:
    """Read an existing target's matching rows without creating or migrating it."""
    rows: list[dict[str, Any]] = []
    with _open_readonly(path) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone()
        if exists:
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(memories)")}
            wanted = [
                column
                for column in (
                    "content",
                    "context",
                    "session_id",
                    "kind",
                    "memory_kind",
                    "namespace",
                )
                if column in columns
            ]
            if "content" in wanted:
                for raw in conn.execute(f"SELECT {', '.join(wanted)} FROM memories"):
                    row = dict(raw)
                    if row.get("namespace") == namespace:
                        rows.append(row)
    return _PreloadedTarget(rows)


def _destination_rows(target: Any, namespace: str) -> list[dict[str, Any]]:
    conn_getter = getattr(target, "_conn", None)
    if callable(conn_getter):
        try:
            conn = conn_getter()
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
            ).fetchone()
            if exists:
                columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(memories)")}
                wanted = [
                    column
                    for column in ("content", "context", "session_id", "kind", "memory_kind")
                    if column in columns
                ]
                if "content" in wanted and "namespace" in columns:
                    rows = conn.execute(
                        f"SELECT {', '.join(wanted)} FROM memories WHERE namespace = ?",
                        (namespace,),
                    ).fetchall()
                    return [_row_dict(row, wanted) for row in rows]
        except (sqlite3.Error, AttributeError, TypeError):
            pass
    list_memories = getattr(target, "list_memories", None)
    if callable(list_memories):
        for limit in (10000, 1000):
            try:
                rows = list_memories(namespace=namespace, limit=limit)
            except TypeError:
                continue
            except Exception:
                break
            return [_row_dict(row, ()) for row in (rows or [])]
    return []


def _existing_keys(rows: list[dict[str, Any]]) -> set[tuple[str, str | None, str | None]]:
    keys: set[tuple[str, str | None, str | None]] = set()
    for row in rows:
        content = row.get("content")
        if not isinstance(content, str):
            continue
        envelope = _parse_envelope(row.get("context"))
        kind = row.get("kind") or row.get("memory_kind")
        session_id = row.get("session_id")
        if envelope:
            kind = kind if kind is not None else envelope.get("kind")
            session_id = session_id if session_id is not None else envelope.get("session_id")
        keys.add((content, _key_part(session_id), _key_part(kind)))
    return keys


def _store_record(
    target: Any, record: BeamRecord, namespace: str, names: set[str], var_keyword: bool
) -> None:
    envelope = _context_envelope(record)
    v4_values: dict[str, Any] = {
        "kind": record.kind,
        "scope": record.scope,
        "session_id": record.session_id,
        "source": record.source,
        "metadata": dict(record.metadata),
        "valid_until": record.valid_until,
        "superseded_by": record.superseded_by,
        "created_at": record.created_at,
        "access_count": record.access_count,
        "last_accessed": record.last_accessed,
    }
    kwargs: dict[str, Any] = {
        "content": record.content,
        "namespace": namespace,
        "importance": record.importance,
    }
    if var_keyword:
        kwargs.update(v4_values)
        kwargs["context"] = envelope
    else:
        kwargs.update({field: v4_values[field] for field in _V4_FIELDS if field in names})
        if "context" in names:
            kwargs["context"] = envelope
    try:
        result = target.remember(**kwargs)
    except TypeError as exc:
        if "unexpected keyword" not in str(exc) or set(kwargs) <= {
            "content",
            "namespace",
            "importance",
            "context",
        }:
            raise
        result = target.remember(
            content=record.content,
            namespace=namespace,
            importance=record.importance,
            context=envelope,
        )
    if isinstance(result, dict) and result.get("success") is False:
        raise RuntimeError(f"store refused migrated record {record.id!r}: {result}")


def migrate_beam_to_storage(
    source_db: Path,
    target_storage: Any,
    *,
    namespace: str = "default",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Migrate every legacy BEAM record into ``target_storage``.

    ``target_storage`` may be None only for a dry run. Duplicate
    ``(content, session_id, kind)`` records already present in the target
    namespace are skipped, and the source is verified byte-identical before
    returning.
    """
    if not isinstance(namespace, str) or not namespace.strip():
        raise ValueError("namespace cannot be empty")
    if target_storage is None and not dry_run:
        raise ValueError("target_storage is required unless dry_run=True")
    extraction = extract_beam_records(source_db)
    existing: set[tuple[str, str | None, str | None]] = set()
    if target_storage is not None:
        existing = _existing_keys(_destination_rows(target_storage, namespace))
    remember = getattr(target_storage, "remember", None) if target_storage is not None else None
    if not dry_run and not callable(remember):
        raise TypeError("target_storage must provide a callable remember() method")
    names, var_keyword = _callable_signature(remember) if callable(remember) else (set(), False)

    migrated = would_migrate = skipped_duplicates = 0
    for record in extraction.records:
        session_id, kind = _key_part(record.session_id), _key_part(record.kind)
        candidates = {record.content, redact_capture_secrets(record.content)}
        if any((content, session_id, kind) in existing for content in candidates):
            skipped_duplicates += 1
            continue
        would_migrate += 1
        if not dry_run:
            _store_record(target_storage, record, namespace, names, var_keyword)
            migrated += 1
        existing.update((content, session_id, kind) for content in candidates)

    if _source_fingerprint(Path(source_db).expanduser()) != extraction.source_fingerprint:
        raise RuntimeError(f"source database changed during migration: {source_db}")
    return {
        "ok": True,
        "dry_run": dry_run,
        "source": extraction.source_path,
        "source_sha256": extraction.source_sha256,
        "source_size_bytes": extraction.source_size_bytes,
        "source_mtime_ns": extraction.source_mtime_ns,
        "source_unchanged": True,
        "namespace": namespace,
        "tables": list(extraction.tables),
        "counts": dict(extraction.counts),
        "skipped": dict(extraction.skipped),
        "warnings": dict(extraction.warnings),
        "extracted": len(extraction.records),
        "migrated": migrated,
        "would_migrate": would_migrate,
        "skipped_duplicates": skipped_duplicates,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mnemosyne_lite.migrate_beam",
        description="Migrate a legacy mnemosyne-memory 3.15.1 BEAM database into a lite store.",
    )
    parser.add_argument("--source", required=True, help="legacy BEAM SQLite database path")
    parser.add_argument("--target", required=True, help="destination mnemosyne-lite database path")
    parser.add_argument("--namespace", default="default", help="destination namespace")
    parser.add_argument(
        "--dry-run", action="store_true", help="read the source and report; write nothing"
    )
    args = parser.parse_args(argv)
    try:
        if args.dry_run:
            target_path = Path(args.target)
            target = _preload_target(target_path, args.namespace) if target_path.is_file() else None
            result = migrate_beam_to_storage(
                Path(args.source), target, namespace=args.namespace, dry_run=True
            )
        else:
            from .storage import PythonMemoryStorage

            storage = PythonMemoryStorage(args.target)
            try:
                result = migrate_beam_to_storage(
                    Path(args.source), storage, namespace=args.namespace
                )
            finally:
                storage.close()
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
