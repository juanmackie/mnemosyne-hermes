"""Contract tests for the unified benchmark and quality gate (`bench/eval.py`).

The pure helpers are checked directly, then the CLI is run end to end in a
subprocess so the real entrypoint (imports, timing, JSON report, exit code) is
covered. Assertions on quality metrics are ranges/invariants so the suite
stays truthful before and after the v4 storage guards land.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL_PATH = ROOT / "bench" / "eval.py"


def _module():
    spec = importlib.util.spec_from_file_location("mnemosyne_unified_eval", EVAL_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _module()


def _env() -> dict[str, str]:
    env = os.environ.copy()
    source = str(ROOT / "src")
    env["PYTHONPATH"] = source + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _run_eval(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(EVAL_PATH), *args],
        cwd=str(ROOT),
        env=_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_percentile_is_linear_interpolation():
    assert MODULE._percentile([1.0], 50) == 1.0
    assert MODULE._percentile([1.0, 2.0], 50) == 1.5
    assert MODULE._percentile([1.0, 2.0, 3.0], 99) == 2.98


def test_read_vmrss_graceful_off_linux(monkeypatch):
    value = MODULE.read_vmrss_mb()
    if sys.platform.startswith("linux"):
        assert isinstance(value, float) and value > 0
    else:
        assert value is None

    def fail(*_args, **_kwargs):
        raise OSError("no /proc")

    monkeypatch.setattr("builtins.open", fail)
    assert MODULE.read_vmrss_mb() is None


def _passing_report():
    return {
        "import_p50_ms": 10.0,
        "sql_miss_p50_ms": 0.2,
        "secrets_stored": 0,
        "answerable_recall": 1.0,
        "fabricated_abstention": 1.0,
        "expired_served": 0,
        "correction_priority": 1.0,
    }


def test_gate_failures_latency_and_quality_thresholds():
    assert MODULE.gate_failures(_passing_report()) == []

    fail_import = _passing_report()
    fail_import["import_p50_ms"] = 80.0  # budget is strictly < 80ms
    assert any("import_p50_ms" in failure for failure in MODULE.gate_failures(fail_import))

    fail_sql = _passing_report()
    fail_sql["sql_miss_p50_ms"] = 2.0  # budget is strictly < 2.0ms
    assert any("sql_miss_p50_ms" in failure for failure in MODULE.gate_failures(fail_sql))

    fail_secrets = _passing_report()
    fail_secrets["secrets_stored"] = 1
    assert any("secrets_stored" in failure for failure in MODULE.gate_failures(fail_secrets))

    fail_recall = _passing_report()
    fail_recall["answerable_recall"] = 0.94
    assert any("answerable_recall" in failure for failure in MODULE.gate_failures(fail_recall))

    missing = {}
    failures = MODULE.gate_failures(missing)
    assert len(failures) == 4  # missing metrics fail closed, never pass silently


def test_gate_strict_v4_adds_three_quality_gates():
    report = _passing_report()
    report["fabricated_abstention"] = 0.5
    report["expired_served"] = 1
    report["correction_priority"] = 0.0
    assert MODULE.gate_failures(report) == []
    strict = MODULE.gate_failures(report, strict_v4=True)
    assert len(strict) == 3
    assert any("fabricated_abstention" in failure for failure in strict)
    assert any("expired_served" in failure for failure in strict)
    assert any("correction_priority" in failure for failure in strict)


def test_secret_probe_needles_cover_all_shapes():
    assert len(MODULE.SECRET_PROBES) == 7
    labels = [label for label, _secret in MODULE.SECRET_PROBES]
    assert labels == [
        "github_token",
        "openai_key",
        "aws_access_key",
        "bearer_token",
        "api_key_assignment",
        "url_userinfo",
        "json_password",
    ]
    for label, secret in MODULE.SECRET_PROBES:
        assert secret in MODULE._secret_needles(label, secret)


def test_eval_cli_reports_metrics_and_json(tmp_path):
    report_path = tmp_path / "report.json"
    started = time.perf_counter()
    completed = _run_eval("--json", str(report_path))
    elapsed = time.perf_counter() - started
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert elapsed < 5.0, elapsed
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))

    for name in MODULE.METRIC_ORDER:
        assert name in report, name
        assert name in report["metrics"], name
    assert report["target"] == "lite"
    assert report["schema"] == "mnemosyne-unified-eval/v1"
    assert report["metrics"] == {name: report[name] for name in MODULE.METRIC_ORDER}

    assert report["import_p50_ms"] > 0
    if sys.platform.startswith("linux"):
        assert report["vmrss_mb"] > 0
    else:
        assert report["vmrss_mb"] is None
    assert report["cold_init_p50_ms"] > 0
    assert report["schema_tables"] >= 1
    assert report["schema_indexes"] >= 1
    assert report["write_1000_p50_ms"] > 0
    assert report["bytes_per_row"] > 0
    assert report["sql_miss_p50_ms"] > 0
    assert report["sql_miss_p99_ms"] >= report["sql_miss_p50_ms"]
    assert report["memo_hit_p50_ms"] > 0
    assert report["memo_hit_p50_ms"] < report["sql_miss_p50_ms"]
    assert report["answerable_recall"] >= 0.95
    assert 0.0 <= report["fabricated_abstention"] <= 1.0
    assert isinstance(report["expired_served"], int)
    assert 0 <= report["expired_served"] <= len(MODULE.EXPIRED_PROBES)
    assert report["correction_priority"] in (0.0, 1.0)
    assert isinstance(report["secrets_stored"], int)
    assert 0 <= report["secrets_stored"] <= len(MODULE.SECRET_PROBES)

    detail = report["detail"]
    assert detail["recall_semantics_ok"] is True
    assert set(detail["recall_shapes"]) == {
        "common_ns",
        "rare",
        "phrase",
        "miss",
        "wide_50",
    }
    quality_detail = detail["quality"]
    assert quality_detail["answerable_total"] == len(MODULE.ANSWERABLE_FACTS)
    assert quality_detail["unknown_total"] == len(MODULE.UNKNOWN_IDENTIFIER_PROBES)
    assert quality_detail["secrets_planted"] == len(MODULE.SECRET_PROBES)
    assert len(quality_detail["secrets_leaked_labels"]) == report["secrets_stored"]

    assert "metric" in completed.stdout
    for name in MODULE.METRIC_ORDER:
        assert name in completed.stdout, name


def test_gate_exit_code_matches_report(tmp_path):
    report_path = tmp_path / "gate.json"
    completed = _run_eval("--gate", "--json", str(report_path))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["gate"]["requested"] is True
    expected_failures = MODULE.gate_failures(report, strict_v4=False)
    assert report["gate"]["failures"] == expected_failures
    assert report["gate"]["passed"] is (not expected_failures)
    assert completed.returncode == (1 if expected_failures else 0)
    if expected_failures:
        assert "gate: FAIL" in completed.stdout
        for failure in expected_failures:
            assert failure in completed.stdout
    else:
        assert "gate: PASS" in completed.stdout


def test_strict_v4_implies_gate(tmp_path):
    report_path = tmp_path / "strict.json"
    completed = _run_eval("--strict-v4", "--json", str(report_path))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["gate"]["requested"] is True
    assert report["gate"]["strict_v4"] is True
    expected_failures = MODULE.gate_failures(report, strict_v4=True)
    assert report["gate"]["failures"] == expected_failures
    assert completed.returncode == (1 if expected_failures else 0)
