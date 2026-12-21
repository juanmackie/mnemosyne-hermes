"""Regression checks for the Python-runtime hardening fixes.

Runs two ways:

    python3 tests/test_python_hardening.py     # plain asserts, no pytest needed
    pytest tests/test_python_hardening.py      # if pytest is available

Covers the bugs that were fixed, each of which used to silently misbehave:
  * recall() treating '%'/'_' in a query as LIKE wildcards
  * DATABASE_URL being used verbatim as a SQLite file path
"""

import hashlib
import os
import random
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from mnemosyne_lite.db_path import resolve_db_path
from mnemosyne_lite.plan import fallback_terms, fold_accesses, plan_consolidation
from mnemosyne_lite.redact import redact_capture_secrets
from mnemosyne_lite.schema import (
    MIGRATABLE_SCHEMA_VERSIONS,
    MIGRATIONS,
    SCHEMA_VERSION,
    actions_from,
)
from mnemosyne_lite.storage import PythonMemoryStorage, StorageSchemaError
from mnemosyne_lite.tools import call_tool

# The lite store's exact column list. Anything else is a foreign database
# (notably the mnemosyne-memory
# engine's 24-column `memories`).
LEGACY_MEMORIES_DDL = (
    "CREATE TABLE memories ("
    "id TEXT PRIMARY KEY, content TEXT NOT NULL, namespace TEXT NOT NULL, "
    "importance INTEGER DEFAULT 5, context TEXT, summary TEXT, keywords TEXT, "
    "created_at REAL DEFAULT 0, access_count INTEGER DEFAULT 0, last_accessed REAL)"
)


def _sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def test_access_folding_is_a_pure_batch_aggregation():
    batches = [("a", "b"), ("a",), ("b", "c", "a")]
    assert fold_accesses(batches) == {"a": 3, "b": 2, "c": 1}
    assert batches == [("a", "b"), ("a",), ("b", "c", "a")]


def test_consolidation_plan_deduplicates_delete_ids_without_mutation():
    ids = ["b", "c", "b"]
    assert plan_consolidation(ids).delete_ids == ("b", "c")
    assert ids == ["b", "c", "b"]


def test_sync_turn_skip_policy_and_capture_are_stable():
    with tempfile.TemporaryDirectory() as d:
        store = PythonMemoryStorage(os.path.join(d, "sync.db"))
        for arguments in (
            {"user_text": "remember me", "execution_context": "cron"},
            {"user_text": "remember me", "speaker": "assistant"},
            {"user_text": "remember me", "policy_owner": "other"},
            {"user_text": "   "},
        ):
            assert call_tool(store, "mnemosyne_sync_turn", arguments)["status"] == "skipped"
        assert store.count() == 0
        result = call_tool(store, "mnemosyne_sync_turn", {"user_text": "keep this"})
        assert result["status"] == "captured"
        assert store.recall("keep")[0]["context"] == "sync_turn"
        store.close()


def test_sync_turn_retry_of_the_same_turn_is_idempotent():
    """A retried turn is one memory, and the retry points at the original row."""
    with tempfile.TemporaryDirectory() as d:
        store = PythonMemoryStorage(os.path.join(d, "sync.db"))
        text = "deploy the widget to production"
        first = call_tool(store, "mnemosyne_sync_turn", {"user_text": text})
        assert first["status"] == "captured"
        assert store.count() == 1

        retry = call_tool(store, "mnemosyne_sync_turn", {"user_text": text})
        assert retry["status"] == "duplicate"
        assert retry["synced"] is False
        assert retry["source_memory_id"] == first["source_memory_id"]
        assert store.count() == 1

        # A different namespace and different text are different turns, and
        # still capture exactly as they did before.
        other_ns = call_tool(
            store, "mnemosyne_sync_turn", {"user_text": text, "namespace": "other"}
        )
        assert other_ns["status"] == "captured"
        other_text = call_tool(store, "mnemosyne_sync_turn", {"user_text": "deploy the gadget"})
        assert other_text["status"] == "captured"
        assert store.count() == 3

        # The comparison runs on the stored (redacted) text, so a retry of a
        # turn that carried a credential is still recognised as a duplicate
        # instead of writing the same text a second time.
        secret = "token=ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
        first_secret = call_tool(store, "mnemosyne_sync_turn", {"user_text": f"rotate {secret}"})
        retry_secret = call_tool(store, "mnemosyne_sync_turn", {"user_text": f"rotate {secret}"})
        assert first_secret["status"] == "captured"
        assert retry_secret["status"] == "duplicate"
        assert retry_secret["source_memory_id"] == first_secret["source_memory_id"]
        assert store.count() == 4
        store.close()


def test_remember_redacts_credentials_before_persistence():
    """A credential in captured text must not reach the row, index or recall."""
    planted = (
        "The webhook token aB3dE5gH7jK9mN2pQ4rS6tU8vW0xY1zA3bC5 must never persist. "
        "The run id is run_20261115_mnemosyne_report_12345678. "
        "api_key=ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0 "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9c2VjcmV0cGF5bG9hZA "
        "password=hunter2hunter2hunter2 "
        "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEA -----END RSA PRIVATE KEY-----"
    )
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "secrets.db")
        store = PythonMemoryStorage(path)
        memory_id = store.remember(planted, "ns", 5)["id"]
        with closing(sqlite3.connect(path)) as conn:
            stored = conn.execute(
                "SELECT content FROM memories WHERE id = ?", (memory_id,)
            ).fetchone()[0]
        for secret in (
            "aB3dE5gH7jK9mN2pQ4rS6tU8vW0xY1zA3bC5",
            "ghp_",
            "eyJhbGciOiJIUzI1NiJ9",
            "hunter2hunter2hunter2",
            "MIIEowIBAAKCAQEA",
        ):
            assert secret not in stored, secret
        assert stored.count("[REDACTED]") >= 5, stored
        # Identifier-shaped neighbours are not secrets and must survive verbatim.
        assert "run_20261115_mnemosyne_report_12345678" in stored
        # Recall must not hand the secret back either.
        recalled = store.recall("webhook", max_results=5)
        assert recalled and "aB3dE5gH7jK9mN2pQ4rS6tU8vW0xY1zA3bC5" not in recalled[0]["content"]
        store.close()


def test_redaction_leaves_ordinary_text_byte_identical():
    """Only credential shapes change; prose and code identifiers do not."""
    for sample in (
        "The meeting moved to Thursday at 15:00 in room 4B.",
        "def calculate_total(items): return sum(item.price for item in items)",
        "SELECT id, content FROM memories WHERE namespace = 'default';",
        "commit 4f9c2ab1 fixed the retry loop",
        "Use `tokenize()` before comparing tokens.",
        "a_very_long_descriptive_function_name_used_for_parity",
    ):
        assert redact_capture_secrets(sample) == sample


def test_prefetch_fallback_terms_are_unique_and_bounded():
    assert fallback_terms("Alpha alpha beta cat 12345") == ("alpha", "beta", "12345")
    assert len(fallback_terms(" ".join(f"word{i}" for i in range(20)))) == 8


def test_recall_count_predicates_stay_in_parity_for_seeded_queries():
    with tempfile.TemporaryDirectory() as d:
        store = PythonMemoryStorage(os.path.join(d, "parity.db"))
        samples = ["alpha beta", "beta gamma", "alpha gamma", "delta alpha"]
        for i in range(40):
            store.remember(samples[i % len(samples)], "ns" if i % 2 else "other", i % 11)
        rng = random.Random(824)
        for _ in range(50):
            term = rng.choice(["alpha", "beta", "gamma", "delta", "omega", "***"])
            ns = rng.choice([None, "ns", "other"])
            importance = rng.choice([None, 0, 5, 9])
            count = store.count_matching(term, namespace=ns, min_importance=importance)
            assert count == len(
                store.recall(term, namespace=ns, min_importance=importance, max_results=100)
            )
        store.close()


def test_schema_migration_table_covers_supported_version_edges():
    assert tuple((source, target) for source, target, _ in MIGRATIONS) == (
        (0, 1),
        (1, 2),
        (2, 3),
        (3, 4),
    )
    assert SCHEMA_VERSION == PythonMemoryStorage.SCHEMA_VERSION == 4
    assert (
        MIGRATABLE_SCHEMA_VERSIONS
        == PythonMemoryStorage.MIGRATABLE_SCHEMA_VERSIONS
        == (
            0,
            1,
            2,
            3,
        )
    )
    assert actions_from(0) == (
        "create_memories",
        "create_fts",
        "rebuild_fts",
        "remove_content_lower",
        "add_v4_columns",
        "rebuild_recall_keys",
    )
    assert actions_from(2) == ("remove_content_lower", "add_v4_columns", "rebuild_recall_keys")
    assert actions_from(3) == ("add_v4_columns", "rebuild_recall_keys")
    assert actions_from(4) == ()


def _columns(path):
    with closing(sqlite3.connect(path)) as conn:
        return [row[1] for row in conn.execute("PRAGMA table_info(memories)")]


def test_recall_treats_wildcards_literally():
    with tempfile.TemporaryDirectory() as d:
        s = PythonMemoryStorage(os.path.join(d, "m.db"))
        s.remember("alpha beta", "ns", 5)
        s.remember("100% cotton", "ns", 5)
        s.remember("under_score", "ns", 5)
        assert len(s.recall("%", namespace="ns")) == 1
        assert len(s.recall("_", namespace="ns")) == 1
        assert len(s.recall("100%", namespace="ns")) == 1
        s.close()


def test_recall_matches_fts_tokens_with_a_literal_fallback():
    """recall() is full-text search, with a literal scan for punctuation-only queries.

    This replaces a test that asserted recall() matched LIKE substring
    semantics. It does not any more: FTS5 matches tokens, folds case and
    diacritics, and ranks by BM25. A query with no letter or digit has no token
    to match, so it falls back to the literal substring scan over `content`.
    """
    with tempfile.TemporaryDirectory() as d:
        s = PythonMemoryStorage(os.path.join(d, "m.db"))
        for i, text in enumerate(
            [
                "Café MÜNCHEN project",
                "100% cotton",
                "under_score",
                "back\\slash",
                "MixedCASE Alpha",
                "xylophone",
            ]
        ):
            s.remember(text, "ns", 5 + i)

        def found(query):
            return {m["content"] for m in s.recall(query, namespace="ns", max_results=50)}

        # Whole tokens match, case-insensitively on either side.
        assert found("project") == {"Café MÜNCHEN project"}
        assert found("PROJECT") == {"Café MÜNCHEN project"}
        assert found("alpha") == {"MixedCASE Alpha"}
        assert found("ALPHA") == {"MixedCASE Alpha"}
        assert found("xylophone") == {"xylophone"}
        assert found("XYLOPHONE") == {"xylophone"}
        # FTS5's unicode61 tokenizer folds diacritics too, so the unaccented
        # spelling finds the accented row. The old ASCII-only scan did not.
        assert found("munchen") == {"Café MÜNCHEN project"}
        assert found("cafe") == {"Café MÜNCHEN project"}
        # A substring of a token is not a match: this used to be a substring scan.
        assert found("al") == set()
        assert found("MÜNCH") == set()
        # A query with no letter or digit has no token, so it stays literal.
        assert found("%") == {"100% cotton"}
        assert found("_") == {"under_score"}
        assert found("\\") == {"back\\slash"}
        assert found("100%") == {"100% cotton"}
        # A miss is an empty result, not an error.
        assert found("zzzqqqnomatch") == set()
        s.close()


def test_fresh_schema_does_not_duplicate_memory_content():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "m.db")
        s = PythonMemoryStorage(path)
        assert "content_lower" not in _columns(path)
        s.close()


def test_storage_reuses_one_connection_per_thread():
    import threading

    with tempfile.TemporaryDirectory() as d:
        s = PythonMemoryStorage(os.path.join(d, "m.db"))
        s.remember("alpha beta", "ns", 5)
        main_conn = s._conn()
        assert s._conn() is main_conn, "connection must be reused, not reopened"
        seen = {}

        def worker(k):
            try:
                seen[k] = s._conn()
                s.remember(f"worker {k} note", "ns", 5)
            finally:
                s.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert seen[0] is not seen[1], "connections must not be shared across threads"
        assert seen[0] is not main_conn
        assert s.count("ns") == 3
        s.close()


def test_buffered_access_counts_are_exact_and_flushed():
    """recall() defers access counts; they must still land, exactly."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "m.db")
        s = PythonMemoryStorage(path)
        s.remember("alpha beta", "ns", 5)

        s.recall("alpha", namespace="ns")
        s.recall("alpha", namespace="ns")
        # Two hits of one memory inside one buffer must count twice, not once.
        assert s.list_memories("ns")[0]["access_count"] == 2

        s.recall("alpha", namespace="ns")
        s.close()  # close() must flush rather than drop
        verifier = PythonMemoryStorage(path)
        try:
            assert verifier.list_memories("ns")[0]["access_count"] == 3
        finally:
            verifier.close()

        # Reads never write to SQLite: heavy recall workloads fold counts in
        # memory and flush them cleanly on close()/writes without growing the
        # raw batch list unboundedly.
        s2 = PythonMemoryStorage(path)
        writes: list[str] = []
        s2._conn().set_trace_callback(
            lambda sql: (
                writes.append(sql)
                if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                else None
            )
        )
        for _ in range(s2.ACCESS_FLUSH_HITS + 10):
            s2.recall("alpha", namespace="ns")
        s2._conn().set_trace_callback(None)
        assert writes == [], f"reads must not write to SQLite, saw: {writes[:3]}"
        assert len(s2._pending()) < s2.ACCESS_FLUSH_DISTINCT
        s2.close()
        verifier = PythonMemoryStorage(path)
        try:
            assert verifier.list_memories("ns")[0]["access_count"] == 3 + s2.ACCESS_FLUSH_HITS + 10
        finally:
            verifier.close()


def test_resolve_db_path_rejects_non_sqlite():
    old = os.environ.get("DATABASE_URL")
    try:
        os.environ.pop("DATABASE_URL", None)
        assert resolve_db_path("/explicit.db") == "/explicit.db"
        os.environ["DATABASE_URL"] = "sqlite:///tmp/x.db"
        assert resolve_db_path() == "/tmp/x.db"
        os.environ["DATABASE_URL"] = "/plain.db"
        assert resolve_db_path() == "/plain.db"
        os.environ["DATABASE_URL"] = "postgres://host/db"
        try:
            resolve_db_path()
        except ValueError:
            pass
        else:
            raise AssertionError("non-sqlite DATABASE_URL must be rejected")
    finally:
        if old is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old


def test_resolve_db_path_boundaries():
    old = os.environ.get("DATABASE_URL")
    try:
        os.environ.pop("DATABASE_URL", None)
        assert resolve_db_path() == os.path.expanduser("~/.mnemosyne-lite/mnemosyne.db")
        os.environ["DATABASE_URL"] = "file:///tmp/x.db"
        assert resolve_db_path() == "/tmp/x.db"
        for value in (":memory:", "sqlite://", "sqlite:///:memory:"):
            os.environ["DATABASE_URL"] = value
            try:
                resolve_db_path()
            except ValueError:
                pass
            else:
                raise AssertionError(f"{value} must be rejected")
        try:
            resolve_db_path(":memory:")
        except ValueError:
            pass
        else:
            raise AssertionError("an explicit :memory: path must be rejected")
    finally:
        if old is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old


def test_lite_declared_refusals():
    with tempfile.TemporaryDirectory() as d:
        try:
            PythonMemoryStorage(":memory:")
        except ValueError:
            pass
        else:
            raise AssertionError(":memory: must be rejected")
        store = PythonMemoryStorage(str(Path(d) / "refusals.db"))
        try:
            try:
                store.remember("x" * 100_001, "ns", 5)
            except ValueError:
                pass
            else:
                raise AssertionError("content over 100000 characters must be rejected")
            assert store.remember("x" * 100_000, "ns", 5)["success"]
            try:
                store.list_memories(sort_by="bogus")
            except ValueError:
                pass
            else:
                raise AssertionError("an unknown sort_by must be rejected")
        finally:
            store.close()


def test_foreign_schemas_are_refused_without_writing():
    """A database that is not a lite store is refused byte-identically.

    Classification must reject a foreign file before the persistent WAL switch
    or any migration DDL. A live engine bank must not acquire lite columns.
    """
    with tempfile.TemporaryDirectory() as d:
        cases = {}

        p = os.path.join(d, "no_namespace.db")
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, created_at REAL)")
        c.execute("INSERT INTO memories VALUES ('a', 'row', 1.0)")
        c.commit()
        c.close()
        cases["memories without namespace"] = p

        p = os.path.join(d, "engine_shaped.db")
        c = sqlite3.connect(p)
        c.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, namespace TEXT, "
            "importance REAL, memory_type TEXT, tags TEXT, embedding BLOB, updated_at REAL)"
        )
        c.execute(
            "INSERT INTO memories (id, content, namespace) VALUES ('b', 'live', 'agent:hermes')"
        )
        c.commit()
        c.close()
        cases["engine-shaped with namespace"] = p

        p = os.path.join(d, "newer.db")
        c = sqlite3.connect(p)
        c.execute("PRAGMA user_version = 99")
        c.commit()
        c.close()
        cases["newer sentinel"] = p

        p = os.path.join(d, "not_sqlite.db")
        with open(p, "wb") as fh:
            fh.write(b"this file is not a sqlite database, not even close")
        cases["not a sqlite file"] = p

        for label, path in cases.items():
            before, wal_before = _sha(path), os.path.exists(path + "-wal")
            try:
                PythonMemoryStorage(path)
            except StorageSchemaError:
                pass
            else:
                raise AssertionError(f"{label}: foreign database was accepted")
            assert _sha(path) == before, f"{label}: file was modified"
            assert os.path.exists(path + "-wal") == wal_before, f"{label}: WAL sidecar appeared"


def test_migration_rolls_back_atomically():
    """A migration that fails part-way leaves the store exactly as it was."""
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "legacy.db")
        c = sqlite3.connect(db)
        c.execute(LEGACY_MEMORIES_DDL)
        c.execute("INSERT INTO memories (id, content, namespace) VALUES ('x', 'Hello World', 'ns')")
        c.commit()
        c.close()

        # Fail during migration by making the index step invalid.
        with mock.patch.object(
            PythonMemoryStorage,
            "INDEXES",
            ["CREATE INDEX IF NOT EXISTS bogus ON memories(no_such_column)"],
        ):
            try:
                PythonMemoryStorage(db)
            except sqlite3.Error:
                pass
            else:
                raise AssertionError("a failing index migration must raise")

        c = sqlite3.connect(db)
        try:
            columns = [row[1] for row in c.execute("PRAGMA table_info(memories)")]
            assert columns == list(PythonMemoryStorage.V3_MEMORY_COLUMNS), columns
            assert c.execute("PRAGMA user_version").fetchone()[0] == 0, (
                "sentinel survived the rollback"
            )
            assert c.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
            assert c.execute("SELECT content FROM memories").fetchone()[0] == "Hello World"
        finally:
            c.close()


def test_legacy_store_migrates_and_stamps_schema_version():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "legacy.db")
        c = sqlite3.connect(db)
        c.execute(LEGACY_MEMORIES_DDL)
        c.execute("INSERT INTO memories (id, content, namespace) VALUES ('x', 'Hello World', 'ns')")
        c.commit()
        c.close()

        s = PythonMemoryStorage(db)
        assert s.recall("hello", namespace="ns")[0]["id"] == "x"
        s.close()
        c = sqlite3.connect(db)
        try:
            assert (
                c.execute("PRAGMA user_version").fetchone()[0] == PythonMemoryStorage.SCHEMA_VERSION
            )
            assert [row[1] for row in c.execute("PRAGMA table_info(memories)")] == list(
                PythonMemoryStorage.MEMORY_COLUMNS
            )
            assert len([name for name in os.listdir(d) if name.endswith(".bak")]) == 1
        finally:
            c.close()
        # Re-opening a migrated store must stay a no-op, not a re-migration.
        s = PythonMemoryStorage(db)
        s.close()


def test_v1_store_gains_the_full_text_index():
    """A store written before the index (user_version=1) migrates on open.

    The index must be built over the existing corpus inside the same
    transaction as the version bump. A store that opened at the new version
    with an empty index would silently return nothing for text it contains,
    which is worse than refusing to open it.
    """
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "v1.db")
        # A v1 store with the old content_lower column and no FTS objects.
        c = sqlite3.connect(path)
        c.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL, "
            "namespace TEXT NOT NULL, importance INTEGER DEFAULT 5, context TEXT, "
            "summary TEXT, keywords TEXT, created_at REAL DEFAULT 0, "
            "access_count INTEGER DEFAULT 0, last_accessed REAL, content_lower TEXT)"
        )
        c.execute(
            "INSERT INTO memories (id, content, content_lower, namespace, importance, created_at) "
            "VALUES ('v1', 'legacy xylophone row', 'legacy xylophone row', 'ns', 5, 1.0)"
        )
        c.execute("PRAGMA user_version = 1")
        c.commit()
        c.close()

        s = PythonMemoryStorage(path)
        try:
            assert s._conn().execute("PRAGMA user_version").fetchone()[0] == 4
            assert "content_lower" not in _columns(path)
            assert s.count() == 1
            # The existing row is searchable, so the index was built, not just
            # declared.
            assert [r["id"] for r in s.recall("xylophone", namespace="ns")] == ["v1"]
            # And it stays live: the insert trigger indexes new rows.
            s.remember("fresh xylophone row", "ns", 5)
            assert len(s.recall("xylophone", namespace="ns")) == 2
            # Re-opening a migrated store is a no-op, not a re-migration.
            s.close()
            again = PythonMemoryStorage(path)
            try:
                assert again.count() == 2
                assert again._conn().execute("PRAGMA user_version").fetchone()[0] == 4
            finally:
                again.close()
        finally:
            s.close()


def test_v2_store_migrates_with_existing_full_text_index():
    """Upgrade the frozen c928a03 schema, including its FTS and content indexes."""
    fixture = Path(__file__).with_name("fixtures") / "lite-v2.sql"
    obsolete_indexes = {
        "idx_memories_recall",
        "idx_memories_rank",
        "idx_memories_lower_null",
    }
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "v2.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(fixture.read_text(encoding="utf-8"))
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(memories)")}
            assert obsolete_indexes <= indexes
            assert conn.execute("SELECT rowid FROM memories ORDER BY rowid").fetchall() == [
                (5,),
                (17,),
                (42,),
            ]
            assert conn.execute(
                "SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'zeppelin'"
            ).fetchall() == [(17,)]
            original_rows = conn.execute(
                "SELECT id, content, namespace, importance, context, summary, keywords, "
                "created_at, access_count, last_accessed FROM memories ORDER BY id"
            ).fetchall()

        store = PythonMemoryStorage(str(path))
        try:
            conn = store._conn()
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
            assert "content_lower" not in _columns(path)
            migrated_rows = [
                tuple(row)
                for row in conn.execute(
                    "SELECT id, content, namespace, importance, context, summary, keywords, "
                    "created_at, access_count, last_accessed FROM memories ORDER BY id"
                )
            ]
            assert migrated_rows == original_rows
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(memories)")}
            assert obsolete_indexes.isdisjoint(indexes)
            assert [
                row[2] for row in conn.execute("PRAGMA index_info(idx_memories_ns_created)")
            ] == ["namespace", "created_at"]
            backups = list(Path(d).glob("v2.db.pre-v4.*.bak"))
            assert len(backups) == 1
            with closing(sqlite3.connect(backups[0])) as backup:
                assert backup.execute("PRAGMA user_version").fetchone()[0] == 2
                assert "content_lower" in _columns(backups[0])
                assert backup.execute("SELECT * FROM memories ORDER BY id").fetchall() == [
                    (*row, row[1].lower()) for row in original_rows
                ]
                assert obsolete_indexes <= {
                    row[1] for row in backup.execute("PRAGMA index_list(memories)")
                }

            assert {row["id"] for row in store.recall("xylophone")} == {"v2-a", "v2-c"}
            assert [row["id"] for row in store.recall("zeppelin", namespace="ns")] == ["v2-b"]
            fresh = store.remember("Fresh xylophone delta", "ns", 5)
            assert {row["id"] for row in store.recall("xylophone", namespace="ns")} == {
                "v2-a",
                fresh["id"],
            }
            conn.execute("UPDATE memories SET content = 'Updated marimba beta' WHERE id = 'v2-b'")
            conn.execute("DELETE FROM memories WHERE id = 'v2-c'")
            conn.commit()
            assert store.recall("zeppelin") == []
            assert [row["id"] for row in store.recall("marimba")] == ["v2-b"]
            assert {row["id"] for row in store.recall("xylophone")} == {"v2-a", fresh["id"]}
            # rank=1 also checks that the index agrees with its external content.
            conn.execute(
                "INSERT INTO memories_fts(memories_fts, rank) VALUES('integrity-check', 1)"
            )
            conn.commit()
        finally:
            store.close()

        again = PythonMemoryStorage(str(path))
        try:
            assert again.count() == 3
            assert [row["id"] for row in again.recall("marimba")] == ["v2-b"]
            assert list(Path(d).glob("v2.db.pre-v4.*.bak")) == backups
        finally:
            again.close()


def test_v2_upgrade_rebuilds_an_index_with_stale_columns():
    fixture = Path(__file__).with_name("fixtures") / "lite-v2.sql"
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "v2.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(fixture.read_text(encoding="utf-8"))
            conn.execute("DROP INDEX idx_memories_ns_created")
            conn.execute(
                "CREATE INDEX idx_memories_ns_created ON memories(namespace, importance, created_at)"
            )
            conn.commit()

        store = PythonMemoryStorage(str(path))
        try:
            assert [
                row[2]
                for row in store._conn().execute("PRAGMA index_info(idx_memories_ns_created)")
            ] == ["namespace", "created_at"]
            assert [row["id"] for row in store.recall("zeppelin", namespace="ns")] == ["v2-b"]
        finally:
            store.close()


def test_v2_migration_rolls_back_the_table_swap_and_fts_objects():
    fixture = Path(__file__).with_name("fixtures") / "lite-v2.sql"
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "v2.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(fixture.read_text(encoding="utf-8"))
            schema = conn.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY name"
            ).fetchall()
            rows = conn.execute("SELECT rowid, * FROM memories ORDER BY id").fetchall()

        with mock.patch.object(
            PythonMemoryStorage,
            "INDEXES",
            ("CREATE INDEX IF NOT EXISTS bogus ON memories(no_such_column)",),
        ):
            try:
                PythonMemoryStorage(str(path))
            except sqlite3.OperationalError as exc:
                assert "no_such_column" in str(exc)
            else:
                raise AssertionError("a failing v2 migration must raise")

        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
            assert conn.execute("SELECT rowid, * FROM memories ORDER BY id").fetchall() == rows
            assert (
                conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
                == schema
            )
            assert conn.execute(
                "SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'zeppelin'"
            ).fetchall() == [(17,)]


def test_crashed_v2_migration_rebuilds_fts_before_declaring_v3():
    """A crash between the swap commit and the rebuild commit must self-heal.

    VACUUM cannot run inside the migration transaction, so the version stays at
    2 until the post-VACUUM rebuild commits. This is that window: a v3-shaped
    table stamped v2 with a desynchronised FTS index.
    """
    fixture = Path(__file__).with_name("fixtures") / "lite-v2.sql"
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "v2.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(fixture.read_text(encoding="utf-8"))
        migrated = PythonMemoryStorage(str(path))
        migrated.close()
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA user_version = 2")
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('delete-all')")
            conn.commit()

        recovered = PythonMemoryStorage(str(path))
        try:
            assert recovered._conn().execute("PRAGMA user_version").fetchone()[0] == 4
            assert [row["id"] for row in recovered.recall("zeppelin")] == ["v2-b"]
        finally:
            recovered.close()


def test_v2_table_swap_preserves_foreign_key_references():
    fixture = Path(__file__).with_name("fixtures") / "lite-v2.sql"
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "v2.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(fixture.read_text(encoding="utf-8"))
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                "CREATE TABLE memory_links (memory_id TEXT REFERENCES memories(id) ON DELETE CASCADE)"
            )
            conn.execute("INSERT INTO memory_links VALUES ('v2-a')")
            conn.commit()

        store = PythonMemoryStorage(str(path))
        try:
            conn = store._conn()
            assert [tuple(row) for row in conn.execute("SELECT * FROM memory_links")] == [("v2-a",)]
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert store.count() == 3
        finally:
            store.close()


def test_wal_stays_bounded_under_sustained_writes():
    """wal_autocheckpoint=0 must not mean an unbounded WAL.

    The counter was stored on self but read from self._local, so the modulo
    never matched and nothing checkpointed until close() (a 281MB WAL next to a
    36KB database was measured).
    """
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "wal.db")
        s = PythonMemoryStorage(db)
        blob = "x" * 4000
        sizes = []
        for i in range(400):
            s.remember(f"{blob}-{i}", "ns", 5)
            if i % 100 == 99:
                wal = db + "-wal"
                sizes.append(os.path.getsize(wal) if os.path.exists(wal) else 0)
        s.close()
        bound = PythonMemoryStorage.WAL_CHECKPOINT_BYTES * 2
        assert max(sizes) <= bound, f"WAL grew to {max(sizes)} bytes (bound {bound})"
        assert len(sizes) == 4, "expected four size samples"
        s2 = PythonMemoryStorage(db)
        try:
            assert s2.count() == 400
        finally:
            s2.close()


def test_write_path_keeps_the_full_text_index_compact():
    """One memory per commit must not leave the FTS index in many b-trees.

    FTS5 writes one b-tree per committed transaction and every query opens,
    scans and merges each of them, so an index left at its automerge steady
    state (12-19 segments after a few thousand single-row commits, measured)
    charges every selective recall a fixed per-segment cost. The merge pass on
    the write path is what keeps that count from growing; recall() is correct
    either way, which is why this needs its own assertion.
    """

    def segments(store):
        return (
            store._conn()
            .execute("SELECT COUNT(DISTINCT segid) FROM memories_fts_idx")
            .fetchone()[0]
        )

    interval = PythonMemoryStorage.FTS_MERGE_INTERVAL
    with tempfile.TemporaryDirectory() as d:
        store = PythonMemoryStorage(os.path.join(d, "compact.db"))
        try:
            assert segments(store) == 0
            for i in range(interval * 2):
                store.remember(f"Segment probe {i} xylophone", "ns", 5)
            # The second pass lands on the last write, so the index is one
            # b-tree: the rows are small enough for one pass's page budget.
            assert segments(store) == 1
            assert store.count() == interval * 2
            assert store.count_matching("xylophone") == interval * 2
            assert len(store.recall("xylophone", max_results=100)) == 100
            conn = store._conn()
            # rank=1: the index must still agree with its external content.
            conn.execute(
                "INSERT INTO memories_fts(memories_fts, rank) VALUES('integrity-check', 1)"
            )
            conn.commit()
            # A merge rewrites the index, never a row, so a memo entry that
            # survived it must still be served.
            before = store.recall("xylophone", max_results=3)
            assert [row["id"] for row in store.recall("xylophone", max_results=3)] == [
                row["id"] for row in before
            ]
        finally:
            store.close()


def test_idle_store_does_not_burn_cpu():
    """The WAL drain must sleep, not poll.

    A store that has been written to keeps a background drain thread alive for
    as long as it is open. A fixed short poll in that thread was measured
    burning 27-31ms of CPU per idle second -- about 3% of a core, forever, per
    open store -- so it waits on the write signal instead.
    """
    with tempfile.TemporaryDirectory() as d:
        store = PythonMemoryStorage(os.path.join(d, "idle.db"))
        try:
            for i in range(40):
                store.remember(f"Idle probe {i} with enough text to take a page", "ns", 5)
            time.sleep(0.2)  # let any in-flight drain pass finish
            # Minimum of three one-second windows: process_time covers every
            # thread, so a noisy runner adds unrelated CPU to any single sample.
            # A real busy-wait polls in every window, so the minimum still sees it.
            samples = []
            for _ in range(3):
                start = time.process_time()
                time.sleep(1.0)
                samples.append((time.process_time() - start) * 1000)
            idle_ms = min(samples)
            assert idle_ms < 15, (
                f"idle store burned {idle_ms:.1f}ms of CPU in one idle second "
                f"(samples ms: {[round(s, 1) for s in samples]})"
            )
        finally:
            store.close()


def test_concurrent_cold_opens_succeed():
    """16 simultaneous cold opens used to crash at construction (9/16)."""
    import threading

    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "race.db")
        barrier = threading.Barrier(16)
        errors, opened = [], []

        def worker(i):
            barrier.wait()
            try:
                s = PythonMemoryStorage(db)
                s.remember(f"memory {i}", "ns", 5)
                s.close()
                opened.append(i)
            except Exception as e:  # noqa: BLE001 - reported below
                errors.append(f"{type(e).__name__}: {e}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"cold-start contention failed: {errors[:3]}"
        assert len(opened) == 16
        s = PythonMemoryStorage(db)
        try:
            assert s.count() == 16
        finally:
            s.close()


def test_dedup_removes_only_exact_duplicates():
    """Maintenance must not delete memories that merely share a 50-char prefix."""
    with tempfile.TemporaryDirectory() as d:
        s = PythonMemoryStorage(os.path.join(d, "dedup.db"))
        prefix = "Q3 revenue was 12% and the pipeline looked healthy across every region in EMEA "
        s.remember(prefix + "north", "ns", 5)
        s.remember(prefix + "south", "ns", 7)
        s.remember("identical text", "ns", 3)
        s.remember("identical text", "ns", 9)
        s.remember("identical text", "other", 5)

        preview = s.consolidate()
        assert preview["duplicate_groups"] >= 1, "prefix twins should be proposed"
        assert preview["exact_duplicate_groups"] == 1
        assert preview["removed"] == 0, "a dry run must not delete"
        assert preview["candidates"], "a dry run must show what would go"

        result = s.consolidate(auto_apply=True)
        assert result["removed"] == 1, result
        rows = s.list_memories(limit=50)
        kept = {(m["content"], m["namespace"]) for m in rows}
        assert (prefix + "north", "ns") in kept and (prefix + "south", "ns") in kept
        assert ("identical text", "other") in kept, "other namespace must be untouched"
        survivor = [m for m in rows if m["content"] == "identical text" and m["namespace"] == "ns"]
        assert len(survivor) == 1 and survivor[0]["importance"] == 9, "keep the most important row"
        s.close()


def test_cli_refuses_missing_store_and_accepts_trailing_db_path():
    """Read commands must not fabricate a database at a mistyped path.

    `mnemosyne-lite list --db-path /typo/x.db` used to create the directory and
    empty store, then report "0 memories".
    """
    from mnemosyne_lite import cli

    with tempfile.TemporaryDirectory() as d:
        missing = os.path.join(d, "sub", "missing.db")
        assert cli.main(["--db-path", missing, "list"]) == 1
        assert not os.path.exists(missing), "a read command created a database"

        db = os.path.join(d, "cli.db")
        assert cli.main(["--db-path", db, "init"]) == 0
        # --db-path AFTER the subcommand must work too (argparse used to reject it).
        assert (
            cli.main(["remember", "--db-path", db, "--content", "hello", "--namespace", "ns"]) == 0
        )
        assert cli.main(["recall", "--db-path", db, "--query", "hello"]) == 0
        s = PythonMemoryStorage(db)
        try:
            assert s.count() == 1
        finally:
            s.close()


def test_recall_cache_invalidates_on_writes_and_flushes():
    """The recall candidate cache must never serve stale results.

    Pins the interaction between the search cache and the storage safety work:
    a local write, an access-count flush (which UPDATEs rows but changes no
    searchable content), and a concurrent writer must each be handled correctly.
    """
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "cache.db")
        s = PythonMemoryStorage(db)
        for i in range(5):
            s.remember(f"note about widgets number {i}", "ns", 5 + i)

        first = [r["id"] for r in s.recall("widgets", max_results=10)]
        assert first == [r["id"] for r in s.recall("widgets", max_results=10)], (
            "cache changed a stable result"
        )

        s.remember("another widgets note", "ns", 9)
        assert len(s.recall("widgets", max_results=10)) == 6, "local write not seen"

        for _ in range(3):
            s.recall("widgets", max_results=10)
        s.list_memories(sort_by="access")  # applies the buffered access counts
        after_flush = [r["id"] for r in s.recall("widgets", max_results=10)]
        assert len(after_flush) == 6, "access-count flush changed the result set"

        other = sqlite3.connect(db)
        other.execute(
            "INSERT INTO memories (id, content, namespace, importance, created_at) "
            "VALUES ('zz', 'another widgets row', 'ns', 1, 1.0)"
        )
        other.commit()
        other.close()
        assert len(s.recall("widgets", max_results=10)) == 7, "concurrent write not seen"

        # The cache must not become a separate source of truth for content.
        # Use the unique token "3" so this assertion continues to test a
        # targeted row even if multi-token matching semantics change.
        assert len(s.recall("3", max_results=10)) == 1
        s.close()


def test_refusal_corpus_if_available():
    """Opt-in: run the foreign-schema guard against a real engine-bank corpus.

    CI has no such corpus, so this skips unless the directory exists. On a host
    that has one it is the check that matters: every bank must be refused
    byte-identically. Point it somewhere else with MNEMOSYNE_BANK_CORPUS.

    Measured on the dev host (AFS_166): 137 banks, all 24-column with a
    namespace column, 137/137 refused, 0 bytes changed, 0 WAL sidecars.
    """
    import glob
    import shutil

    base = os.environ.get("MNEMOSYNE_BANK_CORPUS") or os.path.expanduser("~/.mnemosyne")
    if not os.path.isdir(base):
        print(f"skip: no bank corpus at {base} (set MNEMOSYNE_BANK_CORPUS)")
        return
    banks = sorted(glob.glob(os.path.join(base, "*.db")))
    if not banks:
        print(f"skip: {base} contains no *.db files")
        return
    lite_shapes = (
        list(PythonMemoryStorage.MEMORY_COLUMNS),
        list(PythonMemoryStorage.PRE_V3_MEMORY_COLUMNS),
    )
    refused = 0
    with tempfile.TemporaryDirectory() as d:
        for i, src in enumerate(banks):
            dst = os.path.join(d, f"{i:04d}.db")
            shutil.copy2(src, dst)  # never open the original
            before = _sha(dst)
            try:
                PythonMemoryStorage(dst)
            except StorageSchemaError:
                refused += 1
                assert _sha(dst) == before, f"{src} was modified by a refusal"
                assert not os.path.exists(dst + "-wal"), f"{src} left a WAL sidecar"
                continue
            # An accepted file must really be a lite store (a fresh/legacy one).
            assert _columns(dst) in lite_shapes, f"{src} was accepted but is not a lite store"
    print(f"corpus check: {refused}/{len(banks)} banks refused byte-identically")


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} checks passed")
