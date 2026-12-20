# Audited engine fixes

These diffs patch `mnemosyne-memory` 3.15.1 itself. The engine's standalone
`mnemosyne mcp` process does not use the Hermes provider's P20 fallback.
The installers apply the diffs to the selected Hermes runtime after its engine
dependencies are installed. The dependency range remains
`mnemosyne-memory[embeddings]>=3.15.1,<3.16`; the overlay accepts only the
source hashes declared in its manifest, so an unreviewed version in that range
is refused until its patches have been audited.

| Patch | Behavior |
| --- | --- |
| `core-beam.py.patch` | Update, get, invalidate, and forget use the existing scope helpers with one runtime snapshot and matching binds. Global working rows are editable across sessions. Successful updates clear recall caches; FTS/vector refresh stays intact. Remember dedup remains session-local, with a comment explaining that boundary. Entity recall extracts capped candidate phrases instead of fuzzy-matching the raw query string, then unions per-candidate matches (raw query kept as the fallback when extraction yields nothing). Dense scores are calibrated cosines, and vector-only working rows are recall candidates; see the calibrated-vector section below. Vector coverage counts every working row, and the missing or orphaned vectors it exposes can be backfilled or swept. Visibility-scoped vector recall, the vec0 `k` ceiling, and the bounded recall attribution are described below.. FTS candidate terms of four or more characters use prefix matching so inflections and compounds reach the existing exact lexical reranker; shorter terms stay exact. Token eligibility and tokenization use bounded thread-safe caches (65,536 tokens and 4,096 texts) to avoid repeated regex/stopword work; cached token sequences are immutable tuples. Working-memory FTS uses the same `max(top_k * 3, 20)` candidate budget as episodic recall instead of a 50-row minimum. The working-score loop removes unused token splits and hoists query/constants that were previously rebuilt for every candidate. Lexical component separation uses one precompiled regex instead of repeated `re.split()` cache lookups. Cold query embedding runs in one daemon worker while FTS rows and lexical scores are computed; scores/rows are reused unless vector search expands the candidate set. Diagnostic recall-counter commits use WAL `synchronous=NORMAL` only for that transaction and restore the prior mode; content-write durability and caller-owned transactions are unchanged. The identifier, temporal-capture and correction-priority guards default on (explicit `0`/`false`/`no`/`off` opts out): identifier presence is boundary-aware so `copper12` is not answered by `copper120`, numeric dates and ordinary words (including hex-shaped endings) never abstain, and the guard also governs the optional fact supplement; an explicit correction publishes its normalized subject group and newest-first rank, gets a graded bonus and a deterministic within-group order that honours explicit historical wording. Recall orders score ties by row id, so the `top_k` cutoff returns the same tied rows whatever fetch order SQLite chooses. |
| `core-embeddings.py.patch` | Default local embedding intra-op threads are capped at the lesser of CPU count and four, preventing container over-subscription while retaining smaller-host defaults. `MNEMOSYNE_EMBEDDING_THREADS` still overrides the value. |
| `core-config.py.patch` | `config.yaml` is written and read as UTF-8 on every platform. The seed header contains an em dash; written through the locale encoding on Windows it landed as a cp1252 byte that the UTF-8 readers (this module and the Hermes provider) then refused to decode. A file an older release wrote in the locale encoding is still read once through that encoding, so an upgrade keeps its values. |
| `core-entities.py.patch` | Entity fuzzy-match keeps its exact match set with a content-aware pre-filter and a threshold-bounded banded Levenshtein: substring containment selects the loose prefix bound, other pairs are capped at length-ratio (disjoint alphabets score 0), and the surviving matrix aborts outside a Ukkonen band of ±max_dist. Long queries no longer fan out to hundreds of full Python matrices per recall. |
| `core-memory.py.patch` | The wrapper reports BEAM update success. BEAM authorizes the mutation; an existing legacy mirror is updated through the same connection and deferred transaction. Missing legacy rows do not turn a successful BEAM edit into `not_found`; denied IDs and rolled-back edits emit no wrapper update event. |
| `mcp_tools.py.patch` | An update with no fields returns a validation error before constructing a memory instance. `tools/list` returns only the 28 MCP-callable tools; the 8 provider-exclusive tools are no longer advertised. Dispatch is unchanged. |
| `core-llm-conflict-detector.py.patch` | Optional consolidation lock coordination yields during conflict-model calls and retains protection for cost logging. |
| `core-polyphonic-recall.py.patch` | The polyphonic vector voice scores with the shared calibrated distance-to-cosine helper, maps cosine onto [0, 1] like its numpy fallback, and reports `cosine_similarity` in its metadata. |
| `core-recall-diagnostics.py.patch` | The explain trace tolerates `dense_score: null` when no vector candidate scored a row, and carries the cross-tier dedup decisions in `dedup_decisions`. |
| `diagnose.py.patch` | Provider diagnostics accept an explicit store and profile log directory instead of deriving another database from the environment. They report working-memory rows with no vector at all, vectors whose memory row is gone, and episodic rows missing from `vec_episodes`, and fail `embedding_model_match` when most stored vectors came from a model other than the active one. |
| `dr-recovery.py.patch` | Backup/restore gzips the raw SQLite page image from `sqlite3.backup()` instead of an `iterdump()` SQL-text dump, so vec0 shadow tables survive the round trip. Restore sniffs the payload and still accepts legacy SQL-text dumps. The pre-restore emergency copy also uses `sqlite3.backup()`, so uncheckpointed WAL frames survive it. Return shapes, filenames, and the metadata sidecar are unchanged. |

### Vector bounds in `core-beam.py.patch`

`vec0` applies `k` at the index level and only then joins, so a
visibility-scoped working-memory vector query used to take k-of-the-whole
store and discard the rows the caller cannot see. `_wm_vec_search_sqlite`
resolves the visible rowids first (one indexed read, capped at 900) and hands
`vec0` a bounded `rowid IN (...)` set with `k = min(k, visible)`, so `k` means
"k of the visible rows". Two measured details keep that true:

- `vec0` treats `rowid IN (...)` as a pre-filter only when the set has two or
  more bound values. A single bound rowid takes the equality path, where `k`
  applies first and the filter then drops the only candidate, so a one-row set
  is bound twice. Do not "simplify" that away: the query returns nothing for a
  session that holds exactly one visible row.
- The 900-rowid cap stays below the oldest supported `MAX_VARIABLE_NUMBER`
  (999) as well as `vec0`'s `k` ceiling (4096). Above the cap the previous
  k-before-filter path applies unchanged.

`idx_wm_scope_global` is a **partial** index, `working_memory(scope) WHERE
scope = 'global'`, so the session/global visibility predicate can plan as a
`MULTI-INDEX OR`. Without it the visible-rowid resolve scanned the whole store:
45.18 ms against 0.01 ms isolated at 100,612 rows, and over six alternating
rounds recall p50 91.1 -> 26.4 ms and prefetch p50 89.1 -> 26.9 ms.

It must stay partial. A plain index on `scope` also enables the `MULTI-INDEX OR`
but becomes a better candidate than `idx_wm_session` for every session-scoped
query: the recent-session continuity read went from a 0.22 ms session seek to a
28.8 ms scan of every session row, which silently consumed most of the resolve
win (prefetch p50 improved only 2.7% instead of 69.9%). Partial, the index
serves the global disjunct and leaves session reads on the session index.

The index must be created **after** the v2.2 `scope` migration; next to the
other early index statements it raises `no such column: scope` on a pre-migration
store.

An explicit `k` above 4096 is clamped with a warning in both the working and
episodic searches. Unclamped, `mnemosyne_recall` with `limit >= 1366` raised
`OperationalError` straight out of the tool (`k = limit * 3` versus the 4096
ceiling); a large internal `top_k` lost the whole vector voice silently.

`_fts_query_terms` drops the terms the product stamps on a stored turn rather
than the user's target (`user`, `assistant`) and `only` joined the existing
function-word set. A working-memory FTS match on any one of them selects the
whole store, and the OR ranker then scores every row: on 100,612 rows `"user"`
matched 100,092 and one recall query took 480 ms against 1 ms without it. Over
50 real queries the term cost fell from 2,734 ms to 643 ms (p90 257 -> 6.6 ms),
and at the same store size the paired medians moved recall p50 -12.6% and
prefetch p50 -9.8% with `recall_at_5` 0.68, `precision_at_5` 0.500 and
`prefetch_recall` 0.56 unchanged. The filter lives in `_fts_query_terms`, not in
`_FACT_MATCH_STOPWORDS`, so lexical precision gates keep the original wording.

The recall-counter attribution commit runs under `PRAGMA synchronous=NORMAL`
scoped to that commit, then restores the previous mode; a caller transaction
keeps its own durability setting. Attribution still persists. Measured on the
session-scoped instrument (50 threads, 3 repeats): dev `prefetch_recall` 0.56
and holdout 0.52 unchanged, holdout `recall_at_5` 0.66 -> 0.68, `precision_at_5`
0.380 -> 0.464, prefetch p50 33.48 -> 23.42 ms. At 100,612 rows the scoped
candidate search costs ~7 ms of median prefetch latency and returns
`precision_at_5` 0.424 -> 0.500.

`_working_memory_id_index` resolves the unique index on `working_memory(id)`
from the schema (`PRAGMA index_list` + `index_info`) and adds `INDEXED BY` to
both candidate fetches (`WHERE id IN (...) AND {wm_where}`). It never names
`sqlite_autoindex_working_memory_1` literally: another `UNIQUE` column declared
before the primary key shifts that name to the wrong index. A partial index is
skipped, a missing index runs the query unhinted, and an `OperationalError`
from the hint falls back to the unhinted SQL. Measured on the 5-session x
10,000-row fixture at the default cap (60 ids, 60 iterations, p50): default
scope 37.5 -> 0.24 ms, channel 14.2 -> 0.12 ms, author 38.5 -> 0.24 ms;
cross-session already probed the primary key (0.27 -> 0.27 ms). The row
multiset was identical in every shape. Raw fetch order still differs, so tests
compare multisets; the ranked result is deterministic because score ties are
broken by row id. The identity read (`_identity_fichas`) is
deliberately not hinted: `+session_id` regresses once other sessions hold many
identity rows.
### Real-conversation calibration (2026-11-26)

A private, read-only snapshot of 100 real local T3 conversations supplied 50
development and 50 holdout turns. Each query was the last substantive user
message with earlier context; up to eight immediately preceding messages were
stored with their source timestamps. The query and later messages were excluded.
Every measurement used a fresh store copy with zeroed recall counters, and the
query-embedding cache was cleared before each sample. No transcript text or
source database is committed. These are intrinsic same-conversation labels, not
independent semantic judgments.

On the 50-turn development split, scoping WAL `synchronous=NORMAL` to
diagnostic recall-counter commits reduced paired cold explicit-recall p50 from
**54.9 ms to 40.9 ms** versus the pre-change branch, with identical relevance.
Against untouched `main`, the final branch reduced p50 from **115.8 ms to 40.9 ms**
in a low-load run and recall@5 from **0.40 to 0.44**. A repeat under three
unrelated CPU-saturated test shards measured 88.2 ms before this commit change,
so latency is host-load dependent. nDCG@5 rose from 0.3383 to 0.3564, precision@5
from 0.116 to 0.124, and prefetch recall from 0.24 to 0.26. On holdout, the
commit change reduced p50 from 42.7 ms to 31.4 ms with identical relevance.
A precompiled lexical separator regex provided a further paired dev p50
reduction from 40.7 ms to 39.2 ms and holdout p50 from 30.9 ms to 29.8 ms,
with identical relevance; one holdout run had a noisier/worse p99 tail.
Overlapping cold query embedding with FTS retrieval and lexical scoring reduced
paired dev p50 from 39.4 ms to 34.4 ms and holdout p50 from 30.2 ms to 27.8 ms,
with identical relevance. The worker is daemonized, joined before vector use,
and re-raises control exceptions in the caller.
Retained ranking changes left holdout recall unchanged; proposed dense-inference
and vector-budget changes that lost holdout recall were reverted. Public
PrecisionMemBench remains 43/43.
Cache retention is entry-bounded; normal recall rows are truncated before
scoring, while unusually long query keys remain a memory/latency trade-off.

P31 removes import-time default database initialization from `core.memory`.
Each real constructor (including the standalone default-memory helper) still
initializes its selected database. Both `Mnemosyne` and `BeamMemory` accept
`seed_config=False`, used by the Hermes provider and CLI so construction cannot
seed the process-global config. Standalone engine callers retain config seeding
by default. The provider opens its resolved bank directly through `BeamMemory`.
`doctor --no-fix` avoids constructors and diagnostic-log writes entirely.
Fresh-process tests in `tests/test_provider_profiles.py` exercise the real
constructors with two profiles, with and without a data-directory override,
and assert that no default DB or config is created.

The BEAM diff also adds backward-compatible `sleep(..., db_lock=None)` for P22.
The provider passes its foreground RLock: sleep holds it over SQLite operations
and releases it only around model and embedding computations. Tier degradation
computes summaries/vectors before opening its savepoint, then conditionally
updates the unchanged row and preserves atomic content/vector rollback.
Consolidation checks its source contents and claim markers after slow work;
concurrently edited sources are requeued instead of producing stale summaries.
Conflict validation rechecks both source contents before invalidation, and
worker proposal writes reject stale vectors and enrichment after an intervening
edit or deletion during embedding.
Existing callers that omit `db_lock` continue to work. See
[`tests/test_provider_consolidation.py`](../../tests/test_provider_consolidation.py).

The runtime cross-session toggle now applies consistently to these ID tools
and provider update/validation. With it disabled, another session's private
rows remain inaccessible. With it enabled, private rows across sessions become
readable and mutable. Bank/database isolation remains intact. Cross-session
recall is therefore also an explicit authorization choice for ID operations.

P35 makes `config.yaml` UTF-8 at the write sites in `core/config.py`. The file
was always read as UTF-8 (`_warn_legacy_provider_defaults`, and the Hermes
provider's `configuration._mapping`), but the seed comment and `config set`
went through the locale encoding. On Windows that is cp1252, so the em dash in
the seed header became byte `0x97` and every UTF-8 reader failed with
`UnicodeDecodeError` -- the provider could not read its own profile config.
`_read_config_text` decodes UTF-8 first and falls back to the locale encoding,
so a store written by an older release still loads.

## Apply and verify

### Capture and abstention guards (on by default; explicit opt-out)

Three guards ship in `core-beam.py.patch`. Each is gated by its own environment
variable and is **on unless explicitly disabled**: `0`, `false`, `no` or `off`
(case-insensitive, whitespace-stripped) opts out; unset, empty or unrecognized
values keep the guard on. This matches `_env_disabled` used by the other
default-on guards below. They exist because the scorecard's per-candidate score
dumps showed two failure modes with a common cause: a fact's *identity* and its
*validity window* were never modelled, so a query naming an entity the store had
never seen returned topical neighbours, and a fact stated "until 2025-06-01"
stayed current forever.

| Variable | Effect |
| --- | --- |
| (always on) | Every listed persistent text ingest redacts recognized credential formats and contiguous 32+ character high-entropy token strings: `BeamMemory.remember()` (content and, recursively, metadata string values), `remember_batch()`, `update_working()` (which also covers batch updates), `scratchpad_write()`, the `Mnemosyne` wrapper's legacy mirror/embedding copies and its `MEMORY_UPDATED` event, and the MCP canonical body. Separators such as `_` and `-` split generic entropy candidates, so structured run and tenant identifiers remain readable. A metadata string that is a single token is structured identity data (an opaque platform id or a label), so the entropy heuristic applies only to metadata free text -- a value containing whitespace. Known provider token formats and labeled credentials still match their dedicated rules under any key, so a field name never exempts a credential. `_capture_has_credential()` exposes the same recognizable-credential decision for structural fields that must refuse a write instead of collapsing two identifiers onto one redacted value. Metadata keys and non-string values are preserved, and the write remains useful because surrounding prose is retained. A labeled assignment is redacted through the whole value, quoted or not, and URL userinfo is recognized for every scheme and an empty user name; overlapping matches are merged before replacement. `working_memory.source` and the audit log's source metadata take the same policy. This is a storage safety invariant, not a recall option; the Hermes provider applies the same policy at its own write boundaries (P80/P81). |
| `MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS` | Return no rows when the query names an identifier that appears in no candidate row. An unknown subject cannot be answered from the store; the nearest topical rows are off-subject by construction. Identifier shape is narrow: a token needs a digit and a letter, or a lowercase word plus a four-letter hexadecimal suffix that is not an ordinary English ending (`replaced`, `embedded`, `proceeded`, `interface`, `barricade` are ignored). Presence is boundary-aware, so a query naming `copper12` is not answered by a row that mentions `copper120`; `copper12-01` and `srv_copper12` still count as present. Bare years and numeric dates (`2031`, `2031-06-01`) carry no letter and never abstain. Runs after every supplementary source, and the optional `MNEMOSYNE_FACT_RECALL_ENABLED` supplement is skipped when the guard abstains, because it re-emits the rows it derived from. **Measured on 12,559 held-out probes with the earlier shape rule: 2,851/2,851 → 0/2,851 fabricated queries returning rows at zero answerable-recall cost.** |
| `MNEMOSYNE_CAPTURE_TEMPORAL` (supplement) | Also applies the currency check to the MEMORIA fact supplement and its re-emitted source rows, which were the one recall path with no `valid_until`/`superseded_by` filter. **Measured: 301/289 → 0 expired facts served as current** at zero answerable-recall cost. |
| `MNEMOSYNE_CAPTURE_TEMPORAL` | When an utterance states its own end date ("until 2025-06-01", "valid through …", "expires on …"), record it as `valid_until` so the row actually expires. Only explicitly written dates are used, and an explicit `valid_until` argument always wins over the text. Plain prose with dates but no end-date phrase sets nothing and no stored row is rewritten. |
| `MNEMOSYNE_RECALL_CORRECTION_PRIORITY` | Ranks explicit corrections ("Correction: …", "Actually, …", "Update: …") of one subject newest first. A correction gets a bounded bonus graded by newest-first rank within its subject group (0.05 for the newest, 0.01 less for each older one, floor 0.01), and a candidate pass orders the group's rows newest first inside the slots they already occupy. The subject key is exact: any leading bracketed speaker label (`[USER]`, `[ASSISTANT]`) and the correction marker are stripped, then the words before the first copula or delimiter, lowercased and stripped of punctuation. Speaker labels are stripped so a provider-captured base statement (`[USER] The x is old`) joins the same group as its correction (`[USER] Correction: the x is new`). No fuzzy grouping. Wording that asks for the earlier value (`before`, `previously`, `originally`, `used to`, …) disables the bonus and the reorder, so history stays retrievable in its own order. In `BeamMemory.recall()`, the opt-in score floor keeps the newest correction while another member of its group survives, and the fact-recall merge re-applies group order after its re-sort. Nothing is retained from silence; the earlier row stays in the store and both stay retrievable. |

Recall result rows carry `correction_group` and `correction_rank` (`0` is the
newest correction, `null` for the same-subject statement it replaces) while the
guard is on. The Hermes provider's P78 uses them to keep that order through its
prefetch re-sort and dedup; P76 applies the same currency filter to the identity
block, and P77 reuses this patch's identifier matcher for the recent-session
fallback.

These are measured by `bench/scorecard/` (see its README). The scorecard reports
their effect as paired differences with bootstrap CIs on a held-out split; a
flag that does not move its own metric is not kept. Measurement arms pin every
flag explicitly, so the scorecard baselines keep measuring the unguarded
behavior.

### Sleep and degradation guards (on by default)

Three protection guards ship in `core-beam.py.patch` and are **on by default**
since 3.1.0. Each uses the engine's `_env_disabled` toggle: only an explicit
`0`/`false`/`no`/`off` (case-insensitive, whitespace-stripped) disables it;
unset, empty, or unrecognized values keep the guard on. The defaults changed
after the staged scorecard runs recorded in `bench/scorecard/README.md`: the
guarded arms matched no-sleep backward transfer, and demotion's only paired
changes were miss→hit. Measurement arms pin every flag explicitly, so the
scorecard baselines keep measuring the unguarded behavior.

### Consolidation coverage guard (on by default)

`MNEMOSYNE_SLEEP_VERIFY` checks a sleep summary against its sources before marking it verified. For keyless fallback summaries it requires exact source preservation in order (after whitespace and case normalization). For LLM-generated summaries (`llm_used: true`) it allows prose paraphrasing while still requiring every source's key tokens (entities, numbers, versions, identifiers), lowercase content substance for tokenless rows, structured names/aliases, validity dates, uniform visibility scopes, negation polarity parity, and zero fabricated numbers. Mixed-scope summaries stay session-scoped. This is a deterministic text and metadata check, not proof that a model's output is true.

On failure, sleep makes one bounded retry using at most two smaller groups when a model is available. If the retry still fails, sleep records the summary with `verified: false`; it does not feed that row into graph ingestion or model refresh. Recall filters incomplete summaries and the context path retains their source rows. Incomplete rows remain in the database and can be seen through direct inspection or export. Coverage failures are counted in the consolidation log without recording source content. No source demotion is enabled by this flag.

Set `MNEMOSYNE_SLEEP_VERIFY=0` to stop checking new summaries. The current patch continues to honor the metadata on summaries checked earlier. Restoring an older engine patch does not honor that marker and can expose an incomplete summary again; preserve a backup and assess those rows before any downgrade. The guard creates no new table, but it adds metadata to new episodic rows. After a patch upgrade, restart the gateway and MCP processes. Test on a scratch store before changing a live gateway. A summary marked verified only passed this conservative check; it has not received semantic or human review.

### Source demotion after verified consolidation (on by default)

`MNEMOSYNE_SLEEP_DEMOTE_SOURCES` lowers the recall weight of a working row whose content was consolidated into a summary that passed the `MNEMOSYNE_SLEEP_VERIFY` coverage check. The row's `importance` is capped at 0.25 (an idempotent one-way `MIN(importance, 0.25)`; rows already at or below the cap are untouched). Rows are never deleted and stay retrievable, and `mnemosyne_forget` remains the only deletion path. Groups whose summary failed the coverage check, and stores running with `MNEMOSYNE_SLEEP_VERIFY` explicitly disabled, are never demoted, so the flag alone cannot silently demote an unverified summary. Demotion counts appear in `consolidation_log.summary_preview` as `demoted=N` and in the `demoted_rows` field of the sleep report; no content is recorded. Reversing a demotion requires restoring `importance` by hand. Set `MNEMOSYNE_SLEEP_DEMOTE_SOURCES=0` to opt out of demotion; coverage verification and its metadata are unaffected.

### Calibrated vector scores and cross-tier dedup

The three diffs share one helper, `beam._vec_distance_to_cosine(distance,
vec_type, dim)`. It inverts the scale sqlite-vec used at insert time and clamps
the result to [-1, 1], so a distance from an `int8`, `bit` or `float32` table
becomes a comparable cosine estimate.

Working and episodic memory (#65, #66): a row whose calibrated cosine meets
the configurable vector admission threshold (`MNEMOSYNE_VEC_ADMISSION_THRESHOLD`,
default `0.80`) is a recall candidate even with zero lexical overlap, and on
working memory the configured `vec_weight` blends that similarity instead of a
hardcoded 0.80/0.20 split.
Episodic scoring clamps negative cosines at `0.0` in `base_score` while
preserving the signed calibrated cosine in `dense_score`.
Rows that entered recall without a vector candidate report
`"dense_score": null`; `0.0` now always means a measured orthogonal match, so
tools that read `dense_score` must treat a missing value as "not computed".

Episodic (#66): `dense_score` is that cosine, not a min-max ratio over the
current candidate set. It no longer changes with `top_k`, the best candidate
no longer reports 1.0, and working and episodic scores are directly
comparable. The `memory_embeddings` fallback reports `1 - cos`, so both
backends agree.

Polyphonic (#65): the vector voice uses the same helper and maps cosine onto
[0, 1] exactly like its numpy fallback, so its score no longer depends on the
quantization type and never collapses to zero for a negative cosine. The old
per-type formulas (`1 - d/2` for int8, `1 - d/dim` for bit, `1/(1+d)` for
float32) disagreed with each other and with the fallback.

Cross-tier dedup (#68): a summary stands in for a covered working row only
when it is a verified summary (`sleep_coverage_version: 1` and
`verified: true`), not a `[pending-ingest]` bundle, covers at most one working
row, is not an exact source hit, and outscores that row by more than 0.05.
Every other summary keeps both itself and its covered rows, so a legacy,
unverified or multi-fact consolidation bundle never hides the canonical
working fact. `explain` reports each decision in `explain.dedup_decisions`; a
dropped working row appears as
`{"dropped_wm_id": ..., "kept_ep_id": ..., "reason": ...}`.
`MNEMOSYNE_CROSS_TIER_DEDUP=0` still disables the dedup itself. Incomplete
summaries are filtered before that toggle, so disabling dedup cannot expose an
unverified summary in place of its source.

Quantization limits the accuracy of these scores. The `int8` path reproduces
the float cosine to about 0.03 for structured vectors, but for dense
embedding vectors the rounded values shrink the stored norm and the estimate
reads up to about 0.07 high. The `bit` path is coarser still: sign bits carry
far less signal, and its linear map is exact only at cosine 1, 0 and -1. Use
the scores for ranking within a tier, not as calibrated probabilities.

### Vector store coverage, backfill and orphan safety (#65, #67)

`beam.vec_working_coverage()` counts every `working_memory` row as its
denominator. A row with no vector at all is therefore a reported gap
(`unembedded`, equal to `unbackfillable`), not a smaller denominator:
`status` is `partial` whenever a working row has no vector or a source vector
has no `vec_working` mirror, so it can no longer read `complete` while rows are
missing. It also counts episodic coverage (`vec_episodes` rows missing from
`episodic_memory` and the reverse) and `memory_embeddings` rows whose memory
row is gone.

`beam.backfill_missing_embeddings(conn=..., db_path=..., batch_size=...,
dry_run=..., include_mismatched_model=..., db_lock=...)` embeds the working and
episodic rows that have no vector, then mirrors existing `memory_embeddings`
rows into `vec_working`. It never rewrites `content`, verifies each row still
holds the same text before writing its vector, commits per batch so an
interrupted run resumes, holds `db_lock` only around SQLite work, and raises
instead of creating a database that does not exist. `dry_run` reports the plan
without loading the model.

`beam.sweep_orphan_vectors()` deletes only rows with no owner in `vec_working`,
`vec_episodes` and `memory_embeddings`, in one transaction, idempotently.
`_trim_working_memory()` deletes the vector, annotation and embedding rows of
the rows it trims in the same transaction instead of leaving them behind.
Every `working_memory` insert (`remember`, `remember_batch`,
`import_from_dict`) clears any `vec_working` row at its assigned rowid first,
because SQLite re-issues a deleted highest rowid: without that delete, a new
row could inherit the previous row's vector when its own embedding is skipped
or fails.

### Episodic degradation preservation guard (on by default)

`MNEMOSYNE_DEGRADE_VERIFY` applies a key-token check to each tier-1→2 and tier-2→3 degradation step before the engine rewrites an episodic row in place. A key token is any run of letters and digits that contains a digit or a capital letter (identifiers, numbers, versions, names). After the tier's compression (LLM or keyless truncation), every key token of the stored content must still appear in the compressed text. A step that drops one is cancelled: it is counted in the `coverage_rejected` field of the degradation report (or `coverage_guard: not_evaluated` under `dry_run`), and the row stays at its current tier with its recall weight unchanged. Lowercase prose is not checked, so truncation that drops only prose is allowed. The check does not split groups, retry, or write new rows. It is a deterministic text check, not proof that compression preserved meaning, and it cannot recover content already lost by earlier transitions. Set `MNEMOSYNE_DEGRADE_VERIFY=0` to restore the unguarded in-place rewrite behavior.

`MNEMOSYNE_DEGRADE_ADDITIVE=1` (option A, opt-in) changes what a degradation step writes. The original row keeps its content, tier and recall weight. A step with changed content inserts one copy at the next tier. The copy has the compressed text, the original's `created_at`, source, scope and other columns, and `metadata_json` with `degraded_from` (the original's id) and `degradation_tier`. The original gets `degraded_at`, and the copy starts with `degraded_at` NULL, so the copy can degrade again. A step that changes nothing only marks the original. The guard above applies to these steps: a rejected step writes nothing and leaves the parent unmarked. This is a persisted-data change: it adds rows and does not rewrite or remove any. Storage grows by up to one row per tier per original. Recall collapses a copy into its parent when both are returned (`_collapse_degraded_lineage`), so each lineage contributes its topmost surviving row. The plan asked for the original's weight to be lowered. It is not, because an equal-weight copy would tie with it, so the original keeps full weight. Back up the store before enabling the flag. Rows that were degraded in place earlier are not affected.

Unset the flag to keep the existing in-place rewrite behavior. The flag is independent of `MNEMOSYNE_SLEEP_VERIFY`. Restoring an older engine patch silently re-enables unguarded rewrites; preserve a backup before any downgrade. Neither guard enables source demotion.

### Recall precision cutoff

`MNEMOSYNE_RECALL_SCORE_FLOOR` enables an optional relative score cutoff.
For example, `0.6` keeps candidates whose score is at least 60% of the highest
candidate score. The cutoff preserves the order of surviving candidates and
can retain several answers. It runs before the linear and polyphonic return
limits and recall counters, and also filters fact supplements and enhanced
recall output. Engine and provider cache keys include the setting.

Unset or `0` preserves the existing recall behavior. Values must be finite
numbers between `0` and `1`. Invalid values produce a warning and preserve the
existing behavior. A value of `1` retains tied highest scores. Scores are
hybrid ranking signals, not probabilities. The example `0.6` is not a
recommended production threshold.

After applying the patches, set the variable in the environment of the
`mnemosyne mcp` process or Hermes gateway and restart that process. The setting
does not apply to `mnemosyne-lite`. Test candidate thresholds against the full
PrecisionMemBench suite before selecting a deployment default. The replay
tool and measurement limits are documented in
[`bench/PRECISION_RECALL_RESULTS.md`](../../bench/PRECISION_RECALL_RESULTS.md).

The regression lanes use temporary stores and cover cross-topic lexical
neighbors, rambling queries, multiple required answers, working and episodic
tiers, session visibility, cache refresh and returned-row recall accounting.
Domain labels such as `domain:writing` are not the engine's `session`/`global`
scope. The cutoff does not enforce domain isolation. See the
[scope analysis](../../bench/PRECISION_SCOPE_ANALYSIS.md).

Use the Python executable from the engine's venv, from the repository root:

```bash
python scripts/apply_engine_patches.py --dry-run
python scripts/apply_engine_patches.py
MNEMOSYNE_REQUIRE_ENGINE=1 python tests/test_provider_engine_contract.py
python tests/test_engine_patches.py
python tests/test_engine_vector_scoring_and_dedup.py
python tests/test_engine_vector_coverage.py
```

The applier reads distribution metadata without importing engine modules or
opening databases. `manifest.json` records original, patched, and patch SHA-256
digests. All targets and existing backups are checked before any source write.
Unknown engine revisions or local source edits are refused; a newer version
within the dependency range still needs its diffs and digests audited here.
Application is idempotent. Verified originals are retained beside each source
with the suffix `.mnemosyne-hermes-original`; source replacements are atomic,
and an ordinary replacement failure rolls back previously replaced files.

For a new patch revision, only explicitly recorded `previous_patched_sha256`
digests can upgrade in place, and only with the hash-verified original backup.
The updated full diff applies to that original; unknown local revisions remain
refused before any source write. Re-run the installer to upgrade an existing
audited installation, then restart the gateway and engine MCP processes.

**Regenerating the diff must not drop a hunk.** The `core-beam.py` revision in
`114bd8f` was rebuilt from a regenerated diff and silently lost the
`_minimum_recall_relevance` hunk that `ec8e8da` had added, which re-broke the
multi-term recall regression and left `main` red for two weeks. The digest
checks cannot catch this on their own: a dropped hunk still produces a
self-consistent source/patch pair. `tests/test_engine_recall_scope.py` is the
behavioural gate that would have caught it; `./test-all.sh` runs it on the same
lane as the patch audit. `tests/test_engine_vector_coverage.py` is
the same gate for the vector-store hunks: it reconstructs the audited originals,
applies these diffs, and asserts coverage, backfill, orphan, trim and rowid-reuse
behaviour against a real engine.

To restore the audited originals:

```bash
python scripts/apply_engine_patches.py --restore
```

Restart the gateway and any engine MCP processes after applying or restoring.
Already-imported modules retain their previous code until process restart.
An engine reinstall can replace the patched files; rerun the applier or installer
afterwards. Uninstalling only the provider retains these engine fixes; restore
explicitly if the retained engine should return to upstream behavior.

`hermes mnemosyne doctor` re-verifies the runtime side of this contract: it
prints the resolved engine file and hashes the engine sources this interpreter
imports against `manifest.json` (skipped, informationally, when no manifest sits
beside a copied provider). A `.rej` file beside an engine target means a manual
`patch(1)` attempt left rejects; the digest comparison in doctor — not the
debris' presence — is what gates the check. If doctor reports a mismatch, run
`hermes mnemosyne doctor` without `--no-fix`: when the engine still matches the
installed distribution, it re-applies the audited patches in place through
`scripts/apply_engine_patches.py` (keeping the `.mnemosyne-hermes-original`
backups), re-checks the files before exit, and prints the restart step. When
the resolved engine is not the installed distribution — a separate venv, a
shadowing copy — the repair refuses to write, and the fix is
`./install.sh --python <this interpreter>` instead. Restart the gateway after
either path.

The strict CI lane applies the patches and exercises real BEAM, MCP, and provider
handlers against temporary stores. The weekly newest-engine lane also applies
the audited patches before testing the provider contract. It reports setup,
patch-audit, and contract failures, including refusal of an unknown upstream
source revision. A new release needs a source audit to determine which fixes
it incorporates before updating or retiring the patches. No live remote gateway
verification is implied.

## Upstream and retirement

Source: `mnemosyne-memory` 3.15.1, MIT, Abdias J / AxDSan. The reviewable unified
diffs are suitable for applying to that upstream source revision; submission
and upstream merge are separate from applying them locally.

Remove a diff once an audited upstream release supplies its behavior and passes
the regression lane. P20 still supplies episodic editing and no-field validation
through the provider, so a working-row visibility fix alone does not retire all
of P20. P21 remains responsible for provider validation visibility. Do not widen
the engine pin without repeating `../hermes-provider/CONTRACT_AUDIT.md`.
