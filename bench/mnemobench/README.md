# MnemoBench power plan

Generated from `power-record.json` by `python bench/mnemobench/power.py`.

The planning approximation assumes paired differences bounded by [-2, 2] (each metric is in [-1, 1], so a difference is in [-2, 2] and its SD is at most 2), an unknown SD conservatively set to 2, two-sided alpha=0.05, and 80% power. These are screening lower bounds; use the paired bootstrap and Holm-corrected registered sweeps for decisions.

Current retrieval fixture: 27 queries; conservative MDE = 1.078.

| Minimum paired effect | Minimum queries (before Holm adjustment) |
|---:|---:|
| 10.0% | 3140 |
| 5.0% | 12559 |
| 2.5% | 50233 |

The 27-query replay is a smoke fixture, not a decision-grade evaluation.
