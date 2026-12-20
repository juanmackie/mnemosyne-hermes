# mnemosyne-hermes

[![Release](https://img.shields.io/github/v/release/juanmackie/mnemosyne-hermes)](https://github.com/juanmackie/mnemosyne-hermes/releases)
[![Python CI](https://github.com/juanmackie/mnemosyne-hermes/actions/workflows/python-ci.yml/badge.svg)](https://github.com/juanmackie/mnemosyne-hermes/actions/workflows/python-ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Current Version**: 3.1.0

A Hermes memory-provider distribution: the Hermes provider this repo owns, plus
a small standalone SQLite store that ships alongside it.

Two things ship here, and they are deliberately separate:

| | What it is | Who installs it |
| --- | --- | --- |
| **The provider** — `integrations/hermes-provider/` | A vendored, engine-backed Hermes memory provider. Provider id `mnemosyne`. | `./install.sh` or `install.ps1` |
| **The lite surface** — `src/mnemosyne_lite/` | A standalone SQLite keyword store with a CLI (`mnemosyne-lite`) and an MCP stdio server. **Not** a Hermes provider. | `pip install -e .` |

The provider is the product. The lite surface is a small, keyless store you can
run without Hermes at all — useful for testing, scripts and MCP clients that are
not Hermes.

This repository is **not** [rand/mnemosyne](https://github.com/rand/mnemosyne).
The Rust product that used to live here is retired; `docs/archive/` and git
history keep it.

## Quick start: hand this to your agent

Copy this block and give it to the agent that runs your Hermes. It installs the
provider, verifies it, and sets up a daily update check.

```text
Set up the Mnemosyne memory system on this Hermes agent, then keep it updated.

1. Clone https://github.com/juanmackie/mnemosyne-hermes.git to ~/mnemosyne-hermes
   (if it is already there, run `git pull --ff-only` in it).
2. Read ~/mnemosyne-hermes/docs/AGENT_SETUP.md and follow it step by step. In
   short: `./install.sh --dry-run`, show me the plan, then `./install.sh --yes`.
   One command installs the provider, the MCP wrapper, runs doctor, and
   registers the scheduled jobs (maintenance, update check and doctor check).
   On native Windows use `.\install.ps1 -DryRun`, then `.\install.ps1 -Yes`.
3. Verify: `hermes mnemosyne doctor --no-fix` must exit 0 and
   `hermes memory status` must show mnemosyne active. Never delete or
   re-initialize an existing memory database.
4. Confirm the scheduled jobs: `scripts/maintenance/install-crons.sh --list`
   must show every job present, including `mnemosyne-sweep-orphans`,
   `mnemosyne-update-check` and `mnemosyne-doctor-check`. If any is
   MISSING, run `scripts/maintenance/install-crons.sh` to repair it.
5. Do NOT auto-apply updates unless I tell you to. The daily update check
   notifies; applying is a separate, explicit step.
6. Finish with a checklist: step, pass/fail, one line of evidence. If a step
   fails twice, stop and show me the exact output.

No API key is needed. If any step asks for one, stop and tell me.
```

## What you need

- A Hermes install and its virtualenv. No particular Hermes version is required.
- [`uv`](https://docs.astral.sh/uv/) — it works in pip-less and root-owned
  venvs, which is how some Docker Hermes installs ship.
- Python 3.11+ for the lite surface.

No cloud API key is required, for either half. Memory works keyless: the
provider is engine-backed keyword/vector search, and the lite store is plain
SQLite. Optional LLM work inside the engine goes through the model Hermes is
already configured with — this repo never asks for a second provider key.

## Quickstart — the provider

```bash
git clone https://github.com/juanmackie/mnemosyne-hermes.git
cd mnemosyne-hermes
./install.sh --dry-run     # prints the resolved venv, DB path and plugin target
./install.sh               # provider + pinned engine, into the Hermes venv
```

The installer admits the vendored provider's pinned engine dependencies,
installs `$HERMES_HOME/plugins/mnemosyne` as a symlink (or verified copy when
symlinks are unavailable), sets
`memory.provider: mnemosyne` via `hermes config set`, and verifies that exactly
one provider registers. It then runs `hermes mnemosyne doctor --no-fix` before
the install is committed (a doctor failure rolls back), installs the MCP
wrapper next to the `mnemosyne` console script, and registers the
scheduled jobs (maintenance, update check and doctor check) — pass `--no-crons` to skip
the jobs, and set `MNEMOSYNE_MCP_WRAPPER_DIR` when the MCP server runs from a
separate venv than the Hermes one. Use `./install.sh --copy` to force copy mode; its
format-v1 `PROVENANCE.json` hashes the complete package inventory (excluding
runtime bytecode caches). `doctor` rejects drift, and install/uninstall refuse
to overwrite or remove an unverified directory; re-run the installer after
editing a copy. The installer never creates or opens the memory database — the
resolved DB path is printed up front so you can check it first.

The installer prefers the Hermes CLI in the selected virtualenv and verifies
`memory.provider` before reporting success. If an existing config cannot be
updated because Hermes is unavailable, it stops before installing packages;
pass the correct `--venv` or put Hermes on `PATH`.

Native Windows can use `.\install.ps1 -DryRun` followed by
`.\install.ps1 -Yes`; pass `-Venv` or `-Python` when discovery needs an explicit
path. It installs a verified copy. On newer Hermes installations both
installers respect Hermes PM ownership and admit declared dependencies through
`hermes pm install`.

Installer verification checks the provider Hermes actually selects. A bundled
same-name provider that prevents loading the deployed snapshot causes a clear
refusal; direct module registration alone is insufficient proof of activation.

Automatic context now has an 8,000-character aggregate ceiling and excludes
raw tool/delegation captures by default. Prompt instructions match the exposed
tools, and native memory corrections retire owned mirrors. Exact-query caching
is opt-in. See the [configuration reference](docs/HERMES_CONFIGURATION.md) and
[provider evaluation](bench/HERMES_PREFETCH_RESULTS.md).

The installer also applies the [audited engine fixes](integrations/engine-patches/README.md)
so the engine's standalone `mnemosyne mcp` update path can edit foreign-session
global working memories. Source hashes are verified before patching; unreviewed
engine revisions are refused. Restart engine MCP processes as well as the
gateway after an update.

An optional engine recall score cutoff can suppress weak neighboring matches
while retaining multiple strong answers. It defaults to disabled pending
benchmark calibration. See the
[cutoff configuration and regression coverage](integrations/engine-patches/README.md#recall-precision-cutoff)
and [PrecisionMemBench results](bench/PRECISION_RECALL_RESULTS.md).

Memories can now be inspected by ID, with bounded recorded history and an
optional read-only Markdown evidence export. See the provider's
[inspection guide](integrations/hermes-provider/README.md#inspect-evidence-and-recorded-history)
for session selection, source references, limits, and partial-history coverage.

Review memory evidence manually with
`hermes mnemosyne review --session-id YOUR_SESSION --limit 20`. This bounded,
read-only JSON queue flags source gaps and exact duplicates without model
calls or automatic edits. Provider guidance now distinguishes tested lessons
from hypotheses and asks for supporting evidence. For a single-note model check,
add `--id MEMORY_ID --evidence /path/to/excerpt.json`; this optional mode returns
a cited correction proposal and never applies it. Add `--correction` when the
user explicitly corrected that fact: the proposal is unchanged, but a
content-free event (IDs, session selector, hashes, verdict, timestamp) is
recorded in a local sidecar ledger. `review-outcome` records
accepted/rejected/corrected_again and verifies the current memory against the
recorded hashes; `review-pending` lists unresolved proposals; `review-stats`
reports acceptance, verified-acceptance and false-correction rates. An exact
prior-replacement match from a new explicit correction marks the prior proposal
corrected_again automatically. The ledger is local diagnostic data, not memory,
and nothing is applied automatically. See the
[source-grounded review workflow and design tradeoffs](docs/MEMORY_REVIEW.md).

## Verify

```bash
hermes mnemosyne doctor --no-fix   # must exit 0
hermes memory status               # mnemosyne installed / available / active
```

`doctor` is the acceptance gate. It prints the resolved DB path, the provider
package it loaded, the engine version and the detected Hermes version, and its
exit code is decided by every critical check — engine importable, provider
registered exactly once, DB resolved and writable, DB integrity, canonical
provider deployed, engine patches applied, among others. A fresh install with no data directory yet passes: the check
walks up to the nearest existing ancestor and reports that the path will be
created.

The full clean-user acceptance lane is `bash scripts/smoke-hermes-onboarding.sh`
(fresh venv, fresh `HERMES_HOME`, real Hermes, then `doctor` + `memory status` +
a `sync_turn` round trip + a single-registration check). It needs real symlinks,
so it runs on Linux/macOS; on Windows it skips. The provider's curated default
and complete tool names are maintained in the
[canonical Hermes tool table](docs/HERMES_INTEGRATION.md#canonical-tool-names-and-default-exposure).

### Maintenance

An install left alone still needs work: snapshots, tier consolidation, integrity
checks, noise audits, and occasional compaction. The jobs below cover it, all
`--no-agent` (no model tokens), all silent unless something needs you.
`./install.sh` registers them by default; `scripts/maintenance/install-crons.sh`
is the standalone installer and repair tool:

```bash
scripts/maintenance/install-crons.sh --dry-run   # show the jobs
scripts/maintenance/install-crons.sh             # register what is missing
scripts/maintenance/install-crons.sh --list      # present / MISSING
```

| Job | Schedule | Command |
| --- | --- | --- |
| `mnemosyne-backup` | daily 02:30 | snapshot + integrity check, 14 retained |
| `mnemosyne-consolidate` | daily 21:20 | working → episodic → BEAM tiers |
| `mnemosyne-sweep-orphans` | Saturday 03:05 | orphan vector/gist sweep before the weekly verify |
| `mnemosyne-verify` | Sunday 03:10 | full `integrity_check`, WAL/freelist thresholds |
| `mnemosyne-hygiene` | Sunday 03:40 | noise audit, report only |
| `mnemosyne-compact` | 1st 03:30 | `VACUUM` above 20% freelist, after a verified checkpoint |
| `mnemosyne-update-check` | daily 09:00 | `update.sh --check`, notify only — prints the new commits when an update exists, nothing when current |
| `mnemosyne-doctor-check` | daily 03:00 | `hermes mnemosyne doctor --no-fix` — fails the job loudly on any drift; repair by hand, never auto-repaired |

The installer is idempotent and repairs stale wrappers; `--uninstall` removes the
jobs and nothing else. Every command is also runnable by hand —
`python3 scripts/maintenance/mnemosyne-maintain.py report` gives you size,
freelist, WAL, integrity and row counts in one line.

Two guarantees worth knowing before you trust it unattended: no command ever
creates a database it did not find, and only `compact` rewrites the file (after
writing a verified checkpoint). The failure modes that produced those rules, and
the rest of the safety arguments, are in
[docs/MAINTENANCE.md](docs/MAINTENANCE.md).

### Updates

Updates ship as commits on `main`, and a version bump is released automatically
once CI passes.
`scripts/update.sh` (native Windows: `scripts\update.ps1`) checks and applies
them:

```bash
scripts/update.sh --check     # exit 10 and a commit list when an update exists; changes nothing
scripts/update.sh --apply     # fast-forward, re-run ./install.sh --yes, run doctor; rolls back on failure
```

An agent can be told by a scheduled `--check` job, and can apply the update
itself if you opt in. The daily notify-only check is installed by default
(`mnemosyne-update-check`, 09:00 — it prints the new commits when an update
exists and nothing when current); it never applies anything. [`docs/AGENT_SETUP.md`](docs/AGENT_SETUP.md#6-keep-it-updated)
has the manual setup for hosts without Hermes cron, the opt-in auto-apply
job, and the session-start fallback. Restart the Hermes gateway after an
applied update.

### Uninstall

```bash
./install.sh --uninstall          # removes the plugin link and the provider
./install.sh --uninstall --purge  # also removes the engine and the data dir
```

Memory is kept unless you pass `--purge`. Both forms print their plan first and
support `--dry-run`. Restart the gateway afterwards: Hermes caches a loaded
provider module for the life of the process.

## The lite surface

```bash
pip install -e .                  # installs `mnemosyne-lite`
mnemosyne-lite init               # creates ~/.mnemosyne-lite/mnemosyne.db
mnemosyne-lite remember --content "decided to use SQLite" --importance 8
mnemosyne-lite describe           # what the store holds, before searching
mnemosyne-lite recall --query SQLite --format cards
mnemosyne-lite doctor             # which state the store is in, and the next command
mnemosyne-lite diagnostics        # resolved DB path, counts, live PRAGMA state
```

Commands: `init`, `remember`, `recall`, `list`, `describe`, `bootstrap`,
`backup`, `restore`, `maintenance`, `doctor` (alias `status`), `diagnostics`,
`mcp`. `doctor` is read-only and answers even when the store cannot be opened:
it names one of nine declared states (`missing`, `empty`, `legacy`, `current`,
`newer`, `unrecognised`, `foreign`, `not-sqlite`, `locked`), prints the next step,
and exits `0`/`1`/`2` for ok/attention/blocked.
`diagnostics` is the same report plus live counts and PRAGMAs.
[State machines](docs/STATE_MACHINES.md) documents every state and the machines
behind them.
 `recall` and `list`
print an aligned text table by default; pass `--format json` before or after
a subcommand for the same JSON document on stdout, or `--format cards` for
capped cited cards with a `shown N of M` header (`--max-chars N` caps each
card; truncation is marked with `…`). Copy `skills/mnemosyne-lite/SKILL.md`
into `~/.claude/skills/` (or paste it into `AGENTS.md`) for the agent
runbook: it costs 0 tokens until used.

Cards also show a stored context line (descriptive metadata) and creation date
in UTC when available. `--max-chars` caps the content body; context has its own
160-character line cap. MCP count-query failures report a tool error rather
than inventing totals. Prefetch keyword fallback totals are explicitly labeled
as bounded candidate counts.

The store uses schema v3, which removes a redundant copy of every memory's text.
Opening an older lite store makes a timestamped `.pre-v3.*.bak` copy before
upgrading it. This migration is one-way: older lite releases refuse v3 stores.
Memory content is limited to 100,000 characters; unknown list sort orders and
`:memory:` paths are rejected.

`init`, `remember`, and an explicit `restore` from a backup can create the
store. Read/maintenance commands refuse to invent an empty database at a mistyped
path, and a file that is not a lite store is refused byte-identically rather
than adopted — that refusal is what keeps a mistyped `--db-path` away from an
engine bank.

`restore` checks an existing destination read-only before replacement or a
safety backup. Foreign, corrupt and newer-version databases are refused
unchanged; older lite stores remain valid restore destinations.

The default database is `~/.mnemosyne-lite/mnemosyne.db`. Override it with
`--db-path` or `MNEMOSYNE_DB_PATH`; `DATABASE_URL` is honoured only for
`sqlite://`, `sqlite3://` and `file://`, and any other scheme is rejected
loudly instead of becoming a file whose name is a URL. Stores created by older
versions live at `~/.mnemosyne/mnemosyne.db` — point `--db-path` at them or move
the file; nothing is deleted for you.

### MCP over stdio

```bash
MNEMOSYNE_DB_PATH=~/.mnemosyne-lite/mnemosyne.db mnemosyne-lite mcp
```

Newline-delimited JSON-RPC 2.0 on stdin/stdout, logs on stderr. Four tools:
`mnemosyne_memory_search`, `mnemosyne_memory_remember`, `mnemosyne_prefetch`
and `mnemosyne_sync_turn` (`mnemosyne.recall` and `mnemosyne.remember` are
accepted as aliases). A failed call returns `isError: true` rather than an
empty result, so a client can tell "no match" from "store broken". See
[MCP_SERVER.md](MCP_SERVER.md) and [docs/MCP_CLIENT_CONFIGS.md](docs/MCP_CLIENT_CONFIGS.md).

## The real architecture

**The provider** is the vendored `hermes_memory_provider` from
`mnemosyne-memory 3.15.1` — vectors, FTS and graph ranking come from the engine
(`mnemosyne.core.*`), not from this repo. The snapshot is byte-hashed, and the
gates that keep it honest are the point of this repository:

| Concern | Where |
| --- | --- |
| Upstream provenance + per-file hashes | `integrations/hermes-provider/VENDORED_FROM.json` |
| Local patches, each with a reason | `integrations/hermes-provider/PATCHES.md` |
| Upstream contract audit | `integrations/hermes-provider/CONTRACT_AUDIT.md` |
| Drift gate | `tests/test_vendored_provider.py` |
| Loader contract (bare venv and engine present) | `tests/test_provider_loader.py` |
| DB path precedence + doctor checks | `tests/test_provider_db_path.py` |
| Re-vendor procedure | `scripts/vendor-provider-sync.sh` |

Editing a vendored file is a deliberate act: it needs a `# LOCAL PATCH:` marker,
a `PATCHES.md` entry and a `VENDORED_FROM.json` hash update in the same change,
or the drift gate fails.

The provider resolves its database in this order: `memory.mnemosyne.db_path`
(Hermes `config.yaml`) > `MNEMOSYNE_DB_PATH` > the engine default
(`MNEMOSYNE_DATA_DIR` > `$HERMES_HOME` > `~/.hermes`). `db_path` wins over
`profile_isolation`, and `doctor` warns when the store sits outside
`$HERMES_HOME`. The full provider documentation is
[integrations/hermes-provider/README.md](integrations/hermes-provider/README.md).

**The lite store** is one SQLite file with no dependencies beyond the standard
library and one connection per thread. Query planning and access folding are
pure functions in `src/mnemosyne_lite/plan.py`; schema transition metadata lives
in `schema.py`, and the immutable MCP tool table lives in `tooltable.py`. Its recall
memo is per-thread for a reason: the version that validates a memo entry is
built from the calling thread's own connection, so a shared memo let one thread
read another's rows. Memo entries remain dictionaries because dataclass
conversion measurably slowed cache hits. `tests/test_python_hardening.py` and
`tests/test_recall_freshness.py` cover the storage-safety rules; `bench/` holds
the recall-latency harness and the one recorded measurement.

### Repository layout

```text
install.sh                       provider installer (and --uninstall)
integrations/hermes-provider/    the vendored provider + its gates
src/mnemosyne_lite/              the standalone store, CLI and MCP server
scripts/maintenance/             scheduled maintenance: backup, verify, consolidate, compact
tests/                           contract and regression suites
scripts/                         repo gates, the smoke lane, re-vendor
bench/                           recall benchmark harness + its record
docs/                            AGENT_SETUP, MAINTENANCE, HERMES_INTEGRATION, STATE_MACHINES
```

## Contributing

```bash
./test-all.sh --skip-llm         # provider contract gates + local unit tests
bash scripts/checks.sh           # repo gates (version drift, secrets, exec bits, SIM ledger, engine contract, MCP engine, scorecard)
pre-commit run --all-files       # ruff, ruff format, mypy, shellcheck
```

`.pre-commit-config.yaml` uses tools on `PATH` rather than pinned hook repos, so
local and CI runs use the same executables. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Credits

- **The engine and the upstream provider** are
  [AxDSan/mnemosyne](https://github.com/AxDSan/mnemosyne) by Abdias J (AxDSan),
  MIT licensed. `integrations/hermes-provider/` is a byte-hashed snapshot of the
  `hermes_memory_provider` package from `mnemosyne-memory 3.15.1`, plus the
  local patches listed in `PATCHES.md`. Upstream is the source of truth; this
  repository owns the Hermes-specific plumbing, not the memory engine.
- **Not related to** [rand/mnemosyne](https://github.com/rand/mnemosyne), a
  different project that shares the name. That is the Rust product this
  repository used to be a rewrite of; it is retired here.
- See [NOTICE](NOTICE) for attribution and [LICENSE](LICENSE) for terms.
