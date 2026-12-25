"""Contract tests for the shared cross-surface workflows in mnemosyne_lite.ops.

Every helper here is exercised at its real boundary: real SQLite files created
through PythonMemoryStorage, real backup/restore round-trips, and the declared
skip/redaction/normalization rules. No mocks except where a failed verification
path would otherwise be impossible to produce with a valid file.

Runs with pytest.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import mnemosyne_lite.ops as ops  # noqa: E402
from mnemosyne_lite import state  # noqa: E402
from mnemosyne_lite.storage import PythonMemoryStorage, StorageError  # noqa: E402


def _seed_store(path: Path, *contents: str, namespace: str = "ns", importance: int = 5) -> Path:
    store = PythonMemoryStorage(str(path))
    try:
        for content in contents:
            store.remember(content, namespace, importance)
    finally:
        store.close()
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rows(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute("SELECT content FROM memories ORDER BY content")]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Constants and read-only access
# --------------------------------------------------------------------------- #


def test_constants_declare_the_shared_policy_values() -> None:
    assert frozenset({"cron", "flush", "subagent", "background", "skill_loop"}) == (
        ops.DEFAULT_SKIP_CONTEXTS
    )
    assert ops.SQLITE_HEADER == b"SQLite format 3\x00"


def test_ro_uri_percent_encodes_special_characters_and_opens_read_only(tmp_path: Path) -> None:
    special = _seed_store(tmp_path / "space #hash?q.db", "special path fact")

    uri = ops.ro_uri(str(special))
    assert uri.startswith("file:/")
    assert uri.endswith("?mode=ro")
    query_start = uri.rindex("?mode=ro")
    assert "?" not in uri[:query_start]
    assert "#" not in uri
    assert " " not in uri
    assert "%20" in uri and "%23" in uri and "%3F" in uri

    conn = ops.open_readonly_sqlite(str(special))
    try:
        assert conn.execute("SELECT content FROM memories").fetchone()[0] == "special path fact"
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("INSERT INTO memories (id, content) VALUES ('x', 'y')")
    finally:
        conn.close()


def test_open_readonly_sqlite_refuses_missing_files_without_creating_them(tmp_path: Path) -> None:
    missing = tmp_path / "nested" / "missing.db"
    with pytest.raises(FileNotFoundError):
        ops.open_readonly_sqlite(str(missing))
    assert not missing.exists()
    assert not missing.parent.exists()


def test_open_existing_refuses_missing_store_and_creates_nothing(tmp_path: Path) -> None:
    missing = tmp_path / "nested" / "missing.db"
    with pytest.raises(StorageError) as excinfo:
        ops.open_existing(str(missing))
    message = str(excinfo.value)
    assert "no Mnemosyne database at" in message
    assert "nothing was created" in message
    assert "mnemosyne-lite init" in message
    assert not missing.exists()
    assert not missing.parent.exists()


def test_open_existing_refuses_blocked_states_with_report_detail(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(foreign)
    try:
        conn.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT)")
        conn.commit()
    finally:
        conn.close()
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a database")
    newer = tmp_path / "newer.db"
    conn = sqlite3.connect(newer)
    try:
        conn.execute("PRAGMA user_version=999")
        conn.commit()
    finally:
        conn.close()

    for path in (foreign, corrupt, newer):
        before = _digest(path)
        report = state.inspect(str(path))
        with pytest.raises(StorageError) as excinfo:
            ops.open_existing(str(path))
        assert str(excinfo.value) == report.detail
        assert _digest(path) == before


def test_open_existing_opens_current_and_empty_stores(tmp_path: Path) -> None:
    current = _seed_store(tmp_path / "current.db", "existing fact")
    store = ops.open_existing(str(current))
    try:
        assert [row["content"] for row in store.recall("existing")] == ["existing fact"]
    finally:
        store.close()

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    store = ops.open_existing(str(empty))
    try:
        store.remember("initialized from empty", "ns", 5)
    finally:
        store.close()
    assert state.inspect(str(empty)).state is state.StoreState.CURRENT
    assert _rows(empty) == ["initialized from empty"]


def test_check_db_writable_walks_up_without_creating_anything(tmp_path: Path) -> None:
    immediate = tmp_path / "store.db"
    writable, detail = ops.check_db_writable(str(immediate))
    assert writable is True
    assert "not created yet" in detail
    assert not immediate.exists()

    nested = tmp_path / "a" / "b" / "store.db"
    writable, detail = ops.check_db_writable(str(nested))
    assert writable is True
    assert "will be created" in detail
    assert not (tmp_path / "a").exists()

    existing = tmp_path / "existing.db"
    existing.write_bytes(b"x")
    assert ops.check_db_writable(str(existing)) == (True, f"{existing} (existing file)")

    writable, detail = ops.check_db_writable(str(tmp_path))
    assert writable is False
    assert "is a directory, not a SQLite file" in detail

    assert ops.check_db_writable("") == (False, "DB path could not be resolved")


# --------------------------------------------------------------------------- #
# Snapshot verification, integrity checks, backup and restore
# --------------------------------------------------------------------------- #


def test_verify_snapshot_file_accepts_only_complete_standalone_files(tmp_path: Path) -> None:
    source = _seed_store(tmp_path / "source.db", "snapshot fact")
    backup = tmp_path / "backup.db"
    ops.backup_store(str(source), str(backup))
    assert ops.verify_snapshot_file(str(backup)) is True

    assert ops.verify_snapshot_file(str(tmp_path / "missing.db")) is False
    assert ops.verify_snapshot_file(str(tmp_path)) is False

    short = tmp_path / "short.db"
    short.write_bytes(b"x" * 511)
    assert ops.verify_snapshot_file(str(short)) is False

    text = tmp_path / "text.db"
    text.write_bytes(b"not sqlite" * 100)
    assert ops.verify_snapshot_file(str(text)) is False

    valid_bytes = backup.read_bytes()

    truncated = tmp_path / "truncated.db"
    truncated.write_bytes(valid_bytes[:-16])
    assert ops.verify_snapshot_file(str(truncated)) is False

    counter = tmp_path / "counter.db"
    mutated = bytearray(valid_bytes)
    mutated[24] = (mutated[24] + 1) % 256
    counter.write_bytes(bytes(mutated))
    assert ops.verify_snapshot_file(str(counter)) is False

    sidecar_target = tmp_path / "with-sidecar.db"
    sidecar_target.write_bytes(valid_bytes)
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{sidecar_target}{suffix}")
        sidecar.write_bytes(b"pending")
        assert ops.verify_snapshot_file(str(sidecar_target)) is False
        sidecar.unlink()
    assert ops.verify_snapshot_file(str(sidecar_target)) is True

    link = tmp_path / "link.db"
    try:
        os.symlink(backup, link)
    except OSError:
        pass
    else:
        assert ops.verify_snapshot_file(str(link)) is False


def test_check_integrity_runs_read_only_and_rejects_unknown_pragmas(tmp_path: Path) -> None:
    store = _seed_store(tmp_path / "store.db", "integrity fact")
    assert ops.check_integrity(str(store)) == (True, "ok")
    assert ops.check_integrity(str(store), pragma="quick_check") == (True, "ok")
    with pytest.raises(ValueError):
        ops.check_integrity(str(store), pragma="integrity_check; DROP TABLE memories")

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a database")
    with pytest.raises(sqlite3.DatabaseError):
        ops.check_integrity(str(corrupt))


def test_backup_store_copies_read_only_and_verifies(tmp_path: Path) -> None:
    source = _seed_store(tmp_path / "space #src?store.db", "backup fact one", "backup fact two")
    before = _digest(source)
    destination = tmp_path / "backup #dst?copy.db"

    result = ops.backup_store(str(source), str(destination))

    assert result == {
        "ok": True,
        "source": str(source),
        "backup": str(destination),
        "bytes": destination.stat().st_size,
    }
    assert _digest(source) == before
    assert ops.verify_snapshot_file(str(destination)) is True
    assert ops.check_integrity(str(destination), pragma="quick_check") == (True, "ok")
    assert _rows(destination) == ["backup fact one", "backup fact two"]

    unverified = tmp_path / "unverified.db"
    result = ops.backup_store(str(source), str(unverified), verify=False)
    assert result["ok"] is True and result["bytes"] > 0
    assert _rows(unverified) == ["backup fact one", "backup fact two"]


def test_backup_store_refuses_missing_blocked_same_path_and_missing_parent(tmp_path: Path) -> None:
    destination = tmp_path / "copy.db"
    missing = tmp_path / "missing.db"
    with pytest.raises(StorageError, match="no Mnemosyne database"):
        ops.backup_store(str(missing), str(destination))
    assert not destination.exists()

    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(foreign)
    try:
        conn.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT)")
        conn.commit()
    finally:
        conn.close()
    report = state.inspect(str(foreign))
    with pytest.raises(StorageError) as excinfo:
        ops.backup_store(str(foreign), str(destination))
    assert str(excinfo.value) == report.detail
    assert not destination.exists()

    source = _seed_store(tmp_path / "source.db", "source fact")
    before = _digest(source)
    with pytest.raises(ValueError):
        ops.backup_store(str(source), str(source))
    assert _digest(source) == before

    with pytest.raises(FileNotFoundError):
        ops.backup_store(str(source), str(tmp_path / "absent" / "copy.db"))
    assert _digest(source) == before


def test_backup_store_verify_failure_removes_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _seed_store(tmp_path / "source.db", "source fact")
    destination = tmp_path / "copy.db"
    monkeypatch.setattr(ops, "verify_snapshot_file", lambda path: False)
    with pytest.raises(StorageError, match="verification failed"):
        ops.backup_store(str(source), str(destination))
    assert not destination.exists()

    destination = tmp_path / "copy2.db"
    monkeypatch.setattr(ops, "verify_snapshot_file", lambda path: True)
    monkeypatch.setattr(ops, "check_integrity", lambda *args, **kwargs: (False, "corrupt page"))
    with pytest.raises(StorageError, match="corrupt page"):
        ops.backup_store(str(source), str(destination))
    assert not destination.exists()


def test_restore_store_installs_backup_into_new_nested_destination(tmp_path: Path) -> None:
    source = _seed_store(tmp_path / "source.db", "restore fact")
    backup = tmp_path / "backup #copy?file.db"
    ops.backup_store(str(source), str(backup))
    backup_before = _digest(backup)
    destination = tmp_path / "restored" / "deep" / "store.db"

    result = ops.restore_store(str(backup), str(destination))

    assert result == {
        "ok": True,
        "restored": str(destination),
        "backup": str(backup),
        "safety_backup": None,
    }
    assert destination.is_file()
    assert state.inspect(str(destination)).state is state.StoreState.CURRENT
    assert _rows(destination) == ["restore fact"]
    assert _digest(backup) == backup_before
    assert not list(destination.parent.glob(f"{destination.name}.restore-tmp.*"))


def test_restore_store_over_existing_store_writes_safety_backup_and_cleans_up(
    tmp_path: Path,
) -> None:
    source = _seed_store(tmp_path / "source.db", "restored content")
    backup = tmp_path / "backup.db"
    ops.backup_store(str(source), str(backup))
    destination = _seed_store(tmp_path / "memory.db", "original content")

    backup_before = _digest(backup)
    result = ops.restore_store(str(backup), str(destination))

    assert result["ok"] is True
    assert result["restored"] == str(destination)
    assert result["backup"] == str(backup)
    safety = result["safety_backup"]
    assert safety is not None and Path(safety).is_file()
    assert "pre-restore." in Path(safety).name
    assert _rows(Path(safety)) == ["original content"]
    assert _rows(destination) == ["restored content"]
    assert not list(tmp_path.glob(f"{destination.name}.restore-tmp.*"))
    assert _digest(backup) == backup_before

    second = _seed_store(tmp_path / "second.db", "second original")
    result = ops.restore_store(str(backup), str(second), create_safety_backup=False)
    assert result["safety_backup"] is None
    assert _rows(second) == ["restored content"]
    assert not list(tmp_path.glob(f"{second.name}.pre-restore.*"))


def test_restore_store_refuses_missing_backup_and_bad_destinations_without_touching_them(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "destination.db"
    with pytest.raises(FileNotFoundError):
        ops.restore_store(str(tmp_path / "missing.backup"), str(destination))
    assert not destination.exists()

    source = _seed_store(tmp_path / "source.db", "restore me")
    backup = tmp_path / "backup.db"
    ops.backup_store(str(source), str(backup))

    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(foreign)
    try:
        conn.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT)")
        conn.commit()
    finally:
        conn.close()
    before = _digest(foreign)
    with pytest.raises(StorageError):
        ops.restore_store(str(backup), str(foreign))
    assert _digest(foreign) == before
    assert not list(tmp_path.glob(f"{foreign.name}.pre-restore.*"))

    newer = tmp_path / "newer.db"
    conn = sqlite3.connect(newer)
    try:
        conn.execute("PRAGMA user_version=999")
        conn.commit()
    finally:
        conn.close()
    before = _digest(newer)
    with pytest.raises(StorageError):
        ops.restore_store(str(backup), str(newer))
    assert _digest(newer) == before
    assert not list(tmp_path.glob(f"{newer.name}.pre-restore.*"))


def test_restore_store_refuses_a_non_store_backup_before_replacing_destination(
    tmp_path: Path,
) -> None:
    destination = _seed_store(tmp_path / "memory.db", "keep me")
    before = _digest(destination)
    junk = tmp_path / "junk.db"
    conn = sqlite3.connect(junk)
    try:
        conn.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(StorageError):
        ops.restore_store(str(junk), str(destination))
    assert _digest(destination) == before
    assert _rows(destination) == ["keep me"]
    assert not list(tmp_path.glob(f"{destination.name}.restore-tmp.*"))


def test_restore_store_takes_a_gzipped_dump_and_names_migration_backup_after_destination(
    tmp_path: Path,
) -> None:
    destination = _seed_store(tmp_path / "memory.db", "original content")
    dump = tmp_path / "dump.sql.gz"
    with gzip.open(dump, "wt", encoding="utf-8") as handle:
        handle.write("BEGIN;\n")
        handle.write(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, "
            "namespace TEXT NOT NULL, importance INTEGER DEFAULT 5, context TEXT, "
            "summary TEXT, keywords TEXT, created_at REAL DEFAULT 0, "
            "access_count INTEGER DEFAULT 0, last_accessed REAL);\n"
        )
        handle.write(
            "INSERT INTO memories (id, content, namespace, importance, created_at) "
            "VALUES ('r1', 'from the dump', 'ns', 5, 1.0);\n"
        )
        handle.write("COMMIT;\n")

    result = ops.restore_store(str(dump), str(destination))

    assert result["ok"] is True and result["safety_backup"] is not None
    assert _rows(Path(result["safety_backup"])) == ["original content"]
    assert _rows(destination) == ["from the dump"]
    assert not list(tmp_path.glob(f"{destination.name}.restore-tmp.*"))
    migration_backups = list(tmp_path.glob(f"{destination.name}.pre-v4.*.bak"))
    assert len(migration_backups) == 1
    assert _rows(migration_backups[0]) == ["from the dump"]


def test_restore_store_preserves_page_size_and_live_connection_semantics(tmp_path: Path) -> None:
    live = tmp_path / "live.db"
    backup = tmp_path / "backup.db"
    conn = sqlite3.connect(live)
    try:
        conn.execute("PRAGMA page_size=4096")
        conn.execute("VACUUM")
        conn.commit()
    finally:
        conn.close()
    old = PythonMemoryStorage(str(live))
    old.remember("old content", "ns", 5)
    source = PythonMemoryStorage(str(backup))
    source.remember("restored content", "ns", 5)
    source.close()

    result = ops.restore_store(str(backup), str(live))
    assert result["ok"] is True

    old.remember("after restore", "ns", 5)
    fresh = PythonMemoryStorage(str(live))
    try:
        assert len(fresh.recall("restored")) == 1
        assert {row["content"] for row in fresh.list_memories()} == {
            "restored content",
            "after restore",
        }
    finally:
        fresh.close()
        old.close()


# --------------------------------------------------------------------------- #
# Normalization and capture policy
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("supplied", "expected"),
    [
        (None, 5),
        (0, 0),
        (7, 7),
        (10, 10),
        (0.0, 0),
        (0.5, 5),
        (0.95, 10),
        (1.0, 10),
        ("7", 7),
    ],
)
def test_normalize_importance_accepts_declared_ranges(supplied: object, expected: int) -> None:
    assert ops.normalize_importance(supplied) == expected


@pytest.mark.parametrize("supplied", [True, False, -1, 11, -0.1, 10.1, "abc", object()])
def test_normalize_importance_rejects_bools_and_out_of_range_values(supplied: object) -> None:
    with pytest.raises(ValueError):
        ops.normalize_importance(supplied)


def test_parse_valid_until_handles_dates_offsets_naive_and_epoch() -> None:
    assert ops.parse_valid_until(None) is None
    assert ops.parse_valid_until("") is None
    assert ops.parse_valid_until("   ") is None
    assert ops.parse_valid_until(0) == 0.0
    assert ops.parse_valid_until(123.5) == 123.5
    assert ops.parse_valid_until("123") == 123.0

    day_end = datetime(2020, 1, 1, 23, 59, 59, tzinfo=UTC).timestamp()
    assert ops.parse_valid_until("2020-01-01") == day_end

    utc_moment = datetime(2099, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp()
    assert ops.parse_valid_until("2099-01-01T00:00:00Z") == utc_moment
    assert ops.parse_valid_until("2099-01-01T00:00:00z") == utc_moment

    naive = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp()
    assert ops.parse_valid_until("2024-01-02T03:04:05") == naive

    offset = datetime.fromisoformat("2024-01-02T03:04:05+02:00").timestamp()
    assert ops.parse_valid_until("2024-01-02T03:04:05+02:00") == offset

    for invalid in (True, False, "not-a-date", "2024-13-01"):
        with pytest.raises(ValueError):
            ops.parse_valid_until(invalid)


def test_normalize_kinds_splits_strings_and_passes_other_shapes_through() -> None:
    assert ops.normalize_kinds("turn, fact ,, identity ") == ["turn", "fact", "identity"]
    assert ops.normalize_kinds(" , ") is None
    assert ops.normalize_kinds(["turn"]) == ["turn"]
    assert ops.normalize_kinds(None) is None
    assert ops.normalize_kinds(("summary",)) == ("summary",)


def test_skip_result_shape() -> None:
    assert ops.skip_result("blank_text") == {
        "ok": True,
        "synced": False,
        "status": "skipped",
        "reason": "blank_text",
    }
    assert ops.skip_result("execution_context", "cron") == {
        "ok": True,
        "synced": False,
        "status": "skipped",
        "reason": "execution_context",
        "detail": "cron",
    }
    assert ops.skip_result("some_reason", "")["detail"] == ""


def test_capture_turn_reports_deterministic_skip_order_and_writes_nothing(tmp_path: Path) -> None:
    store = PythonMemoryStorage(str(tmp_path / "turns.db"))
    try:
        assert ops.capture_turn(
            store,
            "",
            namespace="ns",
            execution_context="cron",
            speaker="assistant",
            policy_owner="other",
            ignore_patterns=(".*",),
        ) == ops.skip_result("execution_context", "cron")

        assert ops.capture_turn(
            store,
            "",
            namespace="ns",
            speaker="assistant",
            policy_owner="other",
            ignore_patterns=(".*",),
        ) == ops.skip_result("speaker", "assistant")

        assert ops.capture_turn(
            store, "", namespace="ns", policy_owner="other", ignore_patterns=(".*",)
        ) == ops.skip_result("policy_owner", "other")

        assert ops.capture_turn(
            store, None, namespace="ns", policy_owner="mnemosyne-rust"
        ) == ops.skip_result("policy_owner", "mnemosyne-rust")

        assert ops.capture_turn(store, None, namespace="ns") == ops.skip_result("blank_text")
        assert ops.capture_turn(store, 123, namespace="ns") == ops.skip_result("blank_text")
        assert ops.capture_turn(store, "   ", namespace="ns") == ops.skip_result("blank_text")

        assert ops.capture_turn(
            store, "Secret project code", namespace="ns", ignore_patterns=("^secret",)
        ) == ops.skip_result("ignore_pattern")
        assert store.count() == 0
    finally:
        store.close()


def test_capture_turn_redacts_dedups_and_sets_stored_fields(tmp_path: Path) -> None:
    store = PythonMemoryStorage(str(tmp_path / "turns.db"))
    text = "please sync api_key=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    try:
        first = ops.capture_turn(
            store,
            text,
            namespace="ns",
            session_id="s1",
            scope="global",
            source="sync_turn",
            importance=7,
        )
        assert first["ok"] is True and first["synced"] is True
        assert first["status"] == "captured"
        rows = store.list_memories(namespace="ns", limit=10)
        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == first["source_memory_id"]
        assert "[REDACTED]" in row["content"]
        assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" not in row["content"]
        assert row["kind"] == "turn" and row["scope"] == "global"
        assert row["session_id"] == "s1" and row["importance"] == 7
        assert row["source"] == "sync_turn"

        duplicate = ops.capture_turn(store, text, namespace="ns")
        assert duplicate == {
            "ok": True,
            "synced": False,
            "status": "duplicate",
            "source_memory_id": first["source_memory_id"],
        }
        assert store.count() == 1

        other_namespace = ops.capture_turn(store, text, namespace="other")
        assert other_namespace["synced"] is True
        assert other_namespace["source_memory_id"] != first["source_memory_id"]
        assert store.count() == 2

        empty_owner = ops.capture_turn(store, "plain turn", namespace="ns", policy_owner="")
        assert empty_owner["status"] == "captured"
        named_owner = ops.capture_turn(
            store, "plain turn two", namespace="ns", policy_owner="mnemosyne", speaker="user"
        )
        assert named_owner["status"] == "captured"

        compiled_pattern = ops.capture_turn(
            store,
            "skipme please",
            namespace="ns",
            ignore_patterns=(re.compile("^skipme"),),
        )
        assert compiled_pattern["reason"] == "ignore_pattern"
        single_pattern = ops.capture_turn(
            store, "single pattern skip", namespace="ns", ignore_patterns="^single"
        )
        assert single_pattern["reason"] == "ignore_pattern"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Text table formatting
# --------------------------------------------------------------------------- #


def test_format_rows_table_empty_and_explicit_columns() -> None:
    assert ops.format_rows_table([]) == "No memories found."
    assert ops.format_rows_table([], ("id", "content")) == "No memories found."

    rows: list[dict[str, Any]] = [
        {"a": "x\ny", "b": None, "long_name": ""},
        {"a": "z", "b": 2, "long_name": "ok"},
    ]
    expected = "\n".join(
        [
            "A    B  LONG NAME",
            "---  -  ---------",
            "x y  -  -        ",
            "z    2  ok       ",
        ]
    )
    assert ops.format_rows_table(rows, ("a", "b", "long_name")) == expected


def test_format_rows_table_infers_columns_and_normalizes_headers_and_values() -> None:
    rows: list[dict[str, Any]] = [
        {"memory_id": "m1", "some_field": "v"},
        {"memory_id": "m2", "some_field": None},
    ]
    table = ops.format_rows_table(rows)
    lines = table.splitlines()
    assert lines[0].startswith("MEMORY ID") and "SOME FIELD" in lines[0]
    assert lines[1].startswith("---------") and "----------" in lines[1]
    assert "m1" in lines[2] and "v" in lines[2]
    assert "m2" in lines[3] and "-" in lines[3]

    subset = ops.format_rows_table(
        [{"id": "1", "content": "hello", "extra": "ignored"}], ("content", "id")
    )
    subset_lines = subset.splitlines()
    assert subset_lines[0].rstrip() == "CONTENT  ID"
    assert subset_lines[1] == "-------  --"
    assert subset_lines[2] == "hello    1 "

    falsy = ops.format_rows_table([{"zero": 0, "flag": False, "empty": ""}])
    assert "0" in falsy and "False" in falsy
    assert "-" in falsy.splitlines()[2]

    cr = ops.format_rows_table([{"content": "line1\roverwrite"}])
    assert "\r" not in cr and "line1 overwrite" in cr


def test_backup_store_preserves_existing_destination_on_verify_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src.db"
    dst = tmp_path / "existing.db"
    _seed_store(src, "keep me")
    dst.write_bytes(b"pre-existing destination bytes")

    monkeypatch.setattr(ops, "verify_snapshot_file", lambda _p: False)
    with pytest.raises(StorageError, match="backup verification failed"):
        ops.backup_store(str(src), str(dst), verify=True)

    assert dst.read_bytes() == b"pre-existing destination bytes"
    assert not list(tmp_path.glob("existing.db.backup-tmp.*"))


def test_open_existing_waits_through_transient_lock(tmp_path: Path) -> None:
    import threading
    import time

    db = tmp_path / "locked.db"
    _seed_store(db, "locked memory")
    locked = threading.Event()

    def hold_lock() -> None:
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("BEGIN EXCLUSIVE")
            locked.set()
            time.sleep(0.5)
        finally:
            conn.rollback()
            conn.close()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert locked.wait(timeout=5.0)
        store = ops.open_existing(str(db))
        try:
            assert store.count() == 1
        finally:
            store.close()
    finally:
        holder.join()


def test_restore_store_refuses_same_path_and_corrupt_source_without_orphan_safety_backup(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "dest.db"
    _seed_store(dest, "precious")
    before = dest.read_bytes()

    with pytest.raises(ValueError, match="differ"):
        ops.restore_store(str(dest), str(dest))

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database at all")
    with pytest.raises(StorageError, match="not a valid Mnemosyne backup"):
        ops.restore_store(str(corrupt), str(dest), create_safety_backup=True)

    bad_gz = tmp_path / "bad.sql.gz"
    bad_gz.write_bytes(b"\x1f\x8bnot-actually-gzip")
    with pytest.raises(StorageError, match="not a valid Mnemosyne backup"):
        ops.restore_store(str(bad_gz), str(dest), create_safety_backup=True)

    assert dest.read_bytes() == before
    assert not list(tmp_path.glob("dest.db.pre-restore.*"))
    assert not list(tmp_path.glob("dest.db.restore-tmp.*"))
