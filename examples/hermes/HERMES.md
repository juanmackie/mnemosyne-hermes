---
project: hermes-personal-agent
description: "Personal agent workspace: preferences, decisions, and task memory for a Hermes-powered assistant"
---

# Hermes Personal Agent

Memory workspace for a personal agent running a local Hermes model.

## Conventions

- The Hermes provider (`mnemosyne`) stores memories in the `default` namespace
  and defaults to `scope: session`. Use `scope: global` for durable preferences
  that must persist across sessions.
- The standalone lite CLI and MCP server also default to the `default`
  namespace; pass `--namespace <name>` (CLI) or `namespace` (MCP tool) to
  separate projects.
- Run `mnemosyne-lite --db-path <store> maintenance --auto-apply` periodically
  to remove exact duplicate memories (it previews the groups and asks first).
