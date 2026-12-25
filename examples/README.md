# Examples

Small, runnable examples for the lite surface (`mnemosyne-lite`). Install the
package in the environment where you run them (`./install.sh` installs it
editable into the Hermes venv together with the provider):

```bash
pip install -e .
mnemosyne-lite init          # creates ~/.mnemosyne-lite/mnemosyne.db
```

See [../README.md](../README.md).

```text
examples/
├── basic-usage/          the lite CLI
│   ├── store-memory.sh       remember, with no LLM and no API key
│   ├── search-memories.sh    recall, with namespace and importance filters
│   └── export-markdown.sh    dump the store to a file (and when to use backup)
└── hermes/
    ├── HERMES.md             a memory-workspace convention for a Hermes agent
    └── mcp-config.json       an MCP client entry for the lite stdio server
```

## `basic-usage/`

Each script takes optional arguments and prints what it is doing. They all read
`MNEMOSYNE_DB_PATH`; set it to point them at another store.

```bash
./examples/basic-usage/store-memory.sh
./examples/basic-usage/search-memories.sh "architecture decision"
./examples/basic-usage/export-markdown.sh memories.txt
```

## `hermes/`

`HERMES.md` is an example memory-workspace convention file for choosing scopes
and namespaces. `mcp-config.json` is the MCP client entry for the lite server —
copy it into your client's MCP settings and replace the absolute paths.

The lite MCP server exposes `mnemosyne_memory_search`,
`mnemosyne_memory_remember`, `mnemosyne_prefetch` and `mnemosyne_sync_turn`.
See [../MCP_SERVER.md](../MCP_SERVER.md) and
[../docs/MCP_CLIENT_CONFIGS.md](../docs/MCP_CLIENT_CONFIGS.md).

## Provider examples

The Hermes **provider** is not exercised here; it is installed and verified by
`./install.sh` and `hermes mnemosyne doctor`. Start with
[../integrations/hermes-provider/README.md](../integrations/hermes-provider/README.md)
and [../docs/AGENT_SETUP.md](../docs/AGENT_SETUP.md).
