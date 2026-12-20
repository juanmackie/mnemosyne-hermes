"""Pending approvals must be claimed before a concurrent apply can write."""

import json
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "integrations" / "hermes-provider"))
import hermes_memory_provider as provider_module  # noqa: E402


class _TransactionalConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._defer_commit = False

    def commit(self):
        if not self._defer_commit:
            super().commit()

    def _real_commit(self):
        super().commit()


@contextmanager
def _deferred_commits(conn):
    conn._defer_commit = True
    try:
        yield
    except BaseException:
        conn._defer_commit = False
        conn.rollback()
        raise
    else:
        conn._defer_commit = False
        conn._real_commit()


def _engine_transaction_modules():
    mnemosyne = types.ModuleType("mnemosyne")
    mnemosyne.__path__ = []
    core = types.ModuleType("mnemosyne.core")
    core.__path__ = []
    beam = types.ModuleType("mnemosyne.core.beam")
    beam._deferred_commits = _deferred_commits
    return {"mnemosyne": mnemosyne, "mnemosyne.core": core, "mnemosyne.core.beam": beam}


class _Beam:
    def __init__(self, started, release):
        self.started = started
        self.release = release
        self.calls = 0

    def remember(self, **_kwargs):
        self.calls += 1
        self.started.set()
        assert self.release.wait(2)
        return "memory-id"


class PendingApplyTests(unittest.TestCase):
    def test_concurrent_pending_apply_only_applies_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp_path = Path(temp_dir)
            pending_dir = tmp_path / "pending" / "memory"
            pending_dir.mkdir(parents=True)
            pending_id = "deadbeef"
            (pending_dir / f"{pending_id}.json").write_text(
                json.dumps({"id": pending_id, "payload": {"content": "approved memory"}})
            )
            constants = types.ModuleType("hermes_constants")
            constants.get_hermes_home = lambda: tmp_path
            veracity = types.ModuleType("mnemosyne.core.veracity_consolidation")
            veracity.clamp_veracity = lambda value, **_kwargs: value
            started, release = threading.Event(), threading.Event()
            provider = provider_module.MnemosyneMemoryProvider()
            provider._beam = _Beam(started, release)
            provider._default_scope = "default"
            provider._asserted_caller_metadata = lambda value: value
            results = []
            with patch.dict(
                sys.modules,
                {
                    "hermes_constants": constants,
                    "mnemosyne.core.veracity_consolidation": veracity,
                },
            ):
                worker = threading.Thread(
                    target=lambda: results.append(
                        provider._handle_apply_pending({"pending_ids": [pending_id]})
                    )
                )
                worker.start()
                self.assertTrue(started.wait(2))
                second = json.loads(provider._handle_apply_pending({"pending_ids": [pending_id]}))
                self.assertEqual(second["applied_count"], 0)
                self.assertIn("claimed", second["failed"][0]["error"])
                release.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(provider._beam.calls, 1)
            self.assertFalse((pending_dir / f"{pending_id}.json").exists())
            self.assertFalse((pending_dir / f"{pending_id}.json.applying").exists())

    def test_pending_replay_releases_the_claim_for_non_string_content(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp_path = Path(temp_dir)
            pending_dir = tmp_path / "pending" / "memory"
            pending_dir.mkdir(parents=True)
            pending_id = "badc0de"
            record_path = pending_dir / f"{pending_id}.json"
            record_path.write_text(
                json.dumps({"id": pending_id, "payload": {"content": {"nested": "value"}}})
            )
            constants = types.ModuleType("hermes_constants")
            constants.get_hermes_home = lambda: tmp_path
            veracity = types.ModuleType("mnemosyne.core.veracity_consolidation")
            veracity.clamp_veracity = lambda value, **_kwargs: value
            calls = []
            provider = provider_module.MnemosyneMemoryProvider()
            provider._beam = SimpleNamespace(
                remember=lambda **kwargs: calls.append(kwargs) or "memory-id"
            )
            provider._default_scope = "default"
            provider._asserted_caller_metadata = lambda value: value
            with patch.dict(
                sys.modules,
                {
                    "hermes_constants": constants,
                    "mnemosyne.core.veracity_consolidation": veracity,
                },
            ):
                first = json.loads(provider._handle_apply_pending({"pending_ids": [pending_id]}))
                self.assertEqual(first["applied_count"], 0)
                self.assertIn("expected a string", first["failed"][0]["error"])
                self.assertEqual(calls, [])
                self.assertFalse(record_path.with_suffix(record_path.suffix + ".applying").exists())
                self.assertTrue(record_path.exists())
                # The released claim makes a corrected record retryable.
                record_path.write_text(
                    json.dumps({"id": pending_id, "payload": {"content": "approved"}})
                )
                second = json.loads(provider._handle_apply_pending({"pending_ids": [pending_id]}))
            self.assertEqual(second["applied_count"], 1, second)
            self.assertEqual(len(calls), 1)
            self.assertFalse(record_path.exists())

    def test_prefetch_cache_payload_keeps_recall_ids_per_call(self):
        provider = provider_module.MnemosyneMemoryProvider()
        provider._beam = object()
        provider._prefetch_profile = "general"
        provider._prefetch_cache_enabled = lambda: True
        provider._prefetch_cache_key = lambda query, _session, _profile: (query,)
        profile = SimpleNamespace(sources=["bank"], dedup=False)
        first_recalled = threading.Event()
        second_recalled = threading.Event()

        def bank(query, _session, _profile):
            memory_id = query.upper()
            recall_ids = [(memory_id, "working")]
            counts = {"selected": 1, "rows_seen": 1}
            provider._prefetch_call_state.recall_ids = recall_ids
            provider._prefetch_call_state.bank_counts = counts
            # Reproduce the old shared-field race as well as the production
            # per-call data: query B overwrites diagnostics before A caches.
            provider._prefetch_last_recall_ids = recall_ids
            provider._prefetch_last_bank_counts = counts
            if query == "a":
                first_recalled.set()
                self.assertTrue(second_recalled.wait(2))
            else:
                second_recalled.set()
            return f"context {query}"

        provider._prefetch_bank = bank
        provider._prefetch_model_slots = lambda *_args: ""
        provider._prefetch_identity = lambda *_args: ""
        results = {}
        with patch.object(provider_module, "_resolve_profile", return_value=profile):
            first = threading.Thread(target=lambda: results.setdefault("a", provider.prefetch("a")))
            second = threading.Thread(
                target=lambda: results.setdefault("b", provider.prefetch("b"))
            )
            first.start()
            self.assertTrue(first_recalled.wait(2))
            second.start()
            first.join(2)
            second.join(2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(results, {"a": "context a", "b": "context b"})
        self.assertEqual(provider._prefetch_cache[("a",)][3], [("A", "working")])
        self.assertEqual(provider._prefetch_cache[("b",)][3], [("B", "working")])

    def test_sync_turn_failure_rolls_back_prior_role_write_and_retry_completes(self):
        class FailingBeam:
            def __init__(self):
                self.conn = sqlite3.connect(
                    ":memory:", factory=_TransactionalConnection, check_same_thread=False
                )
                self.conn.execute("CREATE TABLE writes (content TEXT NOT NULL)")
                self.conn.commit()
                self.fail_on_call = 2
                self.calls = 0

            def remember(self, *, content, **_kwargs):
                self.calls += 1
                if self.calls == self.fail_on_call:
                    raise RuntimeError("injected second-role failure")
                self.conn.execute("INSERT INTO writes VALUES (?)", (content,))
                self.conn.commit()
                return "memory-id"

        provider = provider_module.MnemosyneMemoryProvider()
        beam = FailingBeam()
        provider._beam = beam
        provider._agent_context = "primary"
        provider._default_scope = "default"
        provider._sync_roles = {"user", "assistant"}
        provider._auto_sleep_enabled = False
        provider._turn_count = 0

        with patch.dict(sys.modules, _engine_transaction_modules()):
            provider.sync_turn("a sufficiently long user request", "a sufficiently long answer")
        self.assertEqual(beam.conn.execute("SELECT content FROM writes").fetchall(), [])
        diagnostics = provider._sync_turn_diagnostics()
        self.assertEqual(diagnostics["failed"], 1)
        self.assertEqual(diagnostics["completed"], 0)

        beam.fail_on_call = None
        with patch.dict(sys.modules, _engine_transaction_modules()):
            provider.sync_turn("a sufficiently long user request", "a sufficiently long answer")
        self.assertEqual(
            beam.conn.execute("SELECT content FROM writes ORDER BY rowid").fetchall(),
            [
                ("[USER] a sufficiently long user request",),
                ("[ASSISTANT] a sufficiently long answer",),
            ],
        )
        diagnostics = provider._sync_turn_diagnostics()
        self.assertEqual(diagnostics["failed"], 1)
        self.assertEqual(diagnostics["completed"], 1)

    def test_concurrent_sync_turns_commit_as_whole_turns(self):
        first_entered = threading.Event()
        release_first = threading.Event()

        class BlockingBeam:
            def __init__(self):
                self.conn = sqlite3.connect(
                    ":memory:", factory=_TransactionalConnection, check_same_thread=False
                )
                self.conn.execute("CREATE TABLE writes (content TEXT NOT NULL)")
                self.conn.commit()

            def remember(self, *, content, **_kwargs):
                if content.startswith("[USER] first question"):
                    first_entered.set()
                    assert release_first.wait(2)
                self.conn.execute("INSERT INTO writes VALUES (?)", (content,))
                self.conn.commit()
                return content

        provider = provider_module.MnemosyneMemoryProvider()
        provider._beam = BlockingBeam()
        provider._agent_context = "primary"
        provider._default_scope = "default"
        provider._sync_roles = {"user", "assistant"}
        provider._auto_sleep_enabled = False
        provider._turn_count = 0
        errors = []

        def sync(question, answer):
            try:
                provider.sync_turn(question, answer)
            except BaseException as exc:
                errors.append(exc)

        first = threading.Thread(target=sync, args=("first question", "first answer long enough"))
        second = threading.Thread(
            target=sync, args=("second question", "second answer long enough")
        )
        with patch.dict(sys.modules, _engine_transaction_modules()):
            first.start()
            self.assertTrue(first_entered.wait(2))
            second.start()
            release_first.set()
            first.join(2)
            second.join(2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        rows = {row[0] for row in provider._beam.conn.execute("SELECT content FROM writes")}
        diagnostics = provider._sync_turn_diagnostics()
        self.assertEqual(diagnostics["completed"], 2, diagnostics)
        self.assertEqual(diagnostics["failed"], 0, diagnostics)
        self.assertEqual(
            rows,
            {
                "[USER] first question",
                "[ASSISTANT] first answer long enough",
                "[USER] second question",
                "[ASSISTANT] second answer long enough",
            },
        )


class CapturePolicyTests(unittest.TestCase):
    """An absent capture helper must not become a plaintext write."""

    def test_absent_helper_without_detector_fails_closed(self):
        with (
            patch.object(provider_module, "_capture_helpers", return_value=None),
            patch.object(provider_module, "_engine_secret_detector", return_value=None),
        ):
            self.assertEqual(provider_module._redact_capture_text("opaque value"), "[REDACTED]")
            self.assertEqual(provider_module._redact_capture_text(""), "")
            self.assertEqual(
                provider_module._redact_capture_metadata({"id": "abc123", "count": 2}),
                {"id": "[REDACTED]", "count": 2},
            )
            self.assertTrue(provider_module._capture_has_credential("opaque value"))

    def test_absent_helper_uses_the_upstream_detector(self):
        def detector(value):
            return ["github_token"] if "ghp_" in value else []

        with (
            patch.object(provider_module, "_capture_helpers", return_value=None),
            patch.object(provider_module, "_engine_secret_detector", return_value=detector),
        ):
            self.assertEqual(provider_module._redact_capture_text("ghp_token"), "[REDACTED]")
            self.assertEqual(
                provider_module._redact_capture_text("ordinary id 12345"),
                "ordinary id 12345",
            )
            self.assertTrue(provider_module._capture_has_credential("ghp_token"))
            self.assertFalse(provider_module._capture_has_credential("MariaDB"))
            # Two distinct credential-bearing keys must both survive.
            self.assertEqual(
                provider_module._redact_capture_metadata({"ghp_one": "first", "ghp_two": "second"}),
                {"[REDACTED]": "first", "[REDACTED_2]": "second"},
            )

    def test_staged_record_keeps_action_and_target(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp_path = Path(temp_dir)
            constants = types.ModuleType("hermes_constants")
            constants.get_hermes_home = lambda: tmp_path
            with patch.dict(sys.modules, {"hermes_constants": constants}):
                pid = provider_module._stage_pending_write(
                    {
                        "tool": "mnemosyne_batch",
                        "action": "forget",
                        "memory_id": "a1b2c3d4",
                        "content": "staged text",
                    }
                )
            record = json.loads((tmp_path / "pending" / "memory" / f"{pid}.json").read_text())
            self.assertEqual(record["payload"]["action"], "forget")
            self.assertEqual(record["payload"]["memory_id"], "a1b2c3d4")

    def test_pending_operation_keeps_the_declared_operation(self):
        action, operation, error = provider_module.MnemosyneMemoryProvider._pending_operation(
            {
                "action": "update",
                "memory_id": "m1",
                "content": "new text",
            }
        )
        self.assertIsNone(error)
        self.assertEqual(action, "update")
        self.assertEqual(operation["memory_id"], "m1")

    def test_pending_operation_rejects_an_ambiguous_legacy_target(self):
        action, operation, error = provider_module.MnemosyneMemoryProvider._pending_operation(
            {
                "content": "replacement",
                "memory_id": "m1",
            }
        )
        self.assertIsNone(action)
        self.assertIsNone(operation)
        self.assertIn("ambiguous", error)

    def test_pending_operation_redacts_a_spoofed_payload(self):
        token = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
        _, operation, error = provider_module.MnemosyneMemoryProvider._pending_operation(
            {
                "action": "remember",
                "content": f"keep {token} me",
                "metadata": {"note": token, "count": 2},
            }
        )
        self.assertIsNone(error)
        self.assertNotIn(token, operation["content"])
        self.assertNotIn(token, operation["metadata"]["note"])
        self.assertEqual(operation["metadata"]["count"], 2)


class BatchStagingTests(unittest.TestCase):
    """A batch stages nothing when one of its records cannot be built."""

    def test_batch_builds_every_record_before_writing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp_path = Path(temp_dir)
            constants = types.ModuleType("hermes_constants")
            constants.get_hermes_home = lambda: tmp_path
            with (
                patch.dict(sys.modules, {"hermes_constants": constants}),
                self.assertRaises(TypeError),
            ):
                provider_module._stage_pending_batch(
                    [
                        {"action": "remember", "payload": {"content": "fine"}},
                        {
                            "action": "update",
                            "payload": {
                                "memory_id": "m1",
                                "metadata": {"bad": object()},
                            },
                        },
                    ]
                )
            self.assertEqual(list((tmp_path / "pending" / "memory").glob("*.json")), [])

    def test_batch_write_failure_leaves_no_staged_records(self):
        """A mid-batch ENOSPC unlinks the records already written."""
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp_path = Path(temp_dir)
            constants = types.ModuleType("hermes_constants")
            constants.get_hermes_home = lambda: tmp_path
            real_write = provider_module._write_pending_record
            calls = []

            def flaky_write(record):
                calls.append(record["id"])
                if len(calls) == 2:
                    raise OSError(28, "No space left on device")
                return real_write(record)

            with (
                patch.dict(sys.modules, {"hermes_constants": constants}),
                patch.object(provider_module, "_write_pending_record", side_effect=flaky_write),
                self.assertRaises(OSError),
            ):
                provider_module._stage_pending_batch(
                    [
                        {"action": "remember", "payload": {"content": "first"}},
                        {"action": "remember", "payload": {"content": "second"}},
                    ]
                )
            self.assertEqual(len(calls), 2)
            self.assertEqual(list((tmp_path / "pending" / "memory").glob("*.json")), [])

    def test_update_without_content_stages_an_empty_summary(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp_path = Path(temp_dir)
            constants = types.ModuleType("hermes_constants")
            constants.get_hermes_home = lambda: tmp_path
            with patch.dict(sys.modules, {"hermes_constants": constants}):
                staged = provider_module._stage_pending_batch(
                    [
                        {
                            "action": "update",
                            "payload": {"memory_id": "m1", "importance": 0.7},
                        }
                    ]
                )
            record = json.loads(
                (tmp_path / "pending" / "memory" / f"{staged[0]['pending_id']}.json").read_text()
            )
            self.assertEqual(record["summary"], "")
            self.assertNotIn("content", record["payload"])
            self.assertEqual(record["payload"]["memory_id"], "m1")


if __name__ == "__main__":
    unittest.main()
