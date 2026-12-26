"""Real public context and Muse adapter on temporary synthetic bridge state."""
import hashlib
import importlib.util
import importlib
import json
import os
from pathlib import Path
import sys
import subprocess
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
try:
    context_runtime = importlib.import_module("wechat_bridge.context_runtime")
except ModuleNotFoundError as error:
    if error.name != "wechat_bridge.context_runtime":
        raise
    context_runtime = cloud_context = None

if context_runtime is not None:
    from wechat_bridge import cloud_context, ilink
    import test_attachment_runtime as public_fixture

SPEC = importlib.util.spec_from_file_location("muse_context_runtime_adapter", ROOT / "hooks/muse-worker.py")
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)


@unittest.skipUnless(context_runtime is not None, "requires the paired public context implementation")
class MuseContextRuntimeTests(unittest.TestCase):
    def setUp(self):
        flags = patch.dict(os.environ, {"WECHAT_RECENT_CONTEXT": "1", "WECHAT_CLOUD_CONTEXT": "0"})
        flags.start()
        self.addCleanup(flags.stop)
        self.f = public_fixture.RuntimeTests(methodName="runTest")
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.state_dir = self.f.home / "muse-adapter-state"
        self.counter = 0

    def call(self, request, binding=None):
        return adapter.handle_request(request, str(self.f.base), str(self.state_dir),
            state_factory=lambda base, state: self.f.worker, cloud_binding=binding)

    def begin(self, text="SYNTHETIC original question", binding=None):
        self.counter += 1
        self.f.receive(self.f.message("muse-context-%03d" % self.counter, text=text))
        self.f.now = time.time()
        lease = self.f.worker.plan()["payload"]["lease"]
        result = self.call({"action": "begin", "lease": lease}, binding)
        self.assertTrue(result["ok"], result)
        return result

    def delta(self, batch):
        return {"schema_version": 1, "handle": batch["handle"], "revision": batch["revision"],
            "source_message_ids": [m["message_id"] for m in batch["messages"]],
            "topic": "SYNTHETIC topic", "intent": "continue", "bot_action": "queued response",
            "open_loop": "awaiting evidence", "historical_refs": []}

    def reply(self, batch, delta=None):
        return self.call({"action": "reply", "handle": batch["handle"], "revision": batch["revision"],
            "text": "SYNTHETIC original reply", "memory_delta_v1": self.delta(batch) if delta is None else delta})

    def test_actual_receive_queue_commit_next_begin_and_exact_quote(self):
        first = self.begin()
        self.assertTrue(self.reply(first)["ok"])
        second = self.begin("SYNTHETIC continue the same case")
        recent = second["context"]["recent_context_v1"]
        self.assertEqual(len(recent["entries"]), 1)
        entry = recent["entries"][0]
        self.assertEqual(entry["topic"], "SYNTHETIC topic")
        self.assertGreater(entry["quote_count"], 0)
        self.assertNotIn("quotes", entry)
        self.assertNotIn("SYNTHETIC original question", json.dumps(second))
        quoted = self.call({"action": "context_quote", "handle": second["handle"],
            "revision": second["revision"], "entry_id": entry["id"], "quote_index": 0})
        self.assertEqual(quoted["result"]["status"], "ok", quoted)
        self.assertEqual(quoted["result"]["quote"]["text"], "SYNTHETIC original question")
        self.assertTrue(self.reply(second)["ok"])

    def test_real_bad_summary_and_commit_failure_preserve_business(self):
        for index, fail in enumerate((False, True)):
            batch = self.begin("SYNTHETIC failure isolation %d" % index)
            if fail:
                with patch.object(self.f.worker, "context_commit", side_effect=OSError("private write error")):
                    result = self.reply(batch)
            else:
                result = self.reply(batch, delta={"schema_version": 999})
            self.assertTrue(result["ok"], result)
            phase = json.loads((self.state_dir / "muse-adapter" / (batch["handle"] + ".json")).read_text())
            self.assertEqual(phase["phase"], "queued")
            self.assertEqual(self.reply(batch)["error"], "session_closed")
        self.assertFalse((self.f.base / "state/continuity/recent.json").exists())

    def test_real_attachment_terminal_creates_recent_entry(self):
        attachment_id = self.f.file(mid="attachment-source")
        batch = self.begin("SYNTHETIC return this original file")
        result = self.call({"action": "attachment", "handle": batch["handle"],
            "revision": batch["revision"], "request": {"schema_version": 1, "action": "reply",
                "arguments": {"attachment_ids": [attachment_id], "caption": "SYNTHETIC file"}},
            "memory_delta_v1": self.delta(batch)})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["result"]["queued"])
        next_batch = self.begin("SYNTHETIC continue the file request")
        entry = next_batch["context"]["recent_context_v1"]["entries"][0]
        self.assertEqual(entry["admission"]["kind"], "attachment")
        self.assertEqual(entry["admission"]["group_id"], result["result"]["group_id"])

    def attachment(self, batch, action, arguments, delta=None):
        request = {"action": "attachment", "handle": batch["handle"], "revision": batch["revision"],
                   "request": {"schema_version": 1, "action": action, "arguments": arguments}}
        if delta is not None:
            request["memory_delta_v1"] = delta
        response = self.call(request)
        self.assertTrue(response["ok"], response)
        return response["result"]

    def check_original(self, batch, aid, original):
        result = self.attachment(batch, "get", {"attachment_id": aid})
        meta, material = result["attachment"], result["material"]
        self.assertEqual(meta["status"], "ready")
        self.assertEqual(meta["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(Path(material["path"]).read_bytes(), original)
        self.attachment(batch, "release", {"hold_id": material["hold_id"]})
        return meta

    @patch.dict(os.environ, {"WECHAT_REFERENCE_V2": "1"})
    def test_unavailable_format_evidence_is_per_item_and_not_a_v2_photo(self):
        # Equal lengths, misleading extensions and opaque markers. No actual HEIC/AVIF decode.
        samples = [
            ("image", b"A" * 15, None, None),
            ("image", b"\x00\x00\x00\x0fftypheicABC", None, "HEIC"),
            ("file", b"\x00\x00\x00\x0fftypavifABC", "sample.txt", "AVIF"),
            ("file", b"B" * 15, "sample.heic", None),
            ("file", b"\x00\x00\x00\x0fftypzzzzABC", "sample.avif", "MP4"),
        ]
        self.f.receive(self.f.message("mixed-media", text="核对这组附件",
                                      attachments=[sample[:3] for sample in samples]))
        self.f.now = time.time()
        batch = self.call({"action": "begin", "lease": self.f.worker.plan()["payload"]["lease"]})
        self.assertTrue(batch["ok"], batch)
        message, = batch["messages"]
        refs = message["attachment_refs"]
        self.assertEqual(len(refs), len(samples))
        listing = self.attachment(batch, "query", {})
        by_id = {row["attachment_id"]: row for row in listing["items"]}
        for ref, (kind, original, _, detected) in zip(refs, samples):
            aid = ref["attachment_id"]
            self.assertEqual(set(ref), {"attachment_id", "item_index", "kind", "status"})
            meta = self.check_original(batch, aid, original)
            self.assertEqual(meta, by_id[aid])
            self.assertEqual((meta["kind"], meta["size"], meta["preview_state"],
                              meta["decryption_state"], meta["detected_type"]),
                             (kind, 15, "unavailable", "protocol_decoded", detected))

        v2 = message["reference_context_v2"]
        result = self.attachment(batch, "reference_v2", {
            "text_message_id": message["message_id"], "snapshot_id": v2["snapshot_id"],
            "ordinals": [1, 2, 3, 4, 5]})
        self.assertEqual(result["materials"], [])
        self.assertEqual([row["attachment_id"] for row in result["unavailable"]],
                         [ref["attachment_id"] for ref in refs])
        context = result["reference_context_v2"]
        for row in result["unavailable"] + context["slots"] + [context["latest_candidate"]]:
            self.assertEqual(row["photo_state"], "unverified")
            self.assertFalse({"preview_state", "detected_type", "decryption_state"} & row.keys())

    def test_opaque_image_return_keeps_one_download_warning_and_both_originals(self):
        from wechat_bridge.attachment_caution import DOWNLOAD_CAUTION

        originals = [b"\x00\x00\x00\x0fftypheicABC", b"A" * 15]
        row = self.f.receive(self.f.message(attachments=[
            ("image", originals[0], None), ("file", originals[1], "SYNTHETIC.xlsm")]))
        ids = [ref["attachment_id"] for ref in row["attachment_refs"]]
        batch = self.begin("把这两件按文件发回")
        messages, uploads = self.f.send_spy()
        result = self.attachment(batch, "reply", {"attachment_ids": ids})
        self.assertTrue(result["queued"])
        self.assertFalse(result["delivery_confirmed"])
        self.f.flush()
        self.assertEqual(uploads, originals)
        items = [m["item_list"][0] for m in messages]
        self.assertEqual([item["type"] for item in items], [ilink.ITEM_TEXT, ilink.ITEM_FILE, ilink.ITEM_FILE])
        caption = items[0]["text_item"]["text"]
        self.assertEqual(caption.count(DOWNLOAD_CAUTION), 1)
        self.assertEqual(caption.count("来源完整性未核实"), 1)

    @patch.dict(os.environ, {"WECHAT_REFERENCE_V2": "0"})
    def test_legacy_material_marker_does_not_supply_decryption_evidence(self):
        original = b"\x00\x00\x00\x0fftypheicABC"
        self.f.receive(self.f.message("old-image", attachments=[("image", original, None)]))
        batch = self.begin("刚才那张图")
        message = next(m for m in batch["messages"] if m["message_id"] != "old-image")
        result = self.attachment(batch, "reference", {
            "text_message_id": message["message_id"],
            "snapshot_id": message["reference_context"]["snapshot_id"], "ordinals": [1]})
        item, = result["materials"]
        self.assertEqual((item["preview_state"], item["detected_type"]), ("unavailable", "HEIC"))
        self.assertNotIn("decryption_state", item)
        self.assertNotIn("photo_state", item)
        self.attachment(batch, "release", {"hold_id": item["hold_id"]})

    def test_readable_image_reply_passes_only_one_id_to_public_sender(self):
        original = public_fixture.png("blue")
        row = self.f.receive(self.f.message(attachments=[("image", original, None)]))
        aid = row["attachment_refs"][0]["attachment_id"]
        batch = self.begin("只回发这张图")
        self.assertEqual(self.check_original(batch, aid, original)["preview_state"], "readable")
        # Count adapter submissions here. Physical send count belongs to the paired core suite.
        with patch.object(self.f.worker, "attachment_call", wraps=self.f.worker.attachment_call) as submit:
            result = self.attachment(batch, "reply", {"attachment_ids": [aid]})
        self.assertTrue(result["queued"])
        self.assertFalse(result["delivery_confirmed"])
        submit.assert_called_once()
        self.assertEqual(submit.call_args[0][2]["arguments"], {"attachment_ids": [aid]})

    def test_png_as_file_save_return_then_followup_has_two_distinct_sources(self):
        original = public_fixture.png("green")
        aid = self.f.file("SYNTHETIC.png", original, mid="png-file")
        save = self.begin("保存这个文件")
        self.assertEqual(self.check_original(save, aid, original)["kind"], "file")
        saved = dict(self.delta(save), intent="保存文件", bot_action="已核实文件保存", open_loop="")
        self.assertTrue(self.reply(save, saved)["ok"])
        messages, uploads = self.f.send_spy()
        self.f.flush()
        count = len(messages)
        send = self.begin("把这个文件原样发回")
        previous, = send["context"]["recent_context_v1"]["entries"]
        # Select the actual attachment via the current authorized catalog, never by summary.
        items = self.attachment(send, "query", {"filters": {"name_contains": "SYNTHETIC.png"}})["items"]
        selected, = items
        self.assertEqual(selected["attachment_id"], aid)
        delta = dict(self.delta(send), intent="回发文件", bot_action="提交回发请求",
                     open_loop="送达待核", historical_refs=[previous["id"]])
        result = self.attachment(send, "reply", {"attachment_ids": [selected["attachment_id"]]}, delta)
        self.assertTrue(result["queued"])
        self.assertFalse(result["delivery_confirmed"])
        self.assertEqual(uploads, [])
        self.f.flush()
        self.assertEqual(uploads, [original])
        self.assertEqual([m["item_list"][0]["type"] for m in messages[count:]], [ilink.ITEM_FILE])

        followup = self.begin("刚才对这个文件做了哪两件事？")
        entries = followup["context"]["recent_context_v1"]["entries"]
        self.assertEqual(len(entries), 2)
        by_kind = {entry["admission"]["kind"]: entry for entry in entries}
        self.assertEqual(by_kind["reply"], previous)
        self.assertEqual(previous["bot_action"], saved["bot_action"])
        returned = by_kind["attachment"]
        self.assertEqual(returned["bot_action"], delta["bot_action"])
        self.assertEqual([s["message_id"] for s in returned["sources"]], delta["source_message_ids"])
        self.assertEqual(returned["historical_refs"],
                         [{"entry_id": previous["id"], "expires_at": previous["expires_at"]}])
        group_id = returned["admission"]["group_id"]
        self.assertEqual(group_id, result["group_id"])
        status = self.attachment(followup, "status", {"group_id": group_id})["group"]
        self.assertEqual(status["accepted_attachment_ids"], [aid])
        self.assertNotIn("delivery_confirmed", status)
        self.f.flush()
        self.assertEqual(uploads, [original])

    def test_invalid_image_returns_stored_bytes_as_file_without_synthetic_memory(self):
        original = b"\x89PNG\r\n\x1a\nBROKEN!"
        row = self.f.receive(self.f.message(attachments=[("image", original, None)]))
        aid = row["attachment_refs"][0]["attachment_id"]
        batch = self.begin("按文件发回")
        meta = self.check_original(batch, aid, original)
        self.assertEqual(meta["preview_state"], "invalid")
        self.assertEqual(meta["decryption_state"], "protocol_decoded")
        result = self.attachment(batch, "reply", {"attachment_ids": [aid]})
        self.assertFalse(result["delivery_confirmed"])
        messages, uploads = self.f.send_spy()
        self.f.flush()
        self.assertEqual(uploads, [original])
        self.assertEqual([m["item_list"][0]["type"] for m in messages],
                         [ilink.ITEM_TEXT, ilink.ITEM_FILE])
        self.assertIn("校验未通过，原因未明", messages[0]["item_list"][0]["text_item"]["text"])
        later = self.begin("有上次的记录吗？")
        self.assertFalse(later["context"]["recent_context_v1"]["entries"])

    def test_unseen_history_cannot_be_attached_to_a_new_return(self):
        aid = self.f.file(mid="synthetic-unrelated")
        save = self.begin("保存文件")
        self.assertTrue(self.reply(save)["ok"])
        send = self.begin("发回文件")
        visible = send["context"]["recent_context_v1"]["entries"]
        delta = dict(self.delta(send), historical_refs=["0" * 64])
        result = self.attachment(send, "reply", {"attachment_ids": [aid]}, delta)
        self.assertTrue(result["queued"])
        later = self.begin("刚才发生了什么？")
        self.assertEqual(later["context"]["recent_context_v1"]["entries"], visible)

    def source_projection(self, revision):
        return {"source_revision": revision, "source_updated_at": self.f.now,
            "source_ref": "synthetic://wbridge/case/%d" % revision, "fact_status": "confirmed",
            "title": "SYNTHETIC case", "facts": "local test only", "change": "revision %d" % revision,
            "next_step": "next begin reads this revision", "open_loop": ""}

    def test_real_attachment_continue_records_its_own_terminal_memory(self):
        attachment_id = self.f.file(mid="continue-attachment-source")
        batch = self.begin("SYNTHETIC send the original group")
        last_id = batch["messages"][-1]["message_id"]
        record = json.loads((self.f.base / "inbox" / (last_id + ".json")).read_text())
        ledger = public_fixture.runtime.ledger(self.f.worker.store)
        ledger.reserve_units(self.f.scope, record["context_token"],
            ["synthetic-prior:%d" % index for index in range(8)])
        first = self.call({"action": "attachment", "handle": batch["handle"],
            "revision": batch["revision"], "request": {"schema_version": 1, "action": "reply",
                "arguments": {"attachment_ids": [attachment_id], "caption": "SYNTHETIC caption"}},
            "memory_delta_v1": self.delta(batch)})
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["result"]["status"]["state"], "awaiting_continue")
        followup = self.begin("继续")
        continued = self.call({"action": "attachment", "handle": followup["handle"],
            "revision": followup["revision"], "request": {"schema_version": 1, "action": "continue",
                "arguments": {"group_id": first["result"]["group_id"]}},
            "memory_delta_v1": self.delta(followup)})
        self.assertTrue(continued["ok"], continued)
        self.assertNotEqual(continued["result"]["job_id"], first["result"]["job_id"])
        next_batch = self.begin("SYNTHETIC after continuation")
        entries = next_batch["context"]["recent_context_v1"]["entries"]
        self.assertEqual([row["admission"]["kind"] for row in entries], ["attachment", "attachment"])

    def test_independent_synthetic_publisher_begin_and_maintenance_share_binding(self):
        with patch.dict(os.environ, {"WECHAT_CLOUD_CONTEXT": "1"}):
            fixed = adapter.SYNTHETIC_CLOUD_BINDING
            binding = cloud_context.CloudBinding(**fixed)
            # This source-agent publication is an independent workflow step.
            published = cloud_context.publish(self.f.store, binding, binding.publisher_id,
                self.source_projection(1), None, self.f.now, enabled=True)
            self.assertEqual(published["status"], "published", published)
            batch = self.begin(binding=fixed)
            cloud = batch["context"]["cloud_context_v1"]
            self.assertEqual(cloud["projection"]["source_revision"], 1, cloud)
            self.assertEqual(cloud["projection"]["source_id"], fixed["source_id"])
            self.assertTrue(self.reply(batch)["ok"])
            published = cloud_context.publish(self.f.store, binding, binding.publisher_id,
                self.source_projection(2), 1, self.f.now, enabled=True)
            self.assertEqual(published["status"], "published", published)
            maintained = context_runtime.recent_context_maintain(str(self.f.base),
                clock=lambda: self.f.now, cloud_binding=binding)
            self.assertIn("cloud", maintained)
            batch = self.begin(binding=fixed)
            cloud = batch["context"]["cloud_context_v1"]
            self.assertEqual(cloud["projection"]["source_revision"], 2, cloud)
            self.assertLessEqual(len(json.dumps(batch["context"], ensure_ascii=False,
                separators=(",", ":")).encode("utf-8")), 16 << 10)

    def test_independent_disable_returns_to_original_current_batch_path(self):
        batch = self.begin()
        self.assertTrue(self.reply(batch)["ok"])
        before = (self.f.base / "state/continuity/recent.json").read_bytes()
        with patch.dict(os.environ, {"WECHAT_RECENT_CONTEXT": "0", "WECHAT_CLOUD_CONTEXT": "0"}):
            batch = self.begin()
            self.assertNotIn("context", batch)
            self.assertTrue(self.reply(batch)["ok"])
        self.assertEqual(before, (self.f.base / "state/continuity/recent.json").read_bytes())

    def test_actual_hook_program_applies_source_without_waking_a_model(self):
        binding = cloud_context.CloudBinding(**adapter.SYNTHETIC_CLOUD_BINDING)
        published = cloud_context.publish(self.f.store, binding, binding.publisher_id,
            self.source_projection(1), None, self.f.now, enabled=True)
        self.assertEqual(published["status"], "published")
        # Hold a healthy serve-shaped sleeper so unrelated serve-down notices
        # cannot be mistaken for a model wake caused by source maintenance.
        sleeper = self.f.home / "bin/wechat-bridge"
        sleeper.parent.mkdir()
        sleeper.write_text("import time\ntime.sleep(30)\n")
        child = subprocess.Popen([sys.executable, str(sleeper), "serve"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def stop():
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)
        self.addCleanup(stop)
        Path(self.f.store.pid_path).write_text(str(child.pid))
        Path(self.f.store.flusher_hb_path).write_text(str(time.time()))
        env = dict(os.environ, HOME=str(self.f.home), PYTHONPATH=str(ROOT),
            PYTHONDONTWRITEBYTECODE="1", WECHAT_BRIDGE_PYTHON=sys.executable,
            WECHAT_BRIDGE_DIR=str(self.f.base), WECHAT_HOOK_STATE_DIR=str(self.state_dir),
            WECHAT_CLOUD_CONTEXT="1", HATCH_HOOK_RUNTIME=str(ROOT / "tests/fixtures/hook_runtime.sh"),
            WECHAT_BRIDGE_EXECUTABLE=str(self.f.home / "absent-synthetic-serve"))
        result = subprocess.run(["bash", str(ROOT / "hooks/wechat-inbox-watch.sh")],
            env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["decision"], "silent", result.stdout)
        self.assertNotIn('"stage": "wake_called"', result.stderr)
        cloud = cloud_context.read(self.f.store, self.f.scope, time.time(), enabled=True, binding=binding)
        self.assertEqual(cloud["projection"]["source_revision"], 1, cloud)


if __name__ == "__main__":
    unittest.main()
