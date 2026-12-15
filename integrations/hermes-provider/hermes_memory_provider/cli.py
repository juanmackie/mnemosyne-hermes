"""CLI commands for Mnemosyne memory provider.

Available via: hermes mnemosyne <subcommand>
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

# T7: see the matching guard in __init__.py. Only add the repo sibling dir when
# it really holds the package; a copied install must not shadow the engine.
_mnemosyne_root = Path(__file__).resolve().parent.parent
if (_mnemosyne_root / "hermes_memory_provider").is_dir() and str(_mnemosyne_root) not in sys.path:
    sys.path.insert(0, str(_mnemosyne_root))

# LOCAL PATCH (P30): no Hermes version requirement. The detected version is
# reported by `doctor` for diagnosis only and never gates anything.


def detect_hermes_version():
    """Best-effort Hermes version; None when undetectable."""
    try:
        import importlib.metadata as _md
        return _md.version("hermes-agent")
    except Exception:
        pass
    try:
        # LOCAL PATCH (P12): import_module rather than `import agent`. Same
        # lookup at runtime, but the `agent` module only exists inside a Hermes
        # install, so a static import here reads as a hard dependency on a
        # module this package does not declare.
        import importlib as _il
        return getattr(_il.import_module("agent"), "__version__", None)
    except Exception:
        return None


def engine_version():
    try:
        import mnemosyne
        return getattr(mnemosyne, "__version__", "unknown")
    except Exception:
        return "unknown"


# LOCAL PATCH: P31 one read-only path resolver shared with the provider.
from .configuration import active_home, resolve_db_path


def resolve_effective_db_path(hermes_home=None, **kwargs):
    """Resolve the selected profile's store without importing engine constructors."""
    return resolve_db_path(hermes_home, **kwargs)


def describe_memory_location(db_path, hermes_home):
    """Return header lines naming where memory actually lives (T6)."""
    home = hermes_home or os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    lines = [
        f"memory DB: {db_path or 'unresolved'}",
        f"provider package: {Path(__file__).resolve().parent}",
        f"engine version: {engine_version()}",
        f"HERMES_HOME: {home}",
    ]
    if db_path:
        try:
            db = Path(str(db_path)).expanduser().resolve()
            home_path = Path(str(home)).expanduser().resolve()
            if home_path not in db.parents:
                lines.append(
                    "WARNING: memory DB is OUTSIDE $HERMES_HOME; logs and memory are split. "
                    "Unset MNEMOSYNE_DATA_DIR/MNEMOSYNE_DB_PATH or set memory.mnemosyne.db_path "
                    "under $HERMES_HOME."
                )
        except Exception:
            pass
    return lines


def _file_digest(path):
    """sha256 as base64url without padding — the wheel RECORD / manifest format."""
    import base64
    import hashlib

    data = hashlib.sha256(Path(path).read_bytes()).digest()
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _copy_payload_digests(plugin_path):
    """Hash payload files, excluding only the root marker and runtime caches."""
    import os

    root = Path(plugin_path)
    files = {}
    for current, directories, names in os.walk(root, followlinks=False):
        current_path = Path(current)
        for directory in directories:
            if (current_path / directory).is_symlink():
                raise ValueError(f"provider copy contains a symlink: {current_path / directory}")
        directories[:] = [name for name in directories if name != "__pycache__"]
        for name in names:
            path = current_path / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"provider copy contains a non-regular file: {path}")
            relative = path.relative_to(root).as_posix()
            if relative == "PROVENANCE.json":
                continue
            files[relative] = _file_digest(path)
    return files


def _verified_copy(plugin_path, expected_source=None):
    """Return (ok, detail) for a complete, unchanged installer-created copy.

    Windows cannot create a directory symlink without Developer Mode, so
    `install.sh --copy` writes a versioned digest inventory for every package
    file. `__pycache__` directories and only the root marker are excluded.
    Python adds bytecode caches at runtime; top-level `.pyc` and nested
    marker-named files are included. The inventory also rejects missing,
    additional, and symlinked payload files.
    """
    # LOCAL PATCH (P13): verified copies must cover the complete importable
    # package, not just __init__.py and cli.py.
    marker = Path(plugin_path) / "PROVENANCE.json"
    if marker.is_symlink() or not marker.is_file():
        return False, (
            f"plugin target {plugin_path} is not the canonical provider "
            "(expected .../integrations/hermes-provider/hermes_memory_provider) "
            "and has no regular PROVENANCE.json, so it cannot be verified as a copy. "
            "Run `./install.sh --copy` to create one."
        )
    try:
        import json

        recorded = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(recorded, dict) or recorded.get("format_version") != 1:
            return False, f"{marker} uses an unsupported provenance format; reinstall with ./install.sh --copy"
        files = recorded.get("files")
        if not isinstance(files, dict) or not files or not all(
            isinstance(name, str) and isinstance(digest, str)
            for name, digest in files.items()
        ):
            return False, f"{marker} records no valid file digests"
        if expected_source is not None:
            source = Path(recorded.get("copied_from", "")).resolve()
            if source != Path(expected_source).resolve():
                return False, f"{marker} was not created from the current canonical provider source"
        actual_files = _copy_payload_digests(plugin_path)
    except Exception as e:
        return False, f"{marker} is unreadable or invalid: {e}"

    if set(files) != set(actual_files):
        missing = sorted(set(files) - set(actual_files))
        added = sorted(set(actual_files) - set(files))
        return False, f"{marker} payload inventory changed (missing={missing}, added={added})"
    for name, expected in files.items():
        actual = actual_files[name]
        if actual != expected:
            return False, (
                f"{Path(plugin_path) / name} does not match the digest recorded in {marker} "
                f"({actual} != {expected}). The copy was edited after it was "
                "installed; re-run ./install.sh --copy."
            )
    return True, f"a verified copy of the canonical provider (from {recorded.get('copied_from', 'unknown')})"


def check_provider_provenance(plugin_path):
    """Return (ok, message) for a $HERMES_HOME/plugins/mnemosyne target (T7)."""
    resolved = Path(os.path.realpath(str(plugin_path)))
    parts = resolved.parts
    if "integrations" in parts:
        idx = parts.index("integrations")
        if idx + 1 < len(parts) and parts[idx + 1] == "hermes":
            return False, (
                f"plugin target {resolved} is the RETIRED provider tree (integrations/hermes)"
            )

    canonical = (
        resolved.name == "hermes_memory_provider"
        and resolved.parent.name == "hermes-provider"
        and resolved.parent.parent.name == "integrations"
    )
    if canonical:
        origin = "the canonical provider"
    else:
        # LOCAL PATCH (P13): a copy is an acceptable install where symlinks are
        # not available, as long as it is the copy this repo made and has not
        # been edited since. Without this, `install.sh --copy` produced an
        # install that doctor refused.
        ok, detail = _verified_copy(resolved)
        if not ok:
            return False, detail
        origin = detail

    init_py = resolved / "__init__.py"
    cli_py = resolved / "cli.py"
    if not init_py.is_file():
        return False, f"provider {resolved} has no __init__.py"
    init_text = init_py.read_text(encoding="utf-8", errors="replace")
    if "def register_memory_provider" not in init_text or "def register(" not in init_text:
        return False, f"provider {resolved} is missing register()/register_memory_provider()"
    cli_text = cli_py.read_text(encoding="utf-8", errors="replace") if cli_py.is_file() else ""
    for fn in ("register_cli", "mnemosyne_command"):
        if f"def {fn}" not in cli_text:
            return False, f"provider cli.py is missing {fn} (Hermes CLI handler contract)"
    return True, f"plugin target {resolved} is {origin}"


def _provider_registration_count():
    """Count providers a single register call yields; (count, detail)."""
    try:
        try:
            from . import register_memory_provider
        except ImportError:
            from hermes_memory_provider import register_memory_provider
    except Exception as e:
        return None, f"could not import provider registration: {e}"
    box = []

    class _Ctx:
        def register_memory_provider(self, p):
            box.append(p)

    try:
        register_memory_provider(_Ctx())
    except Exception as e:
        return None, f"register_memory_provider raised: {e}"
    return len(box), ""


def _writable(path):
    """os.access(W_OK) as a plain bool; an unusable path is 'not writable'.

    os.access raises rather than returning False for a path it cannot even
    encode (an embedded NUL, for instance). doctor must report a bad DB path as
    a failed check, not die with a traceback.
    """
    try:
        return os.access(path, os.W_OK)
    except (OSError, ValueError):
        return False


def _db_writable(db_path):
    # LOCAL PATCH (P10 amendment): a fresh install has no data directory yet —
    # the installer deliberately creates nothing — so an absent parent is not a
    # failure. Walk up to the nearest existing ancestor and check that one.
    if not db_path:
        return False, "DB path could not be resolved"
    p = Path(str(db_path)).expanduser()
    if p.exists():
        return _writable(p), f"{p} (file)"
    ancestor = p.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    if not ancestor.exists():
        return False, f"{p} (no existing ancestor directory)"
    if ancestor == p.parent:
        return _writable(ancestor), f"{p} (parent {ancestor}, not created yet)"
    return (
        _writable(ancestor),
        f"{p} (will be created; nearest existing ancestor {ancestor})",
    )


def _db_integrity(db_path):
    if not db_path:
        return False, "DB path could not be resolved"
    p = Path(str(db_path)).expanduser()
    if not p.exists():
        return True, "not created yet"
    try:
        import sqlite3
        # LOCAL PATCH: P31 a disappeared file must never be recreated by doctor.
        con = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = con.execute("PRAGMA integrity_check").fetchone()
            val = row[0] if row else "no result"
            return bool(val == "ok"), str(val)
        finally:
            con.close()
    except Exception as e:
        return False, str(e)


def _engine_accepts_seed_config():
    # LOCAL PATCH: P39 the provider passes seed_config=False; an engine without
    # the audited patches raises a bare TypeError at runtime. Name the cause.
    import inspect
    from mnemosyne.core.beam import BeamMemory
    from mnemosyne.core.memory import Mnemosyne
    missing = [
        cls.__name__ for cls in (BeamMemory, Mnemosyne)
        if "seed_config" not in inspect.signature(cls.__init__).parameters
    ]
    if missing:
        return False, (
            f"{', '.join(missing)} reject seed_config; run `hermes mnemosyne doctor` "
            "(without --no-fix), scripts/apply_engine_patches.py or ./install.sh, "
            "and restart"
        )
    return True, "BeamMemory and Mnemosyne accept seed_config"


def _engine_package_file():
    # LOCAL PATCH: P44 name the file this interpreter actually resolved, so a
    # shadowing copy (another venv, a .pth, a hand-installed engine) can be
    # located instead of guessed at.
    try:
        import mnemosyne
        path = getattr(mnemosyne, "__file__", None)
        return str(Path(path).resolve()) if path else None
    except Exception:
        return None


# LOCAL PATCH: P46 the import must be the distribution the installer patches.
def _engine_distribution_matches(engine_file):
    import importlib.metadata
    try:
        dist = importlib.metadata.distribution("mnemosyne-memory")
        expected = Path(dist.locate_file("mnemosyne")).resolve()
        actual = Path(engine_file).resolve().parent
        if actual != expected:
            return False, f"imported {actual}; installed distribution is {expected}"
        return True, str(actual)
    except Exception as exc:
        return False, f"cannot identify installed mnemosyne-memory distribution: {exc}"


def _engine_newer_than_boot(engine_dir, started_epoch: float) -> bool:
    """True when any engine source file was modified after the given boot time."""
    try:
        newest = max(
            (p.stat().st_mtime for p in Path(engine_dir).rglob("*.py")
             if "__pycache__" not in p.parts),
            default=0.0,
        )
        return newest > started_epoch
    except OSError:
        return False


def _gateway_engine_freshness_note(hermes_home, engine_dir):
    """LOCAL PATCH: P56 warn when the running gateway predates engine changes.

    A gateway keeps imported engine code for the life of the process; a PM
    generation rebuild or patch re-apply after its boot leaves it serving
    stale code while fresh-process checks look green (silent turn-capture
    outages). Informational only: never changes doctor's exit status, and
    any unreadable input simply yields no note.
    """
    try:
        record = json.loads(
            (Path(hermes_home) / "gateway.pid").read_text(encoding="utf-8")
        )
        pid = int(record.get("pid") or 0)
        if pid <= 0:
            return None
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = stat_text[stat_text.rindex(")") + 2:].split()
        started = None
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                started = int(line.split()[1]) + int(fields[19]) / os.sysconf("SC_CLK_TCK")
                break
        if started is None:
            return None
        if _engine_newer_than_boot(engine_dir, started):
            return (
                f"running gateway (pid {pid}) booted before the latest engine "
                "change on disk; restart it so running processes load the "
                "current engine"
            )
        return None
    except Exception:
        return None


def _engine_patch_audit(pkg_root=None, manifest_path=None):
    """Verify the resolved engine is the audited patched source.

    LOCAL PATCH: P44 install.sh audits these digests when it applies the
    patches, but nothing re-checked them afterwards; an engine reinstall or a
    shadowing copy reverts that silently. doctor audits the files the running
    interpreter actually imports. Returns (ok, detail); ok is None when the
    audit cannot run (no manifest beside the provider, or the engine package
    has no filesystem path), which doctor reports informationally instead of
    gating on.
    """
    if pkg_root is None:
        try:
            import mnemosyne
            package = getattr(mnemosyne, "__file__", None)
            if not package:
                return None, "engine package has no __file__; patch audit skipped"
            pkg_root = Path(package).resolve().parent
        except Exception as exc:
            return None, f"engine not importable ({exc}); patch audit skipped"
    if manifest_path is None:
        # Repo layout: <repo>/integrations/hermes-provider/hermes_memory_provider/cli.py
        manifest_path = Path(__file__).resolve().parents[2] / "engine-patches" / "manifest.json"
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except Exception:
        return None, f"audited patch manifest not found at {manifest_path}; patch audit skipped"
    import hashlib
    stale = []
    for relative, entry in sorted((manifest.get("files") or {}).items()):
        target = Path(pkg_root) / relative
        try:
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
        except OSError as exc:
            stale.append(f"{relative} (unreadable: {exc})")
            continue
        if digest != entry.get("patched_sha256"):
            stale.append(relative)
    if stale:
        return False, (
            f"engine at {pkg_root} is not the audited {manifest.get('version')} source; "
            f"differs: {', '.join(stale)}. A reinstall without re-applying the audited "
            "patches (or a manual patch attempt, e.g. .rej debris) causes this. "
            "Run `hermes mnemosyne doctor` (without --no-fix) to re-apply the audited "
            "patches, or re-run ./install.sh --python <this interpreter>, and restart."
        )
    return True, f"audited {manifest.get('version')} source at {pkg_root}"


def _repair_engine_patches(dry_run=False, *, engine_root=None, manifest_path=None):
    """Re-apply the audited engine patches to the engine this interpreter imports.

    LOCAL PATCH: P47 a Hermes PM dependency rebuild selects a fresh engine
    generation whose wheel does not contain the audited patches, and doctor
    runs under the selected generation's interpreter — its fix path is the
    post-rebuild repair that targets the active generation. The audited
    applier (scripts/apply_engine_patches.py, located beside the manifest this
    provider audits against) refuses any engine source that is not the audited
    upstream revision, so this can never invent or force a patch; verified
    originals are retained for rollback. Diagnose-only runs (--no-fix, and
    scripts/update.sh, which calls --no-fix) never reach this. Returns
    (ok, detail); detail is the applier's report lines on success.
    """
    if manifest_path is None:
        # Repo layout: <repo>/integrations/hermes-provider/hermes_memory_provider/cli.py
        manifest_path = Path(__file__).resolve().parents[2] / "engine-patches" / "manifest.json"
    manifest_path = Path(manifest_path)
    if not manifest_path.is_file():
        return False, (
            "no audited patch manifest beside this provider; re-run "
            "./install.sh --python <this interpreter> to repair"
        )
    if engine_root is None:
        try:
            import mnemosyne
            package = getattr(mnemosyne, "__file__", None)
            if not package:
                return False, "engine package has no __file__; cannot locate the engine to repair"
            engine_root = Path(package).resolve().parent
        except Exception as exc:
            return False, f"engine not importable ({exc}); cannot locate the engine to repair"
        # P46 guard: never patch a shadowing engine copy; the audited patches
        # belong to the installed distribution only.
        dist_ok, dist_detail = _engine_distribution_matches(str(Path(engine_root) / "__init__.py"))
        if not dist_ok:
            return False, f"refusing to patch a shadowing engine: {dist_detail}"
    applier_path = manifest_path.parents[2] / "scripts" / "apply_engine_patches.py"
    if not applier_path.is_file():
        return False, (
            f"audited patch applier missing at {applier_path}; re-run "
            "./install.sh --python <this interpreter> to repair"
        )
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "_mnemosyne_engine_patch_applier", applier_path
        )
        if spec is None or spec.loader is None:
            raise ImportError("no import spec")
        applier = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = applier
        spec.loader.exec_module(applier)
    except Exception as exc:
        return False, f"cannot load the audited patch applier: {exc}"
    try:
        report = applier.apply_patches(Path(engine_root).resolve(strict=True), dry_run=dry_run)
    except Exception as exc:
        return False, f"the audited patch applier refused: {exc}"
    return True, report


def _embedding_dim_mismatch_note(db_path: str | None) -> str | None:
    """Return an informational note when MNEMOSYNE_EMBEDDING_DIM disagrees with stored vec tables.

    LOCAL PATCH: P60 read-only inspection via sqlite_master (mode=ro) so an
    embedding-model switch surfaces a clear reindex hint without opening or
    mutating the store.
    """
    raw_dim = os.environ.get("MNEMOSYNE_EMBEDDING_DIM", "").strip()
    if not raw_dim or not db_path:
        return None
    try:
        configured = int(raw_dim)
    except ValueError:
        return None
    if configured <= 0:
        return None
    target = Path(db_path).expanduser()
    if not target.is_file():
        return None
    import re
    import sqlite3
    from urllib.parse import quote

    resolved = target.resolve().as_posix()
    if not resolved.startswith("/"):
        resolved = "/" + resolved
    uri = f"file:{quote(resolved, safe='/:')}?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND name IN ('vec_working', 'vec_episodes')"
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    mismatches = []
    for table_name, ddl in rows:
        if not isinstance(ddl, str):
            continue
        match = re.search(r"\b(?:float(?:32)?|int8|bit)\[(\d+)\]", ddl, re.IGNORECASE)
        if match:
            stored = int(match.group(1))
            if stored != configured:
                mismatches.append(f"{table_name}={stored}")
    if not mismatches:
        return None
    return (
        f"embedding dimension mismatch: MNEMOSYNE_EMBEDDING_DIM={configured} "
        f"but store has {', '.join(sorted(mismatches))}; run `mnemosyne reindex` before querying"
    )


def _embedding_config_model(config: Path) -> str | None:
    """Top-level ``embedding_model`` from an engine config, without a YAML loader.

    LOCAL PATCH: P61 doctor must answer this in a bare venv, where no YAML
    loader is installed (``configuration._yaml_safe_load`` would fail).
    """
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or raw[:1].isspace():
            continue
        key, separator, tail = stripped.partition(":")
        if not separator or key.strip() != "embedding_model":
            continue
        value = tail.split(" #")[0].strip()
        if len(value) >= 2 and value[:1] in "'\"" and value[-1] == value[:1]:
            value = value[1:-1]
        if value:
            return value
    return None


def _active_embedding_model(db: Path | None) -> str:
    """LOCAL PATCH: P61 engine precedence: env > config.yaml > engine default."""
    env = os.environ.get("MNEMOSYNE_EMBEDDING_MODEL", "").strip()
    if env:
        return env
    candidates = []
    if db is not None:
        candidates.append(db.parent.parent / "config.yaml")
    data_dir = os.environ.get("MNEMOSYNE_DATA_DIR", "").strip()
    if data_dir:
        candidates.append(Path(data_dir).expanduser() / "config.yaml")
    for config in candidates:
        value = _embedding_config_model(config)
        if value:
            return value
    return "BAAI/bge-small-en-v1.5"


def _sqlite_count(conn, sql: str) -> int | None:
    try:
        return int(conn.execute(sql).fetchone()[0])
    except Exception:
        return None


def _embedding_store_health(db_path: str | None) -> tuple[str | None, list[str]]:
    """Read-only embedding-store health: a model-drift gate and coverage notes.

    LOCAL PATCH: P61 every query runs on a ``mode=ro`` connection built the same
    way as P60's dimension check, so doctor can never create or mutate the
    store. Returns ``(model_mismatch, notes)``: the mismatch is a critical
    failure because vectors from another model make recall silently meaningless;
    the notes are informational (coverage gap, orphan rows) and never gate the
    exit code.
    """
    if not db_path:
        return None, []
    target = Path(db_path).expanduser()
    if not target.is_file():
        return None, []
    import sqlite3
    from urllib.parse import quote

    resolved = target.resolve().as_posix()
    if not resolved.startswith("/"):
        resolved = "/" + resolved
    uri = f"file:{quote(resolved, safe='/:')}?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "memory_embeddings" not in tables:
            return None, []
        return _embedding_model_mismatch(conn, target), _embedding_store_notes(conn, tables)
    except sqlite3.Error:
        return None, []
    finally:
        if conn is not None:
            conn.close()


def _embedding_model_mismatch(conn, target: Path) -> str | None:
    """LOCAL PATCH: P61 name the drift when most stored vectors are foreign."""
    try:
        counted = conn.execute(
            "SELECT model, COUNT(*) FROM memory_embeddings "
            "WHERE model IS NOT NULL AND model != '' GROUP BY model"
        ).fetchall()
    except Exception:
        return None
    counts = {str(model): int(count) for model, count in counted}
    total = sum(counts.values())
    if not total:
        return None
    active = _active_embedding_model(target)
    matching = counts.get(active, 0)
    mismatched = total - matching
    if mismatched <= matching:
        return None
    majority = max(counts, key=lambda name: counts[name])
    return (
        f"{mismatched}/{total} stored embeddings were built by '{majority}' but the "
        f"active model is '{active}'; run `mnemosyne reindex`"
    )


def _embedding_store_notes(conn, tables: set[str]) -> list[str]:
    """LOCAL PATCH: P61 coverage-gap and orphan counts, never fatal."""
    notes = []
    if "working_memory" not in tables:
        return notes
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(working_memory)")}
    except Exception:
        cols = set()
    has_content = "content" in cols
    wm_filter = "WHERE content IS NOT NULL AND length(content) > 0" if has_content else ""
    join_filter = "WHERE wm.content IS NOT NULL AND length(wm.content) > 0" if has_content else ""
    total = _sqlite_count(conn, f"SELECT COUNT(*) FROM working_memory {wm_filter}")
    covered = _sqlite_count(
        conn,
        "SELECT COUNT(DISTINCT wm.id) FROM working_memory wm "
        f"JOIN memory_embeddings me ON me.memory_id = wm.id {join_filter}",
    )
    if total is None or covered is None:
        return notes
    unembedded = total - covered
    if covered and unembedded and (covered / total < 0.99 or unembedded >= 50):
        notes.append(
            f"embedding coverage: {covered}/{total} working rows "
            f"({covered / total:.1%}), unembedded={unembedded}; "
            "run `mnemosyne-maintain.py backfill --dry-run`"
        )
    owners = [name for name in ("working_memory", "episodic_memory") if name in tables]
    clauses = " AND ".join(
        f"NOT EXISTS (SELECT 1 FROM {name} AS live WHERE live.id = me.memory_id)"
        for name in owners
    )
    orphans = _sqlite_count(
        conn, f"SELECT COUNT(*) FROM memory_embeddings me WHERE {clauses}"
    )
    if orphans:
        notes.append(
            f"{orphans} orphan memory_embeddings row(s); "
            "run `mnemosyne-maintain.py sweep-orphans --dry-run`"
        )
    if "vec_working" in tables:
        try:
            import sqlite_vec

            sqlite_vec.load(conn)
        except Exception:
            return notes
        vec_orphans = _sqlite_count(
            conn,
            "SELECT COUNT(*) FROM vec_working AS vw "
            "LEFT JOIN working_memory AS wm ON wm.rowid = vw.rowid "
            "WHERE wm.rowid IS NULL",
        )
        if vec_orphans:
            notes.append(
                f"{vec_orphans} orphan vec_working row(s); "
                "run `mnemosyne-maintain.py sweep-orphans --dry-run`"
            )
    return notes


def register_cli(subparser):
    """Register CLI subcommands for ``hermes mnemosyne``."""
    mn_cmds = subparser.add_subparsers(dest="mnemosyne_cmd")

    stats_cmd = mn_cmds.add_parser("stats", help="Show memory statistics")
    stats_cmd.add_argument("--global", "-g", action="store_true", help="Show global stats across all sessions")

    sleep_cmd = mn_cmds.add_parser("sleep", help="Run consolidation cycle")
    sleep_cmd.add_argument("--all-sessions", action="store_true", help="Consolidate eligible old working memories across all sessions")
    sleep_cmd.add_argument("--dry-run", action="store_true", help="Report what would be consolidated without writing changes")
    mn_cmds.add_parser("version", help="Show Mnemosyne version")

    inspect_cmd = mn_cmds.add_parser("inspect", help="Search memories")
    inspect_cmd.add_argument("query", nargs="?", default="", help="Search query")
    inspect_cmd.add_argument("--limit", type=int, default=10, help="Max results")
    # LOCAL PATCH: P27 by-ID inspection is a bounded read-only snapshot. Keep
    # the existing positional keyword-search form intact.
    inspect_cmd.add_argument("--id", dest="memory_id", help="Inspect one memory by ID")
    inspect_cmd.add_argument("--session-id", default="hermes_default", help="Session whose memories are visible")
    inspect_cmd.add_argument("--all-sessions", action="store_true", help="Explicit local-operator access across sessions")
    inspect_cmd.add_argument("--format", choices=("json",), help="By-ID inspection format (JSON)")

    # LOCAL PATCH: P40 manual, read-only review; no engine or LLM initialization.
    review_cmd = mn_cmds.add_parser("review", help="Find bounded memory evidence review candidates")
    review_cmd.add_argument("--session-id", default="hermes_default", help="Session whose memories are visible")
    review_cmd.add_argument("--all-sessions", action="store_true", help="Explicit local-operator access across sessions")
    review_cmd.add_argument("--limit", type=int, default=20, help="Maximum candidates (1-100); scans at most 200 rows")
    candidate_mode = review_cmd.add_mutually_exclusive_group()
    candidate_mode.add_argument("--verifiable-only", dest="verifiable_only", action="store_true", default=True,
                                help="Show only candidates with source references or visible lineage (default)")
    candidate_mode.add_argument("--all-candidates", dest="verifiable_only", action="store_false",
                                help="Include candidates without source references")
    # LOCAL PATCH: P41 a single explicit target/excerpt enables proposal-only model checking.
    review_cmd.add_argument("--id", dest="memory_id", help="Check one visible memory against --evidence")
    review_cmd.add_argument("--evidence", help="Explicit transcript excerpt JSON; makes one Hermes model call (requires --id)")
    # LOCAL PATCH: P42 an explicit user correction is the first bounded review trigger.
    review_cmd.add_argument(
        "--correction",
        action="store_true",
        help="Record an explicit user-correction review in the local sidecar ledger",
    )
    review_cmd.add_argument(
        "--correction-message-id",
        help="User-role message ID in --evidence that carries the correction",
    )

    # LOCAL PATCH: P42 content-free outcome recording and counts.
    outcome_cmd = mn_cmds.add_parser(
        "review-outcome", help="Record an outcome for a reviewed correction proposal"
    )
    outcome_cmd.add_argument(
        "--proposal", required=True, help="Proposal ID printed by review --correction"
    )
    outcome_cmd.add_argument(
        "--outcome",
        required=True,
        choices=("accepted", "rejected", "corrected_again"),
        help="accepted, rejected, or corrected_again",
    )
    mn_cmds.add_parser("review-stats", help="Summarize local correction-review outcomes")
    pending_cmd = mn_cmds.add_parser(
        "review-pending", help="List correction proposals with no recorded outcome"
    )
    pending_cmd.add_argument(
        "--limit", type=int, default=20, help="Maximum pending proposals (1-100)"
    )

    history_cmd = mn_cmds.add_parser("history", help="Show partial audit history for one memory ID")
    history_cmd.add_argument("--id", dest="memory_id", required=True, help="Memory ID")
    history_cmd.add_argument("--session-id", default="hermes_default", help="Session whose events are visible")
    history_cmd.add_argument("--all-sessions", action="store_true", help="Explicit local-operator access across sessions")
    history_cmd.add_argument("--profile", help="Narrow audit events to a stored profile label")
    history_cmd.add_argument("--limit", type=int, default=50, help="Maximum events (1-100)")
    history_cmd.add_argument("--format", choices=("json", "text"), default="json", help="Output format")

    mn_cmds.add_parser("clear", help="Clear scratchpad")

    doctor_cmd = mn_cmds.add_parser("doctor", help="Run diagnostics and auto-fix missing dependencies")
    doctor_cmd.add_argument("--dry-run", action="store_true", help="Show what would be fixed without installing")
    doctor_cmd.add_argument("--no-fix", action="store_true", help="Diagnose only, do not fix")

    # LOCAL PATCH: P27 add a bounded visibility-filtered Markdown projection;
    # JSON remains the existing engine export format by default.
    export_cmd = mn_cmds.add_parser("export", help="Export memories to JSON or Markdown")
    export_cmd.add_argument("--output", "-o", type=str, required=True, help="Output file path")
    export_cmd.add_argument("--format", choices=("json", "markdown"), default="json", help="Export format")
    export_cmd.add_argument("--session-id", default="hermes_default", help="Session whose memories are visible")
    export_cmd.add_argument("--all-sessions", action="store_true", help="Explicit local-operator export across sessions")
    export_cmd.add_argument("--limit", type=int, default=200, help="Maximum Markdown records (1-200)")

    import_cmd = mn_cmds.add_parser("import", help="Import memories from a JSON file or another provider")
    import_cmd.add_argument("--input", "-i", type=str, help="Input JSON file path (for file imports)")
    import_cmd.add_argument("--file", type=str, help="Provider file input, e.g. Hindsight JSON export")
    import_cmd.add_argument("--force", action="store_true", help="Overwrite existing records (file import)")
    import_cmd.add_argument("--from", dest="from_provider", type=str, help="Provider to import from (e.g., 'mem0')")
    import_cmd.add_argument("--api-key", type=str, help="Provider API key (or set env var)")
    import_cmd.add_argument("--user-id", type=str, help="Filter by user ID (provider-specific)")
    import_cmd.add_argument("--agent-id", type=str, help="Filter by agent ID (provider-specific)")
    import_cmd.add_argument("--base-url", type=str, help="Provider base URL (for self-hosted)")
    import_cmd.add_argument("--bank", type=str, help="Provider memory bank, e.g. Hindsight bank")
    import_cmd.add_argument("--dry-run", action="store_true", help="Validate but don't import")
    import_cmd.add_argument("--session-id", type=str, help="Override session for imported memories")
    import_cmd.add_argument("--channel-id", type=str, help="Channel for imported memories")
    import_cmd.add_argument("--list-providers", action="store_true", help="List supported import providers")
    import_cmd.add_argument("--generate-script", action="store_true", help="Generate a migration script for the provider")
    import_cmd.add_argument("--agentic", action="store_true", help="Generate agent migration instructions (prompt to give your AI agent)")
    import_cmd.add_argument("--output-script", type=str, help="Save generated script to file")
    import_cmd.add_argument("--db-path", type=str, help="Holographic memory store path (default: ~/.hermes/memory_store.db)")
    import_cmd.add_argument("--min-trust", type=float, default=0.0, help="Minimum trust score threshold 0.0-1.0 (holographic only)")

    subparser.set_defaults(func=mnemosyne_command)


def _inspection_db_path() -> Path:
    """Resolve an existing provider DB without opening it for writes."""
    resolved = resolve_effective_db_path()
    if not resolved:
        raise RuntimeError("could not resolve the Mnemosyne database path")
    path = Path(resolved).expanduser()
    if not path.is_file():
        raise RuntimeError("Mnemosyne database does not exist; inspection will not create it")
    return path


def _bounded_limit(args: Any, default: int) -> int:
    limit = getattr(args, "limit", default)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("--limit must be between 1 and 100")
    return limit


def _readonly_inspect(args: Any) -> int:
    """Print one visible current memory via a validated read-only snapshot."""
    try:
        if getattr(args, "query", ""):
            raise ValueError("inspect accepts either a query or --id, not both")
        path = _inspection_db_path()
        from hermes_memory_provider.evidence import read_snapshot, source_reference

        rows = read_snapshot(
            path,
            session_id=getattr(args, "session_id", "hermes_default"),
            all_sessions=bool(getattr(args, "all_sessions", False)),
            memory_id=str(args.memory_id),
            limit=1,
        )
        row = rows[0] if rows else None
        if row is not None:
            row = dict(row)
            content = str(row.get("content") or "")
            row["content_truncated"] = bool(row.get("content_truncated")) or len(content) > 4000
            row["content"] = content if len(content) <= 4000 else content[:3999] + "…"
            row["source"] = str(row.get("source") or "")[:128]
            lineage = row.get("summary_of") or []
            row["lineage_truncated"] = bool(row.get("lineage_truncated")) or len(lineage) > 20
            row["summary_of"] = lineage[:20]
            row.pop("metadata", None)
            # LOCAL PATCH: P43 preserve the provenance fallback in inspection output.
            row["source_reference"] = source_reference(rows[0].get("metadata")) or rows[0].get("source_reference")
        print(json.dumps({
            "status": "found" if row else "not_found",
            "coverage": "current record only; audit history may be partial",
            "memory": row,
        }, ensure_ascii=False, indent=2, default=str))
        return 0
    except Exception as exc:
        print(f"Inspection failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


# LOCAL PATCH: P42 the trigger is an explicit user correction, not an inferred one.
def _validate_correction_evidence(bundle: Any, correction_message_id: str | None) -> None:
    user_ids = {
        message["id"] for message in bundle["messages"] if message["role"] == "user"
    }
    if not user_ids:
        raise ValueError("--correction requires at least one user message in the evidence excerpt")
    if correction_message_id is not None and correction_message_id not in user_ids:
        raise ValueError(
            "--correction-message-id must name a user message in the evidence excerpt"
        )


# LOCAL PATCH: P40 dispatch before host LLM registration or engine construction.
def _readonly_review(args: Any) -> int:
    try:
        from hermes_memory_provider.evidence import review_snapshot

        # LOCAL PATCH: P41 keep both modes ahead of engine/registry initialization.
        memory_id = getattr(args, "memory_id", None)
        evidence_path = getattr(args, "evidence", None)
        correction = bool(getattr(args, "correction", False))
        correction_message_id = getattr(args, "correction_message_id", None)
        if correction_message_id and not correction:
            raise ValueError("--correction-message-id requires --correction")
        if correction and (not memory_id or not evidence_path):
            raise ValueError("--correction requires both --id and --evidence")
        if memory_id or evidence_path:
            if not memory_id or not evidence_path:
                raise ValueError("Source checking requires both --id and --evidence")
            if getattr(args, "limit", 20) != 20:
                raise ValueError("--limit only applies to the mechanical review queue")
            from hermes_memory_provider.evidence import read_snapshot
            from hermes_memory_provider.source_check import check_memory, read_transcript

            path = _inspection_db_path()
            rows = read_snapshot(
                path, session_id=getattr(args, "session_id", "hermes_default"),
                all_sessions=bool(getattr(args, "all_sessions", False)), memory_id=memory_id, limit=1,
            )
            if not rows:
                raise ValueError("Memory is not available in this selection")
            bundle = read_transcript(evidence_path)
            if correction:
                _validate_correction_evidence(bundle, correction_message_id)
            result = check_memory(rows[0], bundle)
            if correction:
                # LOCAL PATCH: P42 record identity, hashes and verdict only.
                from hermes_memory_provider.review_ledger import record_review

                try:
                    recorded = record_review(
                        path,
                        result,
                        trigger="explicit_correction",
                        correction_message_id=correction_message_id,
                        session_id=getattr(args, "session_id", "hermes_default"),
                        all_sessions=bool(getattr(args, "all_sessions", False)),
                    )
                except Exception as exc:
                    # The model call already produced evidence worth reading;
                    # report it, mark measurement as missing, and still fail.
                    result["trigger"] = "explicit_correction"
                    result["review_id"] = None
                    result["proposal_id"] = None
                    result["ledger"] = {"recorded": False, "error": str(exc)}
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                    raise
                result["trigger"] = "explicit_correction"
                result["review_id"] = recorded["review_id"]
                result["proposal_id"] = recorded["proposal_id"]
                result["ledger"] = {
                    "path": recorded["ledger_path"],
                    "recorded": True,
                    "superseded": recorded["superseded"],
                    "warnings": recorded["warnings"],
                }
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        result = review_snapshot(
            _inspection_db_path(),
            session_id=getattr(args, "session_id", "hermes_default"),
            all_sessions=bool(getattr(args, "all_sessions", False)),
            limit=_bounded_limit(args, 20),
            verifiable_only=bool(getattr(args, "verifiable_only", not bool(getattr(args, "all_candidates", False)))),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"Review failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


# LOCAL PATCH: P42 compare the current memory with the proposal's recorded hashes.
def _observe_proposal(path: Any, proposal: Any) -> str:
    from hermes_memory_provider.evidence import read_snapshot
    from hermes_memory_provider.review_ledger import content_sha256

    rows = read_snapshot(
        path,
        session_id=proposal["session_id"],
        all_sessions=proposal["all_sessions"],
        memory_id=proposal["memory_id"],
        limit=1,
    )
    if not rows:
        return "missing"
    row = rows[0]
    if row.get("content_truncated"):
        # Both recorded hashes describe complete memories of at most 4,000
        # characters, so a longer current row cannot match either.
        return "changed_otherwise"
    digest = content_sha256(str(row.get("content") or ""))
    if digest == proposal["original_sha256"]:
        return "matches_original"
    if digest == proposal["replacement_sha256"]:
        return "matches_proposal"
    return "changed_otherwise"


def _outcome_warnings(outcome: str, observed: str) -> list[str]:
    if outcome == "accepted" and observed == "matches_original":
        return ["The current memory still matches the original; acceptance is unverified."]
    if outcome == "accepted" and observed in ("changed_otherwise", "missing"):
        return [
            "The current memory does not match the proposed replacement; acceptance is unverified."
        ]
    if outcome == "rejected" and observed == "matches_proposal":
        return ["The current memory already matches the rejected proposal."]
    if outcome == "corrected_again" and observed == "matches_original":
        return ["The current memory still matches the original; corrected_again is unverified."]
    return []


# LOCAL PATCH: P42 explicit outcomes and counts, still ahead of engine construction.
def _readonly_review_outcome(args: Any) -> int:
    try:
        from hermes_memory_provider.review_ledger import (
            find_proposal, ledger_path, read_events, record_outcome,
        )

        path = _inspection_db_path()
        proposal = find_proposal(read_events(ledger_path(path)), str(args.proposal))
        observed = _observe_proposal(path, proposal)
        recorded = record_outcome(
            path, str(args.proposal), str(args.outcome), observed=observed
        )
        print(json.dumps({
            "ok": True,
            "proposal_id": recorded["proposal_id"],
            "outcome": recorded["outcome"],
            "observed": observed,
            "warnings": _outcome_warnings(str(args.outcome), observed),
            "ledger": recorded["ledger_path"],
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"Review outcome failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def _readonly_review_pending(args: Any) -> int:
    try:
        from hermes_memory_provider.review_ledger import (
            ledger_path, pending_proposals, read_events,
        )

        path = ledger_path(_inspection_db_path())
        result = pending_proposals(read_events(path), limit=_bounded_limit(args, 20))
        result["ledger"] = str(path)
        result["ledger_exists"] = path.exists()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"Review pending failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def _readonly_review_stats(args: Any) -> int:
    try:
        from hermes_memory_provider.review_ledger import ledger_path, read_events, summarize

        path = ledger_path(_inspection_db_path())
        print(json.dumps(summarize(read_events(path), path), ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"Review stats failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def _readonly_history(args: Any) -> int:
    """Print bounded, ownership-filtered audit events for a memory ID."""
    try:
        path = _inspection_db_path()
        limit = _bounded_limit(args, 50)
        from hermes_memory_provider.audit import read_audit_history

        events = read_audit_history(
            path,
            memory_id=str(args.memory_id),
            session_id=getattr(args, "session_id", "hermes_default"),
            all_sessions=bool(getattr(args, "all_sessions", False)),
            profile=getattr(args, "profile", None),
            limit=limit,
        )
        output_format = getattr(args, "format", "json")
        if output_format == "text":
            print(f"Partial audit history for {args.memory_id} ({len(events)} event(s))")
            for event in events:
                metadata = event.get("metadata_json")
                try:
                    metadata = json.loads(metadata) if metadata else {}
                except (TypeError, ValueError):
                    metadata = {"status": "invalid metadata"}
                fields = (
                    event.get("timestamp"), event.get("action"), event.get("source_tool"),
                    event.get("scope"), event.get("session_id"), event.get("profile"),
                )
                print("  " + " | ".join("" if value is None else str(value)[:128] for value in fields))
                if metadata:
                    print("    metadata: " + json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))[:512])
        else:
            print(json.dumps({
                "memory_id": str(args.memory_id),
                "coverage": "partial audit history; not a complete or undoable timeline",
                "count": len(events),
                "events": events,
            }, ensure_ascii=False, indent=2, default=str))
        return 0
    except Exception as exc:
        print(f"History failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def mnemosyne_command(args):
    # LOCAL PATCH: P75 the Hermes CLI ignores a handler's return value, so
    # every failure path in the dispatcher (export/import included) used to
    # exit 0. Convert a non-zero return into the exit the CLI honours.
    code = _mnemosyne_dispatch(args)
    if code:
        raise SystemExit(code)
    return code


def _mnemosyne_dispatch(args):
    """Dispatch ``hermes mnemosyne <subcommand>``."""
    cmd = getattr(args, "mnemosyne_cmd", None)
    if not cmd:
        print("Usage: hermes mnemosyne {stats|sleep|version|inspect|review|review-outcome|review-stats|review-pending|history|clear|export|import}")
        return 1

    # LOCAL PATCH: P27 inspection must never construct BeamMemory because its
    # initializer may create or migrate tables in a mistyped/empty database.
    if cmd == "inspect" and getattr(args, "memory_id", None):
        return _readonly_inspect(args)
    if cmd == "inspect" and getattr(args, "all_sessions", False):
        print("Error: --all-sessions is only available with inspect --id", file=sys.stderr)
        raise SystemExit(1)
    if cmd == "review":
        return _readonly_review(args)
    if cmd == "review-outcome":
        return _readonly_review_outcome(args)
    if cmd == "review-stats":
        return _readonly_review_stats(args)
    if cmd == "review-pending":
        return _readonly_review_pending(args)
    if cmd == "history":
        return _readonly_history(args)

    # Register Hermes host LLM backend so sleep uses Hermes' provider.
    # Use a try/except fallback chain: the relative import works when loaded
    # as part of the hermes_memory_provider package; the absolute import is
    # needed when this module is loaded standalone (e.g. Hermes user-plugin
    # discovery via importlib.util.spec_from_file_location, which does not
    # set up the parent package — breaking relative imports silently).
    try:
        try:
            from .hermes_llm_adapter import register_hermes_host_llm
        except ImportError:
            from hermes_memory_provider.hermes_llm_adapter import register_hermes_host_llm
        register_hermes_host_llm()
    except Exception:
        pass

    # T4: doctor reports on its own and must not fail early when the engine is
    # missing -- the Hermes CLI ignores a handler's return value, so an early
    # `return 1` would exit 0. version/list-providers also need no beam.
    needs_beam = cmd in ("stats", "sleep", "inspect", "clear")
    # LOCAL PATCH (P12): annotate instead of inferring. `beam` is None on the
    # commands that need no engine, and `_beam_kwargs` mixes a str session id
    # with the resolved db path, so an inferred `dict[str, str]` made the
    # BeamMemory call look like a type error and every later `beam.<method>`
    # look like an attribute access on None. No runtime change.
    beam: Any = None
    if needs_beam:
        try:
            from mnemosyne.core.beam import BeamMemory
            _resolved_db_path = resolve_effective_db_path()
            _beam_kwargs: dict[str, Any] = {"session_id": "hermes_default"}
            if _resolved_db_path:
                _beam_kwargs["db_path"] = _resolved_db_path
            beam = BeamMemory(seed_config=False, **_beam_kwargs)
        except Exception as e:
            print(f"Error: Mnemosyne not available: {e}")
            # The CLI ignores return values; raise so the process fails loud.
            raise SystemExit(1)

    if cmd == "stats":
        if getattr(args, "global", False):
            working = beam.get_global_working_stats()
        else:
            working = beam.get_working_stats()
        episodic = beam.get_episodic_stats()
        memoria = beam.get_memoria_stats()
        print(json.dumps({"working": working, "episodic": episodic, "memoria": memoria}, indent=2))

    elif cmd == "version":
        from mnemosyne import __version__
        print(f"Mnemosyne v{__version__}")

    elif cmd == "sleep":
        dry_run = bool(getattr(args, "dry_run", False))
        if getattr(args, "all_sessions", False):
            result = beam.sleep_all_sessions(dry_run=dry_run)
        else:
            result = beam.sleep(dry_run=dry_run)
        print(json.dumps(result, indent=2))

    elif cmd == "inspect":
        query = getattr(args, "query", "") or ""
        limit = getattr(args, "limit", 10)
        if not query:
            query = input("Search query: ")
        results = beam.recall(query, top_k=limit)
        print(f"Results for '{query}': {len(results)}")
        for i, r in enumerate(results, 1):
            content = r.get("content", "")[:120]
            imp = r.get("importance", 0.0)
            print(f"  {i}. [{imp:.2f}] {content}")

    elif cmd == "clear":
        confirm = input("Clear scratchpad? This cannot be undone. [y/N]: ")
        if confirm.lower() in ("y", "yes"):
            beam.scratchpad_clear()
            print("Scratchpad cleared.")
        else:
            print("Cancelled.")

    elif cmd == "doctor":
        dry_run = bool(getattr(args, "dry_run", False))
        no_fix = bool(getattr(args, "no_fix", False))
        hermes_home = str(active_home())
        db_path = resolve_effective_db_path(hermes_home)

        # T4: explicit critical checks gate the exit code. The engine's own
        # diagnostics stay informational so a partial report can never be read
        # as a pass ("Checks passed: 16/43" used to exit 0).
        critical = []  # (label, ok, detail)
        # LOCAL PATCH: P44 notes that must be printed but never gate the exit code.
        notes = []
        engine_file = None
        try:
            import mnemosyne.core.beam  # noqa: F401
            engine_file = _engine_package_file()
            if not engine_file:
                raise RuntimeError("mnemosyne resolved to a namespace package, not the installed engine")
            critical.append((
                "engine importable", True,
                f"v{engine_version()}" + (f" at {engine_file}" if engine_file else ""),
            ))
            # LOCAL PATCH: P46 enforce this even if the source audit is unavailable.
            critical.append(("engine matches installed distribution", *_engine_distribution_matches(engine_file)))
            # LOCAL PATCH: P39
            critical.append(("engine patches applied", *_engine_accepts_seed_config()))
            # LOCAL PATCH: P44
            audit_ok, audit_detail = _engine_patch_audit()
            if audit_ok is None:
                notes.append(audit_detail)
            else:
                critical.append(("engine matches audited patches", audit_ok, audit_detail))
        except Exception as e:
            # LOCAL PATCH: P46 show the interpreter and namespace path on import failure.
            from . import _engine_failure_context
            critical.append(("engine importable", False, f"{e} ({_engine_failure_context()})"))
        count, detail = _provider_registration_count()
        if count is None:
            critical.append(("provider registered exactly once", False, detail))
        else:
            critical.append((
                "provider registered exactly once", count == 1,
                f"{count} provider(s) registered",
            ))
        ok_db, db_detail = _db_writable(db_path)
        critical.append(("DB resolved + writable", ok_db, db_detail))
        ok_int, int_detail = _db_integrity(db_path)
        critical.append(("DB integrity", ok_int, int_detail))
        # LOCAL PATCH: P61 an embedding store built by another model is a
        # correctness failure, not a note: every recall would score across
        # models. Coverage gaps and orphan vectors stay informational.
        model_mismatch, embedding_notes = _embedding_store_health(db_path)
        if model_mismatch:
            critical.append(("embedding model matches store", False, model_mismatch))
        notes.extend(embedding_notes)
        plugin_link = Path(hermes_home) / "plugins" / "mnemosyne"
        if plugin_link.exists():
            ok_prov, prov_msg = check_provider_provenance(plugin_link)
            critical.append(("canonical provider deployed", ok_prov, prov_msg))
        else:
            critical.append((
                "canonical provider deployed", False,
                f"{plugin_link} does not exist; run ./install.sh",
            ))
        # LOCAL PATCH: P47 a Hermes PM dependency rebuild selects a fresh engine
        # generation whose wheel does not contain the audited patches. Doctor's
        # fix path runs under the selected generation's interpreter, so it is
        # the post-rebuild repair that targets the active generation. Diagnose
        # only when --no-fix was given (scripts/update.sh relies on that).
        patched_source = False
        if not no_fix:
            failed_patch_checks = [
                label for label, ok, _ in critical
                if not ok and label in ("engine patches applied", "engine matches audited patches")
            ]
            distribution_ok = next(
                (ok for label, ok, _ in critical
                 if label == "engine matches installed distribution"),
                False,
            )
            if failed_patch_checks and distribution_ok:
                ok, detail = _repair_engine_patches(dry_run=dry_run)
                if ok and dry_run:
                    notes.extend(f"dry-run patch plan: {line}" for line in detail)
                elif ok:
                    audit_ok, audit_detail = _engine_patch_audit()
                    if audit_ok:
                        for index, (label, _, _) in enumerate(critical):
                            if label in failed_patch_checks:
                                critical[index] = (
                                    label, True,
                                    f"{audit_detail}; restart the gateway so running "
                                    "processes load the re-applied patches",
                                )
                        patched_source = True
                    else:
                        notes.append(f"patch re-apply incomplete: {audit_detail}")
                else:
                    notes.append(f"automatic patch re-apply refused: {detail}")

        # LOCAL PATCH: P56 informational freshness note (never gates exit).
        if engine_file:
            freshness = _gateway_engine_freshness_note(
                hermes_home, Path(engine_file).parent
            )
            if freshness:
                notes.append(freshness)
        # LOCAL PATCH: P60 informational embedding-dimension mismatch note (read-only).
        dim_note = _embedding_dim_mismatch_note(db_path)
        if dim_note:
            notes.append(dim_note)

        critical_ok = all(ok for _, ok, _ in critical)

        print("\nMnemosyne Diagnostics")
        print("=" * 40)
        for line in describe_memory_location(db_path, hermes_home):
            print(f"  {line}")
        print(f"  Hermes version: {detect_hermes_version() or 'unknown'}")
        print("  Critical checks:")
        for label, ok, item_detail in critical:
            mark = "PASS" if ok else "FAIL"
            suffix = f" — {item_detail}" if item_detail else ""
            print(f"    [{mark}] {label}{suffix}")
        for note in notes:
            print(f"    [note] {note}")

        if not critical_ok:
            # T4: the Hermes CLI ignores a handler's return value; only a raised
            # SystemExit makes `hermes mnemosyne doctor` exit non-zero.
            raise SystemExit(1)

        # LOCAL PATCH: P31 acceptance reads only the selected store. The full
        # engine scan constructs a memory instance and writes a diagnostic log.
        if no_fix:
            return 0
        # LOCAL PATCH: P47 a repair rewrote engine sources on disk; the modules
        # this process already imported are the pre-repair code, so the engine
        # diagnostics below would describe stale behavior. The re-applied
        # patches verified against manifest.json; point at the restart.
        if patched_source:
            print("\n  Restart the gateway and any `mnemosyne mcp` process, then")
            print("  re-run `hermes mnemosyne doctor --no-fix` from a fresh process.")
            return 0
        try:
            from mnemosyne.diagnose import auto_fix
            from mnemosyne.runtime_diagnostics import collect_runtime_diagnostics
            checks = collect_runtime_diagnostics()["checks"]
            result = {
                "entries": checks,
                "checks_passed": sum(check["status"] in ("OK", "YES", "OPTIONAL") for check in checks),
                "checks_total": len(checks),
            }
            print(f"\n  Engine checks passed: {result.get('checks_passed', 0)}/{result.get('checks_total', 0)}")
            if result.get("key_findings"):
                print("\n  Key findings:")
                for finding in result["key_findings"]:
                    print(f"    - {finding}")
            else:
                print("\n  No issues detected.")

            if not no_fix:
                print("\n--- Auto-fix ---")
                fix_result = auto_fix(result.get("entries", []), dry_run=dry_run)
                if fix_result["fixed"]:
                    for item in fix_result["fixed"]:
                        print(f"  ✅ {item}")
                if fix_result["failed"]:
                    for item in fix_result["failed"]:
                        print(f"  ❌ {item['label']}: {item['error']}")
                if not fix_result["fixed"] and not fix_result["failed"]:
                    print("  Nothing to fix - all dependencies are healthy.")
        except Exception as e:
            # LOCAL PATCH: say what to install. Upstream printed only the raw
            # exception, leaving a public user with "No module named 'mnemosyne'"
            # and no next step.
            print(f"\nDiagnostic failed: {e}")
            print(
                "The mnemosyne-memory engine is required by this provider "
                "(pinned >=3.15.1,<3.16). Install it into the Hermes venv, e.g.\n"
                "  uv pip install 'mnemosyne-memory[embeddings]>=3.15.1,<3.16'"
            )
            raise SystemExit(1)

        return 0

    elif cmd == "export":
        output_path = getattr(args, "output", None)
        if not output_path:
            print("Usage: hermes mnemosyne export --output <path>")
            return 1
        if getattr(args, "format", "json") == "markdown":
            try:
                path = _inspection_db_path()
                limit = getattr(args, "limit", 200)
                if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
                    raise ValueError("--limit must be between 1 and 200")
                from hermes_memory_provider.evidence import export_markdown
                result = export_markdown(
                    path,
                    output_path,
                    session_id=getattr(args, "session_id", "hermes_default"),
                    all_sessions=bool(getattr(args, "all_sessions", False)),
                    limit=limit,
                )
                print(f"Exported {result.get('shown', 0)} visible memories to {output_path} (Markdown)")
                if result.get("truncated"):
                    print(f"Output capped at {limit} records")
                return 0
            except Exception as e:
                print(f"Export failed: {e}")
                raise SystemExit(1) from e
        try:
            from mnemosyne.core.memory import Mnemosyne
            _db = resolve_effective_db_path()
            mem = Mnemosyne(session_id="hermes_default", seed_config=False, **({"db_path": _db} if _db else {}))
            result = mem.export_to_file(output_path)
            print(f"Exported {result['working_memory_count']} working, {result['episodic_memory_count']} episodic, {result['legacy_memories_count']} legacy, {result['triples_count']} triples to {output_path}")
        except Exception as e:
            print(f"Export failed: {e}")
            return 1

    elif cmd == "import":
        # --list-providers
        if getattr(args, "list_providers", False):
            from mnemosyne.core.importers import PROVIDERS
            print("Supported import providers:")
            for name, info in PROVIDERS.items():
                print(f"  {name}: {info['description']}")
                print(f"         docs: {info['docs']}")
                print(f"         env key: {info['env_key']}")
                print(f"         pip: {info['pypi_package']}")
            return 0

        # --agentic: generate instructions for user's AI agent
        generate_script_flag = getattr(args, "generate_script", False)
        agentic_flag = getattr(args, "agentic", False)
        from_provider = getattr(args, "from_provider", None)
        output_script = getattr(args, "output_script", None)

        if agentic_flag and from_provider:
            from mnemosyne.core.importers.agentic import generate_agent_instructions
            instructions = generate_agent_instructions(from_provider)
            if output_script:
                Path(output_script).write_text(instructions)
                print(f"Agent instructions saved to {output_script}")
            else:
                print(instructions)
            return 0

        if generate_script_flag and from_provider:
            from mnemosyne.core.importers.agentic import generate_migration_script
            api_key = getattr(args, "api_key", None)
            user_id = getattr(args, "user_id", None)
            script = generate_migration_script(
                from_provider,
                api_key=api_key or "",
                user_id=user_id or "",
            )
            if output_script:
                Path(output_script).write_text(script)
                print(f"Migration script saved to {output_script}")
            else:
                print(script)
            return 0

        cross_provider = from_provider
        input_path = getattr(args, "input", None)
        dry_run = getattr(args, "dry_run", False)
        session_id = getattr(args, "session_id", None)
        channel_id = getattr(args, "channel_id", None)

        try:
            from mnemosyne.core.memory import Mnemosyne
            _db = resolve_effective_db_path()
            mem = Mnemosyne(session_id=session_id or "import_session",
                            channel_id=channel_id, seed_config=False,
                            **({"db_path": _db} if _db else {}))
        except Exception as e:
            print(f"Error: Mnemosyne not available: {e}")
            return 1

        # Cross-provider import
        if cross_provider:
            api_key = getattr(args, "api_key", None)
            user_id = getattr(args, "user_id", None)
            agent_id = getattr(args, "agent_id", None)
            base_url = getattr(args, "base_url", None)

            def _print_import_result(result):
                print(f"\nImport complete:")
                print(f"  Total found: {result.total}")
                print(f"  Imported:    {result.imported}")
                print(f"  Skipped:     {result.skipped}")
                print(f"  Failed:      {result.failed}")
                if result.errors:
                    print(f"  Errors:")
                    for err in result.errors[:10]:
                        print(f"    - {err}")
                    if len(result.errors) > 10:
                        print(f"    ... and {len(result.errors) - 10} more")

            if cross_provider == "hindsight":
                file_path = getattr(args, "file", None) or input_path
                bank = getattr(args, "bank", None) or "hermes"
                if not file_path and not base_url:
                    print("Error: Hindsight import requires --file/--input or --base-url.")
                    return 1

                print("Importing from hindsight...")
                if dry_run:
                    print("  (dry-run mode: no memories will be written)")

                try:
                    from mnemosyne.core.importers import import_from_provider
                    import_kwargs = {
                        "file_path": file_path,
                        "base_url": base_url,
                        "bank": bank,
                        "dry_run": dry_run,
                        "session_id": session_id,
                        "channel_id": channel_id,
                    }
                    result = import_from_provider(
                        "hindsight", mem,
                        **import_kwargs,
                    )
                    _print_import_result(result)
                    return 0 if result.failed == 0 else 1
                except ValueError as e:
                    print(f"Error: {e}")
                    return 1
                except Exception as e:
                    print(f"Import failed: {e}")
                    return 1

            if cross_provider == "holographic":
                db_path = getattr(args, "db_path", None)
                min_trust = getattr(args, "min_trust", 0.0)

                print("Importing from holographic memory...")
                if dry_run:
                    print("  (dry-run mode: no memories will be written)")

                try:
                    from mnemosyne.core.importers import import_from_provider
                    import_kwargs = {
                        "db_path": db_path,
                        "min_trust": min_trust,
                        "dry_run": dry_run,
                        "session_id": session_id,
                        "channel_id": channel_id,
                    }
                    result = import_from_provider(
                        "holographic", mem,
                        **import_kwargs,
                    )
                    _print_import_result(result)
                    return 0 if result.failed == 0 else 1
                except ValueError as e:
                    print(f"Error: {e}")
                    return 1
                except Exception as e:
                    print(f"Import failed: {e}")
                    return 1

            # Try env var fallback
            # (module-level `import os` covers this; a local re-import here
            # made `os` function-local and broke earlier os.environ reads.)
            if not api_key:
                info = __import__("mnemosyne.core.importers", fromlist=["PROVIDERS"]).PROVIDERS
                pk = info.get(cross_provider, {}).get("env_key", "")
                if pk:
                    api_key = os.environ.get(pk)
            if not api_key:
                print(f"Error: --api-key required for {cross_provider} import. "
                      f"Or set the {cross_provider.upper()}_API_KEY env var.")
                return 1

            print(f"Importing from {cross_provider}...")
            if dry_run:
                print("  (dry-run mode: no memories will be written)")

            try:
                from mnemosyne.core.importers import import_from_provider
                result = import_from_provider(
                    cross_provider, mem,
                    api_key=api_key,
                    user_id=user_id,
                    agent_id=agent_id,
                    base_url=base_url,
                    dry_run=dry_run,
                    session_id=session_id,
                    channel_id=channel_id,
                )
                _print_import_result(result)
                return 0 if result.failed == 0 else 1
            except ValueError as e:
                print(f"Error: {e}")
                return 1
            except Exception as e:
                print(f"Import failed: {e}")
                return 1

        # File import
        force = getattr(args, "force", False)
        if not input_path:
            print("Usage: hermes mnemosyne import --input <path> [--force]")
            print("       hermes mnemosyne import --from <provider> --api-key <key> [--dry-run]")
            print("       hermes mnemosyne import --list-providers")
            return 1
        try:
            stats = mem.import_from_file(input_path, force=force)
            beam_stats = stats.get("beam", {})
            legacy_stats = stats.get("legacy", {})
            triples_stats = stats.get("triples", {})
            print(f"Import complete:")
            print(f"  Working: +{beam_stats.get('working_memory', {}).get('inserted', 0)}")
            print(f"  Episodic: +{beam_stats.get('episodic_memory', {}).get('inserted', 0)}")
            print(f"  Legacy: +{legacy_stats.get('inserted', 0)}")
            print(f"  Triples: +{triples_stats.get('inserted', 0)}")
            if force:
                print(f"  (force mode: overwrites applied)")
        except Exception as e:
            print(f"Import failed: {e}")
            return 1

    return 0
