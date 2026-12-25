# Benchmarks

This directory holds the unified benchmark and quality gate (`eval.py`) plus the
low-level recall microbenchmark (`measure.sh`). Both require only Python 3.11+
stdlib — no Hermes install, no network.

## `eval.py` — Unified Latency, Memory & Quality Gate

```bash
python3 bench/eval.py --target lite --gate --strict-v4
python3 bench/eval.py --target provider --gate --strict-v4
```

`eval.py` adds the checkout's `src/` and `integrations/hermes-provider/` to
`sys.path` itself; no `PYTHONPATH` is needed.

Measures in one deterministic run:
- Cold import p50 (fresh subprocesses) and `VmRSS` (`/proc/self/status`)
- Cold DB init p50 and schema object counts (tables / indexes)
- 1,000-row durable write throughput (`write_1000_p50_ms`, `bytes_per_row`)
- 2,000-row 5-shape recall latency (`sql_miss_p50_ms`, `sql_miss_p99_ms`, `memo_hit_p50_ms`)
- Quality suite: `answerable_recall`, `fabricated_abstention`, `expired_served`,
  `correction_priority` (including historical-query bypass), and `secrets_stored`
  (6 credential shapes including URL userinfo).

`scripts/checks.sh` runs both `--target lite` and `--target provider` with
`--gate --strict-v4`.

## `measure.sh` — 3,000-Row Recall & 5,000-Row Write Microbenchmark

```bash
bash bench/measure.sh
```

Builds/reuses a deterministic 3,000-row corpus (`bench/data/bench_corpus.db`,
gitignored) and measures per-shape SQL-miss and memo-hit latency plus 5,000-row
cold write throughput.
