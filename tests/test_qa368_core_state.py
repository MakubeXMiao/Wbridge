"""QA368 public state regressions with real publication and sender callbacks.

Provider generation and HTTP are synthetic; explicit faults target durable
write boundaries. Every send traverses the real flusher, send_message,
before_send and on_result. All files and ledgers belong to temporary Stores.
"""
import contextlib
import copy
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_bridge import attachment_runtime, backend_state, delivery_failures, ilink, serve
from wechat_bridge import dispatcher as dispatcher_module
from wechat_bridge.dispatcher import Dispatcher
from wechat_bridge.store import Store, atomic_write_json, load_json


OWNER = "synthetic-qa368-owner"
BOT = "synthetic-qa368-bot"
TOKEN = "SYNTHETIC_QA368_TOKEN"
CONTEXT = "SYNTHETIC_QA368_CONTEXT"
BASE_URL = "https://qa368.example.invalid"


class InterruptedPublish(BaseException):
    pass


class Provider:
    def __init__(self, started):
        self.started, self.request, self.events, self.decisions = started, None, [], []
        self.sequence, self.closed = 0, False

    def start(self, request):
        self.request = copy.deepcopy(request)
        self.started.set()

    def emit(self, kind, **fields):
        self.sequence += 1
        event = {"event_id": "synthetic-provider-%d" % self.sequence,
                 "execution_id": self.request["execution_id"],
                 "attempt_id": self.request["attempt_id"], "type": kind}
        event.update(fields)
        self.events.append(event)

    def poll(self):
        result, self.events = self.events, []
        return result

    def respond_approval(self, approval_id, decision, action_digest):
        self.decisions.append((approval_id, decision, action_digest))

    def cancel(self):
        pass

    def close(self):
        self.closed = True


class HTTPBoundary:
    def __init__(self):
        self.calls, self.accepted = [], {}
        self.lose_ack = False

    def request(self, method, url, headers, body=None, **kwargs):
        if not url.endswith("/sendmessage"):
            raise AssertionError("unexpected real-edge operation: " + url)
        if kwargs.get("retries") != 1:
            raise AssertionError("final POST may not acquire automatic retries")
        message = copy.deepcopy(body["msg"])
        self.calls.append(message)
        self.accepted[message["client_id"]] = message
        if self.lose_ack:
            raise TimeoutError("synthetic ACK lost after simulated acceptance")
        return {"ret": 0, "message_id": "synthetic-ack-%d" % len(self.calls)}


class CoreStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="qa368-core-state-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(str(Path(self.temp.name) / "runtime"))
        self.addCleanup(self.store.close)
        self.now = time.time()
        self.control_sequence = 0
        self.created, self.dispatchers = [], []
        self.started = threading.Event()
        self.http = HTTPBoundary()
        self.patches = contextlib.ExitStack()
        self.addCleanup(self.patches.close)
        for name in ("connect", "connect_ex", "bind", "listen"):
            self.patches.enter_context(patch.object(socket.socket, name,
                side_effect=AssertionError("QA368 tests forbid real sockets")))
        for name in ("create_connection", "getaddrinfo"):
            self.patches.enter_context(patch.object(socket, name,
                side_effect=AssertionError("QA368 tests forbid real sockets")))
        self.patches.enter_context(patch.object(ilink, "http_json", self.http.request))
        self.patches.enter_context(patch.object(serve, "PACE_SECONDS", 0))
        self.session = {"bot_token": TOKEN, "ilink_user_id": OWNER, "ilink_bot_id": BOT,
                        "login_epoch": "e" * 32, "attachment_runtime_id": "a" * 32}
        atomic_write_json(self.store.session_path, self.session)
        # Legitimate epoch and a fresh real physical-send budget, not a bypass
        # of callbacks or an unknown legacy context that starts already full.
        attachment_runtime.initialize(self.store)
        self.scope = attachment_runtime.current_scope(self.store)
        attachment_runtime.ledger(self.store).register_context(self.scope, CONTEXT, fresh=True)
        selected = {"instance_id": "synthetic-cli-a", "command": [sys.executable],
                    "cwd": self.temp.name,
                    "execution_policy": {"approval": "explicit", "sandbox": "workspace-write"}}
        self.config = {"schema_version": 1, "account_scope": "synthetic-qa368",
                       "default_backend": "codex", "job_timeout_seconds": 1800,
                       "approval_timeout_seconds": 300, "legacy_state_dir": None,
                       "backends": {"codex": selected,
                                    "claude_code": dict(selected, instance_id="synthetic-cli-b")}}
        self.d = self.make_dispatcher()
        self.d.acquire()
        self.store.managed_inbox_dir = self.d.inbox
        self.addCleanup(self.close_dispatchers)

    def factory(self, backend, selected):
        driver = Provider(self.started)
        self.created.append(driver)
        return driver

    def make_dispatcher(self):
        d = Dispatcher(self.store, self.config, OWNER, BOT,
                       factory=self.factory, clock=lambda: self.now)
        self.dispatchers.append(d)
        return d

    def close_dispatchers(self):
        for d in reversed(self.dispatchers):
            d.close()

    def receive(self, mid, text):
        self.now += 0.001
        serve._write_inbox_record(self.store, {"message_id": mid, "context_token": CONTEXT,
            "message_type": 1, "from_user_id": OWNER,
            "item_list": [{"type": 1, "text_item": {"text": text}}]},
            OWNER, text, received_at=self.now)

    def rows(self, table):
        with self.d.state.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM " + table + " ORDER BY rowid")]

    def job(self, job_id):
        with self.d.state.transaction() as db:
            return self.d.state.get_job(db, job_id)

    def control(self, mid, text):
        self.receive(mid, text)
        self.d.ingest()
        row = self.rows("outputs")[-1]
        return row["id"], json.loads(row["payload"])

    def prepared_output(self, mid=None):
        self.control_sequence += 1
        return self.control(mid or "status-source-%d" % self.control_sequence, "/status")

    def phase(self, output_id):
        with self.d.state.transaction() as db:
            return db.execute("SELECT phase FROM outputs WHERE id=?", (output_id,)).fetchone()[0]

    def set_phase(self, output_id, phase):
        with self.d.state.transaction() as db:
            db.execute("UPDATE outputs SET phase=? WHERE id=?", (phase, output_id))

    def flush(self):
        return serve.flush_outbox(self.store, BASE_URL, TOKEN)

    def restart(self, abrupt=False):
        if abrupt:
            # Model OS releasing the scheduler lock, without graceful recover.
            self.assertFalse(self.d.drivers)
            self.d.lock.close()
            self.d.lock = None
        else:
            self.d.close()
        self.d = self.make_dispatcher()
        self.d.acquire()

    def test_publish_written_pending_before_admission_crash_is_not_flushed(self):
        output_id, envelope = self.prepared_output()
        original = dispatcher_module.atomic_write_json

        def write_and_interrupt(path, value):
            original(path, value)
            if Path(path).parent == Path(self.store.pending_dir):
                raise InterruptedPublish()

        with patch.object(dispatcher_module, "atomic_write_json", write_and_interrupt):
            with self.assertRaises(InterruptedPublish):
                self.d.publish()
        pending = Path(self.store.pending_dir) / (output_id + ".json")
        before = pending.read_bytes()
        self.assertEqual(self.phase(output_id), "publishing")
        self.restart(abrupt=True)
        self.assertEqual(self.phase(output_id), "unknown")
        self.d.publish()
        self.flush()
        self.flush()
        self.assertEqual(self.http.calls, [])
        self.assertEqual(pending.read_bytes(), before)
        self.assertEqual(self.phase(output_id), "unknown")

    def test_live_publish_window_skips_then_admitted_output_sends_exactly_once(self):
        output_id, envelope = self.prepared_output()
        original = dispatcher_module.atomic_write_json
        observations = []

        def write_and_flush(path, value):
            original(path, value)
            if Path(path).parent == Path(self.store.pending_dir):
                observations.append(self.phase(output_id))
                self.flush()
                self.assertEqual(self.http.calls, [])

        with patch.object(dispatcher_module, "atomic_write_json", write_and_flush):
            self.d.publish()
        self.assertEqual(observations, ["publishing"])
        self.assertEqual(self.phase(output_id), "admitted")
        self.flush()
        self.flush()
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(self.http.calls[0]["to_user_id"], OWNER)
        self.assertEqual(self.http.calls[0]["item_list"][0]["text_item"]["text"], envelope["text"])
        sent = load_json(Path(self.store.sent_dir) / (output_id + ".json"))
        self.assertEqual(sent["client_key"], envelope["client_key"])
        self.assertEqual(sent["chunks_done"], 1)
        self.assertEqual(sent["delivery_state"], serve._API_ACCEPTED)

    def test_prepared_publishing_unknown_or_missing_publication_never_authorizes_send(self):
        output_id, envelope = self.prepared_output()
        pending = Path(self.store.pending_dir) / (output_id + ".json")
        atomic_write_json(str(pending), envelope)
        for phase in ("prepared", "publishing", "unknown"):
            with self.subTest(phase=phase):
                self.set_phase(output_id, phase)
                self.flush()
                self.assertEqual(self.http.calls, [])
                self.assertTrue(pending.exists())
                self.assertEqual(self.phase(output_id), phase)
        with self.d.state.transaction() as db:
            db.execute("DELETE FROM outputs WHERE id=?", (output_id,))
        self.flush()
        self.assertEqual(self.http.calls, [])
        self.assertTrue(pending.exists())

    def test_admitted_copy_must_match_original_envelope(self):
        output_id, envelope = self.prepared_output()
        self.d.publish()
        pending = Path(self.store.pending_dir) / (output_id + ".json")
        changes = ({"text": "SYNTHETIC modified"}, {"to_user_id": "foreign-owner"},
                   {"client_key": "foreign-client-key"},
                   {"backend_v1": dict(envelope["backend_v1"], account_scope="foreign-account")})
        for change in changes:
            with self.subTest(change=change):
                atomic_write_json(str(pending), dict(envelope, **change))
                self.flush()
                self.assertEqual(self.http.calls, [])
                self.assertTrue(pending.exists())
        atomic_write_json(str(pending), envelope)
        self.flush()
        self.assertEqual(len(self.http.calls), 1)

    def test_wrong_identity_or_unreadable_database_holds_managed_pending_without_recreation(self):
        output_id, envelope = self.prepared_output()
        self.d.publish()
        pending = Path(self.store.pending_dir) / (output_id + ".json")
        for change in ({"base": str(Path(self.temp.name) / "foreign-runtime")},
                       {"owner": "foreign-owner"}, {"bot": "foreign-bot"}):
            with self.subTest(change=change):
                with self.d.state.transaction() as db:
                    raw = db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()[0]
                    altered = dict(json.loads(raw), **change)
                    db.execute("UPDATE metadata SET value=? WHERE key='binding'", (json.dumps(altered),))
                try:
                    self.flush()
                    self.assertEqual(self.http.calls, [])
                    self.assertTrue(pending.exists())
                finally:
                    with self.d.state.transaction() as db:
                        db.execute("UPDATE metadata SET value=? WHERE key='binding'", (raw,))
        path = Path(self.d.state.path)
        original = path.read_bytes()
        try:
            path.write_bytes(b"SYNTHETIC corrupted SQLite")
            self.flush()
            self.assertEqual(self.http.calls, [])
            self.assertTrue(pending.exists())
            self.assertEqual(path.read_bytes(), b"SYNTHETIC corrupted SQLite")
        finally:
            path.write_bytes(original)
        hidden = path.with_name("saved-managed-database")
        path.rename(hidden)
        try:
            self.flush()
            self.assertEqual(self.http.calls, [])
            self.assertFalse(path.exists())
            self.assertTrue(pending.exists())
        finally:
            hidden.rename(path)

    def test_admission_is_rechecked_at_final_send_after_preprocessing(self):
        output_id, envelope = self.prepared_output()
        self.d.publish()
        original = serve.atomic_write_json
        injected = []

        def revoke_after_send_journal(path, value):
            original(path, value)
            if (not injected and Path(path).parent == Path(self.store.sending_dir)
                    and value.get("delivery_state") == serve._SEND_READY):
                injected.append(True)
                self.set_phase(output_id, "unknown")

        with patch.object(serve, "atomic_write_json", revoke_after_send_journal):
            self.flush()
        self.assertEqual(injected, [True])
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.phase(output_id), "unknown")
        self.flush()
        self.assertEqual(self.http.calls, [])

    def test_legacy_output_still_uses_the_real_sender_without_managed_admission(self):
        job = {"message_id": "legacy-output", "to_user_id": OWNER,
               "context_token": CONTEXT, "text": "SYNTHETIC legacy reply",
               "enqueued_at": self.now, "client_key": "synthetic-legacy-output"}
        atomic_write_json(str(Path(self.store.pending_dir) / "legacy-output.json"), job)
        self.flush()
        self.assertEqual(len(self.http.calls), 1)
        self.assertTrue((Path(self.store.sent_dir) / "legacy-output.json").exists())

    def unknown_send(self):
        output_id, _ = self.prepared_output()
        self.d.publish()
        self.http.lose_ack = True
        self.flush()
        self.http.lose_ack = False
        path = Path(self.store.failed_dir) / (output_id + ".json")
        self.assertEqual(load_json(path)["delivery_outcome"], "unknown")
        return path

    def test_lost_ack_never_reposts_and_blocks_switch_start_and_exposes_both_unknown_types(self):
        failed = self.unknown_send()
        self.flush()
        self.flush()
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(len(self.http.accepted), 1)
        self.assertEqual(len(delivery_failures.unresolved_unknown(self.store.base)), 1)
        with self.d.state.transaction() as db:
            self.assertTrue(self.d._busy(db, OWNER))
        _, switch = self.control("switch-with-unknown", "/backend claude_code")
        self.assertNotIn("已切换至", switch["text"])
        with self.d.state.transaction() as db:
            self.assertEqual(self.d._route(db, OWNER)[0], "codex")
            db.execute("INSERT INTO outputs VALUES (?,'unknown',?)", (
                "synthetic-publication-unknown", json.dumps({"text": "synthetic"})))
        _, status = self.control("status-with-unknown", "/status")
        self.assertIn("后端输出", status["text"])
        self.assertIn("发送结果", status["text"])
        self.assertIn("failed/", status["text"])
        self.receive("queued-behind-unknown", "SYNTHETIC new work")
        self.d.ingest()
        self.d._start_next()
        self.assertEqual(self.created, [])
        self.assertTrue(failed.exists())

    def test_received_or_discarded_review_resolves_only_matching_failed_sha(self):
        for decision in ("received", "discarded"):
            with self.subTest(decision=decision):
                # A separate synthetic sender unit/context per decision keeps
                # the original failed file and its review for each case.
                path = self.unknown_send()
                raw = path.read_bytes()
                sha = hashlib.sha256(raw).hexdigest()
                with self.assertRaisesRegex(ValueError, "digest_mismatch"):
                    delivery_failures.reconcile(self.store.base, path.name, "0" * 64,
                                                decision, self.now)
                self.assertTrue(delivery_failures.unresolved_unknown(self.store.base))
                delivery_failures.reconcile(self.store.base, path.name, sha, decision, self.now)
                self.assertEqual(delivery_failures.unresolved_unknown(self.store.base), [])
                self.assertEqual(path.read_bytes(), raw)
                with self.d.state.transaction() as db:
                    self.assertFalse(self.d._busy(db, OWNER))
                # Reuse of the name with changed bytes is a new unresolved
                # identity; the old SHA decision cannot silently approve it.
                changed = load_json(path)
                changed["synthetic_revision"] = decision
                atomic_write_json(str(path), changed)
                self.assertTrue(delivery_failures.unresolved_unknown(self.store.base))
                delivery_failures.reconcile(self.store.base, path.name,
                    hashlib.sha256(path.read_bytes()).hexdigest(), decision, self.now)

    def test_reviewed_unknown_allows_a_queued_job_without_reposting_original(self):
        path = self.unknown_send()
        self.receive("after-review-job", "SYNTHETIC work")
        self.d.ingest()
        self.d._start_next()
        self.assertEqual(self.created, [])
        delivery_failures.reconcile(self.store.base, path.name,
            hashlib.sha256(path.read_bytes()).hexdigest(), "received", self.now)
        self.d._start_next()
        self.assertEqual(len(self.created), 1)
        self.assertEqual(len(self.http.calls), 1)

    def test_proven_unsent_failure_does_not_take_the_unknown_dispatch_lock(self):
        job = {"message_id": "definite-unsent", "to_user_id": "foreign-owner",
               "context_token": CONTEXT, "text": "SYNTHETIC not sent",
               "enqueued_at": self.now, "client_key": "synthetic-unsent"}
        path = Path(self.store.pending_dir) / "definite-unsent.json"
        atomic_write_json(str(path), job)
        self.flush()
        failed = load_json(Path(self.store.failed_dir) / path.name)
        self.assertEqual(failed["delivery_outcome"], "proven_unsent")
        self.assertEqual(self.http.calls, [])
        self.assertEqual(delivery_failures.unresolved_unknown(self.store.base), [])
        with self.d.state.transaction() as db:
            self.assertFalse(self.d._busy(db, OWNER))
        self.receive("after-unsent-job", "SYNTHETIC allowed work")
        self.d.ingest()
        self.d._start_next()
        self.assertEqual(len(self.created), 1)

    def test_corrupt_review_journal_is_unavailable_not_an_empty_failure_set(self):
        path = Path(self.store.state_dir) / "dead_letter_reviews.json"
        path.write_text("{SYNTHETIC corrupted review")
        path.chmod(0o600)
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            delivery_failures.unresolved_unknown(self.store.base)
        with self.d.state.transaction() as db:
            self.assertTrue(self.d._busy(db, OWNER))
        self.receive("blocked-by-ledger", "SYNTHETIC queued work")
        self.d.ingest()
        self.d._start_next()
        self.assertEqual(self.created, [])
        _, status = self.control("ledger-status", "/status")
        self.assertIn("账本", status["text"])
        self.assertIn("暂停", status["text"])
        self.assertEqual(path.read_bytes(), before)

    def test_matching_review_with_invalid_decision_or_timestamp_cannot_clear_unknown(self):
        failed = self.unknown_send()
        delivery_failures.reconcile(self.store.base, failed.name,
            hashlib.sha256(failed.read_bytes()).hexdigest(), "received", self.now)
        journal = Path(self.store.state_dir) / "dead_letter_reviews.json"
        original = load_json(journal)
        identity = next(iter(original["records"]))
        self.receive("queued-behind-invalid-review", "SYNTHETIC work")
        self.d.ingest()
        for change in ({"decision": "maybe"}, {"notice_state": "unrecognized"},
                       {"decided_at": True}, {"runtime_accepted": "yes"}):
            with self.subTest(change=change):
                document = copy.deepcopy(original)
                document["records"][identity].update(change)
                atomic_write_json(str(journal), document)
                before = journal.read_bytes()
                with self.assertRaises(ValueError):
                    delivery_failures.unresolved_unknown(self.store.base)
                with self.d.state.transaction() as db:
                    self.assertTrue(self.d._busy(db, OWNER))
                self.d._start_next()
                self.assertEqual(self.created, [])
                self.assertEqual(journal.read_bytes(), before)

    def test_oversize_failed_metadata_holds_dispatch_without_reading_or_sending_it(self):
        failed = Path(self.store.failed_dir) / "oversize-failure.json"
        raw = b" " * ((1 << 20) + 1)
        failed.write_bytes(raw)
        failed.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "dead_letter_scan_limit"):
            delivery_failures.unresolved_unknown(self.store.base)
        self.receive("blocked-by-oversize", "SYNTHETIC queued work")
        self.d.ingest()
        self.d._start_next()
        self.assertEqual(self.created, [])
        with self.d.state.transaction() as db:
            self.assertTrue(self.d._busy(db, OWNER))
        self.assertEqual(self.http.calls, [])
        self.assertEqual(failed.read_bytes(), raw)

    def test_poison_inputs_do_not_stop_real_backend_worker_or_rename_foreign_owner(self):
        bad = {
            "poison-json.json": b"{SYNTHETIC invalid JSON",
            "poison-array.json": b"[1,2,3]",
            "poison-owner.json": json.dumps({"message_id": "poison-owner",
                "from_user_id": "SYNTHETIC_FOREIGN_OWNER", "text": "SYNTHETIC_FOREIGN_TEXT"}).encode(),
            "poison-name.json": json.dumps({"message_id": "different-message-id",
                "from_user_id": OWNER, "text": "SYNTHETIC mismatched file"}).encode(),
            "poison-time.json": json.dumps({"message_id": "poison-time", "from_user_id": OWNER,
                "text": "SYNTHETIC overflowing timestamp", "received_at": 10 ** 400}).encode(),
        }
        for name, raw in bad.items():
            (Path(self.d.inbox) / name).write_bytes(raw)
            atomic_write_json(str(Path(self.store.receipts_dir) / name), {"status": "received"})
        self.receive("healthy-input", "SYNTHETIC healthy work")
        stop = threading.Event()
        thread = threading.Thread(target=serve._run_backend_worker, args=(self.d, stop))
        thread.start()
        try:
            self.assertTrue(self.started.wait(3), "healthy input was not dispatched")
            self.assertFalse(stop.is_set(), "one poison file stopped the worker")
            self.assertTrue(thread.is_alive())
        finally:
            stop.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.created), 1)
        jobs = [json.loads(row["payload"]) for row in self.rows("jobs")]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["sender_key"], OWNER)
        self.assertEqual(jobs[0]["records"][0]["message_id"], "healthy-input")
        private = Path(self.store.quarantine_dir)
        contents = {p.read_bytes() for p in private.iterdir() if p.is_file()}
        self.assertTrue(all(raw in contents for raw in bad.values()))
        marker = Path(self.store.quarantine_status_path).read_text()
        self.assertNotIn("SYNTHETIC_FOREIGN_OWNER", marker)
        self.assertNotIn("SYNTHETIC_FOREIGN_TEXT", marker)
        for name in bad:
            self.assertFalse((Path(self.d.inbox) / name).exists())
            self.assertEqual(load_json(Path(self.store.receipts_dir) / name)["status"], "received")
        before = {p.name: p.read_bytes() for p in private.iterdir() if p.is_file()}
        self.restart()
        self.d.ingest()
        self.assertEqual(before, {p.name: p.read_bytes() for p in private.iterdir() if p.is_file()})
        _, status = self.control("quarantine-status", "/status")
        self.assertIn("隔离", status["text"])

    def test_managed_input_io_and_receipt_lock_faults_still_stop_without_quarantining_good_data(self):
        for target in ("input", "receipt-lock"):
            with self.subTest(target=target):
                mid = "io-fault-" + target
                self.receive(mid, "SYNTHETIC intact input")
                path = Path(self.d.inbox) / (mid + ".json")
                before = path.read_bytes()
                real_open = os.open

                def unavailable(name, *args, **kwargs):
                    wanted = path if target == "input" else Path(self.store.receipt_lock_path)
                    if not isinstance(name, int) and os.fspath(name) == str(wanted):
                        raise OSError(errno.EIO, "SYNTHETIC local IO unavailable")
                    return real_open(name, *args, **kwargs)

                with patch.object(os, "open", unavailable):
                    with self.assertRaises(OSError):
                        self.d.ingest()
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(load_json(Path(self.store.receipts_dir) / (mid + ".json"))["status"], "received")
                self.assertEqual(list(Path(self.store.quarantine_dir).glob("managed-*.json")), [])
                # Finish this healthy input with the real method before the
                # next independent IO-edge case; neither fault is a data fix.
                self.d.ingest()

    def approval(self):
        self.receive("approval-work", "SYNTHETIC work requiring approval")
        self.d.tick()
        driver = self.created[0]
        driver.emit("approval_requested", approval_id="synthetic-provider-action",
                    action_summary="SYNTHETIC_PRIVATE_ACTION_SUMMARY", action_digest="a" * 64)
        self.d.tick()
        approval = json.loads(self.rows("approvals")[0]["payload"])
        self.receive("approval-answer", "/approve %s allow" % approval["id"])
        return driver, approval

    def test_approval_handoff_accounting_fault_is_controlled_unknown_not_a_second_handoff(self):
        self._approval_commit_failure(False)

    def test_approval_handoff_with_db_unavailable_keeps_diagnostic_until_recovery(self):
        self._approval_commit_failure(True)

    def test_real_worker_stops_and_closes_provider_after_approval_commit_failure(self):
        self._approval_commit_failure(False, worker=True)

    def test_real_worker_closes_provider_even_when_approval_accounting_db_stays_unavailable(self):
        self._approval_commit_failure(True, worker=True)

    def _approval_commit_failure(self, full_db_outage, *, worker=False):
        driver, approval = self.approval()
        original = self.d.state.transaction
        tripped = [False]

        class SQLFault:
            def __init__(self, db):
                self.db = db
                self.consumed = False

            def execute(self, query, *args, **kwargs):
                if "UPDATE approvals SET status='consumed'" in query:
                    tripped[0] = True
                    self.consumed = True
                    if full_db_outage:
                        raise sqlite3.OperationalError("SYNTHETIC accounting failed after provider return")
                if full_db_outage and tripped[0]:
                    raise sqlite3.OperationalError("SYNTHETIC database unavailable after handoff")
                return self.db.execute(query, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self.db, name)

        @contextlib.contextmanager
        def transaction():
            with original() as db:
                proxy = SQLFault(db)
                yield proxy
                if proxy.consumed and not full_db_outage:
                    # SQL writes happened against the real connection; fail
                    # its completion before COMMIT so original() rolls back.
                    raise sqlite3.OperationalError("SYNTHETIC approval commit unavailable")

        with patch.object(self.d.state, "transaction", transaction):
            if worker:
                stop = threading.Event()
                with patch.object(self.d, "tick", wraps=self.d.tick) as ticks:
                    thread = threading.Thread(target=serve._run_backend_worker, args=(self.d, stop))
                    thread.start()
                    thread.join(3)
                    if thread.is_alive():
                        stop.set()
                        thread.join(3)
                        self.fail("approval accounting failure did not stop the real worker")
                    self.assertTrue(stop.is_set())
                    self.assertEqual(ticks.call_count, 1)
                self.assertTrue(driver.closed)
                self.assertIsNone(self.d.lock)
                self.assertEqual(self.d.drivers, {})
            else:
                with self.assertRaisesRegex(Exception, "approval_delivery_commit_unknown"):
                    self.d.ingest()
        self.assertTrue(tripped[0])
        self.assertEqual(driver.decisions, [(approval["provider_id"], "allow", approval["action_digest"])])
        diagnostics = list((Path(self.store.state_dir) / "approval_delivery_unknown").glob("*.json"))
        self.assertEqual(len(diagnostics), 1)
        note = load_json(diagnostics[0])
        self.assertEqual(note["error_code"], "approval_delivery_commit_unknown")
        self.assertEqual(note["execution_id"], approval["execution_id"])
        self.assertEqual(note["approval_id"], approval["id"])
        self.assertNotIn("SYNTHETIC_PRIVATE_ACTION_SUMMARY", json.dumps(note))
        self.assertNotIn(TOKEN, json.dumps(note))
        self.assertNotIn(CONTEXT, json.dumps(note))
        self.assertNotEqual(self.rows("approvals")[0]["status"], "consumed")
        self.restart()
        self.assertEqual(self.job(approval["execution_id"])["status"], "unknown")
        self.assertEqual(self.rows("approvals")[0]["status"], "invalidated")
        self.receive("approval-replay", "/approve %s allow" % approval["id"])
        self.d.ingest()
        self.d._start_next()
        self.assertEqual(len(driver.decisions), 1)
        self.assertEqual(len(self.created), 1)


if __name__ == "__main__":
    unittest.main()
