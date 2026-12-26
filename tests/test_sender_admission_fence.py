"""Real sender/dispatcher interleavings, with only HTTP/provider edges synthetic.

Two threads and events control commit order. No unknown file or managed job is
fabricated, and the former synchronous reentrant probe is not a passing test.
"""
import contextlib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import traceback
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import test_qa368_core_state as core_fixture
from wechat_bridge import delivery_failures, dispatcher as dispatcher_module, ilink, serve
from wechat_bridge import store as store_module
from wechat_bridge.store import atomic_write_json, load_json


class SenderAdmissionFenceTests(unittest.TestCase):
    def setUp(self):
        self.f = core_fixture.CoreStateTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.held, self.trace, self.threads = set(), [], []
        original_lock = store_module.message_receipt_lock

        @contextlib.contextmanager
        def observed_lock(store):
            with original_lock(store):
                ident = threading.get_ident()
                self.held.add(ident)
                try:
                    yield
                finally:
                    self.held.remove(ident)

        self.receipt_lock = observed_lock
        for module in (store_module, serve, dispatcher_module):
            self.stack.enter_context(patch.object(module, "message_receipt_lock", observed_lock))
        real_http = self.f.http.request

        def http(*args, **kwargs):
            self.assertNotIn(threading.get_ident(), self.held,
                             "sender HTTP ran under its admission fence")
            self.trace.append("http_outside_fence")
            return real_http(*args, **kwargs)

        self.stack.enter_context(patch.object(ilink, "http_json", http))
        real_factory = self.f.factory

        def factory(*args):
            self.assertNotIn(threading.get_ident(), self.held,
                             "provider factory ran under admission fence")
            driver = real_factory(*args)
            real_start = driver.start

            def start(request):
                self.assertNotIn(threading.get_ident(), self.held,
                                 "provider start ran under admission fence")
                self.trace.append("provider_start_outside_fence")
                return real_start(request)

            driver.start = start
            return driver

        self.f.d.factory = factory

    def event(self):
        event = threading.Event()
        self.addCleanup(event.set)
        return event

    def launch(self, name, action):
        entered, done, errors = threading.Event(), threading.Event(), []

        def run():
            entered.set()
            try:
                action()
            except BaseException as error:
                errors.append((error, traceback.format_exc()))
            finally:
                done.set()

        thread = threading.Thread(name=name, target=run, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(2))
        self.threads.append((thread, done, errors))
        return thread, done, errors

    def join(self, result):
        thread, done, errors = result
        thread.join(4)
        self.assertFalse(thread.is_alive(), "controlled worker did not finish: " + thread.name)
        self.assertTrue(done.is_set())
        if errors:
            self.fail(errors[0][1])

    def wait(self, event, label):
        self.assertTrue(event.wait(3), "missing controlled event: " + label)

    def await_release(self, event):
        if not event.wait(3):
            raise AssertionError("test did not release its controlled pause")

    def assert_lock_released(self):
        fd = os.open(self.f.store.receipt_lock_path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def queue_job(self):
        self.f.receive("fence-next-job", "SYNTHETIC next work")
        self.f.d.ingest()

    def prepare_sender(self):
        output_id, _ = self.f.prepared_output()
        self.f.d.publish()
        self.f.http.lose_ack = True
        return output_id + ".json"

    def legacy_sender(self, mid="fence-late-output"):
        # Legacy pending is the existing public sender input. The failure and
        # HTTP boundary below remain entirely real; no failed state is written.
        atomic_write_json(str(Path(self.f.store.pending_dir) / (mid + ".json")), {
            "message_id": mid, "to_user_id": core_fixture.OWNER,
            "context_token": core_fixture.CONTEXT, "text": "SYNTHETIC late output",
            "enqueued_at": self.f.now, "client_key": "synthetic-fence:" + mid})
        self.f.http.lose_ack = True
        return mid + ".json"

    def unknown(self):
        return delivery_failures.unresolved_unknown(self.f.store.base)

    def unknown_first(self, route=False):
        if not route:
            self.queue_job()
        name = self.prepare_sender()
        if route:
            # Receive before the sender takes the common receipt fence.
            self.f.receive("fence-route-input", "/backend claude_code")
        published, release, scanned = self.event(), self.event(), self.event()
        real_write, real_scan = serve.atomic_write_json, self.f.d._send_unknown

        def write(path, value):
            result = real_write(path, value)
            if Path(path) == Path(self.f.store.failed_dir) / name:
                self.assertIn(threading.get_ident(), self.held)
                self.trace.append("unknown_committed")
                published.set()
                self.await_release(release)
            return result

        def scan():
            self.trace.append("admission_scan")
            scanned.set()
            return real_scan()

        with patch.object(serve, "atomic_write_json", write), \
                patch.object(self.f.d, "_send_unknown", scan):
            sender = self.launch("unknown-first-sender", self.f.flush)
            try:
                self.wait(published, "actual sender unknown publication")
                admission = self.launch("unknown-first-admission",
                                        self.f.d.ingest if route else self.f.d._start_next)
                self.assertFalse(scanned.wait(0.1), "admission bypassed sender's held fence")
            finally:
                release.set()
            self.join(sender)
            self.join(admission)
        self.assertEqual(len(self.unknown()), 1)
        self.assertEqual(len(self.f.http.calls), 1)
        self.assertEqual(len(self.f.created), 0)
        if route:
            self.assertEqual(self.f.rows("routes")[0]["backend"], "codex")
        else:
            self.assertEqual(self.f.rows("jobs")[0]["status"], "queued")
        self.assertLess(self.trace.index("unknown_committed"), self.trace.index("admission_scan"))
        self.assert_lock_released()
        print("FENCE-TRACE " + json.dumps({"case": "unknown-first-route" if route else "unknown-first-job",
                                          "order": self.trace}))

    def test_sender_unknown_commits_before_job_admission_and_job_stays_queued(self):
        self.unknown_first()

    def test_sender_unknown_commits_before_route_admission_and_route_does_not_change(self):
        self.unknown_first(route=True)

    def test_scan_and_job_commit_hold_same_fence_against_concurrent_sender_publication(self):
        self.queue_job()
        name = self.prepare_sender()
        scanned, release, http_done, published = (self.event() for _ in range(4))
        real_scan, real_write, real_http = self.f.d._send_unknown, serve.atomic_write_json, ilink.http_json

        def scan():
            value = real_scan()
            self.assertEqual(value, [])
            self.assertIn(threading.get_ident(), self.held)
            self.trace.append("scan_zero_with_fence")
            scanned.set()
            self.await_release(release)
            return value

        def http(*args, **kwargs):
            try:
                return real_http(*args, **kwargs)
            finally:
                http_done.set()

        def write(path, value):
            result = real_write(path, value)
            if Path(path) == Path(self.f.store.failed_dir) / name:
                self.trace.append("unknown_committed")
                published.set()
            return result

        with patch.object(self.f.d, "_send_unknown", scan), \
                patch.object(ilink, "http_json", http), patch.object(serve, "atomic_write_json", write):
            admission = self.launch("scan-first-job", self.f.d._start_next)
            try:
                self.wait(scanned, "admission has scanned zero under fence")
                sender = self.launch("scan-first-sender", self.f.flush)
                self.wait(http_done, "HTTP is allowed outside the other thread's fence")
                self.assertFalse(published.wait(0.1), "unknown committed inside the admission critical section")
            finally:
                release.set()
            self.join(admission)
            self.join(sender)
        self.assertEqual(len(self.unknown()), 1)
        self.assertEqual(len(self.f.http.calls), 1)
        # With a sender already in flight, the new sending/ fallback may defer
        # the job rather than grant admission. Both safe states preserve order.
        self.assertIn(self.f.rows("jobs")[0]["status"], ("queued", "running"))
        self.assertLess(self.trace.index("scan_zero_with_fence"), self.trace.index("unknown_committed"))
        self.assert_lock_released()

    def admission_first(self, route=False):
        if route:
            self.f.receive("admission-first-route", "/backend claude_code")
        else:
            self.queue_job()
        committed, release, http_done, published = (self.event() for _ in range(4))
        original_transaction = self.f.d.state.transaction
        real_write, real_http = serve.atomic_write_json, ilink.http_json
        owner_thread = []

        @contextlib.contextmanager
        def transaction():
            with original_transaction() as db:
                yield db
            # The real BackendState context has COMMITted and closed. The
            # outer receipt guard must remain owned until this context exits.
            if owner_thread and threading.get_ident() == owner_thread[0]:
                self.assertIn(threading.get_ident(), self.held)
                self.trace.append("admission_committed")
                committed.set()
                self.await_release(release)

        def admit():
            owner_thread.append(threading.get_ident())
            (self.f.d.ingest if route else self.f.d._start_next)()

        def http(*args, **kwargs):
            try:
                return real_http(*args, **kwargs)
            finally:
                http_done.set()

        def write(path, value):
            result = real_write(path, value)
            if Path(path).parent == Path(self.f.store.failed_dir):
                self.trace.append("unknown_committed")
                published.set()
            return result

        with patch.object(self.f.d.state, "transaction", transaction), \
                patch.object(ilink, "http_json", http), patch.object(serve, "atomic_write_json", write):
            admission = self.launch("admission-first", admit)
            try:
                self.wait(committed, "actual job/route COMMIT")
                self.legacy_sender()
                sender = self.launch("admission-first-sender", self.f.flush)
                self.wait(http_done, "real sender POST after admission commit")
                self.assertFalse(published.wait(0.1), "sender persisted unknown before admission fence released")
            finally:
                release.set()
            self.join(admission)
            self.join(sender)
        self.assertEqual(len(self.unknown()), 1)
        self.assertEqual(len(self.f.http.calls), 1)
        self.assertLess(self.trace.index("admission_committed"), self.trace.index("unknown_committed"))
        if route:
            self.assertEqual(self.f.rows("routes")[0]["backend"], "claude_code")
        else:
            self.assertEqual(self.f.rows("jobs")[0]["status"], "running")
            self.assertEqual(len(self.f.created), 1)
        # A later switch must not use the older successful admission as a
        # blanket release. No flush replays the original unknown physical unit.
        self.f.control("after-unknown-route", "/backend codex" if route else "/backend claude_code")
        self.assertEqual(self.f.rows("routes")[0]["backend"], "claude_code" if route else "codex")
        self.f.flush()
        self.assertEqual(len(self.f.http.calls), 1)
        self.assert_lock_released()
        print("FENCE-TRACE " + json.dumps({"case": "admission-first-route" if route else "admission-first-job",
                                          "order": self.trace}))

    def test_job_commit_precedes_sender_unknown_without_holding_provider_or_http_lock(self):
        self.admission_first()

    def test_route_commit_precedes_sender_unknown_and_later_switch_is_blocked(self):
        self.admission_first(route=True)

    def failure_write_fault(self, after_publish):
        self.queue_job()
        name = self.prepare_sender()
        real_write = serve.atomic_write_json

        def unavailable(path, value):
            if Path(path) == Path(self.f.store.failed_dir) / name:
                if after_publish:
                    real_write(path, value)
                raise OSError(errno.ENOSPC, "SYNTHETIC failed metadata persistence failure")
            return real_write(path, value)

        with patch.object(serve, "atomic_write_json", unavailable):
            self.f.flush()
        self.assertEqual(len(self.f.http.calls), 1)
        self.assert_lock_released()
        if not after_publish:
            self.assertEqual(list(Path(self.f.store.failed_dir).glob("*.json")), [])
            sending = Path(self.f.store.sending_dir) / name
            self.assertTrue(sending.exists())
            self.assertTrue(serve._delivery_uncertain(load_json(sending)))
        self.f.d._start_next()
        self.assertEqual(len(self.f.created), 0)
        self.assertEqual(self.f.rows("jobs")[0]["status"], "queued")
        # The normal recovery path must close the retained sending suffix
        # without another POST, and keep its real unknown evidence frozen.
        self.f.flush()
        self.assertEqual(len(self.f.http.calls), 1)
        unknown = self.unknown()
        self.assertEqual(len(unknown), 1)
        self.assertEqual(list(Path(self.f.store.sending_dir).glob("*.json")), [])
        self.assert_lock_released()
        failed = Path(self.f.store.failed_dir) / name
        before = failed.read_bytes()
        delivery_failures.reconcile(self.f.store.base, name, hashlib.sha256(before).hexdigest(),
                                   "received", self.f.now)
        self.f.d._start_next()
        self.assertEqual(len(self.f.created), 1)
        self.assertEqual(failed.read_bytes(), before)
        self.assertEqual(len(self.f.http.calls), 1)

    def test_failed_write_error_retains_sending_freeze_releases_lock_and_recovers_without_post(self):
        self.failure_write_fault(False)

    def test_post_publish_error_keeps_real_unknown_and_releases_fence(self):
        self.failure_write_fault(True)

    def retained_sending_after_failed_write(self, *, queue_job):
        if queue_job:
            self.queue_job()
        name = self.prepare_sender()
        real_write = serve.atomic_write_json

        def unavailable(path, value):
            if Path(path) == Path(self.f.store.failed_dir) / name:
                raise OSError(errno.ENOSPC, "SYNTHETIC failed evidence storage unavailable")
            return real_write(path, value)

        with patch.object(serve, "atomic_write_json", unavailable):
            self.f.flush()
        self.assertEqual(len(self.f.http.calls), 1)
        self.assertEqual(list(Path(self.f.store.failed_dir).glob("*.json")), [])
        sending = Path(self.f.store.sending_dir) / name
        self.assertTrue(sending.exists())
        self.assertTrue(serve._delivery_uncertain(load_json(sending)))
        self.assert_lock_released()
        return sending

    @contextlib.contextmanager
    def sending_scan_unavailable(self):
        real_scandir = os.scandir

        def unavailable(path="."):
            if not isinstance(path, int) and os.fspath(path) == self.f.store.sending_dir:
                raise OSError(errno.EIO, "SYNTHETIC sending directory IO unavailable")
            return real_scandir(path)

        # Patch the actual OS failure, not Path.glob: pathlib historically
        # suppresses this OSError and can falsely report an empty directory.
        with patch.object(os, "scandir", unavailable):
            yield

    def test_sending_scandir_io_error_cannot_hide_retained_unknown_and_start_job(self):
        sending = self.retained_sending_after_failed_write(queue_job=True)
        before = sending.read_bytes()
        with self.sending_scan_unavailable():
            self.f.d._start_next()
        self.assertEqual((self.f.rows("jobs")[0]["status"], len(self.f.created)), ("queued", 0))
        self.assertEqual(sending.read_bytes(), before)
        self.assertEqual(len(self.f.http.calls), 1)
        self.assert_lock_released()

    def test_sending_scandir_io_error_blocks_route_and_status_reports_unverifiable_directory(self):
        sending = self.retained_sending_after_failed_write(queue_job=False)
        before = sending.read_bytes()
        with self.sending_scan_unavailable():
            self.f.control("scan-error-route", "/backend claude_code")
            _, status = self.f.control("scan-error-status", "/status")
        text = status["text"]
        status_visible = "发送目录" in text and ("不可核对" in text or "无法核对" in text)
        self.assertEqual((self.f.rows("routes")[0]["backend"], status_visible), ("codex", True))
        self.assertEqual(sending.read_bytes(), before)
        self.assertEqual(len(self.f.http.calls), 1)
        self.assert_lock_released()

    def test_corrupt_pending_publication_uses_same_fence_and_preserves_original_bytes(self):
        self.queue_job()
        path = Path(self.f.store.pending_dir) / "fence-corrupt.json"
        original = b"{SYNTHETIC truncated pending"
        path.write_bytes(original)
        os.utime(path, (self.f.now - 30, self.f.now - 30))
        with self.receipt_lock(self.f.store):
            sender = self.launch("corrupt-pending-sender", self.f.flush)
            self.assertFalse(sender[1].wait(0.1), "corrupt pending bypassed admission fence")
            self.assertTrue(path.exists())
            self.assertEqual(list(Path(self.f.store.failed_dir).glob("*.json")), [])
        self.join(sender)
        failed = list(Path(self.f.store.failed_dir).glob("fence-corrupt.corrupt-*.json"))
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].read_bytes(), original)
        self.assertFalse(path.exists())
        self.f.d._start_next()
        self.assertEqual(len(self.f.created), 0)
        self.assertEqual(self.f.http.calls, [])
        self.assert_lock_released()

    def test_actual_process_exit_releases_common_receipt_fence(self):
        self.f.receive("child-lock-receipt", "SYNTHETIC initialize receipt lock")
        code = """import os,sys,socket
from types import SimpleNamespace
sys.path.insert(0,sys.argv[1])
def deny(*a,**kw): raise RuntimeError('synthetic child forbids sockets')
socket.socket.connect=deny; socket.create_connection=deny; socket.getaddrinfo=deny
from wechat_bridge.store import message_receipt_lock
with message_receipt_lock(SimpleNamespace(receipt_lock_path=sys.argv[2])):
 print('SYNTHETIC_FENCE_HELD',flush=True)
 os._exit(77)
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                                 str(ROOT), self.f.store.receipt_lock_path],
                                capture_output=True, text=True, timeout=4)
        self.assertEqual(result.returncode, 77, result.stderr)
        self.assertEqual(result.stdout.strip(), "SYNTHETIC_FENCE_HELD")
        self.assert_lock_released()
        self.queue_job()
        self.f.d._start_next()
        self.assertEqual(len(self.f.created), 1)


if __name__ == "__main__":
    unittest.main()
