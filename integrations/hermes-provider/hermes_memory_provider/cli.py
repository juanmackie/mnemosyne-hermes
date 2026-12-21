"""CLI commands for the native Mnemosyne provider: ``hermes mnemosyne <cmd>``."""

from __future__ import annotations

import json
import os
import sqlite3
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

try:
    from . import config as _config
except ImportError:  # spec_from_file_location load without a parent package
    import importlib.util

    _path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
    _spec = importlib.util.spec_from_file_location("_mnemosyne_hermes_config", _path)
    if _spec is None or _spec.loader is None:
        raise ImportError(f"cannot load provider config: {_path}") from None
    _config = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = _config
    _spec.loader.exec_module(_config)

DEFAULT_NAMESPACE = _config.DEFAULT_NAMESPACE
DOCTOR_EXIT_CODES = {
    "current": 0,
    "missing": 0,
    "empty": 0,
    "legacy": 1,
    "newer": 2,
    "unrecognised": 2,
    "foreign": 2,
    "not-sqlite": 2,
    "locked": 2,
}


def register_cli(target: Any) -> None:
    """Register the ``mnemosyne`` command group on a Hermes ctx or argparse parser."""
    if hasattr(target, "register_cli_command"):
        target.register_cli_command(
            name="mnemosyne",
            help="Manage Mnemosyne memory",
            description="Inspect, query, back up and migrate the native Mnemosyne memory store.",
            setup_fn=register_cli,
            handler_fn=mnemosyne_command,
        )
        return
    commands = (
        target.add_subparsers(dest="mnemosyne_cmd") if hasattr(target, "add_subparsers") else target
    )
    if hasattr(target, "set_defaults"):
        target.set_defaults(func=mnemosyne_command)

    def add(name: str, help_text: str) -> Any:
        parser = commands.add_parser(name, help=help_text)
        parser.add_argument("--db-path", default=None, help="Override the resolved store path")
        return parser

    doctor = add("doctor", "Check the memory store (read-only)")
    doctor.add_argument("--no-fix", action="store_true", help="Diagnose only (always read-only)")
    doctor.add_argument("--format", choices=("text", "json"), default="text")

    stats = add("stats", "Show store statistics")
    stats.add_argument("--format", choices=("text", "json"), default="text")

    recall = add("recall", "Search memories")
    recall.add_argument("query")
    recall.add_argument("--limit", type=int, default=10)
    recall.add_argument("--format", choices=("json", "cards", "text"), default="text")

    inspect_cmd = add("inspect", "Inspect one memory by id")
    inspect_cmd.add_argument("--id", dest="memory_id", required=True)
    inspect_cmd.add_argument("--format", choices=("json", "text"), default="json")

    backup = add("backup", "Back up the memory store")
    backup.add_argument("--output", required=True)

    migrate = add("migrate-from-beam", "Migrate a legacy BEAM SQLite database")
    migrate.add_argument("--source", required=True)
    migrate.add_argument("--dry-run", action="store_true")
    migrate.add_argument("--format", choices=("json", "text"), default="json")


def mnemosyne_command(args: Any) -> int:
    """Dispatch one subcommand; non-zero results raise SystemExit for the Hermes CLI."""
    code = _dispatch(args)
    if code:
        raise SystemExit(code)
    return 0


def _dispatch(args: Any) -> int:
    command = getattr(args, "mnemosyne_cmd", None)
    if not command:
        print("Usage: hermes mnemosyne {doctor|stats|recall|inspect|backup|migrate-from-beam}")
        return 1
    handlers = {
        "doctor": cmd_doctor,
        "stats": cmd_stats,
        "recall": cmd_recall,
        "inspect": cmd_inspect,
        "backup": cmd_backup,
        "migrate-from-beam": cmd_migrate_from_beam,
    }
    handler = handlers.get(command)
    if handler is None:
        print(f"mnemosyne: unknown subcommand: {command}", file=sys.stderr)
        return 1
    try:
        return handler(args)
    except _config.ConfigError as exc:
        print(f"mnemosyne: configuration error: {exc}", file=sys.stderr)
    except Exception as exc:
        print(f"mnemosyne: {exc}", file=sys.stderr)
    return 2 if command == "doctor" else 1


def _resolved_db_path(args: Any) -> str:
    return _config.resolve_db_path(
        os.environ.get("HERMES_HOME") or None, db_path=getattr(args, "db_path", None)
    )


def _db_writable(db_path: str) -> tuple[bool, str]:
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


def cmd_doctor(args: Any) -> int:
    """Strictly read-only health report. Never creates a DB or config file."""
    _config.ensure_lite_importable()
    from mnemosyne_lite.state import inspect as inspect_store

    db_path = _resolved_db_path(args)
    report = inspect_store(db_path)
    state_name = report.state.value
    exit_code = DOCTOR_EXIT_CODES.get(state_name, 2)
    writable, writable_detail = _db_writable(db_path)
    if not writable:
        exit_code = 2
    provider_package = os.path.dirname(os.path.abspath(__file__))
    payload = report.to_dict()
    payload.update(
        {
            "provider_package": provider_package,
            "writable": writable,
            "writable_detail": writable_detail,
            "exit_code": exit_code,
        }
    )
    if (getattr(args, "format", "text") or "text") == "json":
        print(json.dumps(payload, default=str))
        return exit_code
    schema = (
        f"v{report.schema_version} (target v{payload.get('schema_target')})"
        if report.schema_version is not None
        else f"absent (target v{payload.get('schema_target')})"
    )
    print(f"memory DB: {db_path}")
    print(f"provider package: {provider_package}")
    print(f"State: {state_name} ({report.severity.value})")
    print(f"Schema: {schema}")
    print(f"Writable: {'yes' if writable else 'no'} — {writable_detail}")
    print(f"Detail: {report.detail}")
    if report.next_actions:
        print("Next:")
        print("\n".join(f"  {action}" for action in report.next_actions))
    return exit_code


def _open_storage(db_path: str) -> Any:
    _config.ensure_lite_importable()
    from mnemosyne_lite.state import StoreState
    from mnemosyne_lite.state import inspect as inspect_store
    from mnemosyne_lite.storage import PythonMemoryStorage, StorageError

    report = inspect_store(db_path)
    if report.state is StoreState.MISSING:
        raise StorageError(f"no Mnemosyne database at {db_path} (nothing was created)")
    if report.state in (
        StoreState.NEWER,
        StoreState.UNRECOGNISED,
        StoreState.FOREIGN,
        StoreState.NOT_SQLITE,
        StoreState.LOCKED,
    ):
        raise StorageError(report.detail)
    return PythonMemoryStorage(db_path)


def cmd_stats(args: Any) -> int:
    db_path = _resolved_db_path(args)
    storage = _open_storage(db_path)
    try:
        doc = storage.describe()
        payload = {
            "ok": True,
            "db_path": db_path,
            "memory_count": doc.get("memory_count", 0),
            "schema_version": storage.SCHEMA_VERSION,
            "namespaces": doc.get("namespaces", {}),
            "date_range": doc.get("date_range", {}),
        }
    finally:
        storage.close()
    if (getattr(args, "format", "text") or "text") == "json":
        print(json.dumps(payload, default=str))
    else:
        print(f"db_path: {payload['db_path']}")
        print(f"memory_count: {payload['memory_count']}")
        print(f"schema_version: {payload['schema_version']}")
        print(f"namespaces: {payload['namespaces']}")
    return 0


def _render_rows(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No memories found."
    columns = ("id", "importance", "kind", "scope", "content")
    headers = [column.upper() for column in columns]
    values = [
        [
            " ".join(str(row.get(c) if row.get(c) not in (None, "") else "-").split())
            for c in columns
        ]
        for row in rows
    ]
    widths = [max(len(headers[i]), *(len(row[i]) for row in values)) for i in range(5)]
    lines = [
        "  ".join(headers[i].ljust(widths[i]) for i in range(5)),
        "  ".join("-" * widths[i] for i in range(5)),
    ]
    lines.extend("  ".join(row[i].ljust(widths[i]) for i in range(5)) for row in values)
    return "\n".join(lines)


def cmd_recall(args: Any) -> int:
    query = getattr(args, "query", "")
    if not isinstance(query, str) or not query.strip():
        print("mnemosyne: query is required", file=sys.stderr)
        return 1
    db_path = _resolved_db_path(args)
    storage = _open_storage(db_path)
    try:
        rows = storage.recall(
            query, namespace=DEFAULT_NAMESPACE, max_results=int(getattr(args, "limit", 10) or 10)
        )
        output_format = getattr(args, "format", "text") or "text"
        if output_format == "json":
            print(
                json.dumps(
                    {"ok": True, "query": query, "count": len(rows), "results": rows},
                    default=str,
                )
            )
        elif output_format == "cards":
            from mnemosyne_lite.cards import DEFAULT_CARD_CHARS, render_recall_cards

            print(
                render_recall_cards(
                    rows,
                    query,
                    storage.count_matching(query, namespace=DEFAULT_NAMESPACE),
                    storage.count(),
                    DEFAULT_CARD_CHARS,
                )
            )
        else:
            print(_render_rows(rows))
    finally:
        storage.close()
    return 0


def cmd_inspect(args: Any) -> int:
    memory_id = str(getattr(args, "memory_id", None) or getattr(args, "id", "") or "").strip()
    if not memory_id:
        print("mnemosyne: --id is required", file=sys.stderr)
        return 1
    storage = _open_storage(_resolved_db_path(args))
    try:
        row = storage.get_memory(memory_id)
    finally:
        storage.close()
    output_format = getattr(args, "format", "json") or "json"
    if row is None:
        if output_format == "json":
            print(json.dumps({"ok": False, "error": f"memory not found: {memory_id}"}))
        else:
            print(f"not found: {memory_id}", file=sys.stderr)
        return 1
    payload = {"ok": True, **row}
    if output_format == "json":
        print(json.dumps(payload, default=str))
    else:
        for key in (
            "id",
            "content",
            "kind",
            "scope",
            "session_id",
            "importance",
            "created_at",
            "valid_until",
            "metadata_json",
        ):
            print(f"{key}: {payload.get(key)}")
    return 0


def cmd_backup(args: Any) -> int:
    output = getattr(args, "output", None)
    if not output:
        print("mnemosyne: --output is required", file=sys.stderr)
        return 1
    db_path = _resolved_db_path(args)
    if not os.path.exists(db_path):
        print(
            f"mnemosyne: no Mnemosyne database at {db_path} (nothing was created)", file=sys.stderr
        )
        return 1
    destination = os.path.expanduser(str(output))
    if os.path.abspath(destination) == os.path.abspath(db_path):
        print("mnemosyne: --output must differ from the database path", file=sys.stderr)
        return 1
    parent = os.path.dirname(os.path.abspath(destination))
    if not os.path.isdir(parent):
        print(f"mnemosyne: output directory does not exist: {parent}", file=sys.stderr)
        return 1
    import pathlib

    source_uri = pathlib.Path(db_path).expanduser().resolve().as_uri() + "?mode=ro"
    source = sqlite3.connect(source_uri, uri=True)
    try:
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    print(
        json.dumps(
            {
                "ok": True,
                "source": db_path,
                "backup": destination,
                "bytes": os.path.getsize(destination),
            }
        )
    )
    return 0


def cmd_migrate_from_beam(args: Any) -> int:
    source = str(getattr(args, "source", "") or "")
    source_path = os.path.expanduser(source)
    if not source or not os.path.isfile(source_path):
        print(f"mnemosyne: legacy BEAM source not found: {source}", file=sys.stderr)
        return 1
    target = _resolved_db_path(args)
    _config.ensure_lite_importable()
    from pathlib import Path

    from mnemosyne_lite.migrate_beam import migrate_beam_to_storage

    if getattr(args, "dry_run", False):
        result = migrate_beam_to_storage(
            Path(source_path), None, namespace=DEFAULT_NAMESPACE, dry_run=True
        )
    else:
        from mnemosyne_lite.storage import PythonMemoryStorage

        storage = PythonMemoryStorage(target)
        try:
            result = migrate_beam_to_storage(
                Path(source_path), storage, namespace=DEFAULT_NAMESPACE
            )
        finally:
            storage.close()
    payload = dict(result)
    payload["target_db_path"] = target
    if (getattr(args, "format", "json") or "json") == "json":
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(
            f"migrated={payload.get('migrated', 0)} "
            f"would_migrate={payload.get('would_migrate', 0)} "
            f"skipped_duplicates={payload.get('skipped_duplicates', 0)} target={target}"
        )
    return 0
