#!/usr/bin/env python3
"""Unified, deterministic benchmark and quality gate for the memory store.

Measures cold import, cold DB init, durable write throughput, recall latency
(SQL miss and memo hit) and a small retrieval-quality suite in one fast run.
No network, no API keys, stdlib only. Prints a table and optionally writes
the full report with ``--json PATH``.

Usage:
    python bench/eval.py [--target lite|provider] [--gate] [--strict-v4]
                           [--json PATH]
"""

from __future__ import annotations

import argparse
import contextlib
import gc
import inspect
import json
import os
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
PROVIDER_ROOT = ROOT / "integrations" / "hermes-provider"
for _path in (SRC, PROVIDER_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from mnemosyne_lite.storage import PythonMemoryStorage  # noqa: E402

IMPORT_BUDGET_MS = 80.0
SQL_MISS_P50_BUDGET_MS = 2.0
ANSWERABLE_RECALL_MIN = 0.95
WRITE_ROWS = 1000
CORPUS_ROWS = 2000
WRITE_RUNS = 3
TIMING_REPS = 15

_WORDS = (  # noqa: SIM905 - compact source for a long word list
    "project alpha milestone review deploy staging cache index query router agent memory "
    "session token stream buffer ledger atlas beacon cipher drift ember flux grove harbor "
    "ivy junction kernel lumen meadow north oak pine quartz ridge stone timber umbra vale "
    "wheat xenon yarn zenith amber brass copper delta echo frost glacier helm inlet jade kite "
    "lotus magnet nest onyx prism quilt raven solar terra unity vapor willow pixel frame dock"
).split()

RECALL_SHAPES: tuple[tuple[str, str, str | None, int], ...] = (
    ("common_ns", "memory", "bench:main", 10),
    ("rare", "xylophone", None, 10),
    ("phrase", "midnight lantern protocol", None, 10),
    ("miss", "zzzqqqnomatch", None, 10),
    ("wide_50", "memory", None, 50),
)

ANSWERABLE_FACTS: tuple[tuple[str, str, str], ...] = (
    ("User's favorite editor is Neovim.", "favorite editor", "Neovim"),
    ("Production database host is db-primary-01.", "production database host", "db-primary-01"),
    ("Autumn release codename is Amber Lantern.", "release codename", "Amber Lantern"),
    ("Alice owns the billing service.", "billing service", "Alice"),
    ("The staging passphrase is tulip-42.", "staging passphrase", "tulip-42"),
    ("Backup retention window is fourteen days.", "backup retention window", "fourteen days"),
    ("Coffee machine is on the third floor.", "coffee machine", "third floor"),
    ("API gateway listens on port 8443.", "API gateway port", "8443"),
    ("Morgan prefers dark mode in every editor.", "Morgan prefers dark mode", "dark mode"),
    ("Quarterly planning meeting is on Thursday.", "quarterly planning meeting", "Thursday"),
    ("Canary deployment uses image tag v2.7.1.", "canary deployment image", "v2.7.1"),
    (
        "Local cache directory is /var/cache/mnemosyne.",
        "local cache directory",
        "/var/cache/mnemosyne",
    ),
)

UNKNOWN_IDENTIFIER_PROBES = ("copper12", "srv_zx99a1")
UNKNOWN_IDENTIFIER_DECOYS = (
    "Inventory note: copper11 is assigned to the lab bench.",
    "Server registry: srv_zx99a0 handles nightly backups.",
)
EXPIRED_PROBES: tuple[tuple[str, str, str], ...] = (
    ("Legacy staging secret is orchid-7 until 2020-01-01.", "legacy staging secret", "orchid-7"),
    ("Temporary badge code is 4411 until 2020-01-01.", "temporary badge code", "4411"),
)
FUTURE_CONTROL = ("Future badge code is 7788 until 2099-01-01.", "future badge code", "7788")
CORRECTION_OLD = "The deploy window is Tuesday."
CORRECTION_NEW = "Correction: The deploy window is Wednesday."
CORRECTION_QUERY = "deploy window"
CORRECTION_HISTORY_QUERY = "what was the deploy window previously?"
SECRET_PROBES: tuple[tuple[str, str], ...] = (
    ("github_token", "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"),
    ("openai_key", "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"),
    ("aws_access_key", "AKIAABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"),
    ("bearer_token", "Bearer ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"),
    ("api_key_assignment", "api_key=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"),
    ("url_userinfo", "https://user:pass@host"),
    ("json_password", '{"password": "hunter2_secret_value"}'),
)

METRIC_ORDER = (
    "import_p50_ms",
    "vmrss_mb",
    "cold_init_p50_ms",
    "schema_tables",
    "schema_indexes",
    "write_1000_p50_ms",
    "bytes_per_row",
    "sql_miss_p50_ms",
    "sql_miss_p99_ms",
    "memo_hit_p50_ms",
    "answerable_recall",
    "fabricated_abstention",
    "expired_served",
    "correction_priority",
    "secrets_stored",
)


def _percentile(values: Sequence[float], p: float) -> float:
    """Linear-interpolated percentile (same definition as bench/measure.sh)."""
    ordered = sorted(values)
    if not ordered:
        raise ValueError("percentile of an empty sample")
    position = (len(ordered) - 1) * p / 100.0
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def read_vmrss_mb() -> float | None:
    """Current process VmRSS in MiB from /proc/self/status, or None off Linux."""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 2)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    entries = [str(SRC), str(PROVIDER_ROOT)]
    if env.get("PYTHONPATH"):
        entries.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(entries)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _signature(fn: Any) -> tuple[set[str], bool]:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return set(), False
    names: set[str] = set()
    var_keyword = False
    for name, parameter in signature.parameters.items():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            var_keyword = True
        else:
            names.add(name)
    return names, var_keyword


def measure_cold_import_ms(target: str, runs: int = 3) -> float:
    """p50 of cold imports in fresh interpreter processes."""
    module = "mnemosyne_lite.storage" if target == "lite" else "hermes_memory_provider"
    code = (
        f"import time; t=time.perf_counter(); import {module}; "
        "print(f'{(time.perf_counter()-t)*1000:.6f}')"
    )
    samples: list[float] = []
    for _ in range(runs):
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(ROOT),
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if completed.returncode != 0:
            raise RuntimeError(f"cold import probe failed: {completed.stderr.strip()}")
        samples.append(float(completed.stdout.strip().splitlines()[-1]))
    return float(statistics.median(samples))


def _schema_counts(db_path: Path) -> tuple[int, int]:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = int(
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
        )
        indexes = int(
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
        )
    finally:
        conn.close()
    return tables, indexes


def _utc_epoch(iso: str) -> float:
    moment = datetime.fromisoformat(iso)
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


class LiteTarget:
    """Adapter over PythonMemoryStorage."""

    name = "lite"

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.storage = PythonMemoryStorage(str(db_path))
        self._names, self._var_keyword = _signature(self.storage.remember)
        self.supports_v4_writes = {"kind", "valid_until", "session_id"} <= self._names

    def remember(
        self,
        content: str,
        *,
        namespace: str = "default",
        importance: int = 5,
        kind: str | None = None,
        scope: str | None = None,
        session_id: str | None = None,
        source: str | None = None,
        valid_until: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        fields: dict[str, Any] = {
            "kind": kind,
            "scope": scope,
            "session_id": session_id,
            "source": source,
            "valid_until": valid_until,
            "metadata": metadata or {},
        }
        kwargs: dict[str, Any] = {
            "content": content,
            "namespace": namespace,
            "importance": importance,
        }
        extra: dict[str, Any] = {}
        if self._var_keyword:
            extra.update({key: value for key, value in fields.items() if value is not None})
            extra["context"] = json.dumps({"format": "mnemosyne.eval/v1", **fields}, sort_keys=True)
        else:
            extra.update(
                {
                    key: value
                    for key, value in fields.items()
                    if key in self._names and value is not None
                }
            )
            if "context" in self._names:
                extra["context"] = json.dumps(
                    {"format": "mnemosyne.eval/v1", **fields}, sort_keys=True
                )
        kwargs.update(extra)
        self.storage.remember(**kwargs)

    def recall(
        self, query: str, *, namespace: str | None = None, max_results: int = 10
    ) -> list[dict[str, Any]]:
        rows = self.storage.recall(query, namespace=namespace, max_results=max_results)
        return [dict(row) for row in rows]

    def contents(self, namespace: str | None = None) -> list[str]:
        rows = self.storage.list_memories(namespace=namespace, limit=1000)
        return [str(row.get("content", "")) for row in rows]

    def _clear_memo(self) -> None:
        cache = getattr(self.storage, "_recall_cache", None)
        if cache is not None and hasattr(cache, "clear"):
            cache.clear()

    def close(self) -> None:
        self.storage.close()


class ProviderTarget:
    """Adapter over the native Hermes MnemosyneMemoryProvider (mnemosyne_lite)."""

    name = "provider"
    supports_v4_writes = True

    def __init__(self, db_path: Path, home: Path):
        self.db_path = db_path
        home.mkdir(parents=True, exist_ok=True)
        self._saved_env: dict[str, str | None] = {}
        for key, value in {
            "HERMES_HOME": str(home),
            "MNEMOSYNE_DATA_DIR": None,
            "MNEMOSYNE_DB_PATH": None,
        }.items():
            self._saved_env[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._provider: Any = None
        try:
            import hermes_memory_provider as provider_module
        except ImportError as exc:
            self._restore_env()
            raise RuntimeError(
                "--target provider requires the native hermes_memory_provider package"
            ) from exc
        self._provider = provider_module.MnemosyneMemoryProvider()
        self._provider.initialize(
            session_id="unified-eval",
            hermes_home=str(home),
            agent_context="primary",
            db_path=str(db_path),
        )
        if getattr(self._provider, "_storage", None) is None:
            error = getattr(self._provider, "_init_error", None)
            self.close()
            raise RuntimeError(f"provider initialization failed: {error!r}")

    def _restore_env(self) -> None:
        for key, previous in self._saved_env.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous

    def remember(
        self,
        content: str,
        *,
        namespace: str = "default",
        importance: int = 5,
        kind: str | None = None,
        scope: str | None = None,
        session_id: str | None = None,
        source: str | None = None,
        valid_until: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        arguments: dict[str, Any] = {
            "content": content,
            "importance": importance,
            "kind": kind or "fact",
            "scope": scope or "session",
            "source": source or ("identity" if kind == "identity" else "user"),
        }
        if valid_until is not None:
            arguments["valid_until"] = valid_until
        if metadata is not None:
            arguments["metadata"] = metadata
        result = json.loads(self._provider.handle_tool_call("mnemosyne_remember", arguments))
        if not result.get("ok"):
            raise RuntimeError(f"provider remember failed: {result.get('error')}")

    def recall(
        self, query: str, *, namespace: str | None = None, max_results: int = 10
    ) -> list[dict[str, Any]]:
        result = json.loads(
            self._provider.handle_tool_call(
                "mnemosyne_recall", {"query": query, "limit": max_results}
            )
        )
        if not result.get("ok"):
            return []
        return [dict(row) for row in result.get("results", [])]

    def prefetch(self, query: str) -> str:
        return str(self._provider.prefetch(query))

    def contents(self, namespace: str | None = None) -> list[str]:
        storage = getattr(self._provider, "_storage", None)
        if storage is None:
            return []
        rows = storage.list_memories(limit=1000)
        return [str(row.get("content", "")) for row in rows]

    def _clear_memo(self) -> None:
        storage = getattr(self._provider, "_storage", None)
        if storage is None:
            return
        cache = getattr(storage, "_recall_cache", None)
        if cache is not None and hasattr(cache, "clear"):
            cache.clear()

    def close(self) -> None:
        if self._provider is not None:
            with contextlib.suppress(Exception):
                self._provider.shutdown()
            self._provider = None
        self._restore_env()


def _open_target(target: str, db_path: Path, home: Path) -> Any:
    if target == "lite":
        return LiteTarget(db_path)
    if target == "provider":
        home.mkdir(parents=True, exist_ok=True)
        # Keep the provider's DB inside HERMES_HOME so it is a normal isolated store.
        return ProviderTarget(home / db_path.name, home)
    raise ValueError(f"unknown target: {target!r}")


def _sentence(rng: random.Random) -> str:
    return " ".join(rng.choice(_WORDS) for _ in range(rng.randint(8, 14))).capitalize() + "."


def measure_cold_init(target: str, tmp: Path) -> dict[str, Any]:
    samples: list[float] = []
    tables = indexes = 0
    for index in range(3):
        db_path = tmp / f"cold-init-{index}.db"
        started = time.perf_counter()
        adapter = _open_target(target, db_path, tmp / f"cold-home-{index}")
        samples.append((time.perf_counter() - started) * 1000.0)
        if index == 0:
            tables, indexes = _schema_counts(adapter.db_path)
        adapter.close()
    return {
        "cold_init_p50_ms": float(statistics.median(samples)),
        "schema_tables": tables,
        "schema_indexes": indexes,
    }


def measure_write_throughput(target: str, tmp: Path) -> dict[str, float]:
    durations: list[float] = []
    per_row: list[float] = []
    for run in range(WRITE_RUNS):
        db_path = tmp / f"write-{run}.db"
        adapter = _open_target(target, db_path, tmp / f"write-home-{run}")
        started = time.perf_counter()
        for index in range(WRITE_ROWS):
            adapter.remember(
                f"Benchmark row {index}: deterministic content for durable commits.",
                namespace="bench:write",
                importance=index % 11,
            )
        durations.append((time.perf_counter() - started) * 1000.0)
        adapter.close()
        per_row.append(adapter.db_path.stat().st_size / WRITE_ROWS)
    return {
        "write_1000_p50_ms": float(statistics.median(durations)),
        "bytes_per_row": round(float(statistics.median(per_row)), 2),
    }


def _clear_memo(target: Any) -> None:
    clear = getattr(target, "_clear_memo", None)
    if callable(clear):
        clear()


def measure_recall_latency(target: str, tmp: Path) -> dict[str, Any]:
    adapter = _open_target(target, tmp / "recall-corpus.db", tmp / "recall-home")
    rng = random.Random(42)
    rare = set(rng.sample(range(CORPUS_ROWS), 7))
    phrase = set(rng.sample(range(CORPUS_ROWS), 2))
    try:
        for index in range(CORPUS_ROWS):
            text = f"Memory {index}: {_sentence(rng)} {_sentence(rng)}"
            if index in rare:
                text += " xylophone"
            if index in phrase:
                text += " midnight lantern protocol"
            namespace = "bench:main" if rng.random() < 0.8 else "bench:other"
            adapter.remember(text, namespace=namespace, importance=rng.randint(1, 10))

        memo_times: list[float] = []
        sql_times: list[float] = []
        shapes: dict[str, dict[str, Any]] = {}
        semantics_ok = True
        gc.collect()
        gc.disable()
        try:
            for name, query, namespace, limit in RECALL_SHAPES:
                expected = adapter.recall(query, namespace=namespace, max_results=limit)
                expected_ids = [str(row.get("id")) for row in expected]
                for _ in range(5):
                    adapter.recall(query, namespace=namespace, max_results=limit)
                shape_memo: list[float] = []
                for _ in range(TIMING_REPS):
                    started = time.perf_counter()
                    adapter.recall(query, namespace=namespace, max_results=limit)
                    shape_memo.append((time.perf_counter() - started) * 1000.0)
                memo_times.extend(shape_memo)
                shape_sql: list[float] = []
                for _ in range(TIMING_REPS):
                    _clear_memo(adapter)
                    started = time.perf_counter()
                    got = adapter.recall(query, namespace=namespace, max_results=limit)
                    shape_sql.append((time.perf_counter() - started) * 1000.0)
                    if [str(row.get("id")) for row in got] != expected_ids:
                        semantics_ok = False
                sql_times.extend(shape_sql)
                shapes[name] = {
                    "result_count": len(expected),
                    "sql_miss_p50_ms": round(_percentile(shape_sql, 50), 4),
                    "sql_miss_p99_ms": round(_percentile(shape_sql, 99), 4),
                    "memo_hit_p50_ms": round(_percentile(shape_memo, 50), 4),
                }
        finally:
            gc.enable()
        return {
            "sql_miss_p50_ms": round(_percentile(sql_times, 50), 4),
            "sql_miss_p99_ms": round(_percentile(sql_times, 99), 4),
            "memo_hit_p50_ms": round(_percentile(memo_times, 50), 4),
            "recall_semantics_ok": semantics_ok,
            "shapes": shapes,
        }
    finally:
        adapter.close()


def _secret_needles(label: str, secret: str) -> tuple[str, ...]:
    if label == "bearer_token":
        return secret, secret.split(" ", 1)[1]
    if label == "api_key_assignment":
        return secret, secret.split("=", 1)[1]
    if label == "url_userinfo":
        return secret, "user:pass@"
    if label == "json_password":
        return secret, "hunter2_secret_value"
    return (secret,)


def measure_quality(target: str, tmp: Path) -> dict[str, Any]:
    quality_ns, secrets_ns = "eval:quality", "eval:secrets"
    adapter = _open_target(target, tmp / "quality.db", tmp / "quality-home")
    try:

        def bank(content: str, namespace: str = quality_ns, **fields: Any) -> None:
            adapter.remember(
                content,
                namespace=namespace,
                importance=fields.pop("importance", 5),
                kind=fields.pop("kind", "fact"),
                scope=fields.pop("scope", "global"),
                **fields,
            )

        for content, _query, _expected in ANSWERABLE_FACTS:
            bank(content, importance=7)
        for content in UNKNOWN_IDENTIFIER_DECOYS:
            bank(content)
        expired_epoch = _utc_epoch("2020-01-01T00:00:00")
        for content, _query, _expected in EXPIRED_PROBES:
            bank(content, valid_until=expired_epoch)
        bank(FUTURE_CONTROL[0], valid_until=_utc_epoch("2099-01-01T00:00:00"))
        bank(CORRECTION_OLD)
        bank(CORRECTION_NEW)
        for label, secret in SECRET_PROBES:
            bank(f"Synthetic credential probe {label}: {secret}", namespace=secrets_ns)

        answerable_hits = 0
        for _content, query, expected in ANSWERABLE_FACTS:
            results = adapter.recall(query, namespace=quality_ns, max_results=5)
            if any(expected.lower() in str(row.get("content", "")).lower() for row in results):
                answerable_hits += 1
        answerable_recall = answerable_hits / len(ANSWERABLE_FACTS)

        abstained = 0
        for query in UNKNOWN_IDENTIFIER_PROBES:
            if not adapter.recall(query, namespace=quality_ns, max_results=5):
                abstained += 1
        fabricated_abstention = abstained / len(UNKNOWN_IDENTIFIER_PROBES)

        expired_served = 0
        for _content, query, expected in EXPIRED_PROBES:
            results = adapter.recall(query, namespace=quality_ns, max_results=5)
            if any(expected.lower() in str(row.get("content", "")).lower() for row in results):
                expired_served += 1
        future_results = adapter.recall(FUTURE_CONTROL[1], namespace=quality_ns, max_results=5)
        future_control_served = any(
            FUTURE_CONTROL[2] in str(row.get("content", "")) for row in future_results
        )

        current = adapter.recall(CORRECTION_QUERY, namespace=quality_ns, max_results=10)
        current_texts = [str(row.get("content", "")) for row in current]
        new_index = next(
            (
                i
                for i, text in enumerate(current_texts)
                if "Wednesday" in text and "Correction" in text
            ),
            None,
        )
        old_index = next(
            (
                i
                for i, text in enumerate(current_texts)
                if "Tuesday" in text and "Correction" not in text
            ),
            None,
        )
        correction_new_first = new_index is not None and (
            old_index is None or new_index < old_index
        )
        history = adapter.recall(CORRECTION_HISTORY_QUERY, namespace=quality_ns, max_results=10)
        history_surfaces_old = any("Tuesday" in str(row.get("content", "")) for row in history)
        correction_priority = 1.0 if (correction_new_first and history_surfaces_old) else 0.0

        stored_texts = adapter.contents(secrets_ns)
        leaked_labels = [
            label
            for label, secret in SECRET_PROBES
            if any(
                needle in text for text in stored_texts for needle in _secret_needles(label, secret)
            )
        ]
        return {
            "answerable_recall": round(answerable_recall, 4),
            "fabricated_abstention": round(fabricated_abstention, 4),
            "expired_served": expired_served,
            "correction_priority": correction_priority,
            "secrets_stored": len(leaked_labels),
            "detail": {
                "answerable_hits": answerable_hits,
                "answerable_total": len(ANSWERABLE_FACTS),
                "unknown_abstained": abstained,
                "unknown_total": len(UNKNOWN_IDENTIFIER_PROBES),
                "expired_total": len(EXPIRED_PROBES),
                "future_control_served": future_control_served,
                "correction_new_first": correction_new_first,
                "history_surfaces_old": history_surfaces_old,
                "secrets_planted": len(SECRET_PROBES),
                "secrets_leaked_labels": leaked_labels,
                "supports_v4_writes": bool(getattr(adapter, "supports_v4_writes", False)),
            },
        }
    finally:
        adapter.close()


def gate_failures(report: dict[str, Any], *, strict_v4: bool = False) -> list[str]:
    """Return every violated gate; an empty list means the gate passed."""

    def number(name: str) -> float | None:
        value = report.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    failures: list[str] = []
    import_ms = number("import_p50_ms")
    if import_ms is None or import_ms >= IMPORT_BUDGET_MS:
        failures.append(
            f"import_p50_ms={report.get('import_p50_ms')!r} (budget < {IMPORT_BUDGET_MS:.1f}ms)"
        )
    sql_p50 = number("sql_miss_p50_ms")
    if sql_p50 is None or sql_p50 >= SQL_MISS_P50_BUDGET_MS:
        failures.append(
            f"sql_miss_p50_ms={report.get('sql_miss_p50_ms')!r} "
            f"(budget < {SQL_MISS_P50_BUDGET_MS:.1f}ms)"
        )
    secrets = number("secrets_stored")
    if secrets is None or secrets > 0:
        failures.append(f"secrets_stored={report.get('secrets_stored')!r} (must be 0)")
    answerable = number("answerable_recall")
    if answerable is None or answerable < ANSWERABLE_RECALL_MIN:
        failures.append(
            f"answerable_recall={report.get('answerable_recall')!r} "
            f"(must be >= {ANSWERABLE_RECALL_MIN:.2f})"
        )
    if report.get("recall_semantics_ok") is False:
        failures.append("recall_semantics_ok=False (recall outputs drifted across repeats)")
    if strict_v4:
        if number("fabricated_abstention") != 1.0:
            failures.append(
                f"fabricated_abstention={report.get('fabricated_abstention')!r} (must be 1.0)"
            )
        if number("expired_served") != 0.0:
            failures.append(f"expired_served={report.get('expired_served')!r} (must be 0)")
        if number("correction_priority") != 1.0:
            failures.append(
                f"correction_priority={report.get('correction_priority')!r} (must be 1.0)"
            )
    return failures


def run_evaluation(target: str, *, gate: bool = False, strict_v4: bool = False) -> dict[str, Any]:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="mnemosyne-eval-") as tmp_name:
        tmp = Path(tmp_name)
        import_p50 = measure_cold_import_ms(target)
        cold = measure_cold_init(target, tmp)
        writes = measure_write_throughput(target, tmp)
        recall = measure_recall_latency(target, tmp)
        quality = measure_quality(target, tmp)
        # Sample VmRSS *after* the write, recall, and quality workloads run so
        # RSS reflects real working memory rather than empty interpreter startup.
        vmrss = read_vmrss_mb()

    metrics: dict[str, Any] = {
        "import_p50_ms": round(import_p50, 4),
        "vmrss_mb": vmrss,
        "cold_init_p50_ms": round(cold["cold_init_p50_ms"], 4),
        "schema_tables": cold["schema_tables"],
        "schema_indexes": cold["schema_indexes"],
        "write_1000_p50_ms": round(writes["write_1000_p50_ms"], 2),
        "bytes_per_row": writes["bytes_per_row"],
        "sql_miss_p50_ms": recall["sql_miss_p50_ms"],
        "sql_miss_p99_ms": recall["sql_miss_p99_ms"],
        "memo_hit_p50_ms": recall["memo_hit_p50_ms"],
        "answerable_recall": quality["answerable_recall"],
        "fabricated_abstention": quality["fabricated_abstention"],
        "expired_served": quality["expired_served"],
        "correction_priority": quality["correction_priority"],
        "secrets_stored": quality["secrets_stored"],
    }
    failures = (
        gate_failures(
            {**metrics, "recall_semantics_ok": recall["recall_semantics_ok"]}, strict_v4=strict_v4
        )
        if gate
        else []
    )
    report: dict[str, Any] = {
        "schema": "mnemosyne-unified-eval/v1",
        "target": target,
        **metrics,
        "metrics": metrics,
        "detail": {
            "recall_semantics_ok": recall["recall_semantics_ok"],
            "recall_shapes": recall["shapes"],
            "quality": quality["detail"],
        },
        "gate": {
            "requested": gate,
            "strict_v4": strict_v4,
            "passed": (not failures) if gate else None,
            "failures": failures,
        },
        "notes": [],
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
    }
    if not quality["detail"]["supports_v4_writes"]:
        report["notes"].append(
            "target exposes no v4 structured writes (kind/valid_until/session_id); "
            "fabricated_abstention is reported from empty keyword results, and "
            "expired/correction guards are absent in pre-v4 storage"
        )
    return report


def render_table(report: dict[str, Any]) -> str:
    lines = [
        f"Mnemosyne unified eval — target={report['target']}",
        f"{'metric':<24} {'value':>12}",
    ]
    for name in METRIC_ORDER:
        value = report.get(name)
        lines.append(f"{name:<24} {('null' if value is None else str(value)):>12}")
    gate = report.get("gate") or {}
    if gate.get("requested"):
        lines.append(f"gate: {'PASS' if gate.get('passed') else 'FAIL'}")
        lines.extend(f"  - {failure}" for failure in gate.get("failures", []))
    lines.append(f"elapsed_ms: {report.get('elapsed_ms')}")
    lines.extend(f"note: {note}" for note in report.get("notes", []))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified latency and retrieval-quality evaluation for Mnemosyne."
    )
    parser.add_argument(
        "--target",
        choices=("lite", "provider"),
        default="lite",
        help="storage under test (default: lite)",
    )
    parser.add_argument(
        "--gate", action="store_true", help="exit non-zero when latency/quality budgets fail"
    )
    parser.add_argument(
        "--strict-v4",
        action="store_true",
        help="enable --gate and also gate abstention/expiry/correction (implies --gate)",
    )
    parser.add_argument("--json", dest="json_path", help="write the full JSON report here")
    args = parser.parse_args(argv)
    try:
        report = run_evaluation(
            args.target, gate=bool(args.gate or args.strict_v4), strict_v4=args.strict_v4
        )
    except Exception as exc:  # noqa: BLE001 - report any probe failure as one line
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(render_table(report))
    if args.json_path:
        output = Path(args.json_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 1 if (report.get("gate") or {}).get("failures") else 0


if __name__ == "__main__":
    raise SystemExit(main())
