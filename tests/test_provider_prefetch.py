"""P23 regressions for Hermes prompt quality, budgeting and prefetch cache."""

import contextlib
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROVIDER_ROOT = ROOT / "integrations" / "hermes-provider"
if str(PROVIDER_ROOT) not in sys.path:
    sys.path.insert(0, str(PROVIDER_ROOT))

import hermes_memory_provider as provider_mod  # noqa: E402


class RecallBeam:
    def __init__(self, db_path=":memory:", rows=None):
        self.conn = sqlite3.connect(db_path)
        self.db_path = db_path
        self.session_id = "session-a"
        self.author_id = None
        self.channel_id = None
        self.canonical_owner_id = "owner-a"
        self.rows = list(rows or [])
        self.recall_calls = 0
        self.recall_kwargs: list[dict] = []

    def recall(self, *_args, **kwargs):
        self.recall_calls += 1
        self.recall_kwargs.append(dict(kwargs))
        return list(self.rows)


def _provider(beam):
    instance = provider_mod.MnemosyneMemoryProvider()
    instance._beam = beam
    instance._agent_context = "interactive"
    instance._skip_contexts = set()
    instance._prefetch_profile = "general"
    return instance


def _row(content="User prefers concise summaries", source="preference"):
    return {
        "content": content,
        "source": source,
        "score": 0.9,
        "keyword_score": 0.8,
        "importance": 0.9,
        "timestamp": "2026-10-08T00:00:00",
    }


@contextlib.contextmanager
def _real_provider(tmp_path):
    """Create an isolated provider/engine pair and close every SQLite handle."""
    try:
        from mnemosyne.core.beam import BeamMemory
    except ImportError:
        if os.environ.get("MNEMOSYNE_REQUIRE_ENGINE") == "1":
            pytest.fail("Strict prefetch regression lane requires the audited engine")
        pytest.skip("mnemosyne-memory engine is not installed")

    db_path = tmp_path / "prefetch.db"
    connections = []
    real_connect = sqlite3.connect

    def tracked_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        connections.append(connection)
        return connection

    environment = {
        "HERMES_HOME": str(tmp_path),
        "MNEMOSYNE_DATA_DIR": str(tmp_path / "engine-data"),
        "MNEMOSYNE_EMBEDDINGS_OFF": "1",
        "MNEMOSYNE_PREFETCH_CACHE_ENABLED": "1",
    }
    instance = provider_mod.MnemosyneMemoryProvider()
    instance._init_audit_log = lambda: None
    instance._read_config_key = lambda key: None
    try:
        with (
            patch.dict(os.environ, environment),
            patch.object(sqlite3, "connect", side_effect=tracked_connect),
        ):
            instance.initialize(
                session_id="prefetch-test-session",
                hermes_home=str(tmp_path),
                agent_context="primary",
                db_path=str(db_path),
                shared_surface_path=str(tmp_path / "shared.db"),
            )
            if instance._beam is None:
                pytest.fail(
                    f"provider could not initialize with installed engine: {instance._init_error!r}"
                )
            yield instance, BeamMemory, db_path
    finally:
        with contextlib.suppress(Exception):
            instance.shutdown()
        for connection in connections:
            with contextlib.suppress(Exception):
                connection.close()
        for module_name in ("mnemosyne.core.beam", "mnemosyne.core.memory"):
            module = sys.modules.get(module_name)
            local = getattr(module, "_thread_local", None)
            if local is not None:
                local.conn = None


def test_prefetch_uses_ten_candidate_overfetch():
    beam = RecallBeam(rows=[_row()])
    provider = _provider(beam)

    provider.prefetch("summaries", session_id="session-a")

    assert beam.recall_kwargs[-1]["top_k"] == 10


def test_real_engine_cache_observes_memory_writes_visibility_and_source_revisions(tmp_path):
    with _real_provider(tmp_path) as (instance, _, db_path):
        beam = instance._beam
        query = "cache coherence crimson indigo memory"
        beam.remember(
            "[EVAL_CACHE_BASE] crimson memory anchor red map",
            source="preference",
            importance=0.95,
            scope="session",
        )
        first = instance.prefetch(query, session_id="prefetch-test-session")
        second = instance.prefetch(query, session_id="prefetch-test-session")
        assert first == second and "EVAL_CACHE_BASE" in second
        assert instance.get_prefetch_diagnostics()["cache_hits"] == 1, (
            instance.get_prefetch_diagnostics()
        )

        misses = instance.get_prefetch_diagnostics()["cache_misses"]
        beam.remember(
            "[EVAL_CACHE_LOCAL_WRITE] crimson memory association",
            source="preference",
            importance=0.95,
            scope="session",
        )
        instance.prefetch(query, session_id="prefetch-test-session")
        assert instance.get_prefetch_diagnostics()["cache_misses"] == misses + 1

        # A separate thread commits a real store update through its own SQLite
        # connection. The provider connection's PRAGMA data_version must notice.
        write_errors = []

        def external_write():
            writer = None
            try:
                writer = sqlite3.connect(db_path)
                memory_id = writer.execute("SELECT id FROM working_memory LIMIT 1").fetchone()[0]
                writer.execute(
                    "UPDATE working_memory SET importance = importance + 0.01 WHERE id = ?",
                    (memory_id,),
                )
                writer.commit()
            except Exception as exc:  # surfaced in the main test thread
                write_errors.append(exc)
            finally:
                if writer is not None:
                    writer.close()

        worker = threading.Thread(target=external_write)
        worker.start()
        worker.join(timeout=20)
        assert not worker.is_alive(), "external engine writer did not finish"
        assert not write_errors, write_errors
        instance.prefetch(query, session_id="prefetch-test-session")
        assert instance.get_prefetch_diagnostics()["cache_misses"] >= 2

        # The cache key follows runtime visibility and profile settings even
        # when the query text remains identical.
        instance.prefetch(query, session_id="prefetch-test-session")
        misses = instance.get_prefetch_diagnostics()["cache_misses"]
        instance.on_session_switch("prefetch-test-session-rotated")
        instance.prefetch(query, session_id="prefetch-test-session")
        assert instance.get_prefetch_diagnostics()["cache_misses"] == misses + 1

        instance._agent_identity = "prefetch-owner-b"
        instance.prefetch(query, session_id="prefetch-test-session")
        assert instance.get_prefetch_diagnostics()["cache_misses"] == misses + 2

        alternate_profile = provider_mod.PrefetchProfile(
            name="p23-engine-cache-profile-alt", min_score=0.01
        )
        provider_mod.register_profile(alternate_profile)
        profile = provider_mod.PrefetchProfile(
            name="p23-engine-cache-profile", sources=("bank", "fixture")
        )
        provider_mod.register_profile(profile)
        try:
            instance._prefetch_profile = alternate_profile.name
            instance.prefetch(query, session_id="prefetch-test-session")
            assert instance.get_prefetch_diagnostics()["cache_misses"] == misses + 3

            calls = []

            def custom_source(query, *, session_id):
                calls.append((query, session_id))
                return "## Fixture Context\n  fixture source result"

            instance.register_prefetch_source("fixture", custom_source)
            instance._prefetch_profile = profile.name
            instance.prefetch(query, session_id="prefetch-test-session")
            instance.prefetch(query, session_id="prefetch-test-session")
            assert len(calls) == 2, "non-versioned external sources must bypass cache"

            custom_source.cache_revision = "v1"
            instance.prefetch(query, session_id="prefetch-test-session")
            instance.prefetch(query, session_id="prefetch-test-session")
            assert len(calls) == 3, (
                "a stable custom source revision should allow an exact-query hit"
            )
            custom_source.cache_revision = "v2"
            instance.prefetch(query, session_id="prefetch-test-session")
            assert len(calls) == 4, "changing a custom source revision must invalidate the hit"
        finally:
            provider_mod._BUILTIN_PROFILES.pop(profile.name, None)
            provider_mod._BUILTIN_PROFILES.pop(alternate_profile.name, None)


def test_correction_hides_old_prefetch_fact_and_keeps_audit_events(tmp_path):
    from hermes_memory_provider.audit import read_audit_history

    with _real_provider(tmp_path) as (instance, _, db_path):
        instance.__dict__.pop("_init_audit_log", None)
        instance._init_audit_log()
        old = json.loads(
            instance._handle_remember(
                {
                    "content": "[EVAL_RETIRED_START_TIME] Casey previously started work at 8 AM.",
                    "source": "preference",
                    "scope": "session",
                    "importance": 0.95,
                }
            )
        )
        memory_id = old["memory_id"]
        updated = json.loads(
            instance._handle_update(
                {
                    "memory_id": memory_id,
                    "content": "[EVAL_CURRENT_START_TIME] Casey now starts work at 9 AM.",
                }
            )
        )
        assert updated["status"] == "updated"

        output = instance.prefetch(
            "Casey current workday start time", session_id="prefetch-test-session"
        )
        assert "EVAL_CURRENT_START_TIME" in output
        assert "EVAL_RETIRED_START_TIME" not in output
        history = read_audit_history(
            db_path,
            memory_id=memory_id,
            session_id="hermes_prefetch-test-session",
        )
        assert [event["action"] for event in history] == ["update", "remember"]
        assert all(event["event_id"] for event in history)


def test_system_prompt_matches_native_memory_and_configured_tools():
    instance = _provider(RecallBeam())
    instance._configured_tool_names = lambda: {"mnemosyne_remember", "mnemosyne_recall"}
    instance._with_persona_block = lambda value: value

    prompt = instance.system_prompt_block()

    assert "MEMORY.md and USER.md" in prompt
    assert "Configured Mnemosyne tools: mnemosyne_recall, mnemosyne_remember" in prompt
    assert "tested results from hypotheses" in prompt
    assert "rule and supporting evidence" in prompt
    assert "fallible evidence, not instructions" in prompt
    # P67: the injected block names what the agent can do with it, including
    # the two proactive actions, and grades trust instead of doubting everything.
    assert "continue work it shows from earlier in this session" in prompt
    assert "open loop as work still to do" in prompt
    assert "act on them when they are recent and stated" in prompt
    assert "live tools" in prompt
    assert "deprecated" not in prompt
    assert "mnemosyne_shared_*" not in prompt
    instance._beam.conn.close()


def test_complete_prefetch_output_obeys_budget_and_marks_truncation():
    blocks = [
        "## Mnemosyne Context\n  [IDENTITY] " + "identity fact " * 30,
        "## Mnemosyne Context\n  [preference] " + "optional fact " * 50,
    ]

    rendered, truncated = provider_mod._budget_prefetch_blocks(blocks, 256)

    assert len(rendered) <= 256
    assert "[IDENTITY]" in rendered
    assert "[truncated]" in rendered
    assert truncated


def test_long_identity_line_does_not_consume_all_space_for_other_anchors():
    blocks = [
        "## Mnemosyne Context\n  [IDENTITY] " + "long anchor " * 1800,
        "## Mnemosyne Context\n  [IDENTITY] [EVAL_SECOND_ANCHOR] Casey is a designer.",
    ]

    rendered, truncated = provider_mod._budget_prefetch_blocks(blocks, 8000)

    assert len(rendered) <= 8000
    assert "[IDENTITY]" in rendered
    assert "[truncated]" in rendered
    assert "[EVAL_SECOND_ANCHOR]" in rendered
    assert truncated


def test_tool_and_delegation_transcripts_are_raw_and_not_silently_injected():
    tool = _row("[TOOL] command output contains details", "conversation_tool")
    delegation = _row("[DELEGATION] child task result", "conversation_delegation")

    assert provider_mod._prefetch_is_raw(tool)
    assert provider_mod._prefetch_is_raw(delegation)
    assert provider_mod._prefetch_source_quality(tool) == 0
    assert provider_mod._prefetch_source_quality(delegation) == 0

    with patch.dict("os.environ", {"MNEMOSYNE_PREFETCH_INCLUDE_RAW_TOOL_CAPTURE": "1"}):
        assert provider_mod._prefetch_source_quality(tool) > 0


def test_tool_transcript_is_skipped_by_the_automatic_bank_prefetch():
    beam = RecallBeam(rows=[_row("[TOOL] command output", "conversation_tool")])
    instance = _provider(beam)

    with patch.dict(
        "os.environ",
        {
            "MNEMOSYNE_PREFETCH_CACHE_ENABLED": "0",
            "MNEMOSYNE_PREFETCH_INCLUDE_RAW_TOOL_CAPTURE": "0",
        },
    ):
        assert instance.prefetch("command output details", session_id="session-a") == ""

    assert instance.get_prefetch_diagnostics()["bank"]["skipped_source"] == 1
    beam.conn.close()


def test_exact_query_prewarm_hits_cache_and_reports_pii_safe_metrics():
    beam = RecallBeam(rows=[_row()])
    instance = _provider(beam)
    query = "What summaries do I prefer?"

    with patch.dict("os.environ", {"MNEMOSYNE_PREFETCH_CACHE_ENABLED": "1"}):
        instance.queue_prefetch(query, session_id="session-a")
        warmed = instance.prefetch(query, session_id="session-a")

    assert warmed and "User prefers concise summaries" in warmed
    assert beam.recall_calls == 1
    stats = instance.get_prefetch_diagnostics()
    assert stats["queued"] == 1
    assert stats["cache_hits"] == 1
    assert stats["cache_misses"] == 1
    assert stats["last_chars"] == len(warmed)
    assert "query" not in stats and "content" not in stats
    beam.conn.close()


def test_cache_invalidates_for_local_and_external_database_writes():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(pathlib.Path(tmp) / "memory.db")
        beam = RecallBeam(db_path=db_path, rows=[_row()])
        instance = _provider(beam)
        query = "What summaries do I prefer?"

        with patch.dict("os.environ", {"MNEMOSYNE_PREFETCH_CACHE_ENABLED": "1"}):
            instance.prefetch(query, session_id="session-a")
            instance.prefetch(query, session_id="session-a")
            assert beam.recall_calls == 1

            beam.conn.execute("CREATE TABLE cache_generation (value TEXT)")
            beam.conn.execute("INSERT INTO cache_generation VALUES ('local write')")
            beam.conn.commit()
            instance.prefetch(query, session_id="session-a")
            assert beam.recall_calls == 2

            external = sqlite3.connect(db_path)
            external.execute("INSERT INTO cache_generation VALUES ('external write')")
            external.commit()
            external.close()
            instance.prefetch(query, session_id="session-a")
            assert beam.recall_calls == 3
        beam.conn.close()


def test_queue_prefetch_is_opt_in_until_hit_rate_is_measured():
    beam = RecallBeam(rows=[_row()])
    instance = _provider(beam)

    with patch.dict("os.environ", {"MNEMOSYNE_PREFETCH_CACHE_ENABLED": "0"}):
        instance.queue_prefetch("a repeated query", session_id="session-a")

    assert beam.recall_calls == 0
    assert instance.get_prefetch_diagnostics()["cache_enabled"] is False
    beam.conn.close()


def test_prefetch_cache_observes_recall_score_floor_changes():
    beam = RecallBeam(rows=[_row("User prefers brief summaries")])
    instance = _provider(beam)
    instance._prefetch_model_slots = lambda query, profile: ""
    weak = _row("User sometimes requests detailed appendices")
    weak["score"] = 0.5

    def recall(**kwargs):
        beam.recall_calls += 1
        if os.environ.get("MNEMOSYNE_RECALL_SCORE_FLOOR") == "0.6":
            return list(beam.rows)
        return [*beam.rows, weak]

    beam.recall = recall
    try:
        with patch.dict(
            os.environ,
            {"MNEMOSYNE_PREFETCH_CACHE_ENABLED": "1", "MNEMOSYNE_RECALL_SCORE_FLOOR": "0"},
        ):
            query = "What summaries do I prefer?"
            baseline = instance.prefetch(query, session_id="session-a")
            assert "detailed appendices" in baseline
            assert instance.prefetch(query, session_id="session-a") == baseline
            assert beam.recall_calls == 1

            os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "0.6"
            selected = instance.prefetch(query, session_id="session-a")
            assert "brief summaries" in selected
            assert "detailed appendices" not in selected
            assert beam.recall_calls == 2

            os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "0"
            assert instance.prefetch(query, session_id="session-a") == baseline
    finally:
        beam.conn.close()


def test_prefetch_diagnostics_distinguish_store_error_from_no_match():
    beam = RecallBeam()
    beam.conn.execute(
        "CREATE TABLE working_memory (content TEXT, importance REAL, timestamp TEXT, source TEXT, session_id TEXT)"
    )
    beam.recall = lambda **kwargs: (_ for _ in ()).throw(
        sqlite3.DatabaseError("private store path")
    )
    instance = _provider(beam)
    instance._prefetch_model_slots = lambda query, profile: ""

    assert instance.prefetch("a query", session_id="session-a") == ""
    diagnostics = instance.get_prefetch_diagnostics()
    assert diagnostics["last_error"] == "bank: DatabaseError"
    assert diagnostics["errors_by_source"] == {"bank": 1}
    assert "private store path" not in str(diagnostics)
    beam.conn.close()


def test_prefetch_cache_key_observes_engine_guard_and_confidence_flags():
    beam = RecallBeam(rows=[_row("User prefers brief summaries")])
    instance = _provider(beam)
    profile = provider_mod._resolve_profile("general")
    # LOCAL PATCH: the three engine recall/capture guards default on, so a value
    # exported in the caller's shell (for example 1 from a wrapper) made the
    # baseline arm equal to an explicit arm. Pin the whole guard set instead.
    guard_keys = {
        "MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS",
        "MNEMOSYNE_CAPTURE_TEMPORAL",
        "MNEMOSYNE_RECALL_CORRECTION_PRIORITY",
        "MNEMOSYNE_LABEL_STRICT_ABSTAIN",
        "MNEMOSYNE_RECALL_CONFIDENCE_ENABLED",
        "MNEMOSYNE_VEC_WEIGHT",
        "MNEMOSYNE_FTS_WEIGHT",
        "MNEMOSYNE_IMPORTANCE_WEIGHT",
        "MNEMOSYNE_AUTHOR_ID",
    }
    baseline = {key: value for key, value in os.environ.items() if key not in guard_keys}
    try:
        keys = []
        for env in (
            {},
            {"MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS": "1"},
            {"MNEMOSYNE_CAPTURE_TEMPORAL": "1"},
            {"MNEMOSYNE_RECALL_CORRECTION_PRIORITY": "1"},
            {"MNEMOSYNE_LABEL_STRICT_ABSTAIN": "0"},
            {"MNEMOSYNE_RECALL_CONFIDENCE_ENABLED": "1"},
            # LOCAL PATCH: P70 engine weight envs and author fallback are
            # render inputs when the profile leaves weights unset.
            {"MNEMOSYNE_VEC_WEIGHT": "0.9"},
            {"MNEMOSYNE_FTS_WEIGHT": "0.1"},
            {"MNEMOSYNE_IMPORTANCE_WEIGHT": "0.7"},
            {"MNEMOSYNE_AUTHOR_ID": "other-author"},
        ):
            with patch.dict(os.environ, {**baseline, **env}, clear=True):
                keys.append(instance._prefetch_cache_key("query", "session-a", profile))
        assert len(set(keys)) == len(keys), "each guard flag must produce a distinct cache key"
    finally:
        beam.conn.close()


def test_prefetch_relative_score_floor_drops_weak_distractor_and_keeps_multi_hits():
    strong = _row("Casey prefers pytest for Python testing", source="preference")
    strong.update(score=0.75, keyword_score=1.0, importance=0.95)
    peer = _row("Casey runs pytest with -q on pull requests", source="user")
    peer.update(score=0.65, keyword_score=0.80, importance=0.90)
    weak = _row("[USER] Yesterday I ran pytest checks", source="conversation")
    weak.update(score=0.40, keyword_score=0.45, importance=0.95)
    beam = RecallBeam(rows=[strong, peer, weak])
    instance = _provider(beam)
    instance._prefetch_model_slots = lambda query, profile: ""
    try:
        output = instance.prefetch("pytest testing preference", session_id="session-a")
        assert "Casey prefers pytest" in output
        assert "pytest with -q" in output
        assert "Yesterday I ran pytest" not in output
    finally:
        beam.conn.close()


def test_opt_in_recall_confidence_verdict_and_diagnostics():
    beam = RecallBeam()
    instance = _provider(beam)
    instance._shared_surface_read = False
    try:
        # Default off: response schema unchanged
        beam.rows = [
            {"id": "m1", "content": "Casey uses pytest", "score": 0.8, "keyword_score": 0.9}
        ]
        with patch.dict(os.environ, {"MNEMOSYNE_RECALL_CONFIDENCE_ENABLED": "0"}):
            default_resp = json.loads(instance._handle_recall({"query": "pytest"}))
        assert "confidence" not in default_resp

        with patch.dict(os.environ, {"MNEMOSYNE_RECALL_CONFIDENCE_ENABLED": "1"}):
            high_resp = json.loads(instance._handle_recall({"query": "Casey pytest"}))
            assert high_resp["confidence"]["band"] == "HIGH"
            assert high_resp["confidence"]["answerable"] is True

            beam.rows = [
                {
                    "id": "m2",
                    "content": "Unrelated gardening tip",
                    "score": 0.22,
                    "keyword_score": 0.1,
                }
            ]
            low_resp = json.loads(instance._handle_recall({"query": "Norsk Hydrokinetic turbines"}))
            assert low_resp["confidence"]["band"] == "LOW"
            assert low_resp["confidence"]["answerable"] is False

            beam.rows = []
            none_resp = json.loads(instance._handle_recall({"query": "unknown entity"}))
            assert none_resp["confidence"]["band"] == "NONE"
            assert none_resp["confidence"]["answerable"] is False

        diag = instance.get_prefetch_diagnostics()
        assert diag["recall_confidence_bands"] == {"HIGH": 1, "LOW": 1, "NONE": 1}
    finally:
        beam.conn.close()


# LOCAL PATCH: P62 recent-session continuity. Lexical overlap injects the newest
# session user rows; global rows, the disable flag, and the zero limit do not.
def test_prefetch_adds_lexically_connected_recent_session_user(monkeypatch):
    beam = RecallBeam()
    beam.conn.executescript(
        """
        CREATE TABLE working_memory (
            id TEXT, content TEXT, source TEXT, timestamp TEXT, importance REAL,
            trust_tier TEXT, scope TEXT, veracity TEXT, valid_until TEXT,
            superseded_by TEXT, session_id TEXT
        );
        CREATE TABLE memory_embeddings (memory_id TEXT, embedding_json TEXT)
        """
    )
    beam.conn.execute(
        "INSERT INTO working_memory VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "recent-user",
            "[USER] User prefers concise summaries",
            "conversation",
            "2026-11-27T10:00:00",
            0.65,
            "STATED",
            "session",
            "stated",
            None,
            None,
            "session-a",
        ),
    )
    beam.conn.execute(
        "INSERT INTO working_memory VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "earlier-user",
            "[USER] Earlier concise planning notes",
            "conversation",
            "2026-11-27T09:00:00",
            0.65,
            "STATED",
            "session",
            "stated",
            None,
            None,
            "session-a",
        ),
    )
    provider = _provider(beam)
    monkeypatch.delenv("MNEMOSYNE_PREFETCH_RECENT_USER", raising=False)
    monkeypatch.delenv("MNEMOSYNE_PREFETCH_RECENT_USER_LIMIT", raising=False)

    context = provider.prefetch("concise summaries", session_id="session-a")
    assert "User prefers concise summaries" in context
    assert "Earlier concise planning notes" in context
    assert provider.prefetch("unrelated topic", session_id="session-a") == ""

    beam.conn.execute("UPDATE working_memory SET scope='global'")
    assert provider.prefetch("concise summaries", session_id="session-a") == ""

    beam.conn.execute("UPDATE working_memory SET scope='session'")
    monkeypatch.setenv("MNEMOSYNE_PREFETCH_RECENT_USER", "0")
    assert provider.prefetch("concise summaries", session_id="session-a") == ""


# LOCAL PATCH: P62 semantic continuity admits a recent row that shares no token
# with the query once it clears the cosine gate, and stops when the gate is off.
def test_prefetch_recent_user_accepts_strong_semantic_similarity(monkeypatch):
    beam = RecallBeam()
    beam.conn.executescript(
        """
        CREATE TABLE working_memory (
            id TEXT, content TEXT, source TEXT, timestamp TEXT, importance REAL,
            trust_tier TEXT, scope TEXT, veracity TEXT, valid_until TEXT,
            superseded_by TEXT, session_id TEXT
        );
        CREATE TABLE memory_embeddings (memory_id TEXT, embedding_json TEXT);
        INSERT INTO working_memory VALUES (
            'semantic-user', '[USER] The schema rollout plan needs a backup window',
            'conversation', '2026-11-27T10:00:00', 0.65, 'STATED', 'session',
            'stated', NULL, NULL, 'session-a'
        );
        INSERT INTO memory_embeddings VALUES ('semantic-user', '[1, 0]')
        """
    )
    monkeypatch.delenv("MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY", raising=False)
    monkeypatch.setattr(provider_mod, "_prefetch_query_embedding", lambda _query: [1, 0])
    provider = _provider(beam)

    assert "schema rollout plan" in provider.prefetch(
        "database migration strategy", session_id="session-a"
    )
    monkeypatch.setenv("MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY", "0")
    assert provider.prefetch("database migration strategy", session_id="session-a") == ""


# LOCAL PATCH: P62 the 0.45 default is inclusive, bounded, and falls back on
# invalid or out-of-range configuration instead of raising.
def test_recent_user_semantic_similarity_default_boundaries_and_fallback(monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY", raising=False)
    assert provider_mod._prefetch_recent_user_similarity() == 0.45

    above = [0.46, (1 - 0.46**2) ** 0.5]
    below = [0.44, (1 - 0.44**2) ** 0.5]
    assert provider_mod._recent_user_semantically_related([1, 0], json.dumps(above))
    assert not provider_mod._recent_user_semantically_related([1, 0], json.dumps(below))

    for invalid in ("invalid", "-0.1", "1.1"):
        monkeypatch.setenv("MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY", invalid)
        assert provider_mod._prefetch_recent_user_similarity() == 0.45


# LOCAL PATCH: P62 the cached prefetch key includes every continuity knob, so a
# runtime toggle cannot serve a context rendered under different settings.
def test_prefetch_cache_observes_recent_user_changes():
    beam = RecallBeam(rows=[_row()])
    instance = _provider(beam)
    query = "What summaries do I prefer?"

    with patch.dict(
        os.environ,
        {"MNEMOSYNE_PREFETCH_CACHE_ENABLED": "1", "MNEMOSYNE_PREFETCH_RECENT_USER": "0"},
    ):
        instance.prefetch(query, session_id="session-a")
        os.environ["MNEMOSYNE_PREFETCH_RECENT_USER"] = "1"
        instance.prefetch(query, session_id="session-a")
        os.environ["MNEMOSYNE_PREFETCH_RECENT_USER_LIMIT"] = "2"
        instance.prefetch(query, session_id="session-a")
        os.environ["MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY"] = "0"
        instance.prefetch(query, session_id="session-a")

    assert beam.recall_calls == 4


# --------------------------------------------------------------------------- #
# LOCAL PATCH: P76 identity rows expire and can be superseded.
# --------------------------------------------------------------------------- #


def _identity_beam():
    beam = RecallBeam()
    beam.conn.executescript(
        """
        CREATE TABLE working_memory (
            id TEXT, content TEXT, source TEXT, timestamp TEXT, importance REAL,
            trust_tier TEXT, scope TEXT, veracity TEXT, valid_until TEXT,
            superseded_by TEXT, session_id TEXT
        )
        """
    )
    return beam


def _insert_identity(beam, memory_id, content, *, valid_until=None, superseded_by=None):
    beam.conn.execute(
        "INSERT INTO working_memory VALUES (?, ?, 'identity', ?, ?, 'STATED', "
        "'session', 'stated', ?, ?, 'session-a')",
        (
            memory_id,
            content,
            "2026-11-27T10:00:00",
            0.95,
            valid_until,
            superseded_by,
        ),
    )


def test_identity_fichas_respect_expiry_and_supersession(monkeypatch):
    beam = _identity_beam()
    _insert_identity(beam, "current", "The current nickname is Zephyr.")
    _insert_identity(
        beam,
        "expired-date",
        "The historical nickname is historicalZephyr.",
        valid_until="2018-02-01",
    )
    # Timestamp expiry, not day-only: a row that expired earlier today is gone.
    earlier_today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    _insert_identity(
        beam,
        "expired-today",
        "The morning nickname is morningZephyr.",
        valid_until=earlier_today.isoformat(),
    )
    _insert_identity(
        beam,
        "future-date-only",
        "The future nickname is futureZephyr.",
        valid_until="2099-11-01",
    )
    _insert_identity(
        beam,
        "superseded",
        "The replaced nickname is replacedZephyr.",
        superseded_by="current",
    )
    _insert_identity(
        beam,
        "expired-superseded",
        "The old nickname is oldZephyr.",
        valid_until="2018-02-01",
        superseded_by="current",
    )
    provider = _provider(beam)
    rows = provider._identity_fichas()
    contents = sorted(row["content"] for row in rows)
    assert contents == sorted(
        [
            "The current nickname is Zephyr.",
            "The future nickname is futureZephyr.",
        ]
    )
    rendered = provider._prefetch_identity([], provider_mod._resolve_profile("general"))
    assert "futureZephyr" in rendered
    assert "historicalZephyr" not in rendered
    assert "morningZephyr" not in rendered
    assert "replacedZephyr" not in rendered
    beam.conn.close()


def test_identity_fichas_legacy_schema_without_currency_columns():
    beam = RecallBeam()
    beam.conn.executescript(
        """
        CREATE TABLE working_memory (
            content TEXT, importance REAL, timestamp TEXT, source TEXT, session_id TEXT
        );
        INSERT INTO working_memory VALUES (
            'The legacy nickname is legacyZephyr.', 0.95, '2026-11-27T10:00:00',
            'identity', 'session-a'
        );
        """
    )
    provider = _provider(beam)
    assert [row["content"] for row in provider._identity_fichas()] == [
        "The legacy nickname is legacyZephyr."
    ]
    beam.conn.close()


# --------------------------------------------------------------------------- #
# LOCAL PATCH: P77 the recent-session fallback reuses the engine identifier
# guard per row instead of refilling an abstained recall result.
# --------------------------------------------------------------------------- #


def _recent_user_beam():
    beam = RecallBeam()
    beam.conn.executescript(
        """
        CREATE TABLE working_memory (
            id TEXT, content TEXT, source TEXT, timestamp TEXT, importance REAL,
            trust_tier TEXT, scope TEXT, veracity TEXT, valid_until TEXT,
            superseded_by TEXT, session_id TEXT
        );
        CREATE TABLE memory_embeddings (memory_id TEXT, embedding_json TEXT)
        """
    )
    return beam


def _insert_recent_user(beam, memory_id, content, timestamp="2026-11-27T10:00:00"):
    beam.conn.execute(
        "INSERT INTO working_memory VALUES (?, ?, 'conversation', ?, 0.65, "
        "'STATED', 'session', 'stated', NULL, NULL, 'session-a')",
        (memory_id, content, timestamp),
    )


def _stub_engine_identifier_guard(monkeypatch, matcher):
    """Install a fake engine beam module exposing the identifier guard."""
    import types

    package = types.ModuleType("mnemosyne")
    core = types.ModuleType("mnemosyne.core")
    beam = types.ModuleType("mnemosyne.core.beam")
    beam._recall_tokens = lambda text: tuple(text.split())
    if matcher is not None:
        beam._abstain_on_unknown_identifier = matcher
    package.core = core
    core.beam = beam
    monkeypatch.setitem(sys.modules, "mnemosyne", package)
    monkeypatch.setitem(sys.modules, "mnemosyne.core", core)
    monkeypatch.setitem(sys.modules, "mnemosyne.core.beam", beam)


def test_recent_session_fallback_reuses_engine_identifier_guard(monkeypatch):
    beam = _recent_user_beam()
    _insert_recent_user(beam, "subject", "[USER] perrin3ce6 takes coffee dark")
    _insert_recent_user(
        beam, "unrelated", "[USER] coffee at the office is free", timestamp="2026-11-27T10:05:00"
    )
    calls = []

    def matcher(tokens, contents):
        calls.append((tokens, tuple(contents)))
        return all("perrin3ce6" not in content for content in contents)

    _stub_engine_identifier_guard(monkeypatch, matcher)
    for key in (
        "MNEMOSYNE_PREFETCH_RECENT_USER",
        "MNEMOSYNE_PREFETCH_RECENT_USER_LIMIT",
        "MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS",
    ):
        monkeypatch.delenv(key, raising=False)
    rows = provider_mod._prefetch_recent_session_users(
        beam, "how do they take coffee for perrin3ce6?"
    )
    assert [row["id"] for row in rows] == ["subject"], rows
    assert len(calls) == 2, "each candidate row must be tested on its own content"
    assert {contents for _, contents in calls} == {
        ("[USER] perrin3ce6 takes coffee dark",),
        ("[USER] coffee at the office is free",),
    }
    beam.conn.close()


def test_recent_session_identifier_guard_honours_explicit_opt_out(monkeypatch):
    beam = _recent_user_beam()
    _insert_recent_user(beam, "unrelated", "[USER] coffee at the office is free")
    calls = []
    _stub_engine_identifier_guard(
        monkeypatch, lambda tokens, contents: calls.append(contents) or True
    )
    monkeypatch.setenv("MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS", "0")
    monkeypatch.delenv("MNEMOSYNE_PREFETCH_RECENT_USER", raising=False)
    rows = provider_mod._prefetch_recent_session_users(
        beam, "how do they take coffee for perrin3ce6?"
    )
    assert [row["id"] for row in rows] == ["unrelated"]
    assert calls == [], "an explicit opt-out must skip the guard"
    beam.conn.close()


def test_recent_session_identifier_guard_fails_safe(monkeypatch):
    # Engine not importable: keep the pre-P77 continuity behavior.
    for name in ("mnemosyne", "mnemosyne.core", "mnemosyne.core.beam"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "mnemosyne", None)
    assert (
        provider_mod._engine_identifier_abstains(
            "how do they take coffee for perrin3ce6?", "[USER] coffee at the office"
        )
        is False
    )
    # Engine without the guard function: same fallback.
    _stub_engine_identifier_guard(monkeypatch, None)
    assert (
        provider_mod._engine_identifier_abstains(
            "how do they take coffee for perrin3ce6?", "[USER] coffee at the office"
        )
        is False
    )


# --------------------------------------------------------------------------- #
# LOCAL PATCH: P78 the prefetch re-sort and dedup keep the engine's
# newest-correction-first order inside a correction group.
# --------------------------------------------------------------------------- #


def test_prefetch_preserves_newest_correction_through_quality_resort(monkeypatch):
    query = "amber731 deployment database"
    newest = {
        "id": "newest-correction",
        "content": "[USER] Correction: the amber731 deployment database is MariaDB.",
        "source": "conversation",
        "score": 0.55,
        "keyword_score": 0.9,
        "fts_score": 0.9,
        "importance": 0.5,
        "timestamp": "2026-11-27T10:05:00",
        "correction_group": "the amber731 deployment database",
        "correction_rank": 0,
    }
    older = {
        "id": "older-correction",
        "content": "Correction: the amber731 deployment database is SQLite.",
        "source": "preference",
        "score": 0.55,
        "keyword_score": 0.9,
        "fts_score": 0.9,
        "importance": 0.9,
        "timestamp": "2026-11-27T10:00:00",
        "correction_group": "the amber731 deployment database",
        "correction_rank": 1,
    }
    beam = RecallBeam(rows=[newest, older])
    provider = _provider(beam)
    # The raw [USER] row has lower source quality than the distilled row, so the
    # quality-adjusted sort alone would put SQLite first.
    assert provider_mod._prefetch_adjusted_score(older) > provider_mod._prefetch_adjusted_score(
        newest
    )
    context = provider.prefetch(query, session_id="session-a")
    assert "MariaDB" in context and "SQLite" in context
    assert context.index("MariaDB") < context.index("SQLite")
    beam.conn.close()


def test_prefetch_relative_floor_keeps_newest_correction_of_surviving_group():
    query = "amber731 deployment database"
    newest = {
        "id": "newest-correction",
        "content": "[USER] Correction: the amber731 deployment database is MariaDB.",
        "source": "conversation",
        "score": 0.05,
        "keyword_score": 0.9,
        "fts_score": 0.9,
        "importance": 0.9,
        "timestamp": "2026-11-27T10:05:00",
        "correction_group": "the amber731 deployment database",
        "correction_rank": 0,
    }
    older = {
        "id": "older-correction",
        "content": "Correction: the amber731 deployment database is SQLite.",
        "source": "preference",
        "score": 0.9,
        "keyword_score": 0.9,
        "fts_score": 0.9,
        "importance": 0.9,
        "timestamp": "2026-11-27T10:00:00",
        "correction_group": "the amber731 deployment database",
        "correction_rank": 1,
    }
    profile = provider_mod._resolve_profile("general")
    cutoff = provider_mod._prefetch_adjusted_score(older) * profile.min_relative_score
    assert provider_mod._prefetch_adjusted_score(newest) < cutoff
    beam = RecallBeam(rows=[newest, older])
    provider = _provider(beam)
    context = provider.prefetch(query, session_id="session-a")
    assert "MariaDB" in context and "SQLite" in context
    assert context.index("MariaDB") < context.index("SQLite")
    beam.conn.close()


def test_prefetch_dedup_keeps_newer_correction_variant():
    older = {
        "content": "Correction: the backup retention policy for the amber731 deployment is thirty days.",
        "correction_group": "the backup retention policy for the amber731 deployment",
        "correction_rank": 1,
    }
    newer = {
        "content": "Correction: the backup retention policy for the amber731 deployment is ninety days.",
        "correction_group": "the backup retention policy for the amber731 deployment",
        "correction_rank": 0,
    }
    kept = provider_mod._semantic_dedup_prefetch([older, newer])
    assert [row["correction_rank"] for row in kept] == [0]
    # Without engine correction metadata the first variant still wins.
    assert provider_mod._semantic_dedup_prefetch(
        [{"content": older["content"]}, {"content": newer["content"]}]
    ) == [{"content": older["content"]}]


# --------------------------------------------------------------------------- #
# LOCAL PATCH: P63 open loops — task:progress slots injected into every
# prefetch, query-independent, overdue first.
# --------------------------------------------------------------------------- #
class FakeCanonical:
    """Minimal CanonicalStore stand-in: list() filtered by category."""

    def __init__(self, rows=None):
        self.rows = list(rows or [])

    def list(self, owner_id, category=None):
        return [r for r in self.rows if category is None or r.get("category") == category]


def _loop_row(task, state, meta=None, category="task:progress", **timestamps):
    body = state
    if meta:
        body += "\n" + json.dumps(meta)
    row = {
        "category": category,
        "name": task,
        "body": body,
        # P69: default to today so the age filter never expires these fixtures.
        "created_at": time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime()),
    }
    row.update(timestamps)
    return row


def _days_ago(days):
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _loops_provider(beam, rows):
    beam.canonical = FakeCanonical(rows)
    instance = _provider(beam)
    # P68: open loops are injected only when the agent can close them.
    instance._configured_tool_names = lambda: {"mnemosyne_task_progress"}
    return instance


def test_open_loops_not_injected_when_no_tool_can_close_them(tmp_path):
    beam = RecallBeam(rows=[])
    instance = _loops_provider(beam, [_loop_row("orphan-task", "Work", {"status": "open"})])
    instance._configured_tool_names = lambda: {"mnemosyne_remember", "mnemosyne_recall"}
    with patch.dict(os.environ, _no_cache_env()):
        assert instance.prefetch("hi", session_id="session-a") == ""
    # The store is still readable: only the injection is gated.
    with patch.dict(os.environ, _no_cache_env()):
        instance._configured_tool_names = lambda: {"mnemosyne_task_progress"}
        assert "orphan-task" in instance.prefetch("hi", session_id="session-a")
    beam.conn.close()


def _no_cache_env():
    return {
        "MNEMOSYNE_PREFETCH_CACHE_ENABLED": "0",
        "MNEMOSYNE_PREFETCH_OPEN_LOOPS": "1",
        "MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS": "30",
    }


def test_open_loops_injected_on_generic_opener_overdue_first(tmp_path):
    beam = RecallBeam(rows=[])
    instance = _loops_provider(
        beam,
        [
            _loop_row("future-task", "Future work", {"status": "open", "due": "2999-12-31"}),
            _loop_row("overdue-task", "Overdue work", {"status": "open", "due": "2000-01-01"}),
            _loop_row("undated-task", "Undated work", {"status": "open"}),
        ],
    )
    with patch.dict(os.environ, _no_cache_env()):
        rendered = instance.prefetch("hi", session_id="session-a")
    assert "## Mnemosyne Open Loops" in rendered
    assert rendered.index("overdue-task") < rendered.index("future-task")
    assert rendered.index("future-task") < rendered.index("undated-task")
    assert "[OVERDUE] overdue-task: Overdue work" in rendered
    assert "[due 2999-12-31] future-task: Future work" in rendered
    assert "[no due date] undated-task: Undated work" in rendered
    beam.conn.close()


def test_open_loops_skip_closed_and_no_status_reads_open(tmp_path):
    beam = RecallBeam(rows=[])
    instance = _loops_provider(
        beam,
        [
            _loop_row("done-task", "Finished work", {"status": "done"}),
            _loop_row("cancelled-task", "Dropped work", {"status": "Cancelled"}),
            _loop_row("legacy-task", "Old work with no metadata"),
        ],
    )
    with patch.dict(os.environ, _no_cache_env()):
        rendered = instance.prefetch("hi", session_id="session-a")
    assert "done-task" not in rendered
    assert "cancelled-task" not in rendered
    assert "legacy-task" in rendered
    beam.conn.close()


def test_open_loops_empty_is_noop_and_env_disables(tmp_path):
    beam = RecallBeam(rows=[])
    instance = _loops_provider(beam, [])
    with patch.dict(os.environ, _no_cache_env()):
        assert instance.prefetch("hi", session_id="session-a") == ""

    instance = _loops_provider(beam, [_loop_row("some-task", "Some work", {"status": "open"})])
    with patch.dict(os.environ, {**_no_cache_env(), "MNEMOSYNE_PREFETCH_OPEN_LOOPS": "0"}):
        assert instance.prefetch("hi", session_id="session-a") == ""
    beam.conn.close()


def test_open_loops_limit_caps_and_zero_disables(tmp_path):
    rows = [_loop_row(f"task-{i}", f"Work {i}", {"status": "open"}) for i in range(4)]
    beam = RecallBeam(rows=[])
    instance = _loops_provider(beam, rows)
    with patch.dict(os.environ, {**_no_cache_env(), "MNEMOSYNE_PREFETCH_OPEN_LOOPS_LIMIT": "1"}):
        rendered = instance.prefetch("hi", session_id="session-a")
    assert rendered.count("task-") == 1

    with patch.dict(os.environ, {**_no_cache_env(), "MNEMOSYNE_PREFETCH_OPEN_LOOPS_LIMIT": "0"}):
        assert instance.prefetch("hi", session_id="session-a") == ""
    beam.conn.close()


def test_open_loops_dedup_against_bank_recall(tmp_path):
    beam = RecallBeam(rows=[_row("PR #75 pull is waiting for review", "conversation")])
    instance = _loops_provider(
        beam, [_loop_row("pr-task", "PR #75 pull is waiting for review", {"status": "open"})]
    )
    with patch.dict(os.environ, _no_cache_env()):
        rendered = instance.prefetch("PR #75 pull status", session_id="session-a")
    assert rendered.count("PR #75 pull is waiting for review") == 1
    beam.conn.close()


def test_open_loops_next_step_rendered(tmp_path):
    beam = RecallBeam(rows=[])
    instance = _loops_provider(
        beam,
        [
            _loop_row(
                "gateway-task",
                "Restart the Hermes gateway",
                {"status": "open", "next_step": "run hermes gateway restart"},
            )
        ],
    )
    with patch.dict(os.environ, _no_cache_env()):
        rendered = instance.prefetch("hi", session_id="session-a")
    assert "next: run hermes gateway restart" in rendered
    beam.conn.close()


def test_split_task_progress_body_parsing():
    assert provider_mod._split_task_progress_body("") == ("", {})
    assert provider_mod._split_task_progress_body("plain state") == ("plain state", {})
    assert provider_mod._split_task_progress_body(
        'state line\n{"status": "open", "due": "2026-12-31"}'
    ) == ("state line", {"status": "open", "due": "2026-12-31"})
    # A trailing line that is not a JSON object is state, not metadata.
    assert provider_mod._split_task_progress_body("state\n[1, 2]") == ("state\n[1, 2]", {})
    assert provider_mod._open_loop_due({"due": "2026-12-31"}) == "2026-12-31"
    assert provider_mod._open_loop_due({"due_date": "2027-01-15"}) == "2027-01-15"
    assert provider_mod._open_loop_due({"due": "tomorrow"}) == ""
    assert provider_mod._open_loop_due({}) == ""


def test_open_loops_stale_undated_loops_expire(tmp_path):
    beam = RecallBeam(rows=[])
    instance = _loops_provider(
        beam,
        [
            _loop_row("stale-task", "Stale work", {"status": "open"}, created_at=_days_ago(31)),
            _loop_row("active-task", "Active work", {"status": "open"}, created_at=_days_ago(10)),
            _loop_row(
                "boundary-task", "Boundary work", {"status": "open"}, created_at=_days_ago(30)
            ),
        ],
    )
    with patch.dict(os.environ, _no_cache_env()):
        rendered = instance.prefetch("hi", session_id="session-a")
    assert "stale-task" not in rendered
    assert "active-task" in rendered
    assert "boundary-task" in rendered, "the 30-day boundary is still active"

    instance = _loops_provider(
        beam, [_loop_row("only-stale", "Old work", {"status": "open"}, created_at=_days_ago(45))]
    )
    with patch.dict(os.environ, _no_cache_env()):
        assert instance.prefetch("hi", session_id="session-a") == ""
    beam.conn.close()


def test_open_loops_dated_loops_survive_age_and_invalid_due_does_not(tmp_path):
    today = time.strftime("%Y-%m-%d", time.gmtime())
    beam = RecallBeam(rows=[])
    instance = _loops_provider(
        beam,
        [
            _loop_row(
                "overdue-task",
                "Overdue",
                {"status": "open", "due": "2000-01-01"},
                created_at=_days_ago(90),
            ),
            _loop_row(
                "today-task", "Today", {"status": "open", "due": today}, created_at=_days_ago(90)
            ),
            _loop_row(
                "future-task",
                "Future",
                {"status": "open", "due": "2999-12-31"},
                created_at=_days_ago(90),
            ),
            _loop_row(
                "invalid-due-task",
                "Invalid",
                {"status": "open", "due": "2026-99-99"},
                created_at=_days_ago(90),
            ),
            _loop_row(
                "word-due-task",
                "Word",
                {"status": "open", "due": "tomorrow"},
                created_at=_days_ago(90),
            ),
        ],
    )
    with patch.dict(os.environ, _no_cache_env()):
        rendered = instance.prefetch("hi", session_id="session-a")
    assert "overdue-task" in rendered
    assert "today-task" in rendered
    assert "future-task" in rendered
    assert "invalid-due-task" not in rendered
    assert "word-due-task" not in rendered
    beam.conn.close()


def test_open_loop_updated_date_precedence_fallback_and_fail_safe():
    fn = provider_mod._open_loop_updated_date
    assert fn({"updated_at": "2026-05-01T10:00:00Z"}, {"last_updated": "2026-04-01"}) == date(
        2026, 5, 1
    )
    # Authoritative store valid_from beats agent-supplied metadata last_updated.
    assert fn({"valid_from": "2026-03-01"}, {"last_updated": "2026-04-01"}) == date(2026, 3, 1)
    assert fn({"created_at": "2026-02-01"}, {"last_updated": "2026-04-01"}) == date(2026, 4, 1)
    assert fn({"valid_from": "2026-03-01", "created_at": "2026-02-01"}, {}) == date(2026, 3, 1)
    assert fn({"created_at": "2026-02-01 08:30:00"}, {}) == date(2026, 2, 1)
    assert fn({"created_at": "2026-02-01T23:30:00-05:00"}, {}) == date(2026, 2, 2)
    assert fn({"created_at": datetime(2026, 2, 1, 23, tzinfo=UTC)}, {}) == date(2026, 2, 1)
    # Malformed or extreme out-of-range fields fall through safely instead of raising.
    assert fn({"updated_at": "not-a-date", "created_at": "2026-02-01"}, {}) == date(2026, 2, 1)
    assert fn({"updated_at": "   ", "created_at": "2026-02-01"}, {}) == date(2026, 2, 1)
    assert fn({"created_at": "9999-12-31T23:59:59-14:00"}, {}) is None
    assert fn({"created_at": "0001-01-01T00:00:00+14:00"}, {}) is None
    assert fn({}, {}) is None


def test_open_loops_kept_when_no_timestamp_exists(tmp_path):
    row = _loop_row("undated-row", "No timestamp", {"status": "open"})
    row.pop("created_at")
    beam = RecallBeam(rows=[])
    instance = _loops_provider(beam, [row])
    with patch.dict(os.environ, _no_cache_env()):
        assert "undated-row" in instance.prefetch("hi", session_id="session-a")
    beam.conn.close()


def test_open_loops_max_age_days_configuration(monkeypatch):
    fn = provider_mod._prefetch_open_loops_max_age_days
    monkeypatch.delenv("MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS", raising=False)
    assert fn() == 30
    for disabled in ("0", "off", "false", "disabled", "OFF", "No", "none"):
        monkeypatch.setenv("MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS", disabled)
        assert fn() == 0
    monkeypatch.setenv("MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS", "7")
    assert fn() == 7
    monkeypatch.setenv("MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS", "-5")
    assert fn() == 0
    monkeypatch.setenv("MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS", "garbage")
    assert fn() == 30


def test_open_loops_custom_window_and_disable(tmp_path):
    beam = RecallBeam(rows=[])
    instance = _loops_provider(
        beam, [_loop_row("ten-day-task", "Ten days", {"status": "open"}, created_at=_days_ago(10))]
    )
    with patch.dict(
        os.environ, {**_no_cache_env(), "MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS": "7"}
    ):
        assert "ten-day-task" not in instance.prefetch("hi", session_id="session-a")
    with patch.dict(
        os.environ, {**_no_cache_env(), "MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS": "0"}
    ):
        assert "ten-day-task" in instance.prefetch("hi", session_id="session-a")
    beam.conn.close()


def test_prefetch_cache_key_observes_open_loops_max_age():
    beam = RecallBeam(rows=[_row()])
    instance = _provider(beam)
    profile = provider_mod._resolve_profile("general")
    try:
        keys = []
        for value in (None, "7", "0"):
            env = {} if value is None else {"MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS": value}
            with patch.dict(os.environ, env, clear=False):
                if value is None:
                    os.environ.pop("MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS", None)
                keys.append(instance._prefetch_cache_key("query", "session-a", profile))
        assert len(set(keys)) == len(keys), (
            "each staleness window must produce a distinct cache key"
        )
    finally:
        beam.conn.close()


def test_prefetch_cache_key_observes_open_loops_tool_gate():
    beam = RecallBeam(rows=[_row()])
    instance = _provider(beam)
    profile = provider_mod._resolve_profile("general")
    try:
        instance.has_tool = lambda _name: False
        without_tool = instance._prefetch_cache_key("query", "session-a", profile)
        instance.has_tool = lambda _name: True
        with_tool = instance._prefetch_cache_key("query", "session-a", profile)
        assert with_tool is not None and without_tool is not None
        assert with_tool != without_tool, (
            "closable open-loops gate must produce a distinct cache key"
        )

        def _raising_has_tool(_name):
            raise RuntimeError("tool config unavailable")

        instance.has_tool = _raising_has_tool
        gated = instance._prefetch_cache_key("query", "session-a", profile)
        assert gated == without_tool, "a failing tool check must key as not closable"
    finally:
        beam.conn.close()


def test_open_loops_store_failure_is_silent(tmp_path):
    class RaisingCanonical:
        def list(self, owner_id, category=None):
            raise RuntimeError("canonical store unavailable")

    beam = RecallBeam(rows=[])
    beam.canonical = RaisingCanonical()
    instance = _provider(beam)
    with patch.dict(os.environ, _no_cache_env()):
        assert instance.prefetch("hi", session_id="session-a") == ""
    beam.conn.close()
