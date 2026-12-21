"""Contract tests for the legacy BEAM 3.15.1 migrator.

Creates a synthetic 3.15.1-shaped SQLite database (working_memory,
episodic_memory, canonical_facts) and verifies:
- field extraction and kind classification,
- read-only source guarantees (byte-identical, no new sidecars),
- idempotent migration into a v3 store,
- duck-typed v4 target kwargs and the CLI entrypoint.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from mnemosyne_lite.migrate_beam import (  # noqa: E402
    ENVELOPE_FORMAT,
    extract_beam_records,
    main,
    migrate_beam_to_storage,
)
from mnemosyne_lite.storage import PythonMemoryStorage  # noqa: E402

SCHEMA = """
CREATE TABLE working_memory (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    source TEXT,
    timestamp TEXT,
    session_id TEXT DEFAULT 'default',
    importance REAL DEFAULT 0.5,
    metadata_json TEXT,
    veracity TEXT DEFAULT 'unknown',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    consolidated_at TEXT,
    valid_until TEXT,
    superseded_by TEXT,
    scope TEXT DEFAULT 'global',
    recall_count INTEGER DEFAULT 0,
    last_recalled TEXT
);
CREATE TABLE episodic_memory (
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    content TEXT NOT NULL,
    source TEXT,
    timestamp TEXT,
    session_id TEXT DEFAULT 'default',
    importance REAL DEFAULT 0.5,
    metadata_json TEXT,
    summary_of TEXT DEFAULT '',
    veracity TEXT DEFAULT 'unknown',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    tier INTEGER DEFAULT 1,
    degraded_at TEXT,
    valid_until TEXT,
    superseded_by TEXT,
    scope TEXT DEFAULT 'global',
    recall_count INTEGER DEFAULT 0,
    last_recalled TEXT,
    deleted_at TEXT
);
CREATE TABLE canonical_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    category TEXT NOT NULL,
    name TEXT NOT NULL,
    body TEXT NOT NULL,
    source TEXT,
    confidence REAL DEFAULT 1.0,
    version INTEGER NOT NULL DEFAULT 1,
    valid_from TEXT NOT NULL,
    valid_until TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    writer_id TEXT,
    writer_home TEXT
);
"""


def _digest_tree(directory: Path) -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.iterdir())
        if path.is_file()
    }


def _insert_working(conn: sqlite3.Connection, **values) -> None:
    columns = list(values)
    placeholders = ", ".join("?" for _ in columns)
    conn.execute(
        f"INSERT INTO working_memory ({', '.join(columns)}) VALUES ({placeholders})",
        [values[column] for column in columns],
    )


def make_beam_db(path: Path, *, wal: bool = False) -> Path:
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    _insert_working(
        conn,
        id="identity-1",
        content="User is Ada Lovelace.",
        source="identity",
        timestamp="2026-01-02T03:04:05",
        session_id="session-a",
        importance=0.95,
        metadata_json='{"origin": "chat", "stable": true}',
        valid_until="2099-01-01T00:00:00+00:00",
        superseded_by=None,
        scope="global",
        recall_count=4,
        last_recalled="2026-01-03T04:05:06+00:00",
    )
    _insert_working(
        conn,
        id="turn-1",
        content="[USER] Please review the storage plan.",
        source="conversation:user",
        timestamp="2026-01-02T03:05:05",
        session_id="session-a",
        importance=0.65,
        metadata_json='{"role": "user"}',
        scope="session",
        recall_count=1,
        last_recalled="2026-01-02T04:00:00",
    )
    _insert_working(
        conn,
        id="loop-1",
        content="Unfinished task: write migration tests.",
        source="task",
        timestamp="2026-01-02T03:06:05",
        session_id="session-a",
        importance=0.5,
        metadata_json='{"category": "task:progress", "status": "open", "due": "2026-02-01"}',
        scope="session",
    )
    _insert_working(
        conn,
        id="fact-1",
        content="The office espresso machine is on floor 2.",
        source="document",
        timestamp="2026-01-02T03:07:05",
        session_id="session-b",
        importance=1.5,  # clamped to 1.0 -> importance 10
        metadata_json="not-json",
        superseded_by="fact-2",
        scope="global",
        valid_until="2020-01-01T00:00:00",
        recall_count=-3,
    )
    _insert_working(
        conn,
        id="blank-1",
        content="   ",
        source="document",
        timestamp="2026-01-02T03:08:05",
        importance=0.5,
    )
    conn.execute(
        "INSERT INTO episodic_memory (id, content, source, timestamp, session_id, importance, "
        "metadata_json, summary_of, valid_until, superseded_by, scope, recall_count, "
        "last_recalled, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "summary-1",
            "Summary: the plan was reviewed and tests were scheduled.",
            "sleep_consolidation",
            "2026-01-04T00:00:00",
            "session-a",
            0.8,
            '{"llm_used": false}',
            "identity-1,turn-1",
            "2099-02-01T00:00:00",
            "summary-2",
            "session",
            2,
            "2026-01-05T00:00:00",
            None,
        ),
    )
    conn.execute(
        "INSERT INTO episodic_memory (id, content, source, timestamp, session_id, importance, "
        "metadata_json, summary_of, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "summary-deleted",
            "Deleted summary that must not migrate.",
            "sleep_consolidation",
            "2026-01-04T00:00:00",
            "session-a",
            0.7,
            "{}",
            "",
            "2026-01-06T00:00:00",
        ),
    )
    conn.execute(
        "INSERT INTO canonical_facts (owner_id, category, name, body, source, confidence, "
        "version, valid_from, valid_until, writer_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "owner-1",
            "identity",
            "name",
            "Ada Lovelace",
            "canonical",
            1.0,
            2,
            "2025-01-01T00:00:00",
            None,
            "writer-1",
        ),
    )
    conn.execute(
        "INSERT INTO canonical_facts (owner_id, category, name, body, source, confidence, "
        "version, valid_from, valid_until) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "owner-1",
            "identity",
            "old-name",
            "Augusta Ada",
            "canonical",
            0.5,
            1,
            "2024-01-01T00:00:00",
            "2020-01-01T00:00:00",
        ),
    )
    conn.commit()
    conn.close()
    return path


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp()


def test_extract_working_memory_fields_and_kinds(tmp_path):
    db = make_beam_db(tmp_path / "beam.db")
    before = _digest_tree(tmp_path)
    extraction = extract_beam_records(db)
    assert _digest_tree(tmp_path) == before

    assert extraction.counts == {
        "working_memory": 4,
        "episodic_memory": 1,
        "canonical_facts": 1,
    }
    assert extraction.skipped == {
        "blank_content": 1,
        "deleted": 1,
        "retired_canonical": 1,
    }
    assert extraction.warnings["invalid_metadata"] == 1
    assert extraction.extracted == 6
    assert extraction.source_sha256 == hashlib.sha256(db.read_bytes()).hexdigest()
    assert extraction.source_size_bytes == db.stat().st_size

    by_id = {record.id: record for record in extraction.records}
    identity = by_id["identity-1"]
    assert identity.kind == "identity"
    assert identity.scope == "global"
    assert identity.session_id == "session-a"
    assert identity.source == "identity"
    assert identity.importance == 10
    assert identity.importance_raw == 0.95
    assert identity.created_at == _epoch("2026-01-02T03:04:05")
    assert identity.valid_until == _epoch("2099-01-01T00:00:00")
    assert identity.last_accessed == _epoch("2026-01-03T04:05:06+00:00")
    assert identity.access_count == 4
    assert identity.metadata == {"origin": "chat", "stable": True}
    assert identity.source_table == "working_memory"

    turn = by_id["turn-1"]
    assert turn.kind == "turn"
    assert turn.importance == 6
    assert turn.scope == "session"

    loop = by_id["loop-1"]
    assert loop.kind == "open_loop"
    assert loop.metadata["category"] == "task:progress"

    fact = by_id["fact-1"]
    assert fact.kind == "fact"
    assert fact.importance == 10  # 1.5 clamps to 1.0 -> round(10)
    assert fact.importance_raw == 1.5
    assert fact.superseded_by == "fact-2"
    assert fact.access_count == 0  # negative recall_count clamps to 0
    assert fact.metadata == {"_raw_metadata_json": "not-json"}
    assert fact.valid_until == _epoch("2020-01-01T00:00:00")


def test_extract_episodic_and_canonical_records(tmp_path):
    extraction = extract_beam_records(make_beam_db(tmp_path / "beam.db"))
    by_id = {record.id: record for record in extraction.records}

    summary = by_id["summary-1"]
    assert summary.kind == "summary"
    assert summary.scope == "session"
    assert summary.session_id == "session-a"
    assert summary.superseded_by == "summary-2"
    assert summary.summary_of == "identity-1,turn-1"
    assert summary.metadata == {"llm_used": False}
    assert summary.valid_until == _epoch("2099-02-01T00:00:00")
    assert "summary-deleted" not in by_id

    canonical = by_id["1"]
    assert canonical.content == "identity/name: Ada Lovelace"
    assert canonical.kind == "identity"
    assert canonical.scope == "global"
    assert canonical.source == "canonical"
    assert canonical.session_id is None
    assert canonical.importance == 10
    assert canonical.importance_raw == 1.0
    assert canonical.metadata["category"] == "identity"
    assert canonical.metadata["name"] == "name"
    assert canonical.metadata["body"] == "Ada Lovelace"
    assert canonical.metadata["value"] == "Ada Lovelace"
    assert canonical.metadata["owner_id"] == "owner-1"

    report = extraction.to_dict()
    assert report["extracted"] == 6
    assert len(report["records"]) == 6
    assert report["source_sha256"] == extraction.source_sha256
    summary_only = extraction.to_dict(include_records=False)
    assert "records" not in summary_only


def test_extract_rejects_missing_non_sqlite_and_non_beam(tmp_path):
    missing = tmp_path / "missing.db"
    try:
        extract_beam_records(missing)
        raise AssertionError("missing source must raise ValueError")
    except ValueError as exc:
        assert "not found" in str(exc)
    assert not missing.exists()

    text_file = tmp_path / "notes.db"
    text_file.write_text("this is not a database\n", encoding="utf-8")
    before = text_file.read_bytes()
    try:
        extract_beam_records(text_file)
        raise AssertionError("non-SQLite source must raise ValueError")
    except ValueError as exc:
        assert "SQLite" in str(exc) or "sqlite" in str(exc)
    assert text_file.read_bytes() == before

    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE memories (id TEXT, content TEXT)")
    conn.commit()
    conn.close()
    foreign_before = foreign.read_bytes()
    try:
        extract_beam_records(foreign)
        raise AssertionError("non-BEAM source must raise ValueError")
    except ValueError as exc:
        assert "working_memory" in str(exc)
    assert foreign.read_bytes() == foreign_before


def test_extract_is_read_only_on_clean_wal_and_pending_wal(tmp_path):
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    clean = make_beam_db(clean_dir / "beam.db", wal=True)
    clean_before = _digest_tree(clean_dir)
    extraction = extract_beam_records(clean)
    assert extraction.extracted == 6
    assert _digest_tree(clean_dir) == clean_before
    assert sorted(path.name for path in clean_dir.iterdir()) == ["beam.db"]

    dirty_dir = tmp_path / "dirty"
    dirty_dir.mkdir()
    dirty = dirty_dir / "beam.db"
    script = (
        "import os, sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1])\n"
        "c.execute('PRAGMA journal_mode=WAL')\n"
        "c.execute('PRAGMA wal_autocheckpoint=0')\n"
        "c.execute('CREATE TABLE working_memory (id TEXT, content TEXT, source TEXT, "
        "timestamp TEXT, session_id TEXT, importance REAL, metadata_json TEXT)')\n"
        "c.execute(\"INSERT INTO working_memory VALUES ('wal-1', 'Pending WAL memory.', "
        "'conversation', '2026-01-01T00:00:00', 's', 0.5, '{}')\")\n"
        "c.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", script, str(dirty)], check=True)
    assert (dirty_dir / "beam.db-wal").stat().st_size > 0
    dirty_before = _digest_tree(dirty_dir)
    extraction = extract_beam_records(dirty)
    assert [record.content for record in extraction.records] == ["Pending WAL memory."]
    assert _digest_tree(dirty_dir) == dirty_before


def test_migrate_to_v3_storage_is_idempotent_and_source_unchanged(tmp_path):
    source = make_beam_db(tmp_path / "beam.db")
    source_before = _digest_tree(tmp_path)
    target_path = tmp_path / "target.db"
    storage = PythonMemoryStorage(str(target_path))
    try:
        first = migrate_beam_to_storage(source, storage, namespace="migrated")
        assert first["ok"] is True
        assert first["source_unchanged"] is True
        assert first["migrated"] == 6
        assert first["skipped_duplicates"] == 0
        assert first["counts"] == {
            "working_memory": 4,
            "episodic_memory": 1,
            "canonical_facts": 1,
        }
        assert storage.count("migrated") == 6

        rows = storage.list_memories(namespace="migrated", limit=100)
        contents = {row["content"] for row in rows}
        assert "User is Ada Lovelace." in contents
        assert "identity/name: Ada Lovelace" in contents
        assert "Summary: the plan was reviewed and tests were scheduled." in contents

        identity_row = next(row for row in rows if row["content"] == "User is Ada Lovelace.")
        envelope = json.loads(identity_row["context"])
        assert envelope["format"] == ENVELOPE_FORMAT
        assert envelope["kind"] == "identity"
        assert envelope["session_id"] == "session-a"
        assert envelope["scope"] == "global"
        assert envelope["importance_raw"] == 0.95
        assert envelope["source_table"] == "working_memory"

        second = migrate_beam_to_storage(source, storage, namespace="migrated")
        assert second["migrated"] == 0
        assert second["would_migrate"] == 0
        assert second["skipped_duplicates"] == 6
        assert storage.count("migrated") == 6

        dry = migrate_beam_to_storage(source, storage, namespace="migrated", dry_run=True)
        assert dry["dry_run"] is True
        assert dry["migrated"] == 0
        assert dry["skipped_duplicates"] == 6
        assert storage.count("migrated") == 6
    finally:
        storage.close()
    # The source database itself stayed byte-identical and gained no sidecars.
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_before["beam.db"]
    assert not (tmp_path / "beam.db-wal").exists()
    assert not (tmp_path / "beam.db-shm").exists()


def test_migrate_accepts_v4_signature_and_passes_structured_fields(tmp_path):
    source = make_beam_db(tmp_path / "beam.db")
    calls: list[dict] = []

    class V4Target:
        def remember(
            self,
            content,
            namespace,
            importance,
            kind=None,
            scope=None,
            session_id=None,
            source=None,
            metadata=None,
            valid_until=None,
            superseded_by=None,
            created_at=None,
            access_count=None,
            last_accessed=None,
        ):
            calls.append(
                {
                    "content": content,
                    "namespace": namespace,
                    "importance": importance,
                    "kind": kind,
                    "scope": scope,
                    "session_id": session_id,
                    "source": source,
                    "metadata": metadata,
                    "valid_until": valid_until,
                    "superseded_by": superseded_by,
                    "created_at": created_at,
                    "access_count": access_count,
                    "last_accessed": last_accessed,
                }
            )
            return {"success": True}

    result = migrate_beam_to_storage(source, V4Target(), namespace="unified")
    assert result["migrated"] == 6
    by_content = {call["content"]: call for call in calls}
    identity = by_content["User is Ada Lovelace."]
    assert identity["kind"] == "identity"
    assert identity["scope"] == "global"
    assert identity["session_id"] == "session-a"
    assert identity["importance"] == 10
    assert identity["metadata"] == {"origin": "chat", "stable": True}
    assert identity["valid_until"] == _epoch("2099-01-01T00:00:00")
    assert identity["access_count"] == 4
    assert "context" not in identity  # not accepted by this v4 signature
    assert by_content["The office espresso machine is on floor 2."]["superseded_by"] == "fact-2"


def test_cli_dry_run_writes_nothing_and_real_run_migrates(tmp_path):
    source = make_beam_db(tmp_path / "beam.db")
    target = tmp_path / "target.db"
    before = _digest_tree(tmp_path)
    code = main(["--source", str(source), "--target", str(target), "--dry-run"])
    assert code == 0
    assert not target.exists()
    assert _digest_tree(tmp_path) == before

    code = main(["--source", str(source), "--target", str(target), "--namespace", "cli-ns"])
    assert code == 0
    storage = PythonMemoryStorage(str(target))
    try:
        assert storage.count("cli-ns") == 6
    finally:
        storage.close()

    target_before = _digest_tree(tmp_path)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(
            ["--source", str(source), "--target", str(target), "--namespace", "cli-ns", "--dry-run"]
        )
    assert code == 0
    dry_report = json.loads(out.getvalue())
    assert dry_report["dry_run"] is True
    assert dry_report["migrated"] == 0
    assert dry_report["skipped_duplicates"] == 6
    assert _digest_tree(tmp_path) == target_before

    bad = main(["--source", str(tmp_path / "missing.db"), "--target", str(target)])
    assert bad == 1


def test_extract_minimal_working_memory_table(tmp_path):
    db = tmp_path / "minimal.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE working_memory (id TEXT, content TEXT, importance REAL)")
    conn.execute(
        "INSERT INTO working_memory VALUES (?, ?, ?)",
        ("min-1", "Minimal legacy row.", 0.35),
    )
    conn.commit()
    conn.close()
    extraction = extract_beam_records(db)
    assert extraction.tables == ("working_memory",)
    assert extraction.counts == {
        "working_memory": 1,
        "episodic_memory": 0,
        "canonical_facts": 0,
    }
    record = extraction.records[0]
    assert record.id == "min-1"
    assert record.kind == "fact"
    assert record.scope == "session"
    assert record.importance == 4
    assert record.importance_raw == 0.35
    assert record.metadata == {}
    assert record.created_at is None
    assert extraction.warnings["invalid_timestamp"] == 1


def test_migration_into_real_v4_storage_preserves_timestamps_and_superseded_by(tmp_path):
    source = tmp_path / "beam.db"
    target = tmp_path / "v4.db"
    conn = sqlite3.connect(source)
    conn.execute(
        "CREATE TABLE working_memory ("
        "id TEXT PRIMARY KEY, content TEXT, source TEXT, timestamp TEXT, "
        "session_id TEXT, importance REAL, metadata_json TEXT, valid_until TEXT, "
        "superseded_by TEXT, scope TEXT, recall_count INTEGER, last_recalled TEXT)"
    )
    conn.execute(
        "INSERT INTO working_memory VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "old-1",
            "Legacy superseded deploy port is 7001.",
            "user",
            "2025-01-15T12:00:00Z",
            "s1",
            0.8,
            "{}",
            None,
            "new-2",
            "global",
            7,
            "2025-02-01T00:00:00Z",
        ),
    )
    conn.execute(
        "INSERT INTO working_memory VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "new-2",
            "Active deploy port is 8002.",
            "user",
            "2025-03-01T12:00:00Z",
            "s1",
            0.9,
            "{}",
            None,
            None,
            "global",
            3,
            None,
        ),
    )
    conn.commit()
    conn.close()

    storage = PythonMemoryStorage(str(target))
    try:
        report = migrate_beam_to_storage(source, storage, namespace="default")
        assert report["migrated"] == 2
        recalled = storage.recall("deploy port", namespace="default")
        assert len(recalled) == 1
        assert "8002" in recalled[0]["content"]
        all_rows = storage.recall("deploy port", namespace="default", include_superseded=True)
        old_row = next(r for r in all_rows if "7001" in r["content"])
        assert old_row["superseded_by"] == "new-2"
        assert old_row["access_count"] == 7
        assert int(old_row["created_at"]) == 1736942400
    finally:
        storage.close()
