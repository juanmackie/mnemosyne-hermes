# Security policy

## What this repository is

A zero-dependency memory system for Hermes, built on one Python stdlib SQLite +
FTS5 core (`src/mnemosyne_lite/`). Two surfaces ship:

- **The Hermes provider** — `integrations/hermes-provider/`, provider id
  `mnemosyne`, installed by `./install.sh` or `install.ps1`.
- **The lite surface** — `src/mnemosyne_lite/`. A standalone SQLite store with a
  CLI (`mnemosyne-lite`) and an MCP stdio server. Not a Hermes provider.

## Reporting a vulnerability

Use GitHub's [private vulnerability reporting][report] on this repository.
Please do not open a public issue for anything exploitable.

Include: what you ran, what happened, the version (`mnemosyne-lite --version`),
your OS, and the smallest reproduction you have.

[report]: https://github.com/juanmackie/mnemosyne-hermes/security/advisories/new

## Scope

In scope:

- `src/mnemosyne_lite/` — the store, CLI, MCP stdio server and shared `ops` seam.
- `integrations/hermes-provider/` — the native Hermes provider and its CLI.
- `install.sh` and `install.ps1` — installers and their `--uninstall`/`--purge`
  paths.
- The gates in `scripts/`, `tests/` and `bench/`.

## Properties this repository relies on

These are the invariants a report is most likely to break. Please say which one
you think you broke:

- **Keyless.** Memory must work with no cloud API key and no OS keyring. If a
  code path requires one, that is a bug.
- **No secrets in the repo.** This project needs none. A credential in the tree,
  in a log, or in a commit is a vulnerability.
- **Guard before mutate.** The store classifies a database file with reads only
  before any DDL, DML or persistent pragma, and refuses a file that is not a
  lite store while leaving it byte-identical. A path that writes before that
  classification, or that modifies a refused file, is a vulnerability.
- **Fail loud.** A store that cannot be read raises rather than returning an
  empty result. A silent empty result where an error was due is a bug worth
  reporting.
- **Validated restore.** `restore` stages and validates the source as a store
  before touching an existing destination, and writes a safety copy of that
  destination before replacing it. A path that replaces or truncates a
  destination without those checks is a vulnerability.
- **Local-first by default.** Storage, keyword retrieval and provider prefetch
  are local and need no API key. This repository must not add an unconfigured
  network destination or credential.

## Supported versions

The `main` branch is the supported version. The lite distribution's version is
in `src/mnemosyne_lite/__init__.py` (dynamic in `pyproject.toml`), and the
CHANGELOG records what changed. Earlier CHANGELOG entries describe retired
implementations and are not supported.

No Hermes version is required. Reports against any Hermes version are welcome;
include the output of `hermes --version`.
