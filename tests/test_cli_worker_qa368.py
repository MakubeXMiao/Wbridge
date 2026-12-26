"""Bounded CLI/worker regressions with synthetic private state only."""
import argparse
import contextlib
import io
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wechat_bridge import attachment_runtime, cli, delivery_failures, ilink, serve, worker_state as ws
from wechat_bridge.media import MediaSendError
from wechat_bridge.store import Store, atomic_write_json


class FailedCoverageVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="qa368-worker-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.now = 1000
        self.state = ws.WorkerState(str(self.home / "runtime"),
                                    str(self.home / "hook"), clock=lambda: self.now)
        self.addCleanup(self.state.store.close)
        atomic_write_json(self.state.store.session_path, {})

    def incoming(self, mid):
        atomic_write_json(str(Path(self.state.store.inbox_dir) / (mid + ".json")),
                          {"message_id": mid, "from_user_id": "synthetic-owner",
                           "context_token": "synthetic-context", "text": "synthetic"})

    def dead_letter(self, mid):
        path = Path(self.state.store.failed_dir) / (mid + ".json")
        atomic_write_json(str(path), {"message_id": mid, "covers_message_ids": [mid],
                                      "delivery_outcome": "unknown"})
        return path

    def test_restored_inbox_with_failed_coverage_is_stuck_not_silently_skipped(self):
        self.incoming("restored")
        dead = self.dead_letter("restored")
        self.assertEqual(self.state.plan()["reason"], "wechat_dead_letter")
        result = self.state.plan()
        self.assertEqual(result["reason"], "wechat_stuck_message")
        self.assertEqual(result["payload"]["stuck_files"], ["restored.json"])
        self.assertTrue((Path(self.state.store.inbox_dir) / "restored.json").exists())
        self.assertNotEqual(self.state._receipt("restored").get("status"), "complete")
        self.assertEqual(self.state._claims(), {})
        self.assertTrue(dead.exists())
        with self.assertRaises(ValueError):
            self.state.complete(["restored"], "not-an-active-lease")

    def test_manual_dead_letter_decision_does_not_falsely_complete_restored_input(self):
        self.incoming("restored")
        self.dead_letter("restored")
        self.state.plan()
        view = ws.delivery_failures.status(self.state.store.base, "restored.json")
        ws.delivery_failures.reconcile(self.state.store.base, "restored.json",
                                       view["sha256"], "discarded", self.now)
        result = self.state.plan()
        self.assertEqual(result["reason"], "wechat_stuck_message")
        self.assertEqual(result["payload"]["stuck_files"], ["restored.json"])
        self.assertNotEqual(self.state._receipt("restored").get("status"), "complete")
        self.assertTrue((Path(self.state.store.inbox_dir) / "restored.json").exists())

    def test_stuck_restored_input_does_not_starve_new_message_wake(self):
        self.incoming("restored")
        self.dead_letter("restored")
        self.state.plan()
        self.incoming("new")
        result = self.state.plan()
        self.assertEqual(result["reason"], "new_wechat_message")
        self.assertEqual(result["payload"]["message_ids"], ["new"])
        self.assertEqual(result["payload"]["stuck_files"], ["restored.json"])
        self.assertNotIn("restored", self.state._claims())


class CliSendVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="qa368-cli-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.addCleanup(self.store.close)
        self.token, self.context = "SYNTHETIC-PRIVATE-TOKEN", "SYNTHETIC-PRIVATE-CONTEXT"
        self.body = "SYNTHETIC-PRIVATE-CAPTION"
        atomic_write_json(self.store.session_path, {"bot_token": self.token,
                          "ilink_user_id": "synthetic-owner", "ilink_bot_id": "synthetic-bot"})
        attachment_runtime.initialize(self.store)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(serve.handle_incoming(self.store, {
                "message_id": "synthetic-current-context", "from_user_id": "synthetic-owner",
                "message_type": 1, "context_token": self.context,
                "item_list": [{"type": 1, "text_item": {"text": "synthetic request"}}]}, "synthetic-owner"))
        patcher = patch.object(cli, "get_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.media = Path(self.temp.name) / "synthetic.bin"
        self.media.write_bytes(b"synthetic bytes")

    def args(self, **kw):
        values = dict(text=self.body, image=None, file=None, video=None, to=None, context=None)
        values.update(kw)
        return argparse.Namespace(**values)

    def reservation_states(self):
        with sqlite3.connect(str(Path(self.store.state_dir) / "attachment-delivery.sqlite3")) as db:
            return sorted(row[0] for row in db.execute("SELECT state FROM reservations"))

    def call(self, args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            rc = cli.cmd_send(args)
        return rc, output.getvalue()

    def test_current_operation_id_precedes_first_http_and_diagnostics_are_bounded_metadata(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            def accepted(*a, **kw):
                self.assertRegex(output.getvalue(), r"cli:[0-9a-f]{32}")
                return {"ret": 0}
            with patch.object(ilink, "http_json", side_effect=accepted) as network:
                self.assertEqual(cli.cmd_send(self.args(to="synthetic-owner", context=self.context)), 0)
        self.assertEqual(network.call_count, 1)
        text = output.getvalue()
        self.assertIn("text: accepted=1 unknown=0 proven_unsent=0", text)
        self.assertIn("手机实收需另行确认", text)
        self.assertNotIn(self.body, text)
        self.assertNotIn(self.token, text)
        self.assertNotIn(self.context, text)
        events = (Path(self.store.state_dir) / "serve-supervision.jsonl").read_text()
        self.assertIn('"event":"cli_send_result"', events)
        self.assertNotIn(self.body, events)
        self.assertNotIn(self.token, events)
        self.assertNotIn(self.context, events)
        self.assertFalse((Path(self.store.state_dir) / "cli_sends").exists())

    def test_caption_acceptance_and_media_pre_post_failure_are_separate_and_new_command_is_new_send(self):
        def not_sent(*a, **kw):
            raise MediaSendError("cdn_upload")
        with patch.object(ilink, "http_json", return_value={"ret": 0}) as network, \
                patch.object(cli, "send_media_message", side_effect=not_sent) as media:
            first, first_output = self.call(self.args(file=str(self.media)))
            second, second_output = self.call(self.args(file=str(self.media)))
        self.assertEqual((first, second), (1, 1))
        self.assertEqual(network.call_count, 2)
        self.assertEqual(media.call_count, 2)
        for text in (first_output, second_output):
            self.assertIn("caption: accepted=1 unknown=0 proven_unsent=0", text)
            self.assertIn("media: accepted=0 unknown=0 proven_unsent=1", text)
            self.assertIn("新命令是新发送", text)
        ids = [re.search(r"cli:[0-9a-f]{32}", text).group() for text in (first_output, second_output)]
        self.assertNotEqual(*ids)
        self.assertEqual(self.reservation_states(), ["accepted", "accepted", "proven_unsent", "proven_unsent"])

    def test_media_after_before_send_without_ack_stays_unknown_and_is_not_retried(self):
        def lost_ack(*a, **kw):
            self.assertIs(kw["before_send"](0, 1), True)
            raise MediaSendError("sendmessage")
        with patch.object(ilink, "http_json", return_value={"ret": 0}) as network, \
                patch.object(cli, "send_media_message", side_effect=lost_ack) as media:
            rc, text = self.call(self.args(file=str(self.media)))
        self.assertEqual(rc, 1)
        self.assertEqual(network.call_count, 1)
        self.assertEqual(media.call_count, 1)
        self.assertIn("caption: accepted=1 unknown=0 proven_unsent=0", text)
        self.assertIn("media: accepted=0 unknown=1 proven_unsent=0", text)
        self.assertEqual(self.reservation_states(), ["accepted", "unknown"])

    def test_result_recording_failure_after_api_acceptance_does_not_become_unsent(self):
        def accepted_but_unsettled(*a, **kw):
            self.assertIs(kw["before_send"](0, 1), True)
            kw["on_result"](0, 1, {"ret": 0})
            return {"ret": 0}
        real_result = attachment_runtime.SendBudget.result
        def fail_media(budget, index, total, response):
            if budget.key.endswith(":media"):
                raise OSError("synthetic accounting unavailable")
            return real_result(budget, index, total, response)
        with patch.object(ilink, "http_json", return_value={"ret": 0}), \
                patch.object(cli, "send_media_message", side_effect=accepted_but_unsettled), \
                patch.object(attachment_runtime.SendBudget, "result", fail_media):
            rc, text = self.call(self.args(file=str(self.media)))
        self.assertEqual(rc, 1)
        self.assertIn("media: accepted=0 unknown=1 proven_unsent=0", text)
        self.assertEqual(self.reservation_states(), ["accepted", "unknown"])

    def test_existing_recipient_scope_rejects_foreign_to_without_new_force_path(self):
        with patch.object(ilink, "http_json") as network:
            rc, text = self.call(self.args(to="synthetic-foreign"))
        self.assertEqual(rc, 1)
        network.assert_not_called()
        self.assertIn("text: accepted=0 unknown=0 proven_unsent=1", text)
        self.assertEqual(self.reservation_states(), [])

    def test_exhausted_real_budget_rejects_before_http_as_proven_unsent(self):
        state = attachment_runtime.ledger(self.store)
        scope = attachment_runtime.current_scope(self.store)
        state.reserve_units(scope, self.context, ["synthetic-used:%d" % i for i in range(8)])
        with patch.object(ilink, "http_json") as network:
            rc, text = self.call(self.args())
        self.assertEqual(rc, 1)
        network.assert_not_called()
        self.assertIn("text: accepted=0 unknown=0 proven_unsent=1", text)
        self.assertEqual(self.reservation_states(), ["reserved"] * 8)
        events = (Path(self.store.state_dir) / "serve-supervision.jsonl").read_text()
        result = [json.loads(line) for line in events.splitlines()
                  if json.loads(line).get("event") == "cli_send_result"][-1]
        self.assertEqual((result["accepted"], result["unknown"], result["proven_unsent"]), (0, 0, 1))

    def test_epoch_change_after_budget_creation_rejects_before_http_as_proven_unsent(self):
        real_send = cli.send_message
        def change_epoch_then_send(*args, **kwargs):
            session = json.loads(Path(self.store.session_path).read_text())
            session["login_epoch"] = "0" * 32 if session["login_epoch"] != "0" * 32 else "1" * 32
            atomic_write_json(self.store.session_path, session)
            return real_send(*args, **kwargs)
        with patch.object(cli, "send_message", side_effect=change_epoch_then_send), \
                patch.object(ilink, "http_json") as network:
            rc, text = self.call(self.args())
        self.assertEqual(rc, 1)
        network.assert_not_called()
        self.assertIn("text: accepted=0 unknown=0 proven_unsent=1", text)
        self.assertEqual(self.reservation_states(), [])

    def test_budget_rejecting_second_chunk_preserves_accepted_prefix(self):
        state = attachment_runtime.ledger(self.store)
        scope = attachment_runtime.current_scope(self.store)
        state.reserve_units(scope, self.context, ["synthetic-used:%d" % i for i in range(7)])
        with patch.object(ilink, "http_json", return_value={"ret": 0}) as network:
            rc, text = self.call(self.args(text="synthetic " * 600))
        self.assertEqual(rc, 1)
        self.assertEqual(network.call_count, 1)
        self.assertIn("text: accepted=1 unknown=0 proven_unsent=1", text)
        self.assertEqual(self.reservation_states(), ["accepted"] + ["reserved"] * 7)

    def test_text_chunk_accepted_prefix_survives_lost_second_ack_without_retry(self):
        calls = []
        def response(*args, **kwargs):
            self.assertEqual(kwargs["retries"], 1)
            calls.append(1)
            if len(calls) == 1:
                return {"ret": 0}
            raise TimeoutError("SYNTHETIC-PRIVATE-NETWORK-DETAIL")
        with patch.object(ilink, "http_json", side_effect=response):
            rc, text = self.call(self.args(text="synthetic " * 600))
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 2)
        self.assertIn("text: accepted=1 unknown=1 proven_unsent=0", text)
        self.assertNotIn("SYNTHETIC-PRIVATE-NETWORK-DETAIL", text)
        self.assertEqual(self.reservation_states(), ["accepted", "unknown"])

    def test_diagnostic_failure_does_not_change_accepted_delivery_or_budget(self):
        from wechat_bridge import runtime_logs
        with patch.object(ilink, "http_json", return_value={"ret": 0}) as network, \
                patch.object(runtime_logs, "append_supervision_event", side_effect=OSError("synthetic")):
            rc, text = self.call(self.args())
        self.assertEqual(rc, 0)
        self.assertEqual(network.call_count, 1)
        self.assertIn("text: accepted=1", text)
        self.assertEqual(self.reservation_states(), ["accepted"])


class CliUnknownStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="qa368-cli-status-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.addCleanup(self.store.close)
        patcher = patch.object(cli, "get_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unknown_and_unverified_dead_letters_are_visible_and_decisions_close_them(self):
        private = "SYNTHETIC-PRIVATE-FAILURE-BODY"
        for name, outcome in (("unknown", "unknown"), ("unsent", "proven_unsent"), ("unverified", None)):
            body = {"text": private}
            if outcome:
                body["delivery_outcome"] = outcome
            atomic_write_json(str(Path(self.store.failed_dir) / (name + ".json")), body)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.cmd_status(argparse.Namespace()), 0)
        text = output.getvalue()
        self.assertIn("发送结果待核对: 2 条", text)
        self.assertIn("unknown.json", text)
        self.assertIn("unverified.json", text)
        self.assertNotIn(private, text)
        for name in ("unknown.json", "unverified.json"):
            view = delivery_failures.status(self.store.base, name)
            delivery_failures.reconcile(self.store.base, name, view["sha256"], "discarded", 1000)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.cmd_status(argparse.Namespace()), 0)
        self.assertIn("发送结果待核对: 0 条", output.getvalue())

    def test_unknown_status_read_failure_is_unavailable_not_zero(self):
        with patch.object(delivery_failures, "unresolved_unknown", side_effect=OSError("SYNTHETIC-SECRET")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.cmd_status(argparse.Namespace()), 1)
        text = output.getvalue()
        self.assertIn("发送结果待核对: 无法读取", text)
        self.assertNotIn("发送结果待核对: 0 条", text)
        self.assertNotIn("SYNTHETIC-SECRET", text)


if __name__ == "__main__":
    unittest.main()
