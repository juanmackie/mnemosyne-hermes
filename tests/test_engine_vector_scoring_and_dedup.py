"""Real-engine regression for calibrated vector scores and cross-tier dedup.

Covers three audited engine fixes:

* #65 -- a working-memory row found only by the vector voice must be a recall
  candidate, the configured ``vec_weight`` must move working-memory ranking,
  and the polyphonic vector voice must use the same calibrated similarity.
* #66 -- episodic ``dense_score`` must be a calibrated cosine, not a min-max
  ratio over the current candidate set, so it does not change with ``top_k``
  and can be compared between the working and episodic tiers.
* #68 -- a summary may stand in for its source only when it is a verified,
  single-fact, non-``[pending-ingest]`` summary that beats the source by more
  than 0.05; ``explain`` must report the decision.
* Scoped vector recall and the vec0 ``k`` ceiling -- a visibility-scoped query
  returns ``k`` of the *visible* rows instead of ``k`` of the whole store, an
  explicit ``k`` above vec0's 4096 ceiling keeps its candidates, and the
  bounded recall attribution leaves the connection's durability mode intact.

The test reconstructs an isolated copy from the audited engine originals,
applies the repository patches, and runs each scenario in a subprocess with a
deterministic embedding stub. It therefore needs no model download, never
imports the engine into this process, and never writes to an installed package
or a user's memory store.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PATCH_ROOT = ROOT / "integrations" / "engine-patches"
BACKUP_SUFFIX = ".mnemosyne-hermes-original"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _engine_package_root() -> pathlib.Path | None:
    explicit = os.environ.get("MNEMOSYNE_TEST_ENGINE_ROOT")
    if explicit:
        root = pathlib.Path(explicit).resolve()
        return root if (root / "core" / "beam.py").is_file() else None
    spec = importlib.util.find_spec("mnemosyne")
    locations = spec.submodule_search_locations if spec else None
    if not locations:
        return None
    root = pathlib.Path(next(iter(locations))).resolve()
    return root if (root / "core" / "beam.py").is_file() else None


def _reconstruct_engine_overlay(source: pathlib.Path, destination: pathlib.Path) -> pathlib.Path:
    """Copy audited originals into a temporary package and apply repo patches."""
    manifest = json.loads((PATCH_ROOT / "manifest.json").read_text(encoding="utf-8"))
    overlay_root = destination / "overlay"
    package = overlay_root / "mnemosyne"
    shutil.copytree(
        source,
        package,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    for relative, entry in manifest["files"].items():
        original_path = source / relative
        backup = original_path.with_name(original_path.name + BACKUP_SUFFIX)
        if backup.is_file():
            original = backup.read_bytes()
            if _digest(original) != entry["original_sha256"]:
                raise AssertionError(f"audited original backup differs: {relative}")
        else:
            original = original_path.read_bytes()
            if _digest(original) != entry["original_sha256"]:
                raise AssertionError(
                    f"cannot reconstruct audited engine original for {relative}; "
                    "set MNEMOSYNE_TEST_ENGINE_ROOT to a package with verified backups"
                )
        (package / relative).write_bytes(original)

    spec = importlib.util.spec_from_file_location(
        "engine_patch_applier", ROOT / "scripts" / "apply_engine_patches.py"
    )
    assert spec is not None and spec.loader is not None
    applier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(applier)
    applier.apply_patches(package)
    return overlay_root


CHILD = r'''
import hashlib
import json
import math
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
os.environ["MNEMOSYNE_POLYPHONIC_RECALL"] = "0"
os.environ["MNEMOSYNE_VEC_TYPE"] = "int8"
for _name in (
    "MNEMOSYNE_RECALL_SCORE_FLOOR",
    "MNEMOSYNE_SLEEP_VERIFY",
    "MNEMOSYNE_SLEEP_DEMOTE_SOURCES",
    "MNEMOSYNE_CROSS_TIER_DEDUP",
):
    os.environ.pop(_name, None)

DIM = 384
QUERY = "orion"
_VECTORS = {}


def _unit(cos):
    """Unit vector whose cosine against the query axis is exactly `cos`."""
    vector = np.zeros(DIM, dtype=np.float32)
    vector[0] = cos
    spread = math.sqrt(max(0.0, 1.0 - cos * cos))
    tail = np.array([0.52, 0.31, 0.61, 0.18, 0.44, 0.27, 0.35, 0.22], dtype=np.float32)
    vector[1:1 + tail.size] = spread * (tail / np.linalg.norm(tail))
    return vector


def _register(text, cos):
    _VECTORS[text] = _unit(cos)


def _vector_for(text):
    registered = _VECTORS.get(text)
    if registered is not None:
        return registered
    seed = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], 16) % (2 ** 32)
    fallback = np.random.default_rng(seed).normal(size=DIM).astype(np.float32)
    return fallback / float(np.linalg.norm(fallback))


def _install_embedding_stub():
    """Deterministic embeddings: no model download, exact chosen cosines."""
    from mnemosyne.core import embeddings

    embeddings.available = lambda: True
    embeddings.embed = lambda texts: np.array([_vector_for(t) for t in texts], dtype=np.float32)
    embeddings.embed_query = lambda text: _vector_for(text)
    embeddings.serialize = lambda vector: json.dumps(
        np.asarray(vector, dtype=np.float32).tolist()
    )


_install_embedding_stub()

import mnemosyne.core.beam as beam
from mnemosyne.core.beam import BeamMemory, _vec_distance_to_cosine


def _memory(name):
    return BeamMemory(
        session_id="calibration",
        db_path=os.path.join(scratch_root, name + ".db"),
        seed_config=False,
    )


def _dense_by_id(memory, query, top_k=10):
    return {row["id"]: row.get("dense_score") for row in memory.recall(query, top_k=top_k)}


def _drop_vector(memory, memory_id, table):
    rowid = memory.conn.execute(
        "SELECT rowid FROM working_memory WHERE id = ?", (memory_id,)
    ).fetchone()["rowid"]
    memory.conn.execute("DELETE FROM %s WHERE rowid = ?" % table, (rowid,))
    memory.conn.execute("DELETE FROM memory_embeddings WHERE memory_id = ?", (memory_id,))
    memory.conn.commit()


def scenario_calibration():
    """#65/#66: one calibrated distance->cosine map for every backend."""
    _register(QUERY, 1.0)
    for dim in (384, 1024):
        # Identical vectors score a true cosine of 1.0 in every branch.
        assert _vec_distance_to_cosine(0.0, "int8", dim) == 1.0
        assert _vec_distance_to_cosine(0.0, "float32", dim) == 1.0
        assert _vec_distance_to_cosine(0.0, "bit", dim) == 1.0
        # int8 stores the bundled unit vector with a 127 scale.
        assert abs(_vec_distance_to_cosine(
            127.0 * math.sqrt(2.0 * (1.0 - 0.9)), "int8", dim) - 0.9) < 1e-9
        # float32 stores the raw L2 distance of unit vectors.
        assert abs(_vec_distance_to_cosine(
            math.sqrt(2.0 * (1.0 - 0.9)), "float32", dim) - 0.9) < 1e-9
        # bit stores the Hamming distance over `dim` sign bits.
        assert abs(_vec_distance_to_cosine(dim / 5.0, "bit", dim) - 0.6) < 1e-9
        assert abs(_vec_distance_to_cosine(dim / 2.0, "bit", dim)) < 1e-9
        # Every branch clamps to the cosine range and ignores negative input.
        assert _vec_distance_to_cosine(-5.0, "int8", dim) == 1.0
        assert _vec_distance_to_cosine(4.0 * 127.0, "int8", dim) == -1.0
        assert _vec_distance_to_cosine(4.0, "float32", dim) == -1.0
        assert _vec_distance_to_cosine(float(dim), "bit", dim) == -1.0
    # An unknown vector type must behave like the float32 branch.
    assert abs(_vec_distance_to_cosine(
        math.sqrt(2.0 * (1.0 - 0.5)), "float16", DIM) - 0.5) < 1e-9

    memory = _memory("calibration")
    angles = (1.0, 0.9, 0.5, 0.0, -0.5)
    for index, cos in enumerate(angles):
        beam._vec_insert(memory.conn, 100 + index, _unit(cos).tolist())
    memory.conn.commit()

    vec_type = beam._effective_vec_type(memory.conn, "vec_episodes")
    assert vec_type == "int8", vec_type
    rows = beam._vec_search(memory.conn, _unit(1.0).tolist(), k=len(angles))
    measured = {
        angles[row["rowid"] - 100]: _vec_distance_to_cosine(row["distance"], vec_type, DIM)
        for row in rows
    }
    for cos in angles:
        assert abs(measured[cos] - cos) <= 0.03, (cos, measured[cos])
        assert -1.0 <= measured[cos] <= 1.0, measured[cos]
    assert measured[1.0] > measured[0.9] > measured[0.5] > measured[0.0] > measured[-0.5]

    memory.conn.execute("CREATE VIRTUAL TABLE calibration_float USING vec0(embedding float32[384])")
    for index, cos in enumerate(angles):
        memory.conn.execute(
            "INSERT INTO calibration_float(rowid, embedding) VALUES (?, ?)",
            (200 + index, json.dumps(_unit(cos).tolist())),
        )
    memory.conn.commit()
    query_json = json.dumps(_unit(1.0).tolist())
    float_rows = memory.conn.execute(
        "SELECT rowid, distance FROM calibration_float WHERE embedding MATCH ? AND k=5 "
        "ORDER BY distance",
        (query_json,),
    ).fetchall()
    for row in float_rows:
        target = angles[row["rowid"] - 200]
        estimated = _vec_distance_to_cosine(row["distance"], "float32", DIM)
        assert abs(estimated - target) <= 0.005, (target, estimated)

    memory.conn.execute("CREATE VIRTUAL TABLE calibration_bit USING vec0(embedding bit[384])")
    dense = np.random.default_rng(11).normal(size=DIM).astype(np.float32)
    dense = dense / float(np.linalg.norm(dense))
    # Sign-bit storage keeps only the sign, so flipping 96 signs of 384 gives a
    # Hamming distance of exactly 96 and a calibrated cosine of 1 - 2*96/384.
    flipped = dense.copy()
    flipped[:96] *= -1.0
    for rowid, vector in ((300, dense), (301, flipped)):
        memory.conn.execute(
            "INSERT INTO calibration_bit(rowid, embedding) VALUES (?, vec_quantize_binary(?))",
            (rowid, json.dumps(vector.tolist())),
        )
    memory.conn.commit()
    bit_rows = memory.conn.execute(
        "SELECT rowid, distance FROM calibration_bit WHERE embedding MATCH "
        "vec_quantize_binary(?) AND k=2 ORDER BY distance",
        (json.dumps(dense.tolist()),),
    ).fetchall()
    bit = {row["rowid"]: _vec_distance_to_cosine(row["distance"], "bit", DIM) for row in bit_rows}
    assert bit[300] == 1.0, bit
    assert abs(bit[301] - 0.5) <= 0.01, bit
    memory.conn.close()


def scenario_episodic_dense():
    """#66: episodic dense_score is a calibrated cosine, invariant to top_k."""
    _register(QUERY, 1.0)
    _register("orion low signal note", 0.20)
    _register("orion high signal note", 0.90)
    memory = _memory("episodic")
    low = memory.consolidate_to_episodic("orion low signal note", [], importance=0.5)
    high = memory.consolidate_to_episodic("orion high signal note", [], importance=0.5)
    targets = {low: 0.20, high: 0.90}

    seen = {}
    for top_k in (5, 20, 100):
        dense = _dense_by_id(memory, QUERY, top_k=top_k)
        assert set(dense) == set(targets), (top_k, dense)
        seen[top_k] = dense
    assert seen[5] == seen[20] == seen[100], seen
    for memory_id, target in targets.items():
        assert abs(seen[20][memory_id] - target) <= 0.03, (memory_id, seen[20][memory_id])
    # The best candidate is not forced to 1.0 by a min-max ratio.
    assert max(seen[20].values()) <= 0.95, seen[20]

    # The same similarity in the working tier reports the same value.
    _register("orion working tier twin", 0.90)
    working = memory.remember("orion working tier twin", importance=0.5, scope="session")
    dense = _dense_by_id(memory, QUERY, top_k=20)
    assert abs(dense[working] - 0.90) <= 0.03, dense[working]
    assert abs(dense[working] - dense[high]) <= 0.02, (dense[working], dense[high])
    memory.conn.close()


def scenario_working_vector():
    """#65: vector-only admission, configured vec_weight, dense_score sentinel."""
    _register(QUERY, 1.0)
    _register("quartz lattice paraphrase", 0.90)
    _register("orion literal note", 0.10)
    memory = _memory("working")
    vector_only = memory.remember("quartz lattice paraphrase", importance=0.4, scope="session")
    literal = memory.remember("orion literal note", importance=0.4, scope="session")

    rows = {row["id"]: row for row in memory.recall(QUERY, top_k=10)}
    assert vector_only in rows, list(rows)
    # Zero lexical overlap: the row survives on the calibrated vector score.
    assert rows[vector_only]["keyword_score"] == 0.0, rows[vector_only]
    assert abs(rows[vector_only]["dense_score"] - 0.90) <= 0.03, rows[vector_only]
    assert abs(rows[literal]["dense_score"] - 0.10) <= 0.03, rows[literal]

    vec_heavy = {
        row["id"]: row["score"]
        for row in memory.recall(
            QUERY, top_k=10, vec_weight=0.95, fts_weight=0.03, importance_weight=0.02
        )
    }
    fts_heavy = {
        row["id"]: row["score"]
        for row in memory.recall(
            QUERY, top_k=10, vec_weight=0.02, fts_weight=0.95, importance_weight=0.03
        )
    }
    # The configured weights now reach working-memory ranking.
    assert vec_heavy[vector_only] > fts_heavy[vector_only] + 0.1, (vec_heavy, fts_heavy)
    assert fts_heavy[literal] > vec_heavy[literal] + 0.1, (vec_heavy, fts_heavy)
    assert vec_heavy[vector_only] > vec_heavy[literal], vec_heavy

    # A row that never entered the vector candidate set reports None, not 0.0.
    _drop_vector(memory, literal, "vec_working")
    rows = {row["id"]: row for row in memory.recall(QUERY, top_k=10)}
    assert literal in rows, list(rows)
    assert rows[literal]["dense_score"] is None, rows[literal]
    assert rows[vector_only]["dense_score"] is not None, rows[vector_only]
    memory.conn.close()


def scenario_dedup():
    """#68: only a verified single-fact summary may replace its source."""
    from mnemosyne.core.recall_diagnostics import RecallExplainTrace

    _register(QUERY, 1.0)
    _register("orion deployment fact", 0.30)
    _register("orion deployment fact alpha summary", 0.95)
    memory = _memory("dedup")
    source = memory.remember("orion deployment fact", importance=0.05, scope="session")
    summary = memory.consolidate_to_episodic(
        "orion deployment fact alpha summary",
        [source],
        importance=1.0,
        metadata={"sleep_coverage_version": 1, "verified": True},
    )

    explained = memory.recall("orion deployment fact alpha", top_k=10, explain=True)
    ids = [row["id"] for row in explained["results"]]
    assert summary in ids, ids
    assert source not in ids, ids
    assert explained["explain"]["dedup_decisions"] == [
        {
            "dropped_wm_id": source,
            "kept_ep_id": summary,
            "reason": "verified_summary_outscored_source",
        }
    ], explained["explain"]["dedup_decisions"]

    def trace():
        return RecallExplainTrace(
            query="q", top_k=10, engine="linear", filters={}, weights={}
        )

    def wm(memory_id, score, keyword=0.0):
        return {"id": memory_id, "tier": "working", "score": score, "keyword_score": keyword}

    def ep(memory_id, score):
        return {"id": memory_id, "tier": "episodic", "score": score, "keyword_score": 0.0}

    legacy = _memory("dedup-legacy")
    first = legacy.remember("orion legacy source one", importance=0.1, scope="session")
    second = legacy.remember("orion legacy source two", importance=0.1, scope="session")

    # A legacy summary carries no coverage metadata, so it never suppresses.
    legacy_ep = legacy.consolidate_to_episodic(
        "orion legacy summary", [first], importance=1.0
    )
    decisions = trace()
    kept = legacy._dedup_cross_tier_summary_links(
        [ep(legacy_ep, 1.0), wm(first, 0.1)], explain_trace=decisions
    )
    assert {row["id"] for row in kept} == {legacy_ep, first}, kept
    assert decisions.dedup_decisions[0]["reason"] == "summary_not_verified"
    assert decisions.dedup_decisions[0]["kept_wm_ids"] == [first]

    # An unverified coverage summary is filtered out; the source survives.
    unverified_ep = legacy.consolidate_to_episodic(
        "orion legacy source one unverified summary",
        [first],
        importance=1.0,
        metadata={"sleep_coverage_version": 1, "verified": False},
    )
    rows = legacy.recall("orion legacy source one unverified", top_k=10)
    recalled = [row["id"] for row in rows]
    assert first in recalled, recalled
    assert unverified_ep not in recalled, recalled

    # Corrupt coverage metadata fails closed the same way.
    corrupt_ep = legacy.consolidate_to_episodic(
        "orion legacy source two corrupt summary",
        [second],
        importance=1.0,
        metadata={"sleep_coverage_version": 1, "verified": True},
    )
    legacy.conn.execute(
        "UPDATE episodic_memory SET metadata_json = ? WHERE id = ?",
        ('{"sleep_coverage_version": 1,', corrupt_ep),
    )
    legacy.conn.commit()
    rows = legacy.recall("orion legacy source two corrupt", top_k=10)
    recalled = [row["id"] for row in rows]
    assert second in recalled, recalled
    assert corrupt_ep not in recalled, recalled

    # A verified [pending-ingest] bundle is not a replacement for a fact.
    bundle = legacy.consolidate_to_episodic(
        "[pending-ingest] orion bundle summary",
        [first],
        importance=1.0,
        metadata={"sleep_coverage_version": 1, "verified": True},
    )
    decisions = trace()
    kept = legacy._dedup_cross_tier_summary_links(
        [ep(bundle, 1.0), wm(first, 0.1)], explain_trace=decisions
    )
    assert {row["id"] for row in kept} == {bundle, first}, kept
    assert decisions.dedup_decisions[0]["reason"] == "pending_ingest_bundle"

    # A verified multi-fact consolidation bundle keeps every covered source.
    multi = legacy.consolidate_to_episodic(
        "orion multi fact summary",
        [first, second],
        source="sleep_consolidation",
        importance=1.0,
        metadata={"sleep_coverage_version": 1, "verified": True},
    )
    decisions = trace()
    kept = legacy._dedup_cross_tier_summary_links(
        [ep(multi, 1.0), wm(first, 0.1), wm(second, 0.1)], explain_trace=decisions
    )
    assert {row["id"] for row in kept} == {multi, first, second}, kept
    assert decisions.dedup_decisions[0]["reason"] == "multi_fact_bundle"
    assert not any("dropped_wm_id" in entry for entry in decisions.dedup_decisions)

    # A verified single-fact summary must beat its source by more than 0.05.
    tight = legacy.consolidate_to_episodic(
        "orion tight summary",
        [first],
        importance=1.0,
        metadata={"sleep_coverage_version": 1, "verified": True},
    )
    decisions = trace()
    kept = legacy._dedup_cross_tier_summary_links(
        [ep(tight, 0.54), wm(first, 0.5)], explain_trace=decisions
    )
    assert [row["id"] for row in kept] == [first], kept
    assert decisions.dedup_decisions[0]["reason"] == "score_margin_below_0.05"

    decisions = trace()
    kept = legacy._dedup_cross_tier_summary_links(
        [ep(tight, 0.56), wm(first, 0.5)], explain_trace=decisions
    )
    assert [row["id"] for row in kept] == [tight], kept
    assert decisions.dedup_decisions == [
        {"dropped_wm_id": first, "kept_ep_id": tight,
         "reason": "verified_summary_outscored_source"}
    ], decisions.dedup_decisions

    # An exact query hit on the raw source keeps the source row.
    decisions = trace()
    kept = legacy._dedup_cross_tier_summary_links(
        [ep(tight, 0.99), wm(first, 0.10, keyword=1.0)], explain_trace=decisions
    )
    assert [row["id"] for row in kept] == [first], kept
    assert decisions.dedup_decisions[0]["reason"] == "exact_source_hit"

    # The A/B toggle still disables the dedup itself.
    os.environ["MNEMOSYNE_CROSS_TIER_DEDUP"] = "0"
    kept = legacy._dedup_cross_tier_summary_links([ep(tight, 0.99), wm(first, 0.10)])
    assert {row["id"] for row in kept} == {tight, first}, kept
    os.environ.pop("MNEMOSYNE_CROSS_TIER_DEDUP")
    legacy.conn.close()
    memory.conn.close()


def scenario_polyphonic_voice():
    """#65: the polyphonic vector voice uses the same calibrated cosine."""
    _register(QUERY, 1.0)
    _register("orion pipeline twin", 0.90)
    _register("orion opposite twin", -0.90)
    memory = _memory("polyphonic")
    positive = memory.consolidate_to_episodic("orion pipeline twin", [], importance=0.5)
    negative = memory.consolidate_to_episodic("orion opposite twin", [], importance=0.5)

    from mnemosyne.core.polyphonic_recall import PolyphonicRecallEngine

    engine = PolyphonicRecallEngine(
        db_path=os.path.join(scratch_root, "polyphonic.db"), conn=memory.conn
    )
    voices = {result.memory_id: result for result in engine._vector_voice(_vector_for(QUERY))}
    assert set(voices) >= {positive, negative}, list(voices)

    aligned = voices[positive]
    assert abs(aligned.metadata["cosine_similarity"] - 0.90) <= 0.03, aligned.metadata
    assert abs(aligned.score - (aligned.metadata["cosine_similarity"] + 1.0) / 2.0) <= 1e-6
    assert 0.0 < aligned.score <= 1.0, aligned.score

    opposed = voices[negative]
    assert opposed.metadata["cosine_similarity"] < -0.7, opposed.metadata
    # Cosine mapped onto [0, 1] exactly as the numpy fallback does it.
    assert 0.0 <= opposed.score <= 1.0, opposed.score
    assert abs(opposed.score - (opposed.metadata["cosine_similarity"] + 1.0) / 2.0) <= 1e-6
    assert aligned.score > opposed.score
    memory.conn.close()


def scenario_vector_bounds():
    """Scoped vector candidates, the vec0 k ceiling, and attribution durability."""
    from mnemosyne.core import beam as engine_beam

    _register(QUERY, 1.0)
    _register("orion same session low similarity", 0.20)
    _register("orion other session high similarity", 0.98)
    memory = _memory("bounds")
    own = memory.remember("orion same session low similarity", importance=0.5, scope="session")
    foreign = memory.remember("orion other session high similarity", importance=0.5, scope="session")
    memory.conn.execute(
        "UPDATE working_memory SET session_id = 'some-other-session' WHERE id = ?", (foreign,)
    )
    memory.conn.commit()

    # The closer candidate belongs to another session, so a k-of-the-whole-store
    # window would spend its only slot on a row this caller cannot see.
    scoped_sql = "wm.session_id = ? AND wm.superseded_by IS NULL"
    scoped = engine_beam._wm_vec_search_sqlite(
        memory.conn, _vector_for(QUERY), 1,
        where_sql=scoped_sql, where_params=(memory.session_id,),
    )
    assert [row["id"] for row in scoped] == [own], scoped

    # An explicit k above vec0's ceiling must keep the vector voice instead of
    # raising, or silently returning nothing.
    engine_beam._vec_insert(memory.conn, 9001, _vector_for(QUERY).tolist())
    memory.conn.commit()
    assert engine_beam._vec_search(memory.conn, _vector_for(QUERY).tolist(), k=4500), (
        "episodic vector search lost every candidate above the vec0 k ceiling"
    )

    # Recall-counter attribution runs in a bounded durability mode that must be
    # restored, and the counter it commits must survive the trade.
    before = memory.conn.execute("PRAGMA synchronous").fetchone()[0]
    memory.recall(QUERY, top_k=5)
    after = memory.conn.execute("PRAGMA synchronous").fetchone()[0]
    assert before == after == 2, (before, after)
    counted = memory.conn.execute(
        "SELECT COUNT(*) FROM working_memory WHERE recall_count > 0"
    ).fetchone()[0]
    assert counted > 0, counted
    memory.conn.close()


def scenario_fts_query_terms():
    """A corpus-wide filler term must not reach the FTS query."""
    from mnemosyne.core import beam as engine_beam

    # The engine emits FTS5 tokens as `<term>"*` (prefix phrase syntax); strip
    # the quoting and the prefix marker before comparing words.
    terms = {
        t.strip('"').removesuffix("*").strip('"').casefold()
        for t in engine_beam._fts_query_terms("only the user asked about orion gateway")
    }
    assert "only" not in terms, terms
    assert "user" not in terms, terms
    # Real content terms must survive the filter.
    assert {"orion", "gateway"} <= terms, terms

    # The scope index must stay partial on the global disjunct. A plain index
    # on scope also enables the OR plan but wins the planner's choice for
    # session-scoped reads, turning the continuity query into a whole-store scan.
    memory = _memory("fts_terms")
    indexes = {
        row[0] for row in memory.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='working_memory'"
            " AND name LIKE 'idx_wm_scope%'"
        )
    }
    assert "idx_wm_scope_global" in indexes, indexes
    assert "idx_wm_scope" not in indexes, indexes

    # Behavioural proof: 200 rows sharing the filler wording must not be
    # candidates for a query whose only wide term was filtered out.
    _register("orion gateway note", 0.9)
    for index in range(200):
        memory.remember(f"unrelated filler row number {index} for scale testing only", importance=0.1, scope="session")
    wanted = memory.remember("orion gateway note", importance=0.9, scope="session")
    rows = engine_beam._fts_search_working(memory.conn, "only user orion gateway", k=50)
    assert [row["id"] for row in rows] == [wanted], [row["id"] for row in rows]
    memory.conn.close()


SCENARIOS = {
    "calibration": scenario_calibration,
    "vector_bounds": scenario_vector_bounds,
    "fts_query_terms": scenario_fts_query_terms,
    "episodic_dense": scenario_episodic_dense,
    "working_vector": scenario_working_vector,
    "dedup": scenario_dedup,
    "polyphonic_voice": scenario_polyphonic_voice,
}

SCENARIOS[scenario]()
print("scenario %s: ok" % scenario)
'''


@pytest.fixture(scope="module")
def engine_overlay():
    source = _engine_package_root()
    if source is None:
        if os.environ.get("MNEMOSYNE_REQUIRE_ENGINE") == "1":
            raise AssertionError("calibrated vector scoring test requires mnemosyne-memory")
        pytest.skip("mnemosyne-memory is not importable")
    with tempfile.TemporaryDirectory(prefix="mnemosyne-vector-scoring-") as temp:
        yield _reconstruct_engine_overlay(source, pathlib.Path(temp))


def _run_scenario(overlay: pathlib.Path, scenario: str, scratch: pathlib.Path) -> str:
    result = subprocess.run(
        [sys.executable, "-c", CHILD, str(overlay), str(scratch), scenario],
        text=True,
        capture_output=True,
        timeout=180,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"scenario {scenario}: ok" in result.stdout, result.stdout
    return result.stdout


def test_calibrated_distance_to_cosine_matches_every_backend(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "calibration", tmp_path)


def test_episodic_dense_score_is_calibrated_and_top_k_invariant(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "episodic_dense", tmp_path)


def test_working_memory_vector_admission_weight_and_sentinel(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "working_vector", tmp_path)


def test_cross_tier_summary_dedup_requires_verified_single_fact(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "dedup", tmp_path)


def test_polyphonic_vector_voice_is_calibrated(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "polyphonic_voice", tmp_path)


def test_scoped_vector_bounds_and_attribution_durability(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "vector_bounds", tmp_path)


def test_corpus_wide_filler_terms_never_reach_the_fts_query(
    engine_overlay: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _run_scenario(engine_overlay, "fts_query_terms", tmp_path)


if __name__ == "__main__":
    import pytest as _pytest

    raise SystemExit(_pytest.main([__file__, "-q"]))
