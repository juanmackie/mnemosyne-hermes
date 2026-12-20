"""Engine-backed contract lane for the vendored Hermes provider.

Drives every provider tool against the pinned real engine (mnemosyne-memory)
through the public ``handle_tool_call`` entry point, so the P19 lock and the
``has_tool`` gate are covered on every call.

Needs the real engine plus the vendored provider. In a bare venv (no engine)
every test prints a skip line and returns, so ``./test-all.sh`` stays green
without the engine. Under ``MNEMOSYNE_REQUIRE_ENGINE=1`` (the
``./test-all.sh --require-engine`` lane and the ``engine-contract`` CI job) a
missing engine is a hard failure instead of a silent skip — silent skipping is
the failure mode this lane exists to remove.

Run with:

    python tests/test_provider_engine_contract.py
    pytest tests/test_provider_engine_contract.py
    MNEMOSYNE_REQUIRE_ENGINE=1 python tests/test_provider_engine_contract.py
"""

import ast
import contextlib
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROVIDER_ROOT = ROOT / "integrations" / "hermes-provider"
if str(PROVIDER_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVIDER_ROOT))

import hermes_memory_provider as provider_mod  # noqa: E402

REQUIRE_ENGINE = os.environ.get("MNEMOSYNE_REQUIRE_ENGINE", "0") == "1"


def _require_engine():
    """Import BeamMemory, or skip/fail per MNEMOSYNE_REQUIRE_ENGINE.

    Returns the BeamMemory class when the engine is present. When it is absent,
    prints a skip line and returns None (bare-venv lane), unless the strict
    lane is active, in which case it raises AssertionError with a clear
    install hint.
    """
    try:
        import mnemosyne.core.beam as beam_mod

        return beam_mod.BeamMemory
    except ImportError:
        message = (
            "skip: mnemosyne-memory engine not importable "
            "(install ./integrations/hermes-provider to run the contract lane; "
            "MNEMOSYNE_REQUIRE_ENGINE=1 makes this a failure)"
        )
        if REQUIRE_ENGINE:
            raise AssertionError(
                "MNEMOSYNE_REQUIRE_ENGINE=1 but the mnemosyne-memory engine is "
                "not importable. Install it with: "
                "uv pip install ./integrations/hermes-provider"
            ) from None
        print(message)
        return None


@contextlib.contextmanager
def _contract_env(tmp):
    """Hold the contract-lane environment for a whole test body.

    The engine reads ``MNEMOSYNE_EMBEDDINGS_OFF`` on every call (not just at
    init), so it must stay set while tools run: it keeps recall on the keyword
    path, fast and network-independent. ``MNEMOSYNE_DATA_DIR`` and
    ``HERMES_HOME`` point at the throwaway dir so diagnostics and pending
    writes never touch the real home directory.
    """
    keys = ("MNEMOSYNE_DATA_DIR", "MNEMOSYNE_EMBEDDINGS_OFF", "HERMES_HOME")
    saved = {key: os.environ.get(key) for key in keys}
    os.environ["MNEMOSYNE_DATA_DIR"] = os.path.join(tmp, "_engine_data")
    os.environ["MNEMOSYNE_EMBEDDINGS_OFF"] = "1"
    os.environ["HERMES_HOME"] = tmp
    connections = []
    real_connect = sqlite3.connect

    def tracked_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        connections.append((conn, threading.get_ident()))
        return conn

    try:
        with patch.object(sqlite3, "connect", side_effect=tracked_connect):
            yield
    finally:
        # Engine connections are thread-local; close them before Windows
        # attempts to remove the temporary database directory.
        for conn, owner_thread in connections:
            if owner_thread == threading.get_ident():
                conn.close()
        for name in ("mnemosyne.core.beam", "mnemosyne.core.memory"):
            module = sys.modules.get(name)
            local = getattr(module, "_thread_local", None)
            if local is not None:
                local.conn = None
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextlib.contextmanager
def _stub_hermes_constants():
    """Provide the ``hermes_constants.get_hermes_home`` helper without Hermes.

    The strict CI jobs install only the provider, the engine and pytest, so
    the ``hermes_constants`` package (shipped with hermes-agent) is absent and
    ``mnemosyne_apply_pending`` would fail with ``No module named
    'hermes_constants'``. The stub answers from ``HERMES_HOME`` (which
    ``_contract_env`` points at the throwaway dir), keeping the lane hermetic.
    Restores any pre-existing module afterwards so pytest siblings are
    unaffected.
    """
    import types

    mod = types.ModuleType("hermes_constants")

    def get_hermes_home():
        return pathlib.Path(os.environ.get("HERMES_HOME", ""))

    mod.get_hermes_home = get_hermes_home
    saved = sys.modules.get("hermes_constants")
    sys.modules["hermes_constants"] = mod
    try:
        yield
    finally:
        if saved is None:
            sys.modules.pop("hermes_constants", None)
        else:
            sys.modules["hermes_constants"] = saved


def _init_contract_provider(tmp, session_id="contract_primary", *, stub_audit=True, **kwargs):
    """Build a real engine-backed provider with the full tool surface open.

    Mirrors the ``_init`` pattern from tests/test_provider_db_path.py (stubbed
    audit log) but does NOT patch ``_get_beam_class``: the real BeamMemory is
    constructed. ``_read_config_key`` is overridden for the provider's
    lifetime so ``tools`` keeps resolving to ``["*"]`` — ``has_tool`` re-reads
    it on every call, so removing the override after init would silently close
    the surface back to the four core tools. Every other key falls through to
    the real implementation. The shared surface is pointed inside the
    throwaway dir so no state persists in the checkout. Environment
    (``MNEMOSYNE_DATA_DIR``, ``MNEMOSYNE_EMBEDDINGS_OFF``, ``HERMES_HOME``) is
    owned by ``_contract_env``, which must wrap the whole test body.
    """
    BeamMemory = _require_engine()
    assert BeamMemory is not None, "engine guard must have failed first"
    provider = provider_mod.MnemosyneMemoryProvider()
    if stub_audit:
        provider.__dict__["_init_audit_log"] = lambda: None
    real_read_config = provider._read_config_key

    def _open_all_tools(key):
        if key == "tools":
            return ["*"]
        return real_read_config(key)

    provider.__dict__["_read_config_key"] = _open_all_tools
    try:
        init_kwargs = {
            "agent_context": "primary",
            "shared_surface_path": os.path.join(tmp, "shared", "mnemosyne.db"),
            **kwargs,
        }
        provider.initialize(session_id=session_id, hermes_home=str(tmp), **init_kwargs)
    finally:
        if stub_audit:
            provider.__dict__.pop("_init_audit_log", None)
    assert provider._beam is not None, (
        f"provider failed to initialize against the real engine: {provider._init_error!r}"
    )
    # Full surface must actually be open, otherwise Check B cannot cover it.
    assert provider.has_tool("mnemosyne_remember"), "core tool missing after init"
    assert provider.has_tool("mnemosyne_sync_status"), (
        "full surface not open: _read_config_key override did not yield ['*']"
    )
    return provider


def _call(provider, tool_name, args):
    """Call through the public entry point so the P19 lock applies."""
    assert provider.has_tool(tool_name), f"tool not exposed: {tool_name}"
    raw = provider.handle_tool_call(tool_name, dict(args))
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise AssertionError(f"{tool_name} returned non-JSON: {raw[:300]!r}") from None
    assert isinstance(payload, dict), f"{tool_name} returned non-object JSON: {raw[:300]!r}"
    return payload


def _assert_answered(tool_name, payload, raw_hint=""):
    """Every tool must answer without the hollow-provider or crash shapes."""
    status = payload.get("status")
    assert status != "memory_unavailable", (
        f"{tool_name} returned memory_unavailable (hollow provider): {payload} {raw_hint}"
    )
    err = payload.get("error", "")
    assert "Mnemosyne unavailable" not in str(err), (
        f"{tool_name} returned an unavailable error: {payload}"
    )
    assert "Mnemosyne tool" not in str(err) or "failed" not in str(err), (
        f"{tool_name} raised an unhandled exception through the dispatcher: {payload}"
    )


def _remember_id(provider, content, scope="session", **extra):
    payload = _call(provider, "mnemosyne_remember", {"content": content, "scope": scope, **extra})
    _assert_answered("mnemosyne_remember", payload)
    assert payload.get("status") == "stored", f"remember failed: {payload}"
    memory_id = payload.get("memory_id")
    assert memory_id, f"remember returned no id: {payload}"
    return memory_id


# ---------------------------------------------------------------------------
# Check A — engine API surface (static, no hand-maintained list)
# ---------------------------------------------------------------------------


def _provider_beam_attrs():
    """Every self._beam.<attr> / self._surface_beam.<attr> in the snapshot."""
    package = PROVIDER_ROOT / "hermes_memory_provider" / "__init__.py"
    tree = ast.parse(package.read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        owner = node.value
        if (
            isinstance(owner, ast.Attribute)
            and isinstance(owner.value, ast.Name)
            and owner.value.id == "self"
            and owner.attr in ("_beam", "_surface_beam")
        ):
            found.add((owner.attr, node.attr))
    assert found, "AST scan found no self._beam attribute uses"
    return found


def test_engine_api_surface_matches_snapshot():
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        # Surface beam is lazy; force it so its attribute set is checkable.
        _call(provider, "mnemosyne_shared_remember", {"content": "surface probe"})
        assert provider._surface_beam is not None, "shared surface beam did not init"
        missing = []
        for owner, attr in sorted(_provider_beam_attrs()):
            target = provider._beam if owner == "_beam" else provider._surface_beam
            if not hasattr(target, attr):
                missing.append(f"{owner}.{attr}")
        assert not missing, (
            "provider uses engine attributes missing from this engine release "
            f"(pin bump or rename): {missing}. "
            "Re-run the contract audit before widening the pin."
        )


# ---------------------------------------------------------------------------
# Check B — every tool answers
# ---------------------------------------------------------------------------


def _check_b_args(provider, tmp, seed):
    """Minimal valid args for every name in ALL_TOOL_SCHEMAS.

    Prerequisites (seed memories, export file, persona row) are created with
    the real tools so the IDs are valid against the live engine. Callers must
    keep this table exactly in sync with ALL_TOOL_SCHEMAS: the coverage
    assertion below fails when a tool is added upstream and skipped here.
    """
    export_path = os.path.join(tmp, "contract-export.json")
    plotted = _call(provider, "mnemosyne_export", {"output_path": export_path})
    _assert_answered("mnemosyne_export(setup)", plotted)
    assert os.path.exists(export_path), f"setup export wrote nothing: {plotted}"

    def fresh(tag):
        return _remember_id(provider, f"contract check-B {tag}")

    shared_throwaway = _call(
        provider, "mnemosyne_shared_remember", {"content": "contract check-B shared"}
    )
    _assert_answered("mnemosyne_shared_remember(setup)", shared_throwaway)
    shared_throwaway_id = shared_throwaway["memory_id"]
    canonical_tag = "contract_b_tmp"
    _call(
        provider,
        "mnemosyne_remember_canonical",
        {"category": canonical_tag, "name": "probe", "body": "contract body"},
    )
    triple_subject = "contract_b_subject"
    _call(
        provider,
        "mnemosyne_triple_add",
        {
            "subject": triple_subject,
            "predicate": "contract_p",
            "object": "contract_b_object",
        },
    )
    persona_seed = fresh("persona source")
    promoted = _call(
        provider,
        "mnemosyne_persona_promote",
        {"memory_id": persona_seed, "tier": "working", "reason": "contract probe"},
    )
    _assert_answered("mnemosyne_persona_promote(setup)", promoted)
    persona_id = promoted.get("persona_id")
    assert persona_id is not None, f"setup promote returned no persona: {promoted}"

    graph_seed_a = seed
    graph_seed_b = fresh("graph target")

    def _demote_args():
        mid = fresh("demote source")
        row = _call(
            provider,
            "mnemosyne_persona_promote",
            {"memory_id": mid, "tier": "working", "reason": "contract demote setup"},
        )
        return {"persona_id": row["persona_id"], "reason": "contract probe"}

    def _reinforce_args():
        mid = fresh("reinforce source")
        row = _call(
            provider,
            "mnemosyne_persona_promote",
            {"memory_id": mid, "tier": "working", "reason": "contract reinforce setup"},
        )
        return {"persona_id": row["persona_id"]}

    return {
        # Core memory CRUD.
        "mnemosyne_remember": {"content": "contract probe memory"},
        "mnemosyne_recall": {"query": "contract probe", "limit": 5},
        "mnemosyne_shared_remember": {"content": "contract shared answer"},
        "mnemosyne_shared_recall": {"query": "contract shared", "limit": 5},
        "mnemosyne_shared_forget": {"memory_id": shared_throwaway_id},
        "mnemosyne_shared_stats": {},
        # Sleep needs no LLM when dry-run: report only, no consolidation.
        "mnemosyne_sleep": {"dry_run": True},
        "mnemosyne_stats": {},
        "mnemosyne_invalidate": {"memory_id": fresh("invalidate target")},
        "mnemosyne_validate": {
            "memory_id": fresh("validate target"),
            "action": "attest",
        },
        "mnemosyne_get": {"memory_id": seed},
        "mnemosyne_triple_add": {
            "subject": "contract_b_s2",
            "predicate": "contract_p2",
            "object": "contract_b_o2",
        },
        "mnemosyne_triple_query": {"subject": triple_subject},
        "mnemosyne_triple_end": {
            "subject": triple_subject,
            "predicate": "contract_p",
        },
        "mnemosyne_remember_canonical": {
            "category": "contract_b",
            "name": "answer",
            "body": "contract canonical body",
        },
        "mnemosyne_recall_canonical": {"category": "contract_b", "name": "answer"},
        "mnemosyne_forget_canonical": {"category": canonical_tag, "name": "probe"},
        "mnemosyne_apply_pending": {"pending_ids": []},
        "mnemosyne_model_card": {"category": "contract_b"},
        # Diagnostic-only action: never mutates, never needs an LLM.
        "mnemosyne_model_refresh": {"action": "list"},
        "mnemosyne_scratchpad_write": {"content": "contract scratch"},
        "mnemosyne_scratchpad_read": {},
        "mnemosyne_scratchpad_clear": {},
        "mnemosyne_export": {"output_path": os.path.join(tmp, "contract-export-b.json")},
        "mnemosyne_update": {
            "memory_id": fresh("update target"),
            "content": "contract updated content",
        },
        "mnemosyne_forget": {"memory_id": fresh("forget target")},
        "mnemosyne_batch": {
            "operations": [{"action": "remember", "content": "contract batch probe"}],
            "dry_run": True,
        },
        # File round-trip: the setup export above is the import source, so no
        # external fixture is needed.
        "mnemosyne_import": {"input_path": export_path},
        "mnemosyne_diagnose": {},
        "mnemosyne_recall_diagnostics": {},
        "mnemosyne_task_progress": {"action": "list"},
        "mnemosyne_graph_query": {"seed_memory_id": graph_seed_a},
        "mnemosyne_graph_link": {
            "source_id": graph_seed_a,
            "target_id": graph_seed_b,
            "relationship": "related_to",
        },
        # Sync without a remote answers with the documented contract error;
        # status answers ok even unconfigured.
        "mnemosyne_sync_push": {},
        "mnemosyne_sync_pull": {},
        "mnemosyne_sync_status": {},
        "mnemosyne_persona_promote": {
            "memory_id": fresh("promote target"),
            "tier": "working",
            "reason": "contract probe",
        },
        "mnemosyne_persona_demote": _demote_args(),
        "mnemosyne_persona_list": {},
        "mnemosyne_persona_reinforce": _reinforce_args(),
        # Keep the setup persona row for the reinforce path above; the demote
        # and reinforce entries manage their own lifecycle rows.
        "_setup_persona_id": persona_id,
    }


def test_every_tool_answers():
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        seed = _remember_id(provider, "contract check-B seed memory")
        table = _check_b_args(provider, tmp, seed)
        table.pop("_setup_persona_id", None)

        expected = {schema["name"] for schema in provider_mod.ALL_TOOL_SCHEMAS}
        assert set(table) == expected, (
            "Check B table drifted from ALL_TOOL_SCHEMAS "
            f"(missing: {sorted(expected - set(table))}, "
            f"extra: {sorted(set(table) - expected)}). "
            "A new upstream tool must be added here, not skipped."
        )

        # Tools whose contract is "answer", even when the answer is the
        # documented unconfigured-remote error.
        json_only = {"mnemosyne_sync_push", "mnemosyne_sync_pull"}
        graph_unavailable_ok = provider._beam.episodic_graph is None

        for name in [schema["name"] for schema in provider_mod.ALL_TOOL_SCHEMAS]:
            payload = _call(provider, name, table[name])
            _assert_answered(name, payload)
            if name in json_only:
                continue
            if name == "mnemosyne_recall_diagnostics" and payload.get("status") == "disabled":
                continue
            if (
                graph_unavailable_ok
                and name in ("mnemosyne_graph_query", "mnemosyne_graph_link")
                and payload.get("error") == "Episodic graph not available"
            ):
                continue
            assert "error" not in payload, f"{name} returned an error: {payload}"
            assert payload.get("status") != "error", f"{name} returned status=error: {payload}"


# ---------------------------------------------------------------------------
# Check C — ID visibility matrix
# ---------------------------------------------------------------------------

# Known divergences: asserted strictly so they fail loudly when fixed (the fix
# then removes the entry instead of silently changing behaviour).
#
# 1. forget/episodic: the engine's forget_working is working-only, while get
#    falls back to episodic_memory. Found by the P20 investigation; whether to
#    patch deletion is a product decision, so the lane records it.
# 2. validate/episodic: mnemosyne_validate only looks in working_memory, while
#    get, update and invalidate fall back to episodic_memory. Found by the
#    first engine-backed run of this lane.
KNOWN_DIVERGENCES = {
    ("episodic", "forget"): (
        "engine forget_working deletes from working_memory only; "
        "mnemosyne_get resolves episodic rows"
    ),
    ("episodic", "validate"): (
        "mnemosyne_validate only queries working_memory; get, update and "
        "invalidate fall back to episodic_memory"
    ),
}

# Explicit per-cell expectations: True means the tool must resolve the ID.
# After P21 (validate honours the same session/global visibility as
# get/update/invalidate/forget), every private-bank tool agrees on found vs
# not_found except the two recorded episodic divergences above.
_MATRIX_TOOLS = [
    "mnemosyne_get",
    "mnemosyne_update",
    "mnemosyne_invalidate",
    "mnemosyne_validate",
    "mnemosyne_forget",
]
_EXPECTED = {}
for _tool in _MATRIX_TOOLS:
    _EXPECTED[("own", _tool)] = True
    _EXPECTED[("global-other", _tool)] = True
    _EXPECTED[("private-other", _tool)] = False
    _EXPECTED[("shared-surface", _tool)] = False
    _EXPECTED[("episodic", _tool)] = _tool in (
        "mnemosyne_get",
        "mnemosyne_update",
        "mnemosyne_invalidate",
    )
del _tool


def _other_session_id(provider, content, scope):
    """Remember a row as another session against the same DB file."""
    beam = provider._beam
    db_path = getattr(beam, "db_path", None)
    assert db_path, "real BeamMemory has no db_path"
    from mnemosyne.core.beam import BeamMemory

    other = BeamMemory(session_id="contract_other_session", db_path=db_path)
    try:
        return other.remember(content=content, scope=scope)
    finally:
        with contextlib.suppress(Exception):
            other.close()


def _consolidate_to_episodic(provider, memory_id):
    """Write one episodic row through the real engine and return its new ID.

    Engine consolidation is additive: ``consolidate_to_episodic`` writes a new
    episodic summary row (new ID) and leaves the working source row in place,
    so this never disturbs the working-visibility probes sharing the DB.
    """
    new_id = provider._beam.consolidate_to_episodic(
        summary=f"contract episodic summary for {memory_id}",
        source_wm_ids=[memory_id],
    )
    assert isinstance(new_id, str) and new_id, f"consolidate_to_episodic returned no id: {new_id!r}"
    row = provider._beam.conn.execute(
        "SELECT id FROM episodic_memory WHERE id = ?", (new_id,)
    ).fetchone()
    assert row is not None, f"consolidated episodic row {new_id} missing from episodic_memory"
    return new_id


def _is_found(tool_name, payload):
    """True when the tool resolved the ID (found), False when it missed."""
    if tool_name == "mnemosyne_get":
        return payload.get("status") == "ok"
    if tool_name == "mnemosyne_update":
        return payload.get("status") == "updated"
    if tool_name == "mnemosyne_invalidate":
        return payload.get("status") == "invalidated"
    if tool_name == "mnemosyne_validate":
        return str(payload.get("status", "")).startswith("validation_")
    if tool_name == "mnemosyne_forget":
        return payload.get("status") == "deleted"
    raise AssertionError(f"unexpected matrix tool: {tool_name}")


def test_id_visibility_matrix():
    if _require_engine() is None:
        return
    failures = []

    def _probe(provider, tool, memory_id):
        if tool == "mnemosyne_update":
            args = {"memory_id": memory_id, "content": "contract matrix edit"}
        elif tool == "mnemosyne_validate":
            args = {"memory_id": memory_id, "action": "attest"}
        else:
            args = {"memory_id": memory_id}
        payload = _call(provider, tool, args)
        _assert_answered(f"{tool}", payload)
        return payload

    def _build(provider, label, tool):
        # Fresh rows per probe: the matrix tests visibility while Check D
        # tests lifecycle, so no probe may destroy another probe's row.
        if label == "own":
            return _remember_id(provider, f"contract matrix own for {tool}")
        if label == "global-other":
            return _other_session_id(provider, f"contract matrix global for {tool}", "global")
        if label == "private-other":
            return _other_session_id(provider, f"contract matrix private for {tool}", "session")
        if label == "episodic":
            source = _remember_id(provider, f"contract matrix episodic for {tool}")
            return _consolidate_to_episodic(provider, source)
        # shared-surface: private-bank tools must all miss these rows.
        row = _call(
            provider,
            "mnemosyne_shared_remember",
            {"content": f"contract matrix shared for {tool}"},
        )
        return row["memory_id"]

    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        for label in ("own", "global-other", "private-other", "episodic", "shared-surface"):
            for tool in _MATRIX_TOOLS:
                memory_id = _build(provider, label, tool)
                payload = _probe(provider, tool, memory_id)
                found = _is_found(tool, payload)
                expect = _EXPECTED[(label, tool)]
                if found != expect:
                    reason = KNOWN_DIVERGENCES.get((label, tool.split("_", 1)[1]), "")
                    failures.append(
                        f"{tool} on {label}: expected "
                        f"{'found' if expect else 'not_found'} got {payload} {reason}"
                    )

    assert not failures, "ID visibility matrix diverged:\n  - " + "\n  - ".join(failures)


# ---------------------------------------------------------------------------
# Check D — write → read coherence
# ---------------------------------------------------------------------------


def test_write_read_coherence():
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        token = "coherence kraken-01 xyzzy"
        memory_id = _remember_id(provider, f"contract {token} original")

        got = _call(provider, "mnemosyne_get", {"memory_id": memory_id})
        assert got.get("status") == "ok", f"get missed a fresh remember: {got}"
        assert token in got["memory"].get("content", ""), got["memory"]

        recalled = _call(provider, "mnemosyne_recall", {"query": token, "limit": 10})
        _assert_answered("mnemosyne_recall(coherence)", recalled)
        ids = [r.get("id") for r in recalled.get("results", [])]
        assert memory_id in ids, f"recall did not return the remembered row (ids={ids}): {recalled}"

        updated = _call(
            provider,
            "mnemosyne_update",
            {"memory_id": memory_id, "content": f"contract {token} edited"},
        )
        _assert_answered("mnemosyne_update(coherence)", updated)
        assert updated.get("status") == "updated", updated
        got = _call(provider, "mnemosyne_get", {"memory_id": memory_id})
        assert got.get("status") == "ok" and "edited" in got["memory"].get("content", ""), got
        recalled = _call(provider, "mnemosyne_recall", {"query": token, "limit": 10})
        ids = [r.get("id") for r in recalled.get("results", [])]
        assert memory_id in ids, f"recall lost the row after update (ids={ids}): {recalled}"

        invalidated = _call(provider, "mnemosyne_invalidate", {"memory_id": memory_id})
        _assert_answered("mnemosyne_invalidate(coherence)", invalidated)
        assert invalidated.get("status") == "invalidated", invalidated
        # Invalidate is expiry, not deletion: the row still exists for get
        # but must drop out of recall results.
        got = _call(provider, "mnemosyne_get", {"memory_id": memory_id})
        assert got.get("status") == "ok", f"get lost an invalidated (not forgotten) row: {got}"
        recalled = _call(provider, "mnemosyne_recall", {"query": token, "limit": 10})
        ids = [r.get("id") for r in recalled.get("results", [])]
        assert memory_id not in ids, f"recall still returns an invalidated row: {recalled}"

        forgotten = _call(provider, "mnemosyne_forget", {"memory_id": memory_id})
        _assert_answered("mnemosyne_forget(coherence)", forgotten)
        assert forgotten.get("status") == "deleted", forgotten
        got = _call(provider, "mnemosyne_get", {"memory_id": memory_id})
        assert got.get("status") == "not_found", f"get still resolves a forgotten row: {got}"
        recalled = _call(provider, "mnemosyne_recall", {"query": token, "limit": 10})
        ids = [r.get("id") for r in recalled.get("results", [])]
        assert memory_id not in ids, f"recall still returns a forgotten row: {recalled}"


def test_agent_acceptance_across_sessions_abstention_and_provenance():
    """Exercise user-visible memory guarantees through fresh provider sessions.

    These acceptance checks use an isolated store and the public provider
    handlers. They cover durable retrieval, explicit unknown-ID abstention,
    temporal expiry and supersession, provenance separation, and two-hop graph
    traversal over explicitly linked synthetic memories. They do not test
    automatic graph extraction from prose or LLM-generated answers.
    """
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        first = _init_contract_provider(tmp, session_id="acceptance_capture")
        token = "acceptance probe cedar-731"
        memory_id = _remember_id(
            first,
            f"The deployment rollback phrase is {token}.",
            scope="global",
            veracity="stated",
        )

        # A different session must retrieve the exact durable value.
        second = _init_contract_provider(tmp, session_id="acceptance_fresh_session")
        recalled = _call(
            second,
            "mnemosyne_recall",
            {"query": token, "limit": 10, "vec_weight": 0, "fts_weight": 1, "importance_weight": 0},
        )
        _assert_answered("mnemosyne_recall(fresh-session)", recalled)
        match = next(
            (row for row in recalled.get("results", []) if row.get("id") == memory_id), None
        )
        assert match is not None, f"fresh session missed globally stored memory: {recalled}"
        assert token in match.get("content", ""), (
            f"fresh session did not return stored value: {match}"
        )
        assert match.get("veracity") == "stated", f"stored provenance label was lost: {match}"

        # The opt-in identifier guard must refuse a topical neighbour whose
        # subject identifier has never appeared in any candidate.
        with patch.dict(os.environ, {"MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS": "1"}):
            fabricated = _call(
                second,
                "mnemosyne_recall",
                {
                    "query": "deployment rollback Neverheardasset7",
                    "limit": 10,
                    "vec_weight": 0,
                    "fts_weight": 1,
                    "importance_weight": 0,
                },
            )
        _assert_answered("mnemosyne_recall(unknown-identifier)", fabricated)
        assert fabricated.get("results") == [], (
            f"unknown identifier recall returned topical neighbors as an answer: {fabricated}"
        )

        # Expiry is evaluated as of a fixed future query time, so this stays
        # deterministic even if the suite runs years later.
        with patch.dict(os.environ, {"MNEMOSYNE_CAPTURE_TEMPORAL": "1"}):
            expired_id = _remember_id(
                first,
                "The legacy build runner is OldRunner until 2020-01-01.",
                scope="global",
            )
            current_id = _remember_id(
                first,
                "The current legacy build runner is NewRunner.",
                scope="global",
            )
            expired = _call(
                second,
                "mnemosyne_recall",
                {
                    "query": "current legacy build runner",
                    "query_time": "2026-11-15T00:00:00",
                    "limit": 10,
                    "vec_weight": 0,
                    "fts_weight": 1,
                    "importance_weight": 0,
                },
            )
        _assert_answered("mnemosyne_recall(expiry)", expired)
        current_rows = {row.get("id"): row for row in expired.get("results", [])}
        assert expired_id not in current_rows, f"expired memory was returned as current: {expired}"
        assert current_id in current_rows, f"current memory was not returned: {expired}"
        assert "NewRunner" in current_rows[current_id].get("content", ""), current_rows[current_id]
        expiry = first._beam.conn.execute(
            "SELECT valid_until FROM working_memory WHERE id = ?", (expired_id,)
        ).fetchone()
        assert expiry and expiry["valid_until"], "explicit end date was not captured"

        old_fact = _call(
            first,
            "mnemosyne_triple_add",
            {
                "subject": "synthetic build runner",
                "predicate": "name",
                "object": "OldRunner",
                "valid_from": "2020-01-01",
                "source": "stated",
            },
        )
        _assert_answered("mnemosyne_triple_add(old)", old_fact)
        assert old_fact.get("status") == "stored", old_fact
        new_fact = _call(
            first,
            "mnemosyne_triple_add",
            {
                "subject": "synthetic build runner",
                "predicate": "name",
                "object": "NewRunner",
                "valid_from": "2025-01-01",
                "source": "tool",
            },
        )
        _assert_answered("mnemosyne_triple_add(new)", new_fact)
        assert new_fact.get("status") == "stored", new_fact
        current_fact = _call(
            second,
            "mnemosyne_triple_query",
            {"subject": "synthetic build runner", "predicate": "name", "as_of": "2026-11-15"},
        )
        historical_fact = _call(
            second,
            "mnemosyne_triple_query",
            {"subject": "synthetic build runner", "predicate": "name", "as_of": "2022-01-01"},
        )
        current_objects = {row.get("object") for row in current_fact.get("results", [])}
        historical_objects = {row.get("object") for row in historical_fact.get("results", [])}
        assert current_objects == {"NewRunner"}, current_fact
        assert historical_objects == {"OldRunner"}, historical_fact

        # A tool-observed conflicting value keeps its own provenance rather
        # than overwriting the user's stated row or inheriting its label.
        tool_id = _remember_id(
            first,
            "The deployment rollback phrase was tool-observed as spruce-842.",
            scope="global",
            source="deployment-inspection",
            veracity="tool",
        )
        stated_row = first._beam.get(memory_id)
        tool_row = first._beam.get(tool_id)
        assert stated_row.get("veracity") == "stated", stated_row
        assert tool_row.get("veracity") == "tool", tool_row

        provenance_recall = _call(
            second,
            "mnemosyne_recall",
            {
                "query": "deployment rollback phrase",
                "limit": 10,
                "vec_weight": 0,
                "fts_weight": 1,
                "importance_weight": 0,
            },
        )
        provenance_by_id = {
            row.get("id"): row.get("veracity") for row in provenance_recall.get("results", [])
        }
        assert provenance_by_id.get(memory_id) == "stated", provenance_recall
        assert provenance_by_id.get(tool_id) == "tool", provenance_recall

        # Graph edges are explicit inputs. This tests two-hop traversal, not
        # automatic extraction of relationships from prose.
        alice_id = _remember_id(first, "Alice manages Bob.", scope="global")
        bob_id = _remember_id(first, "Bob manages Project Orion.", scope="global")
        owner_id = _remember_id(first, "Project Orion is owned by Lin.", scope="global")
        for source_id, target_id, relationship in (
            (alice_id, bob_id, "manages"),
            (bob_id, owner_id, "owns"),
        ):
            linked = _call(
                first,
                "mnemosyne_graph_link",
                {
                    "source_id": source_id,
                    "target_id": target_id,
                    "relationship": relationship,
                },
            )
            _assert_answered("mnemosyne_graph_link", linked)
            assert linked.get("status") == "linked", linked

        related = _call(
            second,
            "mnemosyne_graph_query",
            {"seed_memory_id": alice_id, "max_hops": 2},
        )
        _assert_answered("mnemosyne_graph_query", related)
        reached = {row.get("memory_id") for row in related.get("results", [])}
        assert bob_id in reached and owner_id in reached, related
        first.shutdown()
        second.shutdown()


# LOCAL PATCH: P76-P78 recall trust on the provider surface.
@contextlib.contextmanager
def _recall_guard_env(**values):
    """Pin the three engine recall/capture guards for one scenario.

    The guards default on, so a value exported in the caller's shell would
    otherwise change which arm a scenario exercises.
    """
    keys = (
        "MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS",
        "MNEMOSYNE_CAPTURE_TEMPORAL",
        "MNEMOSYNE_RECALL_CORRECTION_PRIORITY",
    )
    saved = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ.pop(key, None)
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_recall_trust_guards_end_to_end():
    """Default-on trust guards, their opt-outs and their controls, end to end."""
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp, session_id="trust_surface")
        with _recall_guard_env():
            # P76: an expired or superseded identity row is not injected.
            current = _remember_id(
                provider, "The current nickname is trustZephyr.", source="identity"
            )
            _remember_id(
                provider,
                "The historical nickname is historicalZephyr.",
                source="identity",
                valid_until="2018-02-01",
            )
            replaced = _remember_id(
                provider, "The replaced nickname is replacedZephyr.", source="identity"
            )
            beam = provider._beam
            beam.conn.execute(
                "UPDATE working_memory SET superseded_by = ? WHERE id = ?",
                (current, replaced),
            )
            beam.conn.commit()
            identity = [row["content"] for row in provider._identity_fichas()]
            assert identity == ["The current nickname is trustZephyr."], identity
            context = provider.prefetch("hello there", session_id="trust_surface")
            assert "trustZephyr" in context, context
            assert "historicalZephyr" not in context, context
            assert "replacedZephyr" not in context, context

            # P76/P66: an explicit end date expires on the default path; an
            # explicit valid_until wins; dates in plain prose are not captured.
            expired = _remember_id(
                provider, "The legacy build runner is OldRunner until 2020-01-01."
            )
            stored = beam.conn.execute(
                "SELECT valid_until FROM working_memory WHERE id = ?", (expired,)
            ).fetchone()[0]
            assert stored == "2020-01-01T00:00:00", stored
            explicit = _remember_id(
                provider,
                "The widget cache is OldCache until 2020-01-01.",
                valid_until="2099-01-01",
            )
            assert (
                beam.conn.execute(
                    "SELECT valid_until FROM working_memory WHERE id = ?", (explicit,)
                ).fetchone()[0]
                == "2099-01-01"
            )
            prose = _remember_id(provider, "The 2024-06-01 rollback is documented in the runbook.")
            assert (
                beam.conn.execute(
                    "SELECT valid_until FROM working_memory WHERE id = ?", (prose,)
                ).fetchone()[0]
                is None
            )

            # Identifier guard: partial ID, ordinary words and control queries.
            copper = _remember_id(
                provider, "The copper120 backup uses incremental snapshots.", scope="global"
            )
            _remember_id(provider, "The API surface is documented in the runbook.", scope="global")
            partial = _call(provider, "mnemosyne_recall", {"query": "copper12 backup", "limit": 5})
            _assert_answered("mnemosyne_recall(partial-id)", partial)
            assert partial.get("results") == [], partial
            full = _call(provider, "mnemosyne_recall", {"query": "copper120 backup", "limit": 5})
            assert copper in {r.get("id") for r in full.get("results", [])}, full
            ordinary = _call(
                provider,
                "mnemosyne_recall",
                {"query": "api surface", "limit": 5},
            )
            assert ordinary.get("results"), ordinary
            dated = _call(
                provider,
                "mnemosyne_recall",
                {"query": "copper120 backup 2026-04-05", "limit": 5},
            )
            assert dated.get("results"), dated

            # Newest correction ranks first on top of the engine's order.
            base = _remember_id(
                provider, "The amber731 deployment database is MySQL.", scope="global"
            )
            first = _remember_id(
                provider,
                "Correction: the amber731 deployment database is SQLite.",
                scope="global",
            )
            second = _remember_id(
                provider,
                "Correction: the amber731 deployment database is MariaDB.",
                scope="global",
            )
            ranked = _call(
                provider,
                "mnemosyne_recall",
                {"query": "amber731 deployment database", "limit": 5},
            )
            ranked_ids = [r.get("id") for r in ranked.get("results", [])]
            assert ranked_ids[:3] == [second, first, base], ranked
            # History stays retrievable when the query asks for the old value.
            historical = _call(
                provider,
                "mnemosyne_recall",
                {"query": "which database did amber731 use previously", "limit": 5},
            )
            assert {base, first, second} <= {r.get("id") for r in historical.get("results", [])}, (
                historical
            )
            context = provider.prefetch("amber731 deployment database", session_id="trust_surface")
            assert context.index("MariaDB") < context.index("SQLite"), context

        # Explicit opt-outs restore the unguarded behavior.
        with _recall_guard_env(MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS="0"):
            opt_out = _call(provider, "mnemosyne_recall", {"query": "copper12 backup", "limit": 5})
            assert opt_out.get("results"), opt_out
        with _recall_guard_env(MNEMOSYNE_RECALL_CORRECTION_PRIORITY="0"):
            plain = _call(
                provider,
                "mnemosyne_recall",
                {"query": "amber731 deployment database", "limit": 5},
            )
            assert {base, first, second} <= {r.get("id") for r in plain.get("results", [])}, plain

        # Provider capture prepends [USER]; the captured base statement must
        # still join its correction group.
        with _recall_guard_env():
            captured = _init_contract_provider(tmp, session_id="trust_capture")
            captured._sync_roles = {"user", "assistant"}
            captured.sync_turn("The quartz418 shell is nushell.", "")
            captured.sync_turn("Correction: the quartz418 shell is bash.", "")
            captured.sync_turn("Correction: the quartz418 shell is zsh.", "")
            recalled = _call(
                captured,
                "mnemosyne_recall",
                {"query": "quartz418 shell", "limit": 5},
            )
            contents = [str(row.get("content") or "") for row in recalled.get("results", [])]
            positions = {
                word: next(i for i, content in enumerate(contents) if word in content)
                for word in ("zsh", "bash", "nushell")
            }
            assert positions["zsh"] < positions["bash"] < positions["nushell"], contents

        # P77: the recent-session fallback cannot refill an abstained recall.
        recent = _init_contract_provider(tmp, session_id="trust_recent")
        recent._sync_roles = {"user", "assistant"}
        with _recall_guard_env():
            recent.sync_turn(
                "I might change the coffee machine at some point.",
                "Noted the coffee machine.",
            )
            fabricated = recent.prefetch(
                "how do they take coffee for perrin3ce6?", session_id="trust_recent"
            )
            assert "coffee machine" not in fabricated, fabricated
            ordinary = recent.prefetch("how do they take coffee?", session_id="trust_recent")
            assert "coffee machine" in ordinary, ordinary
        with _recall_guard_env(MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS="0"):
            opt_out = recent.prefetch(
                "how do they take coffee for perrin3ce6?", session_id="trust_recent"
            )
            assert "coffee machine" in opt_out, opt_out


def test_sync_turn_failure_rolls_back_and_retry_commits_all_roles():
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        provider = _init_contract_provider(tmp, session_id="sync_turn_atomic")
        provider._sync_roles = {"user", "assistant"}
        user_text = "atomic turn rollback user cinder-42"
        assistant_text = "atomic turn rollback assistant cinder-42"
        beam = provider._beam
        remember = beam.remember
        calls = 0

        def fail_on_second_role(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("injected second-role failure")
            return remember(**kwargs)

        beam.remember = fail_on_second_role
        provider.sync_turn(user_text, assistant_text)
        rows = beam.conn.execute(
            "SELECT content FROM working_memory WHERE content IN (?, ?)",
            (f"[USER] {user_text}", f"[ASSISTANT] {assistant_text}"),
        ).fetchall()
        assert rows == [], "the first role survived a later role failure"
        assert provider._sync_turn_diagnostics()["failed"] == 1

        beam.remember = remember
        provider.sync_turn(user_text, assistant_text)
        rows = {
            row[0]
            for row in beam.conn.execute(
                "SELECT content FROM working_memory WHERE content IN (?, ?)",
                (f"[USER] {user_text}", f"[ASSISTANT] {assistant_text}"),
            )
        }
        assert rows == {f"[USER] {user_text}", f"[ASSISTANT] {assistant_text}"}
        assert provider._sync_turn_diagnostics()["completed"] == 1


def test_concurrent_sync_turns_are_serialized_as_complete_transactions():
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        provider = _init_contract_provider(tmp, session_id="sync_turn_concurrency")
        provider._sync_roles = {"user", "assistant"}
        beam = provider._beam
        remember = beam.remember
        first_entered = threading.Event()
        release_first = threading.Event()
        user_texts = (
            "atomic concurrent first user jade-17",
            "atomic concurrent second user jade-17",
        )
        assistant_texts = (
            "atomic concurrent first assistant jade-17",
            "atomic concurrent second assistant jade-17",
        )

        def block_first_user(**kwargs):
            if kwargs["content"] == f"[USER] {user_texts[0]}":
                first_entered.set()
                assert release_first.wait(5)
            return remember(**kwargs)

        beam.remember = block_first_user
        failures = []

        def sync(index):
            try:
                provider.sync_turn(user_texts[index], assistant_texts[index])
            except BaseException as exc:
                failures.append(exc)

        first = threading.Thread(target=sync, args=(0,))
        second = threading.Thread(target=sync, args=(1,))
        first.start()
        assert first_entered.wait(5)
        second.start()
        release_first.set()
        first.join(10)
        second.join(10)
        assert not first.is_alive() and not second.is_alive()
        assert failures == []

        expected = {
            f"[USER] {user_texts[0]}",
            f"[ASSISTANT] {assistant_texts[0]}",
            f"[USER] {user_texts[1]}",
            f"[ASSISTANT] {assistant_texts[1]}",
        }
        actual = {
            row[0]
            for row in beam.conn.execute(
                "SELECT content FROM working_memory WHERE content IN (?, ?, ?, ?)",
                tuple(expected),
            )
        }
        assert actual == expected
        diagnostics = provider._sync_turn_diagnostics()
        assert diagnostics["completed"] == 2
        assert diagnostics["failed"] == 0


def test_concurrent_canonical_writers_preserve_slot_history():
    if _require_engine() is None:
        return
    from mnemosyne.core.canonical import CanonicalStore

    with tempfile.TemporaryDirectory(prefix="canonical-writer-concurrency-") as tmp:
        db_path = pathlib.Path(tmp) / "canonical.db"
        start = threading.Barrier(2)
        failures = []

        def write(label):
            store = CanonicalStore(db_path=db_path)
            try:
                for version in range(100):
                    start.wait(timeout=5)
                    store.remember(
                        "contract-owner",
                        "preference",
                        "response-style",
                        f"{label}-{version}",
                    )
            except BaseException as exc:
                failures.append(exc)
            finally:
                store.conn.close()

        writers = [threading.Thread(target=write, args=(label,)) for label in ("first", "second")]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join(timeout=20)

        assert all(not writer.is_alive() for writer in writers)
        assert failures == []
        # A `with sqlite3.connect(...)` block commits but does not close, and a
        # connection still open when TemporaryDirectory exits makes Windows
        # refuse to delete the file (WinError 32). Close it explicitly.
        conn = sqlite3.connect(db_path)
        try:
            total, current = conn.execute(
                "SELECT COUNT(*), SUM(valid_until IS NULL) FROM canonical_facts"
            ).fetchone()
            versions = [
                row[0]
                for row in conn.execute("SELECT version FROM canonical_facts ORDER BY version")
            ]
        finally:
            conn.close()

        assert total == 200
        assert current == 1
        assert versions == list(range(1, 201))


def test_engine_global_update_and_bind_order():
    """Exercise BEAM itself: P20 cannot hide an engine update failure."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        from mnemosyne.core import beam as beam_mod

        with patch.object(beam_mod, "_cross_session_enabled", return_value=False):
            writer = BeamMemory(session_id="writer", db_path=os.path.join(tmp, "probe.db"))
            target = writer.remember("oldtoken global target", scope="global")
            private = writer.remember("private target", scope="session")
            # A reversed ID/session bind would update this decoy instead.
            writer.conn.execute(
                "UPDATE working_memory SET id = ?, session_id = ? WHERE id = ?",
                ("reader", target, private),
            )
            writer.conn.commit()
            reader = BeamMemory(session_id="reader", db_path=writer.db_path)
            assert reader.get(target) is not None
            for fields in (
                {"content": "newtoken global target"},
                {"importance": 0.91},
                {"content": "finaltoken global target", "importance": 0.83},
            ):
                assert reader.update_working(target, **fields), (
                    "get found global ID, update missed it"
                )
                got = reader.get(target)
                for key, value in fields.items():
                    assert got[key] == value
            decoy = reader.conn.execute(
                "SELECT content FROM working_memory WHERE id = 'reader'"
            ).fetchone()
            assert decoy[0] == "private target", "misordered binds changed the decoy"
            assert not reader.update_working("reader", content="denied")
            assert not reader.update_working("missing", content="missing")
            assert not reader.update_working(target)
            assert reader.conn.execute("SELECT COUNT(*) FROM working_memory").fetchone()[0] == 2
            recalled = reader.recall("finaltoken", top_k=10)
            assert any(row["id"] == target and "finaltoken" in row["content"] for row in recalled)


def test_engine_mcp_update_reports_beam_success():
    """The actual MCP handler must report BEAM edits even without a legacy row."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        from mnemosyne import mcp_tools
        from mnemosyne.core import beam as beam_mod
        from mnemosyne.core.memory import Mnemosyne

        with patch.object(beam_mod, "_cross_session_enabled", return_value=False):
            caller = Mnemosyne(session_id="reader", db_path=os.path.join(tmp, "mcp.db"))
            writer = BeamMemory(session_id="writer", db_path=caller.db_path)
            target = writer.remember("mcpglobal old content", scope="global")
            private = writer.remember("private mcp content", scope="session")
            events = []
            with (
                patch.object(mcp_tools, "_create_instance", return_value=caller),
                patch.object(caller, "_emit_wrapper", side_effect=lambda *a, **k: events.append(a)),
            ):
                result = mcp_tools._handle_update(
                    {"memory_id": target, "content": "mcpglobal edited"}
                )
                assert result["status"] == "updated", result
                assert caller.beam.get(target)["content"] == "mcpglobal edited"
                assert caller.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
                assert len(events) == 1
                denied = mcp_tools._handle_update({"memory_id": private, "content": "denied"})
                assert denied["status"] == "not_found", denied
                assert len(events) == 1, "failed update emitted a success event"
                # Legacy content alone must not bypass BEAM visibility.
                caller.conn.execute(
                    "INSERT INTO memories (id, content, session_id) VALUES (?, ?, ?)",
                    (private, "legacy private", "reader"),
                )
                caller.conn.commit()
                assert not caller.update(private, content="denied again")
                assert (
                    caller.conn.execute(
                        "SELECT content FROM memories WHERE id = ?", (private,)
                    ).fetchone()[0]
                    == "legacy private"
                )
                assert len(events) == 1
                caller.conn.execute(
                    "INSERT INTO memories (id, content, session_id) VALUES (?, ?, ?)",
                    (target, "legacy old", "writer"),
                )
                caller.conn.commit()
                assert caller.update(target, content="mcpglobal mirrored")
                assert caller.conn.execute(
                    "SELECT content, session_id FROM memories WHERE id = ?", (target,)
                ).fetchone()[:] == ("mcpglobal mirrored", "writer")
                no_fields = mcp_tools._handle_update({"memory_id": target})
                assert no_fields.get("error") == "content or importance is required"
                # A mirror failure rolls back the BEAM edit as well.
                caller.conn.execute(
                    "CREATE TRIGGER reject_mirror BEFORE UPDATE ON memories "
                    "BEGIN SELECT RAISE(ABORT, 'mirror blocked'); END"
                )
                caller.conn.commit()
                try:
                    caller.update(target, content="must roll back")
                except sqlite3.IntegrityError:
                    pass
                else:
                    raise AssertionError("mirror failure was swallowed")
                assert caller.beam.get(target)["content"] == "mcpglobal mirrored"
                assert len(events) == 2, "rolled-back update emitted a success event"


def test_cross_session_id_tools_share_runtime_scope():
    """Both scope modes apply to BEAM ID tools and provider P20/P21."""
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        from mnemosyne.core import beam as beam_mod

        provider = _init_contract_provider(tmp)
        for enabled in (False, True):
            with patch.object(beam_mod, "_cross_session_enabled", return_value=enabled):
                for tool in _MATRIX_TOOLS:
                    target = _other_session_id(provider, f"toggle {enabled} {tool}", "session")
                    args = {"memory_id": target}
                    if tool == "mnemosyne_update":
                        args["content"] = "toggle edited"
                    if tool == "mnemosyne_validate":
                        args["action"] = "attest"
                    result = _call(provider, tool, args)
                    assert _is_found(tool, result) is enabled, (enabled, tool, result)
                # P20's episodic fallback must use the same toggle.
                target = _other_session_id(provider, f"episodic toggle {enabled}", "session")
                episodic = _consolidate_to_episodic(provider, target)
                provider._beam.conn.execute(
                    "UPDATE episodic_memory SET session_id = 'foreign', scope = 'session' WHERE id = ?",
                    (episodic,),
                )
                provider._beam.conn.commit()
                result = _call(
                    provider,
                    "mnemosyne_update",
                    {
                        "memory_id": episodic,
                        "content": "episodic toggle edited",
                    },
                )
                assert _is_found("mnemosyne_update", result) is enabled, result


def test_engine_scope_uses_one_runtime_snapshot():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        from mnemosyne.core import beam as beam_mod

        beam = BeamMemory(session_id="reader", db_path=os.path.join(tmp, "snapshot.db"))
        for operation in ("get", "update_working", "invalidate", "forget_working"):
            target = beam.remember(f"snapshot {operation}")
            with patch.object(
                beam_mod, "_cross_session_enabled", side_effect=[False, True]
            ) as toggle:
                kwargs = {"content": "snapshot edit"} if operation == "update_working" else {}
                assert getattr(beam, operation)(target, **kwargs)
                assert toggle.call_count == 1, f"{operation} sampled runtime more than once"


def test_provider_validate_actions_use_runtime_scope():
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        from mnemosyne.core import beam as beam_mod

        provider = _init_contract_provider(tmp)
        for enabled in (False, True):
            for action in ("attest", "update", "invalidate", "delete"):
                target = _other_session_id(provider, f"validate {enabled} {action}", "session")
                args = {"memory_id": target, "action": action, "new_content": "validation edit"}
                with patch.object(
                    beam_mod, "_cross_session_enabled", side_effect=[enabled, not enabled]
                ) as toggle:
                    result = _call(provider, "mnemosyne_validate", args)
                    assert _is_found("mnemosyne_validate", result) is enabled, result
                    assert toggle.call_count == 1
                row = provider._beam.conn.execute(
                    "SELECT content, valid_until, validation_count FROM working_memory WHERE id = ?",
                    (target,),
                ).fetchone()
                if not enabled:
                    assert row[0] == f"validate {enabled} {action}"
                    assert row[1] is None and not row[2]
                elif action == "delete":
                    assert row is None
                elif action == "update":
                    assert row[0] == "validation edit"


def test_engine_mcp_batch_update_preserves_outer_transaction():
    if _require_engine() is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        from mnemosyne import mcp_tools
        from mnemosyne.core.memory import Mnemosyne

        caller = Mnemosyne(session_id="reader", db_path=os.path.join(tmp, "batch.db"))
        target = caller.beam.remember("batch before")
        events = []
        with (
            patch.object(mcp_tools, "_create_instance", return_value=caller),
            patch.object(caller, "_emit_wrapper", side_effect=lambda *a, **k: events.append(a)),
        ):
            result = mcp_tools._handle_batch(
                {
                    "operations": [
                        {"action": "update", "memory_id": target, "content": "batch rollback"},
                        {"action": "forget", "memory_id": "missing"},
                    ]
                }
            )
            assert result["status"] == "error", result
            assert caller.beam.get(target)["content"] == "batch before"
            assert events == [], "rolled-back batch emitted wrapper events"


def test_engine_update_refreshes_vectors_and_cached_recall():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with (
        tempfile.TemporaryDirectory() as tmp,
        _contract_env(tmp),
        patch.dict(os.environ, {"MNEMOSYNE_ENHANCED_RECALL": "1"}),
    ):
        from mnemosyne.core import beam as beam_mod

        writer = BeamMemory(session_id="writer", db_path=os.path.join(tmp, "cache.db"))
        target = writer.remember("cachetoken before", scope="global")
        reader = BeamMemory(session_id="reader", db_path=writer.db_path)
        options = {
            "use_weibull": False,
            "use_mmr": False,
            "use_intent": False,
            "use_synonyms": False,
        }
        before = reader.recall_enhanced("cachetoken", top_k=10, **options)
        assert any(r["id"] == target and r["content"] == "cachetoken before" for r in before)
        # Prime and inspect the actual enhanced-recall cache before editing.
        cache = reader._query_cache
        cached_key = next(iter(cache._opaque))
        assert cache.get_opaque(cached_key) is not None
        with (
            patch.object(beam_mod._embeddings, "available", return_value=True),
            patch.object(beam_mod._embeddings, "embed", return_value=[[0.5] * 384]) as embed,
        ):
            assert reader.update_working(target, content="cachetoken edited")
            assert reader.update_working(target, importance=0.85)
            assert embed.call_count == 1
        assert cache.get_opaque(cached_key) is None, "content edit retained stale cached results"
        stored = reader.conn.execute(
            "SELECT embedding_json FROM memory_embeddings WHERE memory_id = ?", (target,)
        ).fetchone()
        assert stored is not None, "global content edit did not refresh the embedding"
        assert len(json.loads(stored[0])) == 384
        after = reader.recall_enhanced("cachetoken", top_k=10, **options)
        assert any(r["id"] == target and r["content"] == "cachetoken edited" for r in after)


def test_remember_dedup_stays_session_local():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        from mnemosyne.core import beam as beam_mod

        first = BeamMemory(session_id="first", db_path=os.path.join(tmp, "dedup.db"))
        second = BeamMemory(session_id="second", db_path=first.db_path)
        with patch.object(beam_mod, "_cross_session_enabled", return_value=True):
            original = first.remember("identical dedup content", scope="global", importance=0.6)
            assert first.remember("identical dedup content", importance=0.9) == original
            other = second.remember("identical dedup content", importance=0.7)
            assert other != original
            assert first.get(original)["importance"] == 0.9
            assert second.get(other)["importance"] == 0.7


def test_label_narrowing_keeps_the_newest_engine_correction():
    """A query that matches only the predecessor's label still answers rank 0.

    The engine ranks the correction first and publishes correction_group/rank;
    P48 narrowing must not drop it just because the correction's own canonical
    name does not contain the query. A history question publishes no correction
    metadata and keeps returning the superseded statement.
    """
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            _remember_id(
                provider,
                "The amber731 deployment database is SQLite.",
                metadata={"canonical_name": "amber731 deployment database"},
            )
            _remember_id(
                provider,
                "Correction: the amber731 deployment database is MariaDB.",
                metadata={"canonical_name": "MariaDB"},
            )
            current = _call(
                provider,
                "mnemosyne_recall",
                {"query": "amber731 deployment database", "limit": 10},
            )
            assert [row["content"] for row in current["results"]] == [
                "Correction: the amber731 deployment database is MariaDB."
            ], current
            history = _call(
                provider,
                "mnemosyne_recall",
                {"query": "what was the amber731 deployment database before", "limit": 10},
            )
            assert any("SQLite" in row["content"] for row in history["results"]), history
        finally:
            provider.shutdown()


_SYNTHETIC_TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
_NESTED_TOKEN = {
    "note": {"token": _SYNTHETIC_TOKEN},
    "items": ["safe", _SYNTHETIC_TOKEN],
    "count": 3,
}


def _working_row(provider, memory_id):
    return provider._beam.conn.execute(
        "SELECT content, metadata_json FROM working_memory WHERE id = ?", (memory_id,)
    ).fetchone()


def _current_canonical_body(provider, category, name):
    row = provider._beam.conn.execute(
        "SELECT body FROM canonical_facts WHERE category = ? AND name = ? AND valid_until IS NULL",
        (category, name),
    ).fetchone()
    return row[0] if row is not None else None


def test_storage_write_boundaries_redact_credentials():
    """remember metadata, update, batch update and scratchpad share one policy."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            remembered = _remember_id(
                provider, f"keep {_SYNTHETIC_TOKEN} me", metadata=_NESTED_TOKEN
            )
            content, metadata = _working_row(provider, remembered)
            assert _SYNTHETIC_TOKEN not in content
            assert _SYNTHETIC_TOKEN not in metadata
            assert json.loads(metadata)["count"] == 3, "non-string metadata was rewritten"

            target = _remember_id(provider, "benign row for update")
            _call(
                provider,
                "mnemosyne_update",
                {
                    "memory_id": target,
                    "content": f"edited {_SYNTHETIC_TOKEN} row",
                },
            )
            assert _SYNTHETIC_TOKEN not in _working_row(provider, target)[0]

            batched = _remember_id(provider, "benign row for batch update")
            _call(
                provider,
                "mnemosyne_batch",
                {
                    "operations": [
                        {
                            "action": "update",
                            "memory_id": batched,
                            "content": f"batch {_SYNTHETIC_TOKEN} edit",
                        }
                    ]
                },
            )
            assert _SYNTHETIC_TOKEN not in _working_row(provider, batched)[0]

            _call(
                provider,
                "mnemosyne_scratchpad_write",
                {
                    "content": f"scratch {_SYNTHETIC_TOKEN} pad",
                },
            )
            pad = provider._beam.conn.execute(
                "SELECT content FROM scratchpad ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()[0]
            assert _SYNTHETIC_TOKEN not in pad
        finally:
            provider.shutdown()


def test_canonical_and_task_progress_writes_redact_credentials():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            _call(
                provider,
                "mnemosyne_remember_canonical",
                {
                    "category": "identity",
                    "name": "probe",
                    "body": f"canonical {_SYNTHETIC_TOKEN} body",
                },
            )
            assert _SYNTHETIC_TOKEN not in _current_canonical_body(provider, "identity", "probe")

            _call(
                provider,
                "mnemosyne_task_progress",
                {
                    "action": "set",
                    "task": "probe-task",
                    "state": f"state {_SYNTHETIC_TOKEN}",
                    "metadata": {"token": _SYNTHETIC_TOKEN, "count": 2},
                },
            )
            body = _current_canonical_body(provider, "task:progress", "probe-task")
            assert _SYNTHETIC_TOKEN not in body
            assert '"count": 2' in body, "non-secret metadata was dropped"
        finally:
            provider.shutdown()


def test_pending_records_redact_credentials_before_staging():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            with patch.object(provider_mod, "_write_approval_enabled", return_value=True):
                staged = _call(
                    provider,
                    "mnemosyne_remember",
                    {
                        "content": f"pending {_SYNTHETIC_TOKEN} content",
                        "metadata": _NESTED_TOKEN,
                    },
                )
            record_path = pathlib.Path(tmp) / "pending" / "memory" / f"{staged['pending_id']}.json"
            assert _SYNTHETIC_TOKEN not in record_path.read_text()

            applied = _call(
                provider,
                "mnemosyne_apply_pending",
                {
                    "pending_ids": [staged["pending_id"]],
                },
            )
            memory_id = applied["applied"][0]["memory_id"]
            content, metadata = _working_row(provider, memory_id)
            assert _SYNTHETIC_TOKEN not in content
            assert _SYNTHETIC_TOKEN not in metadata
        finally:
            provider.shutdown()


def test_persona_and_validation_writes_redact_credentials():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            source = _remember_id(provider, "persona source content")
            _call(
                provider,
                "mnemosyne_persona_promote",
                {
                    "memory_id": source,
                    "tier": "long_term",
                    "reason": f"because {_SYNTHETIC_TOKEN}",
                },
            )
            reason = provider._beam.conn.execute(
                "SELECT promotion_reason FROM memoria_persona WHERE source_memory_id = ?",
                (source,),
            ).fetchone()[0]
            assert _SYNTHETIC_TOKEN not in reason

            target = _remember_id(provider, "benign row for validation")
            _call(
                provider,
                "mnemosyne_validate",
                {
                    "memory_id": target,
                    "action": "update",
                    "new_content": f"validated {_SYNTHETIC_TOKEN} content",
                    "note": f"note {_SYNTHETIC_TOKEN}",
                },
            )
            assert _SYNTHETIC_TOKEN not in _working_row(provider, target)[0]
            ring = provider._beam.conn.execute(
                "SELECT new_content, note FROM memory_validations "
                "WHERE memory_id = ? ORDER BY rowid DESC LIMIT 1",
                (target,),
            ).fetchone()
            assert _SYNTHETIC_TOKEN not in "".join(str(value) for value in ring)
        finally:
            provider.shutdown()


def test_redaction_leaves_benign_capture_untouched():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            benign = (
                "The deploy run id is run_20261115_mnemosyne_report_12345678 "
                "and the host is srv-copper12."
            )
            metadata = {
                "canonical_name": "deployment_target",
                "count": 3,
                "enabled": True,
                "nothing": None,
                "message_id": "550e8400-e29b-41d4-a716-446655440000",
            }
            memory_id = _remember_id(provider, benign, metadata=metadata)
            content, stored = _working_row(provider, memory_id)
            assert content == benign
            decoded = json.loads(stored)
            for key, value in metadata.items():
                assert decoded[key] == value, key
        finally:
            provider.shutdown()


# A realistic opaque platform id: a typed ULID. It is not a credential and
# must survive the capture policy (the old value was base64 of an English
# phrase, shape-identical to a secret, which locked in a bypass).
_OPAQUE_PLATFORM_ID = "msg_01J8ZQ4K3M7N9P2R5T8V1W6X0Y"
# Shape-identical to credentials no key name or structured id can exempt.
_AWS_SECRET_ACCESS_KEY = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
_BARE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
    ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
)


def test_capture_policy_preserves_opaque_identity_values():
    """Token-shaped metadata keeps opaque platform ids and labels.

    The policy is value-shaped: a single-token metadata value is identity
    data (source_ref.message_id, a canonical label), so the entropy heuristic
    does not replace it. Non-string values are untouched.
    """
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            metadata = {
                "source_ref": {"session_id": "sess-1", "message_id": _OPAQUE_PLATFORM_ID},
                "canonical_name": _OPAQUE_PLATFORM_ID,
                "aliases": [_OPAQUE_PLATFORM_ID],
                "count": 3,
                "enabled": True,
            }
            memory_id = _remember_id(provider, "capture identity probe", metadata=metadata)
            content, stored = _working_row(provider, memory_id)
            assert content == "capture identity probe"
            decoded = json.loads(stored)
            assert decoded["source_ref"]["message_id"] == _OPAQUE_PLATFORM_ID
            assert decoded["canonical_name"] == _OPAQUE_PLATFORM_ID
            assert decoded["aliases"] == [_OPAQUE_PLATFORM_ID]
            assert decoded["count"] == 3
            assert decoded["enabled"] is True
        finally:
            provider.shutdown()


def test_capture_policy_redacts_named_credentials_under_any_key():
    """A known token format is redacted whatever the field is called.

    The identity-shaped exemption is about the value, not the key: a credential
    under message_id, a labeled assignment in a single token, and an
    unlabeled high-entropy blob inside free text all still go.
    """
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            metadata = {
                "message_id": _SYNTHETIC_TOKEN,
                "assignment": f"api_key={_SYNTHETIC_TOKEN}",
                "note": f"the token was {_SYNTHETIC_TOKEN} here",
                "entropy_note": "the opaque blob is Ab3Kd9Lm2Np5Qr8St1Vw4Xy7Za0Bc6De here",
                "count": 3,
            }
            memory_id = _remember_id(provider, "capture credential probe", metadata=metadata)
            decoded = json.loads(_working_row(provider, memory_id)[1])
            assert _SYNTHETIC_TOKEN not in decoded["message_id"]
            assert _SYNTHETIC_TOKEN not in decoded["assignment"]
            assert _SYNTHETIC_TOKEN not in decoded["note"]
            assert "Ab3Kd9Lm2Np5Qr8St1Vw4Xy7Za0Bc6De" not in decoded["entropy_note"]
            assert decoded["count"] == 3
        finally:
            provider.shutdown()


def test_capture_policy_redacts_entropy_shaped_credentials():
    """AWS secret keys, bare JWTs and base64 blobs have no key-name signal."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            metadata = {
                "aws_secret_access_key": _AWS_SECRET_ACCESS_KEY,
                "jwt": _BARE_JWT,
                "opaque": "dGhpcy1pcy1hLXBsYXRmb3JtLW1lc3NhZ2UtaWQ",
                "message_id": _OPAQUE_PLATFORM_ID,
            }
            memory_id = _remember_id(provider, "entropy capture probe", metadata=metadata)
            decoded = json.loads(_working_row(provider, memory_id)[1])
            assert decoded["aws_secret_access_key"] == "[REDACTED]", decoded
            assert decoded["jwt"] == "[REDACTED]", decoded
            assert decoded["opaque"] == "[REDACTED]", decoded
            assert decoded["message_id"] == _OPAQUE_PLATFORM_ID, decoded
        finally:
            provider.shutdown()


def test_capture_policy_covers_whole_assignment_values_and_url_credentials():
    """A labeled assignment is redacted through the end of its value.

    The engine table truncated an unquoted value at eight characters, matched
    only the label for env names, and knew four URL schemes. A short value, a
    quoted value with spaces, an inline or export-prefixed label, and an
    https/mongodb+srv/empty-user redis URL all left part of the credential in
    the stored text.
    """
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    cases = {
        "DB_PASS=hunter2": "hunter2",
        "API_SECRET=verysecretvalue": "verysecretvalue",
        'password = "my secret pass"': "my secret pass",
        'password = "first line\nsecond line"': "second line",
        "export DB_PASS=hunter2": "hunter2",
        "note: DB_PASS=hunter2": "hunter2",
        "password=abcdefg": "abcdefg",
        "https://user:s3cr3tpassword@host": "s3cr3tpassword",
        "mongodb+srv://user:pass@host": "pass",
        "redis://:pass@host": "pass",
    }
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            for text, secret in cases.items():
                memory_id = _remember_id(provider, text)
                stored = _working_row(provider, memory_id)[0]
                assert secret not in stored, (text, stored)

            # A prose sentence and an ordinary URL carry no assignment or
            # userinfo, so they must survive byte for byte.
            for clean in (
                "https://example.com/path",
                "The password reset link is https://example.com/path",
            ):
                memory_id = _remember_id(provider, clean)
                assert _working_row(provider, memory_id)[0] == clean
        finally:
            provider.shutdown()


def test_metadata_credential_keys_are_redacted():
    """A credential in a dict key is persisted too, so it is redacted."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            memory_id = _remember_id(
                provider,
                "capture key probe",
                metadata={_SYNTHETIC_TOKEN: "value", "count": 3},
            )
            decoded = json.loads(_working_row(provider, memory_id)[1])
            assert "ghp_" not in json.dumps(decoded), decoded
            assert "value" in decoded.values(), decoded
            assert decoded["count"] == 3, decoded

            # The staged file and its replay are the same persistent path.
            with patch.object(provider_mod, "_write_approval_enabled", return_value=True):
                staged = _call(
                    provider,
                    "mnemosyne_remember",
                    {
                        "content": "staged key probe",
                        "metadata": {_SYNTHETIC_TOKEN: "staged-value"},
                    },
                )
            record_path = pathlib.Path(tmp) / "pending" / "memory" / f"{staged['pending_id']}.json"
            assert "ghp_" not in record_path.read_text(), record_path.read_text()
            applied = _call(
                provider, "mnemosyne_apply_pending", {"pending_ids": [staged["pending_id"]]}
            )
            replayed = applied["applied"][0]["memory_id"]
            replayed_metadata = json.loads(_working_row(provider, replayed)[1])
            assert "ghp_" not in json.dumps(replayed_metadata), replayed_metadata
            assert "staged-value" in replayed_metadata.values(), replayed_metadata
        finally:
            provider.shutdown()


def test_colliding_credential_metadata_keys_keep_every_entry():
    """Two distinct credential keys redact to one text; neither is dropped."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    second = _SYNTHETIC_TOKEN[:-1] + ("a" if _SYNTHETIC_TOKEN[-1] != "a" else "b")
    assert second != _SYNTHETIC_TOKEN
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            memory_id = _remember_id(
                provider,
                "capture colliding key probe",
                metadata={_SYNTHETIC_TOKEN: "first-value", second: "second-value"},
            )
            decoded = json.loads(_working_row(provider, memory_id)[1])
            entries = {key: value for key, value in decoded.items() if key.startswith("[REDACTED")}
            assert entries == {
                "[REDACTED]": "first-value",
                "[REDACTED_2]": "second-value",
            }, decoded
        finally:
            provider.shutdown()


def test_working_memory_source_is_redacted():
    """``source`` reaches working_memory, so a credential there is redacted."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            memory_id = _remember_id(provider, "source capture probe", source=_SYNTHETIC_TOKEN)
            source = provider._beam.conn.execute(
                "SELECT source FROM working_memory WHERE id = ?", (memory_id,)
            ).fetchone()[0]
            assert _SYNTHETIC_TOKEN not in source, source
            assert source == "[REDACTED]", source
        finally:
            provider.shutdown()


def test_audit_metadata_never_stores_a_raw_credential():
    """The audit log is persistent: source and source_id are redacted there."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp, stub_audit=False)
        try:
            stored = _call(
                provider,
                "mnemosyne_remember",
                {
                    "content": "audit capture probe",
                    "source": _SYNTHETIC_TOKEN,
                    "metadata": {
                        "source_ref": {
                            "session_id": "audit-session",
                            "message_id": _SYNTHETIC_TOKEN,
                        }
                    },
                },
            )
            assert stored.get("status") == "stored", stored
            events = provider._audit.query(
                limit=10, memory_id=stored["memory_id"], all_sessions=True
            )
            audited = [event for event in events if event.get("action") == "remember"]
            assert audited, events
            metadata = json.loads(audited[0]["metadata_json"])
            assert metadata["source_type"] == "[REDACTED]", metadata
            assert metadata["source_id"] == "[REDACTED]", metadata
        finally:
            provider.shutdown()


def test_structural_identity_fields_refuse_entropy_shaped_credentials():
    """Undeclared high-entropy shapes are refused like named credentials."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            for credential in (_AWS_SECRET_ACCESS_KEY, _BARE_JWT):
                refused = _call(
                    provider,
                    "mnemosyne_triple_add",
                    {"subject": "svc", "predicate": "uses", "object": credential},
                )
                assert refused.get("field") == "object", refused
        finally:
            provider.shutdown()


def test_tool_replies_never_echo_raw_credentials():
    """A safely stored write must not hand the credential back in its reply."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            direct = _call(
                provider,
                "mnemosyne_remember",
                {
                    "content": f"keep {_SYNTHETIC_TOKEN} me",
                    "metadata": {"note": _SYNTHETIC_TOKEN},
                },
            )
            assert _SYNTHETIC_TOKEN not in json.dumps(direct), direct

            batched = _call(
                provider,
                "mnemosyne_batch",
                {
                    "operations": [
                        {"action": "remember", "content": f"bulk {_SYNTHETIC_TOKEN} reply"}
                    ]
                },
            )
            assert _SYNTHETIC_TOKEN not in json.dumps(batched), batched

            shared = _call(
                provider,
                "mnemosyne_shared_remember",
                {"content": f"shared {_SYNTHETIC_TOKEN} reply", "kind": "meta"},
            )
            assert _SYNTHETIC_TOKEN not in json.dumps(shared), shared
        finally:
            provider.shutdown()


def test_failed_pending_replay_releases_claim_for_retry():
    """A rolled-back replay keeps the record retryable instead of wedged."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            pending_dir = pathlib.Path(tmp) / "pending" / "memory"
            pending_dir.mkdir(parents=True, exist_ok=True)
            pid = "feedface"
            record = {
                "id": pid,
                "payload": {
                    "action": "update",
                    "memory_id": "missing-target",
                    "content": "retry text",
                },
            }
            record_path = pending_dir / f"{pid}.json"
            record_path.write_text(json.dumps(record))
            first = _call(provider, "mnemosyne_apply_pending", {"pending_ids": [pid]})
            assert first["applied_count"] == 0, first
            assert not (pending_dir / f"{pid}.json.applying").exists()
            assert record_path.is_file(), "a retryable record must not be deleted"

            target = _remember_id(provider, "retry target")
            record["payload"]["memory_id"] = target
            record_path.write_text(json.dumps(record))
            second = _call(provider, "mnemosyne_apply_pending", {"pending_ids": [pid]})
            assert second["applied_count"] == 1, second
            assert _working_row(provider, target)[0] == "retry text"
        finally:
            provider.shutdown()


def test_malformed_pending_record_releases_claim_for_retry():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            pending_dir = pathlib.Path(tmp) / "pending" / "memory"
            pending_dir.mkdir(parents=True, exist_ok=True)
            pid = "deadc0de"
            record_path = pending_dir / f"{pid}.json"
            record_path.write_text("{not json")
            first = _call(provider, "mnemosyne_apply_pending", {"pending_ids": [pid]})
            assert first["applied_count"] == 0, first
            assert "unreadable" in first["failed"][0]["error"], first
            assert not (pending_dir / f"{pid}.json.applying").exists()
            assert record_path.is_file()

            record_path.write_text(
                json.dumps({"id": pid, "payload": {"content": "recovered remember"}})
            )
            second = _call(provider, "mnemosyne_apply_pending", {"pending_ids": [pid]})
            assert second["applied_count"] == 1, second
        finally:
            provider.shutdown()


def test_working_memory_id_index_resolution():
    """Resolve the unique index on id by columns, never by its literal name."""
    from mnemosyne.core.beam import _working_memory_id_index

    def columns(conn, name):
        return [tuple(row)[2] for row in conn.execute(f"PRAGMA index_info('{name}')")]

    conn = sqlite3.connect(":memory:")
    try:
        # Another UNIQUE column declared first shifts the autoindex number.
        conn.execute("CREATE TABLE working_memory (email TEXT UNIQUE, id TEXT PRIMARY KEY)")
        resolved = _working_memory_id_index(conn)
        assert resolved is not None
        assert columns(conn, resolved) == ["id"]
    finally:
        conn.close()

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE working_memory (id TEXT, note TEXT)")
        conn.execute("CREATE UNIQUE INDEX idx_wm_id ON working_memory(id)")
        assert _working_memory_id_index(conn) == "idx_wm_id"
    finally:
        conn.close()

    for schema in (
        "CREATE TABLE working_memory (id TEXT, note TEXT)",
        "CREATE TABLE working_memory (id TEXT); "
        "CREATE UNIQUE INDEX idx_wm_partial ON working_memory(id) WHERE id IS NOT NULL",
    ):
        conn = sqlite3.connect(":memory:")
        try:
            for statement in schema.split(";"):
                if statement.strip():
                    conn.execute(statement)
            assert _working_memory_id_index(conn) is None, schema
        finally:
            conn.close()


def test_candidate_fetch_plan_switch_keeps_the_row_set():
    """The INDEXED BY plan returns the same rows as the unhinted plan."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    from mnemosyne.core import beam as beam_mod

    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp, session_id="plan-session")
        try:
            for index in range(5):
                _remember_id(provider, f"candidatefetch probe {index} alpha bravo")
            global_id = _remember_id(provider, "candidatefetch probe global alpha", scope="global")
            expired_id = _remember_id(
                provider,
                "candidatefetch probe expired alpha",
                valid_until="2000-01-01T00:00:00",
            )
            superseded_id = _remember_id(provider, "candidatefetch probe superseded alpha")
            replacement_id = _remember_id(provider, "candidatefetch probe replacement alpha")
            _call(
                provider,
                "mnemosyne_invalidate",
                {"memory_id": superseded_id, "replacement_id": replacement_id},
            )
            provider._beam.conn.execute(
                "UPDATE working_memory SET channel_id = 'chan-A' "
                "WHERE content LIKE 'candidatefetch probe 0 %'"
            )
            provider._beam.conn.execute(
                "UPDATE working_memory SET session_id = 'other-session' "
                "WHERE content LIKE 'candidatefetch probe 1 %'"
            )
            provider._beam.conn.commit()

            def recall_ids():
                payload = _call(
                    provider,
                    "mnemosyne_recall",
                    {"query": "candidatefetch probe alpha", "limit": 20},
                )
                return sorted(row["id"] for row in payload["results"])

            hinted = recall_ids()
            with patch.object(beam_mod, "_working_memory_id_index", return_value=None):
                unhinted = recall_ids()
            with patch.object(beam_mod, "_working_memory_id_index", return_value="idx_wm_missing"):
                recovered = recall_ids()
            assert hinted == unhinted, (hinted, unhinted)
            assert hinted == recovered, (hinted, recovered)
            assert global_id in hinted
            assert expired_id not in hinted
            assert superseded_id not in hinted
        finally:
            provider.shutdown()


def test_bulk_remember_metadata_redacts_credentials():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            result = _call(
                provider,
                "mnemosyne_batch",
                {
                    "operations": [
                        {
                            "action": "remember",
                            "content": f"bulk {_SYNTHETIC_TOKEN} content",
                            "metadata": _NESTED_TOKEN,
                        }
                    ]
                },
            )
            assert result.get("status") == "ok", result
            memory_id = result["results"][0]["memory_id"]
            content, metadata = _working_row(provider, memory_id)
            assert _SYNTHETIC_TOKEN not in content
            assert _SYNTHETIC_TOKEN not in metadata
            assert json.loads(metadata)["count"] == 3
        finally:
            provider.shutdown()


def test_update_direct_sql_fallback_redacts_credentials():
    """The P20 fallback stores the same captured text as the engine update."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            target = _remember_id(provider, "benign row for the fallback")
            with patch.object(provider._beam, "update_working", return_value=False):
                result = _call(
                    provider,
                    "mnemosyne_update",
                    {"memory_id": target, "content": f"fallback {_SYNTHETIC_TOKEN}"},
                )
            assert result.get("status") == "updated", result
            assert result.get("memory_store") == "working", result
            assert _SYNTHETIC_TOKEN not in _working_row(provider, target)[0]
        finally:
            provider.shutdown()


def test_wrapper_mirror_and_update_event_redact_credentials():
    """The legacy mirror and the MEMORY_UPDATED event carry captured text."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    from mnemosyne.core.memory import Mnemosyne

    events = []

    class _Stream:
        def emit(self, event):
            events.append(event)

    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        wrapper = Mnemosyne(
            session_id="contract_wrapper",
            db_path=pathlib.Path(tmp) / "wrapper.db",
            seed_config=False,
        )
        wrapper._stream = _Stream()
        memory_id = wrapper.remember(
            f"keep {_SYNTHETIC_TOKEN} me", metadata={"note": _SYNTHETIC_TOKEN}
        )
        mirror = wrapper.conn.execute(
            "SELECT content, metadata_json FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        assert _SYNTHETIC_TOKEN not in mirror[0]
        assert _SYNTHETIC_TOKEN not in (mirror[1] or "")
        assert wrapper.update(memory_id, content=f"edit {_SYNTHETIC_TOKEN} now")
        mirror = wrapper.conn.execute(
            "SELECT content FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        assert _SYNTHETIC_TOKEN not in mirror[0]
        updated = [event for event in events if event.event_type.name == "MEMORY_UPDATED"]
        assert updated, events
        assert _SYNTHETIC_TOKEN not in str(updated[-1].content)


def test_engine_mcp_canonical_body_redacts_credentials():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    from mnemosyne import mcp_tools

    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        result = mcp_tools.handle_tool_call(
            "mnemosyne_remember_canonical",
            {
                "category": "identity",
                "name": "mcp-probe",
                "body": f"canonical {_SYNTHETIC_TOKEN} body",
            },
        )
        assert result.get("status") in ("created", "updated"), result
        body = (
            mcp_tools._create_instance()
            .beam.conn.execute(
                "SELECT body FROM canonical_facts WHERE name = 'mcp-probe' AND valid_until IS NULL"
            )
            .fetchone()[0]
        )
        assert _SYNTHETIC_TOKEN not in body


def test_persona_demotion_reason_redacts_credentials():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            source = _remember_id(provider, "persona demotion source")
            promoted = _call(
                provider,
                "mnemosyne_persona_promote",
                {"memory_id": source, "tier": "long_term", "reason": "promotion"},
            )
            assert promoted.get("status") == "ok", promoted
            demoted = _call(
                provider,
                "mnemosyne_persona_demote",
                {
                    "persona_id": promoted["persona_id"],
                    "reason": f"because {_SYNTHETIC_TOKEN}",
                },
            )
            assert demoted.get("status") == "ok", demoted
            evolution = provider._beam.conn.execute(
                "SELECT evolution FROM memoria_preferences ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0]
            assert "demoted" in evolution
            assert _SYNTHETIC_TOKEN not in evolution
        finally:
            provider.shutdown()


def test_structural_identity_fields_reject_credentials():
    """Identity fields refuse a credential instead of collapsing it."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            refused = _call(
                provider,
                "mnemosyne_triple_add",
                {"subject": "svc", "predicate": "uses", "object": _SYNTHETIC_TOKEN},
            )
            assert refused.get("field") == "object", refused
            assert "credential" in refused.get("error", "")
            accepted = _call(
                provider,
                "mnemosyne_triple_add",
                {"subject": "svc", "predicate": "uses", "object": _OPAQUE_PLATFORM_ID},
            )
            assert accepted.get("status") == "stored", accepted
            queried = _call(provider, "mnemosyne_triple_query", {"object": _OPAQUE_PLATFORM_ID})
            assert queried["count"] == 1, queried

            first = _remember_id(provider, "graph source")
            second = _remember_id(provider, "graph target")
            refused_edge = _call(
                provider,
                "mnemosyne_graph_link",
                {
                    "source_id": first,
                    "target_id": second,
                    "relationship": _SYNTHETIC_TOKEN,
                },
            )
            assert refused_edge.get("field") == "relationship", refused_edge
            accepted_edge = _call(
                provider,
                "mnemosyne_graph_link",
                {
                    "source_id": first,
                    "target_id": second,
                    "relationship": "caused_by",
                },
            )
            assert accepted_edge.get("status") == "linked", accepted_edge
        finally:
            provider.shutdown()


def test_batch_pending_preserves_action_and_target():
    """Approval replays the staged operation, not a new remember."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            edited = _remember_id(provider, "row to edit through approval")
            expired = _remember_id(provider, "row to invalidate through approval")
            deleted = _remember_id(provider, "row to forget through approval")
            with patch.object(provider_mod, "_write_approval_enabled", return_value=True):
                staged = _call(
                    provider,
                    "mnemosyne_batch",
                    {
                        "operations": [
                            {"action": "update", "memory_id": edited, "content": "approved edit"},
                            {"action": "invalidate", "memory_id": expired},
                            {"action": "forget", "memory_id": deleted},
                        ]
                    },
                )
            assert staged.get("status") == "staged", staged
            assert [item["action"] for item in staged["operations"]] == [
                "update",
                "invalidate",
                "forget",
            ]
            assert [item["memory_id"] for item in staged["operations"]] == [
                edited,
                expired,
                deleted,
            ]
            applied = _call(
                provider,
                "mnemosyne_apply_pending",
                {"pending_ids": staged["pending_ids"]},
            )
            assert applied["applied_count"] == 3, applied
            assert [item["action"] for item in applied["applied"]] == [
                "update",
                "invalidate",
                "forget",
            ]
            assert _working_row(provider, edited)[0] == "approved edit"
            assert (
                provider._beam.conn.execute(
                    "SELECT valid_until FROM working_memory WHERE id = ?", (expired,)
                ).fetchone()[0]
                is not None
            )
            assert (
                provider._beam.conn.execute(
                    "SELECT 1 FROM working_memory WHERE id = ?", (deleted,)
                ).fetchone()
                is None
            )
            duplicates = provider._beam.conn.execute(
                "SELECT COUNT(*) FROM working_memory WHERE content = 'approved edit'"
            ).fetchone()[0]
            assert duplicates == 1
        finally:
            provider.shutdown()


def test_pending_legacy_records_are_validated_not_guessed():
    """An old remember record replays; an ambiguous one mutates nothing."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
        provider = _init_contract_provider(tmp)
        try:
            target = _remember_id(provider, "must survive an ambiguous record")
            pending_dir = pathlib.Path(tmp) / "pending" / "memory"
            pending_dir.mkdir(parents=True, exist_ok=True)
            ambiguous = "deadbeef"
            (pending_dir / f"{ambiguous}.json").write_text(
                json.dumps(
                    {
                        "id": ambiguous,
                        "payload": {"content": "replacement text", "memory_id": target},
                    }
                )
            )
            result = _call(provider, "mnemosyne_apply_pending", {"pending_ids": [ambiguous]})
            assert result["applied_count"] == 0, result
            assert "ambiguous" in result["failed"][0]["error"]
            assert _working_row(provider, target)[0] == "must survive an ambiguous record"
            assert (pending_dir / f"{ambiguous}.json").is_file()
            assert not (pending_dir / f"{ambiguous}.json.applying").exists()

            legacy = "deadbeee"
            (pending_dir / f"{legacy}.json").write_text(
                json.dumps(
                    {
                        "id": legacy,
                        "payload": {
                            "content": f"legacy {_SYNTHETIC_TOKEN} remember",
                            "metadata": {
                                "source_ref": {
                                    "session_id": "s",
                                    "message_id": "m",
                                    "origin": "host",
                                }
                            },
                        },
                    }
                )
            )
            result = _call(provider, "mnemosyne_apply_pending", {"pending_ids": [legacy]})
            assert result["applied_count"] == 1, result
            memory_id = result["applied"][0]["memory_id"]
            content, metadata = _working_row(provider, memory_id)
            assert _SYNTHETIC_TOKEN not in content
            assert json.loads(metadata)["source_ref"]["origin"] == "caller"
            assert not (pending_dir / f"{legacy}.json").exists()
        finally:
            provider.shutdown()


def test_remember_redacts_credentials_before_persistence():
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        beam = BeamMemory(session_id="secret_capture", db_path=os.path.join(tmp, "secret.db"))
        planted = (
            "The webhook token "
            + "aB3dE5gH7jK9mN2pQ4rS6tU8vW0xY1zA3bC5"
            + " must never persist. The run id is "
            + "run_20261115_mnemosyne_report_12345678"
            + ". api_key=ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
        )
        memory_id = beam.remember(planted)
        stored = beam.conn.execute(
            "SELECT content FROM working_memory WHERE id = ?", (memory_id,)
        ).fetchone()[0]
        assert "[REDACTED]" in stored
        assert "ghp_" not in stored
        assert "aB3dE5gH7jK9mN2pQ4rS6tU8vW0xY1zA3bC5" not in stored
        assert "run_20261115_mnemosyne_report_12345678" in stored


def test_lessons_carry_the_model_and_engine_they_were_learned_under():
    """P55 against the real engine: stamp on write, one line on every read path.

    The engine stores metadata as ``metadata_json`` and ``beam.get`` returns it
    un-parsed, so this also pins the decode step: a dict-only reader passes an
    engine-free fake and fails here.
    """
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    saved_model = os.environ.get("MNEMOSYNE_MODEL_ID")
    os.environ["MNEMOSYNE_MODEL_ID"] = "z-ai/glm-5.3-flash"
    try:
        with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp), _stub_hermes_constants():
            provider = _init_contract_provider(tmp, session_id="contract_provenance")
            try:
                lesson = (
                    "Lesson on verify-before-claiming: root cause was reporting a refactor "
                    "complete before running the suite; the failed attempt is kept."
                )
                memory_id = _remember_id(provider, lesson)

                stored = provider._beam.get(memory_id)
                assert isinstance(stored.get("metadata"), str), (
                    "the engine is expected to hand back metadata_json as a string"
                )
                assert '"z-ai/glm-5.3-flash"' in stored["metadata"]

                fetched = _call(provider, "mnemosyne_get", {"memory_id": memory_id})
                assert fetched["learned_under"].startswith(
                    "learned under model z-ai/glm-5.3-flash"
                ), fetched
                assert "engine " in fetched["learned_under"], fetched

                recalled = _call(provider, "mnemosyne_recall", {"query": lesson, "limit": 5})
                lines = [
                    row.get("learned_under")
                    for row in recalled.get("results") or []
                    if row.get("id") == memory_id
                ]
                assert lines and lines[0].startswith("learned under model z-ai/glm-5.3-flash")

                injected = provider.prefetch(lesson, session_id="contract_provenance")
                assert injected.count("learned under model z-ai/glm-5.3-flash") == 1, injected

                # Batch remember is a remember write: it must stamp too, or a
                # lesson becomes anonymous by arriving in a batch.
                batched = _call(
                    provider,
                    "mnemosyne_batch",
                    {
                        "operations": [
                            {
                                "action": "remember",
                                "content": "Batched lesson on the same root cause.",
                                "scope": "session",
                            }
                        ]
                    },
                )
                assert batched.get("results"), batched
                batch_id = batched["results"][0]["memory_id"]
                batch_meta = provider._beam.get(batch_id)["metadata"]
                assert '"z-ai/glm-5.3-flash"' in batch_meta, batch_meta

                # No declared model and no Hermes runtime: the field is null and
                # the line still names what is known, instead of a guess.
                os.environ.pop("MNEMOSYNE_MODEL_ID", None)
                unknown_id = _remember_id(provider, "Second lesson on the same root cause.")
                unknown = _call(provider, "mnemosyne_get", {"memory_id": unknown_id})
                assert "model " not in unknown["learned_under"], unknown
                assert '"model": null' in str(provider._beam.get(unknown_id)["metadata"])
            finally:
                with contextlib.suppress(Exception):
                    provider.shutdown()
    finally:
        if saved_model is None:
            os.environ.pop("MNEMOSYNE_MODEL_ID", None)
        else:
            os.environ["MNEMOSYNE_MODEL_ID"] = saved_model


def test_real_audit_and_pinned_engine_lineage_baseline():
    """Characterize field survival without invoking any LLM-backed path."""
    BeamMemory = _require_engine()
    if BeamMemory is None:
        return
    with tempfile.TemporaryDirectory() as tmp, _contract_env(tmp):
        provider = _init_contract_provider(
            tmp,
            session_id="lineage_session",
            stub_audit=False,
        )
        metadata = {
            "source_ref": {
                "session_id": "lineage_session",
                "message_id": "host-message-17",
                "origin": "host",
            },
            "retention_probe": "kept-through-update-and-validation",
        }
        stored = _call(
            provider,
            "mnemosyne_remember",
            {
                "content": "Lineage baseline memory content",
                "source": "document",
                "scope": "session",
                "metadata": metadata,
            },
        )
        assert stored["status"] == "stored", stored
        memory_id = stored["memory_id"]

        assert (
            _call(
                provider,
                "mnemosyne_update",
                {
                    "memory_id": memory_id,
                    "content": "Updated lineage baseline memory content",
                },
            )["status"]
            == "updated"
        )
        assert (
            _call(
                provider,
                "mnemosyne_validate",
                {
                    "memory_id": memory_id,
                    "action": "attest",
                    "validator": "contract-test",
                },
            ).get("error")
            is None
        )
        working = provider._beam.get(memory_id)
        working_metadata = json.loads(working["metadata"])
        assert working["source"] == "document"
        assert working_metadata["retention_probe"] == metadata["retention_probe"]
        assert working_metadata["source_ref"]["message_id"] == "host-message-17"
        assert working_metadata["source_ref"]["origin"] == "caller"

        batch_result = _call(
            provider,
            "mnemosyne_batch",
            {
                "operations": [
                    {
                        "action": "remember",
                        "content": "Batch source reference assertion.",
                        "metadata": {
                            "source_ref": {
                                "session_id": "lineage_session",
                                "message_id": "untrusted-batch-id",
                                "origin": "host",
                            },
                            "batch_probe": "preserved",
                        },
                    }
                ],
            },
        )
        assert batch_result["status"] == "ok", batch_result
        batch_id = batch_result["results"][0]["memory_id"]
        batch_metadata = json.loads(provider._beam.get(batch_id)["metadata"])
        assert batch_metadata["batch_probe"] == "preserved"
        assert batch_metadata["source_ref"]["origin"] == "caller"

        episodic_id = provider._beam.consolidate_to_episodic(
            summary="A consolidated lineage baseline.",
            source_wm_ids=[memory_id],
            source="contract-consolidation",
            scope="session",
            metadata={"source": "contract-consolidation", "retention_probe": "episodic"},
        )
        episodic = provider._beam.get(episodic_id)
        episodic_metadata = json.loads(episodic["metadata"])
        assert episodic_metadata["retention_probe"] == "episodic"
        # Pinned get() omits summary_of; the whole-store export retains it.
        assert "summary_of" not in episodic
        exported = provider._beam.export_to_dict()
        exported_row = next(row for row in exported["episodic_memory"] if row["id"] == episodic_id)
        assert exported_row["summary_of"] == memory_id

        worker = threading.Thread(
            target=lambda: provider._audit_event(
                "worker_probe",
                memory_id=memory_id,
                scope="session",
                session_id=provider._session_id,
                source_tool="contract-worker",
            )
        )
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive(), "audit worker did not finish"
        from hermes_memory_provider.audit import read_audit_history

        events = read_audit_history(
            pathlib.Path(provider._beam.db_path),
            memory_id=memory_id,
            session_id=provider._session_id,
            limit=100,
        )
        actions = [event["action"] for event in events]
        assert "remember" in actions
        assert "update" in actions
        assert "validate_attest" in actions
        assert "worker_probe" in actions
        update_event = next(event for event in events if event["action"] == "update")
        assert update_event["session_id"] == provider._session_id
        assert update_event["scope"] == "session"
        assert provider.get_audit_diagnostics()["counters"]["write_successes"] >= 4
        provider.shutdown()


if __name__ == "__main__":
    tests = [
        test_engine_api_surface_matches_snapshot,
        test_every_tool_answers,
        test_id_visibility_matrix,
        test_write_read_coherence,
        test_agent_acceptance_across_sessions_abstention_and_provenance,
        test_engine_global_update_and_bind_order,
        test_engine_mcp_update_reports_beam_success,
        test_cross_session_id_tools_share_runtime_scope,
        test_engine_scope_uses_one_runtime_snapshot,
        test_provider_validate_actions_use_runtime_scope,
        test_engine_mcp_batch_update_preserves_outer_transaction,
        test_engine_update_refreshes_vectors_and_cached_recall,
        test_sync_turn_failure_rolls_back_and_retry_commits_all_roles,
        test_concurrent_sync_turns_are_serialized_as_complete_transactions,
        test_concurrent_canonical_writers_preserve_slot_history,
        test_remember_dedup_stays_session_local,
        test_storage_write_boundaries_redact_credentials,
        test_canonical_and_task_progress_writes_redact_credentials,
        test_pending_records_redact_credentials_before_staging,
        test_persona_and_validation_writes_redact_credentials,
        test_redaction_leaves_benign_capture_untouched,
        test_capture_policy_preserves_opaque_identity_values,
        test_capture_policy_redacts_named_credentials_under_any_key,
        test_capture_policy_redacts_entropy_shaped_credentials,
        test_metadata_credential_keys_are_redacted,
        test_structural_identity_fields_refuse_entropy_shaped_credentials,
        test_tool_replies_never_echo_raw_credentials,
        test_failed_pending_replay_releases_claim_for_retry,
        test_malformed_pending_record_releases_claim_for_retry,
        test_working_memory_id_index_resolution,
        test_candidate_fetch_plan_switch_keeps_the_row_set,
        test_bulk_remember_metadata_redacts_credentials,
        test_update_direct_sql_fallback_redacts_credentials,
        test_wrapper_mirror_and_update_event_redact_credentials,
        test_engine_mcp_canonical_body_redacts_credentials,
        test_persona_demotion_reason_redacts_credentials,
        test_structural_identity_fields_reject_credentials,
        test_batch_pending_preserves_action_and_target,
        test_pending_legacy_records_are_validated_not_guessed,
        test_remember_redacts_credentials_before_persistence,
        test_label_narrowing_keeps_the_newest_engine_correction,
        test_lessons_carry_the_model_and_engine_they_were_learned_under,
        test_real_audit_and_pinned_engine_lineage_baseline,
    ]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} checks passed")
