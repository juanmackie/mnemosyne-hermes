"""Engine MCP `tools/list` matches MCP dispatch (28 tools, not 36).

Contract test for PR 1 (fix/mcp-tools-list-28). It drives the real engine
MCP server over stdio against a temporary store, so it covers the public
protocol exactly as an MCP client sees it:

- `tools/list` returns exactly the 28 MCP-callable tools, in live order,
  and none of the 8 provider-exclusive tools.
- Every listed tool can be called without an "Unknown tool" error. Probes
  use empty arguments (or ``{"dry_run": true}`` for sleep) so no write
  occurs: handlers validate required arguments before constructing a
  memory instance, so a probe that fails validation is still proof the
  tool is dispatched. A probe that returns "Unknown tool" is a failure.

Needs the real engine plus its ``mnemosyne`` console script. In a bare
venv (no engine) every test prints a skip line and returns, so
``./test-all.sh`` stays green without the engine. Under
``MNEMOSYNE_REQUIRE_ENGINE=1`` a missing engine is a hard failure
instead of a silent skip — the same convention as
``tests/test_provider_engine_contract.py``.

Run with:

    python tests/test_engine_mcp_tools_list.py
    pytest tests/test_engine_mcp_tools_list.py
    MNEMOSYNE_REQUIRE_ENGINE=1 python tests/test_engine_mcp_tools_list.py
"""

import contextlib
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time

REQUIRE_ENGINE = os.environ.get("MNEMOSYNE_REQUIRE_ENGINE", "0") == "1"

# The 8 provider-exclusive tools (upstream docs §7): implemented only in
# the Hermes provider, no MCP handler. They must not be advertised.
PROVIDER_ONLY_TOOLS = {
    "mnemosyne_persona_demote",
    "mnemosyne_persona_list",
    "mnemosyne_persona_promote",
    "mnemosyne_persona_reinforce",
    "mnemosyne_sync_pull",
    "mnemosyne_sync_push",
    "mnemosyne_sync_status",
    "mnemosyne_triple_end",
}

# The 28 MCP-callable tools, in the order the live server lists them
# (2026-12-06, mnemosyne-memory 3.15.1, before this fix: 36 total).
EXPECTED_MCP_TOOLS = [
    "mnemosyne_remember",
    "mnemosyne_recall",
    "mnemosyne_shared_remember",
    "mnemosyne_shared_recall",
    "mnemosyne_shared_forget",
    "mnemosyne_shared_stats",
    "mnemosyne_sleep",
    "mnemosyne_stats",
    "mnemosyne_invalidate",
    "mnemosyne_validate",
    "mnemosyne_get",
    "mnemosyne_triple_add",
    "mnemosyne_triple_query",
    "mnemosyne_remember_canonical",
    "mnemosyne_recall_canonical",
    "mnemosyne_scratchpad_write",
    "mnemosyne_scratchpad_read",
    "mnemosyne_scratchpad_clear",
    "mnemosyne_export",
    "mnemosyne_update",
    "mnemosyne_forget",
    "mnemosyne_batch",
    "mnemosyne_import",
    "mnemosyne_diagnose",
    "mnemosyne_graph_query",
    "mnemosyne_graph_link",
    "mnemosyne_hygiene_audit",
    "mnemosyne_hygiene_clean",
]


def _require_engine_server():
    """Return the ``mnemosyne`` console script path, or None / fail."""
    path = shutil.which("mnemosyne")
    if path is not None:
        return path
    message = (
        "skip: mnemosyne-memory engine MCP server not available "
        "(install ./integrations/hermes-provider to run this lane; "
        "MNEMOSYNE_REQUIRE_ENGINE=1 makes this a failure)"
    )
    if REQUIRE_ENGINE:
        raise AssertionError(
            "MNEMOSYNE_REQUIRE_ENGINE=1 but the mnemosyne console script "
            "is not on PATH. Install it with: "
            "uv pip install ./integrations/hermes-provider"
        ) from None
    print(message)
    return None


def _run_session(server_path, tmp, requests, expected_ids):
    """Drive one stdio session like a real MCP client: send, then read.

    The previous harness used ``subprocess.run(input=payload)``, which
    writes every request and immediately closes stdin. The SDK server
    can then finish its read loop and cancel in-flight handlers before
    they answer, so responses went missing at random points (tools/list
    itself, then remember/recall canonical probes) on CI and locally.
    A real client waits for each response before closing the stream.
    Here reader threads queue stdout/stderr lines while the caller waits
    for every expected id, and only then is stdin closed.
    """
    env = {
        **os.environ,
        "MNEMOSYNE_DATA_DIR": os.path.join(tmp, "_engine_data"),
        "MNEMOSYNE_EMBEDDINGS_OFF": "1",
        "HERMES_HOME": tmp,
    }
    proc = subprocess.Popen(
        [server_path, "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    lines: queue.Queue = queue.Queue()
    stderr_lines: list[str] = []

    def drain_stdout() -> None:
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    def drain_stderr() -> None:
        for line in proc.stderr:
            stderr_lines.append(line)

    threading.Thread(target=drain_stdout, daemon=True).start()
    threading.Thread(target=drain_stderr, daemon=True).start()
    try:
        proc.stdin.write("".join(json.dumps(r) + "\n" for r in requests))
        proc.stdin.flush()
        responses = {}
        deadline = time.monotonic() + 120
        while sum(i in responses for i in expected_ids) < len(expected_ids):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                break
            if line is None:
                break
            if not line.strip():
                continue
            message = json.loads(line)
            if "id" in message:
                responses[message["id"]] = message
        missing = [i for i in expected_ids if i not in responses]
        if missing:
            raise AssertionError(
                f"no response for ids {missing} before server exit/timeout; "
                f"stderr tail: {''.join(stderr_lines)[-2000:]}"
            )
    finally:
        with contextlib.suppress(Exception):
            proc.stdin.close()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    assert proc.returncode == 0, (
        f"mnemosyne mcp exited {proc.returncode}: {''.join(stderr_lines)[-2000:]}"
    )
    return responses, "".join(stderr_lines)


def _run_mcp_session(server_path, tmp):
    """Start ``mnemosyne mcp`` (stdio) on a temp store and return responses.

    Sends initialize, notifications/initialized, tools/list, then one
    tools/call probe per listed tool, all in order, then closes stdin.
    The store is empty, so even the tools that accept empty arguments
    (stats, scratchpad reads) read nothing, and sleep is probed with
    dry_run=true so it reports without consolidating.
    """
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "muse-pr1-contract-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    # Probe arguments are filled in once the list is known, so the probes
    # below are built by the caller from the listed names. To keep the
    # request stream in one process, this helper only sends initialize
    # and tools/list; probing is a second session in the same test.
    # (See test_mcp_tools_list_matches_dispatch for the probe session.)
    return _run_session(server_path, tmp, requests, expected_ids=[1, 2])


def _probe_listed_tools(server_path, tmp, names):
    """One stdio session: call every listed tool and return its responses."""
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "muse-pr1-contract-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    probe_ids = {}
    next_id = 2
    for name in names:
        # Sleep with no arguments would consolidate; dry_run only reports.
        arguments = {"dry_run": True} if name == "mnemosyne_sleep" else {}
        requests.append(
            {
                "jsonrpc": "2.0",
                "id": next_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        probe_ids[next_id] = name
        next_id += 1
    responses, stderr = _run_session(server_path, tmp, requests, expected_ids=[1, *probe_ids])
    return probe_ids, responses, stderr


def test_tool_sets_are_disjoint_and_complete():
    """The spec itself must be sound: 28 + 8 = 36, no overlap, no gaps."""
    assert len(EXPECTED_MCP_TOOLS) == 28, EXPECTED_MCP_TOOLS
    assert len(PROVIDER_ONLY_TOOLS) == 8, PROVIDER_ONLY_TOOLS
    assert len(set(EXPECTED_MCP_TOOLS)) == 28, "duplicate in expected list"
    assert not (set(EXPECTED_MCP_TOOLS) & PROVIDER_ONLY_TOOLS), (
        "a tool is in both the callable and provider-only sets"
    )


def test_mcp_tools_list_matches_dispatch():
    server_path = _require_engine_server()
    if server_path is None:
        return
    with tempfile.TemporaryDirectory() as tmp:
        responses, _stderr = _run_mcp_session(server_path, tmp)
        init = responses.get(1, {})
        assert "result" in init, f"initialize failed: {init}"
        assert init["result"].get("protocolVersion") in {
            "2025-11-25",
            "2025-06-18",
            "2025-03-26",
        }, init["result"]
        listed = responses.get(2, {})
        assert "result" in listed, f"tools/list failed: {listed}"
        names = [t["name"] for t in listed["result"]["tools"]]
        assert names == EXPECTED_MCP_TOOLS, (
            f"tools/list does not match the 28 MCP-callable tools (got {len(names)}: {names})"
        )
        assert not (set(names) & PROVIDER_ONLY_TOOLS), (
            "tools/list advertises provider-exclusive tools: "
            f"{sorted(set(names) & PROVIDER_ONLY_TOOLS)}"
        )

        # Probe every listed tool: none may answer "Unknown tool".
        probe_ids, probe_responses, _probe_stderr = _probe_listed_tools(server_path, tmp, names)
        failures = []
        for request_id, name in probe_ids.items():
            response = probe_responses.get(request_id)
            assert response is not None, f"no response for probe of {name}"
            blob = json.dumps(response)
            if "Unknown tool" in blob:
                failures.append(f"{name}: {blob[:300]}")
        assert not failures, (
            "tools/list advertises tools the MCP server cannot call:\n  - "
            + "\n  - ".join(failures)
        )


if __name__ == "__main__":
    tests = [
        test_tool_sets_are_disjoint_and_complete,
        test_mcp_tools_list_matches_dispatch,
    ]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} checks passed")
