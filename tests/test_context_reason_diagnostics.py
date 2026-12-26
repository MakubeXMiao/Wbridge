"""Fixed bounded reason diagnostics on synthetic context business paths."""
import copy
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_context_runtime as fixture
from wechat_bridge import context_runtime as context, recent_context, runtime_logs
from wechat_bridge.store import load_json


class ContextReasonDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.ContextRuntime(methodName="runTest")
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.store = self.f.f.worker.store
        self.log = Path(self.store.state_dir) / "serve-supervision.jsonl"
        self.private = ["SYNTHETIC_PRIVATE_BODY", "SYNTHETIC_PRIVATE_REPLY",
                        "SYNTHETIC_PRIVATE_DELTA", "SYNTHETIC_PRIVATE_TOKEN",
                        "SYNTHETIC_PRIVATE_LEASE", "SYNTHETIC_PRIVATE_CONTEXT"]

    def events(self):
        rows = []
        for path in (Path(str(self.log) + ".1"), self.log):
            if path.exists():
                for line in path.read_text().splitlines():
                    row = json.loads(line)
                    if row.get("event") == "context_diagnostic":
                        rows.append(row)
        return rows

    def assert_event(self, operation, status, reason):
        row = self.events()[-1]
        self.assertEqual(set(row), {"event", "schema_version", "component", "operation",
                                    "status", "reason", "at"})
        self.assertEqual(row["event"], "context_diagnostic")
        self.assertEqual(row["schema_version"], 1)
        self.assertEqual(row["component"], "recent")
        self.assertEqual((row["operation"], row["status"], row["reason"]),
                         (operation, status, reason))
        self.assertTrue(type(row["at"]) in (int, float) and math.isfinite(row["at"]))
        self.assertGreaterEqual(row["at"], 0)
        raw = json.dumps(self.events())
        for value in self.private:
            self.assertNotIn(value, raw)
        self.assertNotIn(str(self.f.f.base), raw)
        return row

    def prepared(self):
        batch = self.f.batch(self.private[0])
        call = self.f.reply(batch, self.private[1])
        delta = self.f.delta(batch, topic=self.private[2])
        return batch, call, delta

    def seeded(self):
        batch, call, delta = self.prepared()
        result = self.f.commit(call, batch, delta)
        self.assertEqual(result["status"], "applied")
        return batch, call, result

    def maintain(self, now=None):
        return context.recent_context_maintain(self.store,
            clock=lambda: self.f.f.now if now is None else now)["recent"]

    def test_applied_commit_persists_fixed_reason_without_adding_worker_clock_calls(self):
        batch, call, delta = self.prepared()
        queued = copy.deepcopy(call.result)
        with patch.object(self.f.f.worker, "clock", wraps=self.f.f.worker.clock) as clock:
            result = self.f.commit(call, batch, delta)
        self.assertEqual(clock.call_count, 1)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(call.result, queued)
        self.assertEqual(set(result), {"status", "entry_id", "snapshot_id"})
        row = self.assert_event("commit", "applied", "applied")
        for key in ("entry_id", "snapshot_id", "lease", "batch", "source_message_ids", "scope"):
            self.assertNotIn(key, row)
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)

    def test_disabled_no_candidate_and_rejected_commit_reasons_are_persistent(self):
        with patch.dict(os.environ, {"WECHAT_RECENT_CONTEXT": "0"}):
            self.assertEqual(self.f.f.worker.context_commit(None, None),
                             {"status": "skipped", "reason": "disabled"})
        self.assert_event("commit", "skipped", "disabled")
        batch, call, _ = self.prepared()
        self.assertEqual(self.f.f.worker.context_commit(call.context_capsule, None),
                         {"status": "skipped", "reason": "no_candidate"})
        self.assert_event("commit", "skipped", "no_candidate")
        self.assertEqual(self.f.f.worker.context_commit(call.context_capsule, None),
                         {"status": "skipped", "reason": "capsule_unavailable"})
        self.assert_event("commit", "skipped", "capsule_unavailable")
        batch, call, delta = self.prepared()
        delta["topic"] = self.private[2] * 5
        before = copy.deepcopy(call.result)
        self.assertEqual(self.f.commit(call, batch, delta),
                         {"status": "skipped", "reason": "invalid_candidate"})
        self.assertEqual(call.result, before)
        self.assert_event("commit", "skipped", "invalid_candidate")
        self.assertFalse(self.f.recent_path.exists())

    def test_bad_snapshot_is_still_physically_cleared_and_fixed_reason_is_logged(self):
        self.seeded()
        self.f.recent_path.write_text('{"private":"SYNTHETIC_PRIVATE_BODY"}')
        result = self.maintain()
        self.assertEqual(result["status"], "cleared")
        self.assertFalse(self.f.recent_path.exists())
        self.assert_event("maintain", "cleared", "storage_invalid")

    def test_wrong_scope_is_still_cleared_without_logging_scope(self):
        self.seeded()
        original = context._current_scope(self.store)
        changed = dict(original, owner_id="SYNTHETIC_PRIVATE_OTHER_OWNER",
                       conversation_id="SYNTHETIC_PRIVATE_OTHER_OWNER")
        with patch.object(context, "_current_scope", return_value=changed):
            result = self.maintain()
        self.assertEqual(result["reason"], "scope_mismatch")
        self.assertFalse(self.f.recent_path.exists())
        self.assert_event("maintain", "cleared", "scope_mismatch")
        self.assertNotIn("SYNTHETIC_PRIVATE_OTHER_OWNER", self.log.read_text())

    def test_scope_unavailable_keeps_safe_clear_and_reason_is_logged(self):
        self.seeded()
        with patch.object(context, "_current_scope", side_effect=OSError(self.private[3])):
            result = self.maintain()
        self.assertEqual(result["reason"], "scope_unavailable")
        self.assertFalse(self.f.recent_path.exists())
        self.assert_event("maintain", "cleared", "scope_unavailable")

    def test_clock_rollback_still_clears_whole_snapshot(self):
        self.seeded()
        checked_at = load_json(str(self.f.recent_path))["checked_at"]
        result = self.maintain(now=checked_at - 1)
        self.assertEqual(result["reason"], "clock_anomaly")
        self.assertFalse(self.f.recent_path.exists())
        self.assert_event("maintain", "cleared", "clock_anomaly")

    def test_legal_maintenance_and_original_expiry_are_unchanged(self):
        self.seeded()
        before = load_json(str(self.f.recent_path))
        entry = copy.deepcopy(before["entries"][0])
        result = self.maintain(now=before["checked_at"] + 1)
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(load_json(str(self.f.recent_path))["entries"], before["entries"])
        self.assertEqual(entry["expires_at"] - entry["source_at"], 48 * 3600)
        self.assertEqual(recent_context.MAX_ENTRIES, 10)
        self.assertEqual(recent_context.TTL_SECONDS, 48 * 3600)
        self.assert_event("maintain", "unchanged", "unchanged")
        self.assertEqual(self.maintain(now=entry["expires_at"])["reason"], "expired")
        self.assertFalse(self.f.recent_path.exists())
        self.assert_event("maintain", "cleared", "expired")

    def test_diagnostic_sink_failure_cannot_change_applied_commit_or_queued_result(self):
        batch, call, delta = self.prepared()
        queued = copy.deepcopy(call.result)
        with patch.object(runtime_logs, "append_supervision_event", side_effect=OSError(self.private[3])):
            result = self.f.commit(call, batch, delta)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(call.result, queued)
        self.assertTrue(self.f.recent_path.exists())
        self.assertEqual(self.events(), [])

    def test_diagnostic_exception_or_false_does_not_prevent_safe_maintenance(self):
        self.seeded()
        self.f.recent_path.write_text('{"invalid":true}')
        with patch.object(context, "_record_context_reason", side_effect=RuntimeError(self.private[3])):
            result = self.maintain()
        self.assertEqual(result["status"], "cleared")
        self.assertFalse(self.f.recent_path.exists())
        before = self.events()
        with patch.object(runtime_logs, "append_supervision_event", return_value=False):
            self.assertEqual(self.maintain()["status"], "absent")
        self.assertEqual(self.events(), before)

    def test_strict_whitelists_do_not_log_arbitrary_fields_types_or_reason_content(self):
        secret = self.private[0] + "\n" + self.private[4] + self.private[5]
        for status, reason in (("skipped", secret * 1000), ("skipped", None),
                               ("skipped", True), ("skipped", {"error": secret}),
                               (True, "no_candidate"), (secret, "no_candidate")):
            with self.subTest(status_type=type(status).__name__, reason_type=type(reason).__name__):
                result = {"status": status, "reason": reason, "token": self.private[3],
                          "lease": self.private[4], "context": self.private[5], "body": secret}
                self.assertTrue(context._record_context_reason(self.store, "commit", result))
                row = self.events()[-1]
                self.assertEqual(row["status"], status if type(status) is str and status == "skipped" else "unavailable")
                self.assertEqual(row["reason"], reason if reason == "no_candidate" else "context_unavailable")
                self.assertLess(len(json.dumps(row)), 300)
        for row in self.events():
            self.assertLessEqual(set(row), {"event", "schema_version", "component", "operation", "status", "reason", "at"})
        raw = self.log.read_text()
        for value in self.private:
            self.assertNotIn(value, raw)

    def test_invalid_diagnostic_time_is_omitted_without_reading_worker_clock(self):
        for value in (self.private[3], True, -1, float("nan"), float("inf")):
            with self.subTest(type=type(value).__name__), patch.object(context.time, "time", return_value=value):
                self.assertTrue(context._record_context_reason(self.store, "commit",
                                                               {"status": "skipped", "reason": "no_candidate"}))
                self.assertNotIn("at", self.events()[-1])
        self.assertNotIn(self.private[3], self.log.read_text())

    def test_missing_or_unsafe_base_does_not_bootstrap_diagnostic_directories(self):
        missing = self.f.f.home / "absent-runtime" / "nested"
        self.assertFalse(context._record_context_reason(SimpleNamespace(base=str(missing)), "maintain",
                                                        {"status": "absent"}))
        self.assertFalse(missing.parent.exists())
        with tempfile.TemporaryDirectory(prefix="context-reason-unsafe-") as folder:
            base = Path(folder) / "runtime"
            base.mkdir(mode=0o700)
            (base / "state").mkdir(mode=0o700)
            base.chmod(0o777)
            self.assertFalse(context._record_context_reason(SimpleNamespace(base=str(base)), "maintain",
                                                            {"status": "absent"}))
            self.assertEqual(list((base / "state").iterdir()), [])

    def test_real_reason_records_rotate_with_existing_fixed_event_budget(self):
        result = {"status": "skipped", "reason": "no_candidate"}
        # Exercise the actual existing event sink and its real configured cap.
        for _ in range(4000):
            self.assertTrue(context._record_context_reason(self.store, "commit", result))
        current, backup = self.log, Path(str(self.log) + ".1")
        self.assertTrue(current.exists() and backup.exists())
        self.assertLessEqual(current.stat().st_size, runtime_logs.EVENT_MAX_BYTES)
        self.assertLessEqual(backup.stat().st_size, runtime_logs.EVENT_MAX_BYTES)
        self.assertLessEqual(current.stat().st_size + backup.stat().st_size,
                             2 * runtime_logs.EVENT_MAX_BYTES)
        self.assertFalse(Path(str(self.log) + ".2").exists())
        self.assertFalse(list(self.log.parent.glob("serve-supervision.jsonl*.tmp*")))
        self.assertTrue(all(row["reason"] == "no_candidate" for row in self.events()))
        self.assertEqual(stat.S_IMODE(current.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
