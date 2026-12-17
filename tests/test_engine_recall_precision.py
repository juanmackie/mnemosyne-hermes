"""Real-engine regression for opt-in recall score-ratio selection.

The test reconstructs an isolated copy from the audited engine originals,
applies the repository patches, and runs BEAM in a subprocess. It never writes
to the installed Hermes package or a user's memory store.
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


def _run_real_recall_regression() -> None:
    source = _engine_package_root()
    if source is None:
        if os.environ.get("MNEMOSYNE_REQUIRE_ENGINE") == "1":
            raise AssertionError("real-engine recall precision test requires mnemosyne-memory")
        print("skip: mnemosyne-memory is not importable")
        return

    child = r"""
import os, pathlib, sys
overlay, scratch = map(pathlib.Path, sys.argv[1:3])
sys.path.insert(0, str(overlay))
os.environ["MNEMOSYNE_DATA_DIR"] = str(scratch / "data")
os.environ["HERMES_HOME"] = str(scratch / "hermes")
os.environ["MNEMOSYNE_EMBEDDINGS_OFF"] = "1"
os.environ["MNEMOSYNE_AUTO_MIGRATE"] = "0"
os.environ["MNEMOSYNE_POLYPHONIC_RECALL"] = "0"
os.environ.pop("MNEMOSYNE_RECALL_SCORE_FLOOR", None)

import mnemosyne.core.beam as beam_module
from mnemosyne.core.beam import (
    BeamMemory,
    _apply_recall_score_floor,
    _bounded_recall_attribution,
    _fts_query_terms,
    _is_meaningful_recall_token,
    _recall_tokens,
)

# Four-character-and-longer FTS terms admit inflection/compound candidates;
# shorter terms stay exact and lexical reranking remains the precision gate.
assert _fts_query_terms("run running runner cat") == [
    '"run"', '"running"*', '"runner"*', '"cat"',
]
tokens = _recall_tokens("Cached recall tokens")
assert isinstance(tokens, tuple)
assert _recall_tokens("Cached recall tokens") is tokens
assert _recall_tokens.cache_info().maxsize == 4096
assert _is_meaningful_recall_token.cache_info().maxsize == 65536

from mnemosyne.core import embeddings as embedding_module
from unittest.mock import patch
with patch.dict(os.environ, {"MNEMOSYNE_EMBEDDING_THREADS": ""}), patch.object(
    embedding_module.os, "cpu_count", return_value=64
):
    assert embedding_module._embedding_threads() == 4
with patch.dict(os.environ, {"MNEMOSYNE_EMBEDDING_THREADS": ""}), patch.object(
    embedding_module.os, "cpu_count", return_value=2
):
    assert embedding_module._embedding_threads() == 2
with patch.dict(os.environ, {"MNEMOSYNE_EMBEDDING_THREADS": "7"}):
    assert embedding_module._embedding_threads() == 7

# Diagnostic recall counters avoid a per-call fsync and restore durability.
import sqlite3
attribution_db = sqlite3.connect(":memory:")
attribution_db.execute("PRAGMA synchronous=FULL")
attribution_db.execute("CREATE TABLE counters (value INTEGER)")
attribution_db.execute("INSERT INTO counters VALUES (0)")
attribution_db.commit()
statements = []
class RecordingConnection:
    def __init__(self, connection):
        self.connection = connection
    def __getattr__(self, name):
        return getattr(self.connection, name)
    def execute(self, sql, parameters=()):
        statements.append(sql)
        return self.connection.execute(sql, parameters)
recorded_db = RecordingConnection(attribution_db)
with beam_module._bounded_recall_attribution(recorded_db):
    recorded_db.execute("UPDATE counters SET value = value + 1")
    recorded_db.commit()
assert attribution_db.execute("PRAGMA synchronous").fetchone()[0] == 2
assert attribution_db.execute("SELECT value FROM counters").fetchone()[0] == 1
assert any("PRAGMA synchronous=NORMAL" in statement for statement in statements)
assert any("PRAGMA synchronous=2" in statement for statement in statements)
attribution_db.close()

# The option uses an inclusive relative boundary, preserves ties at ratio 1,
# and treats invalid or disabled values as no filter.
sample = [{"score": 0.8}, {"score": 0.4}, {"score": 0.1}]
os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "0.5"
assert _apply_recall_score_floor(sample) == sample[:2]
os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "1"
assert _apply_recall_score_floor([{"score": 0.8}, {"score": 0.8}, {"score": 0.4}]) == [
    {"score": 0.8}, {"score": 0.8}
]
for invalid in ("bad", "nan", "-0.1", "1.01"):
    os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = invalid
    assert _apply_recall_score_floor(sample) == sample, invalid
assert _apply_recall_score_floor([]) == []
os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "0.5"
assert _apply_recall_score_floor([{"score": 0.0}, {"score": -0.1}]) == [
    {"score": 0.0}, {"score": -0.1}
]
os.environ.pop("MNEMOSYNE_RECALL_SCORE_FLOOR")

db_path = scratch / "recall.db"
owner = BeamMemory(session_id="owner", db_path=db_path, seed_config=False)
expected_working = owner.remember(
    "The Kubernetes deployment uses GitHub Actions for the production service.",
    importance=0.5,
    scope="session",
)
expected_episodic = owner.consolidate_to_episodic(
    "Kubernetes deployment uses ArgoCD to roll back a failed release.",
    [],
    source="precision-regression",
    importance=0.5,
)
weak_match = owner.remember(
    "The unrelated demo deployment schedule is weekly.",
    importance=0.5,
    scope="session",
)
other_session = BeamMemory(session_id="other", db_path=db_path, seed_config=False)
foreign = other_session.remember(
    "Kubernetes deployment with GitHub Actions and ArgoCD belongs to another session.",
    importance=1.0,
    scope="session",
)

query = "Kubernetes deployment GitHub Actions ArgoCD"
baseline = owner.recall(query, top_k=10, _cross_session=False)
baseline_ids = [row["id"] for row in baseline]
assert expected_working in baseline_ids, baseline
assert expected_episodic in baseline_ids, baseline
assert weak_match in baseline_ids, baseline
assert foreign not in baseline_ids, baseline
assert baseline[0]["score"] > baseline[-1]["score"], baseline
assert baseline[-1]["score"] / baseline[0]["score"] < 0.6, baseline

# Enhanced recall has its own opaque cache; a changed floor must miss it.
from mnemosyne.core.config import resolve_beam_runtime
def enhanced_key():
    return owner._enhanced_recall_cache_key(
        original_query=query,
        expanded_query=query,
        top_k=10,
        runtime=resolve_beam_runtime(),
        use_weibull=False,
        use_mmr=False,
        use_intent=False,
        use_synonyms=False,
        use_associative=False,
        associative_depth=1,
        mmr_lambda=0.7,
        recall_kwargs={"_cross_session": False},
    )
key_without_floor = enhanced_key()
os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "0.6"
key_with_floor = enhanced_key()
assert key_without_floor != key_with_floor

# The opt-in relative floor retains both high-scoring, different-tier answers,
# removes the weak lexical neighbor, and leaves the authorized session boundary
# intact. It filters the already-ranked list and does not reorder it.
selected = owner.recall(query, top_k=10, _cross_session=False)
selected_ids = [row["id"] for row in selected]
assert set(selected_ids) == {expected_working, expected_episodic}, selected
assert [row["id"] for row in selected] == [
    row["id"] for row in baseline if row["id"] in set(selected_ids)
], selected
assert {row["tier"] for row in selected} == {"working", "episodic"}, selected
assert foreign not in selected_ids, selected
assert owner.conn.execute(
    "SELECT recall_count FROM working_memory WHERE id = ?", (expected_working,)
).fetchone()[0] == 2
assert owner.conn.execute(
    "SELECT recall_count FROM episodic_memory WHERE id = ?", (expected_episodic,)
).fetchone()[0] == 2
assert owner.conn.execute(
    "SELECT recall_count FROM working_memory WHERE id = ?", (weak_match,)
).fetchone()[0] == 1

# Enhanced recall applies the floor after its optional reranking stage too.
os.environ["MNEMOSYNE_ENHANCED_RECALL"] = "1"
enhanced_selected = owner.recall_enhanced(
    query,
    top_k=10,
    use_cache=False,
    use_weibull=False,
    use_mmr=False,
    use_intent=False,
    use_synonyms=False,
    use_associative=False,
)
assert {row["id"] for row in enhanced_selected} == {
    expected_working,
    expected_episodic,
}, enhanced_selected

# A low base-score candidate must reach enhanced scoring before the floor is
# applied. The deterministic Weibull boost lifts it within the configured
# ratio; early filtering in base recall would discard it before this stage.
from unittest.mock import patch
with patch.object(beam_module, "weibull_boost", return_value=1.0):
    boosted = owner.recall_enhanced(
        query,
        top_k=10,
        use_cache=False,
        use_weibull=True,
        use_mmr=False,
        use_intent=False,
        use_synonyms=False,
        use_associative=False,
    )
assert {row["id"] for row in boosted} == {
    expected_working,
    expected_episodic,
    weak_match,
}, boosted
boosted_scores = {row["id"]: row["score"] for row in boosted}
assert boosted_scores[weak_match] >= max(boosted_scores.values()) * 0.6, boosted
os.environ["MNEMOSYNE_ENHANCED_RECALL"] = "0"

# Polyphonic recall has a separate scoring return path. It uses the same
# selector while retaining its ranked order and session filter.
os.environ.pop("MNEMOSYNE_RECALL_SCORE_FLOOR")
os.environ["MNEMOSYNE_POLYPHONIC_RECALL"] = "1"
polyphonic_baseline = owner.recall(query, top_k=10, _cross_session=False)
polyphonic_ids = [row["id"] for row in polyphonic_baseline]
assert expected_working in polyphonic_ids, polyphonic_baseline
assert expected_episodic in polyphonic_ids, polyphonic_baseline
assert foreign not in polyphonic_ids, polyphonic_baseline
os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "0.6"
polyphonic_selected = owner.recall(query, top_k=10, _cross_session=False)
assert {row["id"] for row in polyphonic_selected} == {
    expected_working,
    expected_episodic,
}, polyphonic_selected
assert [row["id"] for row in polyphonic_selected] == [
    row["id"]
    for row in polyphonic_baseline
], polyphonic_selected
os.environ["MNEMOSYNE_POLYPHONIC_RECALL"] = "0"

# The floor stays opt-in, and a negative query remains a real no-match.
os.environ.pop("MNEMOSYNE_RECALL_SCORE_FLOOR")
again = owner.recall(query, top_k=10, _cross_session=False)
assert [row["id"] for row in again] == baseline_ids, (baseline, again)
os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "0.6"
assert owner.recall("qzxwvv no matching stored memory", top_k=10, _cross_session=False) == []

# Working-memory FTS uses the same top_k-scaled budget as episodic recall.
with patch.object(beam_module, "_fts_search_working", wraps=beam_module._fts_search_working) as fts:
    owner.recall("Kubernetes deployment GitHub Actions", top_k=5, _cross_session=False)
assert fts.call_args.kwargs["k"] == 20

# Cold query inference starts before FTS retrieval so the two paths overlap.
import threading
import numpy as np
embedding_started = threading.Event()
fts_entered = threading.Event()
original_fts = beam_module._fts_search_working
def overlapping_embed(_query):
    embedding_started.set()
    return np.zeros(384, dtype=np.float32)
def overlapping_fts(*args, **kwargs):
    fts_entered.set()
    assert embedding_started.wait(1), "query embedding did not start before FTS"
    return original_fts(*args, **kwargs)
with patch.object(beam_module._embeddings, "available", return_value=True), patch.object(
    beam_module._embeddings, "embed_query", side_effect=overlapping_embed
), patch.object(beam_module, "_fts_search_working", side_effect=overlapping_fts), patch.object(
    beam_module, "_wm_vec_search", return_value=[]
), patch.object(beam_module, "_vec_search", return_value=[]), patch.object(
    beam_module, "_in_memory_vec_search", return_value=[]
):
    owner.recall("Kubernetes deployment GitHub Actions", top_k=5, _cross_session=False)
assert embedding_started.is_set() and fts_entered.is_set()

# BaseException control signals still propagate from the worker to the caller.
with patch.object(beam_module._embeddings, "available", return_value=True), patch.object(
    beam_module._embeddings, "embed_query", side_effect=KeyboardInterrupt
), patch.object(beam_module, "_fts_search_working", wraps=beam_module._fts_search_working):
    try:
        owner.recall("Kubernetes deployment GitHub Actions", top_k=5, _cross_session=False)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("embedding KeyboardInterrupt was swallowed")

other_session.conn.close()
owner.conn.close()
print("baseline scores:", [(r["id"], r["tier"], r["score"]) for r in baseline])
print("selected ids:", selected_ids)
"""

    with tempfile.TemporaryDirectory(prefix="mnemosyne-recall-precision-") as temp:
        scratch = pathlib.Path(temp)
        overlay = _reconstruct_engine_overlay(source, scratch)
        result = subprocess.run(
            [sys.executable, "-c", child, str(overlay), str(scratch)],
            text=True,
            capture_output=True,
            timeout=60,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        print(result.stdout, end="")


def test_real_recall_score_floor_preserves_multitier_precision_and_auth() -> None:
    _run_real_recall_regression()


def _run_real_recall_trust_guards() -> None:
    source = _engine_package_root()
    if source is None:
        if os.environ.get("MNEMOSYNE_REQUIRE_ENGINE") == "1":
            raise AssertionError("real-engine recall trust test requires mnemosyne-memory")
        print("skip: mnemosyne-memory is not importable")
        return

    child = r"""
import os, pathlib, sys
overlay, scratch = map(pathlib.Path, sys.argv[1:3])
sys.path.insert(0, str(overlay))
os.environ["MNEMOSYNE_DATA_DIR"] = str(scratch / "data")
os.environ["HERMES_HOME"] = str(scratch / "hermes")
os.environ["MNEMOSYNE_EMBEDDINGS_OFF"] = "1"
os.environ["MNEMOSYNE_AUTO_MIGRATE"] = "0"
os.environ["MNEMOSYNE_POLYPHONIC_RECALL"] = "0"
GUARDS = (
    "MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS",
    "MNEMOSYNE_CAPTURE_TEMPORAL",
    "MNEMOSYNE_RECALL_CORRECTION_PRIORITY",
)
for key in (*GUARDS, "MNEMOSYNE_RECALL_SCORE_FLOOR", "MNEMOSYNE_FACT_RECALL_ENABLED"):
    os.environ.pop(key, None)

from mnemosyne.core.beam import (
    BeamMemory,
    _abstain_on_unknown_identifier,
    _correction_subject_key,
    _recall_tokens,
)


def guards(**values):
    for key in GUARDS:
        os.environ.pop(key, None)
    os.environ.update(values)


def ids(rows):
    return [row["id"] for row in rows]


def valid_until(memory_id):
    return owner.conn.execute(
        "SELECT valid_until FROM working_memory WHERE id = ?", (memory_id,)
    ).fetchone()[0]


# The matcher itself: boundary-aware presence and narrowed shapes.
assert _abstain_on_unknown_identifier(
    _recall_tokens("copper12 backup"), ["the copper120 backup uses snapshots"]
)
assert not _abstain_on_unknown_identifier(
    _recall_tokens("copper120 backup"), ["the copper120 backup uses snapshots"]
)
assert not _abstain_on_unknown_identifier(
    _recall_tokens("copper12 backup"), ["the copper12-01 backup uses snapshots"]
)
assert not _abstain_on_unknown_identifier(_recall_tokens("policy indeed review"), ["policy review"])
assert not _abstain_on_unknown_identifier(_recall_tokens("migration review 2026-04-05"), ["migration review"])
# Ordinary words whose last four letters are hexadecimal never abstain.
assert not _abstain_on_unknown_identifier(_recall_tokens("replaced weekly review"), ["weekly review"])
assert not _abstain_on_unknown_identifier(_recall_tokens("embedded weekly review"), ["weekly review"])
assert not _abstain_on_unknown_identifier(_recall_tokens("proceeded weekly review"), ["weekly review"])
assert not _abstain_on_unknown_identifier(_recall_tokens("interface weekly review"), ["weekly review"])
assert _abstain_on_unknown_identifier(_recall_tokens("review kestrelfbcc"), ["weekly review"])

db_path = scratch / "trust.db"
owner = BeamMemory(session_id="trust", db_path=db_path, seed_config=False)

copper120 = owner.remember("The copper120 backup uses incremental snapshots.", importance=0.5, scope="session")
migration = owner.remember("The migration review happened on 2026-03-04.", importance=0.5, scope="session")
surface = owner.remember("The API surface is documented in the runbook.", importance=0.5, scope="session")
policy = owner.remember("The policy requires an external review.", importance=0.5, scope="session")
weekly = owner.remember("The weekly review is on Friday.", importance=0.5, scope="session")

guards()
# Partial identifier: copper12 is not answered by the copper120 row.
assert owner.recall("copper12 backup", top_k=5, _cross_session=False) == []
assert copper120 in ids(owner.recall("copper120 backup", top_k=5, _cross_session=False))
# Ordinary words (including hex-shaped endings) and numeric dates never abstain.
assert surface in ids(owner.recall("api surface", top_k=5, _cross_session=False))
assert policy in ids(owner.recall("policy indeed review", top_k=5, _cross_session=False))
assert weekly in ids(owner.recall("cascade weekly review", top_k=5, _cross_session=False))
assert weekly in ids(owner.recall("replaced weekly review", top_k=5, _cross_session=False))
assert migration in ids(owner.recall("migration review 2026-04-05", top_k=5, _cross_session=False))
# Unknown identifier shapes still abstain.
assert owner.recall("weekly review kestrelfbcc", top_k=5, _cross_session=False) == []
assert owner.recall("weekly review unknownasset79", top_k=5, _cross_session=False) == []
# Explicit opt-out restores the unguarded answer.
guards(MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS="0")
assert copper120 in ids(owner.recall("copper12 backup", top_k=5, _cross_session=False))

# The optional fact supplement cannot refill an identifier abstention even
# when the working candidate set is empty.
guards()
owner.fact_recall = lambda query, top_k=10: [
    {
        "fact_id": "trust-fact",
        "content": "the unknownasset79 fact",
        "score": 0.9,
        "subject": "x",
        "predicate": "y",
    }
]
os.environ["MNEMOSYNE_FACT_RECALL_ENABLED"] = "1"
assert owner.recall("unknownasset79 quantum", top_k=5, _cross_session=False) == []
os.environ.pop("MNEMOSYNE_FACT_RECALL_ENABLED", None)

# Newest correction of one subject ranks first, even though its text is longer.
guards()
base = owner.remember("The amber731 deployment database is MySQL.", importance=0.5, scope="session")
first = owner.remember("Correction: the amber731 deployment database is SQLite.", importance=0.5, scope="session")
second = owner.remember("Correction: the amber731 deployment database is MariaDB.", importance=0.5, scope="session")
unrelated = owner.remember("The amber731 backup is nightly.", importance=0.5, scope="session")
ranked = owner.recall("amber731 deployment database", top_k=10, _cross_session=False)
assert ids(ranked)[:3] == [second, first, base], [(r["id"], r["content"], r["score"]) for r in ranked]
assert ranked[0]["correction_rank"] == 0 and ranked[1]["correction_rank"] == 1
assert ranked[2]["correction_group"] == "the amber731 deployment database"
assert ranked[2]["correction_rank"] is None
for row in owner.recall("amber731 backup nightly", top_k=10, _cross_session=False):
    if row["id"] == unrelated:
        assert "correction_group" not in row
        break
else:
    raise AssertionError("the unrelated row was not returned")
# History stays retrievable, and an explicit historical ask keeps its own order.
historical = owner.recall("which database did amber731 use previously", top_k=10, _cross_session=False)
assert {base, first, second} <= set(ids(historical))
assert all("correction_group" not in row for row in historical)
query_time_kept = owner.recall(
    "amber731 deployment database", top_k=10, query_time="2018-01-01T00:00:00", _cross_session=False
)
assert ids(query_time_kept)[:3] == [second, first, base], [
    (r["id"], r["content"], r["score"]) for r in query_time_kept
]
assert query_time_kept[0]["correction_group"] == "the amber731 deployment database"
assert query_time_kept[0]["correction_rank"] == 0
# Provider capture prepends a [USER] label; stripping it must let both the
# base statement and its corrections share one subject group.
assert (
    _correction_subject_key("[USER] The amber731 deployment database is MySQL.")
    == "the amber731 deployment database"
)
assert (
    _correction_subject_key("[USER] Correction: the amber731 deployment database is MariaDB.")
    == "the amber731 deployment database"
)
labelled_base = owner.remember(
    "[USER] The quartz418 shell is nushell.", importance=0.5, scope="session"
)
labelled_first = owner.remember(
    "[USER] Correction: the quartz418 shell is bash.", importance=0.5, scope="session"
)
labelled_second = owner.remember(
    "[USER] Correction: the quartz418 shell is zsh.", importance=0.5, scope="session"
)
labelled = owner.recall("quartz418 shell", top_k=10, _cross_session=False)
assert ids(labelled)[:3] == [labelled_second, labelled_first, labelled_base], [
    (r["id"], r["content"], r["score"]) for r in labelled
]
assert labelled[2]["correction_group"] == "the quartz418 shell"
assert labelled[2]["correction_rank"] is None
# The opt-in score floor cannot drop a group's newest correction while another
# member of that group survives; the fact-recall merge re-applies group order.
fennec_base = owner.remember(
    "[USER] The fennecac9c shell is nushell.", importance=0.5, scope="session"
)
fennec_first = owner.remember(
    "[USER] Correction: the fennecac9c shell is bash.", importance=0.5, scope="session"
)
fennec_second = owner.remember(
    "[USER] Correction: the fennecac9c shell is zsh.", importance=0.5, scope="session"
)
shell_query = "which shell is used for fennecac9c?"
os.environ["MNEMOSYNE_RECALL_SCORE_FLOOR"] = "0.9999"
floored_shell = owner.recall(shell_query, top_k=10, _cross_session=False)
assert ids(floored_shell)[0] == fennec_second, floored_shell
os.environ.pop("MNEMOSYNE_RECALL_SCORE_FLOOR", None)
owner.fact_recall = lambda query, top_k=10: [
    {
        "fact_id": "trust-fact-shell",
        "content": "the supplemental shell fact",
        "score": 0.9,
        "subject": "x",
        "predicate": "y",
    }
]
os.environ["MNEMOSYNE_FACT_RECALL_ENABLED"] = "1"
merged_shell = owner.recall(shell_query, top_k=10, _cross_session=False)
merged_shell_ids = ids(merged_shell)
assert (
    merged_shell_ids.index(fennec_second)
    < merged_shell_ids.index(fennec_first)
    < merged_shell_ids.index(fennec_base)
), merged_shell
os.environ.pop("MNEMOSYNE_FACT_RECALL_ENABLED", None)
# Explicit opt-out keeps every version and publishes no ordering metadata.
guards(MNEMOSYNE_RECALL_CORRECTION_PRIORITY="0")
plain = owner.recall("amber731 deployment database", top_k=10, _cross_session=False)
assert {base, first, second} <= set(ids(plain))
assert all("correction_group" not in row for row in plain)

# Temporal capture is on by default, an explicit valid_until wins, prose alone
# never sets a date, and an explicit opt-out turns capture off.
guards()
expired_id = owner.remember("The CI runner is OldRunner until 2020-01-01.", importance=0.5, scope="session")
assert valid_until(expired_id) == "2020-01-01T00:00:00", valid_until(expired_id)
assert expired_id not in ids(owner.recall("CI runner OldRunner", top_k=10, _cross_session=False))
explicit = owner.remember(
    "The widget cache is OldCache until 2020-01-01.",
    importance=0.5,
    scope="session",
    valid_until="2099-01-01",
)
assert valid_until(explicit) == "2099-01-01"
prose = owner.remember("The 2024-06-01 rollback is documented in the runbook.", importance=0.5, scope="session")
assert valid_until(prose) is None
guards(MNEMOSYNE_CAPTURE_TEMPORAL="0")
opt_out = owner.remember("The gate is OldGate until 2020-01-01.", importance=0.5, scope="session")
assert valid_until(opt_out) is None
owner.conn.close()
print("recall trust guards ok")
"""

    with tempfile.TemporaryDirectory(prefix="mnemosyne-recall-trust-") as temp:
        scratch = pathlib.Path(temp)
        overlay = _reconstruct_engine_overlay(source, scratch)
        result = subprocess.run(
            [sys.executable, "-c", child, str(overlay), str(scratch)],
            text=True,
            capture_output=True,
            timeout=60,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        print(result.stdout, end="")


def test_real_recall_trust_guards_default_on_and_opt_out() -> None:
    _run_real_recall_trust_guards()


if __name__ == "__main__":
    test_real_recall_score_floor_preserves_multitier_precision_and_auth()
    test_real_recall_trust_guards_default_on_and_opt_out()
    print("\n2 real-engine recall checks passed")
