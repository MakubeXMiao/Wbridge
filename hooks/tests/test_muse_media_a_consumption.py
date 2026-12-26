"""Media A prompt consumption at the existing synthetic adapter boundary.

These fixtures replace the public attachment call. They prove projection and
fencing compatibility, not model wording, object acquisition, CDN or phone receipt.
"""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = runpy.run_path(str(ROOT / "hooks/tests/test_muse_worker.py"),
                         run_name="media_a_fixture_helpers")
adapter = FIXTURES["adapter"]
PREVIEWS = ("readable", "invalid", "resource_limited", "unavailable")


class MediaAConsumptionTests(unittest.TestCase):
    def fixture(self, v2=False):
        # Reuse helper setup without inheriting and rerunning all adapter tests.
        case = FIXTURES["AttachmentAdapterTests"]("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        if v2:
            case.install_reference_v2()
        else:
            case.install_wire()
        return case

    @staticmethod
    def response(case, action, result):
        case.response = {"schema_version": 1, "action": action, "ok": True,
                         "result": result, "error": None}

    def assert_no_new_evidence_fields(self, value):
        for name in ("warning", "image_assessment", "source_length_verified", "model_read"):
            self.assertNotIn(name, value)

    def test_get_preserves_ready_original_for_four_previews_without_upgrading_evidence(self):
        for preview in PREVIEWS:
            with self.subTest(preview=preview):
                case = self.fixture()
                _, batch = case.begin()
                metadata = dict(case.metadata(), preview_state=preview,
                                decryption_state="protocol_decoded")
                if preview == "unavailable":
                    metadata.update(original_name="synthetic.heic", detected_type="HEIC")
                material = case.material()
                self.response(case, "get", {"attachment": metadata, "material": material})
                result = case.call(case.request(batch, "get", attachment_id="att-1"))
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["result"], {"attachment": metadata, "material": material})
                self.assertEqual(result["result"]["attachment"]["decryption_state"], "protocol_decoded")
                self.assertEqual(result["result"]["attachment"]["size"], 3)
                self.assertEqual(result["result"]["attachment"]["sha256"], "a" * 64)
                self.assertNotIn("photo_state", result["result"]["attachment"])
                for item in result["result"].values():
                    self.assert_no_new_evidence_fields(item)
                self.assertEqual(case.session(batch["handle"])["phase"], "active")

    def test_legacy_reference_preserves_four_previews_without_inventing_missing_fields(self):
        for preview in PREVIEWS:
            with self.subTest(preview=preview):
                case = self.fixture()
                _, batch = case.begin()
                material = dict(case.material(True), preview_state=preview)
                raw = {"reference_context": case.context, "materials": [material],
                       "unavailable": [], "complete": True}
                self.response(case, "reference", raw)
                result = case.call(case.request(batch, "reference", text_message_id="a",
                                                snapshot_id="snapshot-original"))
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["result"], raw)
                self.assertNotIn("decryption_state", result["result"]["materials"][0])
                self.assertNotIn("photo_state", result["result"]["materials"][0])
                self.assert_no_new_evidence_fields(result["result"]["materials"][0])

    def test_legacy_reference_missing_slot_does_not_produce_a_material(self):
        case = self.fixture()
        case.context["slots"][0]["status"] = "missing"
        _, batch = case.begin()
        raw = {"reference_context": case.context, "materials": [],
               "unavailable": [{"ordinal": 1, "attachment_id": "att-1", "status": "missing"}],
               "complete": False}
        self.response(case, "reference", raw)
        result = case.call(case.request(batch, "reference", text_message_id="a",
                                        snapshot_id="snapshot-original"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"], raw)
        self.assertFalse(result["result"]["materials"])

    def test_get_business_failure_does_not_return_material_or_a_success_claim(self):
        case = self.fixture()
        _, batch = case.begin()
        case.response = case.error_envelope("get", "attachment_unavailable")
        result = case.call(case.request(batch, "get", attachment_id="att-1"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "attachment_unavailable")
        self.assertNotIn("result", result)
        self.assertNotIn("material", result)

    def test_v2_observation_empty_selection_is_not_material_acquisition(self):
        case = self.fixture(v2=True)
        _, batch = case.begin()
        context = case.v2_messages["a"]
        raw = {"reference_context_v2": context, "materials": [],
               "unavailable": [], "complete": True}
        self.response(case, "reference_v2", raw)
        result = case.call(case.request(batch, "reference_v2", text_message_id="a",
                                        snapshot_id="mixed-snapshot"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"], raw)
        self.assertFalse(result["result"]["materials"])
        for slot in context["slots"] + [context["latest_candidate"]]:
            self.assertNotIn("preview_state", slot)
            self.assertNotIn("decryption_state", slot)
        self.assertEqual(case.session(batch["handle"])["phase"], "active")

    def test_v2_explicit_selection_separates_current_access_from_historical_photo(self):
        case = self.fixture(v2=True)
        case.v2_messages["a"]["slots"][0]["photo_state"] = "unverified"
        _, batch = case.begin()
        raw = {"reference_context_v2": case.v2_messages["a"],
               "materials": [case.material(True, 2, "v2-att-2")],
               "unavailable": [{"ordinal": 1, "attachment_id": "v2-att-1", "status": "ready",
                                "photo_state": "unverified"}], "complete": False}
        self.response(case, "reference_v2", raw)
        request = case.request(batch, "reference_v2", text_message_id="a",
                               snapshot_id="mixed-snapshot", ordinals=[1, 2])
        result = case.call(request)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"], raw)
        self.assertEqual([item["ordinal"] for item in result["result"]["materials"]], [2])
        self.assertNotIn("decryption_state", result["result"]["materials"][0])
        self.assert_no_new_evidence_fields(result["result"]["materials"][0])

        missing = deepcopy(raw)
        missing["reference_context_v2"]["slots"][1]["status"] = "missing"
        missing["materials"] = []
        missing["unavailable"].append({"ordinal": 2, "attachment_id": "v2-att-2", "status": "missing",
                                       "photo_state": "confirmed_photo"})
        self.response(case, "reference_v2", missing)
        result = case.call(request)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"], missing)
        self.assertFalse(result["result"]["materials"])
        self.assertEqual(result["result"]["unavailable"][1]["photo_state"], "confirmed_photo")

    def test_v2_slot_and_latest_reject_invented_preview_or_decryption_fields(self):
        for location in ("slot", "latest"):
            for key in ("preview_state", "decryption_state", "detected_type"):
                with self.subTest(location=location, key=key):
                    case = self.fixture(v2=True)
                    context = case.v2_messages["a"]
                    item = context["slots"][0] if location == "slot" else context["latest_candidate"]
                    item[key] = {"preview_state": "readable", "decryption_state": "content_verified",
                                 "detected_type": "HEIC"}[key]
                    case.incoming("a")
                    event = case.state.plan()["payload"]
                    result = case.call({"action": "begin", "lease": event["lease"]})
                    self.assertEqual(result["error"], "invalid_state_result")
                    self.assertNotIn("messages", result)

    def test_missing_required_material_keys_keep_parser_and_outer_error_boundaries(self):
        for action, field in (("get", "preview_state"), ("reference", "preview_state"),
                              ("reference_v2", "sha256"), ("get", "detected_type"),
                              ("query", "detected_type"),
                              ("reference", "detected_type"), ("reference_v2", "detected_type")):
            with self.subTest(action=action, field=field):
                case = self.fixture(v2=action == "reference_v2")
                _, batch = case.begin()
                if action == "query":
                    raw = {"items": [case.metadata()], "next_cursor": None, "complete": True}
                    del raw["items"][0][field]
                    request = case.request(batch, "query")
                elif action == "get":
                    raw = {"attachment": case.metadata(), "material": case.material()}
                    del raw["attachment"][field]
                    request = case.request(batch, action, attachment_id="att-1")
                elif action == "reference":
                    raw = {"reference_context": case.context,
                           "materials": [case.material(True)], "unavailable": [], "complete": True}
                    del raw["materials"][0][field]
                    request = case.request(batch, action, text_message_id="a",
                                           snapshot_id="snapshot-original", ordinals=[1])
                else:
                    raw = {"reference_context_v2": case.v2_messages["a"],
                           "materials": [case.material(True, 2, "v2-att-2")],
                           "unavailable": [], "complete": True}
                    del raw["materials"][0][field]
                    request = case.request(batch, action, text_message_id="a",
                                           snapshot_id="mixed-snapshot", ordinals=[2])
                self.response(case, action, raw)
                with self.assertRaises(adapter.SessionError) as error:
                    adapter._attachment_result(case.response, request["request"],
                                               case.session(batch["handle"]), case.base)
                self.assertEqual(error.exception.code, "invalid_state_result")
                result = case.call(request)
                # The existing read-call wrapper hides malformed business output;
                # no prompt label may turn this structural failure into success.
                self.assertEqual(result["error"], "storage_invalid")
                self.assertNotIn("result", result)

    def test_reply_forwards_caption_once_without_adding_a_media_notice(self):
        case = self.fixture()
        _, batch = case.begin()
        caption = "用户配文：请取回原件。"
        request = case.request(batch, "reply", attachment_ids=["att-1"], caption=caption)
        result = case.call(request)
        self.assertTrue(result["ok"], result)
        self.assertIs(result["result"]["queued"], True)
        self.assertIs(result["result"]["delivery_confirmed"], False)
        self.assertEqual(case.calls[0][2]["arguments"]["caption"], caption)
        self.assertNotIn("来源完整性未核实", case.calls[0][2]["arguments"]["caption"])
        self.assertFalse(case.call(request)["ok"])
        self.assertEqual(len(case.calls), 1)

    def test_prompt_separates_bare_return_from_status_and_cross_batch_evidence(self):
        prompt = json.loads((ROOT / "hooks/wechat-inbox-watch.json").read_text())["prompt"]
        example = prompt.split("正常可读单图", 1)[1].split("arguments=", 1)[1]
        arguments, end = json.JSONDecoder().raw_decode(example)
        self.assertEqual(arguments, {"attachment_ids": ["已选ID"]})
        self.assertIn("省略 caption", example[end:].split("。", 1)[0])
        for rule in ("不在配文中重复添加", "两项分别回答", "提交前不预写成功",
                     "admission.kind=attachment 只证明附件任务入队", "回发未核实",
                     "不推断手机发送前的原图"):
            self.assertIn(rule, prompt)

    def test_unavailable_explanation_uses_only_explicit_trusted_format_evidence(self):
        prompt = json.loads((ROOT / "hooks/wechat-inbox-watch.json").read_text())["prompt"]
        rules = prompt.split("只在需要解释图片校验且 ", 1)[1].split("旧 reference 的 materials", 1)[0]
        for phrase in ("preview_state=unavailable", "同一 attachment_id", "status=ready",
                       "decryption_state=protocol_decoded", "字段可信一致",
                       "detected_type 精确为 HEIC 或 AVIF 时说“识别到图片格式标记，校验未完成”",
                       "明确为 JSON null 时说“这条记录未识别出图片格式，校验未完成”",
                       "旧记录依据不足、字段本来不可见或证据冲突时只说“校验未完成”",
                       "来源完整性未核实", "不凭文件名、声明类型、路径、ready 或大小",
                       "不断言非图、损坏、截断或缺少解码器", "存好不等于已读",
                       "旧 reference 材料、V2 槽位和 result.unavailable 列表本身均不足以细分"):
            self.assertIn(phrase, rules)

    def test_repository_prompt_contains_fixed_media_a_labels_and_integrity_qualifier(self):
        prompt = json.loads((ROOT / "hooks/wechat-inbox-watch.json").read_text())["prompt"]
        for label in ("可读校验通过", "校验未通过，原因未明", "校验受资源限制", "校验未完成",
                      "来源完整性未核实"):
            with self.subTest(label=label):
                self.assertIn(label, prompt)


if __name__ == "__main__":
    unittest.main()
