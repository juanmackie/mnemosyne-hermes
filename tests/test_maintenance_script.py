"""Tests for scripts/maintenance/mnemosyne-maintain.py and install-crons.sh."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from mnemosyne_lite.storage import PythonMemoryStorage

ROOT = Path(__file__).resolve().parent.parent
MAINTAIN = ROOT / "scripts" / "maintenance" / "mnemosyne-maintain.py"
INSTALL_CRONS = ROOT / "scripts" / "maintenance" / "install-crons.sh"


def _run_maintain(
    *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(MAINTAIN), *args],
        capture_output=True,
        text=True,
        env=merged,
        check=False,
    )


def _seed_store(db: Path) -> None:
    store = PythonMemoryStorage(str(db))
    try:
        store.remember("Remember backup test fact", "default", 7)
    finally:
        store.close()


def test_backup_verify_report_and_pruning():
    with tempfile.TemporaryDirectory() as d:
        home = Path(d) / "hermes"
        db = home / "mnemosyne" / "data" / "mnemosyne.db"
        bdir = Path(d) / "backups"
        db.parent.mkdir(parents=True)
        _seed_store(db)

        verify = _run_maintain("verify", "--db-path", str(db), "--verbose")
        assert verify.returncode == 0, verify.stderr
        assert "state=current" in verify.stdout

        report = _run_maintain("report", "--db-path", str(db))
        assert report.returncode == 0, report.stderr
        assert "rows=1" in report.stdout and "integrity=ok" in report.stdout

        for _ in range(3):
            res = _run_maintain(
                "backup",
                "--db-path",
                str(db),
                "--backup-dir",
                str(bdir),
                "--keep",
                "2",
                "--verbose",
            )
            assert res.returncode == 0, res.stderr

        snaps = sorted(bdir.glob("mnemosyne-*.db"))
        assert len(snaps) == 2, snaps
        for snap in snaps:
            conn = sqlite3.connect(snap)
            try:
                assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
            finally:
                conn.close()


def test_commands_refuse_missing_and_foreign_databases_without_mutation():
    with tempfile.TemporaryDirectory() as d:
        missing = Path(d) / "absent.db"
        for cmd in ("verify", "report", "backup"):
            extra = ("--backup-dir", d) if cmd == "backup" else ()
            res = _run_maintain(cmd, "--db-path", str(missing), *extra)
            assert res.returncode == 1
            assert not missing.exists()

        foreign = Path(d) / "foreign.db"
        conn = sqlite3.connect(foreign)
        conn.execute("CREATE TABLE other (x TEXT)")
        conn.commit()
        conn.close()
        before = foreign.read_bytes()

        res = _run_maintain("verify", "--db-path", str(foreign))
        assert res.returncode == 1
        assert "state=foreign" in res.stderr
        assert foreign.read_bytes() == before


def test_install_crons_dry_run_create_list_and_uninstall():
    if os.name == "nt":
        return
    with tempfile.TemporaryDirectory() as d:
        home = Path(d) / "hermes"
        home.mkdir()
        db = home / "mnemosyne" / "data" / "mnemosyne.db"
        db.parent.mkdir(parents=True)
        _seed_store(db)

        state_file = Path(d) / "cron_state.txt"
        fake_hermes = Path(d) / "fake-hermes"
        fake_hermes.write_text(
            f"""#!/usr/bin/env bash
set -euo pipefail
STATE="{state_file}"
case "${{1:-}}:${{2:-}}" in
  cron:list)
    if [[ -f "$STATE" ]]; then
      echo "  a1b2c3d4e5f6 [active]"
      echo "    Name:      mnemosyne-backup"
    fi
    ;;
  cron:create)
    echo "created $*" > "$STATE"
    ;;
  cron:remove)
    rm -f "$STATE"
    ;;
  *) exit 1 ;;
esac
""",
            encoding="utf-8",
        )
        fake_hermes.chmod(fake_hermes.stat().st_mode | stat.S_IXUSR)

        env = os.environ.copy()
        env.update(
            {
                "HERMES_HOME": str(home),
                "HERMES_BIN": str(fake_hermes),
                "PYTHON_BIN": sys.executable,
            }
        )

        dry = subprocess.run(
            ["bash", str(INSTALL_CRONS), "--dry-run"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert dry.returncode == 0, dry.stderr
        assert "Dry run" in dry.stdout
        assert not state_file.exists()

        install = subprocess.run(
            ["bash", str(INSTALL_CRONS)], capture_output=True, text=True, env=env, check=False
        )
        assert install.returncode == 0, install.stderr
        assert (home / "scripts" / "mnemosyne-backup.sh").is_file()

        listing = subprocess.run(
            ["bash", str(INSTALL_CRONS), "--list"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert listing.returncode == 0 and "present" in listing.stdout

        uninstall = subprocess.run(
            ["bash", str(INSTALL_CRONS), "--uninstall"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert uninstall.returncode == 0, uninstall.stderr
        assert not (home / "scripts" / "mnemosyne-backup.sh").exists()
