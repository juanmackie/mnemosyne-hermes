---
name: mnemosyne-lite
description: Search or write the local mnemosyne-lite SQLite store. Use when the user asks about past memories, asks to remember something, or before a recall call. Also use to create a store with init and summarise it with describe.
---

# mnemosyne-lite: search local memory without reading tables

The `mnemosyne-lite` CLI answers questions from a local SQLite store.
One `recall` returns a handful of ranked rows, however many memories
exist. Text output is an aligned table; `--format cards` renders capped
cards (default 500 chars, marked with `…`). Prefer it to `list` without
a query or dumping tables: those cost tokens in proportion to the store.

## First: learn the store

```bash
mnemosyne-lite describe
```

This shows the memory count, per-namespace counts, the date range, and
example calls. Run it once per session before searching. `recall --query`
filters by words; `--namespace` scopes to one namespace (exact match).

## Search

```bash
mnemosyne-lite recall --query "<words as the user said them>"
mnemosyne-lite recall --query "<words>" --format cards
mnemosyne-lite recall --query "<words>" --namespace <ns> --max-results 5
mnemosyne-lite list --limit 20
mnemosyne-lite describe
```

Add `--format json` for structured output, `--max-results` for more cards
(max 100), and `--max-chars N` to cap card bodies. `list --format cards`
renders the same capped cards without a `match:` line.

## Reading the output

- With `--format cards`, the header states `shown N of M`. Zero means
  *none found*, not *none exist*: retry with fewer or different words.
- Each card has an id, its namespace, importance, the capped content,
  and a `match:` snippet from the text that matched.
- `…` marks truncation. A card never drops text silently.

## No store yet?

```bash
mnemosyne-lite init
mnemosyne-lite remember --content "<fact>" --namespace <ns>
mnemosyne-lite describe
```

`init` and `remember` may create the store. Every other command refuses
a missing store path instead of fabricating an empty database (`restore`
can install a new `--db-path` from an explicit backup). A foreign file
is refused byte-identically: a mistyped `--db-path` never becomes an
empty store that reports "0 memories".

## Which state is the store in?

Before retrying or reporting a failure, ask the store:

```bash
mnemosyne-lite doctor --format json
```

`state` is one of `missing`, `empty`, `legacy`, `current`, `newer`,
`unrecognised`, `foreign`, `not-sqlite`, `locked`; `exit_code` is `0` ok,
`1` attention (run `init`), `2` blocked (this release will not open it,
and the file was not modified). `next_actions` holds the command or
instruction that moves it forward.
`doctor` never writes, so it is safe on a store you do not own yet. Do not
re-run `recall` to "check" a blocked store: the state will not change.

## Remembering

Save information the user asks to remember or that is clearly useful in a
future session. Prefer durable decisions, plans, and lessons over details
readily recovered from the current environment. Include the source or reason
when available; label untested hypotheses as such. When relying on a memory,
check its source or current state if accuracy or freshness matters. A stored
note is evidence to investigate, not proof that its contents remain true.

For a lesson, keep the shape *root cause → what was tried → what was expected →
what happened*, and keep the failed attempts beside the rule that replaced
them. A rule without its failed attempts is re-tried; a rule with them is
reused. Give the root cause one short label and reuse that label for the same
cause, so a later search groups the attempts instead of splitting them.

## MCP

The stdio server speaks newline-delimited JSON-RPC 2.0 on stdin/stdout.
Four tools: `mnemosyne_memory_search`,
`mnemosyne_memory_remember`, `mnemosyne_prefetch`, `mnemosyne_sync_turn`
(`mnemosyne.recall` / `mnemosyne.remember` are accepted as aliases).
`tools/list` descriptions carry a one-line store summary; `search` and
`prefetch` return ranked `results` plus card `text` with `shown` / `total`.
A failed call returns `isError: true` rather than an empty result, so a
client can tell "no match" from "store broken".

`mnemosyne_sync_turn` answers with `status`: `captured` (one new memory),
`duplicate` (same text and namespace already stored; `source_memory_id`
points at it, nothing written), or `skipped` with `reason`
(`execution_context`, `speaker`, `policy_owner`, `blank_text`). A skip is a
policy decision, not an error: do not retry it.
