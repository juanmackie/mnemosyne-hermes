# Hermes provider configuration

Set these keys under `memory.mnemosyne` in Hermes' config. The setup wizard
asks only about `db_path`, `profile_isolation`, `default_scope`, and `tools`.
Existing advanced configurations remain supported.

Settings are read without writes from the selected Hermes home's `config.yaml`,
then its `mnemosyne/config.yaml`; provider initialization arguments take
precedence. Missing files use defaults. Malformed or unreadable files cause a
visible refusal before opening a database. Profile settings never fall back to
the engine's process-global config singleton, and reinitializing a provider
resets the prior profile's settings before applying the new profile.

Database resolution is shared by the provider, CLI, identity and backup hooks.
Without an explicit path, `MNEMOSYNE_DATA_DIR` wins over the selected Hermes
home's `mnemosyne/data`. Isolation selects `banks/<profile>/mnemosyne.db` under
that directory (`default` keeps the base path). Profile names must be lowercase
ASCII bank names of at most 64 characters; names that need lossy sanitization or
agent identities that disagree with the directory are refused. Set `db_path`
explicitly to resolve such ambiguity. It takes precedence over isolation.

`hermes mnemosyne doctor --no-fix` uses Hermes' active home, including an
in-process profile override. It performs its acceptance checks without creating
databases, config or diagnostic logs; integrity checks open existing SQLite
files with `mode=ro`. Without `--no-fix`, supplemental checks cover runtime
dependencies and can install missing dependencies, while store checks remain
read-only. The opt-in `mnemosyne_diagnose` tool can still initialize/repair its
explicitly selected store and writes its report under the active profile.

```yaml
memory:
  provider: mnemosyne
  mnemosyne:
    default_scope: session
    sync_roles: [user]
    auto_sleep: true
    sleep_threshold: 50
```

| Key | Default | Behavior |
| --- | --- | --- |
| `db_path` | unset | Config path wins over `MNEMOSYNE_DB_PATH`, then the engine default; also wins over profile isolation. |
| `profile_isolation` | `false` | Separate per-profile banks when no explicit DB path is set. |
| `default_scope` | `session` | Default for explicit remembers **and automatic turn capture**. Use explicit global scope for intentional durable facts; changing this globally also broadens raw autosave. |
| `tools` | four core tools | See the [canonical exposure table](HERMES_INTEGRATION.md#canonical-tool-names-and-default-exposure). `[]` hides tools; `["*"]` opts into all tools. |
| `auto_sleep` | `true` | Allow threshold-triggered background consolidation. `MNEMOSYNE_AUTO_SLEEP_ENABLED` is the environment equivalent. Optional model work inherits Hermes' model. |
| `sleep_threshold` | `50` | Working-memory count before automatic consolidation. |
| `reflect` | `{disabled_for_cron: true, max_calls_per_session: 3}` | Reflection guardrails. A negative call limit disables the cap. Environment equivalents: `MNEMOSYNE_REFLECT_DISABLED_FOR_CRON`, `MNEMOSYNE_REFLECT_MAX_CALLS_PER_SESSION`. |
| `ignore_patterns` | `[]` | Regex filters for automatic capture; list or comma-separated string. |
| `skip_contexts` | `cron,flush,subagent,background,skill_loop` | Contexts that skip memory initialization/capture/injection. Empty enables all. Environment: `MNEMOSYNE_SKIP_CONTEXTS`. |
| `sync_roles` | `[user]` | `assistant`, `tool`, and `delegation` require explicit opt-in. `[]` disables autosave. Identity extraction also requires `user`. Environment: `MNEMOSYNE_SYNC_ROLES`. |
| `shared_surface_path` | `data/shared/mnemosyne.db` | Separate shared-surface database. |
| `shared_surface_read` | `false` | Merge shared-surface results into explicit recall, with bank tags. |
| `require_checkpoint` | `false` | Legacy bounded local compression snapshot. Audited Hermes 0.18.2/0.19.0 catch hook failures, so this cannot guarantee compression aborts. |
| `vector_type` | `int8` | Reserved setting; not wired to BeamMemory at runtime. |

## Automatic context controls

| Environment variable | Default | Behavior |
| --- | --- | --- |
| `MNEMOSYNE_PREFETCH_TOTAL_CHARS` | `8000` | Complete returned block ceiling, including identity/model/bank/custom sources. Truncation and omitted items are visibly marked. Identity receives priority. Characters are a deterministic size proxy, not actual tokenizer counts. |
| `MNEMOSYNE_PREFETCH_CONTENT_CHARS` | profile limit | Optional per-item cap in addition to the total cap. |
| `MNEMOSYNE_PREFETCH_INCLUDE_RAW_TOOL_CAPTURE` | `false` | Explicit opt-in to silently inject raw tool/delegation captures. Capture and manual recall remain available independently. |
| `MNEMOSYNE_PREFETCH_RECENT_USER` | `true` | Reserve up to two prefetch slots for recent session-scoped user rows when each shares a meaningful query token. Set `false` to disable. Global rows are never selected by this source. A row that lacks a query identifier the engine abstained on is dropped (P77). |
| `MNEMOSYNE_PREFETCH_RECENT_USER_LIMIT` | `2` | Recent-session continuity row limit, clamped to 0–3. Zero disables the source without changing the enable switch. |
| `MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY` | `0.6` | Minimum local cosine similarity for admitting a recent session-user row without lexical overlap. Zero disables the semantic path; lexical admission still works. |
| `MNEMOSYNE_PREFETCH_CACHE_ENABLED` | `false` | Experimental bounded exact-query cache and `queue_prefetch` warming on Hermes' existing serialized worker. Enable only after measuring useful hits for your sessions. |
| `MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS` | `30` | Skip undated open `task:progress` loops untouched for more than this many days from the prefetch block. A loop with a valid due date, or no parsable timestamp, is kept. `0`/`off`/`false`/`no`/`none`/`disabled` disables the filter; a negative value clamps to 0; an invalid value warns and uses 30. It changes no stored row. |
| `MNEMOSYNE_LABEL_STRICT_ABSTAIN` | `true` | Controls P51 abstention on fully labeled recall sets with zero label evidence. Set `0`/`false` to opt out and keep raw engine results for label-disjoint paraphrases. |
| `MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS` | `true` | Engine identifier guard. Recall returns no rows when the query names an identifier no candidate row contains; presence is boundary-aware (`copper12` is not `copper120`), and numeric dates and ordinary words never abstain. The same engine matcher drops a recent-session fallback row that lacks the query identifier (P77). Set `0`/`false`/`no`/`off` to opt out. |
| `MNEMOSYNE_CAPTURE_TEMPORAL` | `true` | Engine temporal-capture guard. An explicitly written end date (`until 2025-06-01`) becomes `valid_until`; an explicit `valid_until` argument always wins and plain prose with dates but no end-date phrase sets no date. It also gates the MEMORIA fact-supplement currency check. Stored `valid_until`/`superseded_by` rows are filtered from recall and the identity block (P76) whenever those columns are set, independent of this switch. Set `0`/`false`/`no`/`off` to disable capture and the supplement check. |
| `MNEMOSYNE_RECALL_CORRECTION_PRIORITY` | `true` | Engine correction ranking. A subject's newest explicit correction (`Correction:`, `Actually,`, `Update:`) ranks first and publishes `correction_group`/`correction_rank`; prefetch keeps that order through its re-sort and dedup (P78). Historical wording (`before`, `previously`, `originally`, `used to`, …) disables it. Set `0`/`false`/`no`/`off` to opt out. |
| `MNEMOSYNE_RECALL_CONFIDENCE_ENABLED` | `false` | Opt-in multi-signal confidence verdict (`HIGH`/`MODERATE`/`LOW`/`NONE`, `answerable`, `top_score`, `score_margin`, `reason`) in `mnemosyne_recall` responses and per-band counters in diagnostics. |

Cache keys include the exact-query digest, session, profile, canonical owner,
runtime visibility, render controls, and local/external SQLite generation.
Entries expire after 30 seconds. Custom source callbacks must supply a stable
`cache_revision` for caching to be eligible. Caching creates no writer queue.

`get_prefetch_diagnostics()` and the opt-in `mnemosyne_recall_diagnostics` tool
expose counts, source contributions, output size, truncation, lock wait, recall
time, cache hits/misses, and sanitized failure classes. They omit queries and
memory content. Diagnostics distinguish a legitimate empty result from a
provider failure. Newer Hermes' `recall_status()` hook supplies a badge only
for successful nonempty context; legacy hosts retain their callback behavior.

Hermes native `MEMORY.md`/`USER.md` remain useful for concise profile anchors.
Mnemosyne supplies searchable facts and episodic evidence. Skills carry
procedures; `session_search`, when exposed by Hermes, is the transcript fallback.
Dynamic recall stays in per-turn context while provider instructions stay static.

## Engine recall precision

`MNEMOSYNE_RECALL_SCORE_FLOOR` is an engine environment setting, applied by the
audited engine patches. It defaults to disabled and keeps results above a
configured fraction of the highest score. It affects explicit recall and
engine-backed automatic context; changing it invalidates cached prefetch
context. It does not constrain topic domains or affect the lite store.
See the [engine cutoff reference](../integrations/engine-patches/README.md#recall-precision-cutoff)
before choosing a threshold. This is not a `memory.mnemosyne` YAML key.

## Consolidation status

The existing opt-in `mnemosyne_diagnose` tool includes a `consolidation` snapshot
for the provider's automatic/session-end worker. It reports `idle`, `running`,
`succeeded` or `failed`, the last trigger, epoch start/finish times, monotonic
duration in milliseconds, and an error class if the worker failed. Reused and
skipped trigger counts, stopping state and a shutdown-timeout flag help explain
why another trigger did not start a worker. These fields contain no memory text,
session identifiers, paths or error messages.

Status is in memory for this provider instance and resets on reinitialization.
It does not survive a process restart or represent a durable job ledger. The
snapshot covers the existing tracked worker; a manually invoked sleep tool has
its own response. No token/cost values are inferred. The four default tools and
reflection budgets are unchanged.

## Lifecycle compatibility

Native mirror replace/remove retires only an owned engine row identified by
authoritative `previous_content` or an explicit native entry ID. Ownership is
persisted alongside the engine store. Legacy callers lacking that identity
cannot safely request destructive correction; unrelated matches are never
deleted by broad text search. Existing historical mirrors cannot be retroactively
identified safely.

Native mirrors carry a target provenance marker so engine deduplication does
not claim an identical manually stored fact. Multiple native associations may
share a row; retirement waits for the last association. Exact-ID invalidation
also expires consolidated episodic mirrors while preserving historical evidence.

Per-turn author metadata, when Hermes supplies it, is captured as provenance
and does not change session/global visibility. A cheap, uninitialized
`identity_signature()` lets newer gateways invalidate cached providers when
relevant configuration changes.

The provider advertises checkpoint API v2 only to a host exposing that API.
It writes the complete normalized evidence durably and idempotently before
acknowledging compression. End-to-end abort on failure additionally requires
Hermes' `compression.checkpoint_required` gate. These newer hooks are tested
against pinned main source; the audited releases 0.18.2/0.19.0 treat
compression hooks as best effort. See the [contract audit](../integrations/hermes-provider/CONTRACT_AUDIT.md).

`backup_paths()` resolves configuration without initialization or opening the
database. Hermes can snapshot declared stores outside `HERMES_HOME` only when
they remain inside the operating-system user's home. Stores on arbitrary
external volumes still need an independent backup. SQLite snapshots include
committed WAL contents; lifecycle tests verify the host helper and restore.
