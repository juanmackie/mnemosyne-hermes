"""The lite store's declared state machine, driven end to end.

`src/mnemosyne_lite/state.py` is the one classifier; the storage open path and
`mnemosyne-lite doctor`/`diagnostics` must never disagree about what a file is.
These tests are that agreement, plus the two properties that matter when a store
is suspect: classification writes nothing, and a report always answers instead
of raising.

Each fixture is built from a real file, and the CLI tests call `cli.main`, so the
parser, path resolution and rendering are exercised too.

Runs two ways:

    python tests/test_lite_state.py
    pytest tests/test_lite_state.py
"""

import contextlib
import hashlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import textwrap

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import mnemosyne_lite  # noqa: E402
import mnemosyne_lite.cli as CLI  # noqa: E402
from mnemosyne_lite import state  # noqa: E402
from mnemosyne_lite.storage import PythonMemoryStorage, StorageError  # noqa: E402
from mnemosyne_lite.tools import call_tool  # noqa: E402

V2_FIXTURE = pathlib.Path(__file__).with_name("fixtures") / "lite-v2.sql"


def _run(argv, stdin_text=""):
    out, err = io.StringIO(), io.StringIO()
    saved_stdin = sys.stdin
    sys.stdin = io.StringIO(stdin_text)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = CLI.main(argv)
    finally:
        sys.stdin = saved_stdin
    return code, out.getvalue(), err.getvalue()


def _init(directory, name="memory.db"):
    path = str(pathlib.Path(directory) / name)
    assert _run(["--db-path", path, "init"])[0] == 0
    return path


def _sqldb(path, script):
    conn = sqlite3.connect(path)
    try:
        conn.executescript(script)
        conn.commit()
    finally:
        conn.close()
    return str(path)


def _digest(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _listing(directory):
    return sorted(os.listdir(directory))


def _directory_modes_unenforced():
    """True where chmod cannot make a directory unwritable (Windows, root)."""
    return not hasattr(os, "geteuid") or os.geteuid() == 0


def _skip(reason):
    """Skip under a test runner; in plain-script mode, say so and move on."""
    try:
        import pytest
    except ImportError:
        print(f"skip: {reason}")
        return
    pytest.skip(reason)


def _legacy_store(directory, version=2):
    """The frozen v2 schema, stamped at `version` so any legacy edge is testable."""
    path = str(pathlib.Path(directory) / f"legacy-v{version}.db")
    conn = sqlite3.connect(path)
    try:
        conn.executescript(V2_FIXTURE.read_text(encoding="utf-8"))
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()
    return path


def _foreign_tables(directory):
    return _sqldb(
        str(pathlib.Path(directory) / "foreign.db"),
        "CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT);",
    )


def _foreign_columns(directory):
    return _sqldb(
        str(pathlib.Path(directory) / "narrow.db"),
        "CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, created_at REAL);",
    )


def _not_sqlite(directory):
    path = pathlib.Path(directory) / "notes.txt"
    path.write_text("this is not a database\n", encoding="utf-8")
    return str(path)


def _blocked_fixtures(directory):
    """Every refused state, each backed by a real file and its expected detail."""
    newer = _init(directory, "newer.db")
    stamp(newer, 999)
    unrecognised = _init(directory, "unrecognised.db")
    # A version this release neither writes nor migrates: the sentinel is out
    # of the range 0..SCHEMA_VERSION, so it is not merely "newer".
    stamp(unrecognised, -1)
    return [
        (state.StoreState.NEWER, newer),
        (state.StoreState.UNRECOGNISED, unrecognised),
        (state.StoreState.FOREIGN, _foreign_tables(directory)),
        (state.StoreState.FOREIGN, _foreign_columns(directory)),
        (state.StoreState.NOT_SQLITE, _not_sqlite(directory)),
    ]


def stamp(path, version):
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()


def test_every_state_has_a_severity_exit_code_and_remedy():
    """A new state is not usable until it has a severity, remedy and exit code."""
    assert set(state.SEVERITY) == set(state.StoreState)
    assert set(state.EXIT_CODES) == set(state.Severity)
    assert all(state.next_actions_for(value, "/tmp/example.db") for value in state.StoreState)
    # A hint must target the store the report describes, not the default one.
    assert "/tmp/a b.db" in state.next_actions_for(state.StoreState.MISSING, "/tmp/a b.db")[0]
    names = [value.value for value in state.StoreState]
    assert len(names) == len(set(names))

    assert state.EXIT_CODES[state.Severity.OK] == 0
    assert state.EXIT_CODES[state.Severity.ATTENTION] == 1
    assert state.EXIT_CODES[state.Severity.BLOCKED] == 2

    for value in state.StoreState:
        report = state.StoreReport(path="p", state=value, detail="d")
        assert report.exit_code == state.EXIT_CODES[state.SEVERITY[value]]
        assert report.severity is state.SEVERITY[value]
        assert isinstance(report.next_actions, tuple)


def test_missing_store_is_reported_without_creating_it():
    with tempfile.TemporaryDirectory() as d:
        db = str(pathlib.Path(d) / "nested" / "memory.db")
        code, out, err = _run(["--db-path", db, "doctor"])
        assert (code, err) == (1, ""), (code, err)
        assert "State:   missing (attention)" in out, out
        assert f"mnemosyne-lite --db-path {db} init" in out, out
        # A health report must not create the file or its parent directory.
        assert not os.path.exists(db)
        assert not os.path.exists(os.path.dirname(db))

        code, out, err = _run(["--db-path", db, "doctor", "--format", "json"])
        report = json.loads(out)
        assert code == 1
        assert report["state"] == "missing" and report["exists"] is False
        assert not os.path.exists(db)


def test_empty_file_is_empty_state_not_a_broken_store():
    with tempfile.TemporaryDirectory() as d:
        db = str(pathlib.Path(d) / "empty.db")
        pathlib.Path(db).touch()
        report = state.inspect(db)
        assert report.state is state.StoreState.EMPTY, report
        assert report.exit_code == 1
        assert report.next_actions == (f"mnemosyne-lite --db-path {db} init",)
        # Opening it for use is what creates the schema; the report did not.
        store = PythonMemoryStorage(db)
        store.close()
        assert state.inspect(db).state is state.StoreState.CURRENT


def test_current_store_reports_ok_and_live_internals():
    with tempfile.TemporaryDirectory() as d:
        db = _init(d)
        assert _run(["--db-path", db, "remember", "--content", "state machine"])[0] == 0

        code, out, err = _run(["--db-path", db, "doctor"])
        assert (code, err) == (0, ""), (code, err)
        assert "State:   current (ok)" in out, out

        code, out, err = _run(["--db-path", db, "diagnostics", "--format", "json"])
        assert code == 0, (code, err)
        diag = json.loads(out)
        assert diag["state"] == "current" and diag["state_severity"] == "ok", diag
        assert diag["memory_count"] == 1 and diag["schema_version"] == 4, diag
        assert diag["schema_target"] == 4, diag
        assert diag["version"] == mnemosyne_lite.__version__, diag
        assert diag["wal"] is True and diag["journal_mode"].lower() == "wal", diag


def test_legacy_store_reports_the_upgrade_it_will_do():
    with tempfile.TemporaryDirectory() as d:
        legacy = {}
        for version in (0, 1, 2):
            db = legacy[version] = _legacy_store(d, version)
            before = _digest(db)
            report = state.inspect(db)
            assert report.state is state.StoreState.LEGACY, (version, report)
            assert report.schema_version == version, report
            assert report.exit_code == 1
            assert report.migrations, report
            assert "pre-v4" in report.detail, report.detail
            assert report.next_actions == (f"mnemosyne-lite --db-path {db} init",)
            # Reporting an upgrade must not perform it.
            assert _digest(db) == before, version

        db = legacy[2]
        code, out, err = _run(["--db-path", db, "doctor", "--format", "json"])
        legacy = json.loads(out)
        assert code == 1
        assert legacy["state"] == "legacy" and legacy["schema_version"] == 2
        assert legacy["migrations"] == [
            "remove_content_lower",
            "add_v4_columns",
            "rebuild_recall_keys",
        ], legacy
        assert legacy["schema_target"] == 4

        # `diagnostics` reports the state; it must not migrate on the user's behalf.
        code, out, err = _run(["--db-path", db, "diagnostics", "--format", "json"])
        assert code == 1
        assert json.loads(out)["state"] == "legacy"
        assert state.inspect(db).state is state.StoreState.LEGACY


def test_blocked_states_answer_without_a_traceback_and_refuse_to_open():
    with tempfile.TemporaryDirectory() as d:
        for expected, path in _blocked_fixtures(d):
            report = state.inspect(path)
            assert report.state is expected, (expected, report)
            assert report.exit_code == 2, report
            assert report.detail.lower().endswith("nothing was modified."), report.detail
            assert report.readable is (expected is not state.StoreState.NOT_SQLITE)

            code, out, err = _run(["--db-path", path, "doctor"])
            assert code == 2 and err == "", (expected, code, err)
            assert f"State:   {expected.value} (blocked)" in out, out

            code, out, err = _run(["--db-path", path, "diagnostics", "--format", "json"])
            assert code == 2 and err == "", (expected, code, err)
            assert json.loads(out)["state"] == expected.value

            # The open path and the report must tell the same story: same state,
            # same message, and a refusal rather than a fabricated empty store.
            try:
                PythonMemoryStorage(path).close()
            except StorageError as exc:
                assert str(exc) == report.detail, (expected, str(exc), report.detail)
            else:
                raise AssertionError(f"{expected} opened for use")


def test_unrecognised_and_newer_sentinels_are_distinct_states():
    with tempfile.TemporaryDirectory() as d:
        newer = _init(d, "newer.db")
        stamp(newer, 999)
        unrecognised = _init(d, "odd.db")
        stamp(unrecognised, -1)

        assert "newer Mnemosyne" in state.inspect(newer).detail
        assert "unrecognised user_version=-1" in state.inspect(unrecognised).detail
        assert state.inspect(newer).state is not state.inspect(unrecognised).state


def test_directory_and_missing_file_are_reported_not_raised():
    with tempfile.TemporaryDirectory() as d:
        report = state.inspect(d)
        assert report.state is state.StoreState.NOT_SQLITE, report
        assert "is a directory" in report.detail, report.detail
        assert report.exists is True


def test_directory_open_for_use_is_a_storage_error():
    """Opening a directory must be the declared StorageError, not sqlite's own.

    inspect() already reports a directory as a state; the open-for-use path is
    the one the CLI takes, and a raw sqlite3.OperationalError there reached the
    user as a traceback.
    """
    with tempfile.TemporaryDirectory() as d:
        try:
            PythonMemoryStorage(d)
        except StorageError as exc:
            assert "cannot open" in str(exc), exc
        else:
            raise AssertionError("a directory must be refused as StorageError")


def test_locked_store_is_a_transient_state():
    with tempfile.TemporaryDirectory() as d:
        db = _sqldb(str(pathlib.Path(d) / "plain.db"), "CREATE TABLE t (x);")
        holder = sqlite3.connect(db)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            report = state.inspect(db, busy_timeout_ms=100)
            assert report.state is state.StoreState.LOCKED, report
            assert report.exit_code == 2 and report.sqlite_error, report
            assert "retry" in report.next_actions[0], report.next_actions
        finally:
            holder.rollback()
            holder.close()
        # The lock is the only difference: once released it is a real verdict.
        assert state.inspect(db).state is state.StoreState.FOREIGN


def test_wal_store_on_a_read_only_directory_is_still_current():
    """A clean WAL store needs no sidecars to be classified: no false refusal.

    Opening such a store `mode=ro` makes SQLite build `-shm`/`-wal`, which fails
    on a read-only filesystem and would be reported as "not a SQLite database".
    """
    if _directory_modes_unenforced():
        _skip("the directory mode is not enforced for this user")
        return
    with tempfile.TemporaryDirectory() as d:
        db = _init(d)
        before = _digest(db)
        os.chmod(d, 0o555)
        try:
            report = state.inspect(db)
            assert report.state is state.StoreState.CURRENT, report
            assert report.exit_code == 0, report
            assert _listing(d) == ["memory.db"], _listing(d)
            assert _digest(db) == before
        finally:
            os.chmod(d, 0o755)


def test_crashed_wal_store_falls_back_to_the_last_checkpoint():
    """A pending WAL needs -shm; without write access, report the checkpoint.

    Regression: the read-only open failed with "unable to open database file",
    which was reported as `not-sqlite` — a false verdict for a good store. The
    fallback must either read the WAL or say the state came from the checkpoint.
    """
    if _directory_modes_unenforced():
        _skip("the directory mode is not enforced for this user")
        return
    with tempfile.TemporaryDirectory() as d:
        crashed = textwrap.dedent(
            """
            import os, sqlite3
            conn = sqlite3.connect("crashed.db")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
            conn.execute("INSERT INTO memories VALUES ('a', 'x')")
            conn.commit()
            os._exit(0)  # leave -wal and -shm behind, like a killed writer
            """
        )
        subprocess.run([sys.executable, "-c", crashed], cwd=d, check=True)
        db = str(pathlib.Path(d) / "crashed.db")
        assert os.path.exists(db + "-wal"), _listing(d)
        os.remove(db + "-shm")  # a read-only reader would have to recreate it
        os.chmod(d, 0o555)
        try:
            report = state.inspect(db)
        finally:
            os.chmod(d, 0o755)
        assert report.state is not state.StoreState.NOT_SQLITE, report
        if "pending WAL" in report.detail:
            # The schema lives in the WAL, so the last checkpoint has no tables.
            assert report.state is state.StoreState.EMPTY, report
        else:
            # This platform allowed a read-only read through the WAL.
            assert report.state is state.StoreState.FOREIGN, report


def test_truncated_store_is_refused_with_the_sqlite_error():
    """A damaged store is `not-sqlite` with SQLite's own words, not a blank refusal."""
    with tempfile.TemporaryDirectory() as d:
        db = _init(d)
        store = PythonMemoryStorage(db)
        try:
            for i in range(60):
                store.remember(f"truncation fixture {i} " + "x" * 100, "default", 5)
        finally:
            store.close()
        size = os.path.getsize(db)
        with open(db, "r+b") as handle:
            handle.truncate(size // 2)
        before = _digest(db)
        report = state.inspect(db)
        assert report.state is state.StoreState.NOT_SQLITE, report
        assert "malformed" in (report.sqlite_error or ""), report
        assert "Nothing was modified" in report.detail, report
        assert _digest(db) == before


def test_lock_reaches_the_open_path_as_a_retriable_error():
    """`_init_schema_resilient` retries on the message `_is_lock_error` reads.

    The predicate moved into `state.py`; this keeps the open path's contract to
    re-raise a lock as OperationalError with the sqlite text intact.
    """
    with tempfile.TemporaryDirectory() as d:
        db = _sqldb(str(pathlib.Path(d) / "plain.db"), "CREATE TABLE t (x);")
        holder = sqlite3.connect(db)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            candidate = PythonMemoryStorage.__new__(PythonMemoryStorage)
            candidate.db_path = db
            conn = sqlite3.connect(db, timeout=0.1)
            try:
                try:
                    candidate._classify_schema(conn)
                except sqlite3.OperationalError as exc:
                    assert "locked" in str(exc).lower(), exc
                else:
                    raise AssertionError("a locked store was classified, not deferred")
            finally:
                conn.close()
        finally:
            holder.rollback()
            holder.close()


def test_diagnostics_answers_missing_and_empty_without_creating_anything():
    with tempfile.TemporaryDirectory() as d:
        missing = str(pathlib.Path(d) / "nested" / "none.db")
        code, out, err = _run(["--db-path", missing, "diagnostics", "--format", "json"])
        assert (code, err) == (1, ""), (code, err)
        assert json.loads(out)["state"] == "missing"
        assert not os.path.exists(os.path.dirname(missing))

        empty = str(pathlib.Path(d) / "empty.db")
        pathlib.Path(empty).touch()
        code, out, err = _run(["--db-path", empty, "diagnostics", "--format", "json"])
        assert (code, err) == (1, ""), (code, err)
        diag = json.loads(out)
        assert diag["state"] == "empty" and diag["memory_count"] is None, diag
        # A diagnostic must not initialize the schema it is reporting on.
        assert state.inspect(empty).state is state.StoreState.EMPTY


def test_classification_never_writes_a_byte():
    """Every state is decided read-only, including the ones it refuses."""
    with tempfile.TemporaryDirectory() as d:
        paths = [_init(d, "current.db"), _legacy_store(d, 2)]
        paths += [path for _state, path in _blocked_fixtures(d)]
        for path in paths:
            before = _digest(path)
            listing = _listing(os.path.dirname(path))
            state.inspect(path)
            assert _digest(path) == before, path
            assert _listing(os.path.dirname(path)) == listing, path


def test_doctor_json_shape_is_stable_across_states():
    with tempfile.TemporaryDirectory() as d:
        expected_keys = {
            "db_path",
            "state",
            "severity",
            "exit_code",
            "detail",
            "exists",
            "size_bytes",
            "readable",
            "schema_version",
            "schema_target",
            "migrations",
            "next_actions",
            "sqlite_error",
        }
        paths = [_init(d, "current.db"), _legacy_store(d, 2)]
        paths += [path for _state, path in _blocked_fixtures(d)]
        paths.append(str(pathlib.Path(d) / "absent.db"))
        for path in paths:
            code, out, err = _run(["--db-path", path, "doctor", "--format", "json"])
            report = json.loads(out)
            assert set(report) == expected_keys, (path, set(report))
            assert report["exit_code"] == code, (path, code, report)
            assert err == "", (path, err)


def test_status_is_an_alias_for_doctor():
    with tempfile.TemporaryDirectory() as d:
        db = _init(d)
        code, out, err = _run(["--db-path", db, "status", "--format", "json"])
        assert (code, err) == (0, ""), (code, err)
        assert json.loads(out)["state"] == "current"


def test_capture_skips_name_the_rule_that_fired():
    """`status` stays stable; `reason` tells an agent whether to retry."""
    with tempfile.TemporaryDirectory() as d:
        store = PythonMemoryStorage(str(pathlib.Path(d) / "sync.db"))
        try:
            cases = {
                "execution_context": {"user_text": "x", "execution_context": "cron"},
                "speaker": {"user_text": "x", "speaker": "assistant"},
                "policy_owner": {"user_text": "x", "policy_owner": "mnemosyne-rust"},
                "blank_text": {"user_text": "  \n"},
            }
            for reason, arguments in cases.items():
                result = call_tool(store, "mnemosyne_sync_turn", arguments)
                assert result["status"] == "skipped", (reason, result)
                assert result["synced"] is False, (reason, result)
                assert result["reason"] == reason, (reason, result)
            assert store.count() == 0

            captured = call_tool(store, "mnemosyne_sync_turn", {"user_text": "keep this"})
            assert captured["status"] == "captured" and "reason" not in captured
            duplicate = call_tool(store, "mnemosyne_sync_turn", {"user_text": "keep this"})
            assert duplicate["status"] == "duplicate" and "reason" not in duplicate
            assert duplicate["source_memory_id"] == captured["source_memory_id"]
        finally:
            store.close()


if __name__ == "__main__":
    tests = [value for key, value in sorted(globals().items()) if key.startswith("test_")]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} checks passed")
