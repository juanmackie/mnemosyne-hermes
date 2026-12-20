# Changelog

Notable changes to this repository.

**This repository is a Hermes provider distribution.** Entries up to `2.4.0`
belong to the Rust product it used to be and are kept as history: they describe
a binary, a LibSQL/Turso store, an ICS editor and an actor runtime that do not
ship here. `3.0.0` is the pivot release, and it is breaking.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Credential capture redaction now covers the provider-owned persistent text
  boundaries, not
  only `BeamMemory.remember()` content: nested remember metadata,
  `remember_batch`, `update_working` (and batch updates), the scratchpad,
  canonical slots, `task:progress` state and metadata, staged pending records,
  update/validation text, the persona promotion/demotion reasons and the
  `Mnemosyne` wrapper's legacy mirror and update event. Metadata keys and
  non-string values are preserved except that a credential-bearing key is
  redacted; ordinary identifiers and declared id shapes (UUID, ULID,
  numeric/snowflake, short hex, separator slug) are preserved, while a bare
  base64 or mixed-case blob is treated as a possible secret (the engine's full
  credential table applies before any id allowance), recognizable credentials
  are still redacted under any key, structural identity fields refuse one
  instead of collapsing it, caller input is not mutated, the fallback never
  writes plaintext when the engine helper is absent, and the provider reuses
  the engine's existing policy instead of a second pattern set. A hex-shaped
  value is a documented residual: its sample entropy stays below the threshold,
  which keeps commit SHAs and also a same-shaped hex secret.
- The capture policy no longer stops inside an assignment value: a short
  unquoted value (`DB_PASS=hunter2`, `password=abcdefg`), a quoted value with
  spaces (including one spanning lines) and an inline or `export`-prefixed
  label are redacted through the end of the value. URL userinfo is recognized
  for every scheme (`https`, `http`, `ftp`, `amqp`, `mongodb+srv`, …) and for an
  empty user name (`redis://:pass@host`), while a URL without `user:pass@` is
  untouched. Overlapping matches are merged before replacement, so a longer
  overlapping match cannot leave the tail of a shorter one exposed. The engine
  falls back to compiling its declared label table when the private compiled
  getter is renamed.
- `working_memory.source` and the audit log's `source_type`/`source_id` take
  the same capture policy instead of storing a credential raw. Two distinct
  credential-bearing metadata keys no longer collapse into one dropped entry:
  the second becomes `[REDACTED_2]` (skipping a suffix already present).
- Pending staging is recoverable: a write failure part-way through a batch
  unlinks the records already written, a replay with non-string content
  releases its claim (the record stays for inspection) so a corrected retry
  can run, and the read-race message now says the record was already handled
  or removed rather than claimed.
- Batch pending approval keeps each validated operation and its target:
  update, forget and invalidate replay as themselves through the normal batch
  path instead of becoming new memories, legacy remember records stay
  compatible, an ambiguous record (a target without an action) is rejected
  without mutating anything, and a claim is released when nothing ran.
- A failed pending replay no longer wedges its approval: a returned operation
  error, an unreadable record or a validation failure releases the
  `.applying` claim so the corrected record can be retried; the claim is kept
  only for an unexpected exception where a commit may already have happened.
- Batch staging is all-or-nothing: every pending record is built and
  serialized before the first file is written, and an update without content
  stages with an empty summary instead of crashing on a slice of `None`.
- Tool replies no longer echo raw credentials from a write that was stored
  redacted: remember previews and metadata, shared-surface previews and the
  engine's batch result previews are redacted.
- Structured-label recall narrowing no longer drops a correction group's
  newest engine-ranked row when the query matches only the label of the
  statement it replaced. The rank-0 row takes the matched slot (the result
  count is unchanged), unrelated rows stay put, history queries still answer
  the superseded value, and a group with no matched member still abstains.

### Changed

- Working-memory recall orders score ties by row id as a secondary key, so the
  `top_k` cutoff returns the same tied rows regardless of the SQLite fetch
  order chosen by the query plan.
- Working-memory recall candidate fetches force the unique index on
  `working_memory(id)` when the schema has one, resolved by its columns rather
  than by the literal autoindex name. On the 5-session x 10,000-row fixture
  (60 ids, p50) the default-scope fetch fell from 37.5 ms to 0.24 ms, channel
  from 14.2 to 0.12 ms and author from 38.5 to 0.24 ms, with an identical row
  multiset. A store without such an index, or a planner that rejects the hint,
  runs the previous SQL; no index is added and the identity read is unchanged.
- `.github/workflows/release.yml` runs after the CI workflow succeeds, checks
  out the commit CI verified, and pins its checkout action; the docs no longer
  claim there are no releases.

## [3.1.0] - 2026-12-14

### Added

- `verify --fail-on-orphans` exits 1 while orphan rows exist (embeddings,
  `vec_working`, `vec_episodes` and gists), so a backlog gates a cron job; the
  weekly verify job now passes it. Without the flag the counts stay warnings.
- `mnemosyne-lite doctor` (alias `status`) reports the lite store's declared
  lifecycle state — `missing`, `empty`, `legacy`, `current`, `newer`,
  `unrecognised`, `foreign`, `not-sqlite`, `locked` — plus the command that moves
  it forward, and exits `0`/`1`/`2` for ok/attention/blocked. It is read-only:
  it never creates, migrates or rewrites a store, answers when the file cannot
  be opened, and opens a cleanly checkpointed WAL store `immutable=1` so it
  leaves no `-shm`/`-wal` sidecar and needs no write access to the directory. A
  store with pending WAL frames is read through them; if that read is impossible
  (a read-only directory), the report falls back to the last checkpoint and says
  so instead of reporting the file as unreadable.

### Fixed

- Tracked shell scripts (`scripts/*.sh`, `bench/measure.sh`) now carry the
  executable bit in git (mode `100755`). A fresh checkout can run
  `./scripts/update.sh` and the cron wrappers that
  `scripts/maintenance/install-crons.sh` generates by path; before, they
  failed with Permission denied while `bash <script>` masked the defect.
  `scripts/checks.sh` fails when any tracked `*.sh` is not `100755` in the
  index (#87).
- Calibrated sqlite-vec distance-to-cosine conversion across `int8`, `float32`,
  and `bit` stores in `core/beam.py` and `core/polyphonic_recall.py`, removed
  per-query episodic `max_distance` min-max normalization so episodic
  `dense_score` is invariant to `top_k`, honored configured `vec_weight` on
  working memory, applied a configurable zero-lexical vector admission
  threshold (`MNEMOSYNE_VEC_ADMISSION_THRESHOLD`, default `0.80`) across
  working and episodic tiers, and reported `dense_score: null` when a candidate
  was not scored by vector search (#65, #66).
- Cross-tier summary deduplication now requires verified coverage
  (`sleep_coverage_version == 1` and `verified is True`), single-fact scope,
  non-`[pending-ingest]` content, and a `0.05` score margin before suppressing
  a working-memory source fact, and records dedup decisions in `explain` (#68).
- Vector coverage (`vec_working_coverage`), `diagnose`, `doctor` (P61), and
  `scripts/maintenance/mnemosyne-maintain.py` now count all embeddable
  `working_memory` rows (plus `vec_episodes` when `sqlite-vec` loads), fail
  loudly on majority embedding-model mismatch, cascade vector deletion on
  `_trim_working_memory`, clear stale `vec_working` vectors on reused rowids,
  and provide resumable `backfill_missing_embeddings` / `sweep_orphan_vectors`
  repair commands (#65, #67).

### Changed

- Prefetch now skips undated open `task:progress` loops untouched for more
  than `MNEMOSYNE_PREFETCH_OPEN_LOOPS_MAX_AGE_DAYS` (default 30) days, so a
  forgotten loop stops nagging every turn. A loop with a valid due date stays
  regardless of age, `0` disables the filter, and no row is deleted (P69,
  #81).
- `mnemosyne-lite diagnostics` now derives from the same declared state as
  `doctor` and reports `state`, `state_severity`, `state_detail`, `schema_target`
  and `next_actions`. It no longer crashes on a foreign, corrupt or locked store,
  no longer initializes an empty file or migrates a legacy one as a side effect,
  and returns the state's exit code (`1` missing or legacy, `2` blocked) instead
  of `0` for a store it cannot report on as healthy.
- `mnemosyne_sync_turn` skips now name the rule that fired in `reason`
  (`execution_context`, `speaker`, `policy_owner`, `blank_text`); `status`,
  `synced` and the captured/duplicate payloads are unchanged.
- `scripts/vendor-provider-sync.sh` reports the four provider files that never
  existed upstream (`configuration.py`, `evidence.py`, `review_ledger.py`,
  `source_check.py`) as `LOCAL ADDITION` instead of `REMOVED UPSTREAM`, and
  records no drift for them. `VENDORED_FROM.json` declares them in a new
  `local_additions` list, a snapshot gate keeps that list in step with `files`
  and the vendored tree, and an unreadable or `local_additions`-less manifest
  now exits 2. The weekly drift issue no longer shows a healthy snapshot as
  drifted.
- The weekly `upstream-drift.yml` issue step now builds `issue-body.md` with a
  bounded builder. It removes the repeated `[scorecard]` progress lines and
  holds the body at or below 60,000 characters; GitHub rejects a comment body
  above 65,536 characters, which is how run `45225090027` failed. When the body
  is still too long, it keeps short sections intact, splits the remaining budget
  across oversized sections, preserves the verdict lines (`Exit status:` and
  `A/A non-zero differences:`) and triage instructions, and names the workflow
  run that holds the full report.
- `MNEMOSYNE_SLEEP_VERIFY` now allows genuine paraphrased LLM consolidation
  summaries while preserving every source's key tokens (entities, numbers,
  versions, identifiers), lowercase content substance, structured labels,
  uniform scope/validity, negation polarity parity, and rejecting fabricated
  numbers. Keyless fallback summaries keep the strict verbatim check.
- Provider recall and prefetch metadata lookups (P57) now batch-read
  `metadata_json` once per query (eliminating double N+1 `beam.get()` calls in
  `_handle_recall` and lock-external reads in `_prefetch_bank`), and the P50
  typo-recovery label index hydrates from SQLite on `initialize()` so it
  survives restarts.
- Automatic prefetch now applies a relative adjusted-score floor
  (`PrefetchProfile.min_relative_score = 0.45`, P58) to drop weak trailing
  distractors, bringing `bench/hermes_prefetch_eval.py` from 12/14 to 14/14 and
  gating it in CI.
- Weekly `upstream-drift.yml` scorecard job now reinstalls the vendored
  provider last (matching `python-ci.yml`), asserts `matches_vendored`, and
  replaces the removed `MNEMOSYNE_CAPTURE_SUPERSEDE` arm with
  `MNEMOSYNE_RECALL_CORRECTION_PRIORITY` and a combined arm.
- Lite recall no longer pays for the full-text index's history. FTS5 writes one
  b-tree per committed transaction and every query must scan and merge each of
  them, so a store written one memory at a time had accumulated 12-19 of them;
  the write path now runs a bounded incremental merge (64 pages, every 250
  writes, never on a read). Measured on the benchmark corpus: a selective
  recall 0.31 -> 0.15ms for one phrase, 0.66 -> 0.11ms for three, 0.11 ->
  0.04ms for no match, and 8.3 -> 6.4ms for the wide 50-result query, with
  ingest unchanged inside noise. The merge works in the file's free pages, so
  a freshly written store carries up to ~180 pages of reusable slack
  (`bench/README.md` records the numbers).
- The namespace/importance-filtered recall plan now ranks a narrow row and
  fetches memory rows only for the results the limit keeps. Ranking `m.*`
  made the ORDER BY b-tree carry each matching row's content: measured at
  paragraph-length memories, 5.77 -> 4.85ms for a common term and 6.09 ->
  5.05ms for a phrase.
- The background WAL drain waits on a write signal instead of a 2ms polling
  timeout, so an open store no longer burns ~3% of a core while idle (30.9 ->
  0.12ms of CPU per idle second). The signal is batched every 64 writes: at
  the drain's own 16-write cadence the wakeups cost 5% of a 5000-row ingest.
- The injected-memory guidance (P67) now names what the block enables instead
  of only warning about it: answer from it, continue work it shows from earlier
  in the session instead of asking again, and treat an open loop as work still
  to do. Trust is graded by the metadata the block already renders: act on
  recent, stated rows and verify stale, disputed or inferred ones. No new tool,
  key or injected content.
- The lite surface now keeps query predicates, access folding, schema transition
  metadata and MCP tool definitions in small data-oriented modules. Consolidation
  groups and ranks duplicates in SQLite, and tool dispatch uses focused handlers.
  Recall memo rows remain dictionaries: immutable record conversion regressed the
  measured memo-hit path, so the benchmark-driven fallback in the refactor plan
  was retained.

### Fixed

- A Hermes PM dependency rebuild installs a fresh engine wheel into the selected
  generation, silently reverting the audited patches until the provider fails
  every turn. The supported repair is now in-band: `hermes mnemosyne doctor`
  (without `--no-fix`) re-applies the audited patches through the
  hash-verified applier when the engine still matches the installed
  distribution, re-checks the files before exit, and reports the restart step.
  `--no-fix` and `scripts/update.sh` never write; `--dry-run` prints the plan
  only. Fresh PM-generation cycles are covered by regression
  (`tests/test_doctor_patch_repair.py`, `tests/test_install.py`).
- A desktop session that loaded the provider while resolving an engine without
  the audited patches failed every turn with `BeamMemory.__init__() got an
  unexpected keyword argument 'seed_config'`. `doctor` now prints the resolved
  engine file and hashes the engine sources this interpreter imports against
  `integrations/engine-patches/manifest.json` (`engine matches audited
  patches`, skipped informationally for copied providers), `install.sh` and
  `install.ps1` refuse to report a successful install when the resolved engine
  imports but rejects `seed_config`, and the unavailable-session banner names
  `hermes mnemosyne doctor --no-fix` as the diagnosis command.
- Copied provider installs (`--copy`, Windows without Developer Mode) resolved
  the provider's lazy absolute imports against the unpatched
  `hermes_memory_provider` the engine wheel bundles into site-packages; every
  absolute self-import now binds to the deployed package.
- Engine recall supports an opt-in relative score cutoff across linear,
  polyphonic and enhanced returns, including fact supplements. Rejected rows
  do not accrue linear recall counts. Engine and provider caches distinguish
  cutoff settings. The default remains disabled pending full-suite calibration.
- Provider settings and store paths follow the selected Hermes profile across
  initialization, CLI, identity and backups. Reinitialization resets settings;
  malformed config and ambiguous bank names fail visibly. Audited engine
  constructors no longer open a default DB on import and can skip config seeding.
- `doctor --no-fix` uses the active profile and read-only SQLite without creating
  a database, config or diagnostic log.
- Open loops (P68) are injected only when `mnemosyne_task_progress` is exposed.
  Under the four default tools the block showed unfinished work the agent could
  never close, so a finished loop nagged every turn; an operator who wants the
  block opts into the tool that clears it.
- Evidence references retain separate internal and platform message-ID
  namespaces, including integer IDs; legacy references remain untyped claims.

### Added

- P54 (`MNEMOSYNE_LABEL_STRICT_ABSTAIN=0`) opt-out for P51 strict label
  abstention on labeled paraphrase queries, plus recall-guard and confidence
  flags in `_prefetch_cache_key`.
- P59 opt-in multi-signal recall confidence verdict
  (`MNEMOSYNE_RECALL_CONFIDENCE_ENABLED=1`) with `HIGH`/`MODERATE`/`LOW`/`NONE`
  bands and content-free diagnostics counters.
- P60 read-only `doctor` note flagging `MNEMOSYNE_EMBEDDING_DIM` mismatches
  against existing `vec_working`/`vec_episodes` tables.
- Lesson provenance in the provider (P55): every `mnemosyne_remember` write
  records `metadata.provenance = {model, hermes_version, engine_version,
  recorded_at}`, and `mnemosyne_recall`, `mnemosyne_get` and prefetch injection
  show one short `learned under model …, engine …, date` line. The model id comes
  from Hermes' own runtime helper, or from an explicit `MNEMOSYNE_MODEL_ID`; a
  value the host does not report is stored as `null`, never guessed. Rows written
  before the patch render exactly as before, ranking is untouched, and there is
  no new key, table, network call or registration. The prompt guidance now asks
  for a lesson shape that keeps failed attempts
  (`research/hermes-model-id-spike.md`).

- `research/sim.json`, a machine-checked Self-Improvement Memory ledger, with
  `scripts/sim.py` (`open`, `predict`, `record`, `render`, `validate`). Each
  root-cause hypothesis carries its attempts: the cases predicted to be fixed
  before the run, the cases fixed, missed and regressed after it, and the
  provenance needed to read the result after a model or engine switch.
  `record` refuses an attempt with no earlier prediction, requires the baseline
  report taken before the attempt, and counts `fixed` only where a predicted case
  failed in the baseline and passes now, so a change cannot inherit an earlier
  patch's result; the two reports must name the same fixtures. `render` prints
  the prediction hit rate per objective, split between predictions written
  before a run and backfilled ones. `scripts/checks.sh` validates the ledger as a repo gate. The
  precision-membench and write-throughput history is backfilled from the prose
  logs, including the P51 paraphrase trade and the rejected write-throughput
  cheats.

- `bench/scorecard` carries a `carried_lesson` probe: a lesson written under
  model A and queried under model B, graded on both the tool and prefetch
  surfaces for recall, a present provenance line, and any row reported under the
  wrong model. Generated by `bench/scorecard/cli.py corpus --lessons`; the repo
  gate runs it on every invocation and keeps the four existing pass criteria
  unchanged.

- Optional `review --id ID --evidence FILE` semantic mode: checks one visible
  memory against an explicit bounded transcript excerpt through the existing
  Hermes model adapter. Exact-quote citations and strict verdict validation
  produce correction proposals only. Includes an eight-case synthetic evaluator;
  live model accuracy has not yet been measured.

- Explicit-correction review loop: `review --correction` marks a user-authored
  correction and records a content-free review event (IDs, session selector,
  original/evidence/replacement hashes, verdict, timestamp) in
  `<db>.review-ledger.jsonl`. `review-outcome` records
  accepted/rejected/corrected_again and compares the current memory against the
  recorded hashes, reporting `observed` and unverified-outcome warnings.
  `review-pending` lists unresolved proposals. An exact prior-replacement match
  from a new explicit correction marks the prior proposal `corrected_again`
  with source `observed_rerun`. `review-stats` reports acceptance,
  verified-acceptance and false-correction rates. No memory text, transcript
  text, quotes or replacements enter the ledger; nothing is applied
  automatically. The synthetic evaluator now also reports
  `correction_pass_rate` and `false_proposal_rate`.

- `hermes mnemosyne review`: a bounded, read-only JSON queue of missing source
  evidence, unavailable originals, unreadable metadata, truncated content and
  exact duplicate candidates. Provider guidance distinguishes tested lessons
  from hypotheses and keeps evidence searchable; no new model job or store.

- `scripts/maintenance/`: the scheduled maintenance suite that keeps a live
  database healthy — `mnemosyne-maintain.py` (`backup`, `verify`,
  `consolidate`, `hygiene`, `compact`, `report`) and an idempotent
  `install-crons.sh` that registers seven `--no-agent` Hermes cron jobs (five
  maintenance: daily snapshot and consolidation, weekly verified integrity
  check and noise audit, monthly threshold-gated `VACUUM`; plus the update and
  doctor checks). Clean runs print nothing; failures exit
  non-zero. Safety rules encoded from production: read-only commands never
  create a database, the engine CLI is pinned to one explicit data directory
  (it ignores `MNEMOSYNE_DB_PATH` and will otherwise invent an empty database),
  snapshots are flattened out of WAL before being renamed, and pruning only
  touches files this tool wrote. See `docs/MAINTENANCE.md` and the regression
  suite in `tests/test_maintenance_script.py`.
- `scripts/update.sh` and `scripts/update.ps1`: a notify-only `--check` (exit 10
  when `main` has new commits) and an opt-in `--apply` that fast-forwards, re-runs
  the installer, runs `doctor` and rolls back on failure. `docs/AGENT_SETUP.md`
  §6 has the `hermes cron` setup; the README carries a copy-paste prompt that
  makes an agent install and schedule the check.
- Bounded read-only provider ID inspection and partial recorded history, plus
  an optional session/global-filtered Markdown evidence projection.
- Exact host message references when available, caller-asserted references on
  explicit remembers, and a pinned-engine provenance/lineage characterization.
- Lite cards expose bounded descriptive context and valid UTC creation dates.
- Existing provider diagnostics expose bounded consolidation-worker status,
  durations, sanitized failure classes and shutdown-timeout state.

- Native Windows PowerShell provider installation and Hermes PM dependency
  admission for newer managed environments, with isolated installer tests.
- Synthetic engine-backed public-prefetch evaluation, bounded automatic
  context, PII-safe recall telemetry, and opt-in exact-query caching.
- Read-only backup discovery, compact setup prompts, and capability-gated
  newer Hermes author/checkpoint/status/identity hooks. Published release and
  engine support bounds remain unchanged.

- PrecisionMemBench score replay and isolated engine regressions for weak
  lexical neighbors, query noise and multiple required answers. The findings
  audit distinguishes semantic domain labels from engine visibility scope and
  records the verified upstream Qdrant interface mismatch.
- Engine-backed provider contract lane (`tests/test_provider_engine_contract.py`):
  every provider tool runs against the pinned real engine in CI
  (`./test-all.sh --require-engine`), with a weekly run against the newest
  engine release so a pin bump becomes a checked decision.
- Engine recall-perf regression lane (`tests/test_engine_recall_perf.py`):
  the entity fuzzy-match guard keeps the exact upstream match set, the
  banded Levenshtein stays exact for matches, the recall lane extracts
  capped candidates with a raw-query fallback, and a 300-mention recall
  fans out to a fraction of the full matrices with its rank-1 hit intact.

### Fixed

- The full test runner preserves inherited Python paths using the configured
  interpreter's native separator, including Windows Python under Git Bash.
- Provider audit writes own short-lived connections on their calling thread,
  report sanitized failures, and retain known target ownership for successful
  mutations. History-read failures no longer appear as empty history.
- Lite MCP count-read failures propagate as tool errors; conversational
  fallback counts are labeled as bounded candidates.

- Automatic prompt context classifies tool/delegation transcripts as raw and
  excludes them by default. Instructions describe active native Hermes memory
  and only configured Mnemosyne tools.
- Native add/replace/remove mirroring tracks ownership and retires exact
  prior rows instead of retaining corrected or deleted facts indefinitely.

- Lite restore refuses foreign, corrupt, newer-version and locked destinations
  before replacement or safety-copy writes, protecting against mistyped paths.
- Provider installation selects Hermes from the chosen virtualenv and verifies
  config activation before reporting success. Provider and engine dependencies
  are resolved together in one install invocation.
- Recall benchmarks distinguish memo-hit latency from uncached SQL searches;
  the previous generic search metrics measured repeated memo hits only.
- Background provider consolidation no longer holds up turn capture or prompt
  reads while waiting for model inference. Auto-sleep and session-end share
  one tracked worker; audited engine lock boundaries preserve SQLite safety,
  and shutdown drains work without clearing another provider's LLM backend.
- Windows checkouts preserve the audited engine patch bytes, avoiding false
  digest mismatches. Patch upgrades accept only declared prior revisions with
  a verified original backup.
- Engine entity recall no longer fuzzy-matches the raw query string against
  every known entity with a full Python Levenshtein per pair (~340 calls,
  ~72% of `recall()`). The guard is content-aware (substring containment
  selects the bound, other pairs are capped at length-ratio), the surviving
  matrix runs banded within ±max_dist, and the lane extracts capped
  candidates with a raw-query fallback. Measured on a 332-mention synthetic
  bank: recall p50 61 ms -> 3 ms with the rank-1 hit intact and the match
  set byte-identical to upstream. Audited engine patches are applied by the
  installer; the dense lane was verified working (fastembed available,
  `dense_score` 0.94 on a clean hit) and needs no patch.
- Engine MCP updates now edit foreign-session global working rows and report
  BEAM success even when the legacy mirror is absent. Audited engine patches
  are applied by the installer; legacy mirror failures roll back the edit.
- Engine ID operations and provider P20/P21 use shared scope helpers and a
  single runtime snapshot, including the cross-session toggle. Remember dedup
  intentionally remains session-local.
- `mnemosyne_update` edits every memory `mnemosyne_get` can return, including
  global memories written by another session and consolidated (episodic)
  memories, instead of answering `not_found`.
- Provider tools, identity/model prompt reads, and built-in memory
  mirroring serialize with background turn capture, preventing uncommitted
  reads and accidental commits of another turn's transaction.
- Restoring an older lite store names its pre-upgrade backup after the permanent
  destination, leaving no orphan backup named after the restore staging file.
- Schema v3 upgrades handle the historical v2 table's inline comments on older
  SQLite versions by rebuilding the table within the migration transaction.

### Changed

- Bulk ingest is ~1.5x faster. The WAL checkpoint bound moves from 4 MiB to
  16 MiB and the size check from every 10 writes to every 100. Profiling a
  5000-row ingest showed `wal_checkpoint(TRUNCATE)` charging ~5500 ms of
  6700 ms — 82% of the write path — against a ~15 ms floor for the inserts
  themselves, so the bottleneck was checkpoint cadence, not the insert path.
  Measured: `write_5000_p50_ms` 6717 -> ~4365 ms, peak WAL 20.3 MiB. Recall
  assertions, `journal_mode=wal` and `synchronous=NORMAL` are unchanged; the
  trade-off is a larger WAL on disk between checkpoints.
- Lite stores migrate to schema v3, removing the duplicate content column and
  its content-sized indexes. Older stores are backed up automatically before
  migration; releases that predate v3 refuse the upgraded file.
- `recall` and `list` print aligned tables in text mode. `--format json` keeps
  its existing serialized output.
- Reject memory content over 100,000 characters, unknown list sort orders, and
  in-memory SQLite paths instead of truncating or silently falling back.

### Removed

- The resolved notes ledger and its history-dependent CI gate, finished
  planning documents, duplicate `QUICK_START.md`, and retired benchmark loop.
- The unused lite `graph()` method, `MemoryRecord` type, and `--no-enrich` flag.
- Every Hermes version requirement: the `>=0.18,<0.20` range, the tested-version
  list and `check_hermes_version` (patch P30), the init-time warning, the drift
  script's range check, and the pinned CI matrix. `doctor` still prints the
  detected version. The onboarding smoke installs the newest Hermes.
- The tag-triggered release workflow. Updates ship as commits on `main`.

## [3.0.0] - 2026-09-27

The pivot release. This repository is a Hermes provider distribution now, so
this version is breaking by construction: there is no `mnemosyne` binary, no
`mnemosyne serve`, no `secrets` command and no LibSQL/Turso store. Everything
below `2.4.0` describes the retired Rust product.

### Added

- `integrations/hermes-provider/`: the canonical Hermes memory provider — a
  byte-hashed snapshot of `hermes_memory_provider` from `mnemosyne-memory
  3.15.1` (MIT, © Abdias J / AxDSan) plus a declared local-patch layer
  (`PATCHES.md`, `VENDORED_FROM.json`, `CONTRACT_AUDIT.md`).
- `install.sh`: installs the provider and the pinned engine into the Hermes
  venv, links the plugin directory, selects `memory.provider=mnemosyne` through
  `hermes config set`, and verifies that exactly one provider registers.
  `--uninstall [--purge]` reverses it, keeping memory unless purged.
- `hermes mnemosyne doctor`: five critical checks decide its exit code, and it
  prints the resolved DB path, provider package, engine version and detected
  Hermes range. A fresh install whose data directory does not exist yet passes.
- `scripts/smoke-hermes-onboarding.sh`: the clean-user acceptance lane — fresh
  venv, fresh `HERMES_HOME`, real Hermes, then `doctor` + `memory status` + a
  `sync_turn` round trip + a single-registration check.
- `bench/`: the reproducible recall-latency harness and the one recorded
  measurement, with the noise floor stated rather than a bare number.
- Gates: `scripts/check_notes.sh` (provenance ledger), `scripts/checks.sh` (the
  registry every gate must be listed in), `scripts/check_version_drift.sh` (one
  version source), and the three provider gates
  `tests/test_vendored_provider.py`, `tests/test_provider_loader.py`,
  `tests/test_provider_db_path.py`.
- A lint/type/shell baseline: ruff, `ruff format`, mypy and shellcheck, as
  `.pre-commit-config.yaml` hooks and a CI job.

### Changed

- The lite surface is `mnemosyne-lite` / `mnemosyne_lite`, not `mnemosyne`. The
  old name collided with the engine, which owns that distribution name, import
  package and console script.
- The top-level `lib` package is gone: its code is `mnemosyne_lite.storage` and
  `mnemosyne_lite.db_path`. The unused `MnemosyneClient` went with it.
- The lite store's default moved from `~/.mnemosyne/mnemosyne.db` (the engine's
  folder) to `~/.mnemosyne-lite/mnemosyne.db`.
- `remember`'s namespace default is `default`, not the provider's
  `agent:hermes`. The name is still accepted everywhere; only the default moved.
- `mnemosyne-lite backup` resolves its path like every other command instead of
  crashing with a `TypeError` when no path was configured.
- `bootstrap` no longer prints four always-empty category lists. The store has
  no `memory_type` column, so it reports constraints, provenance and abstentions.
- `restore` is staged: it confirms, writes a safety copy, restores into a
  temporary file, verifies that file really is a store, and only then replaces
  the destination. A gzipped dump can no longer collide with the live database.
- The lite MCP server reports `serverInfo` as `mnemosyne-lite` with the package
  version, instead of the literal `mnemosyne` / `2.4.0`.
- The lite CLI no longer reports the engine's version as its own.
- CI runs three jobs (unit/contract, lint, Hermes onboarding) on pinned action
  SHAs.

### Fixed

- Recall could return stale results across threads: the recall memo was a single
  dict on the storage object, while the version that validates an entry is built
  from the calling thread's own connection. It is per-thread now.
- `recall`, `list_memories`, `count` and `consolidate` returned `[]` / `0` on a
  SQLite error, so a broken store looked like an empty one. They raise
  `StorageError`.
- A failed `os.makedirs` reached the CLI as a traceback instead of one line.
- `scripts/check_notes.sh` no longer computes an unused variable, and the shell
  scripts pass shellcheck.

### Removed

- The retired Rust adapter `integrations/hermes-memory-provider/`, its test
  suite and its tracked `egg-info`.
- `src/orchestration/` (about 24k lines): nothing packaged it, memory saving
  called a retired API, DSPy module loading pointed at a package that does not
  exist, and the executor ran model-written commands in a shell. Archived at the
  `archive/orchestration` and `archive/rust-era` tags.
- The Rust test suites (`tests/e2e/`, `tests/manual/`, `tests/scripts/`), the
  unused `migrations/`, `patches/` and `proto/` trees, the Rust-era ops scripts,
  `spec.md`, `benchmark/retrieval/`, `Makefile.archive`, `.beads/`, `uv.lock`
  and the tracked `egg-info` directories.
- The stale docs set: `AGENT_GUIDE.md`, `PR_REVIEW.md`, `ROADMAP.md`,
  `ORCHESTRATION.md`, `EVALUATION.md`, `CONTEXT_LOADING.md`, `HOOKS_TESTING.md`,
  `LLM_TESTING.md`, `MANUAL_TESTING.md`, `DOCUMENTATION.md`,
  `SECRETS_MANAGEMENT.md`, and the site, whitepaper, spec and plan trees under
  `docs/`.
- `embed` and `migrate`, which existed only to print "blocked" and exit 1.
- The Pages deploy workflow (it published another project's site and Pages was
  never enabled), the cargo release workflow (it could not build), and the two
  Claude workflows (no `CLAUDE_CODE_OAUTH_TOKEN` secret exists, and every
  historical run failed).

## [2.3.1] - 2025-11-09

### Fixed
- **Dashboard Crash and Terminal Corruption**: Fixed critical crash in mnemosyne-dash that occurred when rendering health metrics containing NaN values, which left the terminal in a corrupted state requiring restart
  - **Root Cause**: Sparkline widget used unsafe `partial_cmp().unwrap()` on floating-point values. NaN comparisons return `None`, causing panic. Since terminal was in raw mode, panic messages went to corrupted display (src/bin/dash/widgets/sparkline.rs:61,67)
  - **Fix 1 (Priority 1)**: Filter non-finite values (NaN/Infinity) before min/max calculations using `is_finite()` check. Gracefully render non-finite values as spaces. Added 5 comprehensive tests covering NaN, infinity, and mixed scenarios
  - **Fix 2 (Priority 2)**: Added 1MB size limit to SSE string accumulation to prevent OOM from malformed streams (src/bin/dash/main.rs:571,591-600)
  - **Fix 3 (Priority 3)**: Replaced unsafe check-then-access pattern with safe `if let Some()` in critical_events display (src/bin/dash/panels/system_overview.rs:284)
  - **Fix 4 (Priority 4)**: Installed panic handler to restore terminal state (`disable_raw_mode()`, `LeaveAlternateScreen`) before panic, preventing terminal corruption and making error messages visible (src/bin/dash/main.rs:654-663)
  - **Fix 5 (Priority 5)**: Added explicit error handling to SSE client with logging and graceful reconnection on stream errors (src/bin/dash/main.rs:574-614)
  - **Impact**: Dashboard now handles invalid metrics gracefully, terminal corruption is prevented even if future panics occur, and error messages are always visible
- **Anaphora Resolver Floating-Point Safety**: Fixed unsafe `partial_cmp().unwrap()` pattern in ICS anaphora resolver that could panic on NaN confidence values (src/ics/semantic_highlighter/tier2_relational/anaphora.rs:228)
  - Replaced `unwrap()` with `unwrap_or(Ordering::Equal)` for NaN-safe comparison when selecting best antecedent candidate
  - Added validation to `with_max_lookback()` to enforce minimum value of 1, preventing division by zero in `score_antecedent`
  - Found during codebase scan for similar patterns after dashboard crash investigation
  - All 8 anaphora resolution tests pass
- **Event Broadcasting Race Condition**: Fixed race condition where orchestration actors received `Initialize` messages before `RegisterEventBroadcaster` messages, causing events to be stored but not broadcast to dashboard. Broadcaster registration now happens immediately after actor spawn and before initialization (src/orchestration/supervision.rs:221-372)
- **Dashboard Event Flow**: Added comprehensive debug logging to trace event broadcaster availability and broadcast attempts throughout the orchestration event system

## [2.3.0] - 2025-11-08

### Changed

**Dashboard Complete Redesign** - "From Static Wall of Garbage to Production Monitoring"
- **4-Panel Layout**: Redesigned from rigid 7-panel layout to clean, hierarchical 4-panel system
  - System Overview (top, 6-8 lines): At-a-glance health metrics, agent counts, event rates
  - Activity Stream (left, 60%): Intelligent event log with filtering and correlation
  - Agent Details (right-top, 40%): Per-agent status, work queues, health metrics
  - Operations (right-bottom, 40%): CLI command history with outcomes and timings
- **Smart Event Filtering**: Intelligent noise reduction with 8 event categories
  - Default: Hide heartbeats, show actionable events
  - Categories: CLI, Memory, Agent, Skill, Work, Context, System, Error
  - Compound filters: AND/OR/NOT logic, regex search, time ranges
  - Filter presets: errors-only, agent-focus, activity-focus, high-priority
  - Statistics tracking: Pass rate, total/filtered event counts
- **Event Correlation Engine**: Links related events for operation lifecycles
  - Correlates: CLI commands, agent operations, memory evolution, work items
  - Automatic duration calculation between start→complete events
  - Slow operation detection: >1s CLI, >5s agents, >10s evolution, >2s work items
  - Success rate tracking and failure analysis
  - Maintains history (default 100 operations) with circular buffer
- **Real-time SSE Streaming**: Zero-latency event delivery from API server
  - Persistent HTTP connection with auto-reconnect (5-second backoff)
  - Multiplexed stream across all MCP instances (owner + clients)
  - Event parsing with SSE protocol (`data:`, empty line delimiters)
  - Async event routing via unbounded channels
- **Full Keyboard Control**: Interactive navigation without mouse
  - `q`/`Esc`: Quit dashboard
  - `0`: Toggle all panels
  - `h`: Toggle System Overview
  - `1`: Toggle Activity Stream
  - `2`: Toggle Agent Details
  - `3`: Toggle Operations
  - `c`: Clear Activity Stream history
  - Planned: `v` (cycle view), `e` (error focus), `a` (agent focus), `?` (help)
- **Color-Coded Events**: Visual hierarchy for quick scanning
  - Red: Errors, failures, degraded health
  - Yellow: Warnings, slow operations
  - Green: Success, completions
  - Blue: CLI operations, work items
  - Cyan: Agent activity
  - Magenta: Memory operations
  - Gray: System events (heartbeats, health)
- **Production Quality**:
  - 124+ comprehensive tests across 12 test modules
  - 6,122 total lines of code
  - Test coverage: filters (8 tests), correlation (11 tests), panels (~100 tests)
  - Comprehensive error handling and edge case management
  - Clean separation: filters.rs, correlation.rs, panel_manager.rs, panels/*
- **Breaking Changes**:
  - Old 7-panel layout removed (Memory, Context, Work Progress, Active Agents, Beads Tasks, Events, System Overview)
  - Panel keyboard shortcuts changed: `6` is now `3` (Operations), `7` removed
  - Sparkline visualizations moved to System Overview panel (implementation pending)

### Added

**Dashboard Documentation**
- Created comprehensive guide: `docs/DASHBOARD.md` (300+ lines)
- Sections: Overview, Architecture, Features, Panel Reference, Keyboard Shortcuts, Usage Guide, Technical Details, Testing, Troubleshooting
- ASCII diagrams for panel layout and event flow
- Keyboard shortcut reference tables (current + planned)
- Monitoring scenarios and advanced usage examples
- Design decisions documentation (why 4 panels, why hide heartbeats, why SSE)

**CLI Operations Tracking**
- Real-time CLI command visibility in Operations panel
- Event types: `CliCommandStarted`, `CliCommandCompleted`, `CliCommandFailed`, `RecallExecuted`, `RememberExecuted`, `EvolveStarted`, `EvolveCompleted`, `SearchPerformed`, `DatabaseOperation`
- HTTP event bridge from CLI commands to API server via `/events/emit` endpoint
- Smart health check caching with exponential backoff to avoid connection spam
- Event emission integrated in `remember`, `recall`, and `evolve` commands

### Fixed

**CLI Operations Tracking**
- Fixed evolve command stats tracking: `EvolveCompleted` event now correctly reports actual consolidation, decay, and archival counts instead of always showing zeros
- Added `SearchPerformed` event emission to recall command for comprehensive search operation visibility

### Technical Details

**New Modules**:
- `src/bin/dash/filters.rs` (473 lines): Smart filtering engine with 8 categories, compound logic, presets
- `src/bin/dash/correlation.rs` (489 lines): Event correlation tracker with duration calculation
- `src/bin/dash/panel_manager.rs`: Visibility controls, dynamic layout logic
- `src/bin/dash/panels/activity_stream.rs`: Filtered event log with correlation display
- `src/bin/dash/panels/operations.rs`: CLI command history with status tracking
- `src/bin/dash/panels/agents.rs`: Per-agent status and work queues
- `src/bin/dash/panels/system_overview.rs`: Health metrics aggregation

**Architecture Improvements**:
- Event-driven architecture with SSE client (`spawn_sse_client`)
- Event router (`App::process_events`) for panel-specific routing
- Correlation tracker integrates with Activity Stream for operation timings
- Panel manager calculates dynamic layout constraints based on visibility
- 60 FPS rendering loop with 16ms event polling

## [2.2.0] - 2025-11-08

### Added

**gRPC Remote Access (Feature: `rpc`)**
- Added production-ready gRPC server for remote memory access
- New standalone binary: `mnemosyne-rpc` (requires `--features rpc`)
- **HealthService**: System monitoring, metrics, statistics, version info
- **MemoryService**: 13 RPC methods for complete memory operations
  - CRUD: StoreMemory, GetMemory, UpdateMemory, DeleteMemory, ListMemories
  - Search: Recall (hybrid), SemanticSearch (vector), GraphTraverse, GetContext
  - Streaming: RecallStream, ListMemoriesStream, StoreMemoryStream
- Language-agnostic protocol buffer API (supports Rust, Python, Go, TypeScript, etc.)
- Feature-gated: No impact on default builds
- TLS support via tonic-transport
- Server reflection support (optional with `rpc-reflection` feature)

**Documentation**
- Added `docs/features/RPC.md` - Comprehensive RPC feature documentation (768 lines)
- Added `docs/guides/RPC_GETTING_STARTED.md` - Quick start guide (563 lines)
- Added `src/rpc/README.md` - Module-level documentation (537 lines)
- Updated AGENT_GUIDE.md, README.md, and docs/INDEX.md with RPC information

**Testing**
- Added 11 comprehensive RPC integration tests (tests/rpc_services_test.rs)
- All tests passing: CRUD operations, search methods, input validation
- Default build tests: 728/728 passing (no regression)

### Changed

**Storage**
- Improved schema detection for fresh databases in `src/storage/libsql.rs`
- Better handling of empty databases with automatic schema selection

**Build System**
- Added `build.rs` for protocol buffer compilation (feature-gated)
- New optional dependencies: tonic 0.12, prost 0.13, tonic-build 0.12

### Technical Details

**New Features**:
- `rpc` - Core gRPC server functionality
- `rpc-reflection` - gRPC server reflection
- `rpc-health` - Health check service

**Architecture**:
- Follows Zero Framework Cognition (ZFC) principles
- Deterministic state machines in service handlers
- Clean separation from core storage layer
- Type-safe protocol buffer contracts

**Use Cases**:
- Distributed agent architectures
- Language-agnostic client integrations
- Remote memory access for web/mobile apps
- Memory-as-a-service for microservices

See PR #24 for complete implementation details.

## [2.1.2] - 2025-11-06

### Fixed

**Build Quality**
- Fixed 6 compiler warnings (unused variables, imports, and fields)
  - Prefixed unused parameters with underscore in tier3_analytical modules (contradictions.rs, discourse.rs, pragmatics.rs)
  - Fixed unused field `cache_max_age_hours` in version_check.rs
  - Removed unused import `get_db_path` in cli/evolve.rs
  - Removed unused imports in cli/artifact.rs (ArtifactWorkflow, Constitution, FeatureSpec, parse_frontmatter, types::Namespace)
- Clean build: 0 warnings, 0 errors

### Changed

**Repository Cleanup**
- Removed temporary backup files (.bak files in src/cli/ and src/orchestration/)
- Removed macOS system files (.DS_Store in multiple directories)
- Deleted merged local branch: fix/agent-dashboard-timing
- Deleted stale local branch: feature/ics-integration (148 commits behind main)
- Pruned remote tracking branches

**Documentation**
- Updated ROADMAP.md to v2.1.2 status
- Updated README.md with v2.1.2 release notes
- Updated Cargo.toml version to 2.1.2

### Testing

**Test Results**
- 715 unit tests passing (0 failures)
- All integration tests passing
- Clean build verification complete

## [2.1.1] - 2025-11-06

### Added

**Python Bridge Architecture (Phase 13)**
- Complete PyO3 integration with Claude SDK agents
- Phase 5 production hardening (8/8 tasks, 100% complete)
  - Structured logging infrastructure with multi-level support
  - Enhanced error context with troubleshooting hints and recovery suggestions
  - Input validation for work items, agent state, and plans
  - Performance metrics (per-item and per-agent tracking)
  - Integration testing (5/5 tests passing)
  - E2E validation with actual Claude SDK API calls (5/5 tests passing, 41.77s execution)
  - Python dependency management (requirements.txt, pyproject.toml)
  - Comprehensive troubleshooting guide (628 lines)
- Production documentation (2,200+ lines across 5 major documents)
- Test suite expanded to 715 unit tests + 10 integration/E2E tests
- Clean build with 0 warnings, 0 errors

### Fixed

**Stability and Reliability Improvements**
- Fixed file descriptor leak in hook subprocess calls causing EIO errors (87b7a33)
- Added stdin protection (`< /dev/null`) to all subprocess invocations in hooks
- Fixed subprocess fd inheritance issues in session-start, post-tool-use, and on-stop hooks
- Prevented terminal corruption from hook stderr output (eec1a33)
- Added CC_HOOK_DEBUG flag for controlled hook verbosity

**Process Management**
- Added robust process management and cleanup tooling (048f26d)
- Implemented graceful shutdown with SIGTERM → SIGKILL fallback
- Added PID validation before kill attempts to prevent stale PID errors
- Created comprehensive cleanup script (`scripts/cleanup-processes.sh`)
- Enhanced test-server.sh with proper port and PID validation

**Hook System**
- Eliminated hook noise with debug flag (9712c0c)
- Hooks now silent by default in production mode
- Debug output only shown when CC_HOOK_DEBUG=1
- Improved user experience with cleaner terminal output

### Added

**Documentation**
- Added comprehensive test validation report: `docs/FD_LEAK_FIX_TEST_RESULTS.md`
- Enhanced `docs/CRASH_RECOVERY.md` with complete resolution documentation
- Documented all stability fixes with root cause analysis
- Production sign-off with 689 passing unit tests and 12 FD safety tests

**Testing**
- Added specialized FD safety test suite (`/tmp/test-fd-safety.sh`)
- Validated hook execution under realistic load (180+ invocations)
- Tested concurrent execution (5 parallel processes)
- Confirmed no fd leaks or terminal corruption

### Added (From Previous Unreleased)

**Documentation Reorganization**
- Created comprehensive agent guide: `AGENT_GUIDE.md` (500+ lines)
- Added type system reference: `docs/TYPES_REFERENCE.md` (350+ lines)
- Added database schema documentation: `docs/STORAGE_SCHEMA.md` (450+ lines)
- Created documentation navigation hub: `docs/INDEX.md` (250+ lines)
- Organized documentation into logical structure:
  - `docs/features/` - Feature-specific documentation
  - `docs/guides/` - How-to guides and workflows
  - `docs/specs/` - Technical specifications
  - `docs/historical/` - Archived session and test reports

### Changed

**Signal Handling Improvements**
- Enhanced graceful shutdown handling for MCP server
- Proper cleanup on SIGINT and SIGTERM signals
- Prevents "unsafe use of virtual table" errors during shutdown
- Ensures database connections are closed cleanly

### Performance

**Build Speed Improvements**
- Disabled debug symbols in dev builds for 10-20% faster compilation
- Optimized tokio features: removed `full`, use only required features (macros, rt-multi-thread, sync, time, net, io-util, tracing)
- Configured sccache for compilation caching across builds
- Clean build time: 2m 58s → 2m 46s (7% improvement)
- Incremental builds: ~3-4s (excellent for rapid development)
- See `docs/BUILD_OPTIMIZATION.md` for details and future optimization opportunities

## [2.1.0] - 2025-10-31

### Added

**ICS Standalone Binary** (`mnemosyne-ics`)
- Standalone context editor with full terminal ownership (no conflicts)
- Template system for common contexts (api, architecture, bugfix, feature, refactor)
- Storage backend integration for context persistence
- Read-only mode for viewing memory dumps
- Clean terminal lifecycle management

**HTTP API Server** (`:3000`)
- Optional API server with `mnemosyne serve --with-api`
- Real-time event streaming via Server-Sent Events (SSE)
- RESTful endpoints for agent and context state
- Concurrent operation with MCP server (tokio::select!)
- CORS support for web-based monitoring

**Real-time Monitoring Dashboard** (`mnemosyne-dash`)
- TUI dashboard showing live agent activity
- SSE client for real-time event consumption
- Agent status display with color-coded states
- System statistics (memory, CPU, context usage)
- Event log with scrollback and filtering
- Auto-reconnect on disconnect

**Semantic Highlighting System** (3-tier architecture, 7,500+ lines)
- **Tier 1: Structural** (<5ms real-time)
  - XML tag analyzer with nesting validation
  - RFC 2119 constraint detector (MUST, SHOULD, MAY)
  - Modality/hedging analyzer (4 confidence levels)
  - Ambiguity detector for vague language
  - Domain pattern matcher (#file, @symbol, ?hole)
- **Tier 2: Relational** (<200ms incremental)
  - Named entity recognizer (5 types: Person, Organization, Location, Concept, Temporal)
  - Relationship extractor (5 relation types)
  - Semantic role labeler (6 roles: Agent, Patient, Theme, etc.)
  - Coreference resolver (distance-based)
  - Anaphora resolver (4 pronoun types)
  - LRU caching for performance
- **Tier 3: Analytical** (2s+ background, optional)
  - Discourse analyzer (8 relation types)
  - Contradiction detector (4 severity levels)
  - Pragmatics analyzer (5 speech acts)
  - Request batching and rate limiting
  - Content-hash deduplication
  - Priority-based scheduling

**LLM-Enhanced Reviewer Agent**
- Automatic requirement extraction from user intent using Claude API
- Semantic validation beyond pattern matching
- Intent validation: verify implementation satisfies original intent
- Completeness checking: ensure all requirements fully implemented
- Correctness analysis: validate logic soundness and error handling
- Improvement guidance generation for failed reviews
- Requirement traceability with database persistence
- Python bindings via PyO3 for Rust-Python integration
- Configurable retry logic with exponential backoff (3 retries, 1s→2s→4s)
- Graceful degradation to pattern matching on LLM failure
- 27+ new tests for LLM validation workflows

**Event Bridging**
- Orchestration events wired to API for real-time monitoring
- MCP tools emit events during recall/remember operations
- Event persistence with broadcasting to SSE subscribers
- API event types: AgentStarted, AgentCompleted, AgentFailed, MemoryRecalled, MemoryStored
- 3 new integration tests for event streaming

**Composable Tools Architecture**
- Migration from TUI wrapper to Unix-philosophy composable tools
- Each tool owns its terminal completely (zero conflicts)
- File-based context handoff via .claude/*.md files
- HTTP SSE for real-time coordination
- MCP works standalone, API/dashboard are additive
- Migration guide: docs/guides/migration.md

### Changed

**Architecture**
- TUI wrapper (`mnemosyne tui`) deprecated in favor of composable tools
- Claude Code auto-launches `mnemosyne serve` via MCP config
- Context editing now via `mnemosyne-ics` (standalone binary)
- Monitoring now via `mnemosyne-dash` + `mnemosyne serve --with-api`

**Storage**
- Added database migration for requirement tracking fields
- New SQL migration: `migrations/libsql/012_requirement_tracking.sql`
- Enhanced LibSQL operations with requirement persistence

**Orchestration**
- Reviewer agent enhanced with Python integration and LLM validation
- Orchestrator now tracks extracted requirements and satisfaction status
- Event persistence includes optional broadcasting for real-time updates
- Supervision tree extended for Python reviewer lifecycle management

### Documentation

New documentation (11 files, 5,000+ lines):
- `docs/guides/llm-reviewer.md` - Comprehensive LLM reviewer guide (533 lines)
- `docs/guides/llm-reviewer-setup.md` - Setup and troubleshooting (448 lines)
- `SEMANTIC_HIGHLIGHTING.md` - System overview and API reference (423 lines)
- `SEMANTIC_HIGHLIGHTING_INTEGRATION.md` - Integration guide (514 lines)
- `SEMANTIC_HIGHLIGHTING_STATUS.md` - Implementation status (169 lines)
- `docs/guides/migration.md` - Migration from TUI to composable tools (475 lines)
- `docs/specs/background-processing-spec.md` - Tier 3 background processing (580 lines)
- `docs/specs/ics-integration-spec.md` - ICS integration specification (557 lines)
- `docs/specs/incremental-analysis-spec.md` - Incremental semantic analysis (533 lines)
- `docs/specs/semantic-highlighter-test-plan.md` - Testing strategy (716 lines)
- `docs/specs/tier3-llm-integration-spec.md` - LLM integration architecture (421 lines)

Updated documentation:
- `ARCHITECTURE.md` - Added composable tools architecture section
- `README.md` - Status section remains at v2.0.0 (features in progress)

### Testing

- **627 tests passing** (up from 474 on main, 620 on feature branch)
- 170+ new tests for semantic highlighting system
- 27+ new tests for LLM reviewer (Rust + Python)
- 3 new integration tests for event bridging
- 252 lines of ICS semantic integration tests
- 301 lines of Tier 2 caching tests
- 527 lines of Python reviewer agent tests
- Example test: `examples/semantic_highlighting.rs` (206 lines)

### Performance

**Semantic Highlighting Benchmarks**:
- Tier 1 (Structural): <5ms for 10,000 chars
- Tier 2 (Relational): <200ms for 10,000 chars (cache miss), <5ms (cache hit)
- Tier 3 (Analytical): 2-10s for LLM-powered analysis (batched, rate-limited)

**API/Dashboard**:
- SSE latency: <10ms for event delivery
- Dashboard update frequency: Real-time with SSE
- API server overhead: Minimal (concurrent with MCP)

### Fixed

**Merge Preparation Fixes** (from feature branch integration):
- Fixed 2 critical compilation errors in LLM reviewer tests
- Eliminated 6 compiler warnings for clean builds
- Resolved deadlock risk in branch coordinator (async-safe lock scoping)
- Fixed logic bug in feature extractor (tautological assertion)

### Known Issues

**Python Environment**:
- PyO3 0.22.6 doesn't support Python 3.14+ yet (max: 3.13)
- Use Python 3.9-3.13 for LLM reviewer features
- Set `PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1` as workaround (not recommended)

**Clippy Linting**:
- 27 clippy warnings remaining (code quality/style, not functional bugs)
- Planned cleanup in follow-up commit

**Semantic Highlighting**:
- Tier 3 LLM integration is scaffolding only (not functional)
- Incremental analysis (`schedule_analysis`) is stubbed
- Not yet integrated with ICS editor
- Performance claims not validated with benchmarks

### Deprecations

- `mnemosyne tui` - Use `mnemosyne-ics` + `mnemosyne-dash` instead
- See `docs/guides/migration.md` for migration guide

---

## [2.0.0] - 2025-10-31

### Added

**TUI Wrapper Mode**
- New `mnemosyne tui` command for enhanced terminal interface
- Helix-style command palette with fuzzy search and type-ahead filtering
- Context-aware help overlay (? key) with mode-specific shortcuts
- Dynamic status bar showing relevant actions for current mode
- Split-view layout: chat + ICS editor + agent dashboard
- Terminal detection with comprehensive error messages for edge cases (SSH, tmux, piped I/O)
- Keyboard-first navigation with discoverable shortcuts (Ctrl+P, Ctrl+E, Ctrl+D, Ctrl+Q)

**ICS Enhancements**
- Hybrid markdown highlighting system with 3-layer priority:
  - Layer 1: Semantic patterns (#file, @symbol, ?hole) - highest priority
  - Layer 2: Tree-sitter syntax (headings, code blocks, emphasis, lists, links)
  - Layer 3: Plain text fallback
- Pattern-specific color coding (files: blue, symbols: green, holes: yellow)
- Real-time highlighting with markdown-first optimization
- Toggle-able syntax and semantic layers (both enabled by default)
- 5 new ICS commands: submit-to-claude, save-file, export-context, toggle-highlighting, focus-editor

**Command Palette**
- Simplified Helix-style rendering: `> command-name  Description`
- Removed category badges and fuzzy match scores from display
- Clean selection indicator with cyan arrow
- Type-ahead filtering working in real-time
- Added CommandCategory::Ics for ICS-specific commands

### Changed

**ICS User Experience**
- Standalone ICS mode now has comprehensive terminal detection
- Help system is context-aware (different content for ICS vs Chat mode)
- Status bar shows mode-specific action hints
- All keyboard shortcuts documented in help overlay

**Documentation**
- README updated with TUI wrapper mode section
- Complete keyboard shortcuts reference
- Pattern syntax documentation (#file, @symbol, ?hole)
- Quick Start section includes TUI examples
- Features section updated with TUI and hybrid highlighting

### Testing

- 13 TUI widget tests (all passing)
- 8 markdown highlighting tests (all passing)
- Clean builds on all configurations
- No regressions in existing functionality

---

## [1.0.0] - 2025-10-27

### Added

**Multi-Agent Orchestration**
- Complete 4-agent architecture (Orchestrator, Optimizer, Reviewer, Executor)
- PyO3 bindings for 10-20x performance improvement (2.25ms store, 0.88ms list, 1.61ms search)
- Agent coordination with zero-copy data passing and dependency-aware scheduling
- Context preservation at 75% threshold with automatic snapshots
- Work Plan Protocol with 4 phases (Prompt→Spec→Full Spec→Plan→Artifacts)

**Security & Secrets Management**
- Age-encrypted secrets storage (X25519 + ChaCha20-Poly1305)
- Three-tier key lookup: environment variable → age file → OS keychain
- Secure API key management with `mnemosyne secrets` commands
- Cross-platform keychain support (macOS, Windows, Linux)

**Automatic Memory Capture**
- Session-start hook: Auto-loads project context at session beginning
- Pre-compact hook: Preserves important context before conversation compaction
- Post-commit hook: Links git commits to architectural decisions
- Zero-friction memory capture with keyword-based filtering

**Core Memory System**
- LibSQL/Turso storage with native vector support
- Hybrid search combining FTS5 keyword search + graph traversal
- Project-aware namespace isolation (global/project/session)
- Importance decay with exponential recency (30-day half-life)
- Memory consolidation with LLM-guided merge/supersede decisions
- Graph traversal with recursive CTE for relationship discovery

**MCP Server Integration**
- 8 OODA-aligned tools via JSON-RPC over stdio
- Tools: recall, list, graph, context, remember, consolidate, update, delete
- Automatic LLM enrichment (Claude Haiku) for summaries, tags, classifications
- Semantic link generation between related memories

**Claude Code Integration**
- 6 slash commands: /memory-store, /memory-search, /memory-context, /memory-list, /memory-export, /memory-consolidate
- Skills integration with cc-polymath (354 comprehensive skills)
- 5 Mnemosyne-specific skills with +10% relevance bonus
- Progressive skill loading by Optimizer agent (max 7 skills, 30% context budget)

**Installation & Setup**
- Safe, non-destructive installation script with backup creation
- Smart MCP config merging (preserves existing servers)
- Comprehensive uninstallation with data preservation by default
- Support for project-level and global MCP configuration

### Changed

**Storage Migration**
- Migrated from SQLite to LibSQL for better performance and native vectors
- Optimized database schema with proper indexes
- Added migration system for schema evolution

**Security Improvements**
- Updated all scripts to use secure key management system
- Removed direct keychain access in favor of unified secrets management
- Environment variable priority over encrypted files

**Performance Optimizations**
- PyO3 bindings provide 10-20x speedup for Python orchestration
- Optimized hybrid search with weighted scoring
- Efficient graph traversal with depth limits

### Fixed

**Critical Fixes**
- Keychain storage silently failing on macOS (P0-001)
- Shared LLM service instance reduces keychain prompts
- Agent coordination test failures
- Async/await issues in storage operations

**Script Security**
- Test scripts now use secure key management
- No more direct keychain access bypassing encryption
- Cross-platform compatibility improvements

**Documentation**
- README updated with accurate test counts
- Installation instructions clarified
- MCP integration properly documented

### Documentation

- 15 comprehensive markdown files (6000+ lines total)
- Complete architecture documentation (ARCHITECTURE.md)
- Installation guide (INSTALL.md)
- Secrets management guide (SECRETS_MANAGEMENT.md)
- Multi-agent orchestration guide (ORCHESTRATION.md)
- Hooks testing guide (HOOKS_TESTING.md)
- MCP server API reference (MCP_SERVER.md)
- Complete roadmap with 10/10 phases (ROADMAP.md)
- Comprehensive audit report (AUDIT_REPORT.md)
- Implementation plans for v2.0 features (docs/v2/)

### Performance

| Metric | v1.0.0 | Target |
|--------|--------|--------|
| Retrieval latency (p95) | ~50ms | <200ms ✓ |
| Storage latency (p95) | ~300ms | <500ms ✓ |
| Memory usage (idle) | ~30MB | <100MB ✓ |
| Database size | ~800KB/1000 memories | ~1MB/1000 ✓ |
| PyO3 store operations | 2.25ms | <3ms ✓ |
| PyO3 list operations | 0.88ms | <1ms ✓ |
| PyO3 search operations | 1.61ms | <5ms ✓ |

### Testing

- 30+ unit tests (all passing)
- 8 integration tests (all passing)
- 5 LLM tests (optional, require API key)
- 9 Python orchestration tests (all passing)
- 3 E2E workflow tests
- PyO3 performance benchmarks

---

## [0.1.0] - 2025-10-20

### Added

- Initial development release
- Core memory storage and retrieval
- FTS5 keyword search
- Graph traversal
- Basic MCP server integration
- SQLite storage backend
- Namespace detection (git-aware)
- LLM enrichment with Claude Haiku
- CLI commands for memory operations

### Known Issues

- SQLite performance limitations (migrated to LibSQL in v1.0.0)
- Manual memory capture required (hooks added in v1.0.0)
- No multi-agent orchestration (added in v1.0.0)
- Basic secrets management (enhanced in v1.0.0)

---

## Future Releases

See [ROADMAP.md](ROADMAP.md) for planned features:

### v1.1 (Planned - 1 week)
- Configurable database path
- Dead code removal
- Hooks improvements
- Documentation cleanup

### v2.0 (Planned - 22 weeks)
- Vector similarity search with embeddings
- Background memory evolution (auto-consolidation)
- Advanced agent features (role-based views, prefetching)
- VSCode extension with memory browser
