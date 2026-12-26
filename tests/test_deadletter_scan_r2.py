"""R2 dead-letter history and cache invalidation, synthetic private state only.

Large historical letters are explicitly synthetic metadata, reviewed through
the real reconcile API. The admission case uses the real sender and receipt
fence with only its HTTP edge simulated by the established fixture.
"""
import contextlib
import copy
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from wechat_bridge import delivery_failures as failures
from wechat_bridge.store import Store, atomic_write_text
import test_sender_admission_fence as fence_fixture


class DeadletterScanR2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="r2-deadletter-synthetic-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(str(Path(self.temp.name) / "runtime"))
        self.addCleanup(self.store.close)
        self.now = 1900000000.0

    def cache(self):
        return failures.UnresolvedUnknownCache()

    def scan(self, cache=None, base=None):
        if cache is None:
            return failures.unresolved_unknown(base or self.store.base)
        return failures.unresolved_unknown(base or self.store.base, cache=cache)

    def letter(self, mid, *, outcome="unknown", size=None, revision="a"):
        body = {"message_id": mid, "delivery_outcome": outcome,
                "synthetic_revision": revision, "synthetic_padding": ""}
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
        if size is not None:
            self.assertGreaterEqual(size, len(raw))
            body["synthetic_padding"] = "x" * (size - len(raw))
            raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
            self.assertEqual(len(raw), size)
        path = Path(self.store.failed_dir) / (mid + ".json")
        atomic_write_text(str(path), raw.decode("ascii"))
        return path

    def review(self, path, decision="discarded"):
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        result = failures.reconcile(self.store.base, path.name, sha, decision, self.now)
        self.assertEqual(result["review_state"], "closed")
        return sha

    def source(self):
        root = Path(self.store.base)
        result = {}
        for path in sorted(root.rglob("*")):
            info = path.lstat()
            if path.is_file():
                result[str(path.relative_to(root))] = (
                    stat.S_IMODE(info.st_mode), info.st_size, info.st_mtime_ns,
                    info.st_ctime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
        return result

    def journal(self):
        return Path(self.store.state_dir) / "dead_letter_reviews.json"

    def inplace(self, path, raw):
        before = path.stat()
        self.assertEqual(len(raw), before.st_size)
        fd = os.open(path, os.O_WRONLY)
        try:
            self.assertEqual(os.pwrite(fd, raw, 0), len(raw))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertNotEqual(path.stat().st_ctime_ns, before.st_ctime_ns)

    def test_resolved_sixteen_mib_history_plus_small_letter_does_not_freeze_or_modify_evidence(self):
        # Exact original boundary: sixteen 1MiB bodies consume the complete
        # old scan allowance; even a tiny already-reviewed suffix then froze.
        paths = [self.letter("history-%02d" % n, size=1 << 20) for n in range(16)]
        paths.append(self.letter("zz-history-small"))
        for n, path in enumerate(paths):
            self.review(path, "received" if n % 2 else "discarded")
        self.assertGreater(sum(p.stat().st_size for p in paths), 16 << 20)
        self.assertLess(self.journal().stat().st_size, 16 << 20)
        before = self.source()
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.source(), before)

    def test_large_unreviewed_unsent_set_progresses_with_same_cache_without_raising_limits(self):
        self.assertEqual(failures._MAX_JOURNAL_BYTES, 16 << 20)
        self.assertEqual(failures._MAX_FAILURE_METADATA_BYTES, 1 << 20)
        paths = [self.letter("unsent-%02d" % n, outcome="proven_unsent", size=1 << 20)
                 for n in range(16)]
        paths.append(self.letter("zz-unsent-small", outcome="proven_unsent"))
        cache = self.cache()
        before = self.source()
        with self.assertRaisesRegex(ValueError, "dead_letter_scan_incomplete"):
            self.scan(cache)
        self.assertEqual(self.scan(cache), [])
        self.assertEqual(self.scan(cache), [])
        self.assertEqual(self.source(), before)
        self.assertFalse(self.journal().exists(), "inspection created a review decision")

    def test_warm_scan_reuses_body_and_journal_but_checks_each_file(self):
        paths = [self.letter("stable-reviewed"),
                 self.letter("stable-unsent", outcome="proven_unsent")]
        self.review(paths[0])
        cache = self.cache()
        self.assertEqual(self.scan(cache), [])
        source_inodes = {(p.stat().st_dev, p.stat().st_ino): p.name for p in paths}
        seen, cost = set(), {"hashed_bytes": 0, "json_parse": 0, "enumerations": 0}
        real_sha, real_json, real_scan = hashlib.sha256, json.loads, os.scandir
        real_stat, real_lstat, real_fstat = os.stat, os.lstat, os.fstat

        class HashMeter:
            def __init__(self, value=b"", *args, **kwargs):
                if len(value) > 512:
                    cost["hashed_bytes"] += len(value)
                self.inner = real_sha(value, *args, **kwargs)

            def update(self, value):
                cost["hashed_bytes"] += len(value)
                return self.inner.update(value)

            def __getattr__(self, name):
                return getattr(self.inner, name)

        def parse(*args, **kwargs):
            cost["json_parse"] += 1
            return real_json(*args, **kwargs)

        def enumerate_directory(*args, **kwargs):
            cost["enumerations"] += 1
            return real_scan(*args, **kwargs)

        def observed(operation):
            def call(*args, **kwargs):
                info = operation(*args, **kwargs)
                name = source_inodes.get((info.st_dev, info.st_ino))
                if name:
                    seen.add(name)
                return info
            return call

        with patch.object(hashlib, "sha256", HashMeter), patch.object(json, "loads", parse), \
                patch.object(os, "scandir", enumerate_directory), \
                patch.object(os, "stat", observed(real_stat)), \
                patch.object(os, "lstat", observed(real_lstat)), \
                patch.object(os, "fstat", observed(real_fstat)):
            for _ in range(3):
                seen.clear()
                self.assertEqual(self.scan(cache), [])
                self.assertEqual(seen, {p.name for p in paths})
        self.assertEqual(cost, {"hashed_bytes": 0, "json_parse": 0, "enumerations": 0})

    def test_equal_size_inplace_change_with_restored_mtime_invalidates_review_and_cache(self):
        path = self.letter("inplace-reviewed")
        old_sha = self.review(path, "received")
        cache = self.cache()
        self.assertEqual(self.scan(cache), [])
        raw = path.read_bytes().replace(b'"synthetic_revision":"a"', b'"synthetic_revision":"b"')
        self.inplace(path, raw)
        result = self.scan(cache)
        self.assertEqual([row["file"] for row in result], [path.name])
        self.assertNotEqual(result[0]["sha256"], old_sha)
        self.assertEqual(result[0]["review_state"], "open")

    def test_same_name_replacement_addition_and_removal_invalidate_directory_cache(self):
        path = self.letter("replaced")
        self.review(path)
        cache = self.cache()
        self.assertEqual(self.scan(cache), [])
        original_inode = path.stat().st_ino
        self.letter("replaced", revision="b")
        self.assertNotEqual(path.stat().st_ino, original_inode)
        self.assertEqual([r["file"] for r in self.scan(cache)], [path.name])
        added = self.letter("new-after-warm")
        self.assertEqual({r["file"] for r in self.scan(cache)}, {path.name, added.name})
        self.review(path)
        self.assertEqual([r["file"] for r in self.scan(cache)], [added.name])
        # Only this deliberately synthetic fixture is removed to exercise
        # source invalidation; no production cleanup API is proposed here.
        added.unlink()
        self.assertEqual(self.scan(cache), [])

    def test_review_journal_change_removal_and_replacement_are_rechecked(self):
        path = self.letter("review-journal")
        cache = self.cache()
        self.assertEqual(len(self.scan(cache)), 1)
        self.review(path)
        self.assertEqual(self.scan(cache), [])
        original = self.journal().read_bytes()
        self.journal().unlink()
        self.assertEqual(len(self.scan(cache)), 1)
        atomic_write_text(str(self.journal()), original.decode("ascii"))
        self.assertEqual(self.scan(cache), [])
        changed = original.replace(b'"schema_version": 1', b'"schema_version": 2')
        self.assertNotEqual(changed, original)
        self.inplace(self.journal(), changed)
        with self.assertRaises(ValueError):
            self.scan(cache)
        atomic_write_text(str(self.journal()), original.decode("ascii"))
        self.assertEqual(self.scan(cache), [])

    def test_legacy_review_without_stamp_requires_real_sha_not_filename(self):
        path = self.letter("legacy-no-stamp")
        self.review(path)
        document = json.loads(self.journal().read_text())
        row = next(iter(document["records"].values()))
        row.pop("file_stamp")
        atomic_write_text(str(self.journal()), json.dumps(document))
        cache = self.cache()
        self.assertEqual(self.scan(cache), [])
        row["file_stamp"] = [True, 0, 0, 0, 0]
        atomic_write_text(str(self.journal()), json.dumps(document))
        self.assertEqual(self.scan(cache), [], "bad optional stamp must require real SHA, not erase a valid decision")
        self.letter("legacy-no-stamp", revision="b")
        self.assertEqual([r["file"] for r in self.scan(cache)], [path.name])

    def test_bad_matching_review_cannot_be_hidden_by_warm_or_normalized_journal_cache(self):
        path = self.letter("bad-decision")
        self.review(path)
        cache = self.cache()
        self.assertEqual(self.scan(cache), [])
        document = json.loads(self.journal().read_text())
        row = next(iter(document["records"].values()))
        row["decided_at"] = True
        atomic_write_text(str(self.journal()), json.dumps(document))
        before = self.source()
        with self.assertRaises(ValueError):
            self.scan(cache)
        self.assertEqual(self.source(), before)

    def test_bad_canonical_audit_rows_fail_even_without_matching_failed_body(self):
        path = self.letter("reviewed-history-no-longer-present")
        self.review(path)
        valid = json.loads(self.journal().read_text())
        original_key = next(iter(valid["records"]))
        path.unlink()  # Synthetic fixture only; the real review record remains.
        cache = self.cache()
        for only_unsent in (False, True):
            if only_unsent:
                self.letter("only-proven-unsent", outcome="proven_unsent")
            atomic_write_text(str(self.journal()), json.dumps(valid))
            self.assertEqual(self.scan(cache), [])
            for target in ("key", "identity", "decision", "timestamp"):
                with self.subTest(only_unsent=only_unsent, target=target):
                    document = copy.deepcopy(valid)
                    row = document["records"][original_key]
                    if target == "key":
                        document["records"]["not-the-canonical-record-key"] = document["records"].pop(original_key)
                    elif target == "identity":
                        row["file"] = "different-history-name.json"
                    elif target == "decision":
                        row["decision"] = "maybe"
                    else:
                        row["decided_at"] = True
                    atomic_write_text(str(self.journal()), json.dumps(document))
                    before = self.source()
                    with self.assertRaises(ValueError):
                        self.scan(cache)
                    self.assertEqual(self.source(), before)
                    atomic_write_text(str(self.journal()), json.dumps(valid))
                    self.assertEqual(self.scan(cache), [])

    def test_private_file_permissions_and_io_errors_are_not_cached_as_empty(self):
        path = self.letter("private-source")
        self.review(path)
        cache = self.cache()
        self.assertEqual(self.scan(cache), [])
        path.chmod(0o644)
        try:
            with self.assertRaises(ValueError):
                self.scan(cache)
        finally:
            path.chmod(0o600)
        self.assertEqual(self.scan(cache), [])
        target = (path.stat().st_dev, path.stat().st_ino)

        def failed(operation):
            def call(*args, **kwargs):
                info = operation(*args, **kwargs)
                if (info.st_dev, info.st_ino) == target:
                    raise OSError(errno.EIO, "SYNTHETIC stat failure")
                return info
            return call

        with patch.object(os, "stat", failed(os.stat)), \
                patch.object(os, "lstat", failed(os.lstat)), \
                patch.object(os, "fstat", failed(os.fstat)):
            with self.assertRaises((OSError, ValueError)):
                self.scan(cache)
        self.assertEqual(self.scan(cache), [])

    def test_state_lock_contention_cannot_return_a_cached_empty_set(self):
        path = self.letter("lock-reviewed")
        self.review(path)
        cache = self.cache()
        self.assertEqual(self.scan(cache), [])
        fd = os.open(self.store.state_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(OSError):
                self.scan(cache)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(self.scan(cache), [])

    def test_cache_root_identity_and_returned_rows_cannot_be_reused_or_poisoned(self):
        path = self.letter("root-a-unknown")
        cache = self.cache()
        result = self.scan(cache)
        result[0]["review_state"] = "closed"
        result.clear()
        self.assertEqual([r["file"] for r in self.scan(cache)], [path.name])
        other = Store(str(Path(self.temp.name) / "other-runtime"))
        self.addCleanup(other.close)
        self.assertEqual(self.scan(cache, base=other.base), [])
        self.assertEqual([r["file"] for r in self.scan(cache)], [path.name])

    def test_unresolved_oversize_file_and_oversize_review_json_still_freeze(self):
        path = Path(self.store.failed_dir) / "oversize-unresolved.json"
        path.write_bytes(b" " * ((1 << 20) + 1))
        path.chmod(0o600)
        cache = self.cache()
        with self.assertRaises(ValueError):
            self.scan(cache)
        path.unlink()
        self.assertEqual(self.scan(cache), [])
        self.journal().write_bytes(b" " * ((16 << 20) + 1))
        self.journal().chmod(0o600)
        with self.assertRaises(ValueError):
            self.scan(cache)

    def test_cache_root_isolation_and_returned_rows_cannot_mutate_authority(self):
        path = self.letter("isolated-unknown")
        expected_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        cache = self.cache()
        result = self.scan(cache)
        self.assertEqual(len(result), 1)
        result[0].update(review_state="closed", sha256="0" * 64)
        result.clear()
        repeated = self.scan(cache)
        self.assertEqual(repeated[0]["sha256"], expected_sha)
        self.assertEqual(repeated[0]["review_state"], "open")
        other = Store(str(Path(self.temp.name) / "other-runtime"))
        self.addCleanup(other.close)
        self.assertEqual(self.scan(cache, base=other.base), [])
        self.assertEqual(self.scan(cache)[0]["sha256"], expected_sha)

    def test_root_replacement_or_unsafe_mode_at_postflight_is_not_cached_as_valid(self):
        path = self.letter("root-postflight-reviewed")
        original_sha = self.review(path)
        root = Path(self.store.base)
        root_mode = stat.S_IMODE(root.stat().st_mode)
        replacement = Store(str(Path(self.temp.name) / "replacement-runtime"))
        self.addCleanup(replacement.close)
        replacement_root = Path(replacement.base)
        replacement_file = Path(replacement.failed_dir) / "replacement-unknown.json"
        atomic_write_text(str(replacement_file), '{"delivery_outcome":"unknown"}')
        self.assertEqual(len(self.scan(base=replacement.base)), 1)
        retained = Path(self.temp.name) / "retained-original-runtime"
        real_scan = failures.UnresolvedUnknownCache._scan
        for target in ("replacement", "mode"):
            with self.subTest(target=target):
                cache = self.cache()
                self.assertEqual(self.scan(cache), [])

                def changed(instance, *args):
                    result = real_scan(instance, *args)
                    if target == "replacement":
                        os.rename(root, retained)
                        os.rename(replacement_root, root)
                    else:
                        root.chmod(0o777)
                    return result

                try:
                    with patch.object(failures.UnresolvedUnknownCache, "_scan", changed):
                        with self.assertRaises(ValueError):
                            self.scan(cache)
                finally:
                    if retained.exists():
                        os.rename(root, replacement_root)
                        os.rename(retained, root)
                    root.chmod(root_mode)
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), original_sha)
                self.assertEqual(self.scan(cache), [])

    def test_warm_dispatcher_cache_still_blocks_real_unknown_under_receipt_fence(self):
        for route in (False, True):
            with self.subTest(route=route):
                case = fence_fixture.SenderAdmissionFenceTests()
                case.setUp()
                try:
                    actual = failures.unresolved_unknown
                    seen = []

                    def observed(base, **options):
                        seen.append(options.get("cache"))
                        return actual(base, **options)

                    with patch.object(failures, "unresolved_unknown", observed):
                        self.assertEqual(case.f.d._send_unknown(), [])
                        self.assertEqual(case.f.d._send_unknown(), [])
                    self.assertEqual(len(seen), 2)
                    self.assertIsInstance(seen[0], failures.UnresolvedUnknownCache)
                    self.assertIs(seen[0], seen[1])
                    case.unknown_first(route=route)
                finally:
                    case.doCleanups()


if __name__ == "__main__":
    unittest.main()
