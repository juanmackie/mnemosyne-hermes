"""Lite MCP surface checks (src/mnemosyne_lite/mcp.py + tools.py).

The standalone MCP server is a public surface, and it opens its store once,
before the request loop. These checks pin the two things that fail in practice:
a request round trip that must reach the store, and a misconfigured path that
must fail loudly instead of being fabricated or mutated.

    python tests/test_lite_mcp.py
    pytest tests/test_lite_mcp.py
"""

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import mnemosyne_lite  # noqa: E402
from mnemosyne_lite.mcp import serve  # noqa: E402
from mnemosyne_lite.storage import (  # noqa: E402
    PythonMemoryStorage,
    StorageError,
    StorageSchemaError,
)
from mnemosyne_lite.tools import tool_schemas  # noqa: E402
from mnemosyne_lite.tooltable import ALIASES  # noqa: E402


def test_lite_tool_table_contract_is_stable():
    assert [tool["name"] for tool in tool_schemas()] == [
        "mnemosyne_memory_search",
        "mnemosyne_memory_remember",
        "mnemosyne_prefetch",
        "mnemosyne_sync_turn",
    ]
    assert ALIASES == {
        "mnemosyne_remember": "mnemosyne_memory_remember",
        "mnemosyne_recall": "mnemosyne_memory_search",
    }


def _serve(db_path, requests):
    stdin = io.StringIO("".join(json.dumps(r) + "\n" for r in requests))
    stdout = io.StringIO()
    serve(db_path, stdin=stdin, stdout=stdout)
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


def _new_store(d):
    db = os.path.join(d, "mcp.db")
    PythonMemoryStorage(db).close()
    return db


def test_round_trip_over_the_mcp_protocol():
    with tempfile.TemporaryDirectory() as d:
        db = _new_store(d)
        responses = _serve(
            db,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                },
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "mnemosyne_memory_remember",
                        "arguments": {
                            "content": "the user prefers local storage",
                            "namespace": "ns",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "mnemosyne_memory_search",
                        "arguments": {"query": "local storage", "namespace": "ns"},
                    },
                },
            ],
        )
        assert [r["id"] for r in responses] == [1, 2, 3, 4, 5], responses
        # This server is the lite surface: it must not announce itself as the
        # engine (`mnemosyne`) and must not carry a hand-written version.
        server_info = responses[0]["result"]["serverInfo"]
        assert server_info["name"] == "mnemosyne-lite", server_info
        assert server_info["version"] == mnemosyne_lite.__version__, server_info
        names = [t["name"] for t in responses[2]["result"]["tools"]]
        assert "mnemosyne_memory_search" in names and "mnemosyne_memory_remember" in names
        assert responses[3]["result"]["isError"] is False
        found = responses[4]["result"]["structuredContent"]
        assert found["count"] == 1, found
        assert found["results"][0]["content"] == "the user prefers local storage"


def test_notifications_and_unknown_methods():
    with tempfile.TemporaryDirectory() as d:
        db = _new_store(d)
        responses = _serve(
            db,
            [
                {"jsonrpc": "2.0", "method": "notifications/initialized"},  # no id -> no reply
                {"jsonrpc": "2.0", "id": 7, "method": "does/not/exist"},
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "not_a_tool", "arguments": {}},
                },
            ],
        )
        assert len(responses) == 2, responses  # the notification was silent
        assert responses[0]["error"]["code"] == -32601
        assert responses[1]["result"]["isError"] is True
        assert "Unknown tool" in responses[1]["result"]["content"][0]["text"]


def test_missing_store_is_refused_not_fabricated():
    with tempfile.TemporaryDirectory() as d:
        missing = os.path.join(d, "nested", "missing.db")
        try:
            serve(missing, stdin=io.StringIO(""), stdout=io.StringIO())
        except StorageError as e:
            assert "nothing was created" in str(e)
        else:
            raise AssertionError("the server fabricated a store at a missing path")
        assert not os.path.exists(missing)


def test_foreign_store_is_refused_byte_identically():
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "foreign.db")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT, created_at REAL)")
        conn.execute("INSERT INTO memories VALUES ('a', 'not ours', 1.0)")
        conn.commit()
        conn.close()
        with open(db, "rb") as fh:
            before = hashlib.sha256(fh.read()).hexdigest()
        try:
            serve(db, stdin=io.StringIO(""), stdout=io.StringIO())
        except StorageSchemaError:
            pass
        else:
            raise AssertionError("the server accepted a foreign database")
        with open(db, "rb") as fh:
            after = hashlib.sha256(fh.read()).hexdigest()
        assert after == before, "file was modified"


def test_count_read_failures_are_mcp_errors_after_successful_recall():
    """A failed total query must not turn a successful recall into an exact count."""
    for method_name in ("count_matching", "count"):
        with tempfile.TemporaryDirectory() as d:
            db = _new_store(d)
            storage = PythonMemoryStorage(db)
            storage.remember("the user prefers local storage", "ns", 5)
            storage.close()
            request = {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "mnemosyne_memory_search",
                    "arguments": {"query": "local storage", "namespace": "ns", "max_results": 1},
                },
            }
            with patch.object(
                PythonMemoryStorage,
                method_name,
                side_effect=StorageError(f"{method_name} read failed"),
            ):
                response = _serve(db, [request])[0]["result"]
            assert response["isError"] is True, response
            assert f"{method_name} read failed" in response["content"][0]["text"]


def test_search_skips_total_query_when_limit_not_reached():
    """Fewer hits than the limit is already an exact total; do not recount."""
    with tempfile.TemporaryDirectory() as d:
        db = _new_store(d)
        storage = PythonMemoryStorage(db)
        storage.remember("the user prefers local storage", "ns", 5)
        storage.close()
        request = {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "mnemosyne_memory_search",
                "arguments": {"query": "local storage", "namespace": "ns"},
            },
        }
        with patch.object(
            PythonMemoryStorage,
            "count_matching",
            side_effect=AssertionError("count_matching must not run when the limit is not reached"),
        ):
            response = _serve(db, [request])[0]["result"]
        assert response["isError"] is False, response
        data = response["structuredContent"]
        assert data["total"] == 1, data
        assert data["count"] == 1, data


def test_tools_list_describes_the_store_once():
    """One store summary per listing, not one per tool."""
    with tempfile.TemporaryDirectory() as d:
        db = _new_store(d)
        calls = []
        request = {"jsonrpc": "2.0", "id": 14, "method": "tools/list"}
        with patch(
            "mnemosyne_lite.mcp._dataset_suffix",
            side_effect=lambda storage: calls.append(storage) or "",
        ):
            responses = _serve(db, [request])
        assert responses[0]["result"]["tools"], responses
        assert len(calls) == 1, calls


def test_no_match_search_is_a_successful_empty_mcp_result():
    with tempfile.TemporaryDirectory() as d:
        db = _new_store(d)
        request = {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "mnemosyne_memory_search",
                "arguments": {"query": "no such memory"},
            },
        }
        response = _serve(db, [request])[0]["result"]
        assert response["isError"] is False, response
        result = response["structuredContent"]
        assert result["count"] == 0 and result["total"] == 0, result
        assert "shown 0 of 0" in result["text"], result


def test_sync_turn_retry_over_mcp_is_one_memory_and_leaks_no_secret():
    """A retried turn is captured once, and its credential never comes back."""
    with tempfile.TemporaryDirectory() as d:
        db = _new_store(d)
        secret = "aB3dE5gH7jK9mN2pQ4rS6tU8vW0xY1zA3bC5"

        def sync(request_id):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {
                    "name": "mnemosyne_sync_turn",
                    "arguments": {"user_text": f"rotate the webhook token={secret}"},
                },
            }

        first, retry = [r["result"] for r in _serve(db, [sync(1), sync(2)])]
        assert first["isError"] is False, first
        captured = first["structuredContent"]
        duplicate = retry["structuredContent"]
        assert captured["status"] == "captured", captured
        assert duplicate["status"] == "duplicate", duplicate
        assert duplicate["synced"] is False
        assert duplicate["source_memory_id"] == captured["source_memory_id"]

        storage = PythonMemoryStorage(db)
        try:
            assert storage.count() == 1
        finally:
            storage.close()

        search = _serve(
            db,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "mnemosyne_memory_search",
                        "arguments": {"query": "webhook"},
                    },
                }
            ],
        )[0]["result"]
        assert search["isError"] is False, search
        assert search["structuredContent"]["count"] == 1, search
        assert secret not in json.dumps(search), "the secret came back on recall"


if __name__ == "__main__":
    tests = [
        test_lite_tool_table_contract_is_stable,
        test_round_trip_over_the_mcp_protocol,
        test_notifications_and_unknown_methods,
        test_missing_store_is_refused_not_fabricated,
        test_foreign_store_is_refused_byte_identically,
        test_count_read_failures_are_mcp_errors_after_successful_recall,
        test_sync_turn_retry_over_mcp_is_one_memory_and_leaks_no_secret,
        test_no_match_search_is_a_successful_empty_mcp_result,
    ]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} checks passed")
