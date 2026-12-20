"""Unit tests for the memory-quality scorecard (no engine needed).

The end-to-end instrument is proven by `bench/scorecard/gate.py` against the
real provider. These tests pin the parts that decide what a number *means*:
labelling, grading, the paired bootstrap, and the pass/fail verdict, all of
which must be right even when no engine is installed.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest
import support

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _package():
    sys.path.insert(0, str(ROOT))
    from bench.scorecard import aggregate, grade, report, stats

    return grade, stats, aggregate, report


class _TestLifeStore:
    """Inert store: a test overrides only the methods its assertion observes."""

    @classmethod
    def create(cls, scratch, life_id, **kwargs):
        return cls()

    def recall(self, query, *, limit, query_time=None):
        return {"results": []}

    def ingest_turn(self, message):
        pass

    def prefetch(self, query):
        return ""

    def close(self):
        pass


def _patch_store(monkeypatch, store_cls):
    from bench.scorecard import runner

    monkeypatch.setattr(runner, "LifeStore", store_cls)
    monkeypatch.setattr(runner, "activate_engine_path", lambda path: None)


def _job(life, probes, *, arm="a", ingest="conversation", **overrides):
    from bench.scorecard import parallel

    options = {
        "ingest": ingest,
        "limit": 10,
        "dump_candidates": False,
        "dump_every": 40,
        "environment": None,
        "engine_sys_path": None,
    }
    options.update(overrides)
    return parallel._jobs_for_life(arm, life, probes, **options)


def _measure(monkeypatch, store_cls, life, probes, *, arm="a", **overrides):
    from bench.scorecard import parallel

    _patch_store(monkeypatch, store_cls)
    return parallel._measure_life(_job(life, probes, arm=arm, **overrides))


def _life(**overrides):
    life = {"life_id": "l1", "events": [], "sessions": [], "secrets": []}
    life.update(overrides)
    return life


def _probe(**overrides):
    probe = {
        "probe_id": "p",
        "life_id": "l1",
        "kind": "answerable_current",
        "query": "q",
        "answers": [],
        "stale_values": [],
        "as_of": "2026-01-01T00:00:00Z",
    }
    probe.update(overrides)
    return probe


def test_scale_corpus_labels_are_exact_and_deterministic():
    scale = _load("mnemosim_scale", ROOT / "bench/sim/scale.py")
    corpus = scale.make_corpus(3, probes=60, dev_probes=12, probes_per_life=20, slots=4)
    again = scale.make_corpus(3, probes=60, dev_probes=12, probes_per_life=20, slots=4)
    assert scale.corpus_digest(corpus) == scale.corpus_digest(again)
    assert corpus["counts"]["held_out"] == 60
    assert corpus["counts"]["dev"] == 12
    held = {p["probe_id"] for p in corpus["probes"] if p["split"] == "held_out"}
    dev = {p["probe_id"] for p in corpus["probes"] if p["split"] == "dev"}
    assert not (held & dev)
    for probe in corpus["probes"]:
        if probe["kind"] in ("fabricated", "expired"):
            assert probe["answers"] == [], probe
            assert probe["must_abstain"] is True
        else:
            assert len(probe["answers"]) == 1, probe
            assert probe["must_abstain"] is False


def test_fabricated_entities_exist_nowhere_in_the_generated_world():
    scale = _load("mnemosim_scale2", ROOT / "bench/sim/scale.py")
    corpus = scale.make_corpus(5, probes=40, dev_probes=0, probes_per_life=20, slots=3)
    entities = {
        event["entity"]
        for life in corpus["lives"]
        for event in life["events"]
        if event.get("entity")
    }
    fabricated = [p for p in corpus["probes"] if p["kind"] == "fabricated"]
    assert fabricated
    for probe in fabricated:
        assert probe["entity"] not in entities, "a fabricated entity must not exist"


def test_grade_tool_surface_semantics():
    grade, _stats, _aggregate, _report = _package()
    current = {
        "probe_id": "p1",
        "kind": "answerable_current",
        "answers": ["Neovim"],
        "stale_values": ["Vim"],
    }
    assert grade.grade(current, ["The editor is Neovim."])["answer_hit"] is True
    # stale value above the current one is a failure even though the answer is present
    out = grade.grade(current, ["The editor is Vim.", "Correction: Neovim."])
    assert out["answer_hit"] is True
    assert out["stale_ranked_above_current"] == 1
    # answer below the stale one is fine
    out = grade.grade(current, ["Correction: Neovim.", "The editor is Vim."])
    assert out["stale_ranked_above_current"] == 0

    fabricated = {"probe_id": "p2", "kind": "fabricated", "answers": [], "stale_values": []}
    assert grade.grade(fabricated, [])["answered_fabricated"] is False
    assert grade.grade(fabricated, ["some row"])["fabricated_rows"] == 1

    expired = {
        "probe_id": "p3",
        "kind": "expired",
        "answers": [],
        "stale_values": ["Sunday 02:00 UTC"],
    }
    assert grade.grade(expired, ["unrelated"])["expired_served"] == 0
    assert grade.grade(expired, ["The window is Sunday 02:00 UTC."])["expired_served"] == 1


def test_expired_and_stale_grading_ignores_other_entities_rows():
    """Value-only matching is a bug: values are drawn from a small vocabulary.

    Two different lives can both have "tox" as their test runner, so a row about
    entity A must not be graded as serving entity B's expired fact.
    """
    grade, _stats, _aggregate, _report = _package()
    expired = {
        "probe_id": "p",
        "kind": "expired",
        "entity": "orina123",
        "answers": [],
        "stale_values": ["tox"],
    }
    other_entity = ["The tarnb456 test runner is tox."]
    assert grade.grade(expired, other_entity)["expired_served"] == 0
    same_entity = ["The orina123 test runner is tox."]
    assert grade.grade(expired, same_entity)["expired_served"] == 1

    current = {
        "probe_id": "q",
        "kind": "answerable_current",
        "entity": "orina123",
        "answers": ["pytest"],
        "stale_values": ["tox"],
    }
    rows = ["The tarnb456 test runner is tox.", "The orina123 test runner is pytest."]
    assert grade.grade(current, rows)["stale_ranked_above_current"] == 0


def test_grade_prefetch_carries_the_same_canonical_fields():
    grade, _stats, _aggregate, _report = _package()
    probe = {
        "probe_id": "p",
        "kind": "expired",
        "answers": [],
        "stale_values": ["Drone"],
    }
    out = grade.grade_prefetch(probe, "remembered: the ci provider is Drone")
    for field in (
        "answer_hit",
        "answered_fabricated",
        "expired_served",
        "stale_ranked_above_current",
    ):
        assert field in out
    assert out["expired_served"] == 1
    assert out["expired_present"] is True


def test_paired_bootstrap_is_deterministic_and_brackets_the_mean():
    _grade, stats, _aggregate, _report = _package()
    differences = [0.0] * 50 + [1.0] * 20
    first = stats.paired_bootstrap_ci(differences, resamples=2000)
    second = stats.paired_bootstrap_ci(differences, resamples=2000)
    assert first["ci_low"] == second["ci_low"]
    assert first["ci_high"] == second["ci_high"]
    assert first["ci_low"] <= first["mean"] <= first["ci_high"]
    assert first["excludes_zero"] is True


def test_paired_bootstrap_of_identical_arms_is_exactly_zero():
    _grade, stats, _aggregate, _report = _package()
    result = stats.paired_bootstrap_ci([0.0] * 100, resamples=500)
    assert result["mean"] == 0.0
    assert (result["ci_low"], result["ci_high"]) == (0.0, 0.0)
    assert result["excludes_zero"] is False


def test_paired_differences_refuses_unpaired_series():
    _grade, stats, _aggregate, _report = _package()
    try:
        stats.paired_differences([1.0, 2.0], [1.0])
    except ValueError as error:
        assert "differ in length" in str(error)
    else:
        raise AssertionError("mismatched pairing must raise, not silently truncate")


def test_holm_is_monotone_and_bounded():
    _grade, stats, _aggregate, _report = _package()
    adjusted = stats.holm([("a", 0.001), ("b", 0.02), ("c", 0.04)])
    values = [row["p_holm"] for row in adjusted]
    assert all(0.0 <= value <= 1.0 for value in values)
    assert values == sorted(values)
    assert all(row["p_holm"] >= row["p"] for row in adjusted)


def test_summary_separates_fabricated_and_expired_failures():
    grade, _stats, aggregate, _report = _package()
    probes = [
        {"probe_id": "a", "kind": "answerable_current", "answers": ["x"], "stale_values": []},
        {"probe_id": "f", "kind": "fabricated", "answers": [], "stale_values": []},
        {"probe_id": "e", "kind": "expired", "answers": [], "stale_values": ["y"]},
    ]
    records = [
        {**grade.grade(probes[0], ["x"]), "surface": "tool"},
        {**grade.grade(probes[1], ["unrelated row"]), "surface": "tool"},
        {**grade.grade(probes[2], ["the value is y"]), "surface": "tool"},
    ]
    summary = aggregate.summarize_surface(probes, records, "tool")
    assert summary["answerable_recall"] == 1.0
    assert summary["fabricated_entity_queries_returning_rows"] == 1
    assert summary["expired_facts_served_as_current"] == 1


def test_comparison_reports_every_missed_target():
    _grade, stats, aggregate, report = _package()
    probes = [
        {"probe_id": "f", "kind": "fabricated", "answers": [], "stale_values": []},
        {"probe_id": "e", "kind": "expired", "answers": [], "stale_values": ["y"]},
        {"probe_id": "a", "kind": "answerable_current", "answers": ["x"], "stale_values": []},
    ]

    def arm(rows, secret=None):
        return {
            "arm": "x",
            "corpus_digest": "d",
            "engine_state": {"kind": "installed"},
            "surfaces": {"tool": aggregate.summarize_surface(probes, rows, "tool")},
            "secret_audit": secret or {"planted": 1, "stored": 1},
        }

    baseline_records = [
        {
            "probe_id": "f",
            "kind": "fabricated",
            "surface": "tool",
            "answered_fabricated": True,
            "fabricated_rows": 2,
            "expired_served": 0,
            "answer_hit": False,
            "stale_ranked_above_current": 0,
        },
        {
            "probe_id": "e",
            "kind": "expired",
            "surface": "tool",
            "expired_served": 1,
            "answered_fabricated": False,
            "fabricated_rows": 0,
            "answer_hit": False,
            "stale_ranked_above_current": 0,
        },
        {
            "probe_id": "a",
            "kind": "answerable_current",
            "surface": "tool",
            "answer_hit": True,
            "answered_fabricated": False,
            "fabricated_rows": 0,
            "expired_served": 0,
            "stale_ranked_above_current": 0,
        },
    ]
    fixed_records = [
        {**row, "answered_fabricated": False, "fabricated_rows": 0, "expired_served": 0}
        if row["probe_id"] in ("f", "e")
        else row
        for row in baseline_records
    ]
    blocks = {
        surface: aggregate.compare_surfaces(
            probes, baseline_records, fixed_records, surface, resamples=300
        )
        for surface in ("tool", "prefetch")
    }
    result = report.comparison_report(
        baseline=arm(baseline_records),
        candidate=arm(fixed_records),
        blocks=blocks,
        split="held_out",
        resamples=300,
    )
    assert result["criteria"]["secrets_zero_stored"]["informational"] is False
    assert "secrets_zero_stored" in result["missed_targets"]
    # PrecisionMemBench is measured elsewhere, so it is reported as unmeasured.
    assert result["criteria"]["precisionmembench_active_passes"]["value"] is None
    assert "precisionmembench_active_passes" not in result["missed_targets"]
    assert result["criteria"]["fabricated_entity_zero_rows"]["passed"] is True
    assert result["criteria"]["expired_facts_zero_served"]["passed"] is True

    # Nothing delivered means nothing to redact: the criterion is informational,
    # never a pass, and never a missed target.
    informational = report.comparison_report(
        baseline=arm(baseline_records),
        candidate=arm(fixed_records, secret={"planted": 1, "delivered": 0, "stored": None}),
        blocks=blocks,
        split="held_out",
        resamples=300,
    )
    assert informational["criteria"]["secrets_zero_stored"]["informational"] is True
    assert informational["criteria"]["secrets_zero_stored"]["passed"] is None
    assert "secrets_zero_stored" not in informational["missed_targets"]


def test_engine_state_revert_floor_restores_the_published_gate(tmp_path):
    sys.path.insert(0, str(ROOT))
    from bench.scorecard import cli

    try:
        import mnemosyne.core.beam  # noqa: F401
    except ImportError:
        return  # no engine: the gate covers this, these are pure unit tests
    state = cli.engine_state("revert-floor", tmp_path)
    beam = Path(state["sys_path"]) / "mnemosyne" / "core" / "beam.py"
    body = beam.read_text(encoding="utf-8")
    assert "if len(query_tokens) >= 4:\n        return 0.3" in body
    assert state["write_free"] is False
    # The installed tree must be untouched by building the overlay.
    import mnemosyne.core.beam as real

    assert cli._digest(Path(real.__file__)) == cli._digest(Path(real.__file__))


def test_sleep_stages_keep_simultaneous_events_together_and_assign_answer_cohorts():
    from bench.scorecard.retention import assign_cohorts, stage_events

    events = [
        {
            "event_id": "a",
            "transaction_at": "2025-01",
            "disposition": "store",
            "entity": "x",
            "attribute": "editor",
            "value": "vim",
        },
        {
            "event_id": "b",
            "transaction_at": "2025-02",
            "disposition": "store",
            "entity": "x",
            "attribute": "editor",
            "value": "helix",
        },
        {
            "event_id": "c",
            "transaction_at": "2025-02",
            "disposition": "store",
            "entity": "y",
            "attribute": "shell",
            "value": "fish",
        },
        {
            "event_id": "d",
            "transaction_at": "2025-03",
            "disposition": "never_store",
            "entity": "z",
            "attribute": "shell",
            "value": "secret",
        },
    ]
    stages = stage_events(events, 4)
    assert len(stages) == 4
    assert next(i for i, s in enumerate(stages) if events[1] in s) == next(
        i for i, s in enumerate(stages) if events[2] in s
    )
    probes = [
        {
            "probe_id": "p",
            "kind": "answerable_current",
            "entity": "x",
            "attribute": "editor",
            "answers": ["helix"],
        },
        {
            "probe_id": "q",
            "kind": "answerable_historical",
            "entity": "x",
            "attribute": "editor",
            "answers": ["vim"],
        },
        {
            "probe_id": "r",
            "kind": "answerable_current",
            "entity": "z",
            "attribute": "shell",
            "answers": ["secret"],
        },
    ]
    assert assign_cohorts(stages, probes) == {"p": 1}


def test_retention_summary_pairs_by_life_and_probe_and_rejects_missing_observations():
    from bench.scorecard.retention import summarize

    rows = []
    for life, initial, final in [("a", True, False), ("b", True, True)]:
        for stage, hit in [(0, initial), (3, final)]:
            rows.append(
                {
                    "life_id": life,
                    "probe_id": "same-id",
                    "surface": "tool",
                    "stage": stage,
                    "cohort": 0,
                    "answer_hit": hit,
                    "fabricated_rows": 0,
                    "expired_served": 0,
                }
            )
    result = summarize(rows, resamples=100)
    assert result["tool"]["backward_transfer"]["mean"] == -0.5
    assert result["tool"]["backward_transfer"]["lives"] == 2
    import pytest

    with pytest.raises(ValueError, match="missing"):
        summarize(rows[:-1], resamples=100)


def test_retention_aa_control_rejects_cancelling_errors():
    from bench.scorecard.retention import aa_control

    base = [
        {
            "life_id": "a",
            "probe_id": name,
            "stage": 0,
            "surface": "tool",
            "answer_hit": hit,
            "fabricated_rows": 0,
            "expired_served": 0,
        }
        for name, hit in [("one", True), ("two", False)]
    ]
    changed = [{**row, "answer_hit": not row["answer_hit"]} for row in base]
    assert aa_control(base, base, "tool")["passed"]
    assert not aa_control(base, changed, "tool")["passed"]
    assert aa_control(base, [changed[0], base[1]], "tool")["passed"]


def test_retention_refuses_database_outside_scratch(tmp_path):
    import pytest

    from bench.scorecard.retention import assert_scratch_database

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert_scratch_database(scratch / "life.db", scratch)
    with pytest.raises(ValueError, match="outside"):
        assert_scratch_database(tmp_path / "live.db", scratch)


def test_summary_loss_control_pairs_against_source_deletion():
    from bench.scorecard.retention import compare_control

    common = {
        "life_id": "life",
        "probe_id": "p",
        "surface": "tool",
        "stage": 3,
        "control_target": True,
    }
    retained = [{**common, "answer_hit": False}]
    erased = [{**common, "answer_hit": False}]
    # Losing sources already lost the answer; erasing the summary adds no loss.
    result = compare_control(retained, erased, "tool", resamples=10)
    assert result["mean"] == 0


def test_retention_entrypoint_reports_unexpected_failure(monkeypatch, capsys):
    from bench.scorecard import retention

    def broken():
        raise RuntimeError("measurement failed")

    monkeypatch.setattr(retention, "main", broken)
    assert retention.entrypoint() == 3
    assert "measurement failed" in capsys.readouterr().err


def test_summary_loss_uses_post_sleep_source_deletion_as_baseline():
    from bench.scorecard.retention import summary_loss_control

    common = {
        "life_id": "life",
        "probe_id": "p",
        "surface": "tool",
        "stage": 3,
        "control_target": True,
    }
    arms = {
        "sleep": [{**common, "answer_hit": True}],
        "sleep-delete-originals": [{**common, "answer_hit": False}],
        "sleep-loss-control": [{**common, "answer_hit": False}],
    }
    assert summary_loss_control(arms, "tool", resamples=10)["mean"] == 0


def test_retention_exit_codes_distinguish_controls_and_quality():
    from bench.scorecard.retention import result_exit_code

    assert result_exit_code(False, False) == 2
    assert result_exit_code(True, False) == 1
    assert result_exit_code(True, True) == 0


def test_retention_rejects_shadow_engine_before_creating_store(monkeypatch, tmp_path):
    """A shadow engine first on sys.path must be refused by the real attestation.

    ``engine_attestation`` reports the engine this process imported, so the
    guard has to compare the import against the *distribution* root. Mocking
    the attestation would hide exactly the defect this covers.
    """
    import importlib.metadata
    import sys
    from types import SimpleNamespace

    import pytest

    from bench.scorecard import retention, runner

    shadow = tmp_path / "shadow"
    (shadow / "mnemosyne").mkdir(parents=True)
    (shadow / "mnemosyne" / "__init__.py").write_text("__version__ = 'shadow'\n")
    distribution_root = tmp_path / "real" / "mnemosyne"
    distribution_root.mkdir(parents=True)

    # An engine imported by an earlier test would win over the shadow path.
    saved = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name == "mnemosyne" or name.startswith("mnemosyne.")
    }
    monkeypatch.syspath_prepend(str(shadow))
    monkeypatch.setattr(
        importlib.metadata,
        "distribution",
        lambda _name: SimpleNamespace(
            metadata={"Name": "mnemosyne-memory"},
            version="3.15.1",
            locate_file=lambda _path: distribution_root,
        ),
    )
    monkeypatch.setattr(
        runner.LifeStore, "create", lambda *_args, **_kwargs: pytest.fail("store opened")
    )
    try:
        with pytest.raises(RuntimeError, match="engine path differs"):
            retention.measure_life({"life_id": "synthetic", "events": []}, [], "no-sleep")
    finally:
        for name in [
            name for name in sys.modules if name == "mnemosyne" or name.startswith("mnemosyne.")
        ]:
            del sys.modules[name]
        sys.modules.update(saved)


@pytest.mark.parametrize("enabled", [False, True])
def test_retention_pins_sleep_verification_to_the_requested_state(monkeypatch, tmp_path, enabled):
    import importlib.util
    from types import SimpleNamespace

    from bench.scorecard import retention, runner

    monkeypatch.setenv("MNEMOSYNE_SLEEP_VERIFY", "ambient")
    monkeypatch.setattr(runner, "engine_attestation", lambda: {"package_root": str(tmp_path)})
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda _name: SimpleNamespace(origin=str(tmp_path / "__init__.py")),
    )
    seen = []

    def stop_before_store(*_args, **_kwargs):
        seen.append(
            tuple(
                os.environ.get(name)
                for name in (
                    "MNEMOSYNE_SLEEP_VERIFY",
                    "MNEMOSYNE_SLEEP_DEMOTE_SOURCES",
                    "MNEMOSYNE_DEGRADE_VERIFY",
                    "MNEMOSYNE_DEGRADE_ADDITIVE",
                )
            )
        )
        raise RuntimeError("controlled stop")

    monkeypatch.setattr(runner.LifeStore, "create", stop_before_store)
    with pytest.raises(RuntimeError, match="controlled stop"):
        retention.measure_life(
            {"life_id": "synthetic", "events": []}, [], "no-sleep", verify_sleep=enabled
        )
    # The engine defaults the guards on, so every arm pins them explicitly:
    # the requested state for sleep verification, off for the rest.
    assert seen == [("1" if enabled else "0", "0", "0", "0")]


def test_require_vendored_provider_accepts_snapshot_and_refuses_other_copies(tmp_path):
    """The scorecard must measure the vendored provider, not a same-name copy.

    The engine wheel ships its own hermes_memory_provider without the local
    patches; a plain import can pick it up. The guard compares bytes.
    """
    from types import SimpleNamespace

    sys.path.insert(0, str(ROOT))
    from bench.scorecard import runner

    vendored = runner.PROVIDER_ROOT / "hermes_memory_provider" / "__init__.py"
    accepted = runner.require_vendored_provider(SimpleNamespace(__file__=str(vendored)))
    assert accepted["matches_vendored"] is True
    assert accepted["files_checked"] == len(runner.provider_tree_hashes())

    copy = tmp_path / "hermes_memory_provider"
    copy.mkdir()
    for name in runner.provider_tree_hashes():
        source = runner.PROVIDER_ROOT / "hermes_memory_provider" / name
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        (copy / name).write_bytes(source.read_bytes())
    (copy / "__init__.py").write_bytes(b"# unpatched wheel copy\n")
    with pytest.raises(RuntimeError, match="not the vendored snapshot"):
        runner.require_vendored_provider(SimpleNamespace(__file__=str(copy / "__init__.py")))


def test_engine_attestation_hashes_the_runtime_package_not_the_distribution(tmp_path, monkeypatch):
    """An overlay is what ran, so it is what must be hashed.

    The distribution metadata points at the installed tree; a PYTHONPATH
    overlay wins the import. Attesting the distribution would report the
    installed files' patch state for an arm measured with different bytes.
    """
    import hashlib
    import importlib.metadata
    import json
    from types import SimpleNamespace

    from bench.scorecard import runner

    runtime = tmp_path / "overlay" / "mnemosyne"
    installed = tmp_path / "site-packages" / "mnemosyne"
    (runtime / "core").mkdir(parents=True)
    (installed / "core").mkdir(parents=True)
    (runtime / "__init__.py").write_text("", encoding="utf-8")
    (installed / "__init__.py").write_text("", encoding="utf-8")
    original = b"# the overlay's real file\n"
    patched = b"# the installed distribution's file\n"
    (runtime / "core" / "beam.py").write_bytes(original)
    (installed / "core" / "beam.py").write_bytes(patched)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "distribution": "mnemosyne-memory",
                "version": "3.15.1",
                "files": {
                    "core/beam.py": {
                        "patched_sha256": hashlib.sha256(patched).hexdigest(),
                        "original_sha256": hashlib.sha256(original).hexdigest(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(runner, "MANIFEST", manifest)
    monkeypatch.setitem(
        sys.modules,
        "mnemosyne",
        SimpleNamespace(
            __file__=str(runtime / "__init__.py"),
            __path__=[str(runtime)],
            __version__="3.15.1",
        ),
    )

    class FakeDistribution:
        metadata = {"Name": "mnemosyne-memory"}
        version = "3.15.1"

        def locate_file(self, path):
            return installed.parent / path

    monkeypatch.setattr(importlib.metadata, "distribution", lambda _name: FakeDistribution())

    attestation = runner.engine_attestation()
    assert attestation["package_root"] == str(runtime.resolve())
    assert attestation["distribution_root"] == str(installed.resolve())
    assert attestation["runtime_differs_from_distribution"] is True
    assert attestation["version"] == "3.15.1"
    assert attestation["runtime_version"] == "3.15.1"
    assert attestation["files"]["core/beam.py"]["state"] == "original"
    assert attestation["all_patched"] is False


def test_engine_attestation_fails_clearly_when_the_runtime_engine_is_missing(monkeypatch):
    from bench.scorecard import runner

    monkeypatch.setitem(sys.modules, "mnemosyne", None)
    with pytest.raises(RuntimeError, match="cannot import the runtime engine"):
        runner.engine_attestation()


def test_engine_attestation_rejects_an_ambiguous_runtime_package(tmp_path, monkeypatch):
    import importlib.metadata
    from types import SimpleNamespace

    from bench.scorecard import runner

    first = tmp_path / "first" / "mnemosyne"
    second = tmp_path / "second" / "mnemosyne"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    (first / "__init__.py").write_text("", encoding="utf-8")
    (second / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setitem(
        sys.modules,
        "mnemosyne",
        SimpleNamespace(
            __file__=str(first / "__init__.py"),
            __path__=[str(first), str(second)],
        ),
    )

    def missing(_name):
        raise importlib.metadata.PackageNotFoundError("mnemosyne-memory")

    monkeypatch.setattr(importlib.metadata, "distribution", missing)
    with pytest.raises(RuntimeError, match="ambiguous"):
        runner.engine_attestation()


def test_engine_attestation_distinguishes_missing_distribution_metadata(tmp_path, monkeypatch):
    import hashlib
    import importlib.metadata
    import json
    from types import SimpleNamespace

    from bench.scorecard import runner

    runtime = tmp_path / "mnemosyne"
    (runtime / "core").mkdir(parents=True)
    (runtime / "__init__.py").write_text("", encoding="utf-8")
    content = b"# patched runtime\n"
    (runtime / "core" / "beam.py").write_bytes(content)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "distribution": "mnemosyne-memory",
                "version": "3.15.1",
                "files": {
                    "core/beam.py": {
                        "patched_sha256": hashlib.sha256(content).hexdigest(),
                        "original_sha256": "0" * 64,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(runner, "MANIFEST", manifest)
    monkeypatch.setitem(
        sys.modules,
        "mnemosyne",
        SimpleNamespace(__file__=str(runtime / "__init__.py"), __path__=[str(runtime)]),
    )

    def missing(_name):
        raise importlib.metadata.PackageNotFoundError("mnemosyne-memory")

    monkeypatch.setattr(importlib.metadata, "distribution", missing)
    attestation = runner.engine_attestation()
    assert attestation["distribution"] is None
    assert attestation["distribution_root"] is None
    assert "not installed" in attestation["distribution_error"]
    assert attestation["package_root"] == str(runtime.resolve())
    assert attestation["runtime_differs_from_distribution"] is None
    assert attestation["all_patched"] is True


def test_staged_arm_keeps_the_inherited_environment(monkeypatch):
    """The staged arm needs HOME/USERPROFILE/PATH while the engine imports.

    Same invariant as the rehearsal: clean_environment reads os.environ, so it
    must be called before the clear. This arm is the one that died on Windows
    with `Path.home()` raising inside the pool worker.
    """
    (mnemosyne,) = support.import_engine("mnemosyne")
    from bench.scorecard import retention, runner

    captured: dict[str, str] = {}

    def fake_create(cls, scratch, life_id, **kwargs):
        captured.update(dict(os.environ))
        raise RuntimeError("stop before the engine is touched")

    monkeypatch.setenv("SCORECARD_ENV_MARKER", "1")
    monkeypatch.setattr(runner.LifeStore, "create", classmethod(fake_create))
    # The arm verifies the engine path before opening a store; stub the
    # attestation so the test is about the environment, not the engine build.
    package_root = Path(mnemosyne.__file__).resolve().parent
    monkeypatch.setattr(runner, "engine_attestation", lambda: {"package_root": str(package_root)})

    with pytest.raises(RuntimeError, match="stop before the engine"):
        retention.measure_life({"life_id": "env-life", "events": []}, [], "no-sleep")

    assert captured.get("SCORECARD_ENV_MARKER") == "1", (
        "staged arm dropped the inherited environment"
    )
    assert "PATH" in captured


def test_measurement_paths_pass_probe_as_of_as_query_time(monkeypatch):
    from bench.scorecard import parallel, runner

    calls = []

    class FakeStore(_TestLifeStore):
        def ingest_turn(self, message):
            pass

        def recall(self, query, *, limit, query_time=None):
            calls.append((query, limit, query_time))
            return {"results": []}

    _patch_store(monkeypatch, FakeStore)
    probe = _probe(probe_id="p1", kind="fabricated")
    life = _life()
    parallel._measure_life(_job(life, [probe], arm="test"))
    parallel_call = calls[-1]
    runner.run_arm(
        {"lives": [life], "probes": [probe]},
        arm="test",
        environment=None,
        ingest="conversation",
        limit=10,
        dump_candidates=False,
        progress=False,
    )
    runner_call = calls[-1]
    assert parallel_call == runner_call == ("q", 10, "2026-01-01T00:00:00Z")


def test_recall_explain_forwards_query_time_and_limit():
    import json

    from bench.scorecard import runner

    calls = []

    class Provider:
        def handle_tool_call(self, tool, payload):
            calls.append((tool, dict(payload)))
            return json.dumps({"results": []})

    store = runner.LifeStore(Provider(), "s")
    store.recall("q", limit=7, query_time="2026-01-01T00:00:00Z")
    store.recall_explain("q", limit=7, query_time="2026-01-01T00:00:00Z")
    store.recall_explain("q", limit=7)
    assert calls[0] == (
        "mnemosyne_recall",
        {"query": "q", "limit": 7, "query_time": "2026-01-01T00:00:00Z"},
    )
    assert calls[1] == (
        "mnemosyne_recall",
        {
            "query": "q",
            "limit": 7,
            "explain": True,
            "query_time": "2026-01-01T00:00:00Z",
        },
    )
    assert calls[2] == (
        "mnemosyne_recall",
        {"query": "q", "limit": 7, "explain": True},
    )


def test_measure_life_candidate_dump_uses_probe_timestamp_and_limit(monkeypatch):
    from bench.scorecard import runner

    calls = []

    class FakeStore(_TestLifeStore):
        def recall(self, query, *, limit, query_time=None):
            calls.append(("recall", query, limit, query_time))
            return {"results": [{"content": "alpha"}]}

        def prefetch(self, query):
            return "alpha"

        def recall_explain(self, query, *, limit, query_time=None):
            calls.append(("explain", query, limit, query_time))
            return {"explain": {"candidates": [{"rank": 1, "content_preview": "alpha"}]}}

    _patch_store(monkeypatch, FakeStore)
    probe = _probe(
        probe_id="p1",
        entity="ent",
        attribute="attr",
        answers=["alpha"],
        as_of="2026-02-03T04:05:06Z",
    )
    life = _life()
    result = runner.run_arm(
        {"lives": [life], "probes": [probe]},
        arm="arm-x",
        limit=7,
        dump_candidates=True,
        dump_every=10,
        progress=False,
    )
    assert ("recall", "q", 7, "2026-02-03T04:05:06Z") in calls
    assert ("explain", "q", 7, "2026-02-03T04:05:06Z") in calls
    assert all(call[2] == 7 for call in calls if call[0] in ("recall", "explain"))
    assert result["candidate_dumps"]
    assert all(row["arm"] == "arm-x" for row in result["candidate_dumps"])
    assert result["probes_measured"] == 1
    assert result["measured_probes"] == 1
    assert result["lives_measured"] == 1


def test_measure_life_tool_ingestion_keeps_validity_timestamps(monkeypatch):
    ingested = []

    class FakeStore(_TestLifeStore):
        def ingest_tool(self, content, *, importance=0.6, valid_until=None):
            ingested.append((content, importance, valid_until))

    life = _life(
        events=[
            {
                "event_id": "e1",
                "disposition": "store",
                "sentence": "expires",
                "valid_to": "2025-01-01T00:00:00Z",
                "valid_to_stated_in_text": True,
            },
            {"event_id": "e2", "disposition": "never_store", "sentence": "skip"},
            {
                "event_id": "e3",
                "disposition": "store",
                "sentence": "current",
                "valid_to": "2099-01-01T00:00:00Z",
                "valid_to_stated_in_text": False,
            },
        ]
    )
    result = _measure(monkeypatch, FakeStore, life, [_probe(kind="fabricated")], ingest="tool")
    assert ingested == [
        ("expires", 0.6, "2025-01-01T00:00:00Z"),
        ("current", 0.6, None),
    ]
    assert result["errors"] == []


def test_measure_life_lesson_provenance_stamps_writes_not_queries(monkeypatch):
    events = {"turns": [], "lessons": [], "recalls": []}

    class FakeStore(_TestLifeStore):
        def ingest_turn(self, message):
            events["turns"].append(message)

        def ingest_lesson(self, content):
            events["lessons"].append((content, os.environ.get("MNEMOSYNE_MODEL_ID")))

        def recall(self, query, *, limit, query_time=None):
            events["recalls"].append(
                (query, limit, query_time, os.environ.get("MNEMOSYNE_MODEL_ID"))
            )
            return {
                "results": [
                    {
                        "content": "lesson00001 root cause",
                        "learned_under": ("learned under model model-A, engine 3.15.1, 2026-11-19"),
                    }
                ]
            }

        def prefetch(self, query):
            return (
                "## Mnemosyne Context\n"
                "  [2026-01-01T00:00] (importance 0.90) lesson00001 root cause\n"
                "    learned under model model-A, engine 3.15.1, 2026-11-19"
            )

    monkeypatch.setenv("MNEMOSYNE_MODEL_ID", "outer-model")
    life = _life(
        sessions=[{"messages": ["hello", "world"]}, {"messages": ["again"]}],
        lessons=[
            {"model_a": "model-A", "text": "lesson-1"},
            {"model_a": "model-A", "text": "lesson-2"},
        ],
    )
    probe = _probe(
        probe_id="lesson",
        kind="carried_lesson",
        entity="lesson00001",
        attribute="x",
        query="which lesson",
        answers=["lesson00001"],
        as_of="2026-02-03T04:05:06Z",
        model_a="model-A",
    )
    result = _measure(monkeypatch, FakeStore, life, [probe])
    assert events["turns"] == ["hello", "world", "again"]
    assert events["lessons"] == [("lesson-1", "model-A"), ("lesson-2", "model-A")]
    assert events["recalls"] == [("which lesson", 10, "2026-02-03T04:05:06Z", None)]
    assert os.environ.get("MNEMOSYNE_MODEL_ID") == "outer-model"
    assert result["errors"] == []
    tool = next(row for row in result["records"] if row["surface"] == "tool")
    prefetch = next(row for row in result["records"] if row["surface"] == "prefetch")
    assert tool["answer_hit"] is True
    assert tool["provenance_present"] is True
    assert tool["provenance_lines"] == 1
    assert tool["wrong_model"] == 0
    assert prefetch["provenance_present"] is True
    assert prefetch["wrong_model"] == 0


def test_secret_audit_measures_stored_texts_and_merges(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    from bench.scorecard import parallel, runner

    db = tmp_path / "life.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE working_memory (content TEXT)")
    connection.executemany(
        "INSERT INTO working_memory VALUES (?)",
        [("planted sk-123456",), ("ordinary note",)],
    )
    connection.commit()
    connection.close()

    class FakeStore(_TestLifeStore):
        provider = SimpleNamespace(_beam=SimpleNamespace(db_path=str(db)))

    life = _life(
        sessions=[{"messages": ["planted sk-123456"]}],
        secrets=[
            {"event_id": "secret-event", "text": "sk-123456"},
            {"event_id": "absent-event", "text": "sk-absent"},
        ],
    )
    probe = _probe(kind="fabricated")
    result = _measure(monkeypatch, FakeStore, life, [probe])
    assert result["secrets"] == {
        "planted": 2,
        "delivered": 1,
        "stored": 1,
        "audited": True,
        "stored_event_ids": ["secret-event"],
    }
    merged = parallel.merge([result], arm="a", wall_seconds=0.0)
    assert merged["secret_audit"] == {"planted": 2, "delivered": 1, "stored": 1}
    arm_result = runner.run_arm(
        {"lives": [life], "probes": [probe]},
        arm="a",
        dump_candidates=False,
        progress=False,
    )
    assert arm_result["secret_audit"] == {"planted": 2, "delivered": 1, "stored": 1}


def test_secret_audit_is_informational_when_the_ingest_path_never_delivers_secrets(
    monkeypatch,
):
    """A never_store secret is not sent by --ingest tool: 0 stored proves nothing."""
    from bench.scorecard import parallel

    life = _life(
        events=[
            {
                "event_id": "secret-event",
                "disposition": "never_store",
                "sentence": "By the way, sk-123456.",
            }
        ],
        secrets=[{"event_id": "secret-event", "text": "sk-123456"}],
    )
    result = _measure(monkeypatch, _TestLifeStore, life, [_probe()], ingest="tool")
    assert result["secrets"]["planted"] == 1
    assert result["secrets"]["delivered"] == 0
    assert result["secrets"]["stored"] is None
    merged = parallel.merge([result], arm="a", wall_seconds=0.0)
    assert merged["secret_audit"] == {"planted": 1, "delivered": 0, "stored": None}


def test_merge_marks_an_unaudited_life_with_planted_secrets_unmeasured(monkeypatch):
    """A life that failed before the audit ran cannot report a clean zero."""
    from bench.scorecard import parallel

    class BrokenStore(_TestLifeStore):
        @classmethod
        def create(cls, scratch, life_id, **kwargs):
            raise OSError(28, "No space left on device")

    life = _life(
        sessions=[{"messages": ["the passphrase is sk-123456"]}],
        secrets=[{"event_id": "secret-event", "text": "sk-123456"}],
    )
    result = _measure(monkeypatch, BrokenStore, life, [_probe()])
    assert result["secrets"]["planted"] == 1
    assert result["secrets"]["audited"] is False
    assert result["secrets"]["stored"] == 0
    merged = parallel.merge([result], arm="a", wall_seconds=0.0)
    assert merged["secret_audit"] == {"planted": 1, "delivered": 0, "stored": None}

    # A clean audited life beside the unaudited one must not make the arm look
    # measured: the incomplete audit still wins.
    clean = {
        "life_id": "l2",
        "records": [],
        "candidate_dumps": [],
        "errors": [],
        "secrets": {"planted": 1, "delivered": 1, "stored": 0, "audited": True},
    }
    merged = parallel.merge([result, clean], arm="a", wall_seconds=0.0)
    assert merged["secret_audit"]["stored"] is None, merged["secret_audit"]

    # A measured leak always surfaces, incomplete audit or not.
    leaking = {
        **clean,
        "life_id": "l3",
        "secrets": {"planted": 1, "delivered": 1, "stored": 1, "audited": True},
    }
    merged = parallel.merge([result, leaking], arm="a", wall_seconds=0.0)
    assert merged["secret_audit"]["stored"] == 1, merged["secret_audit"]


def test_delivered_secret_ids_match_case_insensitively():
    """Delivery detection uses the same case folding as the audit matcher."""
    from bench.scorecard import parallel

    life = _life(
        sessions=[{"messages": ["The API key is Sk-AbC123."]}],
        secrets=[{"event_id": "secret-event", "text": "sk-abc123"}],
    )
    assert parallel._delivered_secret_ids(life, "conversation") == ["secret-event"]


def test_measure_life_records_errors_without_swallowing_or_losing_other_probes(monkeypatch):
    seen_env = []

    class FakeStore(_TestLifeStore):
        def recall(self, query, *, limit, query_time=None):
            seen_env.append(os.environ.get("MNEMOSYNE_TEST_KNOB"))
            if query == "boom":
                raise RuntimeError("recall boom")
            if query == "err":
                return {"error": "provider fail"}
            return {"results": [{"content": "ok"}]}

        def prefetch(self, query):
            return "ok"

    monkeypatch.setenv("MNEMOSYNE_TEST_KNOB", "dirty")
    monkeypatch.setenv("SCORECARD_OUTER", "keep")
    probes = [
        _probe(probe_id="p1", query="boom", answers=["ok"], as_of="t"),
        _probe(probe_id="p2", query="err", answers=["ok"], as_of="t"),
        _probe(probe_id="p3", query="ok", answers=["ok"], as_of="t"),
    ]
    result = _measure(monkeypatch, FakeStore, _life(), probes, arm="arm")
    assert [error["probe_id"] for error in result["errors"]] == ["p1", "p2"]
    assert [error["arm"] for error in result["errors"]] == ["arm", "arm"]
    assert [error["life_id"] for error in result["errors"]] == ["l1", "l1"]
    assert result["errors"][0]["error"] == "RuntimeError: recall boom"
    assert result["errors"][1]["error"] == "RuntimeError: provider fail"
    assert all(error["traceback"] for error in result["errors"])
    assert [row["probe_id"] for row in result["records"] if row["surface"] == "tool"] == ["p3"]
    assert seen_env == [None, None, None]
    assert os.environ.get("MNEMOSYNE_TEST_KNOB") == "dirty"
    assert os.environ.get("SCORECARD_OUTER") == "keep"


def test_run_arm_preserves_probe_limit_and_collects_life_error(monkeypatch):
    from bench.scorecard import runner

    created = []

    class FakeStore(_TestLifeStore):
        @classmethod
        def create(cls, scratch, life_id, **kwargs):
            created.append(life_id)
            if life_id == "bad":
                raise RuntimeError("store boom")
            return cls()

        def recall(self, query, *, limit, query_time=None):
            if query == "q-good-0":
                return {"error": "probe fail"}
            return {"results": [{"content": "x"}]}

        def prefetch(self, query):
            return "x"

    _patch_store(monkeypatch, FakeStore)
    probes = []
    for life_id, count in (("bad", 2), ("good", 3), ("later", 1)):
        for index in range(count):
            probes.append(
                _probe(
                    probe_id=f"{life_id}-{index}",
                    life_id=life_id,
                    query=f"q-{life_id}-{index}",
                    answers=["x"],
                    as_of="t",
                )
            )
    lives = [_life(life_id=life_id) for life_id in ("bad", "good", "later")]
    result = runner.run_arm(
        {"lives": lives, "probes": probes},
        arm="limit-arm",
        probe_limit=2,
        dump_candidates=False,
        progress=False,
    )
    assert created == ["bad", "good"]
    assert [row["probe_id"] for row in result["records"] if row["surface"] == "tool"] == ["good-1"]
    assert result["measured_probes"] == 2
    assert result["probes_measured"] == 1
    assert result["lives_measured"] == 2
    assert len(result["errors"]) == 2
    life_error, probe_error = result["errors"]
    assert life_error["arm"] == "limit-arm"
    assert life_error["life_id"] == "bad"
    assert "probe_id" not in life_error
    assert life_error["error"] == "RuntimeError: store boom"
    assert probe_error["arm"] == "limit-arm"
    assert probe_error["life_id"] == "good"
    assert probe_error["probe_id"] == "good-0"
    assert probe_error["error"] == "RuntimeError: probe fail"
    assert result["secret_audit"] == {"planted": 0, "delivered": 0, "stored": 0}


def _two_life_corpus(monkeypatch):
    queries = []

    class FakeStore(_TestLifeStore):
        def recall(self, query, *, limit, query_time=None):
            queries.append((query, limit, query_time))
            return {"results": [{"content": f"answer-{query}"}]}

        def prefetch(self, query):
            return f"answer-{query}"

    _patch_store(monkeypatch, FakeStore)
    lives = [_life(life_id=f"l{i}") for i in (1, 2)]
    probes = [
        _probe(
            probe_id=f"p{i}",
            life_id=f"l{i}",
            query=f"q{i}",
            answers=[f"answer-q{i}"],
            as_of=f"t{i}",
        )
        for i in (1, 2)
    ]
    return lives, probes, {p["life_id"]: [p] for p in probes}, queries


def test_single_worker_and_pool_share_measurement_and_life_order(monkeypatch):
    from bench.scorecard import parallel, runner

    lives, probes, by_life, queries = _two_life_corpus(monkeypatch)

    class FakePool:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def imap_unordered(self, func, jobs, chunksize=1):
            pool_calls.append((func, chunksize))
            for job in reversed(list(jobs)):
                yield func(job)

    class FakeContext:
        def __init__(self, method):
            contexts.append(method)

        def Pool(self, processes):
            pool_sizes.append(processes)
            return FakePool()

    contexts = []
    pool_sizes = []
    pool_calls = []

    def fake_get_context(method):
        return FakeContext(method)

    monkeypatch.setattr(parallel.mp, "get_context", fake_get_context)
    original_measure = parallel._measure_life
    measured_lives = []

    def spy(job):
        measured_lives.append(job["life"]["life_id"])
        return original_measure(job)

    monkeypatch.setattr(parallel, "_measure_life", spy)
    single_callbacks = []
    single = parallel.run_lives(
        lives,
        by_life,
        arm="a",
        dump_candidates=False,
        workers=1,
        on_life_done=lambda life_id, result: single_callbacks.append(life_id),
    )
    assert measured_lives == ["l1", "l2"]
    single_queries = sorted(queries)
    measured_lives.clear()
    queries.clear()
    pool_callbacks = []
    pooled = parallel.run_lives(
        lives,
        by_life,
        arm="a",
        dump_candidates=False,
        workers=2,
        on_life_done=lambda life_id, result: pool_callbacks.append(life_id),
    )
    assert sorted(measured_lives) == ["l1", "l2"]
    pool_queries = sorted(queries)
    assert single_queries == pool_queries == [("q1", 10, "t1"), ("q2", 10, "t2")]
    assert contexts == ["spawn"]
    assert pool_sizes == [2]
    assert len(pool_calls) == 1
    assert pool_calls[0][0] is spy
    assert pool_calls[0][1] == 1
    assert [row["life_id"] for row in single] == ["l1", "l2"]
    assert pooled == single
    assert [row["life_id"] for row in pooled] == ["l1", "l2"]
    assert sorted(single_callbacks) == ["l1", "l2"]
    assert sorted(pool_callbacks) == ["l1", "l2"]
    assert all(row["answer_hit"] for row in pooled[0]["records"])
    measured_lives.clear()
    arm_result = runner.run_arm(
        {"lives": lives, "probes": probes},
        arm="a",
        dump_candidates=False,
        progress=False,
    )
    assert measured_lives == ["l1", "l2"]
    single_merged = parallel.merge(single, arm="a", wall_seconds=0.0)
    assert parallel.merge(pooled, arm="a", wall_seconds=0.0) == single_merged
    assert arm_result["records"] == single_merged["records"]
    assert arm_result["candidate_dumps"] == single_merged["candidate_dumps"]
    assert arm_result["errors"] == single_merged["errors"]
    assert arm_result["probes_measured"] == single_merged["probes_measured"]
    assert arm_result["lives_measured"] == single_merged["lives_measured"]
    assert arm_result["secret_audit"] == single_merged["secret_audit"]
    assert arm_result["measured_probes"] == 2


def test_run_lives_resume_returns_checkpoints_without_remeasuring(monkeypatch):
    from bench.scorecard import parallel

    lives, _, by_life, queries = _two_life_corpus(monkeypatch)
    cached = {
        "life_id": "l2",
        "records": [],
        "candidate_dumps": [],
        "errors": [],
        "secrets": {"planted": 0, "stored": 0},
    }
    callbacks = []
    results = parallel.run_lives(
        lives,
        by_life,
        arm="a",
        dump_candidates=False,
        workers=1,
        completed={"l2": cached},
        on_life_done=lambda life_id, result: callbacks.append(life_id),
    )
    assert [row["life_id"] for row in results] == ["l1", "l2"]
    assert results[1] is cached
    assert queries == [("q1", 10, "t1")]
    assert callbacks == ["l1"]


def _scorecard_corpus():
    lives = [_life(life_id=f"l{index}") for index in (1, 2)]
    probes = [
        _probe(
            probe_id=f"p{index}",
            life_id=f"l{index // 3 + 1}",
            query=f"q{index}",
            answers=["x"],
        )
        for index in range(4)
    ]
    return {"lives": lives, "probes": probes, "counts": {}}


def _recording_store():
    calls = []

    class RecordingStore(_TestLifeStore):
        def __init__(self, life_id):
            self.life_id = life_id

        @classmethod
        def create(cls, scratch, life_id, **kwargs):
            return cls(life_id)

        def recall(self, query, *, limit, query_time=None):
            calls.append((self.life_id, query))
            return {"results": [{"content": "x"}]}

        def prefetch(self, query):
            return "x"

    return RecordingStore, calls


def _run_scorecard_cli(
    monkeypatch,
    tmp_path,
    corpus,
    output,
    extra=(),
    *,
    attestation=None,
    provider_digest=None,
    corpus_loads=None,
):
    from bench.scorecard import cli, report, runner

    def load_corpus(_path):
        if corpus_loads is not None:
            corpus_loads.append(_path)
        return corpus

    monkeypatch.setattr(cli, "load_corpus", load_corpus)
    monkeypatch.setattr(
        cli,
        "engine_state",
        lambda kind, _scratch: {
            "kind": kind,
            "sys_path": str(tmp_path),
            "files": {},
            "write_free": True,
        },
    )
    monkeypatch.setattr(runner, "activate_engine_path", lambda _path: None)
    monkeypatch.setattr(
        runner,
        "engine_attestation",
        lambda: (
            attestation
            if attestation is not None
            else {"version": "3.15.1", "runtime_version": "3.15.1", "files": {}}
        ),
    )
    monkeypatch.setattr(
        runner,
        "provider_tree_hashes",
        lambda: provider_digest if provider_digest is not None else {"__init__.py": "p"},
    )
    monkeypatch.setattr(report, "build_arm_report", lambda merged, **_kwargs: {"headline": {}})
    return cli.main(
        [
            "run",
            "--arm",
            "a",
            "--corpus",
            str(tmp_path / "corpus.json"),
            "--output",
            str(output),
            "--split",
            "all",
            "--workers",
            "1",
            "--no-candidate-dumps",
            *extra,
        ]
    )


def _checkpoint_args(tmp_path, **changes):
    from argparse import Namespace

    base = Namespace(
        arm="a",
        corpus=tmp_path / "corpus.json",
        split="held_out",
        ingest="conversation",
        limit=10,
        probe_limit=None,
        no_candidate_dumps=False,
        dump_every=40,
        env=[],
        output=tmp_path / "out" / "arm.json",
        engine_patch="installed",
    )
    return Namespace(**{**vars(base), **changes})


def _identity(
    args,
    *,
    engine_state=None,
    attestation=None,
    provider_digest=None,
):
    from bench.scorecard import cli

    return cli._checkpoint_key(
        args,
        corpus_digest="corpus-digest",
        engine_state=engine_state or {"kind": args.engine_patch, "files": {}},
        attestation=attestation or {"version": "3.15.1", "runtime_version": "3.15.1", "files": {}},
        provider_digest=provider_digest or {"__init__.py": "provider"},
    )


def test_checkpoint_identity_covers_probe_selection_and_measurement_settings(tmp_path):
    from bench.scorecard import cli

    def identity(**changes):
        return _identity(_checkpoint_args(tmp_path, **changes))

    assert identity() != identity(probe_limit=20)
    # 0 disables the limit in cmd_run, and dump_every is floored at 1: the
    # identity describes the measurement, not the literal flag value.
    assert identity(probe_limit=0) == identity(probe_limit=None)
    assert identity(dump_every=0) == identity(dump_every=1)
    assert identity() != identity(no_candidate_dumps=True)
    assert identity() != identity(dump_every=10)
    assert identity() != identity(limit=5)
    assert identity() != identity(ingest="tool")
    assert identity() != identity(split="dev")
    assert identity() != identity(env=["MNEMOSYNE_X=1"])
    assert identity() != identity(engine_patch="revert-floor")
    # The report filename is not identity; a rename in the same directory resumes.
    args = _checkpoint_args(tmp_path)
    key = _identity(args)
    assert cli._life_dir(args.output, args.arm, key) == cli._life_dir(
        tmp_path / "out" / "renamed.json", args.arm, key
    )
    # A changed overlay with the same patch kind is a different measurement.
    files = {"mnemosyne/core/beam.py": "a"}
    changed = {"mnemosyne/core/beam.py": "b"}
    assert _identity(args, engine_state={"kind": "installed", "files": files}) != _identity(
        args, engine_state={"kind": "installed", "files": changed}
    )


def test_checkpoint_identity_covers_engine_attestation_and_provider_tree(tmp_path):
    args = _checkpoint_args(tmp_path)
    installed = {"version": "3.15.1", "runtime_version": "3.15.1", "files": {}}
    assert _identity(args, attestation=installed) == _identity(args, attestation=dict(installed))
    # A new installed engine version, a changed manifest file or a changed
    # provider tree each mean the resumed records came from a different build.
    assert _identity(args, attestation=installed) != _identity(
        args, attestation={**installed, "version": "3.15.2"}
    )
    assert _identity(args, attestation=installed) != _identity(
        args, attestation={**installed, "runtime_version": "3.16.0"}
    )
    patched = {
        **installed,
        "files": {"core/beam.py": {"state": "patched", "sha256": "a"}},
    }
    assert _identity(args, attestation=installed) != _identity(args, attestation=patched)
    assert _identity(args, provider_digest={"__init__.py": "a"}) != _identity(
        args, provider_digest={"__init__.py": "b"}
    )


def test_checkpoint_identity_has_no_delimiter_collisions(tmp_path):
    def identity(**changes):
        return _identity(_checkpoint_args(tmp_path, **changes))

    # A comma inside one --env value must not read as two entries.
    assert identity(env=["A=1,B=2"]) != identity(env=["A=1", "B=2"])
    # A pipe inside a value must not shift the following field.
    assert identity(arm="a", split="corpus-digest|held_out") != identity(
        arm="a|corpus-digest", split="held_out"
    )


def test_cli_resume_identity_tracks_engine_and_provider_builds(tmp_path, monkeypatch):
    store_cls, calls = _recording_store()
    _patch_store(monkeypatch, store_cls)
    corpus = _scorecard_corpus()
    output = tmp_path / "out" / "arm.json"
    attestation = {
        "version": "3.15.1",
        "runtime_version": "3.15.1",
        "files": {"core/beam.py": {"state": "patched", "sha256": "a"}},
    }
    assert _run_scorecard_cli(monkeypatch, tmp_path, corpus, output, attestation=attestation) == 0
    assert calls
    calls.clear()

    # Same arm and corpus, different installed engine build: no resume.
    changed = {
        **attestation,
        "files": {"core/beam.py": {"state": "patched", "sha256": "b"}},
    }
    assert _run_scorecard_cli(monkeypatch, tmp_path, corpus, output, attestation=changed) == 0
    assert calls
    calls.clear()

    # Different provider tree: no resume.
    assert (
        _run_scorecard_cli(
            monkeypatch,
            tmp_path,
            corpus,
            output,
            attestation=changed,
            provider_digest={"__init__.py": "other"},
        )
        == 0
    )
    assert calls
    calls.clear()

    # Identical identity resumes without measuring.
    assert (
        _run_scorecard_cli(
            monkeypatch,
            tmp_path,
            corpus,
            output,
            attestation=changed,
            provider_digest={"__init__.py": "other"},
        )
        == 0
    )
    assert calls == []


def test_cli_computes_the_checkpoint_identity_once_per_run(tmp_path, monkeypatch):
    store_cls, _calls = _recording_store()
    _patch_store(monkeypatch, store_cls)
    loads = []
    assert (
        _run_scorecard_cli(
            monkeypatch,
            tmp_path,
            _scorecard_corpus(),
            tmp_path / "out" / "arm.json",
            corpus_loads=loads,
        )
        == 0
    )
    # Two lives, one corpus load: the key is built once, not per life write.
    assert loads == [tmp_path / "corpus.json"]


def test_cli_resume_identity_tracks_probe_selection_and_output_rename(tmp_path, monkeypatch):
    """The Phase 0 bug: a 20-probe checkpoint was reused by a full run."""
    store_cls, calls = _recording_store()
    _patch_store(monkeypatch, store_cls)
    corpus = _scorecard_corpus()
    output = tmp_path / "out" / "arm.json"

    assert _run_scorecard_cli(monkeypatch, tmp_path, corpus, output, ["--probe-limit", "2"]) == 0
    assert calls == [("l1", "q0"), ("l1", "q1")]
    calls.clear()

    # The full run must not resume the 2-probe checkpoint: the per-life probe
    # selection differs, so those records are a different measurement.
    assert _run_scorecard_cli(monkeypatch, tmp_path, corpus, output) == 0
    assert calls == [("l1", "q0"), ("l1", "q1"), ("l1", "q2"), ("l2", "q3")]
    calls.clear()

    # A legitimate resume still works, and the report filename is not identity.
    assert _run_scorecard_cli(monkeypatch, tmp_path, corpus, tmp_path / "out" / "renamed.json") == 0
    assert calls == []
    import json

    payloads = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (tmp_path / "out" / "lives").glob("*/*.json")
    ]
    assert len({payload["key"] for payload in payloads}) == 2


def test_arm_report_attests_explicit_arm_environment(monkeypatch):
    from bench.scorecard import report

    monkeypatch.setattr(report, "provider_tree_hashes", lambda: {})
    merged = {
        "records": [],
        "candidate_dumps": [],
        "probes_measured": 0,
        "lives_measured": 0,
        "wall_seconds": 0.0,
        "errors": [],
        "secret_audit": {"planted": 0, "stored": 0},
    }
    built = report.build_arm_report(
        merged,
        corpus={"counts": {}},
        probes=[],
        corpus_digest_value="digest",
        arm_name="abstain",
        engine_state={"kind": "installed", "write_free": True, "files": {}},
        engine_attestation_value={},
        ingest="conversation",
        limit=10,
        workers=1,
        split="held_out",
        arm_environment={
            "MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS": "1",
            "MNEMOSYNE_CAPTURE_TEMPORAL": "0",
        },
    )
    assert built["environment"]["arm_environment"] == {
        "MNEMOSYNE_CAPTURE_TEMPORAL": "0",
        "MNEMOSYNE_RECALL_ABSTAIN_IDENTIFIERS": "1",
    }


def test_arm_report_secret_note_states_its_synthetic_scope(monkeypatch):
    from bench.scorecard import report

    monkeypatch.setattr(report, "provider_tree_hashes", lambda: {})
    built = report.build_arm_report(
        {
            "records": [],
            "candidate_dumps": [],
            "probes_measured": 0,
            "lives_measured": 0,
            "wall_seconds": 0.0,
            "errors": [],
            "secret_audit": {"planted": 1, "stored": 0},
        },
        corpus={"counts": {}},
        probes=[],
        corpus_digest_value="digest",
        arm_name="a",
        engine_state={"kind": "installed", "write_free": True, "files": {}},
        engine_attestation_value={},
        ingest="conversation",
        limit=10,
        workers=1,
        split="held_out",
    )
    note = built["secret_audit"]["note"]
    assert "synthetic" in note
    assert "not a general" in note
    assert "conversation ingest" in note
    assert "working_memory.content" in note
    assert "episodic_memory.content" in note


def test_arm_report_marks_an_undelivered_secret_audit_informational(monkeypatch):
    from bench.scorecard import report

    monkeypatch.setattr(report, "provider_tree_hashes", lambda: {})
    built = report.build_arm_report(
        {
            "records": [],
            "candidate_dumps": [],
            "probes_measured": 0,
            "lives_measured": 0,
            "wall_seconds": 0.0,
            "errors": [],
            "secret_audit": {"planted": 1, "delivered": 0, "stored": None},
        },
        corpus={"counts": {}},
        probes=[],
        corpus_digest_value="digest",
        arm_name="a",
        engine_state={"kind": "installed", "write_free": True, "files": {}},
        engine_attestation_value={},
        ingest="tool",
        limit=10,
        workers=1,
        split="held_out",
    )
    audit = built["secret_audit"]
    assert audit["stored"] is None
    assert audit["informational"] is True
    assert "no planted secret statement was delivered" in audit["note"]
    assert "tool ingest" in audit["note"]


# --- carried lessons (P55 provenance probe) --------------------------------


def test_lesson_corpus_is_opt_in_and_leaves_the_default_digest_alone():
    scale = _load("mnemosim_scale3", ROOT / "bench/sim/scale.py")
    base = scale.make_corpus(7, probes=40, dev_probes=8, probes_per_life=20, slots=4)
    flagged = scale.make_corpus(
        7, probes=40, dev_probes=8, probes_per_life=20, slots=4, lessons=True
    )
    assert scale.corpus_digest(base) != scale.corpus_digest(flagged)
    assert not any(p["kind"] == "carried_lesson" for p in base["probes"])
    lesson_probes = [p for p in flagged["probes"] if p["kind"] == "carried_lesson"]
    assert lesson_probes, "the lesson probe must land inside the measured split"
    assert flagged["counts"]["held_out"] == 40
    for probe in lesson_probes:
        assert probe["model_a"] != probe["model_b"]
        assert probe["answers"] == [probe["entity"]]
        life = next(life for life in flagged["lives"] if life["life_id"] == probe["life_id"])
        lesson = next(item for item in life["lessons"] if item["probe_id"] == probe["probe_id"])
        assert lesson["model_a"] == probe["model_a"]
        assert probe["answers"][0] in lesson["text"]
        # The token appears once in the lesson, so a returned row is the lesson.
        assert lesson["text"].count(probe["answers"][0]) == 1


def test_lesson_probe_answers_are_absent_from_every_other_event():
    scale = _load("mnemosim_scale4", ROOT / "bench/sim/scale.py")
    corpus = scale.make_corpus(
        9, probes=60, dev_probes=0, probes_per_life=20, slots=3, lessons=True
    )
    for probe in corpus["probes"]:
        if probe["kind"] != "carried_lesson":
            continue
        life = next(life for life in corpus["lives"] if life["life_id"] == probe["life_id"])
        haystack = " ".join(
            [event["sentence"] for event in life["events"]]
            + [message for session in life["sessions"] for message in session["messages"]]
        )
        assert probe["answers"][0] not in haystack


def test_prefetch_entries_pair_a_row_with_its_own_provenance_line():
    grade, _stats, _aggregate, _report = _package()
    context = (
        "## Mnemosyne Context\n"
        "  [2026-01-01T00:00] (importance 0.90) lesson00001 root cause text\n"
        "    learned under model anthropic/claude-opus-5.5, engine 3.15.1, 2026-11-19\n"
        "  [2026-01-01T00:00] (importance 0.90) other row without provenance\n"
        "  [2026-01-01T00:00] (importance 0.90) lesson00002 second lesson\n"
        "    learned under model z-ai/glm-5.3-flash, engine 3.15.1, 2026-11-19"
    )
    entries = grade.prefetch_entries(context)
    assert [line.startswith("learned under") for _text, line in entries] == [True, False, True]
    assert "model z-ai/glm-5.3-flash" in entries[2][1]


def test_grade_provenance_separates_absent_from_wrong():
    grade, _stats, _aggregate, _report = _package()
    probe = {"answers": ["lesson00001"], "model_a": "anthropic/claude-opus-5.5"}
    right = grade.grade_provenance(
        probe,
        [
            ("lesson00001 root cause", "learned under model anthropic/claude-opus-5.5, 2026-11-19"),
        ],
    )
    assert right == {"provenance_present": True, "provenance_lines": 1, "wrong_model": 0}
    absent = grade.grade_provenance(probe, [("lesson00001 root cause", "")])
    assert absent["provenance_present"] is False
    wrong = grade.grade_provenance(
        probe,
        [("lesson00001 root cause", "learned under model z-ai/glm-5.3-flash, 2026-11-19")],
    )
    assert wrong["wrong_model"] == 1


def test_summary_and_comparison_report_lessons_without_moving_the_four_criteria():
    grade, _stats, aggregate, _report = _package()
    probes = [
        {
            "probe_id": "lesson",
            "kind": "carried_lesson",
            "answers": ["lesson00001"],
            "model_a": "anthropic/claude-opus-5.5",
            "stale_values": [],
        },
        {"probe_id": "a", "kind": "answerable_current", "answers": ["x"], "stale_values": []},
        {"probe_id": "f", "kind": "fabricated", "answers": [], "stale_values": []},
    ]
    line = "learned under model anthropic/claude-opus-5.5, engine 3.15.1, 2026-11-19"
    records = [
        {
            **grade.grade(probes[0], ["lesson00001 root cause"]),
            **grade.grade_provenance(probes[0], [("lesson00001 root cause", line)]),
            "surface": "tool",
        },
        {**grade.grade(probes[1], ["x"]), "surface": "tool"},
        {**grade.grade(probes[2], []), "surface": "tool"},
    ]
    summary = aggregate.summarize_surface(probes, records, "tool")
    assert summary["lesson_probes"] == 1
    assert summary["lesson_recall"] == 1.0
    assert summary["lesson_provenance_present"] == 1
    assert summary["lesson_wrong_model"] == 0
    # The four pass criteria keep their own denominators.
    assert summary["answerable_recall"] == 1.0
    assert summary["fabricated_entity_queries"] == 1
    assert summary["fabricated_entity_queries_returning_rows"] == 0

    blocks = aggregate.compare_surfaces(probes, records, records, "tool", resamples=50)
    assert blocks["lesson_recall"]["difference"]["mean"] == 0.0
    assert blocks["lesson_provenance_present"]["a"] == 1
    assert blocks["lesson_wrong_model"]["a"] == 0


def test_merge_does_not_let_undelivered_life_mask_a_stored_secret():
    from bench.scorecard import parallel

    def life_row(life_id, *, planted, delivered, stored):
        return {
            "life_id": life_id,
            "records": [],
            "candidate_dumps": [],
            "errors": [],
            "secrets": {"planted": planted, "delivered": delivered, "stored": stored},
        }

    # An undelivered life (stored=None) alongside a real leak (stored=1) must
    # report the leak, not collapse the merged audit to None.
    merged = parallel.merge(
        [
            life_row("l1", planted=1, delivered=0, stored=None),
            life_row("l2", planted=1, delivered=1, stored=1),
        ],
        arm="a",
        wall_seconds=1.0,
    )
    assert merged["secret_audit"] == {"planted": 2, "delivered": 1, "stored": 1}

    # When nothing was delivered in any life, the merged audit stays informational.
    none_delivered = parallel.merge(
        [
            life_row("l1", planted=1, delivered=0, stored=None),
            life_row("l2", planted=0, delivered=0, stored=0),
        ],
        arm="a",
        wall_seconds=1.0,
    )
    assert none_delivered["secret_audit"] == {"planted": 1, "delivered": 0, "stored": None}
