"""The Dream-RSI scorer must not trust METRIC lines printed after the harness's.

The harness runs in a process that imported the candidate, so a candidate can
print a better METRIC from an atexit hook. The first value per metric wins.
"""

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("dream_score", ROOT / "task" / "score.py")
assert SPEC is not None and SPEC.loader is not None
SCORE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SCORE)


def test_first_metric_wins_over_a_later_candidate_print():
    out = "METRIC write_5000_p50_ms=700.0\nsome harness chatter\nMETRIC write_5000_p50_ms=1.0\n"
    assert SCORE.parse_metrics(out)["write_5000_p50_ms"] == "700.0"


def test_distinct_metrics_are_all_kept():
    out = "METRIC assert_ok=1\nMETRIC write_5000_p50_ms=700.0\n"
    assert SCORE.parse_metrics(out) == {"assert_ok": "1", "write_5000_p50_ms": "700.0"}


if __name__ == "__main__":
    tests = [value for key, value in sorted(globals().items()) if key.startswith("test_")]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} checks passed")
