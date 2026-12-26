"""真实 AES、假 HTTP、临时状态：媒体边界/登录隔离回归。"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechat_bridge import cli, crypto, ilink, media, serve
from wechat_bridge.store import Store, atomic_write_json, load_json
from wechat_bridge.worker_state import WorkerState


KEY = b"0123456789abcdef"


class Response:
    def __init__(self, body):
        self.body = body
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, size=-1):
        return self.body[:size] if size >= 0 else self.body


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wechat-hardening-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(str(self.root / "state-root"))
        for name in ("socket.connect", "socket.connect_ex", "create_connection", "getaddrinfo"):
            guard = patch("socket." + name, side_effect=AssertionError("Real network forbidden"))
            guard.start()
            self.addCleanup(guard.stop)
        for guard in (patch.object(cli, "get_store", lambda: self.store),
                      patch.object(cli, "RELOGIN_NOTIFIED_PATH", str(self.root / "fake-notified"))):
            guard.start()
            self.addCleanup(guard.stop)

    def session(self, owner="owner-a", token="FAKE-A", bot="bot-a"):
        return {"bot_token": token, "ilink_user_id": owner, "ilink_bot_id": bot,
                "baseurl": "https://api.invalid"}

    def login(self, response):
        atomic_write_json(self.store.qr_path, {"qrcode": "FAKE-QR"})
        with patch.object(cli, "http_json", return_value=response), \
             contextlib.redirect_stdout(io.StringIO()):
            return cli.cmd_wait_login(argparse.Namespace())

    def send_args(self, **kwargs):
        return argparse.Namespace(**dict({"text": "synthetic", "image": None, "file": None,
                                         "video": None, "to": None, "context": None}, **kwargs))

    def test_login_and_shared_diagnostics_never_echo_private_fields(self):
        secret = "SYNTHETIC-PRIVATE"
        good = {"qrcode": secret, "qrcode_img_content": "https://invalid.example/" + secret}
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(output):
            for bad in ([secret], {"error": secret}, dict(good, qrcode=[secret]), OSError(secret)):
                with patch.object(ilink, "http_json", side_effect=[bad]):
                    self.assertEqual(cli.cmd_login(None), 1)
            with patch.object(ilink, "http_json", return_value=good):
                self.assertEqual(cli.cmd_login(None), 0)
            for path in (self.store.qr_path, self.store.qr_img_path):
                self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
            sequence = [[secret], OSError(secret), {"status": secret},
                        {"status": "scaned_but_redirect", "redirect_host": secret + ".invalid"},
                        {"status": "expired"}, {"status": "scaned"},
                        dict(self.session(secret, secret, secret), status="confirmed",
                             baseurl="https://invalid.example/?" + secret)]
            with patch.object(cli, "http_json", side_effect=sequence), patch.object(cli.time, "sleep"), \
                    patch.object(ilink, "http_json", return_value=good):
                self.assertEqual(cli.cmd_wait_login(None), 0)
            self.assertEqual(load_json(self.store.session_path)["bot_token"], secret)
            Path(self.store.needs_relogin_path).write_text(secret)
            self.assertEqual(cli.cmd_status(None), 0)
            with patch.object(serve, "http_json", side_effect=OSError(secret)):
                self.assertFalse(serve.probe_token_invalid(self.store, secret, secret))
            with patch.object(cli, "get_store", side_effect=OSError(secret)):
                self.assertEqual(cli.cmd_login(None), 1)
                self.assertEqual(cli.cmd_wait_login(None), 1)
        self.assertNotIn(secret, output.getvalue())
        self.assertNotIn("SYNT", output.getvalue())
        self.assertNotIn("VATE", output.getvalue())
        self.assertNotIn("invalid.example", output.getvalue())
        for stage in ("获取二维码", "扫码状态", "重定向", "自动刷新", "登录成功", "需要重新扫码"):
            self.assertIn(stage, output.getvalue())

    def test_verification_and_storage_failure_stop_without_private_errors(self):
        secret = "SYNTHETIC-CONFIDENTIAL"
        atomic_write_json(self.store.qr_path, {"qrcode": secret})
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(output):
            for status in ("need_verifycode", "verify_code_blocked", "expired", "confirmed"):
                with patch.object(cli, "http_json", return_value=dict(self.session(), status=status)), \
                        patch.object(ilink, "http_json", side_effect=RuntimeError(secret)), \
                        patch.object(cli, "atomic_write_json", side_effect=PermissionError(secret)):
                    self.assertEqual(cli.cmd_wait_login(None), 1)
        self.assertNotIn(secret, output.getvalue())
        self.assertIn("不支持提交手机验证码", output.getvalue())
        self.assertFalse(Path(self.store.session_path).exists())

    def test_qr_publication_failure_and_restart_never_poll_a_mixed_pair(self):
        def response(tag):
            return {"qrcode": tag, "qrcode_img_content": "https://example.invalid/" + tag}
        def generate(tag):
            with patch.object(ilink, "http_json", return_value=response(tag)):
                return cli.cmd_login(None)
        image = Path(self.store.qr_img_path)
        record = Path(self.store.qr_path)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            with patch.object(cli, "atomic_write_json", side_effect=OSError("PRIVATE")):
                self.assertEqual(generate("A"), 1)
            self.assertFalse(image.exists() or record.exists())
            self.assertEqual(generate("A"), 0)
            before = (image.read_bytes(), record.read_bytes())
            with patch.object(cli, "atomic_write_json", side_effect=OSError("PRIVATE")):
                self.assertEqual(generate("B"), 1)
            self.assertEqual(before, (image.read_bytes(), record.read_bytes()))
            replace = os.replace
            def fail_image(source, destination):
                if Path(destination) == image:
                    raise OSError("PRIVATE")
                return replace(source, destination)
            with patch.object(cli, "http_json", return_value={"status": "expired"}), \
                    patch.object(ilink, "http_json", return_value=response("B")), \
                    patch.object(os, "replace", side_effect=fail_image):
                self.assertEqual(cli.cmd_wait_login(None), 1)
            self.assertEqual(image.read_bytes(), before[0])
            self.assertEqual(load_json(record)["qrcode"], "B")
            with contextlib.closing(Store(self.store.base)) as reopened, \
                    patch.object(cli, "get_store", return_value=reopened), patch.object(cli, "http_json") as poll:
                self.assertEqual(cli.cmd_wait_login(None), 1)
                poll.assert_not_called()
            self.assertEqual(generate("C"), 0)
            with patch.object(cli, "http_json", return_value={"status": "verify_code_blocked"}) as poll:
                self.assertEqual(cli.cmd_wait_login(None), 1)
                self.assertIn("qrcode=C", poll.call_args[0][1])
            with cli._login_lock(self.store), patch.object(ilink, "http_json") as fetch:
                self.assertEqual(cli.cmd_login(None), 1)
                fetch.assert_not_called()
        self.assertNotIn("PRIVATE", output.getvalue())
        self.assertIn("不匹配", output.getvalue())

    def test_fresh_login_and_same_account_refresh_preserve_data(self):
        self.assertEqual(self.login(dict(self.session(), status="confirmed")), 0)
        atomic_write_json(self.store.last_ctx_path, {"to_user_id": "owner-a", "context_token": "FAKE-CONTEXT"})
        Path(self.store.buf_path).write_text("CURSOR-A")
        job = Path(self.store.pending_dir) / "a.json"
        atomic_write_json(job, {"text": "keep"})
        Path(self.store.needs_relogin_path).write_text("expired")
        response = dict(self.session(token="FAKE-REFRESH"), status="confirmed")
        self.assertEqual(self.login(response), 0)
        self.assertEqual(load_json(self.store.session_path)["bot_token"], "FAKE-REFRESH")
        self.assertEqual(Path(self.store.buf_path).read_text(), "CURSOR-A")
        self.assertEqual(load_json(job), {"text": "keep"})
        self.assertFalse(Path(self.store.needs_relogin_path).exists())
        self.assertFalse(Path(self.store.qr_path).exists())

    def test_isolated_login_does_not_clear_other_instance_notice(self):
        notice = Path(cli.RELOGIN_NOTIFIED_PATH)
        notice.write_text("other Muse instance")
        self.assertEqual(self.login(dict(self.session(), status="confirmed")), 0)
        self.assertEqual(notice.read_text(), "other Muse instance")

    def test_relogin_notice_selection_preserves_default_and_explicit_muse(self):
        default = SimpleNamespace(base=os.path.join(os.path.expanduser("~"), "workspace", "wechat-bridge"),
                                  state_dir=self.store.state_dir)
        self.assertEqual(cli._relogin_notice_path(default), cli.RELOGIN_NOTIFIED_PATH)
        hook = str(self.root / "private-hook")
        atomic_write_json(os.path.join(self.store.state_dir, "backends.json"),
                          {"backends": {"muse": {}}, "legacy_state_dir": hook})
        self.assertEqual(cli._relogin_notice_path(self.store), os.path.join(hook, "wechat_relogin_notified"))

    def test_changed_account_cannot_overwrite_or_send_old_state(self):
        old = self.session()
        atomic_write_json(self.store.session_path, old)
        atomic_write_json(self.store.last_ctx_path, {"to_user_id": "owner-a", "context_token": "OLD"})
        Path(self.store.buf_path).write_text("CURSOR-A")
        job = Path(self.store.pending_dir) / "old.json"
        atomic_write_json(job, {"to_user_id": "owner-a", "text": "old"})
        snapshots = {p: p.read_bytes() for p in (Path(self.store.session_path), Path(self.store.last_ctx_path),
                                               Path(self.store.buf_path), job)}
        self.assertEqual(self.login(dict(self.session("owner-b", "FAKE-B", "bot-b"), status="confirmed")), 1)
        for path, content in snapshots.items():
            self.assertEqual(path.read_bytes(), content)

    def test_same_owner_different_bot_is_rejected(self):
        old = self.session()
        atomic_write_json(self.store.session_path, old)
        self.assertEqual(self.login(dict(self.session(bot="different-bot"), status="confirmed")), 1)
        self.assertEqual(load_json(self.store.session_path), old)

    def test_missing_owner_cannot_be_saved_or_served(self):
        self.assertEqual(self.login({"status": "confirmed", "bot_token": "FAKE"}), 1)
        self.assertFalse(Path(self.store.session_path).exists())
        atomic_write_json(self.store.session_path, {"bot_token": "FAKE"})
        with patch.object(cli, "serve_run") as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_serve(argparse.Namespace()), 1)
            run.assert_not_called()

    def test_unowned_nonempty_state_directory_is_rejected(self):
        Path(self.store.buf_path).write_text("UNOWNED")
        self.assertEqual(self.login(dict(self.session(), status="confirmed")), 1)
        self.assertFalse(Path(self.store.session_path).exists())
        self.assertEqual(Path(self.store.buf_path).read_text(), "UNOWNED")

    def test_hook_plan_before_first_login_does_not_claim_account_ownership(self):
        worker = WorkerState(self.store.base, str(self.root / "hook-state"))
        self.assertEqual(worker.plan()["reason"], "not logged in yet")
        lock = Path(self.store.receipt_lock_path)
        self.assertTrue(lock.exists())
        self.assertEqual(lock.stat().st_size, 0)
        self.assertEqual(self.login(dict(self.session(), status="confirmed")), 0)

    def test_unknown_or_nonempty_lock_files_still_block_unowned_rebind(self):
        for index, (name, content) in enumerate((
                ("message_receipts.lock", "unknown-data"),
                ("serve.lock", "unexpected-data"), ("unknown.lock", ""))):
            with self.subTest(name=name):
                self.store = Store(str(self.root / ("unknown-" + str(index))))
                path = Path(self.store.state_dir) / name
                path.write_text(content)
                self.assertEqual(self.login(dict(self.session(), status="confirmed")), 1)
                self.assertFalse(Path(self.store.session_path).exists())
                self.assertEqual(path.read_text(), content)

    def test_status_reports_quarantine_without_exposing_raw_payload(self):
        secret = "SYNTHETIC-PRIVATE-BODY-AND-TOKEN"
        atomic_write_json(Path(self.store.quarantine_dir) / "one.json", {"payload": secret})
        Path(self.store.quarantine_status_path).write_text(secret)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.cmd_status(argparse.Namespace()), 0)
        text = output.getvalue()
        self.assertIn("接收隔离: 1 条", text)
        self.assertIn("隔离提示标记: 存在", text)
        self.assertIn("需人工检查", text)
        self.assertNotIn(secret, text)

    def test_binded_without_new_token_requires_verified_existing_session(self):
        response = {"status": "binded_redirect", "ilink_user_id": "owner-a", "ilink_bot_id": "bot-a"}
        self.assertEqual(self.login(response), 1)
        atomic_write_json(self.store.session_path, self.session())
        self.assertEqual(self.login(response), 0)
        self.assertEqual(self.login({"status": "binded_redirect"}), 1)
        Path(self.store.needs_relogin_path).write_text("expired")
        self.assertEqual(self.login(response), 1)
        self.assertTrue(Path(self.store.needs_relogin_path).exists())

    def test_active_serve_blocks_login_without_polling_and_releases_lock(self):
        atomic_write_json(self.store.qr_path, {"qrcode": "FAKE"})
        with open(self.store.lock_path, "a") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(cli, "http_json") as network, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.cmd_wait_login(argparse.Namespace()), 1)
                network.assert_not_called()
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self.assertEqual(self.login(dict(self.session(), status="confirmed")), 0)
        with open(self.store.lock_path, "a") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def test_new_cli_operations_have_unique_ids_and_distinct_subkeys(self):
        atomic_write_json(self.store.session_path, self.session())
        # This payload-identity test uses a proven current receive context.
        # The separate cutover tests cover refusal of unproven legacy tokens.
        from wechat_bridge.attachment_runtime import initialize
        initialize(self.store)
        from wechat_bridge.serve import handle_incoming
        self.assertTrue(handle_incoming(self.store, {
            "message_id": "synthetic-cli-context", "from_user_id": "owner-a",
            "message_type": 1, "context_token": "SYNTHETIC-CLI-CURRENT",
            "item_list": [{"type": 1, "text_item": {"text": "synthetic current context"}}]}, "owner-a"))
        with patch.object(cli, "send_message", return_value={"message_id": 1}) as send, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_send(self.send_args(text="first")), 0)
            self.assertEqual(cli.cmd_send(self.send_args(text="second")), 0)
        self.assertNotEqual(send.call_args_list[0].kwargs["client_key"],
                            send.call_args_list[1].kwargs["client_key"])
        attachment = self.root / "image.png"
        attachment.write_bytes(b"fake")
        with patch.object(cli, "send_message", return_value={"message_id": 1}) as caption, \
             patch.object(cli, "send_media_message", return_value={"message_id": 2}) as picture, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_send(self.send_args(image=str(attachment))), 0)
        caption_key, media_key = caption.call_args.kwargs["client_key"], picture.call_args.kwargs["client_key"]
        self.assertNotEqual(caption_key, media_key)
        self.assertEqual(caption_key.rsplit(":", 1)[0], media_key.rsplit(":", 1)[0])

    def download(self, body, **kwargs):
        path = self.root / "download.bin"
        with patch.object(media.urllib.request, "urlopen", return_value=Response(body)):
            media.download_media({"full_url": "https://cdn.invalid/a", "aes_key": KEY.decode()},
                                 dest_path=str(path), **kwargs)
        return path.read_bytes()

    def test_invalid_or_wrong_override_falls_back_to_valid_nested_key(self):
        plain = b"\xff\xd8real-aes-test"
        cipher = crypto._aes_ecb_encrypt(plain, KEY)
        for override in (b"\xff", b"wrong-key-16byte!"):
            with self.subTest(override=override):
                self.assertEqual(self.download(cipher, aes_key_override=override), plain)

    def test_bad_ciphertext_source_falls_back_to_valid_source(self):
        plain = b"\xff\xd8valid-image"
        good = crypto._aes_ecb_encrypt(plain, KEY)
        calls = []
        def fake(req, **kwargs):
            calls.append(req.full_url)
            return Response(b"invalid" if "/download?" in req.full_url else good)
        path = self.root / "fallback.jpg"
        with patch.object(media.urllib.request, "urlopen", fake):
            media.download_media({"encrypt_query_param": "FAKE", "full_url": "https://cdn.invalid/a",
                                  "aes_key": KEY.decode()}, dest_path=str(path))
        self.assertEqual(path.read_bytes(), plain)
        self.assertEqual(len(calls), 2)

    def test_plaintext_and_ciphertext_size_boundaries(self):
        with patch.object(media, "MAX_MEDIA_BYTES", 32):
            self.assertEqual(self.download(crypto._aes_ecb_encrypt(b"x" * 32, KEY)), b"x" * 32)
            for plain in (b"x" * 33, b"x" * 49):
                with self.subTest(size=len(plain)), self.assertRaises(ValueError):
                    self.download(crypto._aes_ecb_encrypt(plain, KEY))

    def test_oversized_upload_rejected_before_upload(self):
        path = self.root / "big.bin"
        path.write_bytes(b"x" * 33)
        with patch.object(media, "MAX_MEDIA_BYTES", 32), patch.object(media, "upload_media") as upload:
            with self.assertRaises(ValueError):
                media.send_media_message("https://api.invalid", "FAKE", "owner", "FAKE", str(path), 4)
            upload.assert_not_called()

    def test_growing_file_read_is_bounded(self):
        path = self.root / "grows.bin"
        path.write_bytes(b"small")
        real_fdopen = os.fdopen
        requested = []
        class GrowingFile:
            def __init__(self, fd):
                self.file = real_fdopen(fd, "rb")
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.file.close()
            def fileno(self):
                return self.file.fileno()
            def read(self, size=-1):
                requested.append(size)
                return b"x" * min(33, size) if size >= 0 else b"x" * 33
        with patch.object(media, "MAX_MEDIA_BYTES", 32), \
             patch.object(media.os, "fdopen", lambda fd, mode: GrowingFile(fd)), \
             patch.object(media, "upload_media") as upload:
            with self.assertRaises(ValueError):
                media.send_media_message("https://api.invalid", "FAKE", "owner", "FAKE", str(path), 4)
        self.assertEqual(requested, [33])
        upload.assert_not_called()

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO not supported")
    def test_fifo_is_rejected_without_waiting_for_writer(self):
        path = self.root / "fifo"
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            media.send_media_message("https://api.invalid", "FAKE", "owner", "FAKE", str(path), 4)

    def test_empty_ciphertext_and_bad_key_fail_cleanly(self):
        self.assertEqual(crypto.try_decrypt_variants(b"", KEY.decode()), (None, None))
        with self.assertRaises(ValueError):
            crypto._aes_ecb_decrypt(b"", KEY)
        for value in (None, 123, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                crypto.parse_aes_key(value)

    def test_declared_qr_dependency_generates_real_png_offline(self):
        manifest = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        self.assertIn('"qrcode[pil]"', manifest)
        qrpath = self.root / "qr.png"
        saved = []
        with patch.object(ilink, "http_json", return_value={"qrcode": "FAKE-QR", "qrcode_img_content": "https://example.invalid/qr"}):
            code, _ = ilink.fetch_qrcode(saved.append, str(qrpath))
        self.assertEqual(code, "FAKE-QR")
        self.assertTrue(qrpath.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(saved[0]["qrcode"], "FAKE-QR")


class ImageReceiveDiagnostics(unittest.TestCase):
    """Synthetic bytes only; no credentials, CDN or running service."""
    PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-image-body" * 2

    def setUp(self):
        self.PNG = self.real_image()
        self.temp = tempfile.TemporaryDirectory(prefix="wechat-image-diagnostic-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "received.jpg"
        self.logs = []
        for guard in (patch.object(media, "log", self.logs.append),
                      patch.object(serve, "log", self.logs.append)):
            guard.start()
            self.addCleanup(guard.stop)
        for name in ("socket.connect", "socket.connect_ex", "create_connection", "getaddrinfo"):
            guard = patch("socket." + name, side_effect=AssertionError("Real network forbidden"))
            guard.start()
            self.addCleanup(guard.stop)

    def download(self, body, raw_key=KEY, nested_key=None, **kwargs):
        reference = {"full_url": "https://cdn.invalid/PRIVATE-URL?secret=PRIVATE-QUERY"}
        if nested_key is not None:
            reference["aes_key"] = nested_key
        with patch.object(media.urllib.request, "urlopen", return_value=Response(body)):
            media.download_media(reference, raw_key, str(self.path), expected_type="image", **kwargs)
        return self.path.read_bytes()

    def diagnostics(self):
        return [json.loads(line.split(" ", 1)[1]) for line in self.logs
                if line.startswith("media_receive ")]

    def cbc(self, plain, key, iv):
        from Crypto.Cipher import AES
        pad = 16 - len(plain) % 16
        return AES.new(key, AES.MODE_CBC, iv=iv).encrypt(plain + bytes([pad]) * pad)

    def test_image_magic_categories_and_near_misses(self):
        cases = [(b"\xff\xd8\xffx", "JPEG"), (self.PNG, "PNG"),
                 (b"GIF87a...", "GIF"), (b"GIF89a...", "GIF"),
                 (b"RIFF\x10\x00\x00\x00WEBP...", "WEBP"),
                 (b"RIFF....WAVE", "other"), (b"\xff\xd8x", "other"),
                 (b"\x89PNG", "other"), (b"\x00" * 32, "other")]
        for value, expected in cases:
            self.assertEqual(crypto.image_magic(value), expected)

    def test_plaintext_images_need_no_key_and_may_be_unaligned(self):
        for body in (self.real_image(fmt) for fmt in ("JPEG", "PNG", "GIF", "WEBP")):
            with self.subTest(category=crypto.image_magic(body)):
                self.assertEqual(self.download(body, raw_key=None), body)
                event = self.diagnostics()[-1]
                self.assertEqual(event["strategy"], "plaintext-image")
                self.assertEqual(event["bytes"], len(body))
                self.assertEqual(event["block_aligned"], len(body) % 16 == 0)

    def test_image_requires_magic_as_well_as_padding(self):
        for plain in (b"not-an-image", b"\x00" * 24,
                      b"\x00\x00\x00\x20ftypisom", b"\xff\xd8short"):
            with self.subTest(plain_class="synthetic-negative"):
                with self.assertRaisesRegex(ValueError, "media_receive_all_sources_failed"):
                    self.download(crypto._aes_ecb_encrypt(plain, KEY))
        self.assertFalse(self.path.exists())

    def test_encrypted_image_magic_formats(self):
        for plain in (self.real_image(fmt) for fmt in ("JPEG", "PNG", "GIF", "WEBP")):
            self.assertEqual(self.download(crypto._aes_ecb_encrypt(plain, KEY)), plain)

    def test_magic_without_valid_padding_is_rejected(self):
        from Crypto.Cipher import AES
        invalid = b"\x89PNG\r\n\x1a\n" + b"x" * 7 + b"\x00"
        with self.assertRaises(ValueError):
            self.download(AES.new(KEY, AES.MODE_ECB).encrypt(invalid))
        self.assertFalse(self.path.exists())

    def test_cbc_prefixed_iv(self):
        iv = bytes(range(16))
        self.assertEqual(self.download(iv + self.cbc(self.PNG, KEY, iv)), self.PNG)
        self.assertIn("CBC-prefix-IV", self.diagnostics()[-1]["strategy"])

    def test_cbc_key_iv(self):
        self.assertEqual(self.download(self.cbc(self.PNG, KEY, KEY)), self.PNG)
        self.assertIn("CBC-key", self.diagnostics()[-1]["strategy"])

    def test_cbc_zero_iv_and_aes256_prefix_iv(self):
        self.assertEqual(self.download(self.cbc(self.PNG, KEY, b"\x00" * 16)), self.PNG)
        key32 = bytes(range(32))
        iv = b"p" * 16
        self.assertEqual(self.download(iv + self.cbc(self.PNG, key32, iv),
                                       raw_key=base64.b64encode(key32).decode()), self.PNG)
        self.assertIn("CBC-prefix-IV", self.diagnostics()[-1]["strategy"])
        self.assertEqual(self.download(self.cbc(self.PNG, key32, key32[:16]),
                                       raw_key=base64.b64encode(key32).decode()), self.PNG)
        self.assertIn("CBC-key-first16", self.diagnostics()[-1]["strategy"])

    def test_md5_original_item_string_and_raw_truncation(self):
        from Crypto.Cipher import AES
        raw = "  synthetic:原始-key-not-normalized  "
        self.assertEqual(self.download(crypto._aes_ecb_encrypt(
            self.PNG, hashlib.md5(raw.encode()).digest()), raw_key=raw), self.PNG)
        self.assertIn("item:raw-md5-ECB", self.diagnostics()[-1]["strategy"])
        for count in (16, 32):
            raw = "synthetic-key-material-with-a-long-prefix:private-suffix"
            key = raw.encode()[:count]
            self.assertEqual(self.download(crypto._aes_ecb_encrypt(self.PNG, key), raw_key=raw), self.PNG)
            self.assertIn("raw-first%d" % count, self.diagnostics()[-1]["strategy"])

    def test_wrong_or_malformed_item_key_falls_back_to_nested_raw(self):
        raw = "synthetic:nested-unparsed-key"
        cipher = crypto._aes_ecb_encrypt(self.PNG, hashlib.md5(raw.encode()).digest())
        self.assertEqual(self.download(cipher, raw_key=b"wrong-key-16byte!", nested_key=raw), self.PNG)
        self.assertIn("media:raw-md5", self.diagnostics()[-1]["strategy"])

    def test_same_plaintext_from_both_key_fields_is_not_ambiguous(self):
        cipher = crypto._aes_ecb_encrypt(self.PNG, KEY)
        self.assertEqual(self.download(cipher, raw_key=KEY,
                                       nested_key=base64.b64encode(KEY).decode()), self.PNG)

    def test_dual_source_decrypt_failure_then_success(self):
        good = crypto._aes_ecb_encrypt(self.PNG, KEY)
        with patch.object(media.urllib.request, "urlopen", side_effect=[Response(b"bad"), Response(good)]):
            media.download_media({"encrypt_query_param": "PRIVATE-PARAM", "full_url": "https://cdn.invalid/PRIVATE-URL"},
                                 KEY, self.path, expected_type="image")
        self.assertEqual(self.path.read_bytes(), self.PNG)
        self.assertEqual([(x["source"], x["stage"], x["outcome"]) for x in self.diagnostics()],
                         [("param", "decrypt", "failed"), ("full_url", "decrypt", "success")])

    def test_http_failure_has_no_previous_source_bytes_and_no_secrets(self):
        import urllib.error
        secret_key = "PRIVATE-KEY-CHARACTERS-SENTINEL"
        error = urllib.error.HTTPError("https://cdn.invalid/PRIVATE-URL?PRIVATE-QUERY", 403,
                                       "PRIVATE-BODY", None, None)
        with patch.object(media.urllib.request, "urlopen", side_effect=[Response(b"bad"), error]):
            with self.assertRaises(ValueError) as caught:
                media.download_media({"encrypt_query_param": "PRIVATE-PARAM", "full_url": "https://cdn.invalid/PRIVATE-URL",
                                      "aes_key": secret_key}, KEY, self.path, expected_type="image")
        events = self.diagnostics()
        self.assertEqual(events[0]["bytes"], 3)
        self.assertEqual(events[1]["stage"], "http")
        self.assertIsNone(events[1]["bytes"])
        self.assertIsNone(events[1]["block_aligned"])
        self.assertEqual(events[1]["attempted"], [])
        self.assertEqual(events[1]["http_status"], 403)
        logged = "\n".join(self.logs) + str(caught.exception)
        for secret in (secret_key, KEY.decode(), "PRIVATE-URL", "PRIVATE-QUERY", "PRIVATE-PARAM", "PRIVATE-BODY"):
            self.assertNotIn(secret, logged)
        self.assertEqual(events[1]["keys"]["media.aes_key"]["length"], len(secret_key))

    def test_plain_and_encrypted_size_boundaries_preserve_old_file(self):
        self.path.write_bytes(b"previous-file")
        exact = self.real_image()
        with patch.object(media, "MAX_MEDIA_BYTES", len(exact)):
            iv = bytes(range(16))
            for body in (exact, crypto._aes_ecb_encrypt(exact, KEY),
                         iv + self.cbc(exact, KEY, iv)):
                self.assertEqual(self.download(body), exact)
            for body in (exact + b"x", crypto._aes_ecb_encrypt(exact + b"x", KEY),
                         iv + self.cbc(exact + b"x", KEY, iv), b"x" * 80):
                with self.assertRaises(ValueError):
                    self.download(body)
                self.assertEqual(self.path.read_bytes(), exact)
        self.assertEqual(list(self.root.glob(".media-*")), [])

    def test_atomic_replace_failure_preserves_old_file_and_cleans_temp(self):
        self.path.write_bytes(b"previous-file")
        with patch.object(media.os, "replace", side_effect=OSError("synthetic replace failure")):
            with self.assertRaises(OSError):
                self.download(self.PNG)
        self.assertEqual(self.path.read_bytes(), b"previous-file")
        self.assertEqual(list(self.root.glob(".media-*")), [])

    def test_field_tree_is_bounded_and_never_includes_values_or_unsafe_names(self):
        item = {"aeskey": "PRIVATE-KEY", "media": {"aes_key": "PRIVATE-NESTED", "full_url": "PRIVATE-URL"},
                "PRIVATE-BODY": "PRIVATE-BODY", "https://PRIVATE-URL\n": "PRIVATE-BODY"}
        for _ in range(12):
            item = {"media": item}
        media.log_image_item_fields(item)
        tree = json.loads(self.logs[-1].split(" ", 1)[1])
        self.assertTrue(tree["truncated"])
        self.assertLessEqual(len(tree["fields"]), 64)
        self.logs.clear()
        media.log_image_item_fields({"aeskey": "PRIVATE-KEY", "media": {"aes_key": "PRIVATE-NESTED"},
                                     "full_url": "PRIVATE-URL", "https://PRIVATE-BODY\n": "PRIVATE-BODY"})
        self.assertEqual(len(self.logs), 1)
        for secret in ("PRIVATE-KEY", "PRIVATE-NESTED", "PRIVATE-URL", "PRIVATE-BODY"):
            self.assertNotIn(secret, self.logs[0])
        self.assertNotIn("\n", self.logs[0])
        media.log_image_item_fields({str(n): {"aeskey": "PRIVATE"} for n in range(100)})
        self.assertLessEqual(len(json.loads(self.logs[-1].split(" ", 1)[1])["fields"]), 64)

    def test_new_identifier_field_names_are_visible_but_values_are_not(self):
        media.log_image_item_fields({"aeskey": "SensitiveKeyName", "SensitiveKeyName": "private",
                                     "cdn_image_media": {"encryption_key_blob": "PRIVATE-BLOB"}})
        logged = self.logs[-1]
        self.assertIn('"cdn_image_media"', logged)
        self.assertIn('"encryption_key_blob"', logged)
        self.assertNotIn("PRIVATE-BLOB", logged)
        self.assertNotIn("SensitiveKeyName", logged)

    def test_receiver_keeps_raw_item_key_and_logs_one_field_tree(self):
        raw = "synthetic:original-item-key"
        cipher = crypto._aes_ecb_encrypt(self.PNG, hashlib.md5(raw.encode()).digest())
        store = Store(str(self.root / "store"))
        msg = {"message_id": "synthetic-image", "message_type": 1, "from_user_id": "owner",
               "context_token": "PRIVATE-CONTEXT", "item_list": [{"type": ilink.ITEM_IMAGE,
               "image_item": {"aeskey": raw, "media": {"full_url": "https://cdn.invalid/PRIVATE-URL"}}}]}
        with patch.object(media.urllib.request, "urlopen", return_value=Response(cipher)):
            self.assertTrue(serve.handle_incoming(store, msg, "owner"))
        inbox = load_json(Path(store.inbox_dir) / "synthetic-image.json")
        self.assertEqual(Path(inbox["media_paths"][0]).read_bytes(), self.PNG)
        self.assertEqual(len([x for x in self.logs if x.startswith("image_item_fields ")]), 1)
        self.assertNotIn(raw, "\n".join(self.logs))
        self.assertNotIn("PRIVATE-CONTEXT", "\n".join(self.logs))

    @staticmethod
    def real_image(fmt="PNG", color="red"):
        from PIL import Image
        stream = io.BytesIO()
        Image.new("RGB", (2, 2), color).save(stream, format=fmt)
        return stream.getvalue()

    def test_image_magic_in_cbc_iv_does_not_save_ciphertext_as_plain(self):
        plain = self.real_image()
        for iv in (b"\x89PNG\r\n\x1a\n" + b"iv-bytes",
                   b"\xff\xd8\xff" + b"Q" * 13):
            cipher = iv + self.cbc(plain, KEY, iv)
            self.assertNotEqual(crypto.image_magic(cipher), "other")
            self.assertEqual(self.download(cipher), plain)
            self.assertIn("CBC-prefix-IV", self.diagnostics()[-1]["strategy"])

    def test_cbc_wrong_iv_header_collision_selects_valid_image(self):
        for fmt, key in (("PNG", b"\x00" * 8 + b"Q" * 8),
                         ("JPEG", b"\x00" * 3 + b"Q" * 13)):
            plain = self.real_image(fmt)
            self.assertEqual(self.download(self.cbc(plain, key, key), raw_key=key), plain)
            self.assertIn("CBC-key", self.diagnostics()[-1]["strategy"])

    def test_ecb_images_are_not_rejected_by_wrong_cbc_padding_collision(self):
        from functools import lru_cache
        from wechat_bridge.image_validation import validate_image
        plain = self.real_image()
        # This loop tests 1024 cryptographic identities. Revalidate each distinct
        # plaintext once; each real validation still has the production bounds.
        validator = lru_cache(maxsize=64)(validate_image)
        for index in range(1024):
            key = hashlib.sha256(("synthetic-ecb-%d" % index).encode()).digest()[:16]
            out, strategy = crypto.try_decrypt_variants(
                crypto._aes_ecb_encrypt(plain, key), key, expected_type="image", validator=validator)
            self.assertEqual(out, plain, (index, strategy))

    def test_ambiguous_decryption_cannot_fall_back_to_plain_or_replace_old_file(self):
        self.path.write_bytes(b"previous-file")
        with patch.object(crypto, "try_decrypt_variants", return_value=(None, "ambiguous-image")):
            with self.assertRaises(ValueError):
                self.download(self.PNG)
        self.assertEqual(self.path.read_bytes(), b"previous-file")
        self.assertEqual(self.diagnostics()[-1]["error"], "decrypt_ambiguous")
        self.assertEqual(list(self.root.glob(".media-*")), [])

    def test_conflicting_key_sources_cannot_choose_arbitrary_plaintext(self):
        with patch.object(crypto, "try_decrypt_variants", side_effect=[
                (self.real_image(color="red"), "candidate-a"),
                (self.real_image(color="blue"), "candidate-b")]):
            with self.assertRaises(ValueError):
                self.download(b"x" * 32, nested_key=b"other-key-value!")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.diagnostics()[-1]["error"], "decrypt_ambiguous")

    def test_cross_key_collision_uses_only_structure_valid_candidate(self):
        plain = self.real_image()
        with patch.object(crypto, "try_decrypt_variants", side_effect=[
                (b"\x89PNG\r\n\x1a\ngarbage", "synthetic-invalid-container"),
                (plain, "synthetic-valid-container")]):
            self.assertEqual(self.download(b"x" * 32, nested_key=b"other-key-value!"), plain)

    def test_real_key_names_remain_hidden_after_traversal_budget_is_exhausted(self):
        for secret in ("SensitiveKeyName", "abcdef0123456789abcdef0123456789"):
            item = {secret: None}
            item.update({"metadata_%d" % index: 0 for index in range(70)})
            item["aeskey"] = secret
            media.log_image_item_fields(item)
            self.assertNotIn(secret, self.logs[-1])
            self.assertTrue(json.loads(self.logs[-1].split(" ", 1)[1])["truncated"])

    def test_encoded_key_field_names_are_hidden_but_descriptive_names_remain(self):
        key_hex = "abcdef0123456789abcdef0123456789"
        encoded = base64.b64encode(bytes.fromhex(key_hex)).decode().rstrip("=")
        media.log_image_item_fields({key_hex: None, encoded: None,
            "aeskey": base64.b64encode(key_hex.encode()).decode(),
            "cdn_image_media": {"encryption_key_blob": "synthetic-value"}})
        self.assertNotIn(key_hex, self.logs[-1])
        self.assertNotIn(encoded, self.logs[-1])
        self.assertIn('"cdn_image_media"', self.logs[-1])
        self.assertIn('"encryption_key_blob"', self.logs[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
