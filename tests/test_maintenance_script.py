"""Maintenance-suite regressions: quiet success, loud failure, safe snapshots.

Every test runs the real script in a subprocess against a throwaway database, so
what is asserted is the exit code and the filesystem effect a cron job sees —
not an in-process call that could pass while the CLI is broken.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sqlite3
import stat
import subprocess
import sys
import textwrap
import time

import pytest
import support

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "maintenance" / "mnemosyne-maintain.py"


def make_db(path: pathlib.Path, rows: int = 200) -> pathlib.Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT)")
    con.executemany(
        "INSERT INTO memories (content) VALUES (?)", [(f"memory {i}" * 40,) for i in range(rows)]
    )
    con.commit()
    con.close()
    return path


def run(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={**os.environ, **(env or {})},
    )


def load_module():
    """Import the maintenance script in-process for helper-level tests."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("mnemosyne_maintain", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def hold_exclusive(db: pathlib.Path) -> subprocess.Popen:
    """Take a real EXCLUSIVE lock in another process; return once it holds it."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "con = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=30)\n"
            "con.execute('BEGIN EXCLUSIVE')\n"
            "print('locked', flush=True)\n"
            "time.sleep(60)\n",
            str(db),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "locked"
    return holder


def stop(holder: subprocess.Popen) -> None:
    holder.kill()
    holder.wait(timeout=10)


def test_verify_ok_is_silent(tmp_path):
    db = make_db(tmp_path / "mnemosyne.db")
    result = run("verify", "--db-path", str(db))
    assert result.returncode == 0
    assert result.stdout.strip() == ""


def test_verify_missing_db_fails_without_creating_it(tmp_path):
    db = tmp_path / "absent.db"
    result = run("verify", "--db-path", str(db))
    assert result.returncode == 1
    assert "no database" in result.stderr
    assert not db.exists(), "a read-only command must never invent a database"


def test_backup_is_self_contained_and_row_identical(tmp_path):
    db = make_db(tmp_path / "mnemosyne.db", rows=300)
    backups = tmp_path / "backups"
    result = run("backup", "--db-path", str(db), "--backup-dir", str(backups))
    assert result.returncode == 0
    assert result.stdout.strip() == ""

    made = sorted(backups.iterdir())
    assert len(made) == 1
    snapshot = made[0]
    assert snapshot.suffix == ".db"
    assert not list(backups.glob("*-wal")), "snapshot must not depend on a sidecar WAL"

    con = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 300
    finally:
        con.close()


def test_backup_missing_db_is_a_silent_no_op(tmp_path):
    result = run(
        "backup", "--db-path", str(tmp_path / "absent.db"), "--backup-dir", str(tmp_path / "bk")
    )
    assert result.returncode == 0
    assert result.stdout.strip() == ""


def test_backup_retention_keeps_newest_and_touches_nothing_else(tmp_path):
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    backups = tmp_path / "backups"
    backups.mkdir()
    keep = backups / "manually-placed.db"
    keep.write_bytes(b"not ours")

    for _ in range(4):
        result = run("backup", "--db-path", str(db), "--backup-dir", str(backups), "--keep", "2")
        assert result.returncode == 0, result.stderr

    remaining = [p for p in backups.iterdir() if p.name.startswith("mnemosyne-")]
    assert len(remaining) == 2
    assert keep.exists(), "pruning must only ever remove snapshots this tool wrote"
    for path in remaining:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert con.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 5
        finally:
            con.close()


def test_backup_prune_does_not_count_an_interrupted_placeholder(tmp_path):
    """A killed backup leaves an empty .db reservation and a .partial.

    Retention must not treat the empty reservation as a real snapshot: doing
    so would evict a complete backup to keep a file with no data in it.
    """
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    backups = tmp_path / "backups"
    backups.mkdir()
    real = backups / "mnemosyne-20200101T000000Z.db"
    make_db(real, rows=1)
    os.utime(real, (1_000_000_000, 1_000_000_000))
    placeholder = backups / "mnemosyne-20990101T000000Z.db"
    placeholder.touch()
    partial = backups / "mnemosyne-20990101T000000Z.db.partial"
    partial.write_bytes(b"interrupted snapshot")

    result = run("backup", "--db-path", str(db), "--backup-dir", str(backups), "--keep", "2")
    assert result.returncode == 0, result.stderr
    assert real.exists(), "an interrupted placeholder must not evict a real snapshot"
    assert placeholder.exists(), "pruning must not delete a file it did not complete"
    assert partial.exists(), "pruning must never touch partial files"


def test_backup_prune_skips_unproven_files_and_keeps_real_snapshots(tmp_path):
    """Retention deletes only files it can prove are finished snapshots.

    Every unproven file is newer than the real backups, so counting any of
    them would evict a real snapshot. None of them may be deleted either:
    an empty reservation, a header-only fragment, a symlink and a database
    with a hot sidecar are all "unknown", not "ours to remove".
    """
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    backups = tmp_path / "backups"
    backups.mkdir()

    real = []
    for stamp in ("20200101T000000Z", "20200102T000000Z"):
        path = backups / f"mnemosyne-{stamp}.db"
        make_db(path, rows=1)
        os.utime(path, (1_000_000_000, 1_000_000_000))
        real.append(path)

    empty = backups / "mnemosyne-20990101T000000Z.db"
    empty.touch()
    header_only = backups / "mnemosyne-20990102T000000Z.db"
    header_only.write_bytes(b"SQLite format 3\x00")
    truncated = backups / "mnemosyne-20990103T000000Z.db"
    header = bytearray(b"SQLite format 3\x00" + b"\x00" * 84)
    header[16:18] = (4096).to_bytes(2, "big")  # one page is declared, none is present
    truncated.write_bytes(bytes(header) + b"\x00" * 924)
    outside = tmp_path / "outside.db"
    make_db(outside, rows=1)
    symlink = backups / "mnemosyne-20990104T000000Z.db"
    symlink.symlink_to(outside)
    hot_wal = backups / "mnemosyne-20990105T000000Z.db"
    make_db(hot_wal, rows=1)
    (backups / "mnemosyne-20990105T000000Z.db-wal").write_bytes(b"uncheckpointed frames")
    hot_journal = backups / "mnemosyne-20990106T000000Z.db"
    make_db(hot_journal, rows=1)
    (backups / "mnemosyne-20990106T000000Z.db-journal").write_bytes(b"hot journal")

    result = run("backup", "--db-path", str(db), "--backup-dir", str(backups), "--keep", "3")
    assert result.returncode == 0, result.stderr
    for path in real:
        assert path.exists(), f"a real snapshot was pruned to keep an unproven file: {path}"
    assert outside.exists(), "pruning a symlink must never reach its target"
    for path in (empty, header_only, truncated, symlink, hot_wal, hot_journal):
        assert path.exists(), f"retention must leave unproven leftovers alone: {path.name}"


def test_same_second_snapshots_do_not_overwrite(tmp_path):
    """Two backups in the same wall-clock second must both survive."""
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    backups = tmp_path / "backups"
    for _ in range(3):
        result = run("backup", "--db-path", str(db), "--backup-dir", str(backups), "--no-prune")
        assert result.returncode == 0, result.stderr
    made = sorted(p.name for p in backups.iterdir())
    assert len(made) == 3, made
    assert len(set(made)) == 3
    for name in made:
        assert name.endswith(".db") and ".partial" not in name


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions only")
def test_backup_snapshot_is_owner_only(tmp_path):
    """A snapshot can hold memory contents: mode 0600 from creation to rename."""
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    backups = tmp_path / "backups"
    result = run("backup", "--db-path", str(db), "--backup-dir", str(backups))
    assert result.returncode == 0, result.stderr
    (snapshot,) = list(backups.glob("mnemosyne-*.db"))
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600


def test_backup_fails_loudly_and_fast_under_an_exclusive_lock(tmp_path):
    """A real writer lock is a failure for backup, not an unbounded wait.

    ``Connection.backup`` retries SQLITE_BUSY forever on its own; the run is
    wrapped in a subprocess timeout so a regression fails instead of hanging.
    """
    db = make_db(tmp_path / "mnemosyne.db", rows=50)
    backups = tmp_path / "bk"
    holder = hold_exclusive(db)
    try:
        started = time.monotonic()
        result = run("backup", "--db-path", str(db), "--backup-dir", str(backups))
        elapsed = time.monotonic() - started
    finally:
        stop(holder)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "database is locked" in result.stderr
    assert elapsed < 15, f"backup waited {elapsed:.1f}s under a lock instead of failing"
    assert not list(backups.glob("mnemosyne-*.db")), "a failed backup leaves no reservation"


def test_write_snapshot_real_lock_is_bounded_by_the_busy_budget(tmp_path):
    """The internal backup retry must end at the deadline, not hang forever."""
    db = make_db(tmp_path / "mnemosyne.db", rows=50)
    backups = tmp_path / "bk"
    holder = hold_exclusive(db)
    code = textwrap.dedent(
        f"""
        import importlib.util, pathlib, sqlite3, time
        spec = importlib.util.spec_from_file_location("mm", {str(SCRIPT)!r})
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        final = module.unique_path(pathlib.Path({str(backups)!r}) / "mnemosyne-x.db")
        started = time.monotonic()
        try:
            module.write_snapshot(
                pathlib.Path({str(db)!r}), final, busy_wait=1.0, timeout=1.0
            )
        except sqlite3.OperationalError as exc:
            print("raised", exc, f"{{time.monotonic() - started:.2f}}")
        else:
            print("NO ERROR")
        """
    )
    try:
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=15
        )
    finally:
        stop(holder)
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith("raised database is locked"), out.stdout
    assert float(out.stdout.split()[-1]) < 10


def test_backup_prune_keeps_a_genuine_snapshot_over_a_whole_page_truncation(tmp_path):
    """A copy cut at a page boundary still has a valid header.

    Retention must compare the declared page count with the real length: a
    truncated file that claims to be complete used to count as a snapshot and
    evict the only genuine backup when keep=1.
    """
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    backups = tmp_path / "backups"
    backups.mkdir()
    source = make_db(tmp_path / "source.db", rows=300)
    blob = source.read_bytes()
    page_size = int.from_bytes(blob[16:18], "big")
    page_size = 65536 if page_size == 1 else page_size
    truncated = backups / "mnemosyne-20990101T000000Z.db"
    truncated.write_bytes(blob[: 2 * page_size])
    future = time.time() + 3600
    os.utime(truncated, (future, future))

    result = run("backup", "--db-path", str(db), "--backup-dir", str(backups), "--keep", "1")
    assert result.returncode == 0, result.stderr
    made = [path for path in backups.glob("mnemosyne-*.db") if path != truncated]
    assert len(made) == 1, "the truncated file evicted the genuine backup"
    con = sqlite3.connect(f"file:{made[0]}?mode=ro", uri=True)
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        con.close()
    assert truncated.exists(), "an unproven file is left alone, never deleted"


def test_complete_snapshot_requires_a_trustworthy_header(tmp_path):
    module = load_module()
    source = make_db(tmp_path / "source.db", rows=300)
    data = bytearray(source.read_bytes())
    page_size = int.from_bytes(data[16:18], "big")
    page_size = 65536 if page_size == 1 else page_size
    assert module._is_complete_snapshot(source)

    truncated = tmp_path / "truncated.db"
    truncated.write_bytes(bytes(data[: 2 * page_size]))
    assert not module._is_complete_snapshot(truncated), "whole pages are not a whole database"

    stale = bytearray(data)
    stale[92:96] = (int.from_bytes(stale[92:96], "big") + 1).to_bytes(4, "big")
    (tmp_path / "stale.db").write_bytes(bytes(stale))
    assert not module._is_complete_snapshot(tmp_path / "stale.db"), (
        "an in-header page count is only valid when its counters agree"
    )


def test_write_snapshot_leaves_third_party_partial_and_sidecars_alone(tmp_path, monkeypatch):
    """Cleanup is scoped to this run's randomized temp file."""
    module = load_module()
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    final = module.unique_path(tmp_path / "bk" / "mnemosyne-20200101T000000Z.db")
    legacy_partial = final.with_name(final.name + ".partial")
    legacy_partial.write_bytes(b"another run's partial")
    sidecars = [final.with_name(final.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
    for sidecar in sidecars:
        sidecar.write_bytes(b"not this tool's")

    def broken(source, dest, *, timeout=30, deadline=None):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(module, "snapshot", broken)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        module.write_snapshot(db, final)
    assert legacy_partial.read_bytes() == b"another run's partial"
    for sidecar in sidecars:
        assert sidecar.exists(), f"cleanup must not remove an unrelated {sidecar.name}"
    assert not final.exists(), "only this run's empty reservation is removed"
    assert not list(final.parent.glob(".*.partial"))


def test_write_snapshot_ignores_a_third_party_partial_on_success(tmp_path):
    module = load_module()
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    final = module.unique_path(tmp_path / "bk" / "mnemosyne-20200101T000000Z.db")
    legacy_partial = final.with_name(final.name + ".partial")
    legacy_partial.write_bytes(b"another run's partial")

    ok, result = module.write_snapshot(db, final)
    assert (ok, result) == (True, "ok")
    assert legacy_partial.read_bytes() == b"another run's partial"
    assert final.stat().st_size > 0
    assert not list(final.parent.glob(".*.partial"))


def test_compact_skips_below_threshold_silently(tmp_path):
    db = make_db(tmp_path / "mnemosyne.db")
    result = run("compact", "--db-path", str(db), "--backup-dir", str(tmp_path / "bk"))
    assert result.returncode == 0
    assert result.stdout.strip() == ""


def test_compact_force_reclaims_space_and_keeps_integrity(tmp_path):
    db = make_db(tmp_path / "mnemosyne.db", rows=2000)
    con = sqlite3.connect(db)
    con.execute("DELETE FROM memories WHERE id % 2 = 0")
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    before = db.stat().st_size

    backups = tmp_path / "bk"
    result = run("compact", "--db-path", str(db), "--backup-dir", str(backups), "--force")
    assert result.returncode == 0, result.stderr
    assert "->" in result.stdout
    assert db.stat().st_size < before

    checkpoint = list(backups.glob("*-precompact.db"))
    assert len(checkpoint) == 1, "compaction must leave a verified pre-VACUUM checkpoint"
    con = sqlite3.connect(f"file:{checkpoint[0]}?mode=ro", uri=True)
    try:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1000
    finally:
        con.close()


def test_compact_skips_an_exclusively_locked_database(tmp_path):
    """Busy is a documented skip (exit 0), including the first stats read.

    The holder takes a real EXCLUSIVE lock in another process. compact must
    not wait out a busy timeout and must not write a checkpoint while the
    database is unreadable.
    """
    db = make_db(tmp_path / "mnemosyne.db", rows=50)
    backups = tmp_path / "bk"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "con = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=30)\n"
            "con.execute('BEGIN EXCLUSIVE')\n"
            "print('locked', flush=True)\n"
            "time.sleep(60)\n",
            str(db),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        started = time.monotonic()
        result = run("compact", "--db-path", str(db), "--backup-dir", str(backups), "--force")
        elapsed = time.monotonic() - started
    finally:
        holder.kill()
        holder.wait(timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "skipped, database busy" in result.stdout
    assert elapsed < 15, f"busy detection waited {elapsed:.1f}s instead of skipping"
    assert not list(backups.glob("*-precompact.db")), "a busy database must not get a checkpoint"


def test_checkpoint_snapshot_retries_a_busy_database(tmp_path, monkeypatch):
    """A writer can grab the database between the stats probe and the backup."""
    module = load_module()
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    final = module.unique_path(tmp_path / "bk" / "mnemosyne-20200101T000000Z-precompact.db")
    real_snapshot = module.snapshot
    attempts = []

    def busy_then_ok(source, dest, *, timeout=30, deadline=None):
        attempts.append(1)
        if len(attempts) < 3:
            raise sqlite3.OperationalError("database is locked")
        return real_snapshot(source, dest, timeout=timeout)

    monkeypatch.setattr(module, "snapshot", busy_then_ok)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    ok, result = module.write_snapshot(db, final, busy_wait=10)
    assert (ok, result) == (True, "ok")
    assert len(attempts) == 3
    assert final.stat().st_size > 0
    assert not list(final.parent.glob(".*.partial")), "temp snapshots are cleaned up"


def test_checkpoint_snapshot_gives_up_busy_at_the_deadline(tmp_path, monkeypatch):
    module = load_module()
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    final = module.unique_path(tmp_path / "bk" / "mnemosyne-20200101T000000Z-precompact.db")

    def always_busy(source, dest, *, timeout=30, deadline=None):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(module, "snapshot", always_busy)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        module.write_snapshot(db, final, busy_wait=0)
    assert not final.exists(), "a busy checkpoint must not leave a .db placeholder"
    assert not list(final.parent.glob(".*.partial"))


def test_checkpoint_snapshot_does_not_retry_a_real_error(tmp_path, monkeypatch):
    module = load_module()
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    final = module.unique_path(tmp_path / "bk" / "mnemosyne-20200101T000000Z-precompact.db")
    attempts = []

    def broken(source, dest, *, timeout=30, deadline=None):
        attempts.append(1)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(module, "snapshot", broken)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        module.write_snapshot(db, final, busy_wait=10)
    assert len(attempts) == 1, "only a lock/busy error is worth retrying"
    assert not final.exists()


def test_compact_skips_when_the_checkpoint_is_busy(tmp_path, monkeypatch):
    module = load_module()
    db = make_db(tmp_path / "mnemosyne.db", rows=50)
    backups = tmp_path / "bk"
    args = module.build_parser().parse_args(
        ["compact", "--db-path", str(db), "--backup-dir", str(backups), "--force"]
    )

    def always_busy(source, dest, *, timeout=30, deadline=None):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(module, "snapshot", always_busy)
    monkeypatch.setattr(module, "CHECKPOINT_BUSY_WAIT", 0.0)
    assert module.cmd_compact(args) == 0
    assert not list(backups.glob("*-precompact.db"))


def test_compact_reports_a_checkpoint_error_loudly(tmp_path, monkeypatch, capsys):
    module = load_module()
    db = make_db(tmp_path / "mnemosyne.db", rows=50)
    backups = tmp_path / "bk"
    args = module.build_parser().parse_args(
        ["compact", "--db-path", str(db), "--backup-dir", str(backups), "--force"]
    )

    def broken(source, dest, *, timeout=30, deadline=None):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(module, "snapshot", broken)
    assert module.cmd_compact(args) == 1
    assert "ABORTED" in capsys.readouterr().err
    assert not list(backups.glob("*-precompact.db"))


def test_engine_commands_refuse_a_non_standard_filename(tmp_path):
    db = make_db(tmp_path / "custom.db")
    result = run("consolidate", "--db-path", str(db))
    assert result.returncode == 0
    assert "skipped" in result.stdout
    assert not (tmp_path / "mnemosyne.db").exists(), (
        "engine guard must prevent an invented database"
    )


def test_engine_commands_refuse_to_create_a_missing_database(tmp_path):
    db = tmp_path / "mnemosyne.db"
    result = run("hygiene", "--db-path", str(db))
    assert result.returncode == 0
    assert not db.exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="the engine stub is a POSIX shell script; Windows cannot exec it",
)
def test_consolidate_passes_all_sessions_to_the_engine_cli(tmp_path):
    """Fix 1: the daily job consolidates database-wide, not one session.

    engine_cmd resolves the CLI from PATH (MNEMOSYNE_CLI, then which), so a
    stub ``mnemosyne`` on PATH records the exact argv the job would run.
    """
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    argv_log = tmp_path / "argv.log"
    stub = stub_dir / "mnemosyne"
    stub.write_text(
        '#!/bin/bash\nprintf "%s\n" "$@" >> "$STUB_ARGV"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = {
        "PATH": str(stub_dir) + os.pathsep + os.environ.get("PATH", ""),
        "STUB_ARGV": str(argv_log),
    }
    result = run("consolidate", "--db-path", str(db), env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = argv_log.read_text(encoding="utf-8").split()
    assert recorded == ["sleep", "--all-sessions"], recorded


def test_report_is_one_line_with_integrity(tmp_path):
    db = make_db(tmp_path / "mnemosyne.db", rows=42)
    result = run("report", "--db-path", str(db))
    assert result.returncode == 0
    assert result.stdout.count("\n") == 1
    assert "integrity=ok" in result.stdout
    assert "memories=42" in result.stdout


def test_config_db_path_is_honoured_without_a_yaml_library(tmp_path):
    home = tmp_path / "hermes"
    (home / "mnemosyne" / "data").mkdir(parents=True)
    db = make_db(home / "mnemosyne" / "data" / "configured.db", rows=7)
    (home / "config.yaml").write_text(
        "memory:\n"
        "  provider: mnemosyne\n"
        "  mnemosyne:\n"
        f'    db_path: "{db}"\n'
        "delegation:\n"
        "  db_path: /wrong/place.db\n",
        encoding="utf-8",
    )
    result = run("report", "--hermes-home", str(home))
    assert result.returncode == 0
    assert str(db) in result.stdout
    assert "memories=7" in result.stdout


def test_cli_db_path_beats_config(tmp_path):
    home = tmp_path / "hermes"
    home.mkdir()
    configured = make_db(home / "configured.db", rows=1)
    explicit = make_db(tmp_path / "explicit.db", rows=9)
    (home / "config.yaml").write_text(
        f"memory:\n  mnemosyne:\n    db_path: {configured}\n", encoding="utf-8"
    )
    result = run("report", "--hermes-home", str(home), "--db-path", str(explicit))
    assert result.returncode == 0
    assert str(explicit) in result.stdout
    assert "memories=9" in result.stdout


def test_corrupt_database_fails_verify(tmp_path):
    db = tmp_path / "mnemosyne.db"
    db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 200 + b"garbage" * 100)
    result = run("verify", "--db-path", str(db))
    assert result.returncode == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_probe_payload_ignores_native_logging_after_the_json():
    """The engine's libraries log after the payload, so position is not identity.

    ``cmd_backfill`` concatenates the probe's stdout and stderr; on the CI
    interpreter onnxruntime writes a warning after the JSON object, and taking
    the last line therefore emitted a log line instead of the result.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("mnemosyne_maintain", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    result = {"result": {"status": "dry_run", "working_missing": 7}}
    output = (
        json.dumps(result) + "\n"
        "[W:onnxruntime:Default, device_discovery.cc:95 GetPciBusId] Skipping pci_bus_id"
    )
    assert json.loads(module._probe_payload(output)) == result
    # No JSON at all still reports the last line, so a crash stays readable.
    assert module._probe_payload("cannot import the engine\nno such table") == "no such table"


def test_unique_snapshot_path_reservation_is_atomic_under_threads(tmp_path):
    import importlib.util
    import threading

    spec = importlib.util.spec_from_file_location("mnemosyne_maintain", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    target = tmp_path / "same-second.db"
    barrier = threading.Barrier(12)
    paths = []
    errors = []

    def reserve():
        try:
            barrier.wait()
            paths.append(module.unique_path(target))
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    workers = [threading.Thread(target=reserve) for _ in range(12)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert not errors
    assert len(set(paths)) == 12
    assert all(path.is_file() for path in paths)


# --------------------------------------------------------------------------- #
# Config safety: never silently act on a different database
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("quote", ['"', "'"])
def test_config_db_path_keeps_hash_inside_quotes(tmp_path, quote):
    """A quoted path containing '#' is data; only the trailing comment is dropped."""
    home = tmp_path / "hermes"
    store = home / "db#archive"
    store.mkdir(parents=True)
    db = make_db(store / "mnemosyne.db", rows=5)
    (home / "config.yaml").write_text(
        f"memory:\n  mnemosyne:\n    db_path: {quote}{db}{quote}  # set by the installer\n",
        encoding="utf-8",
    )
    result = run("report", "--hermes-home", str(home))
    assert result.returncode == 0, result.stderr
    assert str(db) in result.stdout
    assert "memories=5" in result.stdout


def test_config_db_path_keeps_unquoted_hash_without_a_space(tmp_path):
    """YAML starts a comment only after whitespace, so a plain a#b.db survives."""
    home = tmp_path / "hermes"
    home.mkdir()
    db = make_db(home / "a#b.db", rows=3)
    (home / "config.yaml").write_text(
        f"memory:\n  mnemosyne:\n    db_path: {db}   # trailing comment\n", encoding="utf-8"
    )
    result = run("report", "--hermes-home", str(home))
    assert result.returncode == 0, result.stderr
    assert str(db) in result.stdout
    assert "memories=3" in result.stdout
    assert not (home / "a").exists(), "a '#': path must not retarget the connection"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions only")
def test_unreadable_config_fails_loudly(tmp_path):
    """An unreadable config is a failure, not a silent fall back to another DB."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores file permissions")
    home = tmp_path / "hermes"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text(
        f"memory:\n  mnemosyne:\n    db_path: {tmp_path / 'elsewhere.db'}\n", encoding="utf-8"
    )
    config.chmod(0o000)
    try:
        result = run("verify", "--hermes-home", str(home))
    finally:
        config.chmod(0o600)
    assert result.returncode == 2
    assert "cannot read" in result.stderr
    assert "config.yaml" in result.stderr


def test_unterminated_quoted_db_path_fails_loudly(tmp_path):
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        'memory:\n  mnemosyne:\n    db_path: "' + str(home / "half.db") + "\n",
        encoding="utf-8",
    )
    result = run("report", "--hermes-home", str(home))
    assert result.returncode == 2
    assert "unterminated quoted db_path" in result.stderr


# --------------------------------------------------------------------------- #
# Health telemetry: read-only, count-only, optional per store
# --------------------------------------------------------------------------- #
def make_engine_db(
    path: pathlib.Path,
    *,
    working: int = 200,
    embedded: int = 150,
    consolidated: int = 10,
) -> pathlib.Path:
    """A store shaped like mnemosyne-memory 3.15.1's BEAM schema, without the engine."""
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE working_memory (
            id TEXT PRIMARY KEY, content TEXT NOT NULL, source TEXT, timestamp TEXT,
            session_id TEXT DEFAULT 'default', importance REAL DEFAULT 0.5,
            metadata_json TEXT, veracity TEXT DEFAULT 'unknown',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, consolidated_at TEXT
        );
        CREATE TABLE episodic_memory (
            rowid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
            content TEXT NOT NULL, source TEXT, timestamp TEXT,
            session_id TEXT DEFAULT 'default', importance REAL DEFAULT 0.5,
            metadata_json TEXT, summary_of TEXT DEFAULT '',
            veracity TEXT DEFAULT 'unknown',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            tier INTEGER DEFAULT 1, degraded_at TEXT
        );
        CREATE TABLE memory_embeddings (
            memory_id TEXT PRIMARY KEY, embedding_json TEXT NOT NULL, model TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    con.executemany(
        "INSERT INTO working_memory (id, content, consolidated_at) VALUES (?, ?, ?)",
        [
            (
                f"wm-{index}",
                f"note {index}",
                "2026-01-01T00:00:00Z" if index < consolidated else None,
            )
            for index in range(working)
        ],
    )
    con.executemany(
        "INSERT INTO memory_embeddings (memory_id, embedding_json) VALUES (?, '[0.0]')",
        [(f"wm-{index}",) for index in range(embedded)],
    )
    con.executemany(
        "INSERT INTO episodic_memory (id, content, source, metadata_json) VALUES (?, ?, ?, ?)",
        [
            ("em-1", "summary one", "sleep_consolidation", '{"verified": false}'),
            ("em-2", "summary two", "sleep_consolidation", '{"verified": false}'),
            ("em-3", "summary three", "sleep_consolidation", '{"verified": true}'),
            ("em-4", "summary four", "sleep_consolidation", "not json at all"),
            ("em-5", "a user note", "user_note", '{"verified": false}'),
        ],
    )
    con.commit()
    con.close()
    return path


def add_vec_tables(
    path: pathlib.Path,
    *,
    vec_working_rowids: tuple[int, ...] = (),
    vec_episodes_rowids: tuple[int, ...] = (),
    dim: int = 4,
) -> pathlib.Path:
    """Real vec0 tables: only readable once sqlite-vec is loaded on the connection."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    con = sqlite3.connect(path)
    # A load needs the connection to opt in on some interpreters (uv's standalone
    # CPython refuses with "not authorized" otherwise; Debian's build allows it
    # already). A build compiled without loadable extensions cannot do it at all,
    # and the vec0 assertions are then untestable here, so skip rather than fail.
    try:
        con.enable_load_extension(True)
        try:
            sqlite_vec.load(con)
        finally:
            con.enable_load_extension(False)
    except (AttributeError, sqlite3.OperationalError) as exc:
        con.close()
        pytest.skip(f"sqlite-vec is not loadable in this interpreter: {exc}")
    con.execute(f"CREATE VIRTUAL TABLE vec_working USING vec0(embedding float32[{dim}])")
    con.execute(f"CREATE VIRTUAL TABLE vec_episodes USING vec0(embedding float32[{dim}])")
    vector = "[" + ",".join(["0.0"] * dim) + "]"
    con.executemany(
        "INSERT INTO vec_working(rowid, embedding) VALUES (?, ?)",
        [(rowid, vector) for rowid in vec_working_rowids],
    )
    con.executemany(
        "INSERT INTO vec_episodes(rowid, embedding) VALUES (?, ?)",
        [(rowid, vector) for rowid in vec_episodes_rowids],
    )
    con.commit()
    con.close()
    return path


def without_sqlite_vec(tmp_path: pathlib.Path) -> dict:
    """A PYTHONPATH entry whose ``sqlite_vec`` raises, i.e. a plain stdlib run."""
    shadow = tmp_path / "no-sqlite-vec"
    shadow.mkdir(exist_ok=True)
    (shadow / "sqlite_vec.py").write_text(
        "raise ImportError('sqlite_vec is not installed')\n", encoding="utf-8"
    )
    existing = os.environ.get("PYTHONPATH")
    return {"PYTHONPATH": str(shadow) + (os.pathsep + existing if existing else "")}


def test_report_surfaces_telemetry_in_one_line(tmp_path):
    db = make_engine_db(tmp_path / "mnemosyne.db")
    result = run("report", "--db-path", str(db))
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("\n") == 1
    assert "working-embeddings=150/200(75%)" in result.stdout
    assert "unconsolidated=190" in result.stdout
    assert "unverified-sleep=2" in result.stdout, "malformed metadata must not crash the scan"
    assert "episodic-embeddings=0/5(0%)" in result.stdout, "counts are truthful, not filtered"


def test_report_omits_telemetry_it_cannot_answer(tmp_path):
    """A lite-only/minimal store has none of the engine tables: skip, never crash."""
    db = make_db(tmp_path / "mnemosyne.db", rows=4)
    result = run("report", "--db-path", str(db))
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("\n") == 1
    assert "embeddings=" not in result.stdout
    assert "unconsolidated=" not in result.stdout
    assert "unverified-sleep=" not in result.stdout


def test_verify_is_quiet_on_healthy_telemetry(tmp_path):
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=200, consolidated=200)
    result = run("verify", "--db-path", str(db))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_verify_warns_on_partial_embedding_coverage(tmp_path):
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=150)
    result = run("verify", "--db-path", str(db))
    assert result.returncode == 0, "a coverage warning is delivered output, not a failure"
    assert "working_memory embeddings cover 150/200 rows (75%)" in result.stdout


def test_verify_stays_quiet_when_no_vectors_exist_at_all(tmp_path):
    """Keyless installs legitimately have no embeddings; that is not drift."""
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=0)
    result = run("verify", "--db-path", str(db))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


# --------------------------------------------------------------------------- #
# Issue #67: a 99% coverage bar, orphan vectors, and the healing commands
# --------------------------------------------------------------------------- #
def test_verify_warns_on_a_large_unembedded_gap(tmp_path):
    """301 unembedded rows out of 6539 is 95% coverage: below the 0.99 bar."""
    db = make_engine_db(tmp_path / "mnemosyne.db", working=6539, embedded=6238, consolidated=0)
    result = run("verify", "--db-path", str(db))
    assert result.returncode == 0, "coverage drift is delivered output, not a failure"
    assert "working_memory embeddings cover 6238/6539 rows (95%)" in result.stdout
    assert "301 unembedded" in result.stdout

    telemetry = run("verify", "--db-path", str(db), "--json")
    payload = json.loads(telemetry.stdout)
    assert payload["telemetry"]["embedding_coverage"]["working_memory"]["unembedded"] == 301


def test_coverage_warn_threshold_is_configurable(tmp_path):
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=150)
    quiet = run("verify", "--db-path", str(db), env={"MNEMOSYNE_EMBEDDING_COVERAGE_WARN": "0.5"})
    assert quiet.returncode == 0, quiet.stderr
    assert quiet.stdout.strip() == "", "an install may lower the bar for a small store"


def test_gap_error_threshold_turns_the_gap_into_a_failure(tmp_path):
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=150)  # 50 unembedded
    assert run("verify", "--db-path", str(db)).returncode == 0
    at_threshold = run("verify", "--db-path", str(db), env={"MNEMOSYNE_EMBEDDING_GAP_ERROR": "50"})
    assert at_threshold.returncode == 1
    assert "50 unembedded rows (>= MNEMOSYNE_EMBEDDING_GAP_ERROR=50)" in at_threshold.stdout
    above = run("verify", "--db-path", str(db), env={"MNEMOSYNE_EMBEDDING_GAP_ERROR": "51"})
    assert above.returncode == 0, above.stdout


def test_orphans_are_reported_and_swept_idempotently(tmp_path):
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=200, consolidated=200)
    add_vec_tables(
        db,
        vec_working_rowids=(*range(1, 201), 9001),
        vec_episodes_rowids=(1, 2, 9002),
    )
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO memory_embeddings (memory_id, embedding_json) VALUES ('gone-1', '[0.0]')"
    )
    con.commit()
    con.close()

    verify = run("verify", "--db-path", str(db))
    assert verify.returncode == 0, verify.stderr
    assert "1 orphan memory_embeddings row(s)" in verify.stdout
    assert "1 orphan vec_working row(s)" in verify.stdout
    assert "1 orphan vec_episodes row(s)" in verify.stdout

    report = run("report", "--db-path", str(db))
    assert "memory_embeddings=1" in report.stdout
    assert "vec_working=1" in report.stdout
    assert "vec_episodes=1" in report.stdout

    before = db.read_bytes()
    dry = run("sweep-orphans", "--db-path", str(db), "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "memory_embeddings=1" in dry.stdout and "vec_working=1" in dry.stdout
    assert db.read_bytes() == before, "a dry run must not write"

    swept = run("sweep-orphans", "--db-path", str(db))
    assert swept.returncode == 0, swept.stderr
    assert "deleted memory_embeddings=1 vec_episodes=1 vec_working=1" in swept.stdout

    con = sqlite3.connect(db)
    try:
        assert con.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] == 200
        assert con.execute("SELECT COUNT(*) FROM working_memory").fetchone()[0] == 200
        assert con.execute("SELECT COUNT(*) FROM episodic_memory").fetchone()[0] == 5
    finally:
        con.close()
    ids = run("sweep-orphans", "--db-path", str(db), "--json")
    assert json.loads(ids.stdout)["orphans"] == {}
    again = run("sweep-orphans", "--db-path", str(db))
    assert again.returncode == 0 and again.stdout.strip() == "", "second sweep is a quiet no-op"


def test_orphan_gists_are_reported_and_swept_idempotently(tmp_path):
    """Fix 5: gists join the orphan machinery, with upstream's owner set.

    Owner set is working_memory, memories and episodic_memory, exactly as
    upstream mnemosyne/diagnose.py (v3.15.1) builds live_ids. make_engine_db
    has no ``memories`` table, so the test creates one itself.
    """
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=200, consolidated=200)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT)")
    con.execute("INSERT INTO memories (id, content) VALUES ('legacy-1', 'old note')")
    # Upstream gists schema (mnemosyne/core/episodic_graph.py): id TEXT
    # PRIMARY KEY, text, memory_id TEXT (plus timestamp/participants columns
    # the sweep never reads).
    con.execute(
        "CREATE TABLE gists ("
        "id TEXT PRIMARY KEY, text TEXT, timestamp TEXT, "
        "participants_json TEXT, location TEXT, emotion TEXT, "
        "time_scope TEXT, memory_id TEXT, created_at TEXT)"
    )
    con.executemany(
        "INSERT INTO gists (id, text, memory_id) VALUES (?, ?, ?)",
        [
            ("gist-wm", "owned by working memory", "wm-1"),
            ("gist-em", "owned by episodic memory", "em-1"),
            ("gist-legacy", "owned by a legacy memories row", "legacy-1"),
            ("gist-gone", "owner deleted", "gone-1"),
            ("gist-null", "no owner recorded", None),
        ],
    )
    con.commit()
    con.close()

    verify = run("verify", "--db-path", str(db))
    assert verify.returncode == 0, verify.stderr
    assert "1 orphan gists row(s)" in verify.stdout

    report = run("report", "--db-path", str(db))
    assert "gists=1" in report.stdout

    before = db.read_bytes()
    dry = run("sweep-orphans", "--db-path", str(db), "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "gists=1" in dry.stdout
    assert db.read_bytes() == before, "a dry run must not write"

    swept = run("sweep-orphans", "--db-path", str(db))
    assert swept.returncode == 0, swept.stderr
    assert "deleted gists=1" in swept.stdout

    con = sqlite3.connect(db)
    try:
        remaining = {row[0] for row in con.execute("SELECT id FROM gists")}
        assert remaining == {"gist-wm", "gist-em", "gist-legacy", "gist-null"}, (
            "only the orphan gist may go; the NULL-memory_id gist survives"
        )
    finally:
        con.close()
    ids = run("sweep-orphans", "--db-path", str(db), "--json")
    assert json.loads(ids.stdout)["orphans"] == {}
    again = run("sweep-orphans", "--db-path", str(db))
    assert again.returncode == 0 and again.stdout.strip() == "", "second sweep is a quiet no-op"


def test_fail_on_orphans_turns_the_backlog_into_a_failure(tmp_path):
    """An orphan backlog is a warning until --fail-on-orphans says otherwise.

    Out of the box the weekly job prints orphan counts and exits 0, so a store
    whose gists point at hundreds of deleted memories looks healthy to any cron
    gate. The flag makes that backlog failable without changing the default.
    """
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=200, consolidated=200)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE gists (id TEXT PRIMARY KEY, text TEXT, memory_id TEXT)")
    con.executemany(
        "INSERT INTO gists (id, text, memory_id) VALUES (?, ?, ?)",
        [(f"gist-{index}", "orphaned summary", f"gone-{index}") for index in range(3)],
    )
    con.commit()
    con.close()

    warned = run("verify", "--db-path", str(db))
    assert warned.returncode == 0, warned.stderr
    assert "3 orphan gists row(s)" in warned.stdout

    gated = run("verify", "--db-path", str(db), "--fail-on-orphans")
    assert gated.returncode == 1
    assert "3 orphan row(s) total" in gated.stdout

    clean = make_engine_db(tmp_path / "clean.db", embedded=200, consolidated=200)
    assert run("verify", "--db-path", str(clean), "--fail-on-orphans").returncode == 0


def test_sweep_orphans_refuses_a_missing_database(tmp_path):
    missing = tmp_path / "absent.db"
    result = run("sweep-orphans", "--db-path", str(missing))
    assert result.returncode == 1
    assert "no database" in result.stderr
    assert not missing.exists()


def test_sweep_orphans_skips_an_exclusively_locked_database(tmp_path):
    """A held lock is a skip with JSON, never a clean-looking report.

    The schema read used to swallow SQLite errors, so an exclusively locked
    store produced ``orphans: {}`` and exit 0. It must be distinguishable
    from a store with no orphans, fast, and must not claim zero orphans.
    """
    db = make_db(tmp_path / "mnemosyne.db", rows=5)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "con = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=30)\n"
            "con.execute('BEGIN EXCLUSIVE')\n"
            "print('locked', flush=True)\n"
            "time.sleep(60)\n",
            str(db),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        started = time.monotonic()
        result = run("sweep-orphans", "--db-path", str(db), "--json")
        elapsed = time.monotonic() - started
    finally:
        holder.kill()
        holder.wait(timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["skipped"] == "busy"
    assert "orphans" not in payload, "a read that never ran must not claim zero orphans"
    assert "FAILED" not in result.stderr
    assert elapsed < 15, f"busy detection waited {elapsed:.1f}s instead of skipping"


def test_sweep_orphans_reports_an_unreadable_store_in_json(tmp_path):
    """A real error is loud and machine-readable, unlike an empty store."""
    db = tmp_path / "mnemosyne.db"
    db.write_bytes(b"this file is not a SQLite database" * 10)
    result = run("sweep-orphans", "--db-path", str(db), "--json")
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["error"]
    assert "FAILED" in result.stderr


def _corrupt_store_pages(path: pathlib.Path) -> None:
    """Corrupt every page after the schema page: tables unreadable, schema intact."""
    con = sqlite3.connect(path)
    try:
        page_size = con.execute("PRAGMA page_size").fetchone()[0]
    finally:
        con.close()
    data = bytearray(path.read_bytes())
    data[page_size:] = b"\xff" * (len(data) - page_size)
    path.write_bytes(bytes(data))


def test_sweep_orphans_fails_loudly_when_a_count_cannot_run(tmp_path):
    """A readable schema with an unreadable table is not "no orphans".

    ``_count``/``_orphan_rowids`` answer None/[] on error so telemetry can
    degrade; the sweep path used the same calls and reported a corrupt store
    as clean with exit 0. It must fail instead.
    """
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=200, consolidated=200)
    _corrupt_store_pages(db)

    result = run("sweep-orphans", "--db-path", str(db), "--dry-run", "--json")
    assert result.returncode == 1, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["error"]
    assert "orphans" not in payload, "a read that failed must not claim zero orphans"
    assert "FAILED" in result.stderr

    plain = run("sweep-orphans", "--db-path", str(db), "--dry-run")
    assert plain.returncode == 1
    assert "FAILED" in plain.stderr


@pytest.mark.parametrize(
    ("message", "error", "expected_rc", "expected_key"),
    [
        ("database is locked", sqlite3.OperationalError, 0, "skipped"),
        ("database disk image is malformed", sqlite3.DatabaseError, 1, "error"),
    ],
)
def test_sweep_count_errors_map_to_busy_or_failure(
    tmp_path, monkeypatch, capsys, message, error, expected_rc, expected_key
):
    module = load_module()
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=2, consolidated=2)

    def broken_count(con, sql, params=()):
        raise error(message)

    monkeypatch.setattr(module, "_count_strict", broken_count)
    args = module.build_parser().parse_args(
        ["sweep-orphans", "--db-path", str(db), "--dry-run", "--json"]
    )
    assert module.cmd_sweep_orphans(args) == expected_rc
    payload = json.loads(capsys.readouterr().out)
    assert payload[expected_key], payload


def test_sweep_reads_schema_and_counts_in_one_transaction(tmp_path, monkeypatch):
    """A migration between the probe and the counts must not split the view."""
    module = load_module()
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=2, consolidated=2)
    args = module.build_parser().parse_args(["sweep-orphans", "--db-path", str(db), "--dry-run"])
    real_tables = module._tables_strict
    real_count = module._count_strict
    seen: list[bool] = []

    def tables(con):
        seen.append(con.in_transaction)
        return real_tables(con)

    def count(con, sql, params=()):
        seen.append(con.in_transaction)
        return real_count(con, sql, params)

    monkeypatch.setattr(module, "_tables_strict", tables)
    monkeypatch.setattr(module, "_count_strict", count)
    assert module.cmd_sweep_orphans(args) == 0
    assert seen and all(seen), "schema probe and counts must share one read transaction"


def test_orphan_rowids_swallows_by_default_and_raises_when_strict():
    module = load_module()
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE working_memory (id TEXT)")
        assert module._orphan_rowids(con, "vec_absent", "working_memory") == []
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            module._orphan_rowids(con, "vec_absent", "working_memory", strict=True)
    finally:
        con.close()


def test_episodic_coverage_comes_from_vec_episodes_when_loadable(tmp_path):
    """Issue #67 item 5: the vec0 table owns episodic vectors, so count there."""
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=200, consolidated=200)
    add_vec_tables(db, vec_working_rowids=tuple(range(1, 201)), vec_episodes_rowids=(1, 2, 3))
    report = run("report", "--db-path", str(db))
    assert report.returncode == 0, report.stderr
    assert "episodic-embeddings=3/5(60%)" in report.stdout
    assert "episodic-unembedded=2" in report.stdout


def test_plain_stdlib_runs_cleanly_without_sqlite_vec(tmp_path):
    """A cron interpreter with no sqlite_vec must not fail on a vec0 store."""
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=200, consolidated=200)
    add_vec_tables(db, vec_working_rowids=(*range(1, 201), 9001), vec_episodes_rowids=(1, 9002))
    env = without_sqlite_vec(tmp_path)

    report = run("report", "--db-path", str(db), env=env)
    assert report.returncode == 0, report.stderr
    assert "working-embeddings=200/200(100%)" in report.stdout
    assert "vec_working=" not in report.stdout and "vec_episodes=" not in report.stdout

    verify = run("verify", "--db-path", str(db), env=env)
    assert verify.returncode == 0, verify.stderr
    assert "vec_working" not in verify.stdout, "an unreadable vec0 table is not a count"

    dry = run("sweep-orphans", "--db-path", str(db), "--dry-run", env=env)
    assert dry.returncode == 1, "unreadable vec0 table must fail loudly instead of reporting clean"
    assert "vec_working" in dry.stderr
    sweep = run("sweep-orphans", "--db-path", str(db), env=env)
    assert sweep.returncode == 1, "unreadable vec0 table must fail loudly"
    assert "vec_working" in sweep.stderr


def test_empty_content_rows_do_not_trigger_unfixable_coverage_gap(tmp_path):
    db = make_engine_db(tmp_path / "mnemosyne.db", working=100, embedded=100, consolidated=100)
    con = sqlite3.connect(db)
    con.execute("DELETE FROM episodic_memory")
    con.execute(
        "INSERT INTO working_memory (id, content, consolidated_at) VALUES ('empty-1', '', 't')"
    )
    con.commit()
    con.close()

    result = run("verify", "--db-path", str(db), env={"MNEMOSYNE_EMBEDDING_GAP_ERROR": "1"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == ""


def test_majority_embedding_model_mismatch_fails_verify(tmp_path):
    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=200, consolidated=200)
    con = sqlite3.connect(db)
    con.execute("UPDATE memory_embeddings SET model = 'BAAI/bge-small-en-v1.5' WHERE rowid <= 50")
    con.execute("UPDATE memory_embeddings SET model = 'other/legacy-model' WHERE rowid > 50")
    con.commit()
    con.close()

    result = run("verify", "--db-path", str(db))
    assert result.returncode == 1, "a majority mismatch makes every recall score garbage"
    assert "150/200 stored embeddings use a model other than the active" in result.stdout
    assert "other/legacy-model" in result.stdout and "reindex" in result.stdout

    matching = run(
        "verify", "--db-path", str(db), env={"MNEMOSYNE_EMBEDDING_MODEL": "other/legacy-model"}
    )
    assert matching.returncode == 0, matching.stdout
    assert matching.stdout.strip() == "", "the active model agreeing makes the store coherent"


def test_active_embedding_model_is_read_from_the_engine_config(tmp_path):
    store = tmp_path / "hermes" / "mnemosyne" / "data"
    store.mkdir(parents=True)
    db = make_engine_db(store / "mnemosyne.db", embedded=200, consolidated=200)
    con = sqlite3.connect(db)
    con.execute("UPDATE memory_embeddings SET model = 'custom/local-model'")
    con.commit()
    con.close()
    (store.parent / "config.yaml").write_text(
        "# engine configuration\nembedding_model: custom/local-model\n", encoding="utf-8"
    )
    result = run("verify", "--db-path", str(db))
    assert result.returncode == 0, result.stdout
    assert result.stdout.strip() == ""

    (store.parent / "config.yaml").write_text(
        "embedding_model: BAAI/bge-small-en-v1.5  # reverted\n", encoding="utf-8"
    )
    reverted = run("verify", "--db-path", str(db))
    assert reverted.returncode == 1
    assert "custom/local-model" in reverted.stdout


# --------------------------------------------------------------------------- #
# Issue #67 item 4: engine-side backfill, guarded like every other engine call
# --------------------------------------------------------------------------- #
def test_backfill_refuses_missing_db_and_accepts_custom_name(tmp_path):
    missing = tmp_path / "mnemosyne.db"
    result = run("backfill", "--db-path", str(missing))
    assert result.returncode == 1
    assert "no database" in result.stderr
    assert not missing.exists(), "backfill must never let the engine create a store"

    custom = make_engine_db(tmp_path / "custom.db", working=2, embedded=1, consolidated=0)
    engine = shutil.which("mnemosyne")
    if engine and pathlib.Path(engine).with_name("python").exists():
        plan = run("backfill", "--db-path", str(custom), "--dry-run")
        assert plan.returncode == 0, plan.stdout + plan.stderr
        assert '"working_missing": 1' in plan.stdout, "dry-run prints the plan without -v"


def test_backfill_reports_a_missing_engine_function(tmp_path):
    """The probe runs under the engine interpreter and its refusal is surfaced."""
    beam_modules = support.import_engine("mnemosyne.core.beam")
    if beam_modules is None:
        return  # direct run without pytest: skip printed above
    (beam,) = beam_modules
    if hasattr(beam, "backfill_missing_embeddings"):
        pytest.skip("this engine build provides backfill_missing_embeddings")
    engine = shutil.which("mnemosyne")
    if not engine or not pathlib.Path(engine).with_name("python").exists():
        support.require(False, "engine CLI with a sibling interpreter is not installed")
        return

    db = make_engine_db(tmp_path / "mnemosyne.db", embedded=10)
    result = run("backfill", "--db-path", str(db), "--dry-run", env={"MNEMOSYNE_CLI": engine})
    assert result.returncode == 78, result.stdout + result.stderr
    assert "backfill_missing_embeddings" in result.stderr
    assert "reindex" in result.stderr, "the refusal names what to do instead"


def test_engine_cmd_finds_windows_console_script_beside_interpreter(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("mnemosyne_maintain", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    python_exe = scripts / "python.exe"
    python_exe.write_text("", encoding="utf-8")
    cli = scripts / "mnemosyne.exe"
    cli.write_text("", encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.delenv("MNEMOSYNE_CLI", raising=False)
    monkeypatch.setattr(module.os, "access", lambda path, mode: True)
    monkeypatch.setattr(module.sys, "executable", str(python_exe))
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    home = tmp_path / "hermes"
    home.mkdir()
    assert module.engine_cmd(home, windows=True) == [str(cli)]
    assert module.engine_python(home, windows=True) == str(python_exe)
