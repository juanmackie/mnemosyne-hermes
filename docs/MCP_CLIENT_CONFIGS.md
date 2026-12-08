# MCP client configuration examples

`mnemosyne-lite` is a local MCP stdio server for the standalone lite store. It
is not the Hermes provider: install it in its own virtualenv, never in a Hermes
venv, where the engine owns the `mnemosyne` name. Every client launches the same
command and sets the same database environment variable; no client-specific
protocol adapter is required.

```json
{
  "mcpServers": {
    "mnemosyne-lite": {
      "command": "mnemosyne-lite",
      "args": ["mcp"],
      "env": {
        "MNEMOSYNE_DB_PATH": "~/.mnemosyne-lite/mnemosyne.db"
      }
    }
  }
}
```

Use this `mcpServers` object in the client's MCP settings for **Claude Code**,
**Cursor**, **Windsurf**, and **OpenClaw**. If the client requires an absolute
command path, replace `mnemosyne-lite` with the absolute path of the installed
console script (for a `uv tool install` or a virtualenv, it is that
environment's `bin/mnemosyne-lite`).

## Codex

Codex uses TOML for MCP server entries. The equivalent configuration is:

```toml
[mcp_servers.mnemosyne-lite]
command = "mnemosyne-lite"
args = ["mcp"]

[mcp_servers.mnemosyne-lite.env]
MNEMOSYNE_DB_PATH = "~/.mnemosyne-lite/mnemosyne.db"
```

## Generic MCP clients

For clients that expose the standard MCP server map, use the JSON example
above. The server writes JSON-RPC only to stdout and sends diagnostics to
stderr, which keeps the stdio transport clean.

The advertised tools are `mnemosyne_memory_search`, `mnemosyne_memory_remember`,
`mnemosyne_prefetch` and `mnemosyne_sync_turn`. The dotted aliases
`mnemosyne.recall` and `mnemosyne.remember` are accepted on a call but are not
advertised by `tools/list`. A failed call returns `isError: true` with the
reason, so a client can tell "no match" from "store broken".

After adding the server, verify the executable independently:

```bash
mnemosyne-lite --version
mnemosyne-lite doctor             # state + resolved DB path; exit 0 ok, 1 attention, 2 blocked
mnemosyne-lite diagnostics        # the same state plus live counts and PRAGMAs
```

For the provider, the database path precedence and the setup runbook, see
[AGENT_SETUP.md](AGENT_SETUP.md), [HERMES_INTEGRATION.md](HERMES_INTEGRATION.md)
and `integrations/hermes-provider/README.md`.

## Engine MCP server (not lite)

The engine's standalone `mnemosyne mcp` server is a different server
from the lite server above: it is backed by the BEAM store Hermes uses,
not by `~/.mnemosyne-lite/mnemosyne.db`.

Mnemosyne provides 36 tools in total. Over MCP (stdio or SSE) only 28
are callable. The remaining 8 — `mnemosyne_persona_demote`,
`mnemosyne_persona_list`, `mnemosyne_persona_promote`,
`mnemosyne_persona_reinforce`, `mnemosyne_sync_pull`,
`mnemosyne_sync_push`, `mnemosyne_sync_status`, and
`mnemosyne_triple_end` — are implemented exclusively in the Hermes
provider and cannot be called through the MCP server. Since this fix,
`tools/list` advertises only the 28 callable tools, so a client that
trusts the list never offers a call that fails with "Unknown tool".

Use the same `mcpServers` shape as the lite examples above, with
command `mnemosyne-mcp-wrapper`, args `["mcp"]`, and the engine's data
directory in the environment. Launch the wrapper, not the bare `mnemosyne`
binary: the wrapper is what exports the measured recall guards, so a client
launching the bare binary silently runs without them.

The shipped wrapper is `scripts/mcp-wrapper/mnemosyne-mcp-wrapper`.
`./install.sh` installs it next to the `mnemosyne` console script in the
Hermes venv; set `MNEMOSYNE_MCP_WRAPPER_DIR` when the MCP server runs from
a separate venv — for example TrueNAS, where the MCP venv is
`/opt/data/mnemosyne-venv/bin` — and re-run the installer, or copy it there
by hand and restart the MCP process. It strips `/opt/data/runtime-overlay`
from `PYTHONPATH`, so the MCP process imports the venv's patched engine — a
single copy, not the stale mixed-revision overlay that used to shadow it.
`scripts/check_mcp_engine.py` (registered in `scripts/checks.sh`) gates
this: it hashes the engine the MCP interpreter actually imports against
`integrations/engine-patches/manifest.json` and fails loudly on a mismatch.

The wrapper also exports the measured recall guards by default:
`MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS=1`,
`MNEMOSYNE_CAPTURE_TEMPORAL=1` and
`MNEMOSYNE_RECALL_CORRECTION_PRIORITY=1`. On the repo's synthetic
scorecard corpus, those three flags cut fabricated-query returns from
2,803/2,851 to 0/2,851 and expired facts served from 45 of 1,289 probes
to 0, at tool answerable recall 1.000 and prefetch 0.982.
`MNEMOSYNE_RECALL_SCORE_FLOOR` stays off: its threshold retuning is
still pending (see `bench/PRECISION_RECALL_RESULTS.md`).
