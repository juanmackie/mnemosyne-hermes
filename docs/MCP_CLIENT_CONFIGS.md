# MCP client configuration examples

`mnemosyne-lite` is a local MCP stdio server for the standalone lite SQLite
store. It is not the Hermes provider. Install it with `pip install -e .` in the
environment the client launches, and initialize the store once:

```bash
mnemosyne-lite init
```

Every client launches the same command and sets the same database environment
variable; no client-specific protocol adapter is required.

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
above. The server writes only JSON-RPC to stdout, keeping the stdio transport
clean.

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
and [integrations/hermes-provider/README.md](../integrations/hermes-provider/README.md).
