"""Declared-length consistency checks with synthetic bytes and blocked sockets."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_attachment_runtime as runtime_fixture
from wechat_bridge import crypto, media, media_diagnostics
from wechat_bridge import attachment_runtime as runtime, serve
from wechat_bridge.store import load_json

KEY = b"0123456789abcdef"
URL = "https://synthetic.invalid/media?token=SYNTHETIC_PRIVATE"
# Cutting the ciphertext to its first block leaves a valid PKCS7 suffix.
PLAIN = b"A" * 15 + b"\x01" + b"B" * 32
CIPHER = crypto._aes_ecb_encrypt(PLAIN, KEY)


class Response(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(body)
        self.status = 200
        self.headers = {"Content-Length": str(len(body))} if headers is None else headers

    def geturl(self):
        return URL


class CaptureSpy:
    def __init__(self):
        self.calls = []

    def capture(self, *args):
        self.calls.append(args)


class DeclaredSizeParsing(unittest.TestCase):
    def test_known_fields_keep_their_plaintext_or_ciphertext_basis(self):
        self.assertEqual(media.declared_media_sizes("image", {"mid_size": 64, "len": "48"}),
                         {"expected_ciphertext_bytes": 64})
        self.assertEqual(media.declared_media_sizes("video", {"video_size": 64, "len": "48"}),
                         {"expected_ciphertext_bytes": 64})
        self.assertEqual(media.declared_media_sizes("file", {"len": "48", "video_size": 64}),
                         {"expected_plaintext_bytes": 48})
        self.assertEqual(media.declared_media_sizes("voice", {"len": "48", "duration": 64}), {})
        self.assertEqual(media.declared_media_sizes("image", {"thumb_size": 64, "hd_size": 64}), {})

    def test_optional_wrong_types_and_unbounded_numbers_do_not_become_declarations(self):
        for value in (None, True, False, -1, "64", 64.0, [], {}, media.MAX_DOWNLOADED_BYTES + 1):
            for kind, field in (("image", "mid_size"), ("video", "video_size")):
                with self.subTest(kind=kind, value_type=type(value).__name__):
                    self.assertEqual(media.declared_media_sizes(kind, {field: value}), {})
        for value in (None, True, False, 48, 48.0, "", "-1", "+1", " 48", "48 ",
                      "48\n", "48\x00", "４８", "٤٨", "9" * 10000,
                      str(media.MAX_MEDIA_BYTES + 1)):
            with self.subTest(value_type=type(value).__name__):
                self.assertEqual(media.declared_media_sizes("file", {"len": value}), {})
        for item in (None, [], "48", 48):
            self.assertEqual(media.declared_media_sizes("file", item), {})

    def test_zero_and_existing_local_limits_are_bounded_without_increasing_them(self):
        base_cipher_limit = (media.MAX_MEDIA_BYTES // 16 + 1) * 16
        for kind, field, maximum in (("image", "mid_size", base_cipher_limit + 16),
                                     ("video", "video_size", base_cipher_limit)):
            self.assertEqual(media.declared_media_sizes(kind, {field: 0}),
                             {"expected_ciphertext_bytes": 0})
            self.assertEqual(media.declared_media_sizes(kind, {field: maximum}),
                             {"expected_ciphertext_bytes": maximum})
            self.assertEqual(media.declared_media_sizes(kind, {field: maximum + 1}), {})
        self.assertEqual(media.declared_media_sizes("file", {"len": "0"}),
                         {"expected_plaintext_bytes": 0})
        self.assertEqual(media.declared_media_sizes("file", {"len": str(media.MAX_MEDIA_BYTES)}),
                         {"expected_plaintext_bytes": media.MAX_MEDIA_BYTES})


class DeclaredSizeDownload(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="qa368-declared-media-")
        self.addCleanup(self.temp.cleanup)
        self.target = Path(self.temp.name) / "original.part"
        self.logs = []
        logger = patch.object(media, "log", self.logs.append)
        logger.start()
        self.addCleanup(logger.stop)

    def tearDown(self):
        text = "\n".join(self.logs)
        for value in (URL, "SYNTHETIC_PRIVATE", KEY.hex(), KEY.decode()):
            self.assertNotIn(value, text)

    def records(self):
        return [json.loads(line.split(" ", 1)[1]) for line in self.logs
                if line.startswith("media_receive ")]

    def download(self, body, *, kind="file", item=None, headers=None, preserve=True,
                 expected=None, sources=None, progress=None):
        metadata, diagnostics, capture = {}, [], CaptureSpy()
        options = media.declared_media_sizes(kind, item or {}) if expected is None else expected
        params = sources or {"full_url": URL, "aes_key": KEY.hex()}
        responses = body if isinstance(body, list) else [Response(body, headers)]
        with patch.object(media.urllib.request, "urlopen", side_effect=responses) as opened:
            try:
                media.download_media(params, KEY, str(self.target),
                    expected_type="image" if kind == "image" else None,
                    preserve_original=preserve, metadata=metadata, diagnostics=diagnostics,
                    failure_capture=capture, progress=progress, **options)
            except ValueError as error:
                return error, opened, metadata, diagnostics, capture
        return None, opened, metadata, diagnostics, capture

    def assert_rejected(self, result, *, expected_calls=1):
        error, opened, metadata, diagnostics, capture = result
        self.assertIsInstance(error, ValueError)
        self.assertEqual(str(error), "media_receive_all_sources_failed")
        self.assertEqual(opened.call_count, expected_calls)
        self.assertEqual(metadata, {})
        self.assertEqual(diagnostics[-1]["reason"], "declared_size_mismatch")
        self.assertEqual(diagnostics[-1]["outcome"], "failed")
        self.assertFalse(self.records()[-1]["retry_planned"])
        self.assertEqual(capture.calls, [])

    def test_padding_valid_truncated_file_rejected_even_with_self_consistent_or_missing_cl(self):
        self.assertEqual(len(CIPHER), 64)
        self.assertEqual(crypto._aes_ecb_decrypt(CIPHER[:16], KEY), b"A" * 15)
        for headers in ({"Content-Length": "16"}, {}, {"Transfer-Encoding": "chunked"}):
            for preserve in (False, True):
                for progress in (None, lambda event: None):
                    with self.subTest(headers=tuple(headers), preserve=preserve, progress=progress is not None):
                        self.target.write_bytes(b"OLD SYNTHETIC ORIGINAL")
                        result = self.download(CIPHER[:16], item={"len": str(len(PLAIN))},
                            headers=headers, preserve=preserve, progress=progress)
                        self.assert_rejected(result)
                        self.assertEqual(self.target.read_bytes(), b"OLD SYNTHETIC ORIGINAL")

    def test_image_and_video_ciphertext_mismatch_stops_before_decrypt_without_retry_or_capture(self):
        for kind, item in (("image", {"mid_size": len(CIPHER)}),
                            ("video", {"video_size": len(CIPHER)})):
            with self.subTest(kind=kind), \
                    patch.object(media, "_decrypt_original", wraps=media._decrypt_original) as decrypt:
                self.assert_rejected(self.download(CIPHER[:16], kind=kind, item=item))
            decrypt.assert_not_called()
            self.assertFalse(self.target.exists())

    def test_full_file_and_ciphertext_declarations_keep_exact_bytes_and_existing_metadata(self):
        for kind, item in (("file", {"len": str(len(PLAIN))}),
                            ("image", {"mid_size": len(CIPHER)}),
                            ("video", {"video_size": len(CIPHER)})):
            self.target.unlink(missing_ok=True)
            error, opened, metadata, diagnostics, capture = self.download(CIPHER, kind=kind, item=item)
            self.assertIsNone(error)
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(self.target.read_bytes(), PLAIN)
            self.assertEqual(metadata, {"decryption_state": "protocol_decoded",
                             "preview_state": "unavailable", "detected_type": None})
            self.assertEqual(diagnostics[0]["reason"], "ok")
            self.assertEqual(capture.calls, [])

    def test_absent_invalid_and_voice_declarations_keep_legacy_unverified_bytes(self):
        for kind, item in (("file", {}), ("file", {"len": True}), ("file", {"len": 48}),
                            ("image", {"mid_size": "64"}), ("voice", {"len": "48"})):
            with self.subTest(kind=kind, fields=tuple(item)):
                self.target.unlink(missing_ok=True)
                error, opened, metadata, diagnostics, capture = self.download(CIPHER[:16], kind=kind, item=item)
                self.assertIsNone(error)
                self.assertEqual(self.target.read_bytes(), b"A" * 15)
                self.assertEqual(metadata["decryption_state"], "protocol_decoded")
                self.assertEqual(metadata["preview_state"], "unavailable")
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(diagnostics[0]["reason"], "ok")
                self.assertEqual(capture.calls, [])

    def test_empty_file_zero_declaration_is_valid_but_zero_cipher_declaration_mismatches(self):
        empty = crypto._aes_ecb_encrypt(b"", KEY)
        error, opened, metadata, diagnostics, capture = self.download(empty, item={"len": "0"})
        self.assertIsNone(error)
        self.assertEqual(self.target.read_bytes(), b"")
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(diagnostics[0]["reason"], "ok")
        self.assert_rejected(self.download(empty, kind="video", item={"video_size": 0}))
        self.assertEqual(self.target.read_bytes(), b"")

    def test_direct_optional_kwargs_are_strict_and_cannot_promote_bool_or_huge_values(self):
        for value in (True, False, -1, 48.0, "48", 10**100):
            self.target.unlink(missing_ok=True)
            error, opened, _, diagnostics, _ = self.download(CIPHER[:16], expected={
                "expected_ciphertext_bytes": value, "expected_plaintext_bytes": value})
            self.assertIsNone(error)
            self.assertEqual(self.target.read_bytes(), b"A" * 15)
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(diagnostics[0]["reason"], "ok")

    def test_existing_two_source_fallback_can_recover_without_retrying_mismatched_source(self):
        sources = {"encrypt_query_param": "synthetic-private", "full_url": URL, "aes_key": KEY.hex()}
        error, opened, metadata, diagnostics, capture = self.download(
            [Response(CIPHER[:16]), Response(CIPHER)], kind="image", item={"mid_size": len(CIPHER)},
            sources=sources)
        self.assertIsNone(error)
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(self.target.read_bytes(), PLAIN)
        self.assertEqual([entry["reason"] for entry in diagnostics], ["declared_size_mismatch", "ok"])
        self.assertEqual([entry["source"] for entry in diagnostics], ["param", "full_url"])
        self.assertFalse(self.records()[0]["retry_planned"])
        self.assertEqual(capture.calls, [])
        self.assertEqual(metadata["decryption_state"], "protocol_decoded")

    def test_damaged_image_with_matching_declaration_retains_original_preview_contract(self):
        body = b"\x89PNG\r\n\x1a\nSYNTHETIC-BROKEN"
        encrypted = crypto._aes_ecb_encrypt(body, KEY)
        error, opened, metadata, diagnostics, capture = self.download(
            encrypted, kind="image", item={"mid_size": len(encrypted)})
        self.assertIsNone(error)
        self.assertEqual(self.target.read_bytes(), body)
        self.assertEqual(metadata["decryption_state"], "protocol_decoded")
        self.assertEqual(metadata["preview_state"], "invalid")
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(diagnostics[0]["reason"], "ok")
        self.assertEqual(capture.calls, [])

    def test_existing_diagnostic_projection_accepts_only_fixed_mismatch_reason(self):
        result = self.download(CIPHER[:16], item={"len": str(len(PLAIN))})
        self.assert_rejected(result)
        entry = dict(result[3][0], item_index=0)
        raw = {"version": 1, "items": [entry], "truncated": False}
        self.assertEqual(media_diagnostics.sanitize_media_diagnostics(raw), raw)


class DeclaredSizeReceiveCatalog(unittest.TestCase):
    def setUp(self):
        self.fixture = runtime_fixture.RuntimeTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.store.failure_capture = CaptureSpy()

    def receive(self, mid, body, declared_length):
        f = self.fixture
        message = f.message(mid=mid, attachments=[("file", PLAIN, "synthetic.bin")])
        message["item_list"][0]["file_item"]["len"] = declared_length
        with patch.object(media.urllib.request, "urlopen", return_value=Response(body)) as opened:
            self.assertTrue(serve.handle_incoming(f.store, message, runtime_fixture.OWNER))
        self.assertEqual(opened.call_count, 1)
        return load_json(str(f.base / "inbox" / (mid + ".json")))

    def object_snapshot(self):
        root = self.fixture.base / "attachments/objects"
        return {str(path.relative_to(root)): path.read_bytes()
                for path in root.rglob("*") if path.is_file()}

    def test_real_receive_padding_valid_prefix_has_failed_ref_and_keeps_existing_original(self):
        f = self.fixture
        old = self.receive("declared-old", CIPHER, str(len(PLAIN)))
        old_path = Path(old["media_paths"][0])
        before = self.object_snapshot()
        self.assertTrue(before)
        failed = self.receive("declared-short", CIPHER[:16], str(len(PLAIN)))
        self.assertEqual(failed.get("media_paths", []), [])
        self.assertTrue(failed["media_failed"])
        self.assertEqual(failed["media_failed_count"], 1)
        ref = failed["attachment_refs"][0]
        self.assertEqual(ref["status"], "failed")
        items = runtime.catalog(f.store).query(f.scope, {}, 20)["items"]
        item = next(item for item in items if item["attachment_id"] == ref["attachment_id"])
        self.assertEqual(item["status"], "failed")
        self.assertIsNone(item["size"])
        self.assertIsNone(item["sha256"])
        self.assertEqual(self.object_snapshot(), before)
        self.assertEqual(old_path.read_bytes(), PLAIN)
        self.assertEqual(list((f.base / "attachments/staging").iterdir()), [])
        self.assertEqual(failed["media_diagnostics"], {"version": 1, "items": [{
            "item_index": 0, "source": "param", "outcome": "failed",
            "downloaded_bytes": 16, "reason": "declared_size_mismatch"}], "truncated": False})
        self.assertEqual(f.store.failure_capture.calls, [])

    def test_real_receive_matched_file_is_ready_and_original_bytes_can_be_acquired(self):
        f = self.fixture
        row = self.receive("declared-match", CIPHER, str(len(PLAIN)))
        self.assertFalse(row.get("media_failed", False))
        self.assertEqual(row.get("media_failed_count", 0), 0)
        ref = row["attachment_refs"][0]
        self.assertEqual(ref["status"], "ready")
        item = runtime.catalog(f.store).query(f.scope, {}, 20)["items"][0]
        self.assertEqual(item["status"], "ready")
        self.assertEqual(item["size"], len(PLAIN))
        self.assertEqual(item["decryption_state"], "protocol_decoded")
        material = runtime.catalog(f.store).acquire(f.scope, ref["attachment_id"], "synthetic-probe")
        self.assertEqual(Path(material["path"]).read_bytes(), PLAIN)
        self.assertEqual(Path(row["media_paths"][0]).read_bytes(), PLAIN)
        self.assertEqual(row["media_diagnostics"]["items"][0]["reason"], "ok")
        self.assertEqual(f.store.failure_capture.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
