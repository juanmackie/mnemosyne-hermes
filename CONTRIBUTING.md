# Contributing

Thanks for taking a look. This repository is small and has a narrow job, so the
rules below are mostly about not breaking the two surfaces that ship.

## What ships

1. **The Hermes provider** — `integrations/hermes-provider/`. The native
   `MemoryProvider` backed by the v4 `mnemosyne_lite` store, provider id
   `mnemosyne`, installed by `./install.sh` or `install.ps1`. This is the
   product.
2. **The lite surface** — `src/mnemosyne_lite/`. A standalone SQLite keyword
   store with a CLI (`mnemosyne-lite`) and an MCP stdio server. Not a Hermes
   provider.

[README.md](README.md) explains both; [AGENTS.md](AGENTS.md) is the contract for
what must not drift.

## Prerequisites

- Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).
- A Hermes install only if you are working on the provider end to end.
- No API key. Memory works keyless; if a step demands a key, that is a bug.

## Dev setup

```bash
git clone https://github.com/juanmackie/mnemosyne-hermes.git
cd mnemosyne-hermes

uv tool install ruff==0.16.0
uv tool install mypy
uv tool install shellcheck-py
uv tool install yamllint
uv tool install pre-commit
pre-commit install
```

The hooks use tools on `PATH` rather than pinned remote hook repos, so a local
run and a CI run use the same executables and nothing is fetched at hook time.

For standalone lite work, install the package into a virtualenv with
`pip install -e .`. `./install.sh` installs `mnemosyne-lite` editable together
with the provider into the Hermes venv.

## Checks

Run these before you open a pull request:

```bash
./test-all.sh --skip-llm         # unit + native provider pytest suite
bash scripts/checks.sh           # version drift, secrets, exec bits, unified eval gates
pre-commit run --all-files       # ruff check/format, mypy, shellcheck, yamllint
```

`./test-all.sh` sets `PYTHONPATH` to this checkout's `src/` and
`integrations/hermes-provider/`, then runs pytest over `tests/`. `--skip-llm`
applies the `not llm` marker filter (all current tests are local).

The clean-user acceptance lane needs real symlinks, so it runs on Linux/macOS
(CI runs it there; on Windows it skips):

```bash
bash scripts/smoke-hermes-onboarding.sh
```

## One version source

`src/mnemosyne_lite/__init__.py` carries the only version literal;
`pyproject.toml` reads it dynamically, and the README's `**Current Version**`
line must agree. `scripts/check_version_drift.sh` enforces all of that, and also
rejects a second version literal under `src/mnemosyne_lite/`.

## Adding a gate

`scripts/checks.sh` is the registry for gates that `pytest tests` does not run
(version drift, secrets, exec bits, unified eval gates). A pytest test under
`tests/` already runs through `./test-all.sh`; a non-pytest gate that is not
listed in `scripts/checks.sh` is invisible in CI.

## Code style

- `ruff` for linting and formatting (line length 100, `E F W I UP B SIM`).
- `mypy` over `src/mnemosyne_lite` and `tests` (CI also runs it on the provider
  package).
- `shellcheck -S warning` over shell scripts (`install.sh`, `test-all.sh`,
  `scripts/`, `bench/`).
- `yamllint` over `.github/`.
- Comments explain reasons, invariants and hazards. A `ponytail:` comment marks
  a deliberate shortcut with a known ceiling — name the ceiling and the upgrade
  condition.

## Tests

Add tests where the behaviour lives:

| What you changed | Where the test goes |
| --- | --- |
| Lite CLI behaviour | `tests/test_lite_cli.py` |
| Lite MCP protocol or tools | `tests/test_lite_mcp.py` |
| Lite describe / recall cards | `tests/test_lite_describe_cards.py` |
| Shared ops seam (backup/restore/capture/table) | `tests/test_lite_ops.py` |
| Storage safety, schema, recall semantics | `tests/test_python_hardening.py`, `tests/test_recall_freshness.py` |
| Precision guards, redaction, vectors | `tests/test_guards_and_vectors.py` |
| Lite store lifecycle states (`state.py`) | `tests/test_lite_state.py` |
| Access-count flush / transaction safety | `tests/test_access_transaction.py` |
| Live restore | `tests/test_restore_live.py` |
| Legacy BEAM migration | `tests/test_migrate_beam.py` |
| Native provider | `tests/test_native_provider.py` |
| Installer | `tests/test_install.py` |
| Updater (`scripts/update.sh`) | `tests/test_update.py` |
| Maintenance script / cron registration | `tests/test_maintenance_script.py` |
| Test runner and unified eval gate | `tests/test_test_runner.py`, `tests/test_unified_eval.py` |

Prefer a test that drives the real path (the CLI through `cli.main(argv)`, the
server through `serve()` with real streams) over one that re-implements it.

## Commits and pull requests

- Describe the work, not the tool. Do not attribute commits to an AI unless you
  were asked to.
- Prefer a branch for non-trivial work. CI runs on pushes to `main` and on pull
  requests.
- Do not commit scratch state: `.dream-rsi/`, `.pi/`, `bench/data/`,
  `bench/log.jsonl`, `bench/last_measure.txt`, `*.egg-info/`.
- If you change a documented contract (a provider id, a tool name, a DB path
  default, a namespace default), update the docs and the CHANGELOG in the same
  change, and say in the PR what a user has to do about it.

## Code of conduct

Be straightforward and kind. Assume the other person is competent and busy.
Disagree about the code, not the person. Harassment or personal attacks are not
welcome here; maintainers may remove comments, commits or contributors that
cross that line.
