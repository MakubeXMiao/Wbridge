"""Media A: existing fields, original bytes and immutable budgeted captions.

All media, sessions and transport are synthetic. The shared runtime fixture
denies sockets and simulates HTTP edges only; receive, catalog, worker, ledger,
encryption and sender remain real. Explicit metadata edits model old records
or a later local re-evaluation, never a source-integrity assertion.
"""
from contextlib import contextmanager, ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_attachment_runtime as fixtures
from wechat_bridge import attachment_caution as policy, attachment_runtime as runtime
from wechat_bridge.attachments import AttachmentStore
from wechat_bridge.store import atomic_write_json, load_json

READABLE = "图片类来件已存字节：可读校验通过；来源完整性未核实。"
UNVERIFIED = "图片类来件已存字节：校验未完成；来源完整性未核实。"
MARKED = "可辨图片格式标记，校验未完成"
UNRECOGNIZED = "未识别出图片格式，校验未完成"
NO_FORMAT = "图片类来件已存字节：" + UNRECOGNIZED + "；来源完整性未核实。"
LABELS = ("可读校验通过", "校验未通过，原因未明", "校验受资源限制", "校验未完成")
METADATA_KEYS = frozenset(("attachment_id", "message_id", "item_index", "received_at", "kind",
    "original_name", "name_source", "declared_type", "detected_type", "size", "sha256", "status",
    "decryption_state", "preview_state", "tags", "expires_at", "pinned"))
REFERENCE_MATERIAL_KEYS = frozenset(("ordinal", "attachment_id", "path", "hold_id", "expires_at",
    "preview_state", "detected_type", "size", "sha256"))


def meta(preview="unavailable", **updates):
    result = dict(kind="image", status="ready", preview_state=preview,
        decryption_state="content_verified" if preview == "readable" else "protocol_decoded",
        original_name="SYNTHETIC.png", declared_type="image/png")
    result.update(updates)
    return result


@contextmanager
def fixture():
    value = fixtures.RuntimeTests("runTest")
    value.setUp()
    try:
        yield value
    finally:
        value.doCleanups()


def image_bytes(fmt):
    out = io.BytesIO()
    fixtures.Image.new("RGB", (3, 3), "blue").save(out, format=fmt)
    return out.getvalue()


def change_metadata(f, aid, **updates):
    """Synthetic later metadata change, leaving exact stored object bytes."""
    files = runtime.catalog(f.store)
    with files._db(True) as (db, _):
        record = files._record(db, aid, f.scope)
        record.update(updates)
        files._put(db, record)


def journal(f, batch):
    return f.base / "state/attachment_admissions" / ("reply-" + runtime._digest(batch["owned"]) + ".json")


class FixedMediaCautionsR2(unittest.TestCase):
    def test_existing_preview_states_have_fixed_non_diagnostic_labels(self):
        states = ("readable", "invalid", "resource_limited", "unavailable")
        for preview, label in zip(states, LABELS):
            with self.subTest(preview=preview):
                result = policy.append_attachment_cautions("", [meta(preview)])
                expected = "图片类来件已存字节：" + label + "；来源完整性未核实。"
                self.assertEqual(result, "" if preview == "readable" else expected)
                self.assertEqual(policy.append_attachment_cautions("", [meta(preview)], prior_notice=True), expected)
        for state in (None, "unknown", "protocol_decoded", "pending"):
            value = meta("readable", decryption_state=state)
            self.assertEqual(policy.append_attachment_cautions("", [value]), UNVERIFIED)
        for preview in (None, "old-unknown"):
            self.assertEqual(policy.append_attachment_cautions("", [meta(preview)]), UNVERIFIED)
        value = meta()
        del value["preview_state"]
        self.assertEqual(policy.append_attachment_cautions("", [value]), UNVERIFIED)

    def test_local_query_labels_require_explicit_evidence_and_never_guess_from_size(self):
        for size in (1, 15, 4096, 1 << 30):
            for detected in ("HEIC", "AVIF", "PNG", None):
                value = meta(detected_type=detected, size=size, original_name="not-a-photo.txt")
                label = MARKED if detected else UNRECOGNIZED
                self.assertEqual(policy.image_preview_label(value), label)
                self.assertEqual(policy.append_attachment_cautions("", [value]),
                                 "图片类来件已存字节：" + label + "；来源完整性未核实。")
        for value in (meta(), meta(detected_type="other"), meta(detected_type="MP4"),
                      meta(detected_type="text/plain"), meta(detected_type=[]),
                      meta(None, detected_type=None), meta("future", detected_type="HEIC"),
                      meta(detected_type=None, decryption_state="unavailable"),
                      meta("readable", detected_type="HEIC", decryption_state="protocol_decoded")):
            self.assertEqual(policy.image_preview_label(value), "校验未完成")
            self.assertEqual(policy.append_attachment_cautions("", [value]), UNVERIFIED)
        for value in (meta(kind="file"), meta(status="missing"), {}):
            self.assertEqual(policy.image_preview_label(value), "")

    def test_all_labels_with_risk_and_max_caption_are_bounded_canonical_and_deduplicated(self):
        rows = [meta(state) for state in ("readable", "invalid", "resource_limited", "unavailable")]
        rows.extend([meta(detected_type=None), meta(detected_type="HEIC", original_name="risk.exe")])
        caption = "C" * 16000
        result = policy.append_attachment_cautions(caption, rows * 2)
        suffix = result[len(caption):]
        self.assertEqual(suffix, "\n" + policy.DOWNLOAD_CAUTION + "\n图片类来件已存字节："
                         + "；".join(LABELS + (MARKED, UNRECOGNIZED)) + "；来源完整性未核实。")
        self.assertLessEqual(len(suffix), 128)
        self.assertEqual(policy.frozen_caution(caption, suffix), suffix)
        self.assertEqual(policy.append_attachment_cautions(result, rows), result)
        for text in (suffix.replace(MARKED, "已损坏"), suffix.replace(UNRECOGNIZED, MARKED), suffix + " "):
            with self.assertRaises(ValueError):
                policy.frozen_caution(caption, text)

    def test_nonready_and_nonimage_never_claim_saved_image_bytes(self):
        for status in ("pending", "prepared", "failed", "quota", "missing"):
            with self.subTest(status=status):
                self.assertEqual(policy.append_attachment_cautions("SYNTHETIC", [meta(status=status)]), "SYNTHETIC")
        for kind in ("file", "video", "voice", None):
            self.assertEqual(policy.append_attachment_cautions("", [meta(kind=kind)]), "")

    def test_sixteen_mixed_items_keep_both_notices_once_and_within_total_128(self):
        rows = [meta(state, original_name="SYNTHETIC.exe")
                for state in ("unavailable", "invalid", "readable", "resource_limited") for _ in range(4)]
        caption = "SYNTHETIC caption😀  "
        expected = caption + "\n" + policy.DOWNLOAD_CAUTION + "\n图片类来件已存字节：" + "；".join(LABELS) + "；来源完整性未核实。"
        self.assertEqual(policy.append_attachment_cautions(caption, rows), expected)
        self.assertEqual(len(expected) - len(caption), 90)
        self.assertLessEqual(len(expected) - len(caption), 128)
        self.assertEqual(policy.append_attachment_cautions(expected, rows), expected)
        self.assertEqual(expected.count(policy.DOWNLOAD_CAUTION), 1)

    def test_caption_is_preserved_at_public_limit_with_exact_sentence_dedup(self):
        for caption in ("", "SYNTHETIC\n", "C" * 2000, "C" * 16000,
                        policy.DOWNLOAD_CAUTION + "\nSYNTHETIC"):
            result = policy.append_attachment_cautions(caption, [meta("readable", original_name="SYNTHETIC.exe")])
            self.assertTrue(result.startswith(caption))
            self.assertLessEqual(len(result) - len(caption), 128)
            self.assertEqual(result.count(READABLE), 1)
            self.assertEqual(result.count(policy.DOWNLOAD_CAUTION), 1)
            self.assertEqual(policy.append_attachment_cautions(result, [meta("readable", original_name="SYNTHETIC.exe")]), result)

    def test_frozen_suffix_accepts_only_finite_canonical_text_and_no_io(self):
        caption = "SYNTHETIC"
        result = policy.append_attachment_cautions(caption, [meta("invalid", original_name="SYNTHETIC.xlsm")])
        suffix = result[len(caption):]
        def forbidden(*args, **kwargs):
            raise AssertionError("fixed metadata notice attempted file/process/network I/O")
        with ExitStack() as stack:
            for target in ("builtins.open", "os.open", "subprocess.run", "subprocess.Popen",
                           "urllib.request.urlopen", "socket.create_connection"):
                stack.enter_context(patch(target, side_effect=forbidden))
            self.assertEqual(policy.frozen_caution(caption, suffix), suffix)
            self.assertEqual(policy.append_attachment_cautions(caption, [meta("invalid", original_name="SYNTHETIC.xlsm")]), result)
            for bad in (None, False, 1, [], "\nSYNTHETIC arbitrary", "x" * 129, suffix + "\n"):
                with self.subTest(bad_type=type(bad).__name__), self.assertRaises(ValueError):
                    policy.frozen_caution(caption, bad)


class PublicMediaRuntimeR2(unittest.TestCase):
    def test_fifteen_bytes_and_png_keep_get_legacy_v2_shapes_and_actual_file_return(self):
        with fixture() as f, patch.dict(os.environ, {"WECHAT_REFERENCE_V2": "1"}):
            raw, png = b"A" * 15, fixtures.png()
            row = f.receive(f.message("synthetic-media-a-entries", text="SYNTHETIC this group",
                attachments=[("image", raw, None), ("image", png, None)]))
            aids = [ref["attachment_id"] for ref in row["attachment_refs"]]
            batch = f.batch()
            gets = [f.success(f.call(batch, "get", {"attachment_id": aid})) for aid in aids]
            for body, result in zip((raw, png), gets):
                self.assertEqual(set(result["attachment"]), METADATA_KEYS)
                self.assertEqual(set(result["material"]), {"attachment_id", "path", "hold_id", "expires_at"})
                self.assertEqual(Path(result["material"]["path"]).read_bytes(), body)
                self.assertEqual(result["attachment"]["sha256"], hashlib.sha256(body).hexdigest())
                self.assertEqual(result["attachment"]["status"], "ready")
            self.assertEqual((gets[0]["attachment"]["preview_state"], gets[0]["attachment"]["decryption_state"]),
                             ("unavailable", "protocol_decoded"))
            context = row["reference_context"]
            old = f.success(f.call(batch, "reference", {"text_message_id": row["message_id"],
                "snapshot_id": context["snapshot_id"], "ordinals": [1, 2]}))
            self.assertEqual([m["attachment_id"] for m in old["materials"]], aids)
            self.assertTrue(all(set(m) == REFERENCE_MATERIAL_KEYS for m in old["materials"]))
            v2context = row["reference_context_v2"]
            args = {"text_message_id": row["message_id"], "snapshot_id": v2context["snapshot_id"]}
            observed = f.success(f.call(batch, "reference_v2", args))
            self.assertEqual(observed["materials"], [])
            selected = f.success(f.call(batch, "reference_v2", dict(args, ordinals=[1, 2])))
            self.assertEqual([m["attachment_id"] for m in selected["materials"]], [aids[1]])
            self.assertEqual([(m["attachment_id"], m["photo_state"]) for m in selected["unavailable"]], [(aids[0], "unverified")])
            self.assertTrue(all(set(m) == REFERENCE_MATERIAL_KEYS for m in selected["materials"]))
            result = f.success(f.call(batch, "reply", {"attachment_ids": aids}))
            job = runtime.ledger(f.store).job_status(f.scope, result["job_id"])
            self.assertEqual([u["kind"] for u in job["units"]], ["text", "attachment", "attachment"])
            self.assertEqual(job["units"][0]["text"], "图片类来件已存字节：可读校验通过；未识别出图片格式，校验未完成；来源完整性未核实。")
            messages, originals = f.send_spy()
            f.flush(); f.flush()
            self.assertEqual(originals, [raw, png])
            self.assertEqual([m["item_list"][0]["type"] for m in messages], [1, fixtures.media.ITEM_FILE, fixtures.media.ITEM_IMAGE])
            self.assertEqual(runtime.ledger(f.store).register_context(f.scope, batch["context"])["used"], 3)

    def test_valid_bmp_avif_and_heic_like_container_are_preserved_as_files(self):
        with fixture() as f:
            bodies = [image_bytes("BMP"), image_bytes("AVIF"), b"\x00\x00\x00\x18ftypheicSYNTHETIC-opaque"]
            row = f.receive(f.message(attachments=[("image", body, None) for body in bodies]))
            aids = [ref["attachment_id"] for ref in row["attachment_refs"]]
            batch = f.batch()
            for aid, body in zip(aids, bodies):
                got = f.success(f.call(batch, "get", {"attachment_id": aid}))
                self.assertEqual(got["attachment"]["status"], "ready")
                self.assertNotEqual(got["attachment"]["preview_state"], "readable")
                self.assertEqual(Path(got["material"]["path"]).read_bytes(), body)
            f.success(f.call(batch, "reply", {"attachment_ids": aids}))
            messages, originals = f.send_spy(); f.flush()
            self.assertEqual(originals, bodies)
            self.assertEqual([m["item_list"][0]["type"] for m in messages], [1] + [fixtures.media.ITEM_FILE] * 3)
            self.assertEqual(runtime.ledger(f.store).register_context(f.scope, batch["context"])["used"], 4)

    def test_query_get_and_frozen_caption_share_detector_evidence_without_new_fields(self):
        with fixture() as f:
            bodies = [b"A" * 15, b"\x00\x00\x00\x18ftypheicSYNTHETIC", b"\x00\x00\x00\x18ftypavifSYNTHETIC"]
            row = f.receive(f.message(attachments=[("image", body, None) for body in bodies]))
            aids = [ref["attachment_id"] for ref in row["attachment_refs"]]
            batch = f.batch()
            items = {m["attachment_id"]: m for m in f.success(f.call(batch, "query"))["items"]}
            for aid, detected in zip(aids, (None, "HEIC", "AVIF")):
                got = f.success(f.call(batch, "get", {"attachment_id": aid}))["attachment"]
                self.assertEqual(set(items[aid]), METADATA_KEYS)
                self.assertEqual(items[aid], got)
                self.assertEqual((got["status"], got["preview_state"], got["detected_type"]),
                                 ("ready", "unavailable", detected))
                self.assertEqual(policy.image_preview_label(got), MARKED if detected else UNRECOGNIZED)
            f.success(f.call(batch, "reply", {"attachment_ids": aids}))
            expected = "图片类来件已存字节：" + MARKED + "；" + UNRECOGNIZED + "；来源完整性未核实。"
            self.assertEqual(load_json(str(journal(f, batch)))["caption_caution"], expected)
            messages, originals = f.send_spy()
            f.flush(); f.flush()
            self.assertEqual(originals, bodies)
            self.assertEqual([m["item_list"][0]["type"] for m in messages], [1] + [fixtures.media.ITEM_FILE] * 3)

    def test_fresh_admission_cannot_downgrade_to_legacy_or_change_detector_evidence(self):
        for initial in (UNVERIFIED, "图片类来件已存字节：" + MARKED + "；来源完整性未核实。"):
            with self.subTest(initial=initial), fixture() as f:
                row = f.receive(f.message(attachments=[("image", b"A" * 15, None)]))
                aid = row["attachment_refs"][0]["attachment_id"]
                batch = f.batch()
                with patch.object(runtime, "_fresh_admission_preflight", return_value=initial):
                    f.error(f.call(batch, "reply", {"attachment_ids": [aid]}), "storage_invalid")
                self.assertEqual(runtime.ledger(f.store).list_groups(f.scope)["groups"], [])

    def test_only_exact_legacy_or_current_prepared_suffix_can_resume(self):
        for suffix in (UNVERIFIED, NO_FORMAT, "图片类来件已存字节：" + MARKED + "；来源完整性未核实。", ""):
            with self.subTest(suffix=suffix), fixture() as f:
                body = b"A" * 15
                row = f.receive(f.message(attachments=[("image", body, None)]))
                aid = row["attachment_refs"][0]["attachment_id"]
                batch = f.batch()
                with patch.object(runtime, "publish_admission", side_effect=OSError("prepared crash")):
                    f.error(f.call(batch, "reply", {"attachment_ids": [aid]}), "storage_invalid")
                path = journal(f, batch)
                record = load_json(str(path))
                self.assertEqual(record["caption_caution"], NO_FORMAT)
                atomic_write_json(str(path), dict(record, caption_caution=suffix))
                if suffix not in (UNVERIFIED, NO_FORMAT):
                    with self.assertRaisesRegex(runtime.AttachmentCallError, "storage_invalid"):
                        runtime.recover_admissions(f.worker.store)
                    self.assertEqual(runtime.ledger(f.store).list_groups(f.scope)["groups"], [])
                    continue
                self.assertEqual(runtime.recover_admissions(f.worker.store), 1)
                record = load_json(str(path))
                job = runtime.ledger(f.store).job_status(f.scope, record["job_id"])
                self.assertEqual(job["units"][0]["text"], suffix)
                messages, originals = f.send_spy()
                f.flush(); f.flush()
                self.assertEqual((len(messages), originals), (2, [body]))

    def test_reference_v2_off_has_no_new_context_or_wire_warning(self):
        with fixture() as f, patch.dict(os.environ, {"WECHAT_REFERENCE_V2": "0"}):
            row = f.receive(f.message(text="SYNTHETIC", attachments=[("image", b"A" * 15, None)]))
            self.assertNotIn("reference_context_v2", row)
            self.assertNotIn("warning", row)
            self.assertNotIn("caption_caution", row)

    def test_missing_original_does_not_inherit_historical_confirmed_photo_availability(self):
        with fixture() as f, patch.dict(os.environ, {"WECHAT_REFERENCE_V2": "1"}):
            row = f.receive(f.message(text="SYNTHETIC missing original",
                attachments=[("image", fixtures.png(), None)]))
            aid = row["attachment_refs"][0]["attachment_id"]; batch = f.batch()
            got = f.success(f.call(batch, "get", {"attachment_id": aid}))
            Path(got["material"]["path"]).unlink()  # Explicit synthetic object-loss fault.
            f.error(f.call(batch, "get", {"attachment_id": aid}), "attachment_unavailable")
            queried = f.success(f.call(batch, "query"))["items"]
            current = next(item for item in queried if item["attachment_id"] == aid)
            self.assertEqual(current["status"], "missing")
            self.assertEqual(policy.append_attachment_cautions("", [current]), "")
            context = row["reference_context_v2"]
            selected = f.success(f.call(batch, "reference_v2", {
                "text_message_id": row["message_id"], "snapshot_id": context["snapshot_id"], "ordinals": [1]}))
            self.assertEqual(selected["materials"], [])
            self.assertEqual([(item["status"], item["photo_state"]) for item in selected["unavailable"]],
                             [("missing", "confirmed_photo")])
            f.error(f.call(batch, "reply", {"attachment_ids": [aid]}), "attachment_unavailable")
            self.assertFalse(journal(f, batch).exists())
            self.assertEqual(runtime.ledger(f.store).pending_jobs(f.scope)["job_ids"], [])

    def test_pdf_only_empty_caption_keeps_one_original_and_no_image_notice(self):
        with fixture() as f:
            aid = f.file(name="SYNTHETIC.pdf")
            batch = f.batch()
            result = f.success(f.call(batch, "reply", {"attachment_ids": [aid]}))
            self.assertEqual([u["kind"] for u in runtime.ledger(f.store).job_status(f.scope, result["job_id"])["units"]], ["attachment"])
            messages, originals = f.send_spy(); f.flush()
            self.assertEqual((len(messages), originals), (1, [b"SYNTHETIC original"]))

    def test_full_caption_and_zero_budget_keep_original_splitter_and_cap(self):
        for size, remaining in ((2000, 8), (16000, 8), (0, 0)):
            with self.subTest(caption_size=size, remaining=remaining), fixture() as f:
                row = f.receive(f.message(attachments=[("image", b"A" * 15, None)]))
                aid = row["attachment_refs"][0]["attachment_id"]
                batch = f.batch(); state = runtime.ledger(f.store)
                if not remaining:
                    state.reserve_units(f.scope, batch["context"], ["synthetic-preused-%d" % i for i in range(8)])
                result = f.success(f.call(batch, "reply", {"attachment_ids": [aid], "caption": "C" * size}))
                job = state.job_status(f.scope, result["job_id"])
                with sqlite3.connect(str(state.path)) as db:
                    text = [r[0] for r in db.execute("SELECT text FROM payload_units WHERE group_id=? AND kind='text' ORDER BY position", (result["group_id"],))]
                self.assertEqual("".join(text), "C" * size + ("\n" if size else "") + NO_FORMAT)
                self.assertTrue(all(len(part) <= 2000 for part in text))
                if not remaining:
                    self.assertEqual((job["state"], job["units"]), ("budget_exhausted", []))
                elif size == 2000:
                    self.assertEqual([u["kind"] for u in job["units"]], ["text", "text", "attachment"])
                else:
                    self.assertEqual([u["kind"] for u in job["units"]], ["text"] * 7 + ["status"])
                messages, originals = f.send_spy(); f.flush(); f.flush()
                self.assertEqual(len(messages), 0 if not remaining else 3 if size == 2000 else 8)
                self.assertEqual(len(originals), 1 if size == 2000 else 0)
                self.assertLessEqual(state.register_context(f.scope, batch["context"])["used"], 8)

    def test_new_job_recovery_uses_frozen_caption_without_catalog_recompute(self):
        with fixture() as f:
            row = f.receive(f.message(attachments=[("image", fixtures.png(), None)]))
            aid = row["attachment_refs"][0]["attachment_id"]; batch = f.batch()
            original_write = runtime.atomic_write_json
            def fail_admitted(path, value):
                if Path(path).parent.name == "attachment_admissions" and value.get("phase") == "admitted":
                    raise OSError("SYNTHETIC after page commit")
                return original_write(path, value)
            with patch.object(runtime, "atomic_write_json", side_effect=fail_admitted):
                f.error(f.call(batch, "reply", {"attachment_ids": [aid], "caption": "SYNTHETIC"}), "storage_invalid")
            path = journal(f, batch); record = load_json(str(path)); frozen = record["caption_caution"]
            self.assertEqual(frozen, "\n" + READABLE)
            state = runtime.ledger(f.store); jobs = state.pending_jobs(f.scope)["job_ids"]
            before = state.job_status(f.scope, jobs[0])
            change_metadata(f, aid, preview_state="invalid", decryption_state="protocol_decoded")
            with patch.object(AttachmentStore, "admission_metadata", side_effect=AssertionError("replay read changed metadata")), \
                    patch.object(AttachmentStore, "acquire", side_effect=AssertionError("replay acquired original")):
                self.assertEqual(runtime.recover_admissions(f.worker.store), 1)
            self.assertEqual(state.pending_jobs(f.scope)["job_ids"], jobs)
            self.assertEqual(state.job_status(f.scope, jobs[0]), before)
            self.assertEqual(load_json(str(path))["caption_caution"], frozen)
            self.assertEqual(len(state.list_groups(f.scope)["groups"]), 1)

    def test_one_remaining_send_is_the_original_image(self):
        with fixture() as f:
            body = fixtures.png()
            row = f.receive(f.message(attachments=[("image", body, None)]))
            aid = row["attachment_refs"][0]["attachment_id"]
            batch = f.batch()
            state = runtime.ledger(f.store)
            state.reserve_units(f.scope, batch["context"], ["used-%d" % i for i in range(7)])
            f.success(f.call(batch, "reply", {"attachment_ids": [aid]}))
            self.assertEqual(load_json(str(journal(f, batch)))["caption_caution"], "")
            messages, originals = f.send_spy()
            f.flush()
            f.flush()
            self.assertEqual([m["item_list"][0]["type"] for m in messages], [fixtures.media.ITEM_IMAGE])
            self.assertEqual(originals, [body])
            self.assertEqual(state.register_context(f.scope, batch["context"])["used"], 8)

    def test_old_prepared_readable_notice_survives_upgrade(self):
        with fixture() as f:
            row = f.receive(f.message(attachments=[("image", fixtures.png(), None)]))
            aid = row["attachment_refs"][0]["attachment_id"]
            batch = f.batch()
            with patch.object(runtime, "publish_admission", side_effect=OSError("prepared crash")):
                f.error(f.call(batch, "reply", {"attachment_ids": [aid]}), "storage_invalid")
            path = journal(f, batch)
            atomic_write_json(str(path), dict(load_json(str(path)), caption_caution=READABLE))
            self.assertEqual(runtime.recover_admissions(f.worker.store), 1)
            messages, originals = f.send_spy()
            f.flush()
            self.assertEqual([m["item_list"][0]["type"] for m in messages], [1, fixtures.media.ITEM_IMAGE])
            self.assertEqual(originals, [fixtures.png()])

    def test_prepared_frozen_notice_cannot_be_replaced_after_metadata_changes(self):
        with fixture() as f:
            row = f.receive(f.message(attachments=[("image", fixtures.png(), None)]))
            aid = row["attachment_refs"][0]["attachment_id"]; batch = f.batch()
            with patch.object(runtime, "publish_admission", side_effect=OSError("SYNTHETIC prepared crash")):
                f.error(f.call(batch, "reply", {"attachment_ids": [aid]}), "storage_invalid")
            path = journal(f, batch)
            atomic_write_json(str(path), dict(load_json(str(path)), caption_caution=READABLE))
            before = path.read_bytes()
            self.assertEqual(load_json(str(path))["caption_caution"], READABLE)
            change_metadata(f, aid, preview_state="invalid", decryption_state="protocol_decoded")
            with self.assertRaisesRegex(runtime.AttachmentCallError, "storage_invalid"):
                runtime.recover_admissions(f.worker.store)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(runtime.ledger(f.store).pending_jobs(f.scope)["job_ids"], [])
            self.assertEqual(runtime.ledger(f.store).list_groups(f.scope)["groups"], [])

    def test_legacy_intent_without_optional_suffix_preserves_old_caption(self):
        with fixture() as f:
            row = f.receive(f.message(attachments=[("image", fixtures.png(), None)]))
            aid = row["attachment_refs"][0]["attachment_id"]; batch = f.batch()
            original_write = runtime.atomic_write_json
            def fail_admitted(path, value):
                if Path(path).parent.name == "attachment_admissions" and value.get("phase") == "admitted":
                    raise OSError("SYNTHETIC legacy publishing crash")
                return original_write(path, value)
            # Produce the old caption through its unchanged original helper.
            # Removing only the optional private key models a pre-upgrade intent.
            with patch.object(policy, "append_attachment_cautions", side_effect=policy.append_download_caution), \
                    patch.object(runtime, "atomic_write_json", side_effect=fail_admitted):
                f.error(f.call(batch, "reply", {"attachment_ids": [aid]}), "storage_invalid")
            path = journal(f, batch); record = load_json(str(path)); del record["caption_caution"]
            record["schema_version"] = 1  # A real legacy intent has the old version as well.
            atomic_write_json(str(path), record)
            jobs = runtime.ledger(f.store).pending_jobs(f.scope)["job_ids"]
            before = runtime.ledger(f.store).job_status(f.scope, jobs[0])
            with patch.object(policy, "append_attachment_cautions", side_effect=AssertionError("legacy replay changed policy")):
                self.assertEqual(runtime.recover_admissions(f.worker.store), 1)
            self.assertNotIn("caption_caution", load_json(str(path)))
            self.assertEqual(runtime.ledger(f.store).job_status(f.scope, jobs[0]), before)
            self.assertEqual([u["kind"] for u in before["units"]], ["attachment"])

    def test_schema2_reader_rejects_missing_or_nonfinite_private_caution(self):
        with fixture() as f:
            row = f.receive(f.message(attachments=[("image", fixtures.png(), None)]))
            aid = row["attachment_refs"][0]["attachment_id"]; batch = f.batch()
            with patch.object(runtime, "publish_admission", side_effect=OSError("SYNTHETIC prepared crash")):
                f.error(f.call(batch, "reply", {"attachment_ids": [aid]}), "storage_invalid")
            path = journal(f, batch); valid = load_json(str(path))
            self.assertEqual(valid["schema_version"], 2)
            self.assertEqual(runtime._read_admission_for_release(path), valid)
            bad_records = []
            for version in (True, 2.0, 0, 3, None):
                bad_records.append(dict(valid, schema_version=version))
            no_suffix = dict(valid); del no_suffix["caption_caution"]
            no_ids = dict(valid); del no_ids["attachment_ids"]
            bad_records.extend((no_suffix, no_ids, dict(valid, attachment_ids=None)))
            for ids in (True, aid, {"id": aid}, [], [aid] * 17, [aid, aid], [True],
                        ["A" * 32], ["g" * 32], ["a" * 31], ["a" * 33]):
                bad_records.append(dict(valid, attachment_ids=ids))
            for value in (None, False, 1, [], {}, "SYNTHETIC arbitrary", "x" * 129):
                bad_records.append(dict(valid, caption_caution=value))
            with patch.object(runtime, "ledger", side_effect=AssertionError("reader constructed ledger")), \
                    patch.object(runtime, "catalog", side_effect=AssertionError("reader constructed catalog")):
                for record in bad_records:
                    with self.subTest(schema=record.get("schema_version"), suffix_type=type(record.get("caption_caution")).__name__):
                        atomic_write_json(str(path), record)
                        before = path.read_bytes()
                        with self.assertRaises(runtime.AttachmentCallError) as observed:
                            runtime._read_admission_for_release(path)
                        self.assertEqual(observed.exception.code, "storage_invalid")
                        self.assertEqual(path.read_bytes(), before)
                legacy = dict(valid, schema_version=1); del legacy["caption_caution"]
                atomic_write_json(str(path), legacy)
                self.assertEqual(runtime._read_admission_for_release(path), legacy)


if __name__ == "__main__":
    unittest.main()
