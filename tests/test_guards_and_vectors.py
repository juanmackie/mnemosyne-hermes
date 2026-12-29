"""Tests for v4 precision guards, secret redaction, unified CRUD, prefetch, and lazy vectors."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mnemosyne_lite.guards import (
    apply_correction_priority,
    extract_correction_group,
    extract_identifiers,
    extract_valid_until,
    is_historical_query,
    matches_all_identifiers,
)
from mnemosyne_lite.redact import REDACTED, redact_capture_secrets, redact_metadata
from mnemosyne_lite.storage import PythonMemoryStorage


def test_identifier_abstention_boundaries_and_exemptions():
    assert extract_identifiers("check copper12 on srv_zx99a1") == ("copper12", "srv_zx99a1")
    # Bare years/dates and ordinary English words with hex endings never trigger
    assert extract_identifiers("replaced embedded interface on 2026-06-01 in 2031") == ()
    assert matches_all_identifiers("copper12", ["assigned to copper12-01"]) is True
    assert matches_all_identifiers("copper12", ["assigned to srv_copper12"]) is True
    assert matches_all_identifiers("copper12", ["assigned to copper120"]) is False


def test_temporal_expiry_parsing_and_recall_filtering():
    assert extract_valid_until("Release scheduled on 2026-06-01") is None
    past = extract_valid_until("Temporary code 1234 until 2020-01-01")
    future = extract_valid_until("Badge 5678 valid through 2099-12-31")
    assert past is not None and past < time.time()
    assert future is not None and future > time.time()

    with tempfile.TemporaryDirectory() as d:
        s = PythonMemoryStorage(str(Path(d) / "t.db"))
        try:
            s.remember("Temporary badge 1234 until 2020-01-01", "ns", 5)
            s.remember("Active badge 5678 valid through 2099-12-31", "ns", 5)
            active = s.recall("badge", namespace="ns")
            assert len(active) == 1 and "5678" in active[0]["content"]
            all_rows = s.recall("badge", namespace="ns", include_expired=True)
            assert len(all_rows) == 2
        finally:
            s.close()


def test_correction_priority_and_historical_bypass():
    assert extract_correction_group("Correction: deploy window is Wednesday") == "deploy window"
    assert extract_correction_group("[USER] Actually, the port is 8080") == "the port"
    assert is_historical_query("what was the deploy window?") is False
    assert is_historical_query("what was the deploy window previously?") is True

    rows = [
        {"id": "1", "content": "The deploy window is Tuesday.", "created_at": 100.0},
        {
            "id": "2",
            "content": "Correction: The deploy window is Wednesday.",
            "correction_group": "the deploy window",
            "created_at": 200.0,
        },
    ]
    assert [r["id"] for r in apply_correction_priority(rows, "deploy window")] == ["2", "1"]
    assert [
        r["id"] for r in apply_correction_priority(rows, "what was the deploy window previously?")
    ] == ["1", "2"]


def test_url_userinfo_and_metadata_redaction():
    url_out = redact_capture_secrets("Connect via https://alice:s3cr3tPass@db.internal:5432/app")
    assert "s3cr3tPass" not in url_out and "db.internal:5432/app" in url_out and REDACTED in url_out
    at_pw = redact_capture_secrets("Connect via https://alice:p@ssword@db.internal:5432/app")
    assert "p@ssword" not in at_pw and "db.internal:5432/app" in at_pw
    json_out = redact_capture_secrets('Config: {"password": "hunter2_secret", "host": "db1"}')
    assert "hunter2_secret" not in json_out and "db1" in json_out
    camel = "ThisIsAVeryLongCamelCaseIdentifierNameForTesting"
    assert redact_capture_secrets(camel) == camel
    # A digit later on the same line must not make a pure-alpha token redact.
    camel_with_later_digit = f"{camel} 1"
    assert redact_capture_secrets(camel_with_later_digit) == camel_with_later_digit
    # High-entropy mixed token with digits/symbols is still redacted.
    mixed = "aB3dE5gH7jK9mN1pQ3rS5tU7vW9xY1zA+/"
    assert redact_capture_secrets(f"blob {mixed} end") == f"blob {REDACTED} end"
    # Linear-time guard: repeated long pure-alpha chunks must not backtrack O(n^2).
    import time

    long_alpha = ("a" * 40 + " ") * 1200
    t0 = time.perf_counter()
    assert redact_capture_secrets(long_alpha) == long_alpha
    assert (time.perf_counter() - t0) < 0.1
    meta = {
        "opaque_id": "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8",
        "password": "hunter2_direct_value",
        "api_key": "abc12345",
        "note": "used api_key='super-secret-value-12345' in staging",
        "nested": [{"url": "postgres://admin:hunter2@host/db"}],
    }
    clean = redact_metadata(meta)
    assert isinstance(clean, dict)
    assert clean["opaque_id"] == meta["opaque_id"]  # single-token opaque id preserved
    assert clean["password"] == REDACTED
    assert clean["api_key"] == REDACTED
    assert "super-secret-value-12345" not in str(clean["note"])
    assert "hunter2" not in str(clean["nested"])


def test_context_redaction_and_scope_before_limit_and_tech_terms():
    assert extract_identifiers("How does sqlite3 handle base64 and sha256?") == ()
    with tempfile.TemporaryDirectory() as d:
        s = PythonMemoryStorage(str(Path(d) / "c.db"))
        try:
            s.remember("normal fact", "ns", 5, context="api_key=ghp_1234567890abcdefghij123456")
            rows = s.list_memories("ns")
            assert "ghp_1234567890abcdefghij123456" not in str(rows[0]["context"])
            assert REDACTED in str(rows[0]["context"])

            # Scope filter must run before LIMIT
            s.remember("session alpha target", "ns", 5, scope="session", session_id="s1")
            for i in range(6):
                s.remember(f"global alpha noise {i}", "ns", 9, scope="global", session_id="other")
            scoped = s.recall(
                "alpha", namespace="ns", max_results=5, session_id="s1", scope="session"
            )
            assert len(scoped) == 1 and "session alpha target" in scoped[0]["content"]
        finally:
            s.close()


def test_unified_crud_visibility_prefetch_and_supersedes():
    with tempfile.TemporaryDirectory() as d:
        s = PythonMemoryStorage(str(Path(d) / "u.db"))
        try:
            g = s.remember(
                "User is Juan", "ns", 9, kind="identity", scope="global", session_id="s1"
            )
            p1 = s.remember("Private draft in s1", "ns", 5, scope="session", session_id="s1")
            s.remember(
                "Open task: finish migration",
                "ns",
                7,
                kind="open_loop",
                scope="session",
                session_id="s1",
            )
            s.remember(
                "Raw tool dump",
                "ns",
                5,
                kind="turn",
                scope="session",
                session_id="s1",
                source="conversation_tool",
            )
            s.remember(
                "User turn about migration",
                "ns",
                5,
                kind="turn",
                scope="session",
                session_id="s1",
                source="conversation",
            )

            # Cross-session isolation
            assert s.get_memory(p1["id"], session_id="s2") is None
            assert s.get_memory(g["id"], session_id="s2") is not None
            assert s.forget_memory(p1["id"], session_id="s2") is False

            # Update & supersede
            upd = s.update_memory(
                p1["id"], content="Updated draft in s1", importance=8, session_id="s1"
            )
            assert (
                upd is not None
                and upd["content"] == "Updated draft in s1"
                and upd["importance"] == 8
            )
            p2 = s.remember(
                "Final draft in s1", "ns", 9, scope="session", session_id="s1", supersedes=p1["id"]
            )
            assert p2["success"] is True
            recalled = s.recall("draft", namespace="ns", session_id="s1")
            assert [r["id"] for r in recalled] == [p2["id"]]

            # Single-query prefetch excludes raw tool captures by default
            ctx = s.prefetch_context("migration", session_id="s1", namespace="ns")
            assert any("Juan" in r["content"] for r in ctx["identity"])
            assert any("finish migration" in r["content"] for r in ctx["open_loops"])
            assert all("Raw tool dump" not in r["content"] for r in ctx["recent_turns"])
            assert any("User turn" in r["content"] for r in ctx["recent_turns"])
        finally:
            s.close()


def test_vectors_are_lazy_and_read_only_when_absent():
    # Importing storage must NOT load mnemosyne_lite.vectors
    code = "import sys, mnemosyne_lite.storage; assert 'mnemosyne_lite.vectors' not in sys.modules"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    with tempfile.TemporaryDirectory() as d:
        s = PythonMemoryStorage(str(Path(d) / "v.db"))
        try:
            a = s.remember("alpha topic", "ns", 5)
            b = s.remember("beta topic", "ns", 5)
            # vector_search before any store_vector returns [] without creating table
            assert s.vector_search([1.0, 0.0, 0.0], namespace="ns") == []
            assert (
                s._conn()
                .execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vectors'")
                .fetchone()
                is None
            )
            assert s.store_vector(a["id"], [1.0, 0.0, 0.0]) is True
            assert s.store_vector(b["id"], [0.0, 1.0, 0.0]) is True
            hits = s.vector_search([0.95, 0.05, 0.0], namespace="ns", max_results=2)
            assert [h["id"] for h in hits] == [a["id"], b["id"]]
            assert hits[0]["score"] > 0.9
            assert s.forget_memory(a["id"]) is True
            hits_after = s.vector_search([1.0, 0.0, 0.0], namespace="ns", max_results=2)
            assert [h["id"] for h in hits_after] == [b["id"]]
        finally:
            s.close()
