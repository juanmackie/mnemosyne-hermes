"""Real-engine regression for vector coverage, backfill, orphans and rowid reuse.

Covers the audited engine fixes for #67 and the diagnose half of #65:

* #67 coverage -- the working-memory denominator is every ``working_memory``
  row, so rows with no vector at all are a reported gap (``unembedded``), and
  ``status`` can no longer read ``complete`` while one exists.
* #67 backfill -- ``backfill_missing_embeddings`` embeds the missing rows
  through ``db_path``, in batches, without rewriting any ``content``, and can
  re-embed rows left behind by a previous embedding model.
* #67 orphans -- ``sweep_orphan_vectors`` removes only rows with no owner from
  ``vec_working``, ``vec_episodes`` and ``memory_embeddings``, idempotently,
  and ``_trim_working_memory`` no longer leaves those orphans behind.
* #67 rowid reuse -- a recycled ``working_memory`` rowid never inherits the
  vector of the row that previously held it.
* #65 diagnose -- a store whose majority of vectors came from another model
  fails ``embedding_model_match`` and says how to repair it.

The test reconstructs an isolated copy from the audited engine originals,
applies the repository patches, and runs each scenario in a subprocess with a
deterministic embedding stub (content-hashed vectors, no model download, no
network). It never imports the engine into this process and never writes to an
installed package or a user's memory store.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
from collections.abc import Iterator

import pytest
import support

ROOT = pathlib.Path(__file__).resolve().parents[1]
MAINTAIN = ROOT / "scripts" / "maintenance" / "mnemosyne-maintain.py"


def _engine_test_helpers():
    """Reuse the overlay reconstruction the calibrated-vector lane already has."""
    path = ROOT / "tests" / "test_engine_vector_scoring_and_dedup.py"
    spec = importlib.util.spec_from_file_location("_engine_vector_scoring_helpers", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HELPERS = _engine_test_helpers()


CHILD = r'''
import datetime
import hashlib
import json
import os
import sys

import numpy as np

overlay, scratch_root, scenario = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, overlay)
os.environ["MNEMOSYNE_DATA_DIR"] = os.path.join(scratch_root, "data")
os.environ["HERMES_HOME"] = os.path.join(scratch_root, "hermes")
os.environ["MNEMOSYNE_FASTEMBED_CACHE_DIR"] = os.path.join(scratch_root, "no-model-cache")
os.environ["MNEMOSYNE_EMBEDDING_DIM"] = "384"
os.environ["MNEMOSYNE_AUTO_MIGRATE"] = "0"
os.environ["MNEMOSYNE_VEC_TYPE"] = "int8"
for _name in ("MNEMOSYNE_WM_MAX_ITEMS", "MNEMOSYNE_RECALL_SCORE_FLOOR"):
    os.environ.pop(_name, None)

DIM = 384


class Stub:
    """Deterministic embeddings: same text always yields the same vector."""

    enabled = False

    @classmethod
    def vector(cls, text):
        seed = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], 16) % (2 ** 32)
        value = np.random.default_rng(seed).normal(size=DIM).astype(np.float32)
        return value / float(np.linalg.norm(value))

    @classmethod
    def install(cls):
        from mnemosyne.core import embeddings
        embeddings.available = lambda: cls.enabled
        embeddings.embed = lambda texts: np.array(
            [cls.vector(text) for text in texts], dtype=np.float32
        )
        embeddings.embed_query = lambda text: cls.vector(text)
        embeddings.serialize = lambda vector: json.dumps(
            np.asarray(vector, dtype=np.float32).tolist()
        )


Stub.install()

import mnemosyne.core.beam as beam
from mnemosyne import diagnose
from mnemosyne.core.beam import BeamMemory

INSERT_WORKING = """
    INSERT INTO working_memory (id, content, source, timestamp, session_id, metadata_json)
    VALUES (?, ?, 'conversation', ?, 'coverage', '{}')
"""
INSERT_EPISODIC = """
    INSERT INTO episodic_memory (id, content, source, timestamp, session_id, metadata_json)
    VALUES (?, ?, 'sleep_consolidation', ?, 'coverage', '{}')
"""


def store_path(name):
    return os.path.join(scratch_root, name + ".db")


def memory(name):
    return BeamMemory(session_id="coverage", db_path=store_path(name), seed_config=False)


def now():
    return datetime.datetime.now().isoformat()


def store_working(conn, prefix, count):
    conn.executemany(
        INSERT_WORKING,
        [(f"{prefix}-{i}", f"{prefix} fact {i} about orion", now()) for i in range(count)],
    )
    conn.commit()


def store_episodic(conn, prefix, count):
    conn.executemany(
        INSERT_EPISODIC,
        [(f"{prefix}-{i}", f"{prefix} summary {i} about orion", now()) for i in range(count)],
    )
    conn.commit()


def embed_working(conn, prefix, count):
    """Write real vectors through the engine's own write helper."""
    Stub.enabled = True
    for index in range(count):
        text = f"{prefix} fact {index} about orion"
        beam._store_working_embedding(conn, f"{prefix}-{index}", Stub.vector(text).tolist())
    conn.commit()


def counts(conn, table):
    return int(conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0])


def scenario_coverage_denominator():
    """#67 items 1 and 5: the denominator is every working row."""
    mem = memory("coverage")
    conn = mem.conn
    store_working(conn, "embed", 300)
    store_working(conn, "plain", 301)
    embed_working(conn, "embed", 300)

    coverage = beam.vec_working_coverage(conn)
    assert coverage["vec_working_available"], coverage
    assert coverage["working_memory_rows"] == 601, coverage
    assert coverage["working_embedding_rows"] == 300, coverage
    assert coverage["embedded"] == 300, coverage
    assert coverage["unembedded"] == 301, coverage
    assert coverage["unbackfillable"] == 301, coverage
    assert coverage["missing_vec_working_rows"] == 0, coverage
    assert coverage["status"] == "partial", coverage
    # Episodic coverage is reported on the same pass.
    assert coverage["episodic_memory_rows"] == 0, coverage
    assert coverage["missing_vec_episodes_rows"] == 0, coverage
    assert coverage["orphan_vec_episodes_rows"] == 0, coverage

    # #67 item 3: the repair plan names what mirroring cannot fix.
    dry = beam.repair_vec_working(conn, dry_run=True)
    assert dry["status"] == "dry_run", dry
    assert dry["inserted"] == 0, dry
    assert dry["unbackfillable"] == 301, dry
    assert counts(conn, "memory_embeddings") == 300, "dry run must not write"

    summary = diagnose.run_diagnostics(
        db_path=store_path("coverage"),
        seed_config=False,
        log_dir=os.path.join(scratch_root, "logs"),
    )
    entries = {entry["check"]: entry["status"] for entry in summary["entries"]}
    assert entries["vec_working_unembedded"] == "301", entries
    assert entries["vec_working_unbackfillable"] == "301", entries
    assert entries["vec_working_status"] == "partial", entries
    assert any("no embedding vector" in finding for finding in summary["key_findings"]), (
        summary["key_findings"]
    )
    print("scenario coverage_denominator: ok")


def scenario_backfill():
    """#67 item 3 and #65 item 2: embed the gaps, idempotently, content intact."""
    mem = memory("backfill")
    conn = mem.conn
    store_working(conn, "embed", 5)
    store_working(conn, "plain", 7)
    embed_working(conn, "embed", 5)
    store_episodic(conn, "episode", 3)
    before = {
        "working": dict(conn.execute("SELECT id, content FROM working_memory").fetchall()),
        "episodic": dict(conn.execute("SELECT id, content FROM episodic_memory").fetchall()),
    }

    plan = beam.backfill_missing_embeddings(conn=conn, dry_run=True)
    assert plan["status"] == "dry_run", plan
    assert plan["working_missing"] == 7, plan
    assert plan["working_mismatched"] == 0, plan
    assert plan["episodic_missing"] == 3, plan
    assert counts(conn, "memory_embeddings") == 5, "dry run must not write"

    result = beam.backfill_missing_embeddings(conn=conn, batch_size=4)
    assert result["status"] == "backfilled", result
    assert result["working_backfilled"] == 7, result
    assert result["episodic_backfilled"] == 3, result
    coverage = result["after"]
    assert coverage["unembedded"] == 0, coverage
    assert coverage["missing_vec_episodes_rows"] == 0, coverage
    assert coverage["status"] == "complete", coverage
    assert result["before"]["unembedded"] == 7, result["before"]
    assert beam.vec_working_coverage(conn)["unembedded"] == 0

    # Content is never rewritten by an embedding pass.
    assert dict(conn.execute("SELECT id, content FROM working_memory").fetchall()) == before["working"]
    assert dict(conn.execute("SELECT id, content FROM episodic_memory").fetchall()) == before["episodic"]
    assert counts(conn, "vec_episodes") == 3

    again = beam.backfill_missing_embeddings(conn=conn)
    assert again["working_backfilled"] == 0, again
    assert again["episodic_backfilled"] == 0, again

    # A vector from another model is only replaced on request.
    conn.execute(
        "UPDATE memory_embeddings SET model = 'other/model' WHERE memory_id IN "
        "(SELECT memory_id FROM memory_embeddings ORDER BY memory_id LIMIT 4)"
    )
    conn.commit()
    plan = beam.backfill_missing_embeddings(conn=conn, dry_run=True)
    assert plan["working_mismatched"] == 4, plan
    assert plan["working_missing"] == 0, plan
    untouched = beam.backfill_missing_embeddings(conn=conn)
    assert untouched["working_backfilled"] == 0, untouched
    fixed = beam.backfill_missing_embeddings(conn=conn, include_mismatched_model=True)
    assert fixed["working_backfilled"] == 4, fixed
    models = dict(conn.execute("SELECT model, COUNT(*) FROM memory_embeddings GROUP BY model").fetchall())
    assert models == {beam._embeddings._DEFAULT_MODEL: 12}, models

    # The db_path entry point (what the maintenance probe calls) resolves an
    # existing store and refuses a missing one without creating it.
    reopened = beam.backfill_missing_embeddings(db_path=store_path("backfill"))
    assert reopened["status"] == "backfilled", reopened
    missing = os.path.join(scratch_root, "absent.db")
    try:
        beam.backfill_missing_embeddings(db_path=missing)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("backfill must refuse a store that does not exist")
    assert not os.path.exists(missing), "backfill must never create a store"
    print("scenario backfill: ok")


def scenario_orphan_sweep():
    """#67 item 4: sweep removes orphans only, then has nothing left to do."""
    mem = memory("orphans")
    conn = mem.conn
    store_working(conn, "live", 5)
    store_episodic(conn, "live", 2)
    embed_working(conn, "live", 5)
    Stub.enabled = True
    for rowid in (1, 2):
        beam._vec_table_insert(conn, "vec_episodes", rowid, Stub.vector(f"live summary {rowid - 1} about orion").tolist())
    conn.commit()

    # One orphan per store: a vec0 rowid with no memory row, and an embedding
    # whose memory id is gone.
    beam._vec_table_insert(conn, "vec_working", 9001, Stub.vector("ghost working").tolist())
    beam._vec_table_insert(conn, "vec_episodes", 9002, Stub.vector("ghost episode").tolist())
    conn.execute(
        "INSERT INTO memory_embeddings (memory_id, embedding_json, model) VALUES ('ghost', '[0.0]', 'x')"
    )
    conn.commit()
    snapshot = {
        "vec_working": counts(conn, "vec_working"),
        "vec_episodes": counts(conn, "vec_episodes"),
        "memory_embeddings": counts(conn, "memory_embeddings"),
    }

    dry = beam.sweep_orphan_vectors(conn=conn, dry_run=True)
    assert dry["status"] == "dry_run", dry
    assert dry["vec_working_deleted"] == 1, dry
    assert dry["vec_episodes_deleted"] == 1, dry
    assert dry["memory_embeddings_deleted"] == 1, dry
    assert {table: counts(conn, table) for table in snapshot} == snapshot, "dry run must not delete"

    swept = beam.sweep_orphan_vectors(conn=conn)
    assert swept["status"] == "swept", swept
    assert swept["vec_working_deleted"] == 1, swept
    assert swept["vec_episodes_deleted"] == 1, swept
    assert swept["memory_embeddings_deleted"] == 1, swept
    # Live rows keep their vectors; the orphans are gone.
    assert counts(conn, "vec_working") == 5
    assert counts(conn, "vec_episodes") == 2
    assert counts(conn, "memory_embeddings") == 5
    assert counts(conn, "working_memory") == 5
    assert conn.execute("SELECT COUNT(*) FROM memory_embeddings WHERE memory_id = 'ghost'").fetchone()[0] == 0

    again = beam.sweep_orphan_vectors(db_path=store_path("orphans"))
    assert again["vec_working_deleted"] == 0, again
    assert again["vec_episodes_deleted"] == 0, again
    assert again["memory_embeddings_deleted"] == 0, again
    coverage = beam.vec_working_coverage(conn)
    assert coverage["orphan_vec_working_rows"] == 0, coverage
    assert coverage["orphan_memory_embeddings_rows"] == 0, coverage
    print("scenario orphan_sweep: ok")


def scenario_trim_and_rowid_reuse():
    """#67 items 4 and 6: a bulk delete cascades, and a recycled rowid is clean."""
    mem = memory("trim")
    conn = mem.conn
    beam.WORKING_MEMORY_MAX_ITEMS = 3
    store_working(conn, "trim", 8)
    embed_working(conn, "trim", 8)
    assert counts(conn, "vec_working") == 8

    mem._trim_working_memory()
    assert counts(conn, "working_memory") == 3, counts(conn, "working_memory")
    coverage = beam.vec_working_coverage(conn)
    assert coverage["orphan_vec_working_rows"] == 0, coverage
    assert coverage["orphan_memory_embeddings_rows"] == 0, coverage
    assert counts(conn, "vec_working") == 3
    assert counts(conn, "memory_embeddings") == 3
    # The rows that survived the trim keep usable vectors.
    assert coverage["unembedded"] == 0, coverage
    assert coverage["status"] == "complete", coverage

    # Rowid reuse: delete the highest rowid, leave a vector parked there, then
    # insert a new row with embeddings off. The new row must not inherit it.
    beam.WORKING_MEMORY_MAX_ITEMS = 10000
    victim = conn.execute(
        "SELECT id, rowid FROM working_memory ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    conn.execute("DELETE FROM working_memory WHERE id = ?", (victim["id"],))
    conn.execute("DELETE FROM memory_embeddings WHERE memory_id = ?", (victim["id"],))
    conn.commit()
    Stub.enabled = True
    beam._vec_table_insert(conn, "vec_working", int(victim["rowid"]), Stub.vector("stale text").tolist())
    conn.commit()
    assert conn.execute(
        "SELECT COUNT(*) FROM vec_working WHERE rowid = ?", (int(victim["rowid"]),)
    ).fetchone()[0] == 1

    Stub.enabled = False
    new_id = mem.remember("brand new fact with no vector available")
    reused = conn.execute("SELECT rowid FROM working_memory WHERE id = ?", (new_id,)).fetchone()[0]
    assert reused == victim["rowid"], (reused, victim["rowid"])
    assert conn.execute(
        "SELECT COUNT(*) FROM vec_working WHERE rowid = ?", (reused,)
    ).fetchone()[0] == 0, "a reused rowid must not inherit the previous row's vector"
    assert conn.execute(
        "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id = ?", (new_id,)
    ).fetchone()[0] == 0
    print("scenario trim_and_rowid_reuse: ok")


def scenario_diagnose_model_mismatch():
    """#65 item 1: a majority of vectors from another model fails loudly."""
    mem = memory("models")
    conn = mem.conn
    store_working(conn, "row", 6)
    embed_working(conn, "row", 6)
    conn.execute(
        "UPDATE memory_embeddings SET model = 'other/model' WHERE memory_id IN "
        "('row-0', 'row-1', 'row-2', 'row-3')"
    )
    conn.commit()

    summary = diagnose.run_diagnostics(
        db_path=store_path("models"),
        seed_config=False,
        log_dir=os.path.join(scratch_root, "logs"),
    )
    entries = {entry["check"]: entry for entry in summary["entries"]}
    assert entries["embedding_model_match"]["status"] == "ERROR", entries["embedding_model_match"]
    assert summary["checks_failed"] >= 1, summary["checks_failed"]
    finding = " ".join(summary["key_findings"])
    assert "wrong model" in finding, summary["key_findings"]
    assert "other/model" in finding, summary["key_findings"]
    assert "backfill --include-mismatched-model" in finding, summary["key_findings"]

    # ... and the repair that finding names actually clears the check.
    repaired = beam.backfill_missing_embeddings(conn=conn, include_mismatched_model=True)
    assert repaired["working_backfilled"] == 4, repaired
    summary = diagnose.run_diagnostics(
        db_path=store_path("models"),
        seed_config=False,
        log_dir=os.path.join(scratch_root, "logs"),
    )
    entries = {entry["check"]: entry for entry in summary["entries"]}
    assert entries["embedding_model_match"]["status"] == "OK", entries["embedding_model_match"]
    assert not any("wrong model" in finding for finding in summary["key_findings"]), (
        summary["key_findings"]
    )
    print("scenario diagnose_model_mismatch: ok")


def scenario_seed_for_maintenance():
    """A store the maintenance CLI can plan against, with gaps left in place."""
    mem = BeamMemory(session_id="coverage", db_path=os.path.join(scratch_root, "mnemosyne.db"), seed_config=False)
    conn = mem.conn
    store_working(conn, "plain", 7)
    store_episodic(conn, "episode", 3)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.commit()
    conn.close()
    print("scenario seed_for_maintenance: ok")


SCENARIOS = {name[len("scenario_"):]: value for name, value in list(globals().items())
             if name.startswith("scenario_") and callable(value)}
SCENARIOS[scenario]()
'''


@pytest.fixture(scope="module")
def engine_overlay() -> Iterator[pathlib.Path]:
    source = HELPERS._engine_package_root()
    if source is None:
        if os.environ.get("MNEMOSYNE_REQUIRE_ENGINE") == "1":
            raise AssertionError("vector coverage test requires mnemosyne-memory")
        pytest.skip("mnemosyne-memory is not importable")
    if importlib.util.find_spec("sqlite_vec") is None:
        if os.environ.get("MNEMOSYNE_REQUIRE_ENGINE") == "1":
            raise AssertionError("vector coverage test requires sqlite-vec")
        pytest.skip("sqlite-vec is not importable")
    with tempfile.TemporaryDirectory(prefix="mnemosyne-vector-coverage-") as temp:
        yield HELPERS._reconstruct_engine_overlay(source, pathlib.Path(temp))


def _run_scenario(overlay: pathlib.Path, scenario: str, scratch: pathlib.Path) -> str:
    result = subprocess.run(
        [sys.executable, "-c", CHILD, str(overlay), str(scratch), scenario],
        text=True,
        capture_output=True,
        timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"scenario {scenario}: ok" in result.stdout, result.stdout
    return result.stdout


def test_working_coverage_denominator_counts_every_working_row(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "coverage_denominator", tmp_path)


def test_backfill_embeds_gaps_without_rewriting_content(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "backfill", tmp_path)


def test_sweep_orphan_vectors_removes_only_orphans(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "orphan_sweep", tmp_path)


def test_trim_cascade_and_rowid_reuse_safety(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "trim_and_rowid_reuse", tmp_path)


def test_diagnose_fails_loudly_on_embedding_model_mismatch(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "diagnose_model_mismatch", tmp_path)


def test_maintenance_backfill_dry_run_uses_the_patched_engine(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """#67 item 3 end to end: the scheduler's command reaches the real engine."""
    _run_scenario(engine_overlay, "seed_for_maintenance", tmp_path)
    db = tmp_path / "mnemosyne.db"
    assert db.is_file()

    bin_dir = pathlib.Path(sys.executable).parent
    engine = bin_dir / ("mnemosyne.exe" if os.name == "nt" else "mnemosyne")
    if not support.require(
        engine.is_file(), f"the engine CLI is not installed beside {sys.executable}"
    ):
        return

    result = subprocess.run(
        [
            sys.executable,
            str(MAINTAIN),
            "backfill",
            "--db-path",
            str(db),
            "--dry-run",
            "--verbose",
        ],
        text=True,
        capture_output=True,
        timeout=300,
        env={
            **os.environ,
            "MNEMOSYNE_CLI": str(engine),
            "PYTHONPATH": str(engine_overlay)
            + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # Native libraries log to stdout after the payload, so find the line rather
    # than assuming the last one is JSON.
    payload = next((line for line in result.stdout.splitlines() if "backfill: " in line), "")
    assert payload, result.stdout + result.stderr
    planned = json.loads(payload.split("backfill: ", 1)[1])["result"]
    assert planned["status"] == "dry_run", planned
    assert planned["working_missing"] == 7, planned
    assert planned["episodic_missing"] == 3, planned


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
