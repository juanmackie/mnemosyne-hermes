# Local patches to the vendored Hermes provider

`hermes_memory_provider/` is a **snapshot** of `mnemosyne-memory 3.15.1`
(`VENDORED_FROM.json` records the source, the per-file sha256 and the pin).
Upstream is the source of truth; this file is the ledger of every deliberate
divergence.

## Rules

1. A vendored file may only differ from upstream if it carries a `# LOCAL PATCH:`
   comment at the changed site **and** an entry below.
2. Every entry records: upstream file, date, reason, and whether the fix was
   offered upstream (PR link or "not sent").
3. `tests/test_vendored_provider.py` fails on an undeclared patch or any hash
   change that is not accompanied by a `VENDORED_FROM.json` update, so a sync
   cannot silently drop a local fix.
4. When upstream accepts a fix, delete the patch from this file (and the marker),
   re-sync, and update the hashes.

## Patches

### P1 — `register(ctx)` registers the provider

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`register`) |
| Date | 2026-09-18 |
| Reason | Upstream's `register(ctx)` only registered the `mnemosyne` CLI command, so `plugins.memory.load_memory_provider()` captured no provider from the collector and reached the provider solely through its fallback scan for a `MemoryProvider` subclass. One provider must have one registration path. |
| Upstream | Not sent yet — generally useful (affects every Hermes install of this provider); candidate for an upstream PR. |
| Remedy in sync | If upstream adopts it, drop the marker, delete this entry, re-vendor and update the hashes. |

### P2 — tolerant engine import + reason (`_ENGINE_IMPORT_ERROR`)

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (module-level engine imports) |
| Date | 2026-09-18 |
| Reason | The five engine imports were unconditional, so a venv without `mnemosyne-memory` raised `ImportError` at import time: the loader returned `None` and the provider could not even report "unavailable" (Hermes silently fell back to built-in memory). The module now imports in a bare venv. |
| Upstream | Not sent yet — generally useful. |
| Safety | Only the two class bases reference engine names at import time (verified by AST scan); every other use is behind `initialize()`/`is_available()`, and `is_available()` returns False whenever the guard tripped, so the placeholders are never reached on an unavailable provider. `_read_config_key` is guarded too (T3): in a bare venv it no longer raises `ModuleNotFoundError` out of `initialize()`. |

### P3 — `unavailable_reason()`

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`is_available`, `unavailable_reason`) |
| Date | 2026-09-18 |
| Reason | `is_available()` returned a bare `False`, making "engine missing" indistinguishable from "not configured". It now records why (including the exact `uv pip install` line) and exposes it. |
| Upstream | Not sent yet — generally useful. |

### P4 — actionable doctor failure

| | |
|---|---|
| File | `hermes_memory_provider/cli.py` (`doctor`) |
| Date | 2026-09-18 |
| Reason | The missing-engine branch printed only `Diagnostic failed: No module named 'mnemosyne'` and gave a public user no next step. It now names the required engine and the install command. |
| Upstream | Not sent yet — generally useful. |

### P5 — `sync_turn` accepts `messages` (F1, accept-and-store)

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`sync_turn`, `_VALID_SYNC_ROLES`, config schema) |
| Date | 2026-09-18 |
| Reason | Hermes passes the full turn message list only to providers whose signature accepts it (`MemoryManager._provider_sync_accepts_messages`) and `run_agent.py` does pass it; upstream's signature lacked `messages`, so tool/function turns were never available to the provider. |
| Behaviour | `messages` is accepted and the tool/function turns in it are stored as `source="conversation_tool"`, importance `0.2`, `metadata={"role", "name"}` — bounded to the last **5** messages and **2000** chars each. Off by default: requires `tool` in `sync_roles` (the existing, documented knob, now accepting `user`/`assistant`/`tool`). Default roles keep upstream behaviour byte-for-byte. |
| Upstream | Not sent yet — generally useful. |

### P6 — `on_memory_write` accepts `metadata` (F2, accept-and-store)

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`on_memory_write`) |
| Date | 2026-09-18 |
| Reason | Hermes chooses the call style from the signature (`_provider_memory_write_metadata_mode`) and skipped metadata entirely for upstream's 3-arg hook, so the mirror write lost the metadata Hermes had. |
| Behaviour | `metadata` is passed to the engine's own `remember(metadata=...)` parameter (the engine already has one — no new plumbing). |
| Upstream | Not sent yet — generally useful. |

### P7 — `sys.path` shadow guard (T7)

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` and `cli.py` (module-top `sys.path.insert`) |
| Date | 2026-09-18 |
| Reason | Both files inserted `Path(__file__).resolve().parent.parent` unconditionally. For a **copied** (not symlinked) install at `$HERMES_HOME/plugins/mnemosyne`, that is the plugins directory, which contains `mnemosyne/` — inserting it shadowed the engine's `mnemosyne` package and every engine import failed with `No module named 'mnemosyne.core'`. Observed while validating the clean-user onboarding path on Windows (MSYS `ln -s` copies). |
| Behaviour | The insert only happens when the sibling dir actually holds `hermes_memory_provider`; `register()` only reaches for `hermes_plugin` when that sibling exists. A symlinked repo checkout is unchanged. |
| Upstream | Not sent yet — generally useful. |

### P8 — `db_path` override (T3)

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`__init__`, `_apply_provider_config`, `get_config_schema`, `initialize`) |
| Date | 2026-09-18 |
| Reason | `MNEMOSYNE_DB_PATH` was documented as a preserved contract (README, INSTALL.md, provider README) but nothing read it: `initialize()` always called `BeamMemory(session_id=...)`, so a set env var silently pointed nowhere and the provider used the engine default. |
| Behaviour | Precedence kwargs > `memory.mnemosyne.db_path` > `MNEMOSYNE_DB_PATH` > engine default (`MNEMOSYNE_DATA_DIR` > `$HERMES_HOME` > `~/.hermes`). `db_path` wins over `profile_isolation` (bank) and warns when both are set. Only the Hermes config surface is consulted, not the engine's own config singleton. |
| Upstream | Not sent yet — generally useful. |

### P9 — startup location + Hermes-range logging (T6/T8)

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`initialize`) |
| Date | 2026-09-18 |
| Reason | `MNEMOSYNE_DATA_DIR` silently outranks `$HERMES_HOME`, splitting logs from the DB, and no line stated where memory actually lives. |
| Behaviour | One INFO line at init with resolved DB, provider package, engine version and `HERMES_HOME`; a WARNING when the DB sits outside `$HERMES_HOME`. Never refuses to start. (The Hermes-range warning was removed by P30.) |
| Upstream | Not sent yet — repo-specific diagnostics. |

### P10 — doctor gates its exit code (T4/T6/T8)

| | |
|---|---|
| File | `hermes_memory_provider/cli.py` (`doctor`) |
| Date | 2026-09-18 |
| Reason | `doctor` printed `Checks passed: 16/43` and returned 0 regardless, so a clean-user acceptance gate was a false green. |
| Behaviour | Five explicit critical checks (engine importable, provider registered exactly once, DB resolved + writable, DB integrity, canonical provider deployed) decide the exit code; the engine's own diagnostics remain informational. The header prints the resolved DB, provider package, engine version and Hermes range. |
| Amendment (2026-09-27) | The "DB resolved + writable" check failed on every fresh install: `_db_writable` required the DB's immediate parent to exist, and `install.sh` deliberately creates nothing. It now walks up to the nearest existing ancestor, checks that one is writable, and reports "will be created". Regression test: `tests/test_provider_db_path.py::test_db_writable_fresh_install_parents_missing`. |
| Upstream | Not sent yet — repo-specific acceptance contract. |

### P11 — CLI `db_path` + provenance check (T3/T7)

| | |
|---|---|
| File | `hermes_memory_provider/cli.py` (CLI `BeamMemory`/`Mnemosyne` construction, `check_provider_provenance`) |
| Date | 2026-09-18 |
| Reason | The CLI opened `BeamMemory(session_id=...)` with no `db_path`, so `hermes mnemosyne stats/sleep/inspect/export/import` could hit a different store than the running provider. The retired `integrations/hermes` tree and copied installs were indistinguishable from the canonical provider. |
| Behaviour | The CLI resolves the same DB path as the provider and passes it to `BeamMemory`/`Mnemosyne`. `check_provider_provenance` requires the plugin target to resolve under `integrations/hermes-provider/hermes_memory_provider`, flags the retired `integrations/hermes` tree, and verifies the `register_cli`/`mnemosyne_command` handler contract. |
| Upstream | Not sent yet — repo-specific provenance. |

### P12 — explicit annotations so static analysis can run (P4-1)

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` (`detect_hermes_version`, `mnemosyne_command`) |
| Date | 2026-09-27 |
| Reason | Three inference artefacts made the provider un-analysable: `import agent` named a module that only exists inside a Hermes install, so it read as an undeclared hard dependency; the inferred `dict[str, str]` for `_beam_kwargs` made `BeamMemory(**_beam_kwargs)` look like a type error; and `beam = None` made every later `beam.<method>()` look like an attribute access on `None`. |
| Behaviour | No runtime change. `import agent` became `importlib.import_module("agent")` inside the same `try`/`except`; `beam` and `_beam_kwargs` carry explicit `Any` / `dict[str, Any]` annotations. Verified: `mypy hermes_memory_provider/cli.py` — no issues (see `pyproject.toml` in this directory for the module-level override that keeps the rest of the snapshot out of the check). |
| Upstream | Not sent yet — generic; upstream carries all three complaints. |

### P13 — a verified copy is an acceptable plugin target (P5-1)

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` (`check_provider_provenance`, `_db_writable`) |
| Date | 2026-09-27 |
| Reason | Windows cannot create a directory symlink without Developer Mode, so `install.sh --copy` places a copy at `$HERMES_HOME/plugins/mnemosyne`. Provenance was a pure path check, so `doctor` refused that install even though the files were byte-identical to the canonical package. The initial marker only hashed `__init__.py` and `cli.py`, leaving helper modules and plugin metadata unverified; installer replacement/uninstall also treated any `PROVENANCE.json` as proof of ownership. Separately, `os.access` raises rather than returning False for a path it cannot encode, which turned a bad DB path into a traceback instead of a failed check. |
| Behaviour | `check_provider_provenance` still refuses the retired `integrations/hermes` tree first, and still requires the canonical path when the plugin really is under `integrations/hermes-provider/`. Otherwise it accepts only format-v1 provenance with an exact SHA-256 inventory of all regular package files (excluding runtime `__pycache__` directories and only the root marker; top-level `.pyc` and nested marker-named files are included); changed, missing, additional, symlinked, malformed, or legacy unversioned copies fail. The installer overwrites/uninstalls a real directory only when this inventory verifies and its recorded source matches the current canonical package path, never based on marker presence alone. The handler-function checks (`register_memory_provider`, `register`, `register_cli`, `mnemosyne_command`) apply to both origins. `_db_writable` gained `_writable`, which reports an unencodable path as "not writable" instead of raising. |
| Upstream | Not sent yet — repo-specific provenance. |

The remaining vendored files are byte-identical to the 3.15.1 wheel RECORD.
`register_memory_provider(ctx)` was already present upstream and is unchanged.

### P14 — supported Hermes range reflects audited releases (P4-2) — superseded by P30

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` (`SUPPORTED_HERMES_RANGE`, `TESTED_HERMES_VERSIONS`, `check_hermes_version`) |
| Date | 2026-09-27 |
| Reason | The old range and tested-version list exceeded the published releases actually audited for this provider. Claiming compatibility beyond the audited contract was misleading. |
| Behaviour | The accepted range is now `>=0.18,<0.20`; the tested list is 0.18.2 and 0.19.0. `check_hermes_version` refuses 0.20+ with an out-of-range diagnostic. The API baseline was AST-compared across 0.18.2 and 0.19.0; see `CONTRACT_AUDIT.md`. |
| Upstream | Not sent yet — compatibility support decision. |

### P15 — context-preserving thread helper; keep turn durability under Hermes (P2)

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`spawn_context_thread`, auto-sleep/session-end workers) |
| Date | 2026-09-27 |
| Reason | The supported Hermes releases do not export `spawn_context_thread`; the provider previously started its auxiliary sleep workers with raw `threading.Thread`, losing the caller's `contextvars`. Separately, provider `sync_turn` is synchronous when invoked directly. |
| Behaviour | A local `spawn_context_thread` fallback copies the caller's context into the existing sleep worker call sites. Turn sync remains inline inside the provider because Hermes 0.18.2/0.19.0 already dispatch `MemoryManager.sync_all()` through a single serialized background worker; adding another worker would undermine manager drain/order guarantees. The Linux/macOS Hermes smoke asserts this with a gated slow DB write and round-trip, and the helper's context propagation has a bare test. Direct provider callers must use `MemoryManager.sync_all()` when they need non-blocking behavior. |
| Upstream | Not sent yet — local compatibility helper. |

### P16 — opt-in parent-side delegation capture (P2 hooks)

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`sync_roles`, `on_delegation`) |
| Date | 2026-09-27 |
| Reason | Hermes calls `on_delegation` with the parent-side task/result, but the upstream provider inherited the no-op. Delegation transcripts can contain sensitive data, so capture must not become a new default. |
| Behaviour | Add `delegation` to the existing `sync_roles` allowlist. Only when explicitly enabled does the provider store bounded task/result text (`<=4096` chars) with source `conversation_delegation`; default `['user']` behavior and the `agent:hermes` memory namespace are unchanged. Filter/skip-context checks and the Beam access lock still apply. |
| Upstream | Not sent yet — opt-in local policy. |

### P17 — session and pre-compression hooks

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`on_session_switch`, `on_pre_compress`) |
| Date | 2026-09-27 |
| Reason | The Hermes 0.18.2/0.19.0 ABC exposes these callbacks, but the provider inherited no-ops. The process may rotate transcript IDs without reinitializing the provider. |
| Behaviour | `on_session_switch` updates only the transcript ID and resets per-transcript counters for reset/rewind; it never rotates the persistent memory session namespace. `on_pre_compress` returns bounded user/assistant excerpts and optionally atomically writes a local v1 checkpoint when `require_checkpoint` is set. It limits transcript payload to 100 messages and caps the serialized UTF-8 JSON file at 256 KiB. The checkpoint directory is owner-only (`0700` on POSIX), files use `mkstemp` permissions, and symlinked checkpoint directories are refused on POSIX. On write failure the method raises `CheckpointError`. **Limit:** Hermes MemoryManager catches provider callback exceptions and continues compression, so this cannot be end-to-end fail-closed; schema/docs explicitly say so. `recall_status`/`identity_signature` remain absent because neither supported Hermes version defines/calls them (F9). |
| Upstream | Not sent yet — local hooks. |

### P18 — curated default Hermes tool surface

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`DEFAULT_TOOL_NAMES`, `_configured_tool_schemas`, config schema) |
| Date | 2026-09-27 |
| Reason | Exposing all 40 engine tools by default bloated Hermes' prompt and made advanced/destructive operations available without an explicit deployment decision. |
| Behaviour | Default exposure is the four core tools: remember, recall, stats, and forget. Existing explicit subsets and `[]` remain supported. `memory.mnemosyne.tools: ["*"]` opts into the full 40-tool list; wildcard mixed with names is rejected. Unknown names still fail loudly. The canonical name/default table lives in `docs/HERMES_INTEGRATION.md`; README and AGENTS link to it. |
| Upstream | Not sent yet — local exposure policy. |

### P19 — serialize shared Beam access with background turn capture

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_beam_access_lock`, tool dispatch, prefetch, `on_memory_write`) |
| Date | 2026-10-01 |
| Reason | Hermes dispatches `sync_turn` on a background worker without draining it before tools or prompt reads. Those paths reused the active Beam's SQLite connection outside its existing lock. A concurrent recall could expose uncommitted content, and a built-in mirror write could commit a failed turn's transaction. |
| Behaviour | Tool dispatch, built-in prefetch reads (including identity/model slots), and built-in memory mirroring share the turn-sync lock. Custom prefetch callbacks run outside the lock. The lock is reentrant so diagnostics can keep their existing internal critical section. Hermes still owns asynchronous turn dispatch and flushing. Engine-free regressions use a paused real SQLite transaction to verify isolation and rollback, and exercise the nested diagnostic lock. |
| Upstream | Not sent yet — shared-connection concurrency fix. |

### P20 — `mnemosyne_update` resolves every row `mnemosyne_get` resolves

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_handle_update`, `_update_get_visible_memory`, `_refresh_updated_embedding`) |
| Date | 2026-10-03 |
| Reason | The engine's `update_working` matches `working_memory WHERE id = ? AND session_id = ?`, while `get` (and `invalidate`) match `session_id = ? OR scope = 'global'` and fall back to `episodic_memory`. An ID that `mnemosyne_get` had just returned therefore came back `not_found` from `mnemosyne_update` whenever the row was a global memory written by another session (every new CLI session has a new `session_id`) or had been consolidated to episodic memory. Agents worked around it with remember + invalidate, leaving duplicates. |
| Behaviour | On an engine miss the handler retries with the engine's own visibility predicate over working then episodic memory, refreshes the row's embedding (best effort, as upstream) and clears the query cache. A row private to another session stays `not_found` for both tools. The success payload gains `memory_store`. An update with neither `content` nor `importance` returns an error instead of `not_found`. |
| Upstream | Not sent yet — engine bug (`BeamMemory.update_working` predicate); the real fix belongs in the engine, after which this patch can be dropped. |

2026-10-04 amendment: the fallback now obtains its predicate and bind parameters
from `_session_scope_filter` / `_session_scope_params`, using a single captured
runtime cross-session setting. The engine fix is carried in
[`../engine-patches/`](../engine-patches/README.md) and applied by `install.sh`,
so engine MCP benefits too. P20's episodic fallback and caller validation remain
necessary; a working-row engine fix does not retire all of this patch.

### P21 — `mnemosyne_validate` honours session/global visibility

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_handle_validate` existence check and all four mutations) |
| Date | 2026-10-03 |
| Reason | The existence check used an unscoped `WHERE id = ?`, so any session could attest — and read the content of — private rows owned by another session, while `get`/`update`/`invalidate`/`forget` all returned `not_found` for the same IDs. Found by the first engine-backed run of the contract lane (Check C). |
| Behaviour | The check and every mutation use the engine's own visibility predicate (`session_id = ? OR scope = 'global'`), so validate agrees with the other ID tools on found / not found. Collaborative attestation of visible (own and global) rows is unchanged; shared-surface rows keep working through the surface beam (scope `global`). |
| Upstream | Not sent yet — upstream visibility decision; the real fix belongs in the engine, after which this patch can be dropped. |

2026-10-04 amendment: the existence check and all four mutations share a clause
and matching binds built by the engine scope helpers from one runtime snapshot.
Cross-session enabled permits foreign-session private rows consistently with
the patched engine ID tools; disabled preserves session/global visibility.

### P22 — consolidation yields foreground access during model work

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (initialization, auto-sleep, session-end, shutdown) |
| Date | 2026-10-08 |
| Reason | The independent auto-sleep worker held the foreground Beam lock for its entire `sleep()`. A join timeout freed turn sync but left later prefetch/tool calls blocked for the remaining consolidation duration. The untracked worker could also overlap later triggers or outlive host-backend cleanup. |
| Behaviour | One tracked worker captures session/database/author/channel and canonical owner/context, owns an independent connection, and calls the audited engine's lock-aware sleep path. Auto-sleep never joins on the turn-sync path; overlapping auto/session-end triggers reuse work without consuming another reflection call. Database access remains coordinated, while inference yields the foreground lock. Shutdown closes admission and drains either trigger; overrun cleanup only clears the backend registration this provider owns. Initialization keeps admission closed throughout retargeting and refuses active-worker reinitialization. Worker connections close even after failure. |
| Verification | `tests/test_provider_consolidation.py`: deterministic stalled-model regression fails against the previous snapshot; foreground sync/prefetch/recall proceed before inference is released. Real engine SQL tracing checks protected database operations alongside independent connections and write→read coherence. Lifecycle regressions cover duplicate triggers, state capture, shutdown, ownership and failure cleanup. |
| Upstream | Not sent yet. The inference/database split follows the transferable background-work separation described in [Honcho research](../../docs/HONCHO_RESEARCH.md); no Honcho code or service dependency is imported. Requires the audited engine diffs in `../engine-patches/`. |

### P23 — bounded, measurable automatic context

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (source classification, prompt instructions, prefetch, cache, diagnostics) |
| Date | 2026-10-08 |
| Reason | Raw tool/delegation rows could silently enter context as facts; total output had no aggregate ceiling; prompt advertised unavailable tools and incorrectly deprecated active native memory. |
| Behaviour | Tool/delegation sources are raw and excluded from automatic injection by default; explicit capture/manual recall remain available. The complete block has an 8,000-character default ceiling, prioritizes identity, and marks truncation/omission. Instructions reflect configured tools and active native memory. PII-safe timings/counts/failures are available in diagnostics. An opt-in bounded exact-query cache keys visibility, DB generation and custom-source revisions; queue warming uses Hermes' existing serialized callback lane. |
| Verification | `tests/test_provider_prefetch.py`, `tests/test_provider_eval.py`, and `bench/hermes_prefetch_eval.py` exercise public engine-backed output, cache coherence, output limits and synthetic relevance outcomes. |
| Upstream | Not sent yet; preserve these declared changes during sync. |

### P24 — native ownership and Hermes lifecycle compatibility

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (mirror ownership, setup schema, author provenance, backup/identity/status/compression hooks) |
| Date | 2026-10-08 |
| Reason | Native corrections retained stale mirrors; the setup wizard included advanced controls; eligible external stores were omitted from backup discovery; newer host lifecycle APIs were unsupported. |
| Behaviour | Durable native-entry ownership permits exact retirement with authoritative entry metadata, preserving unrelated memories. The setup schema has four essentials while advanced reads remain compatible. Current-speaker metadata is separate from visibility. Fresh-provider backup discovery and identity signatures read configuration without DB initialization. Checkpoint API v2 is advertised only on capable hosts and archives full normalized evidence durably/idempotently; legacy compression remains best effort. Successful context can provide newer recall-status badges. |
| Verification | `tests/test_provider_lifecycle.py` includes native ownership/restart, author capture, backup/WAL restore, capability gating and failure propagation through extracted pinned Hermes main methods. Fixtures identify the upstream source commit and hashes. This is distinct from a live gateway run. |
| Upstream | Not sent yet; published Hermes release support and engine pin remain unchanged. |

### P25 — directory-plugin dependency declaration

| | |
| --- | --- |
| File | `hermes_memory_provider/pyproject.toml` (new local metadata, no upstream wheel original) |
| Date | 2026-10-08 |
| Reason | Newer Hermes PM owns managed environments and requires directory plugins to declare dependencies for admission. |
| Behaviour | Declare the unchanged audited engine pin inside the deployed plugin. Bash and native PowerShell installers deploy/verify it before invoking `hermes pm install`, then verify the selected generation and engine patch hashes. Legacy installation remains supported. The metadata is included in provider wheels and in `VENDORED_FROM.json`'s metadata hashes. |
| Verification | Installer fixture suites, pin-drift gate, and `tests/test_vendored_provider.py`. |
| Upstream | Local deployment metadata; preserve during provider sync. |

Candidates that deliberately were **not** patched live in `CONTRACT_AUDIT.md`
(they need a product decision, not a mechanical fix).

### P26 — thread-owned audit persistence and partial-history health

| | |
| --- | --- |
| Files | `hermes_memory_provider/audit.py`, `hermes_memory_provider/__init__.py` |
| Date | 2026-10-09 |
| Reason | One initialization-thread SQLite connection dropped worker events; read errors looked like empty history. Updates had no recorded event and deletion events lacked durable target ownership. |
| Behaviour | Short-lived per-operation connections, a 100 ms busy wait, classified-store checks before writes, lifecycle serialization and sanitized failure counters. Read-only history raises on failed reads. Session/global selection excludes unknown ownership, while explicit operator selection permits broader inspection. Successful remember/update/forget/invalidate/private validation events retain target scope/session; history remains partial and best effort. Diagnostics include audit health without another default tool. |
| Verification | `tests/test_provider_audit.py`, `tests/test_provider_inspection.py`, and the real-audit lineage case in `tests/test_provider_engine_contract.py`: threads, locked stores, shutdown, replaced/foreign-store refusal, scoped/deleted events, valid bounded metadata, and read errors. |
| Upstream | Local provider integration; not sent upstream. Preserve during re-vendor. |

### P27 — bounded read-only provider inspection CLI

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` |
| Date | 2026-10-09 |
| Reason | Existing CLI inspection was keyword search only, without source-reference or recorded-history views. |
| Behaviour | `inspect --id` and `history --id` read existing stores without engine initialization or DDL. Session/global selection is the default; `--all-sessions` is explicit local-operator selection. Content/history are bounded and metadata is allowlisted. History supports JSON/text and labels partial coverage. Existing positional search is preserved. CLI also exposes the P28 Markdown projection while leaving engine JSON export unchanged. |
| Verification | `tests/test_provider_inspection.py` and `tests/test_provider_evidence.py`: scope/lineage exclusions, failures, content limits and read-only DB behavior. |
| Upstream | Local CLI extension; not sent upstream. Preserve during re-vendor. |

### P28 — exact references and Markdown evidence projection

| | |
| --- | --- |
| Files | `hermes_memory_provider/evidence.py` (new local module), `hermes_memory_provider/__init__.py`, `hermes_memory_provider/cli.py` |
| Date | 2026-10-09 |
| Reason | Source/author fields did not consistently carry exact host message IDs; a readable evidence view needed to preserve engine ownership and visibility. |
| Behaviour | Turn/identity capture adds references only for uniquely matching host messages with explicit IDs; explicit tool references remain caller assertions. Inspection marks stored origins unauthenticated; Markdown renders origin labels as stored claims. Shared read-only classification/snapshots show eligible engine rows and original lineage. Optional Markdown export escapes content, marks missing evidence and truncation, caps rows/content/index/lineage, and publishes a new file without touching the DB or overwriting an existing target. No transcript verification, Git writes, schema migration, pin widening or second memory backend. |
| Verification | `tests/test_provider_evidence.py`, provider inspection tests and engine-contract lineage checks cover exact/ambiguous/missing IDs, explicit origin, WAL snapshots, legacy engine tables, store refusal, source limits and export/DB compatibility. |
| Upstream | New local helper rather than copied memoryrepo code; design informed by `docs/MEMORYREPO_PROPOSED_PLAN.md`. Preserve module during re-vendor. |

### P29 — observable consolidation lifecycle

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` |
| Date | 2026-10-09 |
| Reason | The tracked automatic/session-end worker had no bounded status snapshot for operators. |
| Behaviour | Existing diagnosis includes in-memory worker state, trigger, start/finish times, monotonic duration, sanitized error class, reused/skipped trigger counts and shutdown-timeout state. Immutable snapshot replacement permits status reads without acquiring worker or foreground locks. Existing worker, budgets, tool exposure and engine ownership are retained; no durable job ledger or inferred cost fields. |
| Verification | `tests/test_provider_maintenance.py` and existing consolidation tests cover blocked model work, success/failure, overlap, worker construction/close/start failures, shutdown and reinitialization. Sleep/close `SystemExit` propagates while finalizing failed status. |
| Upstream | Local provider diagnostics; preserve during re-vendor. |

### P30 — no Hermes version requirement

| | |
| --- | --- |
| Files | `hermes_memory_provider/cli.py`, `hermes_memory_provider/__init__.py` |
| Date | 2026-10-10 |
| Reason | The provider enforced a `>=0.18,<0.20` Hermes range. The owner no longer wants a Hermes version requirement; a newer Hermes must not produce a warning or a failed check. |
| Behaviour | `SUPPORTED_HERMES_RANGE`, `TESTED_HERMES_VERSIONS` and `check_hermes_version` are removed, and `initialize` no longer logs a range check. `detect_hermes_version` stays; `doctor` prints the detected version for diagnosis only and the version never changes its exit code. |
| Verification | `tests/test_provider_db_path.py` (doctor/version surface), `tests/test_vendored_provider.py` (hashes and declarations). The onboarding smoke installs the newest Hermes. |
| Upstream | Not sent yet; repo-specific. Preserve during re-vendor. |

### P31 — selected-profile config, store resolution and read-only doctor

| | |
| --- | --- |
| Files | `hermes_memory_provider/configuration.py` (new local helper), `hermes_memory_provider/__init__.py`, `hermes_memory_provider/cli.py` |
| Date | 2026-10-10 |
| Reason | Engine-global config fallback could bleed settings or seed files. Provider banks, CLI, identity, backups and doctor could resolve different stores; reinitialization retained prior settings and ordinary SQLite opens could recreate a disappeared store. |
| Behaviour | Read selected-home YAML without writes, reject malformed/unreadable config, reset profile settings before each initialization, and share path resolution across surfaces. Explicit paths beat isolation; refuse lossy bank names and conflicting identity. Open the exact store through BeamMemory with config seeding disabled. Identity still tracks config changes for cache invalidation; backup includes the store actually open. Doctor uses Hermes' active home and read-only SQLite; `--no-fix` avoids constructors and diagnostic logs. Supplemental doctor checks cover runtime dependencies. Provider diagnostic repair gets the explicit active path and profile log directory. |
| Verification | `tests/test_provider_profiles.py` drives public initialization, config refusal, bank ambiguity, identity/backup consistency, reinitialization, active-home doctor and a disappearing-file race. Fresh subprocesses use the real audited engine constructors with two profiles, with and without `MNEMOSYNE_DATA_DIR`, and verify write isolation plus no default DB or config creation. Existing engine-contract, lifecycle and consolidation tests remain required. This is isolated runtime evidence, not live-gateway deployment verification. |
| Upstream | Not sent. Requires the P31 amendments to the audited engine patches in `../engine-patches/`: import-time default DB initialization removed, optional config seeding on constructors, and explicit diagnostic paths. Engine pin and P30 remain unchanged. |

### P32 — preserve source-reference identifier namespaces

| | |
| --- | --- |
| File | `hermes_memory_provider/evidence.py` |
| Date | 2026-10-10 |
| Reason | Hermes internal row IDs and platform message IDs can legitimately differ or collide; comparing them as one namespace dropped valid references. |
| Behaviour | Prefer explicit platform IDs, otherwise internal IDs, and record `message_id_namespace`. Normalize nonnegative integer host IDs. Check uniqueness within the selected namespace and session; refuse invalid or duplicated selected IDs. Preserve old references without inventing a namespace, and label the namespace or its absence in Markdown. All origins remain unauthenticated stored claims. |
| Verification | `tests/test_provider_profiles.py` and `tests/test_provider_evidence.py` cover cross-namespace collisions, same-namespace duplicates, integer IDs and legacy references. |
| Upstream | Local evidence helper; preserve during re-vendor. |

### P34 — loader resolution without PyYAML (Hermes 0.22+)

| | |
|---|---|
| File | `hermes_memory_provider/configuration.py` (`_mapping`, new `_yaml_safe_load`) |
| Date | 2026-10-15 |
| Reason | Hermes 0.22 dropped PyYAML from its venv (ruamel-only), so the hard `import yaml` raised `ModuleNotFoundError` and every profile-config read failed with `ProfileConfigError` — the provider could not resolve its DB path at all. |
| Behaviour | `_yaml_safe_load` resolves a loader this install actually ships: PyYAML when present (Hermes <= 0.21), then the internal `hermes_yaml.safe_load` (0.22+), then bare ruamel with YAML 1.1 semantics as a last resort. Same parse result on every Hermes release; no version pin. |
| Verification | `hermes mnemosyne doctor --no-fix` against a 0.22.0 image (PyYAML-free venv) resolves the DB and passes the config checks; the vendored-snapshot gate covers the hash update. |
| Upstream | Not sent; generally useful (affects every Hermes >= 0.22 install of this provider). |

### P33 - recall cutoff in prefetch cache identity

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` |
| Date | 2026-10-13 |
| Reason | Enabling an engine score cutoff must not reuse a previously cached broad result. |
| Behaviour | Include `MNEMOSYNE_RECALL_SCORE_FLOOR` in the exact-query prefetch cache key. Changing the cutoff refreshes context even when the query and database are unchanged. |
| Verification | `tests/test_provider_prefetch.py::test_prefetch_cache_observes_recall_score_floor_changes` fails with stale context before this patch and passes after it. |
| Upstream | Preserve while the audited engine recall cutoff is local. |

### P35 — consolidation survives a summariser TypeError

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (new `_exc_location`, new `_sleep_with_local_only`, the `sleep_beam.sleep()` call in the consolidation worker) |
| Date | 2026-10-26 |
| Reason | Session-end consolidation runs in a worker. Any `TypeError` raised by the summariser path escaped `beam.sleep()`, so the whole batch stayed unconsolidated until the next maintenance pass and the log showed only `TypeError: <redacted>`, hiding the raising frame. |
| Behaviour | The worker catches the `TypeError`, logs the raising `file:line` through `_exc_location()`, and retries the same batch once with the host LLM switched off (`_sleep_with_local_only()`), so the engine takes its local AAAK path and still consolidates. Rows already marked are skipped on the retry, so a retry cannot double-consolidate. The engine-side companion change is `_safe_summarise()` in `integrations/engine-patches/core-beam.py.patch`. |
| Verification | `tests/test_provider_consolidation.py` (retry path, log content, no double consolidation); injecting a `TypeError` into `summarize_memories` aborted `sleep()` before the patch and consolidates via AAAK after it. |
| Upstream | Not sent; the engine-side half is carried as an audited engine patch, so keep both halves together. |

### P59 — align prefetch overfetch with the default output budget

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` |
| Date | 2026-11-27 |
| Reason | Prefetch requested 16 candidates for a default five-row output. On frozen real conversations, the larger window admitted weaker neighbors and lowered automatic-context precision. |
| Behaviour | The overfetch floor is ten candidates, matching `profile.top_k * 2` for the default profile. Larger configured output budgets still scale normally. Filtering, deduplication, source policy, character limits and response contracts are unchanged. |
| Verification | `tests/test_provider_prefetch.py::test_prefetch_uses_ten_candidate_overfetch` pins the engine request. A predefined real-conversation dev sweep measured prefetch recall 0.26 -> 0.28, entry precision 0.112 -> 0.139, mean context 1151.7 -> 959.16 characters, with a small p50 improvement. Holdout confirmation is required before release. |
| Upstream | Not sent. |
| Numbering | P54 remains reserved; P59 follows P58. |

### P61 — lexically connected recent session context

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` |
| Date | 2026-11-27 |
| Reason | Semantic recall can miss a recent same-session user message that shares meaningful query vocabulary, weakening conversation continuity. |
| Behaviour | Prefetch may reserve one of its existing output slots for the most recent visible, unexpired, non-superseded `scope='session'` user row when it shares at least one meaningful token with the query. Global rows are excluded, exact duplicates are not re-added, and `MNEMOSYNE_PREFETCH_RECENT_USER=0` disables the source. Source text, output caps and character budgets are unchanged. |
| Verification | `tests/test_provider_prefetch.py::test_prefetch_adds_lexically_connected_recent_session_user` covers admission, no-overlap abstention, global-row exclusion and the disable switch. `test_prefetch_cache_observes_recent_user_changes` pins cache invalidation. Session-scoped and global real-conversation workloads check relevance and non-regression; holdout confirmation is required. |
| Upstream | Not sent. |
| Numbering | P54 remains reserved; P61 follows P60 (P60 was discarded). |

### P62 — two-row lexical session continuity

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` |
| Date | 2026-11-27 |
| Reason | P61's single recent user row improved continuity, but a predefined dev probe found one additional recoverable turn when a second lexically connected row was available. |
| Behaviour | The recent-session source returns up to `MNEMOSYNE_PREFETCH_RECENT_USER_LIMIT` rows, default two and clamped to 0–3. Each row must independently share a meaningful query token. Exact duplicates are removed across semantic and recent results, and the existing profile output cap still applies. Global rows remain excluded. The limit is part of prefetch cache identity. |
| Verification | `tests/test_provider_prefetch.py::test_prefetch_adds_lexically_connected_recent_session_user` now requires both connected rows. `test_prefetch_cache_observes_recent_user_changes` also varies the limit. Session and global real-conversation workloads decide effectiveness and non-regression; holdout confirmation is required. |
| Upstream | Not sent. |
| Numbering | P54 remains reserved; P62 follows P61. |

### P63 — semantic recent-session continuity

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` |
| Date | 2026-11-27 |
| Reason | Lexical continuity cannot recover a recent user row that is semantically related but uses different vocabulary. A predefined dev probe found five additional recoverable turns with a local cosine gate. |
| Behaviour | Within P62's existing session/validity/source/row-limit guards, a recent user row may qualify through meaningful lexical overlap or cosine similarity at least `MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY` (default 0.6). The query embedding is the already-cached local engine vector; stored vectors are read from `memory_embeddings`. Zero disables only the semantic path. No LLM, network call, new store or global-row path is added. The threshold is part of prefetch cache identity. |
| Verification | `tests/test_provider_prefetch.py::test_prefetch_recent_user_accepts_strong_semantic_similarity` covers semantic-only admission and the zero-disable path. The cache test varies the threshold. Session/global real-conversation workloads and holdout confirmation decide effectiveness and non-regression. |
| Upstream | Not sent. |
| Numbering | P54 remains reserved; P63 follows P62. |

### P64 — calibrate the semantic continuity default to 0.55

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`_prefetch_recent_user_similarity`) |
| Date | 2026-11-27 |
| Reason | A predefined development sweep found that the 0.6 default left one additional recoverable turn behind. Lowering the cutoff to 0.55 improved both automatic-context recall and entry precision; 0.5 added no further recall. |
| Behaviour | The semantic recent-session gate defaults to `MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY=0.55`. Explicit overrides, the zero-disable path, bounded local cosine comparison, and all P61–P63 session/global guards remain unchanged. The marker at the function also declares P63's previously unmarked site. |
| Verification | `tests/test_provider_prefetch.py::test_recent_user_semantic_similarity_default_boundaries_and_fallback` pins the default, just-above/just-below cosine admission, and invalid-value fallback. The fixed winner raised dev prefetch recall from 0.52 to 0.54 and holdout recall from 0.44 to 0.50 without changing explicit recall. Session/global workloads remain hard guards. |
| Upstream | Not sent. |
| Numbering | P54 remains reserved; P64 follows P63. |

### P66 — calibrate the semantic continuity default to 0.45

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`_prefetch_recent_user_similarity`) |
| Date | 2026-11-27 |
| Reason | A miss audit found one additional reachable development turn below the 0.55 cutoff. A predefined lower-band probe found that 0.45 improved automatic-context recall and entry precision; 0.40 added no further benefit. |
| Behaviour | The semantic recent-session gate defaults to `MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY=0.45`. Explicit overrides, the zero-disable path, bounded local cosine comparison, and all P61–P64 session/global guards remain unchanged. |
| Verification | `tests/test_provider_prefetch.py::test_recent_user_semantic_similarity_default_boundaries_and_fallback` pins the default, just-above/just-below cosine admission, and invalid-value fallback. The fixed winner raised dev prefetch recall from 0.54 to 0.56 and holdout recall from 0.50 to 0.52 without changing explicit recall or precision. Session/global workloads remain hard guards. |
| Upstream | Not sent. |
| Numbering | P54 remains reserved; P66 follows P65 (P65 was discarded). |

## Sync procedure (run on every upstream release)

**Triage decision (2026-11-10): keep `mnemosyne-memory 4.0.0` outside the
supported range for now.** `scripts/upstream-drift-check.py` reports `vendored
3.15.1, latest 4.0.0`. The 4.0.0 provider tree has substantial module and API
drift, and the newest-engine contract fails on `core/beam.py` before provider
contract tests. Keep the pin at `>=3.15.1,<3.16`; do not widen it or re-vendor
4.0.0 as part of unrelated work. Issue
[#58](https://github.com/juanmackie/mnemosyne-hermes/issues/58) records the
decision; issue #42 was closed early, before the port evidence existed. Revisit
through a separate compatibility port that maps the changed and removed
modules, preserves local patch behavior, and passes `CONTRACT_AUDIT.md` plus
`./test-all.sh --require-engine` against 4.0.0. Keep issue #58 open until that
evidence is green.

**Re-triage (2026-11-27): 4.0.0 is still the latest stable release.** The four
files the sync script printed as `REMOVED UPSTREAM` — `configuration.py` (P31),
`evidence.py` (P28), `review_ledger.py` (P42), `source_check.py` (P41) — never
existed upstream. They are local additions, declared in `VENDORED_FROM.json`
and reported as `LOCAL ADDITION`, so they are not drift. Already upstream in
4.0.0: P5 (`sync_turn(messages)`), the engine half of P20, and the `dr-recovery`
engine patch (raw sqlite3 backup). 4.0.0 drops the `seed_config` parameter from
`BeamMemory`/`Mnemosyne`; that is the newest-engine contract failure. A 3.15.1
store opened by 4.0.0 gains two additive tables (`media_assets`,
`media_moments`), and 3.15.1 still reads it.

**Re-triage (2026-12-17): the 4.x deferral is encoded in
`VENDORED_FROM.json` under `upstream_policy.deferred_engine_majors: [4]`.** The
weekly drift check reports deferred majors informationally, resolves the latest
engine contract against the newest non-deferred release, and does not open a
fresh issue for a deferred major. Revisit through the compatibility port above
when a 4.x feature becomes necessary or 3.15.1 is unavailable or end-of-life.

```bash
# 1. Get the new artifact, then diff vendored vs upstream
scripts/vendor-provider-sync.sh /path/to/site-packages/hermes_memory_provider

# 2. Triage every reported difference:
#    - upstream-only change -> re-vendor the file, update VENDORED_FROM.json
#    - local patch lost    -> re-apply it with the marker, keep the entry below
#    - new local need       -> add the marker + an entry here
#    - local addition       -> list it in VENDORED_FROM.json "local_additions"

# 3. Prove it
python tests/test_vendored_provider.py
python -m pytest tests -m 'not integration' -q
```

Widen the engine pin (`>=3.15.1,<3.16`) only after re-running the contract audit
in `CONTRACT_AUDIT.md` — the provider imports engine internals, so the range is
part of the contract, not a preference.

## Escalation trigger (vendor -> formal fork)

Promote this snapshot to a formal, separately-versioned fork if either holds:

- the local patch surface exceeds **~15% of vendored lines** (the vendored
  package is ~5.2k lines), or
- upstream diverges from or abandons the Hermes provider path (e.g. no working
  provider in a new release, or the Hermes integration is removed upstream).

**The first trigger is already met.** Measured 2026-11-09 against the
`mnemosyne-memory 3.15.1` sdist (`pip download --no-binary :all:`, so this is
the real upstream tree, not a copy of ours):

| | Lines |
| --- | --- |
| Upstream `hermes_memory_provider` | 5,217 |
| This snapshot | 9,326 |
| Net added | 4,109 (**78.8%**) |
| Of which new local-only modules | 1,208 (`configuration.py`, `evidence.py`, `review_ledger.py`, `source_check.py`) |

The threshold was 783 lines. Four of the seven upstream files are untouched
(`hermes_llm_adapter.py`, `persona_adapter.py`, `persona_tools.py`,
`sync_adapter.py`); the growth is concentrated in `__init__.py` (+1,874),
`cli.py` (+775) and `audit.py` (+252).

The consequence is concrete and already visible: the hash ledger mostly records
our own edits, a patch-regeneration commit silently dropped a hunk and left
`main` red for two weeks (see `../engine-patches/README.md`), and no patch in
this ledger has been offered upstream.

### Decision (2026-11-10): promote to a formal fork

The measured threshold is met by a wide margin and the patch-regeneration
failure demonstrates the maintenance cost of carrying this much local code as
a nominal upstream snapshot. We will promote the provider to a separately
versioned fork. This records the direction; it does not change the provider id,
engine pin, installer, or shipped source in this commit. Until the fork is
extracted and its migration is reviewed, keep the current digest gate,
`mnemosyne-memory[embeddings]>=3.15.1,<3.16` pin, and strict engine-contract
lane. The extraction work must preserve the documented Hermes contracts and
must not put a competing `mnemosyne` distribution or import package ahead of
the engine. General fixes that still apply cleanly upstream can be offered
separately; the fork decision does not replace that review.

### P36 — atomically claim pending approval writes

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_handle_apply_pending`) |
| Date | 2026-11-07 |
| Reason | Concurrent apply calls could both read a pending JSON record and commit duplicate memories before either removed it. |
| Behaviour | An exclusive `.applying` claim is created before reading/applying. A concurrent call fails closed. The claim is retained on ambiguous errors or crashes so a possibly committed write is not silently replayed; operators must inspect and recover that record. |
| Verification | `tests/test_provider_pending.py::test_concurrent_pending_apply_only_applies_once` gates a blocked first write and concurrent second apply; the fake BEAM must receive exactly one call. |
| Upstream | Not submitted separately; equivalent atomic claim helpers are now present in both the [repo-path provider](https://github.com/mnemosyne-oss/mnemosyne/blob/main/hermes_memory_provider/__init__.py) and [standalone provider](https://github.com/mnemosyne-oss/mnemosyne/blob/main/integrations/hermes/src/mnemosyne_hermes/__init__.py). |

### P37 — isolate concurrent prefetch cache payloads

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`prefetch`, `_prefetch_bank`, `_ensure_prefetch_state`) |
| Date | 2026-11-07 |
| Reason | Concurrent prefetch calls shared the last recall IDs and bank counts. One call could cache another query's recall IDs, so a later cache hit updated recall statistics for the wrong memories. |
| Behaviour | Keep recall IDs and bank counts in thread-local per-call state and snapshot that state into the query's cache entry. Aggregate diagnostic fields remain best effort. |
| Verification | `tests/test_provider_pending.py::test_prefetch_cache_payload_keeps_recall_ids_per_call` forces query A to pause after recall while query B overwrites the old shared fields; each cache entry must retain its own IDs. |
| Upstream | Not ported: the current upstream [repo-path provider](https://github.com/mnemosyne-oss/mnemosyne/blob/main/hermes_memory_provider/__init__.py) serializes the complete prefetch path under its Beam-access lock and has no analogous per-query prefetch cache. This patch targets the pinned snapshot's retired cache architecture. |

### P38 — make turn capture atomic

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`sync_turn`, `_atomic_sync_turn_writes`) |
| Date | 2026-11-07 |
| Reason | A later role write could fail after an earlier `remember()` had committed, leaving a partial user/assistant/tool turn. |
| Behaviour | Under the existing per-provider BEAM lock, use the pinned engine's `_deferred_commits` transaction to defer all `remember()` and enrichment commits until every selected role and identity write succeeds. Roll back the transaction on failure; refuse to write if the connection is not an idle deferred-commit BEAM connection. Retries then start from a clean turn, and concurrent calls serialize before opening their transaction. |
| Verification | `tests/test_provider_pending.py::test_sync_turn_failure_rolls_back_prior_role_write_and_retry_completes` and `::test_concurrent_sync_turns_commit_as_whole_turns`; real-engine regressions in `tests/test_provider_engine_contract.py` verify rollback, retry, and concurrent serialization. |
| Upstream | Candidate under [E09 in issue #828](https://github.com/mnemosyne-oss/mnemosyne/issues/828); not submitted pending maintainer guidance. The current upstream engine has `_deferred_commits`, but its provider also records in-memory verbatim-ledger proofs during each capture. A port must roll those back along with database writes; the pinned 3.15.1 helper cannot be copied unchanged. |

### P39 — doctor flags an engine without the audited patches

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` (`_engine_accepts_seed_config`, `doctor`) |
| Date | 2026-11-08 |
| Reason | Published `mnemosyne-memory` 3.15.1 has no `seed_config` constructor argument (see P31). After an engine reinstall without the audited patches the provider fails at runtime with `TypeError: ... unexpected keyword argument 'seed_config'` and nothing points at the cause (issue #37). |
| Behaviour | `doctor` adds a critical check that `BeamMemory.__init__` and `Mnemosyne.__init__` accept `seed_config`. A failure names the classes and the fix (`scripts/apply_engine_patches.py`). No runtime path changes; the argument stays required, with no fallback. |
| Verification | `tests/test_provider_db_path.py::test_engine_accepts_seed_config_check` runs the check against fake engine modules with and without the parameter. |
| Upstream | Not sent. Retire with the engine patches once an audited release ships `seed_config`. |

### P40 — source-grounded lessons and bounded manual memory review

| | |
| --- | --- |
| Files | `hermes_memory_provider/__init__.py`, `cli.py`, `evidence.py` |
| Date | 2026-11-08 |
| Reason | Apply the components-of-agent-memory findings using existing capture, evidence, consolidation and injection rather than introducing another store or background model loop. |
| Behaviour | Prompt guidance leaves salience to the agent, distinguishes hypotheses from tested lessons, records supporting evidence and keeps injected anchors small. `hermes mnemosyne review` reads at most 200 visible working/episodic rows and emits at most 100 mechanical review candidates with explicit coverage/truncation. References remain unauthenticated lookup aids; no factual verification, automatic merging, deletion, model call, engine initialization, new registration or database writes. |
| Verification | `tests/test_provider_inspection.py` covers visibility, byte-identical reads/refusals, limits, missing originals, duplicates and truncated-prefix exclusion; `tests/test_provider_prefetch.py` checks guidance. Both suites are registered in `scripts/checks.sh`. |
| Upstream | Not sent. |

### P41 — one-memory source checking with cited correction proposals

| | |
| --- | --- |
| Files | `hermes_memory_provider/cli.py`, `source_check.py` |
| Date | 2026-11-08 |
| Reason | The mechanical review queue cannot detect a plausible false note. Add a small, manually invoked semantic experiment before considering recurring reflection. |
| Behaviour | `review --id ID --evidence FILE` checks one visible complete memory against an explicitly supplied bounded transcript excerpt. Reuses `HermesAuxLLMBackend.complete` once, without engine construction, backend registry changes, extra credentials, transcript discovery or writes. Strict JSON verdicts distinguish supported/contradicted/insufficient; only contradictions may propose a replacement. Citations must name supplied messages and contain exact quotes. Existing references must match session, message and explicit namespace; legacy namespaces fail closed. Missing references are labelled operator-selected. Neither source authentication nor semantic entailment is claimed. Original/evidence SHA-256 hashes identify proposal inputs. |
| Verification | `tests/test_provider_source_check.py` (registered in `scripts/checks.sh`) covers citation/schema rejection, uncertainty/preservation, source bounds and namespace association, read-only CLI visibility, and scorer regressions. `bench/source_check_eval.py --run-model` evaluates eight authored synthetic cases via the existing Hermes model; deterministic unit-test judges validate plumbing only. |
| Upstream | Not sent. No automatic apply or scheduler is introduced. |

### P43 — provenance-backed source references for review

| | |
| --- | --- |
| Files | `hermes_memory_provider/evidence.py`, `source_check.py`, `cli.py` |
| Date | 2026-11-09 |
| Reason | Existing engine provenance rows link legacy memories to recorded sessions and turns even when `metadata_json` has no source reference. |
| Behaviour | Read-only snapshots use provenance as an unauthenticated source association when metadata lacks a reference. Review queues default to candidates with a reference or visible lineage; `--all-candidates` exposes the complete gap. Inspection output preserves provenance references, and source checking enforces transcript session, message and namespace matching. |
| Verification | `tests/test_provider_evidence.py`, `tests/test_provider_inspection.py` and `tests/test_provider_source_check.py` cover provenance-backed snapshots, inspection and citation association. |
| Upstream | Not sent. |
### P42 — measured explicit-correction loop

| | |
| --- | --- |
| Files | `hermes_memory_provider/cli.py`, `hermes_memory_provider/review_ledger.py` (new local module) |
| Date | 2026-11-09 |
| Reason | The review workflow produced a cited proposal but could not distinguish a user's explicit correction from a speculative check, and had no local way to measure whether its proposals were accepted or later proved wrong. |
| Behaviour | `review --id ID --evidence FILE --correction` reuses the P41 proposal-only source checker and requires the excerpt to contain a `user` message; `--correction-message-id` optionally pins which user message carried the correction. It appends one content-free event to `<db>.review-ledger.jsonl` beside the resolved store: review/trigger/verdict IDs, memory ID/store, session/visibility selector, original/evidence/replacement SHA-256, correction message ID and timestamp, with no memory text, transcript text, citation quotes, reason or replacement. A non-contradicted verdict is recorded too, without a proposal. `review-outcome --proposal ID --outcome accepted\|rejected\|corrected_again` reads the current memory with the recorded selector, reports `observed` (`matches_original`, `matches_proposal`, `changed_otherwise`, `missing`) plus unverified-outcome warnings, and stores that observation and source. `review-pending` lists proposals with no outcome. If a new explicit correction's original hash equals a prior proposal's exact replacement hash and proposes a different replacement, the prior proposal is marked `corrected_again` with source `observed_rerun`; this is the only inferred outcome. `review-stats` folds the ledger into counts, `accepted_verified`/`accepted_unverified`, `acceptance_rate`, `verified_acceptance_rate`, `false_correction_rate`, outcome sources and observed states. Rates are `null` until a proposal has a recorded outcome. The ledger is a local diagnostic sidecar, not a second memory authority; writes refuse symlinks and non-regular files, and malformed lines fail loudly. |
| Verification | `tests/test_provider_review_ledger.py` (registered in `scripts/checks.sh`) covers content exclusion, deterministic IDs, duplicate dedupe, successive outcomes, supported/insufficient reviews, malformed/truncated lines, unknown proposals, symlink refusal, CLI proposal→outcome→stats flow, read-only plain review, observed acceptance verification, pending lists, and exact-replacement supersession without duplicate rerun effects. `bench/source_check_eval.py` now reports `correction_pass_rate` and `false_proposal_rate` over its authored cases. |
| Upstream | Not sent. Deliberately no automatic apply, background scan, transcript fetch, schema change, tool registration or code self-modification. |

### P44 — doctor audits the resolved engine; the unavailable banner names the fix

| | |
| --- | --- |
| Files | `hermes_memory_provider/cli.py`, `hermes_memory_provider/__init__.py` |
| Date | 2026-11-10 |
| Reason | A desktop profile reported `BeamMemory.__init__() got an unexpected keyword argument 'seed_config'` at session start while the hourly cron path (a separate venv) ran the patched engine normally. The interpreter loading the plugin was never verified to resolve the same patched engine the installer put there. `install.sh` audits the patch digests when it applies them, but nothing re-checked them afterwards: an engine that lost every patch hunk except `seed_config` (the state a manual `patch(1)` attempt with `.rej` rejects leaves behind) passes the P39 signature check, and an unpatched importable copy passes install verification outright. The banner sent operators to the log without the command that explains and fixes the failure. |
| Behaviour | `doctor` prints the resolved engine file next to the version on the "engine importable" line, and adds a critical check "engine matches audited patches": the files the running interpreter resolves (`beam.py`, `memory.py`, `entities.py`, `llm_conflict_detector.py`, `diagnose.py`, `mcp_tools.py`) are hashed and compared against `integrations/engine-patches/manifest.json` `patched_sha256` digests. A mismatch fails doctor with the differing file names and the repair (`./install.sh --python <this interpreter>`). When no manifest sits beside the provider (a copied plugin install or a wheel without the repo) or the engine package has no filesystem `__file__`, the audit is skipped and printed as a `[note]` instead of gating. The audit reads bytes only; `doctor --no-fix` remains constructor-free and write-free (P31). The unavailable-session banner now names `hermes mnemosyne doctor --no-fix` as the diagnosis step. Install-time verification (`install.sh`, `install.ps1`) now also fails when the resolved engine imports but `BeamMemory`/`Mnemosyne` reject `seed_config`, instead of reporting a successful install against a shadowing unpatched copy. |
| Verification | `tests/test_provider_db_path.py::test_engine_patch_audit_*` run the audit helper against synthetic manifests and engine trees (all-patched, one file at the original digest, missing file, missing manifest, missing `__file__`). `install.sh` and `install.ps1` engine-selection gates were exercised by review; end-to-end coverage rides on the existing installer harness. No engine source is changed. |
| Upstream | Not sent. Retire the audit with the engine patches once an audited upstream release supplies `seed_config` and the audited behaviour. |

### P45 — absolute self-imports bind to the deployed package

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` |
| Date | 2026-11-10 |
| Reason | The `mnemosyne-memory` wheel ships a top-level `hermes_memory_provider` package into site-packages (unpatched upstream: `__init__.py`, `cli.py`, `audit.py`; local-only modules such as `evidence.py`, `review_ledger.py`, `source_check.py` and `configuration.py` do not exist there). Lazy absolute imports inside the deployed provider (`from hermes_memory_provider.evidence import ...`, used by the review, source-check, audit, prefetch and DB-path paths) resolved against that upstream copy in copied installs (`./install.sh --copy`, Windows without Developer Mode): the deployed process silently ran unpatched provider code, and the local-only modules raised `ImportError` wherever they were not wrapped. Symlinked installs were unaffected (the T7 path insertion makes the deployed package importable under its canonical name). Found while investigating the desktop unavailable-engine report (the engine wheel bundles a same-named, same-claim provider — the exact "which copy won?" ambiguity from that report, one level up). |
| Behaviour | At module import, the deployed package aliases itself into `sys.modules["hermes_memory_provider"]` when it is a proper package (`__path__` set), via `setdefault`. Symlinked installs behave as before (same files, now one instance instead of two). Copied installs now bind every absolute self-import to the deployed package. No import is made earlier or later than before; no name is removed from `sys.modules`. |
| Verification | `tests/test_provider_loader.py::test_copied_install_absolute_imports_bind_to_deployed_package` builds a copied install beside a synthetic unpatched `hermes_memory_provider` on `sys.path` and asserts the evidence module and the registered provider resolve to the deployed copy. Manual check: the banner/doctor path is unaffected when no shadow exists. |
| Upstream | Not sent. Upstream's own deployment mode is the bundled package; this alias only affects processes that load the deployed snapshot, which is this repository's install path. |

### P46 — identify the engine in gateway initialization failures

Initialization failures include the running Python executable and the resolved
`mnemosyne` package file or namespace paths, plus the doctor command. This makes
interpreter drift visible in the existing unavailable response and gateway log.
Availability and session initialization check both engine constructor signatures
and reject namespace packages before opening the store. Doctor reports the same
interpreter and package details on import failure. Doctor and the installers
require the imported package to match the installed distribution, even if the
doctor hash audit is unavailable. Regression coverage is in
`tests/test_provider_db_path.py` and `tests/test_install.py`.

### P47 — doctor's fix path re-applies the audited engine patches

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` (`_repair_engine_patches`, `doctor`) |
| Date | 2026-11-11 |
| Reason | Issue #55: a Hermes PM dependency-generation rebuild installs a fresh upstream `mnemosyne-memory` wheel, so the audited patches vanish from the selected generation and `hermes mnemosyne doctor --no-fix` fails the `seed_config` and digest checks until the applier is re-run by hand. The repo cannot hook Hermes PM, and re-running the whole installer for this is heavyweight. Doctor runs under the selected generation's interpreter, so its fix path is the repair that targets the active generation — but its gate raised `SystemExit` before any fix could run, and its failure messages named only the installer or the applier script. |
| Behaviour | In fix mode (no `--no-fix`), when the `engine patches applied` or `engine matches audited patches` critical checks fail and the imported engine matches the installed distribution (P46 guard), doctor loads the audited applier (`scripts/apply_engine_patches.py`, located beside the manifest that `_engine_patch_audit` verifies against) and re-applies the audited patch set in-process. The applier refuses any source that is not the audited upstream revision, keeps verified originals, writes atomically, and is idempotent — doctor can never invent or force a patch, and a shadowing engine copy is refused. After a file-changing repair the failed checks are re-evaluated against the on-disk digests (the modules this process already imported stay pre-repair code), the report shows them as PASS with a restart note, and doctor skips the engine runtime diagnostics (they would describe stale in-process behavior) with an explicit restart instruction. `--dry-run` prints the applier's plan under `[note]` without writing. `--no-fix` — and therefore `scripts/update.sh` — never attempts a repair. Copied provider installs (no manifest beside them) keep pointing at `./install.sh`. |
| Verification | `tests/test_doctor_patch_repair.py` starts from a fresh stub engine generation (no `seed_config`, digests off the audited set) against the real provider, real applier and a fixture manifest: `--no-fix` fails and writes nothing, fix mode repairs and doctor exits 0, a fresh `--no-fix` passes, a repeated PM rebuild is repaired again, an unknown source revision is refused byte-identically, and `--dry-run` plans without writing. In-process wiring tests assert the repair only runs in fix mode when a patch check failed. The installer lane (`tests/test_install.py::test_pm_rebuild_reapplies_audited_patches_to_selected_generation`) re-applies the patches to a PM-selected generation after a simulated rebuild. |
| Upstream | Not sent. The applier and manifest are this repository's local deployment machinery; upstream has no engine-patches tree to repair. |

### P48 — exact structured labels narrow fully labeled recall results

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` |
| Date | 2026-11-15 |
| Reason | The synthetic PrecisionMemBench replay exposed canonical names and aliases as separate seed fields, but the provider's recall candidates did not return their stored metadata. The tested rerankers missed the active-pass floor. |
| Behaviour | After private engine recall, the provider reads metadata for each returned ID. It narrows private candidates only when every row has a valid `canonical_name` or `aliases` label and at least one label appears as an exact token phrase in the query. Missing, malformed, invalid, mixed or non-matching labels preserve engine results. Label sizes and counts are bounded. Shared-surface results are merged later and are not filtered by P48. |
| Verification | `tests/test_provider_db_path.py` covers exact label narrowing, missing and mixed metadata, unmatchable labels, and deeply nested invalid JSON. `bench/precisionmembench/run_eval.py` maps structured names and aliases into metadata and marks reports `structuredLabelMetadata: true`; the synthetic PMB replay measured 39/43 active passes with 1 missing belief. The full 12,559-probe synthetic scorecard seeds no structured labels, so it verifies fallback compatibility and the three recorded opt-in engine flags, not P48's narrowing path. It measured 1.000 tool answerable recall, 0/2,851 fabricated returns, 0 expired facts, 0/628 planted secrets stored, 0 probe errors and 0.982 prefetch answerable recall. No live store was read. |
| Upstream | Not sent. |

### P49 — bounded fuzzy structured-label evidence

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_handle_recall`, `_query_contains_label`, `_within_one_edit`) |
| Date | 2026-11-16 |
| Reason | P48 accepted only exact label token phrases. A misspelled query token ("typscript", "mongod", "eror") therefore left the engine's fuzzy lexical candidates unfiltered, and semantically adjacent but unrelated beliefs entered the context. |
| Behaviour | Under the same "all private rows fully labeled" guard, a query window whose token sequence differs from a label by at most one token, and that token by at most one Damerau edit (insert, delete, substitute, transpose), counts as label evidence. Exact phrases still match first. Unlabeled, malformed, mixed, or non-matching rows keep engine order; shared-surface rows are still merged after this step. Token length/count bounds are unchanged. |
| Verification | `tests/test_provider_label_recall.py` covers the one-edit matcher and the all-labeled guard; `tests/test_provider_db_path.py` retains the P48 metadata gating coverage. `research/autoresearch-results.tsv` records the autoresearch iterations on the pinned public suite. The full synthetic 12,559-probe corpus seeds no structured labels, so P49 is inert there by construction. |
| Upstream | Not sent. |

### P50 — zero-result fuzzy query expansion from structured labels

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`__init__`, `_handle_remember`, `_handle_recall`, `_index_search_labels`, `_expand_query_with_labels`) |
| Date | 2026-11-16 |
| Reason | A two-edit transposition ("typsecript") produced zero engine candidates, so no result-side filter could recover the expected memory. The engine's lexical path does not do Damerau transpositions. |
| Behaviour | On remember, single-token structured labels from metadata are collected into a bounded (<=2048 entry) per-provider index. On recall that returns no rows, the query is retried once with any token within one Damerau edit of an indexed label replaced by that label. The original query still drives P48/P49 evidence checks. Stores without structured labels keep an empty index and never retry. |
| Verification | `tests/test_provider_label_recall.py` covers the bounded index, the one-shot retry, the no-retry path and unlabeled stores; `research/autoresearch-results.tsv` records the autoresearch iteration on the pinned public suite. The synthetic corpus seeds no structured labels, so this path is inert there. |
| Amendment (2026-11-16) | The shared one-edit check used by P49/P50 also requires the leading two characters to agree (a swap of the first two is still allowed). This preserves the benchmark's prefix guard: "mango" is one edit from "mongo" but must not expand to it. |
| Upstream | Not sent. |

### P51 — abstain when no labeled row matches the query

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_handle_recall`) |
| Date | 2026-11-17 |
| Reason | The pinned public PrecisionMemBench replay measured five over-return failures, all of them fully labeled rows with zero label evidence for the query (e.g. "what's our stack?" -> b-react-entity). P48 kept engine order in the no-match case, so the semantic guess was served with no structured support. |
| Behaviour | Under the same "all private rows fully labeled" guard, when no row's label is an exact or one-edit match for a query window, recall returns zero rows instead of the engine's guess. Rows with any label evidence still narrow as in P48/P49. Unlabeled, malformed or mixed rows keep engine results. Relation expansions resolve in the adapter after recall and are unaffected; shared-surface rows still merge after this step. |
| Verification | `tests/test_provider_label_recall.py::test_abstains_when_no_labeled_row_matches_the_query` and `test_abstains_only_when_every_row_is_labeled` pin the path engine-free. PrecisionMemBench replay: 43/43 active passes, 0 over-returns, 0 missing beliefs (score 4300). The 800-probe held-out synthetic sweep stayed green (tool answerable recall 1.0, 0 fabricated rows from 183 fabricated probes, 0 expired served, 0 errors) — the path is inert on unlabeled stores. |
| Upstream | Not sent. |

### P52 — one-edit fuzzy evidence needs two characters on the shorter side

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_within_one_edit`) |
| Date | 2026-11-17 |
| Reason | A one-edit delete between a one-character query token and a two-character label token ("s" vs "TS") counted as evidence under P49. That match cannot be a typo; it only attaches label narrowing to noise. |
| Behaviour | The shared one-edit check returns false when the shorter side is a single character, after the exact-match short-circuit. Insertion of one character into a two-plus-character token is unchanged. Applies to P49 narrowing and the P50 expansion index. |
| Verification | Evaluator 2026-11-17: 43/43 active passes, 0 over-returns, 0 missing (score 4300, unchanged). 800-probe held-out sweep green (recall 1.0, 0 fabricated rows, 0 expired, 0 errors). No fixture relies on single-character fuzzy pairs. |
| Upstream | Not sent. |

### P53 — restore the query once more before abstaining

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_handle_recall`, `_label_matched_rows`) |
| Date | 2026-11-17 |
| Reason | P51 abstains on fully labeled rows with zero label evidence. For two-edit-typo queries, the engine can return rows that all lack evidence — the restored query (P50) ranks the right row, but it was never issued because the first call was non-empty. |
| Behaviour | When P48/P49 narrowing finds no match in a fully labeled set and the P50 expansion rewrites the query, recall retries once with the restored query before abstaining. Evidence is checked against the original query (as in P50). A mixed-metadata retry keeps engine order (P48 contract); a fully labeled retry with no match abstains (P51). Extracted the metadata-read and evidence pass into `_label_matched_rows`. |
| Verification | Evaluator 2026-11-17: 43/43, 0 over-returns, 0 missing (score 4300). 800-probe held-out sweep green. Engine-free coverage: `test_abstaining_recall_retries_with_restored_query`, `test_abstaining_recall_without_expandable_tokens_returns_zero`, all prior label-recall tests (23 pass). |
| Upstream | Not sent. |

### P55 — model and engine provenance on stored lessons

| | |
| --- | --- |
| Files | `hermes_memory_provider/__init__.py` (`_handle_remember`, `_handle_recall`, `_handle_get`, `_prefetch_bank`, `system_prompt_block`, the `_stamped_metadata` / `_provenance_line` helpers and the `_provenance_*` / `_row_metadata` reads), `hermes_memory_provider/hermes_llm_adapter.py` (`active_model_id`, `_clean_model_id`) |
| Date | 2026-11-19 |
| Reason | P40 separates hypotheses from tested lessons but stores no record of the model or engine that produced one. Hermes users switch models often, so after a switch a recalled lesson implied it had been learned under the current model. The Self-Improvement Memory work (arXiv:2611.18856v1) shows that a lesson which survives a model or benchmark switch carries its provenance: treat entries as prior experience, not current instruction. |
| Behaviour | Every lesson write records `metadata.provenance = {model, hermes_version, engine_version, recorded_at}` on the existing write: `mnemosyne_remember`, a `remember` operation inside `mnemosyne_batch`, and an approved `mnemosyne_apply_pending` replay (the stamp is made when the write is staged — that is when the proposing model is known — and the approved replay preserves it, so `recorded_at` stays the proposal time even if approval comes days later under another model). Turn capture (`sync_turn`, `on_delegation`, `on_memory_write`) is deliberately not stamped: it stores transcript rows, not lessons, and its worker thread cannot see the per-turn runtime model. No schema change, no new table, no new key, no network call, no registration. The model id comes from `agent.auxiliary_client._read_main_model()` — the helper Hermes' own plugin-LLM facade uses, which prefers the live per-turn runtime override and falls back to `config.yaml` `model.default` — and from an explicit `MNEMOSYNE_MODEL_ID` declaration when the host reports nothing (measurement arms, scripts). Any failure stores `model: null`; a value is never guessed and never synthesised from the current provider. Recall rows and `mnemosyne_get` gain one `learned_under` field ("learned under model X, engine 3.15.1, …"), and prefetch injection gains at most one indented line per row. Legacy rows without provenance render byte-identically. Ranking, tool exposure and store layout are unchanged. `system_prompt_block` extends the P40 guidance with the lesson shape (root cause, what was tried, what was expected, what happened, failed attempts kept, one short structured label for the root cause) and with "a recalled lesson is prior experience from the model and engine named on it". |
| Verification | `tests/test_provider_provenance.py` (engine-free): the host helper and the declared fallback (the host answer wins), `null` for an unknown model, stamping without mutating caller metadata, legacy rows unchanged on all three surfaces, `mnemosyne_get` decoding the stored `metadata_json` string, exactly one extra line per prefetch row, malformed metadata ignored or passed through, guidance text present. `tests/test_provider_engine_contract.py::test_lessons_carry_the_model_and_engine_they_were_learned_under` proves the same round trip against the real pinned engine: the stamp persists, `get`/`recall`/prefetch each show one line, and an undeclared, hostless write stores `model: null`. `tests/test_vendored_provider.py` gates the snapshot hashes and this entry. `bench/scorecard` carries the carried-lesson probe (`bench/sim` kind `carried_lesson`) that measures the same lesson written under one model and queried under another; see `bench/scorecard/README.md`. The model-id read itself is recorded in [../../research/hermes-model-id-spike.md](../../research/hermes-model-id-spike.md). |
| Upstream | Not sent. Depot-specific: upstream has no equivalent of `MNEMOSYNE_MODEL_ID`, and the model-id read depends on a private Hermes helper that fails to `null` rather than to a wrong value. |
| Numbering | P54 stays reserved for the P51 opt-out switch named at the end of `research/research_log.md`; it is planned, not landed, so this patch takes P55. |

### P56 — doctor notes a gateway that predates the engine on disk

| | |
| --- | --- |
| Files | `hermes_memory_provider/cli.py` (`_engine_newer_than_boot`, `_gateway_engine_freshness_note`, doctor note wiring) |
| Date | 2026-11-20 |
| Reason | A running gateway keeps imported engine code for the life of the process. A PM generation rebuild or patch re-apply after its boot leaves fresh-process doctor green while the live process serves stale code; on one host turn capture silently stopped for two days while MCP recall kept answering, because the gateway had booted onto an unpatched generation. |
| Behaviour | Doctor compares the newest engine source mtime (excluding `__pycache__`) against the running gateway's boot time (`gateway.pid` record, `/proc/<pid>/stat` starttime, `/proc/stat` btime). When engine files are newer it prints one `[note]` line recommending a restart. Informational only: the exit status is unchanged, and unreadable inputs (no `gateway.pid`, dead pid, non-Linux) yield no note. |
| Verification | `tests/test_provider_doctor_freshness.py` (engine-free): mtime comparison including `__pycache__` exclusion, missing/garbage records fail soft, live-process note on Linux. `tests/test_vendored_provider.py` gates the snapshot hashes and this entry. |
| Upstream | Not sent. Depot-specific: reads Hermes' `gateway.pid` record and Linux `/proc`. |
| Numbering | P54 was reserved for the P51 opt-out switch and is now landed below; P55 landed; P56 took the next slot. |

### P54 — opt-out switch for P51 strict label abstention and complete prefetch cache keys

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_env_disabled`, `_handle_recall`, `_prefetch_cache_key`) |
| Date | 2026-11-26 |
| Reason | P51 abstains on fully labeled recall sets with zero label evidence, which yields 43/43 on PrecisionMemBench at the cost of 0/21 on label-disjoint paraphrase queries (`research/paraphrase_probe.py`). Operators on labeled stores need an explicit opt-out switch without reverting the snapshot. Separately, `_prefetch_cache_key` included only `MNEMOSYNE_RECALL_SCORE_FLOOR` and could serve stale cached context when `MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS`, `MNEMOSYNE_CAPTURE_TEMPORAL`, `MNEMOSYNE_RECALL_CORRECTION_PRIORITY`, or label/confidence flags were toggled. |
| Behaviour | `MNEMOSYNE_LABEL_STRICT_ABSTAIN` defaults on (preserving P51); setting `0`/`false`/`no`/`off` disables strict label abstention and preserves engine results when no label matches. `_prefetch_cache_key` now includes all five recall-guard/confidence env flags. |
| Verification | `tests/test_provider_label_recall.py`, `tests/test_provider_prefetch.py`, `research/evaluate.py` (43/43 default), and `research/paraphrase_probe.py` (recovers raw engine hits with `MNEMOSYNE_LABEL_STRICT_ABSTAIN=0`). |
| Upstream | Not sent. Local label-narrowing policy and cache-key hygiene. |

### P57 — hydrate P50 label index on initialize and batch recall/prefetch metadata reads

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_initialize_session`, `_hydrate_search_label_index`, `_batch_row_metadata`, `_row_metadata`, `_row_provenance_line`, `_label_matched_rows`, `_handle_recall`, `_prefetch_bank`) |
| Date | 2026-11-26 |
| Reason | `_search_label_index` (P50) was populated only in memory during `_handle_remember`, so typo-recovery expansion silently stopped working after every gateway restart. Separately, `_handle_recall` called `self._beam.get(id)` per candidate in `_label_matched_rows` and a second time per row in `_row_provenance_line` (10 queries per 5-row recall), and `_prefetch_bank` called `beam.get(id)` per row outside `_beam_access_lock`. |
| Behaviour | `_initialize_session` resets `_search_label_index` and hydrates up to 2,048 single-token structured labels from the newest 2,048 visible `working_memory`/`episodic_memory` rows per table (trade-off: labels present only in rows older than the newest 2,048 per table are not preloaded on restart, avoiding full-table startup scans). `_batch_row_metadata` resolves metadata in one batched SQL query per table (falling back to `beam.get` for non-SQLite test doubles) under the Beam lock in prefetch, and shares the parsed metadata dict across label matching and P55 provenance rendering. |
| Verification | `tests/test_provider_label_recall.py` (restart hydration and single-pass metadata lookup count), `tests/test_provider_provenance.py`, and real-engine contract/prefetch suites. |
| Upstream | Not sent. |

### P58 — prefetch relative adjusted-score floor drops weak trailing distractors

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`PrefetchProfile`, `_prefetch_bank`) |
| Date | 2026-11-26 |
| Reason | Automatic `prefetch()` let weak trailing single-token distractors and raw transcript echoes enter prompt context alongside strong answers, causing `bench/hermes_prefetch_eval.py` to fail `held-distractor` and `held-correction-retirement` (12/14). |
| Behaviour | `PrefetchProfile.min_relative_score` (default `0.45`) filters candidates whose `_prefetch_adjusted_score` falls below `0.45 * best_adjusted_score` after quality-adjusted sorting, while retaining strong multi-answer hits. |
| Verification | `bench/hermes_prefetch_eval.py --require-pass` passes 14/14 (up from 12/14); `tests/test_provider_prefetch.py` and `bench/scorecard/gate.py` stay green. |
| Upstream | Not sent. |

### P59 — opt-in multi-signal recall confidence verdict and diagnostics counters

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_assess_recall_confidence`, `_handle_recall`, `_prefetch_cache_snapshot`, `_handle_recall_diagnostics`) |
| Date | 2026-11-26 |
| Reason | Explicit recall returns ranked rows with no structured trust signal, forcing the model to guess whether weak/unrelated matches are answerable. |
| Behaviour | Behind `MNEMOSYNE_RECALL_CONFIDENCE_ENABLED=1` (default off so existing response contracts stay unchanged), `_handle_recall` attaches a deterministic `confidence` object (`band`: `HIGH`/`MODERATE`/`LOW`/`NONE`, `answerable`, `top_score`, `score_margin`, `reason`) derived from score, topic signal, margin, and token overlap, and records content-free per-band counts in prefetch and recall diagnostics. |
| Verification | `tests/test_provider_prefetch.py` covers all four bands, default-off preservation, and PII-safe diagnostics counters. |
| Upstream | Not sent. |

### P60 — doctor read-only embedding-dimension mismatch note

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` (`_embedding_dim_mismatch_note`, `doctor`) |
| Date | 2026-11-26 |
| Reason | Changing `MNEMOSYNE_EMBEDDING_DIM` (e.g., evaluating a 768-dim model against an existing 384-dim `vec_working`/`vec_episodes` table) fails silently or errors at query time unless the store is reindexed. |
| Behaviour | When `MNEMOSYNE_EMBEDDING_DIM` is set and the resolved DB exists, `doctor` inspects `sqlite_master` read-only (`mode=ro`) for `vec_working`/`vec_episodes` vector dimensions and emits an informational `[note]` naming any mismatch and `mnemosyne reindex`. Never creates files, writes to the DB, or changes the exit code. |
| Verification | `tests/test_provider_db_path.py` covers matching, mismatching, unset, and missing-DB cases. |
| Upstream | Not sent. |

### P61 — doctor read-only embedding-store health (model drift, coverage, orphans)

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` (`_embedding_config_model`, `_active_embedding_model`, `_embedding_store_health`, `_embedding_model_mismatch`, `_embedding_store_notes`, `doctor`) |
| Date | 2026-11-29 |
| Reason | Issue #65: after an embedding-model switch the store keeps vectors from the old model, and recall scores across models without any visible error. Issue #67: coverage gaps and orphan vector rows are equally invisible from `doctor`. |
| Behaviour | `doctor` opens the resolved store read-only (`mode=ro`, the same pattern as P60) and compares the `memory_embeddings.model` distribution against the active model (`MNEMOSYNE_EMBEDDING_MODEL` > `<db>/../../config.yaml` > `$MNEMOSYNE_DATA_DIR/config.yaml` > `BAAI/bge-small-en-v1.5`, matching `mnemosyne.core.embeddings._DEFAULT_MODEL`; the config is read by a stdlib scalar scanner so a bare venv with no YAML loader still works). When the majority of stored vectors disagree with the active model it adds a critical `[FAIL] embedding model matches store` check, so `doctor --no-fix` exits 1. When embeddable working rows (non-empty content) are unembedded (< 99% coverage or >= 50 rows) or orphan `memory_embeddings`/`vec_working` rows exist (the vec0 count only when `sqlite_vec` loads), it prints a `[note]` naming the counts and the `mnemosyne-maintain.py` command that inspects or heals them. Never creates the store, never writes to it, and never changes the exit code for a note. |
| Verification | `tests/test_provider_db_path.py` covers majority mismatch (exit 1, store byte-identical), a matching model passing, coverage/orphan notes, and a missing store or missing `memory_embeddings` staying silent. `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P62 — recent-session continuity (restored)

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_prefetch_recent_session_user_limit`, `_prefetch_recent_user_similarity`, `_prefetch_query_embedding`, `_recent_user_semantically_related`, `_prefetch_recent_session_users`, `_prefetch_bank`, `_prefetch_cache_key`) |
| Date | 2026-11-30 |
| Reason | Automatic context lost conversation continuity: a user turn whose wording did not match the distilled memory bank received no earlier message from the same session. The behaviour existed as P61-P66 and was lost when the phase-0/1 branch rewrote this file from an older base (`b0f0fe2`); measured on the frozen session workload, automatic-context recall fell 0.56 → 0.28 and mean context 396 → 127 chars. |
| Behaviour | Prefetch injects up to `MNEMOSYNE_PREFETCH_RECENT_USER_LIMIT` (default 2, range 0..3) of the newest `[USER]` rows from the active session, and only those rows: `scope='session'`, matching `session_id`, live (`valid_until` null or future) and not superseded. A row qualifies when it shares a meaningful token with the query, or when its stored local vector clears the cosine gate `MNEMOSYNE_PREFETCH_RECENT_USER_MIN_SIMILARITY` (default 0.45, clamped to 0..1 with a logged fallback on invalid input); a gate of 0 disables only the semantic half. `MNEMOSYNE_PREFETCH_RECENT_USER=0` disables the feature. Injected rows run only when recall returned nothing for the turn: they reserve their slots inside the existing `top_k` budget, are deduplicated against recall output, and never enter the bank when low quality. Without that gate a raw `[USER]` transcript row displaced a distilled row that already answered the query, which the published prefetch evaluation grades as irrelevant (`held-distractor`: 13/14 cases). The semantic gate reuses the engine's cached local query embedding: no second model, provider key or network call. All three knobs are part of the prefetch cache key. |
| Verification | `tests/test_provider_prefetch.py` covers lexical injection when recall is empty, the unrelated-query and `scope='global'` exclusions, the disable flag, strong semantic similarity (`[1, 0]`), the inclusive 0.45 boundary with invalid/out-of-range fallback, and cache-key invalidation for each knob. `python tests/test_vendored_provider.py` gates the snapshot hash. Measured on the frozen session workload with the gate in place: automatic-context recall 0.50 (unconditional injection reached 0.56 but fails the published prefetch evaluation), explicit recall 0.68, precision 0.500, mean context 217 chars. This gate is the measured cost of the `held-distractor` contract, which predates P62. |
| Upstream | Not sent. |

### P63 — open loops injected into every prefetch (proactive task continuity)

| | |
|---|---|
| File | `hermes_memory_provider/__init__.py` (`_prefetch_open_loops_enabled`, `_prefetch_open_loops_limit`, `_split_task_progress_body`, `_open_loop_due`, `_prefetch_open_loops`, `prefetch`, `_prefetch_cache_key`, system-prompt guidance) |
| Date | 2026-12-07 |
| Reason | The provider already stored unfinished work as `task:progress` canonical slots (one current value per task, metadata status/next_step/blockers), but nothing ever surfaced them: prefetch model slots read only `model:*` categories and bank recall is query-driven, so a generic opener never matched an open loop — the same latent bug P19 fixed for identity. The agent had to remember to ask "where did we leave off?", which is the opposite of proactive. |
| Behaviour | `prefetch()` injects a `## Mnemosyne Open Loops` block at the front (after identity) on every turn, query-independent: open `task:progress` slots for the owner, overdue first, then by due date, capped by `MNEMOSYNE_PREFETCH_OPEN_LOOPS_LIMIT` (default 5; 0 disables the count). Slots with metadata status done/complete/cancelled/closed are skipped; a slot with no status reads as open. `MNEMOSYNE_PREFETCH_OPEN_LOOPS=0` disables the block. Rows already surfaced by bank recall are deduplicated, and both knobs are part of the prefetch cache key. No open loops is a no-op. The system-prompt guidance (only when `mnemosyne_task_progress` is exposed) tells the agent to record unfinished work as open loops and close them with status `done` or `clear`. No new tool, no new store, no schema change, no engine patch: the loop is recorded and closed with the existing `mnemosyne_task_progress` tool. |
| Verification | `tests/test_provider_prefetch.py` covers injection on a generic opener, overdue-first ordering, closed-slot skipping, no-status slots reading as open, the limit and both env disable paths, dedup against bank recall, and body/metadata parsing. `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P67 — injected context is a decision input, not a caveat list

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`system_prompt_block`) |
| Date | 2026-12-02 |
| Reason | The prompt told the agent to read an injected block and to distrust it, but never named the two proactive actions the block enables: continuing work from earlier in the session, and acting on an open loop. It also applied uniform doubt ("check original sources before relying") to every memory, so a fresh, stated row cost as much verification as a stale inferred one. |
| Behaviour | The consumption guidance now covers both injected block headers (`## Mnemosyne Context`, `## Mnemosyne Open Loops`) and gives one decision rule: answer from it, continue the earlier work instead of asking again, treat an open loop as work still to do. Trust is graded by the metadata the block already renders: act on recent, stated rows; check the original source for stale, disputed or inferred ones. No new tool, key, store or injected content; the block text and its size are unchanged. |
| Verification | `tests/test_provider_prefetch.py::test_system_prompt_matches_native_memory_and_configured_tools` asserts the proactive clauses and the trust gradient. `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P68 — open loops are injected only when the agent can close them

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_prefetch_open_loops`) |
| Date | 2026-12-02 |
| Reason | P63 injected the open-loops block on every turn, but its closing path is `mnemosyne_task_progress`, which is not among the four default tools. A default install therefore saw unfinished work it could never clear, and a finished loop nagged every turn forever — the stale-loop failure P63 itself documents. |
| Behaviour | The block is skipped unless `mnemosyne_task_progress` is exposed by the active configuration (`memory.mnemosyne.tools`, including `["*"]`). The store is still read the same way; only the injection is gated. No new tool, knob or store: an operator who wants open loops opts into the tool they need to close them. |
| Verification | `tests/test_provider_prefetch.py::test_open_loops_not_injected_when_no_tool_can_close_them` asserts no block without the tool and the block with it; the existing open-loop tests now expose the tool. `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P69 — stale open loops expire from prefetch after a configurable window

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_prefetch_open_loops_max_age_days`, `_parse_open_loop_timestamp`, `_open_loop_updated_date`, `_open_loop_due`, `_prefetch_open_loops`, `_prefetch_cache_key`) |
| Date | 2026-12-08 |
| Reason | P63/P68 keep injecting an open loop until the agent closes it, but an undated loop nobody ever closes is indistinguishable from active work forever. After a month the block is mostly noise, and a loop with a malformed due date (`2026-99-99`) was treated as dated and so bypassed any age reasoning. |
| Behaviour | An open loop without a due date is skipped once its last known timestamp (`updated_at`, then `valid_from`, then metadata `last_updated`, then `created_at`; converted to UTC when tz-aware) is older than `MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS` (default 30). `0`, `off`, `false`, `no`, `none` or `disabled` turns the filter off; a negative value clamps to 0; an invalid value warns and falls back to 30. Any loop with a valid due date is kept regardless of age (overdue, due today or future), and a loop with no parsable timestamp is kept fail-safe. `_open_loop_due` now requires a real calendar date. No cleanup, deletion or store mutation: the row stays, only its injection stops. The new knob is part of the prefetch cache key. |
| Verification | `tests/test_provider_prefetch.py` covers stale vs active vs exact-boundary loops, all-stale returning `""`, dated loops surviving the window, invalid due dates not exempting a stale loop, timestamp precedence and fallback, the missing-timestamp fail-safe, the window values, and cache-key invalidation. `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P70 — prefetch cache key observes engine weight/author envs and the open-loops tool gate

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_prefetch_cache_key`) |
| Date | 2026-12-10 |
| Reason | P33/P54/P63/P69 each added cache-key knobs after a stale-cache defect. Enumeration of the render path found live inputs still absent: `MNEMOSYNE_VEC_WEIGHT`, `MNEMOSYNE_FTS_WEIGHT` and `MNEMOSYNE_IMPORTANCE_WEIGHT` (the engine resolves them when the profile leaves weights unset, which `_prefetch_bank` does by default), `MNEMOSYNE_AUTHOR_ID` (the author fallback in `_prefetch_bank`), and the P68 `has_tool("mnemosyne_task_progress")` closable gate. Toggling any of them served a stale cached prefetch. `MNEMOSYNE_TEMPORAL_HALFLIFE_HOURS` was checked and is unreachable here: the profile always passes a concrete halflife. |
| Behaviour | `render_knobs` gains the four env vars; the key gains an `open_loops_closable` bool (a failing tool check keys as `False`, matching the gate's fail-safe). No rendered block changes when the env vars are unset: only cache partitioning widens, so no previously-correct hit can become a wrong hit. |
| Verification | `tests/test_provider_prefetch.py::test_prefetch_cache_key_observes_engine_guard_and_confidence_flags` now toggles the four env vars (red before: 10 keys collapsed to 6 distinct; removing `MNEMOSYNE_VEC_WEIGHT` from the key turns it red again) and `test_prefetch_cache_key_observes_open_loops_tool_gate` toggles and raises `has_tool`. `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P71 — verdict set single-sourced from the review ledger

| | |
|---|---|
| File | `hermes_memory_provider/source_check.py` (`_validate_judgment`, import) |
| Date | 2026-12-11 |
| Reason | The judgment verdicts (`supported`/`contradicted`/`insufficient`) were written twice: as `VERDICTS` in `review_ledger.py` and as a literal tuple in `source_check.py`. Nothing connected the two, so adding or renaming a verdict in one place would silently desynchronise what the checker accepts from what the ledger records. |
| Behaviour | `_validate_judgment` now validates against `review_ledger.VERDICTS`, imported at module top. The accepted set is unchanged; no verdict, reason, replacement or citation rule changes. |
| Verification | `tests/test_provider_source_check.py` and `tests/test_provider_review_ledger.py` pass; `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P72 — repair a rebuilt engine before the gateway imports it

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (gateway preflight and initialization) |
| Date | 2026-12-14 |
| Reason | Issue #71 recurred when Hermes PM replaced the engine after the daily doctor check. Plugin discovery imports BEAM before the first session. A repair at session initialization would leave the old classes in memory. |
| Behaviour | On gateway startup with Mnemosyne selected, the repository-backed provider resolves the engine without importing it. It checks distribution identity, audits the files, runs P47 on drift and verifies the result before the first engine import. A failed check or a stale engine already loaded in the process blocks provider use and logs a recovery command. Copied installs and diagnostic commands keep their existing behavior. |
| Verification | `tests/test_doctor_patch_repair.py` covers first-boot availability, repeat startup, read-only discovery, shadowing, preloaded code and unknown source changes with compatible constructors. |
| Upstream | Not sent. Uses this repository's audited patch set. |

### P73 — save_config uses the shipped YAML loader/dumper and stages its write

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`save_config`), `hermes_memory_provider/configuration.py` (`_yaml_safe_dump`) |
| Date | 2026-12-15 |
| Reason | The writer still did a hard `import yaml`. Hermes 0.22+ ships ruamel only (P34), so every save raised ImportError inside a broad `except` and was logged at debug: config changes silently vanished. The write also truncated `config.yaml` in place, so a failure mid-write could corrupt it. |
| Behaviour | The read goes through `configuration._yaml_safe_load`; the write goes through the new `_yaml_safe_dump` (PyYAML, then `hermes_yaml.safe_dump`, then ruamel). New content is staged in a sibling temp file and `os.replace`d; a failed save removes the stage and logs a warning instead of disappearing at debug. |
| Verification | `tests/test_provider_config_write.py` covers a round trip through the shipped loader, the staged replace, and a failed dump leaving the original file byte-identical. `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P74 — pending-approval records are staged owner-only

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_stage_pending_write`) |
| Date | 2026-12-15 |
| Reason | With `memory.write_approval` on, full memory content is staged under `$HERMES_HOME/pending/memory`, and the default umask made those files world-readable. The P17 checkpoint path was already hardened to owner-only, so two content-bearing side stores had different security postures. |
| Behaviour | The directory is created with mode 0700 (an existing directory is left as it is) and each record file is opened `O_CREAT|O_EXCL` with mode 0600. The record format is unchanged. |
| Verification | `tests/test_provider_config_write.py` asserts the file mode; `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P75 — a non-zero CLI handler return becomes an exit code

| | |
| --- | --- |
| File | `hermes_memory_provider/cli.py` (`mnemosyne_command` wrapper, `_mnemosyne_dispatch`) |
| Date | 2026-12-15 |
| Reason | The Hermes CLI ignores a handler's return value (the doctor branch already documents this). Every `return 1` in `mnemosyne_command` -- export/import failures, usage errors, a partial import -- therefore exited 0, so scripts and agents believed the work succeeded. |
| Behaviour | The dispatcher is renamed `_mnemosyne_dispatch`, and `mnemosyne_command` (the handler Hermes registers) calls it and raises `SystemExit(code)` for a non-zero return. Successful returns and handlers that already raise are unchanged. |
| Verification | `tests/test_provider_config_write.py` drives the parser with an export that fails and asserts SystemExit(1); `python tests/test_vendored_provider.py` gates the snapshot hash. |
| Upstream | Not sent. |

### P76 — identity rows expire and can be superseded like any other memory

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_identity_fichas`) |
| Date | 2026-12-17 |
| Reason | The identity read selected every `source='identity'` row of the active session without checking `valid_until` or `superseded_by`. An identity row that had expired or had been replaced was therefore injected on every turn, while recall filtered the same row. The P62 recent-session read and recall already had the currency filter; identity was the one automatic-context source without it. |
| Behaviour | The read filters `(valid_until IS NULL OR valid_until > ?)` with the current timestamp and `superseded_by IS NULL`, the same rule P62 uses. Comparison is by full timestamp, not by day: a row whose `valid_until` is a date-only value expires at the start of that day, and a row that expired earlier today is gone. No row is rewritten and no migration runs; an explicit `valid_until` still wins over the end date captured from the text. A schema without those columns keeps the previous unfiltered read instead of losing identity entirely. |
| Verification | `tests/test_provider_prefetch.py::test_identity_fichas_respect_expiry_and_supersession` covers the current row, a past date, a timestamp earlier today, a future date-only value, and supersession; `tests/test_provider_engine_contract.py::test_recall_trust_guards_end_to_end` drives the identity block through the provider. |
| Upstream | Not sent. |

### P77 — the recent-session fallback reuses the engine's identifier guard

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_engine_identifier_abstains`, `_prefetch_recent_session_users`) |
| Date | 2026-12-17 |
| Reason | The engine abstains when a query names an identifier no candidate row contains. P62 then filled the empty result with recent session-user rows that shared an ordinary token (`coffee`, `editor`) with the fabricated query, so the provider answered where the engine had correctly refused. |
| Behaviour | Each candidate recent row is tested with the installed engine's own matcher (`mnemosyne.core.beam._abstain_on_unknown_identifier` with its own tokenizer), on that row's content alone. A row that lacks the query identifier is dropped; a row that names it stays as real continuity; queries without an identifier token are unchanged. The matcher is imported lazily, and an absent engine or an engine without the guard keeps the previous continuity behavior. An explicit `MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS=0` skips the guard. |
| Verification | `tests/test_provider_prefetch.py` covers per-row delegation, the opt-out, and the fail-safe paths; `tests/test_provider_engine_contract.py::test_recall_trust_guards_end_to_end` covers a fabricated query, an ordinary continuity query and the opt-out against the real engine. |
| Upstream | Not sent. |

### P78 — prefetch keeps the engine's newest-correction order

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_preserve_correction_order`, `_semantic_dedup_prefetch`, bank assembly) |
| Date | 2026-12-17 |
| Reason | The engine ranks a subject's newest explicit correction first and publishes `correction_group`/`correction_rank`. Prefetch then re-sorted by quality-adjusted score, where source quality (distilled 1.12 vs raw `[USER]` 0.68) outweighs the engine's bounded bonus, and semantic dedup kept whichever near-duplicate it met first. Either could put the superseded statement back on top. |
| Behaviour | After the adjusted-score sort, rows that share an engine correction group are reordered newest-rank-first inside the positions that group already occupied; no other row moves. Semantic dedup replaces a near-duplicate kept row when the incoming row is a strictly newer correction, and otherwise behaves unchanged. The P58 relative-score floor still measures its cutoff against the strongest row, then does not drop a group's newest correction while another member of its group survives. Rows without engine correction metadata are untouched. |
| Verification | `tests/test_provider_prefetch.py::test_prefetch_preserves_newest_correction_through_quality_resort` and `::test_prefetch_dedup_keeps_newer_correction_variant`; the engine test asserts the metadata is published. |
| Upstream | Not sent. |

### P79 — label narrowing keeps a group's newest engine-ranked correction

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_label_matched_rows`, `_keep_newest_matched_corrections`) |
| Date | 2026-12-20 |
| Reason | The engine ranks a subject's newest explicit correction first and publishes `correction_group`/`correction_rank`. P48 then narrows fully labeled results to rows whose canonical name or alias touches the query. When the query named only the predecessor's label (`amber731 deployment database`), the correction (`canonical_name: MariaDB`) was dropped even though the engine had ranked it first, so recall answered with the superseded value. |
| Behaviour | After P48's existing narrowing, for each correction group represented in the matched rows, the oldest matched member (a predecessor has no rank and sorts last) is replaced by that group's rank-0 row from the engine results. The result count is unchanged and no unrelated row or group moves; `_preserve_correction_order` then keeps the group newest-first. Nothing is promoted when no row matched (P51 still abstains), when any row is unlabeled (P48 keeps engine order), or when rank 0 is not among the engine results. History queries publish no correction metadata, so the superseded value still answers "what was it before"; the P53 retry runs through the same pass, and the P78 prefetch path is untouched. |
| Verification | `tests/test_provider_label_recall.py` covers the rank-0 swap, unchanged count, unrelated-row order, no-match abstention, mixed labels and the P53 retry; `tests/test_provider_engine_contract.py::test_label_narrowing_keeps_the_newest_engine_correction` reproduces the SQLite-predecessor/MariaDB-correction case against the real engine and checks the history query. |
| Upstream | Not sent. |

### P80 — credential capture policy at the remaining write boundaries

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_capture_helpers`, `_redact_capture_text`, `_redact_capture_metadata`, `_capture_has_credential`, pending staging and replay, `_handle_update`, `_handle_validate`, `_handle_remember_canonical`, `_handle_task_progress`, `_handle_triple_add`, `_handle_graph_link`); `hermes_memory_provider/persona_adapter.py` (`_promote`, `_demote`); engine companions `../engine-patches/core-beam.py.patch`, `core-memory.py.patch`, `mcp_tools.py.patch` |
| Date | 2026-12-20 |
| Reason | The engine's capture policy ran only on `BeamMemory.remember(content)`. Disposable real-engine probes found a synthetic token persisted verbatim by `mnemosyne_update`, a batch update, a canonical slot, a `task:progress` set, nested `remember` metadata, the scratchpad, a staged pending record, a persona promotion reason and the validation ring buffer. Each is a persistent write of caller-controlled text, so the policy's absence there was the same storage-safety gap the remember boundary already closes. A follow-up review of that patch found five gaps: the metadata entropy heuristic replaced opaque 32+ platform ids (`source_ref.message_id`, canonical labels) with `[REDACTED]`; the `Mnemosyne` wrapper's legacy mirror and `MEMORY_UPDATED` event and the engine MCP canonical handler still stored the raw text; a planted token in a persona demotion reason, a triple object or a graph `edge_type` persisted; `_redact_capture_text` returned plaintext when the engine helper was absent; and a staged batch update/forget/invalidate dropped its target and replayed as a new remember. A second adversarial review of that patch found four more: single-token identity mode trusted the local token table instead of the engine's full credential table, so AWS secret access keys and bare JWTs survived; credential-bearing metadata dict keys were preserved; a failed pending replay (or an unreadable record) kept its `.applying` claim, wedging every retry; and batch staging crashed on a non-string `content`, leaving earlier records staged. Tool replies also echoed the raw preview/metadata of a write that was stored redacted. |
| Behaviour | The provider reuses the engine's `_redact_capture_secrets` (no second pattern set). The engine-side companion patches in `../engine-patches/` also apply it to nested `remember` metadata, `remember_batch`, `update_working`, `scratchpad_write`, the wrapper's legacy mirror/embedding/`MEMORY_UPDATED` copies and the MCP canonical body; the provider applies it to canonical bodies, the task-progress state/metadata line, staged pending payloads and summaries, update content (the direct-SQL fallback too), validation `new_content`/`note`, persona promotion and demotion reasons. Metadata keys, non-string values, slot names, task ids and ordinary identifiers are preserved; containers are rebuilt so caller input is never mutated; nothing logs the matched text. The metadata walk is value-shaped: free text (a string containing whitespace) takes the full policy, while a single-token value is treated as structured identity, so opaque platform ids and labels survive and known token formats or labeled assignments still match under any key (no key-based bypass). Structural fields (triple subject/predicate/object, graph `relationship`) refuse a recognizable credential with an error instead of collapsing different identifiers to `[REDACTED]`. When the engine helper is unavailable the provider falls back to the engine's upstream `detect_secrets`; with no engine at all it replaces non-empty text. It never returns the original text on an import failure. Pending batch records keep their validated action and target; replay re-validates and dispatches update/forget/invalidate through the same `mnemosyne_batch` path, replays a legacy remember record only when it names no target, and releases a claim when nothing ran. Identity-shaped values now use the engine's full `SECRET_LABELED_PATTERNS` table (through `mnemosyne.core.filters`) before any id allowance; entropy applies only to tokens that are not a declared id shape (UUID, ULID, numeric/snowflake, short hex, separator slug), so a bare base64 or mixed-case blob is replaced. A 64-hex value is a documented residual: hex sample entropy stays under the 4.0 threshold, which keeps commit SHAs and also a same-shaped hex secret. Metadata dict keys are inspected too (engine: redacted; provider fallback: detector-named keys replaced, structural keys kept when no detector exists). A pending claim is released when the replay returns an error or the record cannot be read or validated, and kept only for an unexpected exception where a commit may have happened. A batch builds every pending record, serialized form included, before writing any. Tool replies carry the redacted preview and metadata, and batch result previews are redacted. Sync events are derived from stored rows, so they carry redacted content; inbound remote events are applied by the engine's sync layer and are not rewritten (that would fork replicas). |
| Verification | `tests/test_provider_engine_contract.py` covers remember metadata, update, batch update and scratchpad; canonical and task progress; pending staging file and remember replay; persona promotion reason and validation ring buffer; and a benign control (ordinary content byte-identical, metadata keys and non-string values preserved). The follow-up tests add opaque-id/label preservation, named credentials under identity keys and in free text, bulk remember, the direct-SQL update fallback, the wrapper mirror and update event, MCP canonical, persona demotion, structural refusal (triple and edge type), and batch pending update/invalidate/forget plus ambiguous-legacy replay. 7 of the 10 new contract tests fail against the pre-correction provider and engine; the bulk-remember, SQL-fallback and named-credential guards already held in both revisions. `tests/test_provider_pending.py` covers the fail-closed capture fallback (absent helper, upstream detector, no detector) and pending-operation validation/redaction without an engine. The earlier revision's tests failed against the pre-patch provider and engine (5 failed, benign control passed). The second round adds contract tests for AWS secret access key, bare JWT and base64 blob redaction, credential keys, entropy-shaped structural refusal, reply payloads, failed and malformed pending retry, id-index resolution (a shifted autoindex, an explicit unique index, no index, a partial index) and hint/unhinted row-multiset equality including the `OperationalError` fallback; unit tests prove a bad second batch record writes no file and an update without content stages an empty summary. |
| Upstream | Not sent. |

### P81 — final capture, pending and tie-break fixes

| | |
| --- | --- |
| File | `hermes_memory_provider/__init__.py` (`_pending_record_path`, `_stage_pending_batch`, `_redact_capture_metadata` fallback, `_handle_remember` audit metadata, `_handle_apply_pending`); engine companion `../engine-patches/core-beam.py.patch` |
| Date | 2026-12-20 |
| Reason | The final independent review of P80 found: a labeled assignment kept its value tail in storage (short unquoted values, quoted values with spaces, inline and `export`-prefixed labels); several URL credential schemes and an empty user name were missed; overlapping spans could leave the tail of a shorter match; a rename of the engine's private compiled-pattern getter would disable capture; two distinct credential-bearing metadata keys collapsed into one silently dropped entry; `working_memory.source` and the audit log's `source_type`/`source_id` were written raw; a score tie at the `top_k` cutoff could select different rows with a different SQLite fetch order; a mid-batch `ENOSPC` left earlier pending records staged; a non-string pending `content` reached the store; and a read-race message called a removed record "already claimed". |
| Behaviour | The engine capture policy reads `_get_compiled_secrets` through `getattr` and compiles `SECRET_LABELED_PATTERNS` when it is absent; a labeled assignment is extended over the whole value (closing quote across lines, or the first whitespace for an unquoted value) while prose and URLs without userinfo are untouched; URL userinfo is recognized for any scheme and an empty user name. Overlapping spans are merged before replacement. Two colliding redacted metadata keys become `[REDACTED]`, `[REDACTED_2]`, … skipping a suffix already present in the source or result. `working_memory.source` and the audit `source_type`/`source_id` use the same identity policy. Recall orders score ties by row id, so the `top_k` cutoff no longer depends on fetch order. A failed mid-batch staging write unlinks the records it already wrote, and a pending replay with non-string content releases its claim (record kept) so a corrected retry can run. |
| Verification | `tests/test_provider_engine_contract.py` adds whole-value assignment and URL-scheme cases with clean prose/URL controls, colliding credential keys, the redacted working-memory source and the redacted audit metadata. `tests/test_provider_pending.py` injects `OSError(ENOSPC)` on the second batch write and asserts no pending file remains, then proves a non-string pending content leaves no `.applying` claim and a corrected record applies on retry. `tests/test_scorecard.py` adds an unaudited life with a planted secret (merged `stored` is `None`, a clean life does not mask it, a leak still surfaces) and case-insensitive delivery matching. |
| Upstream | Not sent. |
