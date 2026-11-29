"""T3/T6/T7/T8 unit tests for the vendored Hermes provider.

Engine-free: the provider is imported from the repo and BeamMemory is replaced
by a fake, so this runs in a bare venv. Run with:

    python tests/test_provider_db_path.py
    pytest tests/test_provider_db_path.py
"""

import base64
import contextvars
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
import types
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROVIDER_ROOT = ROOT / "integrations" / "hermes-provider"
if str(PROVIDER_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVIDER_ROOT))

import hermes_memory_provider as provider_mod  # noqa: E402


class _TransactionalConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._defer_commit = False

    def commit(self):
        if not self._defer_commit:
            super().commit()

    def _real_commit(self):
        super().commit()


@contextmanager
def _deferred_commits(conn):
    conn._defer_commit = True
    try:
        yield
    except BaseException:
        conn._defer_commit = False
        conn.rollback()
        raise
    else:
        conn._defer_commit = False
        conn._real_commit()


def _engine_transaction_modules():
    mnemosyne = types.ModuleType("mnemosyne")
    mnemosyne.__path__ = []
    core = types.ModuleType("mnemosyne.core")
    core.__path__ = []
    beam = types.ModuleType("mnemosyne.core.beam")
    beam._deferred_commits = _deferred_commits
    return {"mnemosyne": mnemosyne, "mnemosyne.core": core, "mnemosyne.core.beam": beam}


from hermes_memory_provider import cli as cli_mod  # noqa: E402


def _module_attr(module: Any, name: str) -> Any:
    """Resolve optional vendored attributes without inventing static stubs."""
    value = getattr(module, name, None)
    assert value is not None, f"missing runtime API {name}"
    return value


class FakeBeam:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.db_path = kwargs.get("db_path")
        for key, value in kwargs.items():
            setattr(self, key, value)
        if not hasattr(self, "canonical_owner_id"):
            self.canonical_owner_id = None
        if not hasattr(self, "agent_context"):
            self.agent_context = None

    def close(self):
        pass


def _beam(provider):
    """Provider beam, typed so the checker sees FakeBeam rather than None.

    The vendored provider declares ``self._beam = None`` and assigns the real
    object in ``initialize()``; the annotation on that attribute cannot be
    tightened without another vendored-file patch, so narrow it here.
    """
    beam = provider._beam
    assert isinstance(beam, FakeBeam), beam
    return beam


def _init(tmp, **kwargs):
    """Build a provider with FakeBeam and run initialize().

    MNEMOSYNE_DATA_DIR points at a throwaway dir so the engine's config
    singleton (and its auto-export of env values) never touches the real box.
    """
    provider = provider_mod.MnemosyneMemoryProvider()
    original_data_dir = os.environ.get("MNEMOSYNE_DATA_DIR")
    os.environ["MNEMOSYNE_DATA_DIR"] = os.path.join(tmp, "_engine_data")
    # Instance override and scoped module patch avoid leaking shared state.
    provider.__dict__["_init_audit_log"] = lambda: None
    try:
        with (
            patch.object(provider_mod, "_get_beam_class", return_value=FakeBeam),
            patch.object(provider_mod, "_check_engine_contract"),
        ):
            provider.initialize(session_id="t3", hermes_home=str(tmp), **kwargs)
    finally:
        provider.__dict__.pop("_init_audit_log", None)
        if original_data_dir is None:
            os.environ.pop("MNEMOSYNE_DATA_DIR", None)
        else:
            os.environ["MNEMOSYNE_DATA_DIR"] = original_data_dir
    return provider


def test_db_path_from_env():
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "env", "mnemosyne.db")
        os.environ["MNEMOSYNE_DB_PATH"] = target
        try:
            provider = _init(tmp)
        finally:
            os.environ.pop("MNEMOSYNE_DB_PATH", None)
        assert provider._db_path == target, provider._db_path
        assert _beam(provider).db_path == target
        assert _beam(provider).kwargs["db_path"] == target


def test_db_path_from_hermes_config_beats_env():
    # The provider's safe YAML reader is local; keep this engine-free gate
    # runnable in a bare venv where the optional PyYAML package may be absent.
    try:
        import yaml  # noqa: F401
    except ImportError:
        print("skip: PyYAML unavailable (bare venv)")
        return
    with tempfile.TemporaryDirectory() as tmp:
        config = pathlib.Path(tmp) / "config.yaml"
        config.write_text(
            "memory:\n  mnemosyne:\n    db_path: %s\n" % (pathlib.Path(tmp) / "cfg.db"),
            encoding="utf-8",
        )
        os.environ["MNEMOSYNE_DB_PATH"] = str(pathlib.Path(tmp) / "env.db")
        try:
            provider = _init(tmp)
        finally:
            os.environ.pop("MNEMOSYNE_DB_PATH", None)
        assert provider._db_path == str(pathlib.Path(tmp) / "cfg.db")
        assert _beam(provider).kwargs["db_path"] == str(pathlib.Path(tmp) / "cfg.db")


def test_db_path_kwargs_beats_all():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["MNEMOSYNE_DB_PATH"] = str(pathlib.Path(tmp) / "env.db")
        try:
            provider = _init(tmp, db_path=str(pathlib.Path(tmp) / "kwarg.db"))
        finally:
            os.environ.pop("MNEMOSYNE_DB_PATH", None)
        assert _beam(provider).kwargs["db_path"] == str(pathlib.Path(tmp) / "kwarg.db")


def test_db_path_unset_passes_resolved_default_to_beam():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.pop("MNEMOSYNE_DB_PATH", None)
        provider = _init(tmp)
        expected = str(pathlib.Path(tmp) / "_engine_data" / "mnemosyne.db")
        assert provider._db_path == expected
        assert _beam(provider).kwargs["db_path"] == expected
        assert _beam(provider).kwargs["seed_config"] is False


def test_schema_declares_db_path():
    schema = provider_mod.MnemosyneMemoryProvider().get_config_schema()
    keys = {entry["key"] for entry in schema}
    assert "db_path" in keys, keys


def test_db_path_wins_over_profile_isolation():
    try:
        import yaml  # noqa: F401
    except ImportError:
        print("skip: PyYAML unavailable (bare venv)")
        return
    with tempfile.TemporaryDirectory() as tmp:
        config = pathlib.Path(tmp) / "config.yaml"
        config.write_text("memory:\n  mnemosyne:\n    profile_isolation: true\n", encoding="utf-8")
        os.environ["MNEMOSYNE_DB_PATH"] = str(pathlib.Path(tmp) / "isolated.db")
        try:
            provider = _init(tmp)
        finally:
            os.environ.pop("MNEMOSYNE_DB_PATH", None)
        assert provider._db_path == str(pathlib.Path(tmp) / "isolated.db")
        # db_path wins => the plain BeamMemory branch, not the bank branch.
        assert _beam(provider).kwargs["db_path"] == str(pathlib.Path(tmp) / "isolated.db")


def test_spawn_context_thread_propagates_contextvars():
    value = contextvars.ContextVar("provider-test-value", default="missing")
    token = value.set("inherited")
    result = []
    done = threading.Event()
    try:
        thread = _module_attr(provider_mod, "spawn_context_thread")(
            lambda: (result.append(value.get()), done.set()),
            name="provider-context-test",
        )
        assert done.wait(2), "context thread did not complete"
        thread.join(timeout=0)
        assert result == ["inherited"], result
    finally:
        value.reset(token)


def test_on_session_switch_resets_session_scoped_state_only():
    provider = provider_mod.MnemosyneMemoryProvider()
    provider._session_id = "agent:hermes"
    provider._turn_count = 11
    provider._reflect_calls_this_session = 2

    provider.on_session_switch("new-session", parent_session_id="old-session", reset=True)

    assert provider._current_session_id == "new-session"
    assert provider._turn_count == 0
    assert provider._reflect_calls_this_session == 0
    assert provider._session_id == "agent:hermes", "persistent memory namespace must not rotate"


def test_on_delegation_is_opt_in_and_bounded():
    class Recorder:
        def __init__(self):
            self.calls = []

        def remember(self, **kwargs):
            self.calls.append(kwargs)

    provider = provider_mod.MnemosyneMemoryProvider()
    recorder = Recorder()
    provider._beam = recorder
    provider._sync_roles = {"user"}
    provider.on_delegation("private task", "private result", child_session_id="child")
    assert recorder.calls == [], "delegation capture must be opt-in"

    provider._sync_roles = {"delegation"}
    provider.on_delegation("task " + "t" * 9000, "result " + "r" * 9000, child_session_id="child")
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["source"] == "conversation_delegation"
    assert call["metadata"]["child_session_id"] == "child"
    assert len(call["content"]) <= provider.DELEGATION_MAX_CHARS


class _PausedTransactionBeam:
    """A real SQLite transaction held open by a failing background turn."""

    def __init__(self):
        self.conn = sqlite3.connect(
            ":memory:", check_same_thread=False, factory=_TransactionalConnection
        )
        self.conn.execute(
            "CREATE TABLE working_memory (content, importance, timestamp, source, session_id)"
        )
        self.session_id = "test-session"
        self.inserted = threading.Event()
        self.release = threading.Event()

    def remember(self, *, content, source, **kwargs):
        self.conn.execute(
            "INSERT INTO working_memory VALUES (?, 0.95, '', 'identity', ?)",
            (content, self.session_id),
        )
        if source == "conversation":
            self.inserted.set()
            if not self.release.wait(5):
                raise RuntimeError("background transaction was not released")
            self.conn.rollback()
            raise sqlite3.OperationalError("injected write failure")
        self.conn.commit()

    def recall(self, *args, **kwargs):
        return [
            {"content": row[0]} for row in self.conn.execute("SELECT content FROM working_memory")
        ]


def _during_failed_sync(operation):
    """Run an actual provider entry point while sync_turn owns a transaction."""
    provider = provider_mod.MnemosyneMemoryProvider()
    beam = _PausedTransactionBeam()
    provider._beam = beam
    provider._auto_sleep_enabled = False
    provider._sync_roles = {"user"}
    started = threading.Event()
    finished = threading.Event()
    results = []
    errors = []

    def call():
        started.set()
        try:
            results.append(operation(provider))
        except Exception as exc:
            errors.append(exc)
        finally:
            finished.set()

    sync = threading.Thread(target=provider.sync_turn, args=("uncommitted turn", ""), daemon=True)
    caller = threading.Thread(target=call, daemon=True)
    try:
        with patch.dict(sys.modules, _engine_transaction_modules()):
            sync.start()
            assert beam.inserted.wait(5), "sync_turn did not start its transaction"
            caller.start()
            assert started.wait(5), "concurrent provider call did not start"
            # Give an unguarded caller time to read/commit the pending transaction.
            overlapped = finished.wait(0.2)
    finally:
        beam.release.set()
        sync.join(timeout=5)
        if caller.ident is not None:
            caller.join(timeout=5)
    try:
        assert not sync.is_alive() and not caller.is_alive(), "provider access deadlocked"
        assert not errors, errors
        assert not overlapped, (
            f"provider call bypassed the in-flight sync transaction: "
            f"result={results}, durable rows={beam.recall()}"
        )
        assert provider._sync_turn_diagnostics()["failed"] == 1
        return results[0], beam.recall()
    finally:
        beam.conn.close()


def test_recall_tool_waits_for_background_transaction():
    result, rows = _during_failed_sync(
        lambda provider: provider.handle_tool_call("mnemosyne_recall", {"query": "turn"})
    )
    assert json.loads(result)["results"] == [], "recall exposed an uncommitted memory"
    assert rows == []


def test_memory_write_cannot_commit_a_failed_background_turn():
    _, rows = _during_failed_sync(
        lambda provider: provider.on_memory_write("add", "user", "durable mirror")
    )
    assert rows == [{"content": "[HERMES NATIVE USER]\ndurable mirror"}], (
        "mirror committed another turn's transaction"
    )


def test_identity_prefetch_waits_for_background_transaction():
    def prefetch(provider):
        # Isolate always-injected identity context: the bank already has a lock.
        with patch.object(provider, "_prefetch_bank", return_value=""):
            return provider.prefetch("")

    result, rows = _during_failed_sync(prefetch)
    assert result == "", "identity prefetch exposed an uncommitted memory"
    assert rows == []


def test_model_prefetch_waits_for_background_transaction():
    class ModelStore:
        def __init__(self, conn):
            self.conn = conn

        def list(self, owner_id, *, category):
            if category != "model:user":
                return []
            return [
                {"category": category, "name": "test", "body": row[0], "confidence": 1.0}
                for row in self.conn.execute("SELECT content FROM working_memory")
            ]

    def prefetch(provider):
        provider._beam.canonical = ModelStore(provider._beam.conn)
        with patch.object(provider, "_prefetch_bank", return_value=""):
            return provider.prefetch("uncommitted")

    result, rows = _during_failed_sync(prefetch)
    assert result == "", "model prefetch exposed an uncommitted memory"
    assert rows == []


def test_diagnostic_tool_can_reenter_the_beam_lock():
    provider = provider_mod.MnemosyneMemoryProvider()
    provider._beam = types.SimpleNamespace(db_path=None)
    provider._read_config_key = lambda key: ["*"] if key == "tools" else None
    diagnostic_module = types.SimpleNamespace(run_diagnostics=lambda **kwargs: {"status": "ok"})
    results = []
    with patch.dict(sys.modules, {"mnemosyne.diagnose": diagnostic_module}):
        caller = threading.Thread(
            target=lambda: results.append(provider.handle_tool_call("mnemosyne_diagnose", {})),
            daemon=True,
        )
        caller.start()
        caller.join(timeout=5)
    assert not caller.is_alive(), "diagnostic tool deadlocked while reacquiring the Beam lock"
    payload = json.loads(results[0])
    assert payload["status"] == "ok", payload
    assert payload["sync_turn"]["in_flight"] == 0


class _SessionScopedBeam:
    """Real SQLite rows behind the engine's `get`/`update_working` predicates."""

    def __init__(self, session_id="hermes_a"):
        self.session_id = session_id
        self.conn = sqlite3.connect(":memory:")
        for table in ("working_memory", "episodic_memory"):
            self.conn.execute(
                f"CREATE TABLE {table} (id TEXT PRIMARY KEY, content TEXT, "
                "importance REAL, session_id TEXT, scope TEXT)"
            )
        self.refreshed = []
        self.cache_invalidations = 0

    def add(self, table, memory_id, session_id, scope):
        self.conn.execute(
            f"INSERT INTO {table} VALUES (?, 'old', 0.5, ?, ?)", (memory_id, session_id, scope)
        )
        self.conn.commit()

    def update_working(self, memory_id, content=None, importance=None):
        # Upstream predicate: working memory only, owning session only.
        cursor = self.conn.execute(
            "UPDATE working_memory SET content = COALESCE(?, content), "
            "importance = COALESCE(?, importance) WHERE id = ? AND session_id = ?",
            (content, importance, memory_id, self.session_id),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def get(self, memory_id):
        for table, store in (("working_memory", "working"), ("episodic_memory", "episodic")):
            row = self.conn.execute(
                f"SELECT content, importance FROM {table} "
                "WHERE id = ? AND (session_id = ? OR scope = 'global')",
                (memory_id, self.session_id),
            ).fetchone()
            if row:
                return {
                    "id": memory_id,
                    "content": row[0],
                    "importance": row[1],
                    "memory_store": store,
                }
        return None

    def _refresh_episodic_embedding(self, memory_id, rowid, new_content):
        self.refreshed.append((memory_id, new_content))

    def _invalidate_query_cache(self):
        self.cache_invalidations += 1


def test_update_resolves_every_row_get_resolves():
    provider = provider_mod.MnemosyneMemoryProvider()
    beam = _SessionScopedBeam()
    provider.__dict__["_beam"] = beam
    # This engine-free test isolates fallback mutations. The engine-backed
    # lane exercises the real scope helpers and runtime toggle.
    provider.__dict__["_visible_memory_clause"] = lambda target, memory_id: (
        "id = ? AND (session_id = ? OR scope = 'global')",
        (memory_id, target.session_id),
    )
    beam.add("working_memory", "own", "hermes_a", "session")
    beam.add("working_memory", "global-other", "hermes_b", "global")
    beam.add("working_memory", "private-other", "hermes_b", "session")
    beam.add("episodic_memory", "episodic", "hermes_a", "session")

    def call(tool, **args):
        return json.loads(getattr(provider, f"_handle_{tool}")(args))

    for memory_id, store in (
        ("own", "working"),
        ("global-other", "working"),
        ("episodic", "episodic"),
    ):
        assert call("get", memory_id=memory_id)["status"] == "ok"
        result = call("update", memory_id=memory_id, content="new", importance=0.9)
        assert result == {"status": "updated", "memory_id": memory_id, "memory_store": store}, (
            result
        )
        memory = call("get", memory_id=memory_id)["memory"]
        assert (memory["content"], memory["importance"]) == ("new", 0.9), memory
    assert beam.refreshed == [("episodic", "new")]
    assert beam.cache_invalidations == 2

    # Another session's private row stays invisible to both paths.
    assert call("get", memory_id="private-other")["status"] == "not_found"
    assert call("update", memory_id="private-other", content="new")["status"] == "not_found"
    row = beam.conn.execute(
        "SELECT content FROM working_memory WHERE id = 'private-other'"
    ).fetchone()
    assert row[0] == "old"
    assert call("update", memory_id="missing", content="new")["status"] == "not_found"
    # Nothing to change is a caller error, not a missing row.
    assert call("update", memory_id="own") == {
        "error": "content or importance is required",
        "memory_id": "own",
    }


def test_on_pre_compress_writes_required_checkpoint_and_returns_context():
    provider = provider_mod.MnemosyneMemoryProvider()
    with tempfile.TemporaryDirectory() as tmp:
        provider._hermes_home = tmp
        provider._current_session_id = "session/checkpoint"
        provider._read_config_key = lambda key: key == "require_checkpoint"
        messages = [
            {"role": "system", "content": "ignore this"},
            {"role": "user", "content": "remember the local test host"},
            {"role": "assistant", "content": "host is frost-01"},
            {"role": "tool", "content": {"private": "not plaintext"}},
        ]
        context = provider.on_pre_compress(messages)
        assert "frost-01" in context, context
        checkpoint_dir = pathlib.Path(tmp) / "mnemosyne" / "checkpoints"
        checkpoints = list(checkpoint_dir.glob("*.json"))
        assert len(checkpoints) == 1, checkpoints
        if os.name != "nt":
            assert checkpoint_dir.stat().st_mode & 0o077 == 0, oct(checkpoint_dir.stat().st_mode)
        payload = json.loads(checkpoints[0].read_text(encoding="utf-8"))
        assert payload["version"] == 1, payload
        assert [m["role"] for m in payload["messages"]] == ["user", "assistant"]
        assert "session/checkpoint" not in checkpoints[0].name, (
            "session id must not leak to the filename"
        )


def test_on_pre_compress_required_checkpoint_fails_on_write_error():
    provider = provider_mod.MnemosyneMemoryProvider()
    with tempfile.TemporaryDirectory() as tmp:
        provider._hermes_home = tmp
        provider._current_session_id = "session"
        provider._read_config_key = lambda key: key == "require_checkpoint"
        try:
            provider.on_pre_compress([{"role": "user", "content": "\ud800"}])
        except _module_attr(provider_mod, "CheckpointError"):
            pass
        else:
            raise AssertionError("invalid Unicode escaped the checkpoint error contract")

        oversized_utf8 = "🙂" * 65537
        try:
            provider.on_pre_compress([{"role": "user", "content": oversized_utf8}])
        except _module_attr(provider_mod, "CheckpointError"):
            pass
        else:
            raise AssertionError("checkpoint byte limit did not bound multibyte text")

        not_a_dir = pathlib.Path(tmp) / "occupied"
        not_a_dir.write_text("not a directory", encoding="utf-8")
        provider._hermes_home = str(not_a_dir)
        provider._current_session_id = "session"
        provider._read_config_key = lambda key: key == "require_checkpoint"
        try:
            provider.on_pre_compress([{"role": "user", "content": "fact"}])
        except _module_attr(provider_mod, "CheckpointError"):
            pass
        else:
            raise AssertionError("require_checkpoint did not fail on checkpoint I/O error")


def test_default_tool_surface_is_curated():
    provider = provider_mod.MnemosyneMemoryProvider()
    with patch.object(provider, "_read_config_key", return_value=None):
        names = [schema["name"] for schema in provider.get_tool_schemas()]
    assert len(names) == 4, names
    assert set(names) == {
        "mnemosyne_remember",
        "mnemosyne_recall",
        "mnemosyne_stats",
        "mnemosyne_forget",
    }, names


def test_full_tool_surface_requires_explicit_wildcard():
    provider = provider_mod.MnemosyneMemoryProvider()
    with patch.object(provider, "_read_config_key", return_value=["*"]):
        full_names = [schema["name"] for schema in provider.get_tool_schemas()]
    assert len(full_names) == 40, full_names
    assert "mnemosyne_graph_query" in full_names


def test_tool_surface_allows_explicit_subset_and_rejects_mixed_wildcard():
    provider = provider_mod.MnemosyneMemoryProvider()
    with patch.object(provider, "_read_config_key", return_value=["mnemosyne_recall"]):
        assert [s["name"] for s in provider.get_tool_schemas()] == ["mnemosyne_recall"]
    with patch.object(provider, "_read_config_key", return_value=[]):
        assert provider.get_tool_schemas() == []
    with patch.object(provider, "_read_config_key", return_value=["*", "mnemosyne_recall"]):
        try:
            provider.get_tool_schemas()
        except ValueError as exc:
            assert "only" in str(exc)
        else:
            raise AssertionError("mixed wildcard configuration was accepted")


def test_check_provider_provenance_canonical():
    ok, msg = _module_attr(cli_mod, "check_provider_provenance")(
        PROVIDER_ROOT / "hermes_memory_provider"
    )
    assert ok is True, msg


def test_check_provider_provenance_flags_retired_tree():
    with tempfile.TemporaryDirectory() as tmp:
        retired = pathlib.Path(tmp) / "integrations" / "hermes" / "src" / "mnemosyne_hermes"
        retired.mkdir(parents=True)
        (retired / "__init__.py").write_text("def register(ctx): pass\n", encoding="utf-8")
        ok, msg = _module_attr(cli_mod, "check_provider_provenance")(retired)
        assert ok is False
        assert "RETIRED" in msg, msg


def test_check_provider_provenance_accepts_only_unchanged_verified_copy():
    source = PROVIDER_ROOT / "hermes_memory_provider"
    with tempfile.TemporaryDirectory() as tmp:
        copied = pathlib.Path(tmp) / "plugins" / "mnemosyne"
        copied.mkdir(parents=True)
        for item in source.iterdir():
            if item.is_file() and item.name != "PROVENANCE.json":
                shutil.copy2(item, copied / item.name)

        check = _module_attr(cli_mod, "check_provider_provenance")
        ok, msg = check(copied)
        assert ok is False and "PROVENANCE.json" in msg, msg

        def digest(path):
            value = hashlib.sha256(path.read_bytes()).digest()
            return base64.urlsafe_b64encode(value).decode().rstrip("=")

        marker = {
            "format_version": 1,
            "copied_from": str(source),
            "files": {item.name: digest(item) for item in copied.iterdir() if item.is_file()},
        }
        marker_path = copied / "PROVENANCE.json"
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        ok, msg = check(copied)
        assert ok is True and "verified copy" in msg, msg

        nested = copied / "nested"
        nested.mkdir()
        (nested / "PROVENANCE.json").write_text("{}", encoding="utf-8")
        ok, msg = check(copied)
        assert ok is False, f"nested provenance file was excluded from the inventory: {msg}"
        shutil.rmtree(nested)

        with (copied / "cli.py").open("a", encoding="utf-8") as output:
            output.write("# changed after installation\n")
        ok, msg = check(copied)
        assert ok is False and "edited after it was installed" in msg, msg
        shutil.copy2(source / "cli.py", copied / "cli.py")

        helper = copied / "hermes_llm_adapter.py"
        with helper.open("a", encoding="utf-8") as output:
            output.write("# changed after installation\n")
        ok, msg = check(copied)
        assert ok is False, f"unhashed provider module was accepted: {msg}"
        shutil.copy2(source / "hermes_llm_adapter.py", helper)

        (copied / "rogue.py").write_text("# unexpected post-install file\n", encoding="utf-8")
        ok, msg = check(copied)
        assert ok is False, f"unexpected provider file was accepted: {msg}"
        (copied / "rogue.py").unlink()

        (copied / "rogue.pyc").write_bytes(b"untracked executable bytecode")
        ok, msg = check(copied)
        assert ok is False, f"top-level executable bytecode was accepted: {msg}"


def test_describe_memory_location_warns_outside_home():
    with tempfile.TemporaryDirectory() as tmp:
        inside = pathlib.Path(tmp) / "mnemosyne" / "data" / "mnemosyne.db"
        lines = _module_attr(cli_mod, "describe_memory_location")(inside, tmp)
        assert not any("WARNING" in line for line in lines), lines

        outside = pathlib.Path(tmp).parent / "elsewhere" / "mnemosyne.db"
        lines = _module_attr(cli_mod, "describe_memory_location")(outside, tmp)
        assert any("WARNING" in line for line in lines), lines


def test_db_writable_fresh_install_parents_missing():
    # P0-2: right after `./install.sh` the data dir does not exist yet, because
    # the installer deliberately creates nothing. doctor must still pass.
    with tempfile.TemporaryDirectory() as tmp:
        target = pathlib.Path(tmp) / "mnemosyne" / "data" / "mnemosyne.db"
        ok, msg = _module_attr(cli_mod, "_db_writable")(str(target))
        assert ok is True, msg
        assert "will be created" in msg, msg


def test_db_writable_existing_file_and_parent():
    with tempfile.TemporaryDirectory() as tmp:
        direct = pathlib.Path(tmp) / "mnemosyne.db"
        direct.touch()
        ok, msg = _module_attr(cli_mod, "_db_writable")(str(direct))
        assert ok is True and "file" in msg, msg

        nested_ok, nested_msg = _module_attr(cli_mod, "_db_writable")(
            str(pathlib.Path(tmp) / "new.db")
        )
        assert nested_ok is True and "not created yet" in nested_msg, nested_msg


def test_db_writable_unresolved_path_is_failure():
    for bad in (None, ""):
        ok, msg = _module_attr(cli_mod, "_db_writable")(bad)
        assert ok is False, (bad, msg)
        assert "could not be resolved" in msg, msg


def test_engine_accepts_seed_config_check():
    # Issue #37: an engine without the audited patches must fail doctor by name.
    def engine(beam_kwargs, memory_kwargs):
        beam = types.ModuleType("mnemosyne.core.beam")
        memory = types.ModuleType("mnemosyne.core.memory")
        ns = {}
        exec(f"class BeamMemory:\n def __init__(self, {beam_kwargs}): pass", ns)
        exec(f"class Mnemosyne:\n def __init__(self, {memory_kwargs}): pass", ns)
        beam.BeamMemory, memory.Mnemosyne = ns["BeamMemory"], ns["Mnemosyne"]
        return {"mnemosyne.core.beam": beam, "mnemosyne.core.memory": memory}

    check = _module_attr(cli_mod, "_engine_accepts_seed_config")
    with patch.dict(sys.modules, engine("seed_config=True", "seed_config=True")):
        ok, _ = check()
        assert ok is True
    with patch.dict(sys.modules, engine("session_id=None", "seed_config=True")):
        ok, msg = check()
        assert ok is False and "BeamMemory" in msg and "Mnemosyne" not in msg, msg
        assert "apply_engine_patches" in msg, msg


def test_initialization_rejects_engine_before_opening_store():
    with tempfile.TemporaryDirectory() as tmp:
        provider = provider_mod.MnemosyneMemoryProvider()
        engine = types.ModuleType("mnemosyne")
        engine.__file__ = "/engine/mnemosyne/__init__.py"
        beam = types.ModuleType("mnemosyne.core.beam")
        memory = types.ModuleType("mnemosyne.core.memory")

        class BeamMemory:
            def __init__(self, seed_config=True):
                raise AssertionError("store opened")

        class Mnemosyne:
            def __init__(self):
                pass

        beam.BeamMemory = BeamMemory
        memory.Mnemosyne = Mnemosyne
        with (
            patch.dict(
                sys.modules,
                {"mnemosyne": engine, "mnemosyne.core.beam": beam, "mnemosyne.core.memory": memory},
            ),
            patch.object(
                provider_mod, "_get_beam_class", side_effect=AssertionError("store opened")
            ),
        ):
            provider.initialize("session", hermes_home=tmp)
        assert provider._beam is None
        assert "Mnemosyne reject seed_config" in str(provider._init_error)
        assert sys.executable in str(provider._init_error)
        assert "doctor --no-fix" in str(provider._init_error)
        response = json.loads(provider.handle_tool_call("mnemosyne_recall", {"query": "test"}))
        assert response["status"] == "memory_unavailable"
        assert "Mnemosyne reject seed_config" in response["reason"]


def test_namespace_engine_is_rejected_with_its_paths():
    engine = types.ModuleType("mnemosyne")
    engine.__path__ = ["/data/mnemosyne"]
    with patch.dict(sys.modules, {"mnemosyne": engine}):
        try:
            provider_mod._check_engine_contract()
        except RuntimeError as exc:
            assert "namespace package" in str(exc)
        else:
            raise AssertionError("namespace engine accepted")
        assert "/data/mnemosyne" in provider_mod._engine_failure_context()


def test_doctor_engine_distribution_detects_shadow():
    import importlib.metadata

    installed = pathlib.Path("/site-packages/mnemosyne")
    shadow = pathlib.Path("/shadow/mnemosyne")

    class Distribution:
        def locate_file(self, _name):
            return installed

    with patch.object(importlib.metadata, "distribution", return_value=Distribution()):
        check = _module_attr(cli_mod, "_engine_distribution_matches")
        assert check(installed / "__init__.py")[0]
        ok, detail = check(shadow / "__init__.py")
        assert not ok and str(installed) in detail and str(shadow) in detail
    with patch.object(
        importlib.metadata,
        "distribution",
        side_effect=importlib.metadata.PackageNotFoundError("mnemosyne-memory"),
    ):
        ok, detail = check(shadow / "__init__.py")
        assert not ok and "cannot identify" in detail


def _audited_fixture(tmp_root):
    contents = {
        "core/beam.py": b"patched beam",
        "core/memory.py": b"patched memory",
        "core/entities.py": b"patched entities",
    }
    for relative, data in contents.items():
        target = pathlib.Path(tmp_root) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manifest = {
        "version": "3.15.1-test",
        "files": {
            relative: {"patched_sha256": hashlib.sha256(data).hexdigest()}
            for relative, data in contents.items()
        },
    }
    manifest_path = pathlib.Path(tmp_root) / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest_path


def test_engine_patch_audit_accepts_audited_source():
    with tempfile.TemporaryDirectory() as tmp:
        manifest_path = _audited_fixture(tmp)
        audit = _module_attr(cli_mod, "_engine_patch_audit")
        ok, detail = audit(pkg_root=tmp, manifest_path=manifest_path)
        assert ok is True and "3.15.1-test" in detail, detail


def test_engine_patch_audit_names_the_stale_file():
    # The desktop failure class: beam.py kept the seed_config hunk but lost
    # everything else. The audit must name the file, not just fail.
    with tempfile.TemporaryDirectory() as tmp:
        manifest_path = _audited_fixture(tmp)
        (pathlib.Path(tmp) / "core" / "beam.py").write_bytes(b"original beam")
        audit = _module_attr(cli_mod, "_engine_patch_audit")
        ok, detail = audit(pkg_root=tmp, manifest_path=manifest_path)
        assert ok is False
        assert "core/beam.py" in detail and "./install.sh" in detail, detail


def test_engine_patch_audit_flags_a_missing_engine_file():
    with tempfile.TemporaryDirectory() as tmp:
        manifest_path = _audited_fixture(tmp)
        (pathlib.Path(tmp) / "core" / "memory.py").unlink()
        audit = _module_attr(cli_mod, "_engine_patch_audit")
        ok, detail = audit(pkg_root=tmp, manifest_path=manifest_path)
        assert ok is False and "core/memory.py" in detail, detail


def test_engine_patch_audit_without_manifest_is_informational():
    with tempfile.TemporaryDirectory() as tmp:
        manifest_path = _audited_fixture(tmp)
        manifest_path.unlink()
        audit = _module_attr(cli_mod, "_engine_patch_audit")
        ok, detail = audit(pkg_root=tmp, manifest_path=manifest_path)
        assert ok is None and "skipped" in detail, detail


def test_engine_patch_audit_without_engine_file_is_informational():
    fake = types.ModuleType("mnemosyne")  # namespace-style module without __file__
    with patch.dict(sys.modules, {"mnemosyne": fake}):
        audit = _module_attr(cli_mod, "_engine_patch_audit")
        ok, detail = audit()
        assert ok is None and "skipped" in detail, detail


def test_unavailable_banner_names_the_doctor_fix():
    instance = provider_mod.MnemosyneMemoryProvider()
    instance._init_error = TypeError(
        "BeamMemory.__init__() got an unexpected keyword argument 'seed_config'"
    )
    block = instance.system_prompt_block()
    assert "UNAVAILABLE" in block
    assert "doctor --no-fix" in block
    assert "install.sh" in block


def test_recall_uses_exact_structured_labels_when_all_results_are_labeled():
    instance = object.__new__(provider_mod.MnemosyneMemoryProvider)
    rows = [{"id": "wanted"}, {"id": "noise"}]
    metadata = {
        "wanted": {"canonical_name": "quiet hours", "aliases": ["do not disturb"]},
        "noise": {"canonical_name": "noisy alerts", "aliases": []},
    }
    instance._beam = types.SimpleNamespace(
        recall=lambda *_args, **_kwargs: rows,
        get=lambda memory_id: {"metadata": json.dumps(metadata[memory_id])},
    )
    instance._shared_surface_read = False
    response = json.loads(instance._handle_recall({"query": "do not disturb"}))
    assert [row["id"] for row in response["results"]] == ["wanted"]


def test_recall_preserves_semantic_results_when_metadata_is_missing():
    instance = object.__new__(provider_mod.MnemosyneMemoryProvider)
    instance._beam = types.SimpleNamespace(
        recall=lambda *_args, **_kwargs: [
            {"id": "semantic", "content": "quiet time preference"},
        ],
        get=lambda _memory_id: None,
    )
    instance._shared_surface_read = False
    response = json.loads(instance._handle_recall({"query": "quiet hours"}))
    assert [row["id"] for row in response["results"]] == ["semantic"]


def test_recall_keeps_mixed_labeled_and_legacy_results():
    instance = object.__new__(provider_mod.MnemosyneMemoryProvider)
    instance._beam = types.SimpleNamespace(
        recall=lambda *_args, **_kwargs: [
            {"id": "labeled"},
            {"id": "legacy"},
        ],
        get=lambda memory_id: (
            {"metadata": json.dumps({"canonical_name": "quiet hours"})}
            if memory_id == "labeled"
            else None
        ),
    )
    instance._shared_surface_read = False
    response = json.loads(instance._handle_recall({"query": "quiet hours"}))
    assert [row["id"] for row in response["results"]] == ["labeled", "legacy"]


def test_recall_keeps_results_when_one_label_has_no_matchable_tokens():
    instance = object.__new__(provider_mod.MnemosyneMemoryProvider)
    metadata = {
        "labeled": {"canonical_name": "quiet hours"},
        "invalid": {"canonical_name": "   !!!   "},
    }
    instance._beam = types.SimpleNamespace(
        recall=lambda *_args, **_kwargs: [{"id": "labeled"}, {"id": "invalid"}],
        get=lambda memory_id: {"metadata": json.dumps(metadata[memory_id])},
    )
    instance._shared_surface_read = False
    response = json.loads(instance._handle_recall({"query": "quiet hours"}))
    assert [row["id"] for row in response["results"]] == ["labeled", "invalid"]


def test_recall_falls_back_when_metadata_json_is_deeply_nested():
    instance = object.__new__(provider_mod.MnemosyneMemoryProvider)
    deeply_nested = "[" * 10000 + "0" + "]" * 10000
    instance._beam = types.SimpleNamespace(
        recall=lambda *_args, **_kwargs: [{"id": "legacy"}],
        get=lambda _memory_id: {"metadata": deeply_nested},
    )
    instance._shared_surface_read = False
    response = json.loads(instance._handle_recall({"query": "quiet hours"}))
    assert [row["id"] for row in response["results"]] == ["legacy"]


def test_embedding_dim_mismatch_note_detects_drift_read_only():
    check = _module_attr(cli_mod, "_embedding_dim_mismatch_note")
    with tempfile.TemporaryDirectory() as tmp:
        db = pathlib.Path(tmp) / "store.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE vec_working (embedding float32[384])")
        conn.execute("CREATE TABLE vec_episodes (embedding int8[384])")
        conn.commit()
        conn.close()
        before = db.read_bytes()

        with patch.dict(os.environ, {"MNEMOSYNE_EMBEDDING_DIM": "384"}):
            assert check(str(db)) is None
        with patch.dict(os.environ, {"MNEMOSYNE_EMBEDDING_DIM": "768"}):
            note = check(str(db))
            assert note is not None
            assert (
                "768" in note
                and "vec_working=384" in note
                and "vec_episodes=384" in note
                and "reindex" in note
            )
        with patch.dict(os.environ, {"MNEMOSYNE_EMBEDDING_DIM": ""}):
            assert check(str(db)) is None
        assert check(str(pathlib.Path(tmp) / "missing.db")) is None
        assert db.read_bytes() == before, "dimension check must not mutate the database"


# --------------------------------------------------------------------------- #
# P61 doctor: read-only embedding-store health (Issues #65 and #67)
# --------------------------------------------------------------------------- #
def _embedding_store(
    path: pathlib.Path,
    *,
    working: int = 200,
    embedded: int = 200,
    model: str = "BAAI/bge-small-en-v1.5",
    orphans: int = 0,
) -> pathlib.Path:
    """Engine-shaped store: working rows, their vectors, and optional orphans."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE working_memory (id TEXT PRIMARY KEY, content TEXT NOT NULL);
        CREATE TABLE episodic_memory (rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                                      id TEXT UNIQUE NOT NULL, content TEXT NOT NULL);
        CREATE TABLE memory_embeddings (memory_id TEXT PRIMARY KEY,
                                        embedding_json TEXT NOT NULL, model TEXT);
        """
    )
    con.executemany(
        "INSERT INTO working_memory (id, content) VALUES (?, 'note')",
        [(f"wm-{index}",) for index in range(working)],
    )
    con.executemany(
        "INSERT INTO memory_embeddings (memory_id, embedding_json, model) VALUES (?, '[0.0]', ?)",
        [(f"wm-{index}", model) for index in range(embedded)],
    )
    con.executemany(
        "INSERT INTO memory_embeddings (memory_id, embedding_json, model) VALUES (?, '[0.0]', ?)",
        [(f"gone-{index}", model) for index in range(orphans)],
    )
    con.commit()
    con.close()
    return path


def _doctor_no_fix(home: pathlib.Path, db_path: pathlib.Path, env: dict | None = None):
    """Run `doctor --no-fix` with the engine-facing checks stubbed out."""
    import io
    from contextlib import redirect_stdout

    (home / "plugins" / "mnemosyne").mkdir(parents=True, exist_ok=True)
    engine = types.ModuleType("mnemosyne")
    engine.__file__ = "/engine/mnemosyne/__init__.py"
    core = types.ModuleType("mnemosyne.core")
    core.__path__ = []
    beam = types.ModuleType("mnemosyne.core.beam")
    args = types.SimpleNamespace(mnemosyne_cmd="doctor", no_fix=True, dry_run=False)
    environ = {
        "HERMES_HOME": str(home),
        "MNEMOSYNE_DB_PATH": str(db_path),
        "MNEMOSYNE_DATA_DIR": "",
        "MNEMOSYNE_EMBEDDING_MODEL": "",
    }
    environ.update(env or {})
    output = io.StringIO()
    with (
        patch.dict(
            sys.modules,
            {"mnemosyne": engine, "mnemosyne.core": core, "mnemosyne.core.beam": beam},
        ),
        patch.dict(os.environ, environ),
        patch.object(cli_mod, "_engine_package_file", return_value=engine.__file__),
        patch.object(cli_mod, "_engine_distribution_matches", return_value=(True, "installed")),
        patch.object(cli_mod, "_engine_accepts_seed_config", return_value=(True, "patched")),
        patch.object(cli_mod, "_engine_patch_audit", return_value=(True, "audited")),
        patch.object(cli_mod, "_provider_registration_count", return_value=(1, "")),
        patch.object(cli_mod, "_db_writable", return_value=(True, "ok")),
        patch.object(cli_mod, "_db_integrity", return_value=(True, "ok")),
        patch.object(cli_mod, "check_provider_provenance", return_value=(True, "verified copy")),
        redirect_stdout(output),
    ):
        try:
            code = cli_mod.mnemosyne_command(args)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code or 0, output.getvalue()


def test_doctor_fails_on_majority_embedding_model_mismatch():
    with tempfile.TemporaryDirectory() as tmp:
        home = pathlib.Path(tmp) / "hermes"
        db = _embedding_store(
            pathlib.Path(tmp) / "mnemosyne/data/store.db", model="other/legacy-model"
        )
        before = db.read_bytes()
        code, output = _doctor_no_fix(home, db)
        assert code == 1, output
        assert "[FAIL] embedding model matches store" in output, output
        assert "other/legacy-model" in output and "MNEMOSYNE reindex".lower() in output.lower()
        assert db.read_bytes() == before, "doctor must never write to the store"


def test_doctor_passes_when_the_embedding_model_matches():
    with tempfile.TemporaryDirectory() as tmp:
        home = pathlib.Path(tmp) / "hermes"
        db = _embedding_store(pathlib.Path(tmp) / "mnemosyne/data/store.db")
        code, output = _doctor_no_fix(home, db)
        assert code == 0, output
        assert "embedding model matches store" not in output

        stored = _embedding_store(
            pathlib.Path(tmp) / "other/mnemosyne/data/store.db", model="custom/local-model"
        )
        code, output = _doctor_no_fix(
            home, stored, env={"MNEMOSYNE_EMBEDDING_MODEL": "custom/local-model"}
        )
        assert code == 0, output
        assert "embedding model matches store" not in output


def test_doctor_notes_unembedded_rows_and_orphan_embeddings():
    with tempfile.TemporaryDirectory() as tmp:
        home = pathlib.Path(tmp) / "hermes"
        db = _embedding_store(
            pathlib.Path(tmp) / "mnemosyne/data/store.db", embedded=120, orphans=2
        )
        before = db.read_bytes()
        code, output = _doctor_no_fix(home, db)
        assert code == 0, output
        assert "unembedded=80" in output, output
        assert "120/200 working rows" in output
        assert "2 orphan memory_embeddings row(s)" in output, output
        assert "sweep-orphans --dry-run" in output
        assert db.read_bytes() == before, "coverage notes are read-only"


def test_embedding_store_health_is_silent_without_a_store_or_vectors():
    health = _module_attr(cli_mod, "_embedding_store_health")
    with tempfile.TemporaryDirectory() as tmp:
        assert health(None) == (None, [])
        assert health(str(pathlib.Path(tmp) / "missing.db")) == (None, [])
        bare = pathlib.Path(tmp) / "bare.db"
        sqlite3.connect(bare).execute("CREATE TABLE memories (id TEXT)").connection.close()
        assert health(str(bare)) == (None, [])


if __name__ == "__main__":
    tests = [
        test_db_path_from_env,
        test_db_path_from_hermes_config_beats_env,
        test_db_path_kwargs_beats_all,
        test_db_path_unset_passes_resolved_default_to_beam,
        test_schema_declares_db_path,
        test_db_path_wins_over_profile_isolation,
        test_default_tool_surface_is_curated,
        test_full_tool_surface_requires_explicit_wildcard,
        test_tool_surface_allows_explicit_subset_and_rejects_mixed_wildcard,
        test_on_session_switch_resets_session_scoped_state_only,
        test_on_delegation_is_opt_in_and_bounded,
        test_recall_tool_waits_for_background_transaction,
        test_memory_write_cannot_commit_a_failed_background_turn,
        test_identity_prefetch_waits_for_background_transaction,
        test_model_prefetch_waits_for_background_transaction,
        test_diagnostic_tool_can_reenter_the_beam_lock,
        test_update_resolves_every_row_get_resolves,
        test_on_pre_compress_writes_required_checkpoint_and_returns_context,
        test_on_pre_compress_required_checkpoint_fails_on_write_error,
        test_spawn_context_thread_propagates_contextvars,
        test_check_provider_provenance_canonical,
        test_check_provider_provenance_flags_retired_tree,
        test_check_provider_provenance_accepts_only_unchanged_verified_copy,
        test_describe_memory_location_warns_outside_home,
        test_db_writable_fresh_install_parents_missing,
        test_db_writable_existing_file_and_parent,
        test_db_writable_unresolved_path_is_failure,
        test_engine_accepts_seed_config_check,
        test_initialization_rejects_engine_before_opening_store,
        test_namespace_engine_is_rejected_with_its_paths,
        test_doctor_engine_distribution_detects_shadow,
        test_engine_patch_audit_accepts_audited_source,
        test_engine_patch_audit_names_the_stale_file,
        test_engine_patch_audit_flags_a_missing_engine_file,
        test_engine_patch_audit_without_manifest_is_informational,
        test_engine_patch_audit_without_engine_file_is_informational,
        test_unavailable_banner_names_the_doctor_fix,
        test_recall_uses_exact_structured_labels_when_all_results_are_labeled,
        test_recall_preserves_semantic_results_when_metadata_is_missing,
        test_recall_keeps_mixed_labeled_and_legacy_results,
        test_recall_keeps_results_when_one_label_has_no_matchable_tokens,
        test_recall_falls_back_when_metadata_json_is_deeply_nested,
        test_embedding_dim_mismatch_note_detects_drift_read_only,
        test_doctor_fails_on_majority_embedding_model_mismatch,
        test_doctor_passes_when_the_embedding_model_matches,
        test_doctor_notes_unembedded_rows_and_orphan_embeddings,
        test_embedding_store_health_is_silent_without_a_store_or_vectors,
    ]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} checks passed")
