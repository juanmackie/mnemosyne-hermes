#!/usr/bin/env python3
"""Maintenance for the unified v4 Mnemosyne memory database (stdlib only).

Commands:
  backup [--keep N]  consistent SQLite snapshot + quick_check, prune old snapshots
  verify               read-only state.inspect() + PRAGMA integrity_check
  report               one-line size, WAL, schema version and row count

Rules:
* Quiet on success; loud (stderr + non-zero exit) on failure.
* Never create a missing database. Read-only paths open only existing files.
* ``backup`` is the only command that writes, and it writes only a new snapshot.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT / "src", ROOT / "integrations" / "hermes-provider"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

BACKUP_PREFIX = "mnemosyne-"
DEFAULT_KEEP = 14
SQLITE_HEADER = b"SQLite format 3\x00"


class ConfigError(RuntimeError):
    """The selected Hermes configuration cannot be read safely."""


def say(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def hermes_home(explicit: str | None = None) -> Path:
    for value in (explicit, os.environ.get("HERMES_HOME")):
        if value:
            return Path(value).expanduser()
    return Path.home() / ".hermes"


def resolve_db_path(explicit: str | None, home: Path) -> Path:
    """Same precedence as the provider: explicit > config > env > provider default."""
    if explicit:
        return Path(explicit).expanduser()
    try:
        from hermes_memory_provider.config import resolve_db_path as provider_resolve
    except ImportError as exc:
        raise ConfigError(f"cannot import the provider's config resolver: {exc}") from exc
    try:
        return Path(provider_resolve(str(home)))
    except Exception as exc:  # provider ConfigError and read failures
        raise ConfigError(str(exc)) from exc


def ro_uri(path: Path) -> str:
    resolved = path.resolve().as_posix()
    if not resolved.startswith("/"):
        resolved = "/" + resolved
    return f"file:{quote(resolved, safe='/:')}?mode=ro"


def connect_readonly(db: Path, timeout: float = 30.0) -> sqlite3.Connection:
    if not db.exists():
        raise FileNotFoundError(db)
    return sqlite3.connect(ro_uri(db), uri=True, timeout=timeout)


def inspect_store(db: Path):
    from mnemosyne_lite import state

    return state.inspect(str(db))


def check_integrity(con: sqlite3.Connection, pragma: str = "integrity_check") -> tuple[bool, str]:
    row = con.execute(f"PRAGMA {pragma}").fetchone()
    result = row[0] if row else "no result"
    return result == "ok", str(result)


def cmd_verify(args: argparse.Namespace) -> int:
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        warn(f"verify FAILED: no database at {db}")
        return 1
    report = inspect_store(db)
    if report.state.value != "current":
        warn(f"verify FAILED: {db}: state={report.state.value} severity={report.severity.value}")
        warn(report.detail)
        return 1
    try:
        con = connect_readonly(db)
        try:
            ok, result = check_integrity(con, "integrity_check")
        finally:
            con.close()
    except sqlite3.Error as exc:
        warn(f"verify FAILED: {db}: {exc}")
        return 1
    if not ok:
        warn(f"verify FAILED: integrity_check returned {result}")
        return 1
    if args.verbose:
        say(f"verify: ok state=current schema=v{report.schema_version} path={db}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    db = resolve_db_path(args.db_path, hermes_home(args.hermes_home))
    if not db.exists():
        warn(f"report FAILED: no database at {db}")
        return 1
    report = inspect_store(db)
    if report.state.value != "current":
        warn(f"report FAILED: {db}: state={report.state.value} severity={report.severity.value}")
        warn(report.detail)
        return 1
    try:
        con = connect_readonly(db)
        try:
            rows = int(con.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
            ok, result = check_integrity(con, "quick_check")
        finally:
            con.close()
    except sqlite3.Error as exc:
        warn(f"report FAILED: {db}: {exc}")
        return 1
    size = db.stat().st_size
    wal_path = Path(f"{db}-wal")
    wal = wal_path.stat().st_size if wal_path.exists() else 0
    if not ok:
        warn(f"report FAILED: quick_check returned {result}")
        return 1
    say(
        f"report: path={db} state=current schema=v{report.schema_version} "
        f"rows={rows} size={size}B wal={wal}B integrity=ok"
    )
    return 0


def _is_complete_snapshot(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        size = path.stat().st_size
        if size < 512:
            return False
        for suffix in ("-wal", "-journal"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.exists() and sidecar.stat().st_size > 0:
                return False
        with path.open("rb") as handle:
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


def _reserve_snapshot(target_dir: Path, stamp: str) -> Path:
    for index in range(1, 1000):
        suffix = "" if index == 1 else f"-{index}"
        candidate = target_dir / f"{BACKUP_PREFIX}{stamp}{suffix}.db"
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate
    raise FileExistsError(f"no free snapshot name in {target_dir}")


def _prune(target_dir: Path, keep: int) -> list[Path]:
    if keep <= 0:
        return []
    owned = sorted(
        (p for p in target_dir.glob(f"{BACKUP_PREFIX}*.db") if _is_complete_snapshot(p)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = []
    for path in owned[keep:]:
        if not _is_complete_snapshot(path):
            continue
        path.unlink(missing_ok=True)
        removed.append(path)
    return removed


def backup_dir(explicit: str | None, home: Path) -> Path:
    for value in (explicit, os.environ.get("MNEMOSYNE_BACKUP_DIR")):
        if value:
            return Path(value).expanduser()
    return home / "backups" / "mnemosyne"


def cmd_backup(args: argparse.Namespace) -> int:
    home = hermes_home(args.hermes_home)
    db = resolve_db_path(args.db_path, home)
    if not db.exists():
        warn(f"backup FAILED: no database at {db} (nothing was created)")
        return 1
    target_dir = backup_dir(args.backup_dir, home)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    partial = target_dir / f".{BACKUP_PREFIX}{stamp}.{os.getpid()}.partial"
    partial.unlink(missing_ok=True)
    try:
        src = connect_readonly(db)
        try:
            dst = sqlite3.connect(partial)
            try:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst.close()
        finally:
            src.close()
        con = connect_readonly(partial)
        try:
            ok, result = check_integrity(con, "quick_check")
        finally:
            con.close()
        if not ok:
            warn(f"backup FAILED: snapshot quick_check returned {result}")
            return 1
        with contextlib.suppress(OSError):
            os.chmod(partial, 0o600)
        final = _reserve_snapshot(target_dir, stamp)
        os.replace(partial, final)
    except (sqlite3.Error, OSError) as exc:
        warn(f"backup FAILED: {exc}")
        return 1
    finally:
        partial.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            Path(f"{partial}-wal").unlink(missing_ok=True)
    pruned = _prune(target_dir, args.keep)
    if args.verbose:
        say(
            f"backup: {final} ({final.stat().st_size} bytes)"
            + (f"; pruned {len(pruned)}" if pruned else "")
        )
    return 0


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db-path", default=argparse.SUPPRESS, help="explicit database path")
    parser.add_argument(
        "--hermes-home",
        default=argparse.SUPPRESS,
        help="Hermes home (default: $HERMES_HOME or ~/.hermes)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print success detail too",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Maintenance for the unified v4 Mnemosyne memory database.",
    )
    add_common(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    backup = sub.add_parser("backup", help="snapshot + quick_check + retention")
    add_common(backup)
    backup.add_argument(
        "--keep", type=int, default=DEFAULT_KEEP, help="snapshots to retain (default: 14)"
    )
    backup.add_argument(
        "--backup-dir", help="snapshot directory (default: HERMES_HOME/backups/mnemosyne)"
    )

    verify = sub.add_parser("verify", help="read-only state.inspect() + integrity_check")
    add_common(verify)

    report = sub.add_parser("report", help="one-line size, WAL, schema and row count")
    add_common(report)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.db_path = getattr(args, "db_path", None)
    args.hermes_home = getattr(args, "hermes_home", None)
    args.verbose = getattr(args, "verbose", False)
    handlers = {"backup": cmd_backup, "verify": cmd_verify, "report": cmd_report}
    try:
        return handlers[args.command](args)
    except ConfigError as exc:
        warn(f"{args.command} FAILED: {exc}")
        return 1
    except FileNotFoundError as exc:
        warn(f"{args.command} FAILED: no database at {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
