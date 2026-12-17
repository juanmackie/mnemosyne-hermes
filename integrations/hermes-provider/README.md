# Hermes memory provider (canonical)

This directory holds **the** Hermes memory provider for this repository: a
vendored, byte-identical snapshot of `hermes_memory_provider` as shipped by
`mnemosyne-memory 3.15.1`, plus the plumbing that keeps it honest.

It is the only provider this repo registers. Provider id: **`mnemosyne`**.
There is no second entry point and no second provider implementation — the
previous slim `lib.storage`-backed provider in `integrations/hermes/` is retired
(it had keyword-only recall and is not shipped as a provider).

| | |
|---|---|
| Provider id | `mnemosyne` (`memory.provider: mnemosyne`) |
| Import name | `hermes_memory_provider` |
| Source | `mnemosyne-memory 3.15.1` (MIT, © Abdias J / AxDSan) |
| Provenance + hashes | `VENDORED_FROM.json` |
| Local patches + sync policy | `PATCHES.md` |
| Contract audit | `CONTRACT_AUDIT.md` |
| Plugins dir | `$HERMES_HOME/plugins/mnemosyne` → this package (symlink or verified copy) |

## Finding your way in the code

The snapshot is one package. Load only the module your change touches;
`__init__.py` is the large one, so enter it by symbol, not by reading top to
bottom. Line numbers drift — grep the symbol.

| Slice | File | Entry symbols |
| --- | --- | --- |
| Provider lifecycle | `hermes_memory_provider/__init__.py` | `MnemosyneMemoryProvider`, `initialize`, `_initialize_session`, `shutdown`, `is_available`, `register_memory_provider` |
| Turn capture (atomic, P38) | `hermes_memory_provider/__init__.py` | `sync_turn`, `_atomic_sync_turn_writes` |
| Prefetch + cache (P37) | `hermes_memory_provider/__init__.py` | `prefetch`, `_prefetch_cache_key`, `_prefetch_recent_session_users` |
| Background consolidation | `hermes_memory_provider/__init__.py` | `_start_consolidation`, `_finish_consolidation` |
| Tool dispatch | `hermes_memory_provider/__init__.py` | `handle_tool_call` |
| Pending approvals (P36) | `hermes_memory_provider/__init__.py` | `_stage_pending_write`, `_handle_apply_pending` |
| System prompt | `hermes_memory_provider/__init__.py` | `system_prompt_block` |
| Audit log | `hermes_memory_provider/audit.py` | `AuditLog` |
| Review ledger | `hermes_memory_provider/review_ledger.py` | `record_review`, `record_outcome`, `pending_proposals` |
| Evidence snapshots | `hermes_memory_provider/evidence.py` | `read_snapshot`, `review_snapshot` |
| Source checking | `hermes_memory_provider/source_check.py` | `check_memory`, `read_transcript` |
| Profile/DB-path config | `hermes_memory_provider/configuration.py` | `resolve_db_path`, `read_profile_key` |
| Sync push/pull | `hermes_memory_provider/sync_adapter.py` | `SyncAdapter` |
| Persona tiers | `hermes_memory_provider/persona_adapter.py`, `persona_tools.py` | `PersonaAdapter` |
| Host LLM bridge | `hermes_memory_provider/hermes_llm_adapter.py` | `register_hermes_host_llm` |
| CLI (`doctor`, review) | `hermes_memory_provider/cli.py` | `mnemosyne_command`, `register_cli` |

Any edit inside `hermes_memory_provider/` needs the vendored discipline:
`# LOCAL PATCH:` marker, `PATCHES.md` entry, and updated `VENDORED_FROM.json`
hash in the same change (`tests/test_vendored_provider.py` gates it). State
machines for lifecycle, consolidation, cache, pending writes and audit are
inventoried in [`docs/STATE_MACHINES.md`](../../docs/STATE_MACHINES.md).

## Background consolidation

Auto-sleep starts at most one background consolidation worker per provider,
without waiting in turn sync. Session-end reuses that worker and keeps its
bounded wait (`MNEMOSYNE_SESSION_END_TIMEOUT`, default 15 seconds). The worker
captures the active session, database, author/channel and canonical owner before
starting, then owns and closes an independent SQLite connection. The audited
engine coordinates database operations with foreground access while releasing
the shared lock for model inference; foreground tool/turn connection access
remains serialized. See [P22](PATCHES.md) and the
[Honcho comparison](../../docs/HONCHO_RESEARCH.md).

Shutdown stops new workers and waits up to `MNEMOSYNE_SHUTDOWN_DRAIN_TIMEOUT`
(default 2 seconds). An overrun keeps the inherited host LLM backend available
until the worker finishes; cleanup cannot clear a later provider's registration.
Reinitialization is refused while consolidation is active. A daemon worker can
still be interrupted by process exit; this is not a durable job queue, and the
engine's existing additive consolidation/claim semantics remain in effect.
`MNEMOSYNE_AUTO_SLEEP_TIMEOUT` no longer controls turn latency because auto-sleep
does not join its worker. Re-run the installer for the audited engine patch and
restart the gateway after updating the provider.

## Open loops

Unfinished work is an open loop, and open loops are the proactive surface:
`prefetch()` injects a `## Mnemosyne Open Loops` block at the front of every
turn (after identity), query-independent, listing the owner's open
`task:progress` slots — overdue first, then by due date, at most
`MNEMOSYNE_PREFETCH_OPEN_LOOPS_LIMIT` (default 5). No open loops is a no-op;
`MNEMOSYNE_PREFETCH_OPEN_LOOPS=0` disables the block.

Record a loop with the existing `mnemosyne_task_progress` tool (`set` with a
short task id, the current state, and metadata with `status`, `next_step` and
a `due` date when known) and close it with status `done` or `clear`. Slots
with a closed status are never injected; a slot with no status reads as open.
The loop needs the tool exposed (`memory.mnemosyne.tools: ["*"]` or an
explicit list including `mnemosyne_task_progress`) to be recorded or closed,
and the block is injected only when it is exposed. See [P63](PATCHES.md) and
[P68](PATCHES.md).

An undated loop untouched for more than
`MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS` (default 30) days is skipped from
injection. A loop with a valid due date stays regardless of age, and a loop
with no parsable timestamp is kept. `0`, `off`, `false`, `no`, `none` or
`disabled` turns the filter off; a negative value clamps to 0; an invalid value
warns and uses 30. The filter only stops injection: it never deletes or changes
a loop. See [P69](PATCHES.md).

## Install

Prerequisites: a Hermes install (`$HERMES_HOME`, default `~/.hermes`) and
`uv` (works in pip-less and root-owned venvs, e.g. an `/opt/hermes/.venv`
Docker default).

```bash
# 1. Install the provider AND the engine it imports into the Hermes venv.
uv pip install --python "$HERMES_VENV/bin/python" ./integrations/hermes-provider
"$HERMES_VENV/bin/python" scripts/apply_engine_patches.py

# 2. Make Hermes discover it as a memory provider plugin.
#    A symlink must point at the directory containing __init__.py.
ln -sfn "$(pwd)/integrations/hermes-provider/hermes_memory_provider" \
        "$HERMES_HOME/plugins/mnemosyne"
#    If directory symlinks are unavailable (e.g. Windows without Developer
#    Mode), use ./install.sh --copy to install a digest-verified copy instead.

# 3. Point the agent at this provider.
hermes config set memory.provider mnemosyne

# 4. Prove it before trusting it.
hermes mnemosyne doctor --no-fix     # must exit 0 in the gateway venv
```

`./install.sh` performs these same steps; run it with `--dry-run` first to see
the resolved venv, DB path and plugin target. It automatically falls back to a
copy if directory symlinks are unavailable; `--copy` forces that mode. Copies
carry format-v1 `PROVENANCE.json` with SHA-256 digests for every package file
(except the `__pycache__` directories Python creates at runtime and the root
`PROVENANCE.json` marker). Top-level `.pyc` files and nested marker-named files
are included. `doctor` rejects missing,
changed, missing/extra, legacy, or symlinked payload files. The installer also
refuses to overwrite or uninstall a directory unless its complete inventory
verifies against the current canonical source path. Re-run the installer after
updating a copied provider because the copy does not track the source; older
unversioned copies need to be moved aside or removed manually before upgrade.

**Do not install upstream's bundled provider alongside this one.** The vendored
copy *is* the `mnemosyne` provider, and two registered paths for the same id is
the failure mode this directory exists to remove. If `mnemosyne-memory` is
installed as a dependency (it is, for the engine), ignore its
`hermes_memory_provider/` copy for plugin discovery.

**Do not install this repository's lite surface into the Hermes venv.** The
engine owns the `mnemosyne` distribution name, import package and console
script. The lite surface used to be named `mnemosyne` too, and pip merges
same-named packages instead of refusing, so a wheel install overwrote exactly two
engine files — `mnemosyne/__init__.py` and `mnemosyne/cli.py` (measured by
copying those two files over a copy of the engine tree):

```text
import mnemosyne.core.beam        # still works — the engine's core/ directory survives
from mnemosyne import Mnemosyne   # ImportError: cannot import name 'Mnemosyne' from 'mnemosyne'
mnemosyne.__version__             # the lite package's version, not the engine's
# Scripts/mnemosyne is now the lite CLI instead of the engine's run_cli
```

That is fixed: the lite surface is now `mnemosyne-lite` / `mnemosyne_lite`
(`pyproject.toml`, `src/mnemosyne_lite`), so a fresh install cannot collide. The
hazard remains for any *other* `mnemosyne` distribution, and for putting `src/`
on `sys.path` ahead of the engine (`import mnemosyne.core` then raises
`ModuleNotFoundError`). Install the lite surface in its own virtualenv.
`install.sh` verifies the engine import afterwards and refuses rather than
leaving a broken venv.

## Database paths

The provider resolves its DB path in this order (first match wins):

| Order | Source | Notes |
|---|---|---|
| 1 | `memory.mnemosyne.db_path` (Hermes `config.yaml`) | Per-install override |
| 2 | `MNEMOSYNE_DB_PATH` env var | Preserved contract; read by the provider and the CLI |
| 3 | profile-aware engine default | `MNEMOSYNE_DATA_DIR` > active Hermes home > `~/.hermes`, then `mnemosyne/data/mnemosyne.db` |

There is no separate `$MNEMOSYNE_DATA_DIR` fallback *after* the env var — it
only moves the engine default. If the resolved DB sits outside `$HERMES_HOME`,
the provider logs a warning at init and `hermes mnemosyne doctor` reports it,
because logs and memory are then split across two roots.

`db_path` wins over `profile_isolation` (per-profile banks); the provider uses
the explicit path when both are set. The standalone lite surface uses `~/.mnemosyne-lite/mnemosyne.db`
— that is **not** the provider's store. Check `hermes mnemosyne inspect` or
`doctor` to confirm which store is live.

Provider, CLI, identity and backup discovery share one read-only resolver.
Settings fall back to the selected profile's `mnemosyne/config.yaml`, without
invoking the engine's global config singleton or seeding files. Malformed or
unreadable config fails visibly. Profile isolation requires an unambiguous bank
name; conflicting agent identity or names requiring sanitization are refused
unless `db_path` is explicit. See the [configuration reference](../../docs/HERMES_CONFIGURATION.md).
`doctor --no-fix` checks the selected store with read-only SQLite and creates no
store, config or diagnostic log.

## Lesson provenance

Every lesson write records which model and engine produced it, in
`metadata.provenance` (patch P55):

- `mnemosyne_remember`;
- a `remember` operation inside `mnemosyne_batch`;
- an approved `mnemosyne_apply_pending` replay — the stamp is made when the
  write is staged, which is when the proposing model is known, and the approved
  replay preserves it, so `recorded_at` stays the proposal time even if approval
  comes later under another model.

Turn capture (`sync_turn`, `on_delegation`, `on_memory_write`) and the shared
surface (`mnemosyne_shared_remember`) are deliberately not stamped: those rows
are not lessons, and a stamp on the cross-profile surface would attribute a
shared anchor to one profile's model.

```json
{"model": "z-ai/glm-5.3-flash", "hermes_version": "0.19.0",
 "engine_version": "3.15.1", "recorded_at": "2026-11-19T10:00:00Z"}
```

The model id comes from Hermes' own runtime helper
(`agent.auxiliary_client._read_main_model`, which prefers the live per-turn model
and falls back to `config.yaml` `model.default`), or from an explicit
`MNEMOSYNE_MODEL_ID` when the host reports nothing. A value the host did not
supply is stored as `null`; it is never guessed. Rows written before this patch
carry no provenance and render exactly as they did before. How the model id is
obtained, and what that depends on, is recorded in
[../../research/hermes-model-id-spike.md](../../research/hermes-model-id-spike.md).

`mnemosyne_recall` rows and `mnemosyne_get` add one `learned_under` field, and
prefetch injection adds at most one indented line per row:

```
learned under model z-ai/glm-5.3-flash, engine 3.15.1, 2026-11-19
```

This is context for the agent, not a ranking signal and not a factual claim:
a recalled lesson is prior experience from the model and engine named on it. The
provider's `system_prompt_block` says so, and asks for a lesson shape that keeps
failed attempts: root cause, what was tried, what was expected, what happened,
plus one short structured label for the root cause so the same cause groups
together on recall.

## Inspect evidence and recorded history

```bash
hermes mnemosyne inspect --id <memory-id> --session-id <engine-session-id>
hermes mnemosyne history --id <memory-id> --session-id <engine-session-id> --format text
hermes mnemosyne export --format markdown --session-id <engine-session-id> --output evidence.md
```

By-ID inspection, history, and Markdown export use an existing engine store
through read-only SQLite connections. They refuse missing, foreign and corrupt
stores without creating tables. The existing positional `inspect <query>` and
whole-store JSON export keep their behavior. New reads select the given engine
session plus global rows; the default session is `hermes_default`. Provider
sessions commonly have a `hermes_` prefix, so use the stored engine session ID
reported by `mnemosyne_stats`, rather than assuming it is the host transcript ID.
`--all-sessions` explicitly selects the local operator's broader view. These
local CLI selectors are filters, not authentication. `history --profile` only
narrows matching event labels; it does not select a different database.

History is **partial recorded history**, not a complete revision log or undo
facility. Remember, successful update/forget/invalidate, and private validation
events retain known target ownership, including after deletion. Legacy events
with missing ownership are excluded from session views. Other capture and
background operations may remain uncovered. Writes are best effort with a
100 ms SQLite busy wait, per-operation connections and sanitized health counters
available through `get_audit_diagnostics()` and the existing full-surface
`mnemosyne_diagnose` tool. Failed history reads report an error.

Turn capture attaches a `source_ref` containing the host session and exact
message ID only when the full message list supplies one unique matching
message. Older hosts or ambiguous messages omit it. Explicit remember metadata
can supply `source_ref: {session_id, message_id}`; it is labeled `caller` rather
than `host`. References do not verify what a message says, and no transcript
lookup is supplied by these commands. Identity captures retain eligible refs.
New host references also record `message_id_namespace` (`platform` for an
explicit `message_id`, otherwise `internal` for `id`). Distinct namespaces may
contain the same value without a collision; duplicates within the selected
namespace and session are refused. Integer host IDs are normalized to strings.
Older references retain an unknown namespace, which Markdown labels explicitly.
Imported or externally edited metadata can contain an asserted `host` label;
the inspection view cannot authenticate those labels. Provider tool writes
normalize caller-supplied origins to `caller`, including batch and pending writes.
Inspection includes `origin_authenticated: false`; Markdown labels the origin
as a stored claim, including references captured through the host callback.
The engine's summary rows retain lineage separately; inspection and export show
only original IDs eligible for the selected session, with unavailable evidence
marked. Consolidation does not automatically copy all source metadata.

Inspection caps content at 4,000 characters. History limits events to 100 per
call and supports JSON (default) or text. Markdown export caps rows at 200,
each content body at 4,000 characters, its index at 8,000 characters and each
lineage list at 20 IDs. Omission/truncation is visible. It produces a single
read-only projection with escaped Markdown and stable IDs, without Git writes
or import synchronization. Output must be a new file in an existing directory;
database/WAL/SHM/journal targets and existing outputs are refused. Existing JSON export
remains the full engine format.

The snapshot bounds legacy metadata and lineage text before loading them into
Python (65,536 characters each). Oversized metadata yields unavailable evidence;
oversized lineage is explicitly marked incomplete. Unknown scopes are excluded.

## Fail loud, never hollow

The provider imports the engine (`mnemosyne.core.*`, `mnemosyne.batch_tool`,
`mnemosyne.hermes_config`, `mnemosyne.integrations.hermes_persona_prompt`). If
the engine is missing, the provider must say so instead of reporting
`available ✓` and then silently no-op-ing every prefetch/sync/tool call:

- `is_available()` returns False **and** exposes the reason.
- `hermes mnemosyne doctor --no-fix` exits non-zero when the engine is missing,
  and prints the resolved engine file for the interpreter running it; a
  critical `engine matches audited patches` check hashes the resolved engine
  sources against `integrations/engine-patches/manifest.json`, so an engine
  that was reinstalled or shadowed after patching fails doctor with the
  differing file names instead of surfacing as a `seed_config` TypeError in
  the session banner.
- `tests/test_provider_loader.py` covers both the bare (no engine) and the
  installed case.

The dependency pin allows `mnemosyne-memory>=3.15.1,<3.16`. The patch overlay
is audited against the 3.15.1 source hashes, and the installer refuses engine
source it does not recognize. It checks that imports resolve to the distribution
it patched. Both constructors must
accept `seed_config`; the provider checks this before opening the session
store. Run doctor with the same interpreter and environment as the gateway:
a separate CLI or MCP environment cannot verify what the gateway has loaded.
On failure, the gateway diagnostic names its interpreter and package path (or
namespace paths). Re-run `./install.sh --python /path/to/gateway/python` and
restart the gateway after correcting any import shadowing.

## Gateway startup after a PM rebuild

When `memory.provider` is `mnemosyne`, the symlinked provider checks the
gateway interpreter's engine during `hermes gateway run`, before it imports
BEAM. If Hermes PM selected a fresh wheel, the provider uses the same audited
patches and verified backups as doctor. It checks the resulting hashes before
loading the engine. A healthy engine needs no writes.

If repair fails, the provider reports why it is unavailable. Hermes can
continue running its other services. Check the gateway log, run
`hermes mnemosyne doctor` in the selected environment, then restart the
gateway. A copied plugin has no adjacent patch set. Re-run the installer
for that environment to repair it. The daily check stays read-only.

## Gateway restart rule

Hermes caches a loaded provider module in `sys.modules` by name for the life of
the process. After changing provider code you must **restart the gateway**;
a fresh one-shot CLI probe will look healthy while the running gateway is still
executing the old module. Symptom of a stale process: a fix "works in the CLI"
but not in the live session.

## Hermes version

No Hermes version is required. `doctor` prints the detected `hermes-agent`
version for diagnosis only; it never changes the exit code. CI installs the
newest Hermes for the onboarding smoke, and the weekly upstream-drift job
repeats that run, so a Hermes release that breaks onboarding shows up as a
failed job. The contract audit was done against 0.18.2 and 0.19.0
(`CONTRACT_AUDIT.md`).

## Uninstall

Native Windows also has [`install.ps1`](../../install.ps1): use `-DryRun` to
inspect, `-Yes` to install, and `-Uninstall` with optional `-Purge` to remove.
It uses a provenance-verified copy. Newer Hermes PM installations admit the
plugin's declared pinned dependencies through `hermes pm install`; the legacy
manual uv instructions above apply to unmanaged environments.

Automatic context is capped at 8,000 characters by default and excludes raw
tool/delegation transcripts. Exact-query warming/cache is experimental and
opt-in. Native memory corrections retire only explicitly owned mirrors.
Advanced controls and the version boundary for newer hooks are documented in
the [configuration reference](../../docs/HERMES_CONFIGURATION.md); verification
includes the [public-prefetch evaluation](../../bench/HERMES_PREFETCH_RESULTS.md).

```bash
./install.sh --uninstall          # remove provider link/package; keep engine and data
./install.sh --uninstall --purge  # also remove engine + $HERMES_HOME/mnemosyne
```

The installer prompts before changing anything (or pass `--yes` explicitly).
`--purge` removes the default Hermes-home data directory; an explicitly
configured database outside that directory is not removed. Back up data and
check the resolved path before purging. Restart the gateway afterwards.

## Sync policy

Upstream is the source of truth. On each `mnemosyne-memory` release:

```bash
scripts/vendor-provider-sync.sh /path/to/site-packages/hermes_memory_provider
python tests/test_vendored_provider.py
```

Triage per `PATCHES.md`, then re-vendor the changed files and update
`VENDORED_FROM.json` in the same commit. The script reads the manifest's
`local_additions` list: a vendored file that never existed upstream reports as
`LOCAL ADDITION` and is not drift, while any other missing file reports as
`REMOVED UPSTREAM` and is. The engine pin
(`mnemosyne-memory[embeddings]>=3.15.1,<3.16`) may only be widened after
re-running the contract audit. A re-vendor or pin change must pass
`./test-all.sh --require-engine` (the engine-backed contract lane:
every tool against the real engine, never skips when strict).

### Upstream policy: `mnemosyne-memory` 4.0.0 deferred

The engine is pinned to `mnemosyne-memory` 3.15.1 deliberately.
Upstream 4.0.0 is a major rewrite (see issue #58: 4,846 lines differ in
`__init__.py` alone, four files removed upstream), so the port is
deferred, not skipped. Re-triage when a 4.x feature is needed or 3.15.1
becomes unavailable or end-of-life.

The deferral is machine-readable in `VENDORED_FROM.json` under
`upstream_policy.deferred_engine_majors`. The weekly upstream-drift check
reports a deferred latest release informationally, resolves the newest-engine
contract and provider-drift comparison against the newest **non-deferred**
release, and does not open an issue for a deferred major. A new stable release
outside the deferred majors still triggers the workflow and a fresh issue.
Update `upstream_policy` in the same change as any re-triage decision.

## Manual evidence review

`hermes mnemosyne review --session-id YOUR_SESSION --limit 20` reports bounded
mechanical review candidates from the existing read-only evidence projection.
It scans at most 200 visible working/episodic rows, returns at most 100
candidates, and explicitly marks scan/output truncation. Default visibility is
own-session plus global; `--all-sessions` is an explicit local-operator option.
No engine initialization, model calls, new store, or automatic edits occur.
References aid lookup and do not verify truth; see the
[review workflow](../../docs/MEMORY_REVIEW.md) before interpreting the signals.

For optional semantic checking, add `--id MEMORY_ID --evidence /path/to/excerpt.json`.
This checks one visible complete note with one existing Hermes auxiliary-model
call. Strictly validated verdicts and exact-quote citations produce proposals
only; neither the database nor transcript is changed. The evidence file is
operator-supplied and unauthenticated. See the workflow above for the bounded
JSON format, reference/namespace matching, failure behavior and synthetic eval.

Add `--correction` when the user has explicitly corrected the fact. The excerpt
must contain a user message; `--correction-message-id` optionally names it. The
proposal is unchanged, but the command appends a content-free review event to
`<db>.review-ledger.jsonl` beside the store (IDs, session selector, hashes of
the original/evidence/replacement, verdict and timestamp; no memory or
transcript text, quotes, reason or replacement). Record the decision with
`review-outcome --proposal ID --outcome accepted|rejected|corrected_again`; it
compares the current memory against the recorded hashes and reports `observed`
plus warnings. `review-pending` lists unresolved proposals, `review-stats`
reports counts, accepted-verified counts, and acceptance/false-correction rates.
An exact match between a new correction's original text and a prior proposal's
replacement marks that prior proposal `corrected_again` with source
`observed_rerun`. The ledger is local measurement, not memory, and nothing is
applied automatically.
