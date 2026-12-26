"""Single-owner iLink receiver and durable outbox service.

Inbox publication and cursor advancement follow durable receipt writes. Replies
are claimed atomically and journaled before network delivery. Merged envelopes
keep their complete text, member coverage and client key across retries/crashes;
they are never split into new identities after a delivery attempt. The sole
flusher recovers abandoned sending files between cycles, preserves committed
backoff/progress, and enforces per-recipient FIFO and a per-context chunk budget.

A stable client ID does not prove server-side exactly-once delivery. The actual
iLink deduplication and Muse platform scheduling still require owner acceptance.
"""

import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time

from .ilink import (
    ITEM_IMAGE, ITEM_VIDEO, ITEM_FILE, ITEM_VOICE,
    auth_headers, http_json, is_token_invalid, resp_ok, send_message, split_text,
)
from .media import (
    declared_media_sizes, download_media, log_image_item_fields, media_type_from_path, send_media_message,
    supervised_cdn_options,
)
from .cdn_process import CDNReapError
from .media_diagnostics import sanitize_media_diagnostics
from .progress import OperationAborted
from .store import (
    Store, atomic_write_json, atomic_write_text, load_json, log,
    mark_needs_relogin, message_receipt_lock, quarantine_record, safe_message_id,
)

MAX_ATTEMPTS = 5
MAX_JOB_AGE = 1800          # 秒：任务龄超过 30 分钟进死信
BACKOFFS = [30, 120, 600]   # 第 1/2/3+ 次失败后的重试间隔
TOKEN_SEND_CAP = 8          # 单个 context_token 在本进程内最多发送条数
PACE_SECONDS = 1.5          # 成功发送之间的间隔
MERGE_WINDOW_SECONDS = 120  # 机械合并：连发文本任务组内 enqueued_at 跨度上限
MERGE_FRESH_SECONDS = 20    # 机械合并：组内最新任务入队未满此时长，整组推迟一轮
FLUSH_INTERVAL_SECONDS = 2.5  # 提速 A：独立 flusher 线程的扫描间隔

_lock_fhs = []  # 单实例锁文件句柄（进程生命周期内持有；用 list 防句柄被 GC 回收放锁）


def extract_text(msg):
    """Extract text independently of attachments (input validated by receiver)."""
    parts = []
    for item in msg.get("item_list") or []:
        if item.get("type") == 1:
            text = (item.get("text_item") or {}).get("text")
            if text:
                parts.append(text)
        elif item.get("type") == ITEM_VOICE:
            text = (item.get("voice_item") or {}).get("text")
            if text:
                parts.append("[语音转写]" + text)
    return "".join(parts)


def _publish_context(store, record, received_at):
    """Publish monotonically, including repair of an interrupted inbox adopt."""
    current = load_json(store.last_ctx_path) or {}
    if not isinstance(current, dict):
        current = {}
    current_at = current.get("received_at")
    if not isinstance(current_at, (int, float)):
        try:
            current_at = time.mktime(time.strptime(current.get("updated_at", ""), "%Y-%m-%d %H:%M:%S"))
        except (ValueError, TypeError, OverflowError):
            current_at = 0
    if received_at < current_at:
        return
    atomic_write_json(store.last_ctx_path, {
        "to_user_id": record["from_user_id"],
        "context_token": record.get("context_token") or "",
        "message_id": record["message_id"], "received_at": received_at,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


def _receipt_known_locked(store, message_id, from_id):
    """Called under message_receipt_lock; adopt pre-ledger inbox records too."""
    receipt_path = os.path.join(store.receipts_dir, message_id + ".json")
    inbox_path = os.path.join(getattr(store, "managed_inbox_dir", store.inbox_dir), message_id + ".json")
    # Enabling managed mode never hides a legacy receipt awaiting repair.
    if not os.path.exists(inbox_path):
        inbox_path = os.path.join(store.inbox_dir, message_id + ".json")
    if os.path.exists(receipt_path):
        receipt = load_json(receipt_path)
        if (not isinstance(receipt, dict)
                or safe_message_id(receipt.get("message_id")) != message_id
                or receipt.get("from_user_id") != from_id
                or receipt.get("status") not in ("received", "complete")):
            raise ValueError("existing message receipt is inconsistent")
        return True
    if os.path.exists(inbox_path):
        existing = load_json(inbox_path)
        if (not isinstance(existing, dict)
                or safe_message_id(existing.get("message_id")) != message_id
                or existing.get("from_user_id") != from_id):
            raise ValueError("existing inbox record is inconsistent")
        received_at = existing.get("received_at")
        if not isinstance(received_at, (int, float)):
            received_at = os.path.getmtime(inbox_path)
        _publish_context(store, existing, received_at)
        atomic_write_json(receipt_path, {
            "message_id": message_id, "from_user_id": from_id,
            "status": "received", "received_at": time.time(),
        })
        return True
    return False


def _write_inbox_record(store, msg, from_id, text, media_paths=None,
                        media_failed=0, media_diagnostics=None, attachment_event=None,
                        login_epoch=None, received_at=None):
    """Publish inbox then durable receipt while excluding worker completion.

    A receipt remains after the worker deletes the inbox, so upstream replay
    cannot resurrect a completed task when the Hook trims its seen cache.
    """
    message_id = safe_message_id(msg.get("message_id"))
    record = {
        "message_id": msg["message_id"], "text": text,
        "from_user_id": from_id,
        "context_token": msg.get("context_token") or "",
        "create_time_ms": msg.get("create_time_ms"),
        "received_at": time.time() if received_at is None else received_at,
    }
    if hasattr(store, "managed_inbox_dir"):
        # Keep source types for managed providers that only accept plain text.
        # A voice transcript or an unsupported mixed item must not gain text
        # privileges merely because extract_text() flattened its representation.
        items = msg.get("item_list")
        group = msg.get("group_id")
        record["input_provenance"] = {
            "schema_version": 1,
            "single_chat": (type(msg.get("message_type")) is int
                            and msg["message_type"] == 1
                            and (group is None or type(group) is str and group == "")),
            "item_types": [item.get("type") if isinstance(item, dict) else None
                           for item in items] if isinstance(items, list) else None,
        }
    if login_epoch is not None:
        record["login_epoch"] = login_epoch
    if attachment_event is not None:
        record["attachment_refs"] = [{k: ref[k] for k in
            ("attachment_id", "item_index", "kind", "status")}
            for ref in attachment_event["attachment_refs"]]
        record["reference_context"] = attachment_event["reference_context"]
        if "reference_context_v2" in attachment_event:
            record["reference_context_v2"] = attachment_event["reference_context_v2"]
    if media_paths:
        record["media_paths"] = media_paths
    if media_failed:
        record["media_failed"] = True
        record["media_failed_count"] = media_failed
    cleaned_diagnostics = sanitize_media_diagnostics(media_diagnostics)
    if cleaned_diagnostics is not None:
        record["media_diagnostics"] = cleaned_diagnostics
    with message_receipt_lock(store):
        if _receipt_known_locked(store, message_id, from_id):
            return True
        path = os.path.join(getattr(store, "managed_inbox_dir", store.inbox_dir), message_id + ".json")
        atomic_write_json(path, record)
        # Context is only updated for a newly received message. A replay must
        # not downgrade the latest context token to an old message's token.
        _publish_context(store, record, record["received_at"])
        atomic_write_json(os.path.join(store.receipts_dir, message_id + ".json"), {
            "message_id": message_id, "from_user_id": from_id,
            "status": "received", "received_at": time.time(),
        })
    log("收到消息 [%s]（text_chars=%d media=%d media_failed=%d）" % (
        message_id, len(text), len(media_paths or []), media_failed))
    return True


def _quarantine_incoming(store, payload, reason, *, reference_gap=False):
    """Only a durable quarantine counts as accepted; failed writes retain cursor."""
    try:
        if reference_gap:
            from .attachment_runtime import break_reference_group, reference_continuity_active
            if reference_continuity_active(store):
                return quarantine_record(store, payload, reason,
                                         before_first_record=lambda: break_reference_group(store))
        return quarantine_record(store, payload, reason)
    except Exception as error:
        log("接收隔离写入失败，本批游标保留（%s）" % type(error).__name__)
        return False


def _incoming_shape_error(msg):
    if not isinstance(msg, dict):
        return "message_not_object"
    if type(msg.get("message_type")) is not int:
        return "message_type_invalid"
    if msg.get("message_type") != 1 or msg.get("group_id"):
        return None  # Non-user/group messages are explicitly filtered.
    if not isinstance(msg.get("from_user_id"), str) or not msg["from_user_id"]:
        return "sender_invalid"
    try:
        safe_message_id(msg.get("message_id"))
    except ValueError:
        return "message_id_invalid"
    if msg.get("context_token") is not None and not isinstance(msg["context_token"], str):
        return "context_token_invalid"
    items = msg.get("item_list")
    if items is None:
        return None
    if not isinstance(items, list):
        return "item_list_not_array"
    subkeys = {1: "text_item", ITEM_IMAGE: "image_item", ITEM_VOICE: "voice_item",
               ITEM_FILE: "file_item", ITEM_VIDEO: "video_item"}
    for item in items:
        if not isinstance(item, dict) or type(item.get("type")) is not int:
            return "item_invalid"
        key = subkeys.get(item["type"])
        if key:
            sub = item.get(key)
            if not isinstance(sub, dict):
                return "item_payload_invalid"
            if item["type"] in (1, ITEM_VOICE) and sub.get("text") is not None \
                    and not isinstance(sub["text"], str):
                return "item_text_invalid"
            if item["type"] in (ITEM_IMAGE, ITEM_VIDEO, ITEM_FILE, ITEM_VOICE) \
                    and sub.get("media") is not None and not isinstance(sub["media"], dict):
                return "item_media_invalid"
            if item["type"] == ITEM_FILE and sub.get("file_name") is not None \
                    and not isinstance(sub["file_name"], str):
                return "item_filename_invalid"
    return None



def _image_stage(stage, outcome, message_id, item_index):
    """Finite local publication phases; never paths, names or response text."""
    try:
        log("image_pipeline " + json.dumps({"event": "image_pipeline", "schema_version": 1,
            "stage": stage, "outcome": outcome, "message_id": message_id,
            "item_index": item_index}, separators=(",", ":")))
    except Exception:
        pass

def handle_incoming(store, msg, owner_id):
    """Accept a filtered, persisted, or visibly quarantined input; never drop raw invalid data."""
    if not isinstance(owner_id, str) or not owner_id.strip():
        log("机主 ID 缺失，拒绝接收；请重新确认登录会话")
        return False
    # Don't retain foreign message bodies, even in quarantine.
    if isinstance(msg, dict) and isinstance(msg.get("from_user_id"), str) \
            and msg.get("from_user_id") and msg["from_user_id"] != owner_id:
        return True
    from . import attachment_runtime as attachments
    reference_v2 = attachments.reference_v2_enabled()
    continuity_active = attachments.reference_continuity_active(store)
    reason = _incoming_shape_error(msg)
    if reason:
        return _quarantine_incoming(store, msg, reason, reference_gap=True)
    if msg.get("group_id") or msg.get("message_type") != 1:
        return True
    from_id = msg["from_user_id"]
    message_id = safe_message_id(msg.get("message_id"))
    try:
        with message_receipt_lock(store):
            if _receipt_known_locked(store, message_id, from_id):
                return True
    except Exception as error:
        log("接收账本检查失败，本批游标保留（%s）" % type(error).__name__)
        return False

    text = extract_text(msg)
    media_paths = []
    media_failed = 0
    diagnostics = {"version": 1, "items": [], "truncated": False}
    kinds = {ITEM_IMAGE: ("image", "jpg", "image_item"),
             ITEM_VIDEO: ("video", "mp4", "video_item"),
             ITEM_FILE: ("file", "bin", "file_item"),
             ITEM_VOICE: ("voice", "silk", "voice_item")}
    received_at = time.time()
    scope, attachment_event, references = None, None, {}
    catalog_unavailable = False
    if attachments.active(store):
        items = []
        for index, item in enumerate(msg.get("item_list") or []):
            if item.get("type") not in kinds:
                continue
            kind, _, subkey = kinds[item["type"]]
            sub = item[subkey]
            if item["type"] == ITEM_VOICE and not sub.get("media"):
                continue
            items.append({"item_index": index, "kind": kind,
                "original_name": sub.get("file_name") or None,
                "declared_type": sub.get("mime_type") or None})
        try:
            scope, attachment_event = attachments.receive_event(store, msg, from_id,
                items, text, received_at)
            references = {ref["item_index"]: ref for ref in attachment_event["attachment_refs"]}
        except Exception as error:
            # An attachment index cannot make ordinary text/control traffic
            # disappear. Never download unregistered bodies or reuse old refs.
            log("附件目录不可用，未收存新增附件（%s）" % type(error).__name__)
            catalog_unavailable = True
            try:
                scope = attachments.current_scope(store, from_id)
            except Exception:
                scope = None
            attachment_event = {"attachment_refs": [], "reference_context": None}
            if continuity_active:
                try:
                    attachments.break_reference_group(store)
                except (OSError, ValueError):
                    log("附件引用分组边界保存失败，本批游标保留")
                    return False
            if reference_v2:
                attachment_event["reference_context_v2"] = None
    elif continuity_active:
        try:
            attachments.break_reference_group(store)
        except (OSError, ValueError):
            log("附件引用分组边界保存失败，本批游标保留")
            return False
    for index, item in enumerate(msg.get("item_list") or []):
        kind_info = kinds.get(item.get("type"))
        if not kind_info:
            continue
        kind, ext, subkey = kind_info
        sub = item[subkey]
        if item["type"] == ITEM_VOICE and not sub.get("media"):
            continue  # The transcription remains useful without downloadable audio.
        if catalog_unavailable:
            media_failed += 1
            continue
        filename = sub.get("file_name") if item["type"] == ITEM_FILE else ""
        if filename:
            # Keep readable names, but no path separators/control bytes. The
            # item index also distinguishes duplicate/sanitized file names.
            filename = "".join(c for c in filename if c not in "/\\" and ord(c) >= 32)
            filename = filename.encode("utf-8")[:50].decode("utf-8", "ignore")
        suffix = filename or (kind + "." + ext)
        dest_name = "%s_%03d_%s" % (message_id, index, suffix)
        dest = os.path.join(store.media_dir, time.strftime("%Y%m%d"), dest_name)
        per_source = []
        options = {"diagnostics": per_source}
        options.update(declared_media_sizes(kind, sub))
        reference, metadata = references.get(index), {}
        downloaded = False
        if reference is not None:
            if reference["status"] not in ("pending", "ready"):
                media_failed += 1
                continue
            dest = reference["stage_path"]
            def receive_progress(event):
                from .progress import OperationAborted
                try:
                    current_scope_value = attachments.current_scope(store, from_id)
                except attachments.AttachmentCallError:
                    raise OperationAborted("epoch_mismatch") from None
                if current_scope_value != scope:
                    raise OperationAborted("epoch_mismatch")
            options.update(preserve_original=True, metadata=metadata, progress=receive_progress)
            if kind == "file" and "reference_context_v2" in attachment_event:
                options["classify_plain_text"] = True
        if getattr(store, "failure_capture", None) is not None:
            options["failure_capture"] = store.failure_capture
        image_stage = "download"
        try:
            if reference is not None and reference["status"] == "ready":
                image_stage = "index_acquire"
                pass  # Replay repairs only inbox/receipt; never re-download.
            elif item["type"] == ITEM_IMAGE:
                log_image_item_fields(sub)
                # Keep the original private field for raw-string derivations.
                download_media(sub.get("media") or {}, sub.get("aeskey"), dest,
                               expected_type="image", **options)
            else:
                download_media(sub.get("media") or {}, _media_key(sub), dest, **options)
            downloaded = True
            if item["type"] == ITEM_IMAGE and image_stage == "download":
                _image_stage(image_stage, "success", message_id, index)
            if reference is not None:
                files = attachments.catalog(store)
                if reference["status"] != "ready":
                    tags = []
                    if text.strip() and len(text.strip()) <= 128:
                        tags.append({"value": text.strip(), "source": "batch_text", "message_id": message_id})
                    image_stage = "catalog_publish"
                    files.publish(scope, reference["attachment_id"], dest,
                        tags=tags, **metadata)
                    if item["type"] == ITEM_IMAGE:
                        _image_stage(image_stage, "success", message_id, index)
                image_stage = "index_acquire"
                material = files.acquire(scope, reference["attachment_id"], "inbox:" + message_id)
                dest = material["path"]
                reference["status"] = "ready"
                if item["type"] == ITEM_IMAGE:
                    _image_stage(image_stage, "success", message_id, index)
            media_paths.append(dest)
            log("已接收附件 [%s] item=%d kind=%s" % (message_id, index, kind))
        except Exception as error:
            if item["type"] == ITEM_IMAGE:
                _image_stage(image_stage, "failed", message_id, index)
            if reference is not None:
                if downloaded:
                    log("附件发布待恢复，游标保留（%s）" % type(error).__name__)
                    return False
                try:
                    attachments.catalog(store).fail(scope, reference["attachment_id"], "receive_failed")
                except Exception as index_error:
                    log("附件失败状态待恢复，游标保留（%s）" % type(index_error).__name__)
                    return False
                reference["status"] = "failed"
            media_failed += 1
            # Exception strings may carry full_url/query secrets or file names.
            log("附件接收失败 [%s] item=%d kind=%s（%s）" % (
                message_id, index, kind, type(error).__name__))
        finally:
            if len(per_source) > 2:
                diagnostics["truncated"] = True
            for diagnostic in per_source[:2]:
                if len(diagnostics["items"]) >= 16:
                    diagnostics["truncated"] = True
                    break
                if type(diagnostic) is not dict:
                    diagnostics["truncated"] = True
                    continue
                item_diagnostic = {key: diagnostic.get(key) for key in
                    ("source", "outcome", "downloaded_bytes", "reason")}
                item_diagnostic["item_index"] = index
                cleaned = sanitize_media_diagnostics({"version": 1,
                    "items": [item_diagnostic], "truncated": False})
                diagnostics["items"].extend(cleaned["items"])
                diagnostics["truncated"] |= cleaned["truncated"]
    if not text.strip():
        if media_paths:
            labels = {".jpg": "[图片]", ".mp4": "[视频]", ".silk": "[语音]"}
            text = labels.get(os.path.splitext(media_paths[0])[1], "[文件]")
        elif media_failed:
            text = ("[附件目录不可用，新增附件未收存]" if catalog_unavailable else
                    "[媒体接收失败：下载/解密失败]")
        else:
            text = "[不支持的消息类型]"
    try:
        return _write_inbox_record(store, msg, from_id, text, media_paths, media_failed,
                                   diagnostics if diagnostics["items"] or diagnostics["truncated"] else None,
                                   attachment_event=attachment_event,
                                   login_epoch=scope["login_epoch"] if scope else None,
                                   received_at=received_at)
    except Exception as error:
        # Never replace an actual text with a fallback placeholder after a
        # transient write failure. Replay retains and retries the original data.
        log("写入接收记录失败，本批游标保留（%s）" % type(error).__name__)
        return False


def _media_key(sub):
    """Use the same strict raw16/hex32/base64 parser as nested media.aes_key."""
    value = sub.get("aeskey")
    if not value:
        return None
    try:
        from .crypto import parse_aes_key
        return parse_aes_key(value)
    except (ValueError, TypeError):
        return None


def probe_token_invalid(store, baseurl, token):
    """-14 探活（P4）：用已保存的游标调一次 getupdates，只看是否 -14。

    不保存探活返回的任何东西（游标不动），消息会在正式轮询时正常投递。
    探活本身出错时按「未确认失效」处理（返回 False）。
    """
    buf = ""
    try:
        if os.path.exists(store.buf_path):
            with open(store.buf_path, encoding="utf-8") as f:
                buf = f.read().strip()
    except OSError:
        pass
    body = {"get_updates_buf": buf,
            "base_info": {"channel_version": "2.4.8", "bot_agent": "Muse"}}
    try:
        resp = http_json("POST", baseurl + "/ilink/bot/getupdates",
                         auth_headers(token), body, timeout=15)
    except Exception:
        log("登录凭据探活失败，未确认失效，请检查网络。")
        return False
    return is_token_invalid(resp)


def _token_counts(store):
    counts = getattr(store, "_token_send_counts", None)
    if counts is None:
        counts = {}
        store._token_send_counts = counts
    return counts


def _touch_flusher_heartbeat(store):
    """刷新 flusher 心跳（二次审查 P1-1）。

    内容是 epoch 秒，原子写。flusher 每轮开头、每个发送单元开头、
    以及长操作内部（分片回调、媒体上传每次尝试前）都会调用——任何
    单次阻塞调用都有超时（最长 CDN 上传 60s），所以健康线程的心跳
    间隔远小于 hook 的 120s 判死阈值；心跳真过期 = 线程死或卡死。
    写失败不许影响发送主流程，吞掉。
    """
    try:
        atomic_write_text(store.flusher_hb_path, "%d\n" % int(time.time()))
    except Exception:
        pass


def _mark_sent(store, sending_path, name):
    """把已认领任务移入 sent/ 并收紧权限（二次审查 P3-1）。

    worker 建的 pending 文件是 umask 0660（组可读），任务文件含回复
    全文与 context_token；serve 自己用 atomic_write 写的本就是 0600。
    凡是 os.replace 进 sent/ 的，一律 chmod 0600 对齐。
    """
    dst = os.path.join(store.sent_dir, name)
    os.replace(sending_path, dst)
    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass


def _job_enqueued_at(path, job):
    ts = job.get("enqueued_at")
    if isinstance(ts, (int, float)) and ts > 0:
        return float(ts)
    try:
        return os.path.getmtime(path)
    except OSError:
        return time.time()


_SEND_READY = "send_ready_v1"
_FINAL_INFLIGHT = "final_inflight_v1"
_API_ACCEPTED = "api_accepted_v1"
_EMBEDDED_SEND_AUTHORITY = "embedded_send_authority"


def _send_authority(job):
    return job.get("login_epoch"), job.get(_EMBEDDED_SEND_AUTHORITY)


def _conflicting_bound_authority(left, right):
    if not isinstance(right, dict):
        return False
    left_scope, right_scope = _send_authority(left), _send_authority(right)
    return any(left_scope) and any(right_scope) and left_scope != right_scope


def _embedded_send_authority(recipient, token):
    # Standalone callers may send without a login session. Persist a verifier
    # for their authority so legacy unbound progress cannot pass as a retry.
    authority = json.dumps([recipient, token], separators=(",", ":"))
    return hashlib.sha256(authority.encode("ascii")).hexdigest()


def _delivery_uncertain(job):
    state = job.get("delivery_state")
    if job.get("delivery_outcome") == "unknown":
        return True
    if state == _API_ACCEPTED:
        return not _accepted_envelope(job)
    if state == _SEND_READY:
        return bool((job.get("attempts") or job.get("chunks_done"))
                    and not any(_send_authority(job)))
    if state not in (None, "prepared"):
        return True
    # Old attempts recorded an entire send flow, without a final POST boundary.
    return bool(job.get("attempts") or job.get("chunks_done"))


def _accepted_envelope(job):
    return (job.get("delivery_state") == _API_ACCEPTED and
            (bool(job.get("media_path")) or
             job.get("chunks_done") == len(split_text(job.get("text") or ""))))


def _fail_job(store, sending_path, name, job, reason, outcome=None):
    """把已认领的任务移入 failed/ 并记录原因。"""
    # Shared admission fence: only local durable bookkeeping belongs here.
    # All HTTP has already returned; no provider operation holds this lock.
    with message_receipt_lock(store):
        failed_path = os.path.join(store.failed_dir, name)
        first_failure = not os.path.lexists(failed_path)
        if first_failure:
            # For split text the outcome describes the unresolved suffix.
            job["delivery_outcome"] = outcome or ("unknown" if _delivery_uncertain(job)
                                                  else "proven_unsent")
            job["failed_reason"] = reason
            job["failed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            atomic_write_json(failed_path, job)
        try:
            os.unlink(sending_path)
        except OSError:
            pass
    if first_failure:
        log("任务进死信 failed/: %s" % reason, job=name)


def _return_to_pending(store, sending_path, pending_path, job):
    """把已认领的任务连同退避状态写回 pending/。"""
    if job.get("delivery_state") != _SEND_READY or _delivery_uncertain(job):
        raise ValueError("send outcome requires reconciliation before requeue")
    atomic_write_json(pending_path, job)
    try:
        os.unlink(sending_path)
    except OSError:
        pass


def _job_schema_error(job):
    if not isinstance(job, dict):
        return "task must be an object"
    for field in ("text", "media_path", "to_user_id", "context_token", "client_key"):
        if field in job and not isinstance(job[field], str):
            return "%s must be text" % field
    epoch, embedded = _send_authority(job)
    if "login_epoch" in job and (not isinstance(epoch, str) or not re.fullmatch(r"[0-9a-f]{32}", epoch)):
        return "invalid login epoch"
    if _EMBEDDED_SEND_AUTHORITY in job and (
            not isinstance(embedded, str) or not re.fullmatch(r"[0-9a-f]{64}", embedded) or epoch):
        return "invalid embedded send authority"
    for field in ("attempts", "chunks_done"):
        value = job.get(field, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return "%s must be a nonnegative integer" % field
    for field in ("enqueued_at", "next_attempt_at"):
        if field not in job:
            continue
        value = job[field]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            return "%s must be a finite nonnegative timestamp" % field
    for field in ("merged_from", "covers_message_ids"):
        if field in job and (not isinstance(job[field], list) or
            any(not isinstance(v, (str, int)) or isinstance(v, bool) for v in job[field])):
            return "%s must be an ID list" % field
    if not job.get("media_path") and job.get("chunks_done", 0) > len(split_text(job.get("text", ""))):
        return "confirmed chunk progress exceeds text length"
    return None


def _list_pending(store):
    """读 pending 任务并按 enqueued_at 排序（P1）。

    审查第 12 项：逐文件兜底——单个坏文件（不可读、JSON 损坏、顶层不是
    dict、名为 *.json 的目录）直接改名移入 failed/ 并记原因，绝不让一个
    坏文件堵住整个发送通道，也不在原地每轮重试。load_json 本身吞了
    FileNotFoundError/JSONDecodeError 并返回 default，所以这里先自己把
    原文读出来验一遍，坏的才走隔离。
    """
    try:
        names = [f for f in os.listdir(store.pending_dir) if f.endswith(".json")]
    except OSError:
        return []
    jobs = []
    for name in names:
        path = os.path.join(store.pending_dir, name)
        try:
            job = None
            if os.path.isfile(path):
                try:
                    import json as _json
                    with open(path, encoding="utf-8") as f:
                        job = _json.load(f)
                except Exception:
                    job = None
            schema_error = _job_schema_error(job) if isinstance(job, dict) else "not an object"
            if schema_error:
                log("invalid outbox task: %s" % schema_error, job=name)
            if not isinstance(job, dict) or schema_error:
                # 宽限期：文件太新可能是 worker 正在写（非原子写一半），
                # 本轮先跳过，下轮再判，避免误杀在写任务。
                try:
                    if not isinstance(job, dict) and time.time() - os.path.getmtime(path) < 10:
                        log("任务文件暂不可解析且较新，本轮跳过（可能在写）",
                            job=name)
                        continue
                except OSError:
                    continue
                quarantine = os.path.join(
                    store.failed_dir,
                    name[:-5] + ".corrupt-" +
                    time.strftime("%Y%m%d%H%M%S") + ".json")
                try:
                    # Malformed failed evidence is also conservatively unknown.
                    # Serialize this alternate failed/ publication path too.
                    with message_receipt_lock(store):
                        os.replace(path, quarantine)
                        if os.path.isfile(quarantine):
                            os.chmod(quarantine, 0o600)
                    log("任务文件损坏，已隔离到 failed/: %s" % quarantine,
                        job=name)
                except OSError as e:
                    log("任务文件损坏且隔离失败，本轮跳过: %s" % e, job=name)
                continue
        except OSError as e:
            log("读取任务文件时异常，本轮跳过: %s" % e, job=name)
            continue
        jobs.append((_job_enqueued_at(path, job), name, job))
    jobs.sort(key=lambda x: (x[0], x[1]))
    return jobs


def _ordinary_original_blocked(store, name, job):
    """Leave old original jobs and their already split captions untouched."""
    from .attachment_runtime import is_catalog_original_path
    blocked = is_catalog_original_path(store, job.get("media_path"))
    if not blocked and name.endswith("_caption.json"):
        parent = name[:-len("_caption.json")] + ".json"
        for directory in (store.pending_dir, store.sending_dir, store.sent_dir, store.failed_dir):
            path = os.path.join(directory, parent)
            if not os.path.exists(path):
                continue
            original = load_json(path)
            if not isinstance(original, dict):
                raise ValueError("caption parent requires manual reconciliation")
            if is_catalog_original_path(store, original.get("media_path")):
                blocked = True
                break
        registry_path = os.path.join(store.state_dir, "reply_batches", parent)
        if not blocked and os.path.exists(registry_path):
            registry = load_json(registry_path)
            if not isinstance(registry, dict) or not isinstance(registry.get("job"), dict):
                raise ValueError("caption registry requires manual reconciliation")
            blocked = is_catalog_original_path(store, registry["job"].get("media_path"))
    if blocked:
        log("catalog original requires attachment ID reply; ordinary task retained", job=name)
    return blocked


def _split_caption(store, name, job):
    """P3 + 审查第 4 项：把媒体任务的配文拆成独立文本任务。

    历史问题：旧实现只把配文写进 pending 就立刻发送媒体，配文实际要等
    下一轮 flush 才发（图先到、说明后到），与注释/文档写的「排在媒体
    之前」正好相反。现在返回 (处理后的 job, 配文任务名, 配文 job|None)：
    配文 job 非 None 表示本轮刚拆出、由 _deliver_claimed 在同一次流程里
    先认领发出；配文名为 None 表示本任务没有配文。job 已拆过
    （caption_split）或配文任务已存在于任一目录时配文 job 为 None，
    但仍返回配文名——调用方据此查配文的实际状态（sent/pending/failed）
    决定媒体是发、是等、还是跟着进死信，任何情况下都不抢跑。

    配文任务文件名 <原任务名去 .json>_caption.json；只创建一次。
    """
    if _ordinary_original_blocked(store, name, job):
        raise ValueError("catalog originals require attachment ID reply")
    base = name[:-5] if name.endswith(".json") else name
    cap_name = base + "_caption.json"
    if job.get("caption_split"):
        return job, cap_name, None
    caption = job.get("text") or ""
    if not caption:
        return job, None, None
    job = dict(job)
    job["text"] = ""
    job["caption_split"] = True
    for d in (store.pending_dir, store.sending_dir, store.sent_dir,
              store.failed_dir):
        if os.path.exists(os.path.join(d, cap_name)):
            return job, cap_name, None
    cap_job = {
        "to_user_id": job.get("to_user_id") or "",
        "text": caption,
        "context_token": job.get("context_token") or "",
        "message_id": job.get("message_id"),
        "kind": "caption",
        "enqueued_at": _job_enqueued_at(
            os.path.join(store.sending_dir, name), job),
    }
    # Preserve observation times through caption splitting. Queue identity,
    # coverage and delivery decisions remain unchanged.
    for field in ("received_at", "worker_started_at", "login_epoch", _EMBEDDED_SEND_AUTHORITY):
        if field in job:
            cap_job[field] = job[field]
    return job, cap_name, cap_job


def _is_mergeable_text(name, job):
    """机械合并候选：纯文本、未尝试过、无分片进度、非配文任务。"""
    if name.endswith("_caption.json") or job.get("kind") == "caption":
        return False
    if job.get("backend_v1") or job.get("media_path") or job.get("client_key") or job.get("merged_from"):
        return False
    if job.get("delivery_state") is not None:
        return False
    if int(job.get("attempts") or 0) != 0:
        return False
    if int(job.get("chunks_done") or 0) != 0:
        return False
    return bool((job.get("text") or "").strip())


def _trace_delivery(stage, name, job, started_at=None, chunks_done=None,
                    chunks_total=None):
    """Best-effort timing only; never serialize reply bodies or credentials.

    ``api_accepted`` records an observed API acknowledgement, not phone receipt.
    Text acknowledgements are per chunk; elapsed time spans this send attempt
    (including any earlier chunks/pacing), not an individual HTTP round trip.
    """
    try:
        at = time.time()
        row = {"stage": stage, "at": at}
        job_id = name[:-5] if isinstance(name, str) and name.endswith(".json") else name
        try:
            row["job_id"] = safe_message_id(job_id)
        except (ValueError, TypeError):
            pass
        ids = job.get("covers_message_ids")
        if not isinstance(ids, (list, tuple)) or not ids:
            ids = [job.get("message_id")]
        message_ids = []
        for value in ids:
            try:
                mid = safe_message_id(value)
            except (ValueError, TypeError):
                continue
            if mid not in message_ids:
                message_ids.append(mid)
        row["message_ids"] = message_ids
        row["count"] = len(message_ids)
        for field in ("received_at", "worker_started_at", "enqueued_at"):
            value = job.get(field)
            if (not isinstance(value, bool) and isinstance(value, (int, float))
                    and math.isfinite(value) and value >= 0):
                row[field] = value
        for field in ("received_at", "worker_started_at", "enqueued_at"):
            if field in row:
                row["since_" + field[:-3] + "_ms"] = round(max(0, at - row[field]) * 1000, 3)
        if (not isinstance(started_at, bool) and isinstance(started_at, (int, float))
                and math.isfinite(started_at) and started_at >= 0):
            row["send_started_at"] = started_at
            row["attempt_elapsed_ms"] = round(max(0, at - started_at) * 1000, 3)
        for field, value in (("chunks_done", chunks_done), ("chunks_total", chunks_total)):
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                row[field] = value
        log("latency " + json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    except Exception:
        # Observability failures must not change delivery or retry decisions.
        pass


def _deliver_claimed(store, baseurl, token, counts, name, job,
                     sending_path, pending_path, enqueued_at, attempts, stop_event=None):
    """Send the remaining suffix while retaining an exact final POST boundary."""
    if _ordinary_original_blocked(store, name, job):
        return True
    if _delivery_uncertain(job):
        _fail_job(store, sending_path, name, job,
                  "unverified previous send; reconciliation required", "unknown")
        return True
    if _accepted_envelope(job):
        _mark_sent(store, sending_path, name)
        return True

    from .attachment_runtime import (
        AttachmentCallError, BudgetUnavailable, current_scope, send_budget, stage_progress,
    )

    to_user_id = job.get("to_user_id") or ""
    tok_key = job.get("context_token") or ""
    attempt_no = attempts + 1
    deadline = enqueued_at + MAX_JOB_AGE
    job.update(enqueued_at=enqueued_at, delivery_state=_SEND_READY)
    job.setdefault("client_key", name)
    budget = None
    started_at = None
    performed = False
    phase_write_failed = False
    session_required = (getattr(store, "_send_session_required", False) or
                        os.path.lexists(store.session_path))

    def check_scope(*, require_bound=False):
        nonlocal session_required
        try:
            session = load_json(store.session_path)
        except (OSError, ValueError):
            raise OperationAborted("epoch_mismatch") from None
        session_required = (session_required or isinstance(session, dict) or
                            os.path.lexists(store.session_path))
        expected_epoch, expected_embedded = _send_authority(job)
        try:
            if session_required:
                if (expected_embedded or not isinstance(session, dict)
                        or session.get("bot_token") != token
                        or session.get("ilink_user_id") != to_user_id):
                    raise OperationAborted("epoch_mismatch")
                epoch = session.get("login_epoch")
                if epoch is not None:
                    if ((expected_epoch is not None and expected_epoch != epoch)
                            or current_scope(store, to_user_id)["login_epoch"] != epoch):
                        raise OperationAborted("epoch_mismatch")
                    job["login_epoch"] = epoch
                elif expected_epoch is not None or require_bound:
                    # The attachment runtime may migrate an existing session
                    # during preparation. It must do so before any send.
                    raise OperationAborted("epoch_mismatch")
            else:
                embedded = _embedded_send_authority(to_user_id, token)
                if expected_epoch is not None or (expected_embedded and expected_embedded != embedded):
                    raise OperationAborted("epoch_mismatch")
                job[_EMBEDDED_SEND_AUTHORITY] = embedded
            if budget is not None:
                budget.check()
        except AttachmentCallError:
            raise OperationAborted("epoch_mismatch") from None

    def check(*, require_bound=False):
        if (stop_event is not None and stop_event.is_set()) or not os.path.exists(sending_path):
            raise OperationAborted("cancelled")
        if os.path.exists(store.needs_relogin_path):
            raise OperationAborted("epoch_mismatch")
        if time.time() >= deadline:
            raise OperationAborted("expired")
        if "backend_v1" in job:
            from .backend_state import managed_output_admitted
            try:
                admitted = managed_output_admitted(store, name, job)
            except (OSError, ValueError, sqlite3.Error, RecursionError):
                admitted = False
            if not admitted:
                raise OperationAborted("managed_output_not_admitted")
        check_scope(require_bound=require_bound)

    def write_phase(phase, **fields):
        nonlocal phase_write_failed
        updated = dict(job, delivery_state=phase, **fields)
        try:
            atomic_write_json(sending_path, updated)
        except OSError:
            # A rename may have published the new phase before fsync failed.
            # Recovery must inspect the file before choosing an outcome.
            phase_write_failed = True
            raise
        job.update(updated)

    def before(index, total):
        nonlocal performed, started_at
        check(require_bound=True)
        performed = budget.before(index, total) if budget is not None else True
        if performed:
            check()
            write_phase(_FINAL_INFLIGHT)
            if started_at is None:
                started_at = time.time()
                _trace_delivery("send_started", name, job, started_at=started_at)
            check()
        return performed

    def result(index, total, response):
        check_scope()
        if budget is not None:
            budget.result(index, total, response)
        if not resp_ok(response):
            return
        media = bool(job.get("media_path"))
        fields = {} if media else {"chunks_done": index + 1}
        write_phase(_API_ACCEPTED if index + 1 == total else _SEND_READY, **fields)
        if performed:
            counts[tok_key] = counts.get(tok_key, 0) + 1
            _trace_delivery("api_accepted", name, job, started_at=started_at,
                            chunks_done=None if media else index + 1,
                            chunks_total=None if media else total)
            _touch_flusher_heartbeat(store)

    def requeue(next_at, *, deferred=False):
        if max(time.time(), next_at) >= deadline:
            _fail_job(store, sending_path, name, job, "send deadline expired")
            return
        try:
            check_scope(require_bound=True)
        except OperationAborted as error:
            _fail_job(store, sending_path, name, job, "send authority lost: " + error.code)
            return
        job["next_attempt_at"] = next_at
        if deferred:
            job.update(budget_deferred=True, attempts=attempts)
        _return_to_pending(store, sending_path, pending_path, job)

    try:
        check()
        job["attempts"] = attempt_no
        atomic_write_json(sending_path, job)
        media_path = job.get("media_path") or ""
        if media_path:
            if not job.get("download_caution_checked"):
                from .attachment_caution import append_download_caution
                job["text"] = append_download_caution(job.get("text") or "", [
                    {"original_name": os.path.basename(media_path), "declared_type": None}])
                job["download_caution_checked"] = True
                atomic_write_json(sending_path, job)
            job, cap_name, cap_job = _split_caption(store, name, job)
            if cap_job is not None:
                cap_sending = os.path.join(store.sending_dir, cap_name)
                cap_pending = os.path.join(store.pending_dir, cap_name)
                cap_job["delivery_state"] = _SEND_READY
                atomic_write_json(cap_sending, cap_job)
                atomic_write_json(sending_path, job)
                if not _deliver_claimed(store, baseurl, token, counts,
                                        cap_name, cap_job, cap_sending,
                                        cap_pending, enqueued_at, 0, stop_event):
                    requeue(0)
                    return False
            if cap_name:
                cap_pending = os.path.join(store.pending_dir, cap_name)
                if os.path.lexists(os.path.join(store.failed_dir, cap_name)):
                    _fail_job(store, sending_path, name, job, "media caption requires review")
                    return True
                if (os.path.lexists(cap_pending) or
                        os.path.lexists(os.path.join(store.sending_dir, cap_name))):
                    cap_state = load_json(cap_pending) or {}
                    requeue(float(cap_state.get("next_attempt_at") or
                                  (time.time() + BACKOFFS[0])))
                    return True
            if not os.path.exists(media_path):
                _fail_job(store, sending_path, name, job, "media file missing")
                return True
            if counts.get(tok_key, 0) >= TOKEN_SEND_CAP:
                requeue(0, deferred=True)
                return True
            if _ordinary_original_blocked(store, name, job):
                return True
            check()
            budget = send_budget(store, to_user_id, token, tok_key, job["client_key"])
            check_scope(require_bound=True)
            if budget is not None and budget.prepare() == "accepted":
                result(0, 1, {"ret": 0})
                resp = {"ret": 0}
            else:
                progress = stage_progress(store, check)

                def media_progress(event):
                    if event["stage"] != "send_after":
                        progress(event)

                def heartbeat():
                    check()
                    _touch_flusher_heartbeat(store)

                resp = send_media_message(
                    baseurl, token, to_user_id, tok_key, media_path,
                    media_type_from_path(media_path), client_key=job["client_key"],
                    before_send=before, on_result=result, progress=media_progress,
                    heartbeat=heartbeat, **supervised_cdn_options(
                        store, job["client_key"], lambda: check(require_bound=True), deadline))
        else:
            start_chunk = int(job.get("chunks_done") or 0)
            if start_chunk == len(split_text(job.get("text") or "")):
                write_phase(_API_ACCEPTED)
                resp = {"ret": 0}
            else:
                budget = send_budget(store, to_user_id, token, tok_key, job["client_key"])
                resp = send_message(
                    baseurl, token, to_user_id, job.get("text") or "", tok_key,
                    start_chunk=start_chunk, client_key=job["client_key"],
                    pace=PACE_SECONDS, before_send=before, on_result=result,
                    max_chunks=max(0, TOKEN_SEND_CAP - counts.get(tok_key, 0)))

        if _accepted_envelope(job):
            _mark_sent(store, sending_path, name)
            log("回复获 API 接纳", job=name, attempt=attempt_no)
            if PACE_SECONDS > 0:
                time.sleep(PACE_SECONDS)
            return True
        if job["delivery_state"] == _FINAL_INFLIGHT:
            _fail_job(store, sending_path, name, job,
                      "final send result unconfirmed", "unknown")
            if is_token_invalid(resp) and probe_token_invalid(store, baseurl, token):
                mark_needs_relogin(store, "sendmessage -14 且探活 -14，token 确认失效")
                return False
            return True
        if isinstance(resp, dict) and resp.get("_deferred") is True:
            requeue(0, deferred=True)
            return True
        _fail_job(store, sending_path, name, job,
                  "send returned without durable confirmation", "unknown")
    except Exception as error:
        if budget is not None:
            try:
                budget.abort()
            except Exception:
                pass  # The ledger retains unresolved physical sends.
        if phase_write_failed:
            log("发送阶段回写未确认，保留待恢复记录", job=name)
            return True
        if _accepted_envelope(job):
            log("API 接纳已记录，待恢复归档", job=name)
            return True
        if (_delivery_uncertain(job) or
                isinstance(error, BudgetUnavailable) and error.code == "group_unknown"):
            _fail_job(store, sending_path, name, job,
                      "final send result unconfirmed", "unknown")
        elif isinstance(error, BudgetUnavailable):
            requeue(0, deferred=True)
        elif isinstance(error, OperationAborted):
            if stop_event is not None and stop_event.is_set():
                requeue(0)
            else:
                _fail_job(store, sending_path, name, job, "send authority lost: " + error.code)
        elif attempt_no >= MAX_ATTEMPTS:
            _fail_job(store, sending_path, name, job, "send preparation attempts exhausted")
        else:
            delay = BACKOFFS[min(attempt_no - 1, len(BACKOFFS) - 1)]
            requeue(time.time() + delay)
    return True


def _send_single(store, baseurl, token, counts, c, stop_event=None):
    """发送单个任务：额度复检 → 原子认领 → _deliver_claimed。

    返回 False 仅当 token 确认失效。
    """
    name, job = c["name"], c["job"]
    if _ordinary_original_blocked(store, name, job):
        return True
    # P3(b) 复检：预处理之后额度可能已被前面的发送单元吃满
    tok_key = job.get("context_token") or ""
    if counts.get(tok_key, 0) >= TOKEN_SEND_CAP:
        job["budget_deferred"] = True
        atomic_write_json(c["pending_path"], job)
        log("context_token 发送额度已满 (%d)，任务留队等新 token"
            % TOKEN_SEND_CAP, job=name)
        return True
    # P2：原子认领。文件已被移走（操作员/worker 介入）则跳过，不崩。
    try:
        os.replace(c["pending_path"], c["sending_path"])
    except FileNotFoundError:
        log("任务在认领前消失，跳过", job=name)
        return True
    except OSError as e:
        log("认领任务失败: %s" % e, job=name)
        return True
    return _deliver_claimed(store, baseurl, token, counts, name, job,
                            c["sending_path"], c["pending_path"],
                            c["enq"], int(job.get("attempts") or 0), stop_event)


def _archive_merge_member(store, name, job, anchor):
    alias = dict(job)
    alias["merged_into"] = anchor
    alias["delivery_state"] = "covered"
    atomic_write_json(os.path.join(store.sent_dir, name), alias)
    for directory in (store.sending_dir, store.pending_dir):
        try:
            os.unlink(os.path.join(directory, name))
        except FileNotFoundError:
            pass


def _send_merged_group(store, baseurl, token, counts, members, stop_event=None):
    """Persist the complete envelope BEFORE sending; never split after a send.

    The anchor retains the send outcome. Member aliases are queue coverage.
    """
    newest = members[-1]
    name = newest["name"]
    authority = _send_authority(newest["job"])
    if any(_send_authority(member["job"]) != authority for member in members):
        raise ValueError("conflicting send authority in merge group")
    claimed = []
    try:
        for member in members:
            os.replace(member["pending_path"], member["sending_path"])
            claimed.append(member)
    except OSError:
        for member in claimed:
            try:
                os.replace(member["sending_path"], member["pending_path"])
            except OSError:
                pass
        return True
    envelope = dict(newest["job"])
    envelope["text"] = "\n\n".join(m["job"].get("text", "") for m in members)
    envelope["client_key"] = "merged:" + name
    envelope["merged_from"] = [m["name"] for m in members]
    covers = []
    for member in members:
        ids = member["job"].get("covers_message_ids") or [member["job"].get("message_id")]
        for mid in ids:
            if mid is not None and str(mid) not in covers:
                covers.append(str(mid))
    envelope["covers_message_ids"] = covers
    envelope["enqueued_at"] = min(m["enq"] for m in members)
    envelope["delivery_state"] = _SEND_READY
    # A crash at any following point can discover this manifest and suppress
    # the remaining original members, even before their aliases were written.
    atomic_write_json(newest["sending_path"], envelope)
    for member in members[:-1]:
        _archive_merge_member(store, member["name"], member["job"], name)
    log("prepared durable merged reply (%d members)" % len(members), job=name)
    return _deliver_claimed(store, baseurl, token, counts, name, envelope,
                            newest["sending_path"], newest["pending_path"],
                            envelope["enqueued_at"], int(envelope.get("attempts", 0)), stop_event)


def flush_outbox(store, baseurl, token, stop_event=None):
    """把 outbox/pending/ 里的回复发出去（P1–P4 + 合并兜底语义）。

    先逐任务定性（死信/退避跳过/候选），再把候选里的连发纯文本任务
    按 enqueued_at 贪心分组（同收件人、组内跨度 ≤MERGE_WINDOW_SECONDS、
    最新任务入队满 MERGE_FRESH_SECONDS 才发），组 ≥2 时合并成一条发出；
    其余任务逐条发。返回 False 仅当确认 token 失效，run() 据此退出 serve；
    其余异常都逐单元吞掉记日志，绝不向上抛。
    """
    conflicting_anchors = _recover_sending(store)
    counts = _token_counts(store)
    last_ctx = load_json(store.last_ctx_path) or {}
    if not isinstance(last_ctx, dict):
        last_ctx = {}
    session = load_json(store.session_path)
    if not isinstance(session, dict):
        session = {}
    owner = session.get("ilink_user_id")
    now = time.time()

    # —— 预处理：逐任务定性，不产生发送副作用 ——
    candidates = []
    blocked_users = set()
    for enq, name, job in _list_pending(store):
        pending_path = os.path.join(store.pending_dir, name)
        sending_path = os.path.join(store.sending_dir, name)
        try:
            if "backend_v1" in job:
                from .backend_state import managed_output_admitted
                try:
                    admitted = managed_output_admitted(store, name, job)
                except (OSError, ValueError, sqlite3.Error, RecursionError):
                    admitted = False
                if not admitted:
                    log("managed output lacks durable admission; retained for review", job=name)
                    continue
            if _ordinary_original_blocked(store, name, job):
                continue
            terminal_paths = [os.path.join(directory, name)
                              for directory in (store.sent_dir, store.failed_dir)
                              if os.path.lexists(os.path.join(directory, name))]
            if terminal_paths:
                if any(_conflicting_bound_authority(job, load_json(path) or {})
                       for path in terminal_paths):
                    log("conflicting delivery copies require manual review", job=name)
                    blocked_users.add(job.get("to_user_id"))
                else:
                    os.unlink(pending_path)
                continue
            if name in conflicting_anchors or os.path.lexists(sending_path):
                blocked_users.add(job.get("to_user_id"))
                continue
            job["enqueued_at"] = enq
            attempts = int(job.get("attempts") or 0)
            if _delivery_uncertain(job) or _accepted_envelope(job):
                os.replace(pending_path, sending_path)
                if _accepted_envelope(job) and not _delivery_uncertain(job):
                    _mark_sent(store, sending_path, name)
                else:
                    _fail_job(store, sending_path, name, job,
                              "unverified previous send; reconciliation required", "unknown")
                continue
            if job.get("to_user_id") in blocked_users:
                continue
            # P1：次数/年龄到顶 → 死信
            if attempts >= MAX_ATTEMPTS or (now - enq) >= MAX_JOB_AGE:
                try:
                    os.replace(pending_path, sending_path)
                except OSError:
                    continue
                _fail_job(store, sending_path, name, job,
                          "attempts=%d age=%.0fs 超限" % (attempts, now - enq))
                continue
            # P1：退避未到点，跳过不试
            if float(job.get("next_attempt_at") or 0) > now:
                blocked_users.add(job.get("to_user_id"))
                continue
            # 内容校验：无效任务直接死信，不陪跑
            to_user_id = job.get("to_user_id") or ""
            if not to_user_id or (not (job.get("text") or "") and not (job.get("media_path") or "")):
                try:
                    os.replace(pending_path, sending_path)
                except OSError:
                    continue
                _fail_job(store, sending_path, name, job,
                          "任务无效：缺 to_user_id 或内容为空")
                continue
            # P3(c)：未尝试过的任务，若有更新的同用户 token 则升级
            if ((attempts == 0 or job.get("budget_deferred"))
                    and job.get("login_epoch") in (None, session.get("login_epoch"))):
                new_tok = last_ctx.get("context_token") or ""
                if (new_tok and last_ctx.get("to_user_id") == to_user_id
                        and new_tok != (job.get("context_token") or "")):
                    job["context_token"] = new_tok
                    job.pop("budget_deferred", None)
                    log("任务升级到最新 context_token", job=name)
            if owner and to_user_id != owner:
                os.replace(pending_path, sending_path)
                _fail_job(store, sending_path, name, job, "recipient differs from logged-in owner")
                continue
            candidates.append({"enq": enq, "name": name, "job": job,
                               "pending_path": pending_path,
                               "sending_path": sending_path})
        except Exception as e:
            log("处理任务时未预期异常（已隔离）: %s" % e, job=name)

    # —— 分组：可合并文本任务贪心成组；媒体/配文/已尝试任务各自成单元 ——
    # 审查第 5 项：任何非合并任务都先关闭正在攒的文本组——旧实现把非合并
    # 任务直接 append 成独立 unit 却不关组，后面的文本会跨过它并进前面的
    # 组，导致发送顺序被改（文本 B 越过中间的媒体和文本 A 合并先发）。
    units = []  # [(anchor_enq, [member, ...]), ...]
    group = []
    group_anchor = 0.0
    group_user = None

    def _close_group():
        nonlocal group, group_anchor, group_user
        if group:
            units.append((group_anchor, list(group)))
        group, group_anchor, group_user = [], 0.0, None

    for c in candidates:
        if _is_mergeable_text(c["name"], c["job"]):
            if (group and c["job"].get("to_user_id") == group_user
                    and _send_authority(c["job"]) == _send_authority(group[0]["job"])
                    and c["enq"] - group_anchor <= MERGE_WINDOW_SECONDS):
                group.append(c)
            else:
                _close_group()
                group, group_anchor = [c], c["enq"]
                group_user = c["job"].get("to_user_id")
        else:
            _close_group()
            units.append((c["enq"], [c]))
    _close_group()
    units.sort(key=lambda u: u[0])

    # —— 逐单元发送 ——
    blocked_users = set()
    for _anchor, members in units:
        if stop_event is not None and stop_event.is_set():
            return True
        newest = members[-1]
        recipient = newest["job"].get("to_user_id")
        if recipient in blocked_users:
            continue
        # P1-1：每个发送单元开头刷新心跳——一轮 flush 里排了很多任务时，
        # 轮与轮之间可能隔很久，单元级刷新保证健康线程的心跳不假过期。
        _touch_flusher_heartbeat(store)
        try:
            if len(members) >= 2:
                # 组内最新任务还太新：整组推迟一轮，等 worker 把这波写完
                if time.time() - newest["enq"] < MERGE_FRESH_SECONDS:
                    for m in members:
                        m["job"]["next_attempt_at"] = (
                            m["enq"] + MERGE_FRESH_SECONDS)
                        atomic_write_json(m["pending_path"], m["job"])
                    log("合并组最新任务未满 %ds，整组推迟到下一轮: %s"
                        % (MERGE_FRESH_SECONDS,
                           ", ".join(m["name"] for m in members)),
                        job=newest["name"])
                    blocked_users.add(recipient)
                    continue
                if not _send_merged_group(store, baseurl, token, counts, members, stop_event):
                    return False
            else:
                if not _send_single(store, baseurl, token, counts, members[0], stop_event):
                    return False
            if any(os.path.exists(m["pending_path"]) or os.path.exists(m["sending_path"])
                   for m in members):
                blocked_users.add(recipient)
        except Exception as e:
            blocked_users.add(recipient)
            log("发送单元未预期异常（已隔离）: %s" % e, job=newest["name"])
    from .attachment_runtime import flush_groups
    flush_groups(store, baseurl, token, stop_event)
    return True


def _acquire_lock(store):
    """P7：serve 单实例锁。拿到返回 True；已被占用返回 False。"""
    try:
        fh = open(store.lock_path, "w")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError):
        return False
    _lock_fhs.append(fh)
    store._cdn_guard_fds = (fh.fileno(),)
    return True


def _bot_lock_root():
    import pwd
    # Stable for the OS user even when separate launchers set different TMPDIRs.
    return os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local", "state", "wbridge", "bot-locks")


def _acquire_bot_lock(session, *, store=None):
    """Prevent two state directories in this user runtime polling one bot."""
    import hashlib
    import stat
    bot = session.get("ilink_bot_id") if isinstance(session, dict) else None
    if not bot:
        return True  # Historical sessions without bot identity retain legacy guard.
    root = _bot_lock_root()
    os.makedirs(root, mode=0o700, exist_ok=True)
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe bot lock directory")
    key = hashlib.sha256(str(bot).encode("utf-8")).hexdigest()
    fd = os.open(os.path.join(root, key + ".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    handle = os.fdopen(fd, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return False
    _lock_fhs.append(handle)
    if store is not None:
        guards = getattr(store, "_cdn_guard_fds", ())
        if guards:
            store._cdn_guard_fds = guards + (handle.fileno(),)
    return True


def _recover_sending(store):
    """Recover only between flush cycles, preserving canonical merge identity."""
    try:
        names = [n for n in os.listdir(store.sending_dir) if n.endswith(".json")]
    except OSError:
        return set()
    if not names:
        return set()
    conflicting_anchors = set()
    records = {}
    anchors = {}
    for directory in (store.sent_dir, store.failed_dir, store.pending_dir, store.sending_dir):
        try:
            directory_names = os.listdir(directory)
        except OSError:
            continue
        for name in directory_names:
            if not name.endswith(".json"):
                continue
            try:
                job = load_json(os.path.join(directory, name))
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict):
                continue
            records[name] = job
            members = job.get("merged_from")
            if isinstance(members, list) and job.get("client_key"):
                for member in members:
                    if isinstance(member, str) and member != name:
                        anchors[member] = name
    # Resolve member aliases first, while canonical envelopes still exist.
    for name in sorted(names, key=lambda n: n not in anchors):
        src = os.path.join(store.sending_dir, name)
        dst = os.path.join(store.pending_dir, name)
        anchor = None
        try:
            job = load_json(src)
            if not isinstance(job, dict):
                if os.path.lexists(dst):
                    log("conflicting delivery copies require manual review", job=name)
                else:
                    os.replace(src, dst)
                continue
            if _ordinary_original_blocked(store, name, job):
                continue
            anchor = anchors.get(name) or job.get("merged_into")
            terminal_paths = [os.path.join(directory, name)
                              for directory in (store.sent_dir, store.failed_dir)
                              if os.path.lexists(os.path.join(directory, name))]
            if any(_conflicting_bound_authority(job, load_json(path))
                   for path in terminal_paths):
                if anchor:
                    conflicting_anchors.add(anchor)
                log("conflicting delivery copies require manual review", job=name)
                continue
            if anchor:
                if anchor not in records:
                    _fail_job(store, src, name, job, "missing canonical merge envelope; manual review required")
                elif (_send_authority(job) != _send_authority(records[anchor])
                      or _conflicting_bound_authority(job, load_json(dst))):
                    conflicting_anchors.add(anchor)
                    log("conflicting merge authority requires manual review", job=name)
                else:
                    _archive_merge_member(store, name, job, anchor)
                continue
            if name in conflicting_anchors:
                continue
            if terminal_paths:
                # A terminal copy confirms which stale source may be removed.
                os.unlink(src)
                continue
            existing = load_json(dst)
            if isinstance(existing, dict) and _conflicting_bound_authority(existing, job):
                log("conflicting delivery copies require manual review", job=name)
                continue
            if _job_schema_error(job):
                _fail_job(store, src, name, job, "invalid interrupted send record", "unknown")
                continue
            if _delivery_uncertain(job):
                _fail_job(store, src, name, job,
                          "interrupted final send; reconciliation required", "unknown")
                continue
            if _accepted_envelope(job):
                _mark_sent(store, src, name)
                continue
            enqueued_at = _job_enqueued_at(src, job)
            if os.path.lexists(dst):
                if (_job_schema_error(existing) or _send_authority(existing) != _send_authority(job)
                        or any(existing.get(k) != job.get(k)
                        for k in ("client_key", "text", "media_path", "to_user_id"))):
                    log("conflicting delivery copies require manual review", job=name)
                    continue
                if _delivery_uncertain(existing):
                    _fail_job(store, src, name, existing,
                              "uncertain pending copy; reconciliation required", "unknown")
                    continue
                if _accepted_envelope(existing):
                    atomic_write_json(src, existing)
                    _mark_sent(store, src, name)
                    continue
                pending = dict(existing)
                enqueued_at = min(enqueued_at, _job_enqueued_at(dst, existing))
                pending["chunks_done"] = max(int(existing.get("chunks_done") or 0), int(job.get("chunks_done") or 0))
                pending["attempts"] = max(int(existing.get("attempts") or 0), int(job.get("attempts") or 0))
                pending["next_attempt_at"] = max(float(existing.get("next_attempt_at") or 0), float(job.get("next_attempt_at") or 0))
                job = pending
            else:
                job.setdefault("next_attempt_at", 0)
            job.update(delivery_state=_SEND_READY, enqueued_at=enqueued_at)
            atomic_write_json(dst, job)
            os.unlink(src)
            log("recovered interrupted delivery", job=name)
        except (OSError, ValueError, TypeError) as error:
            if isinstance(anchor, str):
                conflicting_anchors.add(anchor)
            log("delivery recovery pending: %s" % error, job=name)

    return conflicting_anchors


def _poll_response_bad(resp):
    """getupdates 响应是否属于「错误响应」（审查第 6 项）。

    非 dict、带 _raw（非 JSON 体）、或带非零 ret/errcode 的响应一律按
    轮询失败处理：走连续失败退避、不存游标。-14 不在此列，
    它有单独的确认流程。
    """
    if not isinstance(resp, dict):
        return True
    if "_raw" in resp:
        return True
    for k in ("ret", "errcode"):
        v = resp.get(k)
        if v is not None and v != 0 and v != -14:
            return True
    return False


def _run_backend_worker(dispatcher, stop_event):
    try:
        dispatcher.run(stop_event)
    except BaseException as error:
        log("后端调度异常（%s），停止服务；未决任务需核对" % type(error).__name__)
    finally:
        # Unexpected normal returns and BaseException must not leave a receiver
        # silently accepting work with no scheduler.
        stop_event.set()


def _cleanup_failure_capture(store):
    """Only an explicitly injected capture window can touch sample files."""
    try:
        capture = getattr(store, "failure_capture", None)
        if capture is not None:
            active = getattr(capture, "cleanup_enabled", None)
            if active is None:
                active = getattr(capture, "enabled", False)  # older injected helpers
            if active is True:
                capture.cleanup_expired()
    except Exception:
        pass


def run(store, baseurl, token, owner_id):
    """常驻收发主循环。返回 0 正常退出，1 异常退出。

    提速 A（2026-10-21 晚）：flush 已拆到独立 flusher 线程（见下方
    _flusher），主循环只管收消息。线程安全约定：
    - flush_outbox 的所有调用被 _flush_lock 严格串行化，本进程内同时
      只有一个 flusher 在跑；任务认领靠 pending→sending 原子 rename，
      天然只有一个认领者，与主循环写 inbox、worker 写 pending 并发安全。
    - 跨线程共享状态只有三处：store._token_send_counts（token 额度，
      只有 flusher 读写）；last_context.json（主循环原子写、flusher 读，
      读到的永远是完整文件）；NEEDS_RELOGIN 标记文件（任一侧确认
      token 失效时写，两个线程都会据此在数秒内收尾）。
    - flusher 在发送侧确认失效（-14 探活也 -14、flush_outbox 返回
      False）时置位 stop_event；主循环顶部每轮都查 stop_event 与
      NEEDS_RELOGIN，flusher 每轮查 stop_event，于是协同退出。
      _recover_sending 仍在主线程、flusher 启动之前执行。
    - flusher 监督（二次审查 P1-1）：审计发现旧结构里 flusher 线程
      若死于 _flush_once 兜不住的异常（BaseException、解释器级故障），
      没有任何人发现——主循环照常收消息、hook 只验进程存活、status
      照报运行中，回复会静默永停。双保险：(1) 主循环每轮查
      flusher.is_alive()，死了（且不在收尾）就进程内重启线程并记
      日志；(2) flusher 持续刷新 state/flusher_heartbeat，hook 在
      serve 进程活着但心跳 >120s 未更新时按宕机杀进程重拉，覆盖
      「线程卡在无超时路径上、is_alive 仍为真」的情况。
    """
    if not isinstance(owner_id, str) or not owner_id.strip():
        log("机主 ID 缺失，serve 拒绝启动；请重新确认登录会话")
        return 1
    if not _acquire_lock(store):
        log("serve 已有实例在运行（锁被占用），本实例退出")
        return 1
    current = load_json(store.session_path)
    if isinstance(current, dict) and (current.get("bot_token") != token or current.get("ilink_user_id") != owner_id):
        log("session changed before service lock; restart with current credentials")
        return 1
    # Managed backends are opt-in; validate before any network or recovery.
    from .backends.registry import load_config, preflight
    dispatcher = None
    try:
        config = load_config(store)
        if not _acquire_bot_lock(current, store=store):
            log("该 bot 已有另一个收件进程；请使用独立 bot 和状态目录")
            return 1
        if config is not None:
            from .attachment_runtime import ensure_identity
            from .dispatcher import Dispatcher
            preflight(store, config, current)
            # Managed backends share the outbox but skip attachment bootstrap.
            current = ensure_identity(store)
            dispatcher = Dispatcher(store, config, owner_id, current["ilink_bot_id"])
            dispatcher.acquire()
            store.managed_inbox_dir = dispatcher.inbox
            store._attachments_disabled = True
    except Exception as error:
        log("后端调度启动失败（%s）；运行状态保留" % type(error).__name__)
        return 1
    # 审查第 1 项：独占锁已拿到，先回收上次进程滞留在 sending/ 的任务
    # Preserve the old low-level embedding API that receives credentials as
    # arguments and has never had a persisted attachment-capable session.
    # Missing/corrupt state after a real cutover can never select this path.
    new_state_exists = any(os.path.lexists(os.path.join(store.state_dir, name)) for name in
        ("attachments_enabled.json", "attachments.sqlite3", "attachment-delivery.sqlite3"))
    new_state_exists = new_state_exists or os.path.lexists(os.path.join(store.base, "attachments"))
    legacy_embedded = (not os.path.lexists(store.session_path) and not new_state_exists)
    store._send_session_required = not legacy_embedded or isinstance(current, dict)
    if config is None and legacy_embedded:
        store._attachments_disabled = True
    if config is None and not legacy_embedded:
        from . import attachment_runtime as attachments
        try:
            attachments.initialize(store)
            attachments.ledger(store).recover()
        except Exception as error:
            # Keep receiving text/control, but never downgrade into sends with
            # a fresh in-memory budget if persistent accounting is unavailable.
            store._attachment_runtime_blocked = True
            log("附件发送账本不可用，新增发送保护暂停（%s）" % type(error).__name__)
        try:
            if getattr(store, "_attachment_runtime_blocked", False):
                raise attachments.AttachmentCallError("storage_invalid")
            files = attachments.catalog(store)
            cursor = None
            while True:
                recovered = files.recover(limit=1000, cursor=cursor)
                if not recovered.get("more"):
                    break
                cursor = recovered["next_cursor"]
            attachments.recover_admissions(store)
        except Exception as error:
            log("附件启动对账未完成（%s）；保留记录并继续文字接收" % type(error).__name__)
    _recover_sending(store)
    _cleanup_failure_capture(store)
    atomic_write_text(store.pid_path, str(os.getpid()))
    buf = ""
    if os.path.exists(store.buf_path):
        with open(store.buf_path, encoding="utf-8") as f:
            buf = f.read().strip()
    log("serve 启动，等待机主消息…")
    stop_event = threading.Event()
    flush_lock = threading.Lock()

    def _flush_once():
        """锁内跑一轮 flush。出 False 仅当 token 确认失效。"""
        with flush_lock:
            try:
                return flush_outbox(store, baseurl, token, stop_event)
            except CDNReapError:
                stop_event.set()
                log("CDN 执行者退出未确认，停止服务并保留发送状态")
                return True
            except Exception as e:
                # P2：flush 异常永不杀任何线程
                log("flush_outbox 未预期异常（已吞）: %s" % e)
                return True

    def _flusher():
        while not stop_event.wait(FLUSH_INTERVAL_SECONDS):
            if os.path.exists(store.needs_relogin_path):
                return
            # P1-1：每轮开头先打心跳。放在 flush 之前，这样一轮 flush
            # 跑得再久，hook 看到的也是「本轮开始时线程还活着」；轮内
            # 的长耗时由 flush_outbox 的单元级/操作级刷新续命。
            _touch_flusher_heartbeat(store)
            _cleanup_failure_capture(store)
            if not _flush_once():
                log("flusher 确认 token 失效，通知主循环收尾")
                stop_event.set()
                return

    def _start_flusher():
        t = threading.Thread(target=_flusher, name="wechat-flush",
                             daemon=True)
        t.start()
        return t

    flusher = _start_flusher()
    backend_thread = None
    if dispatcher is not None:
        backend_thread = threading.Thread(target=_run_backend_worker, args=(dispatcher, stop_event),
                                          name="wechat-backend", daemon=False)
        backend_thread.start()
    consec_failures = 0
    poll_timeout = 45
    try:
        while True:
            if stop_event.is_set():
                return 1
            if os.path.exists(store.needs_relogin_path):
                log("NEEDS_RELOGIN 存在，退出 serve。")
                return 1
            # P1-1 监督 (1)：flusher 死了且不在收尾 → 进程内重启。
            # 主循环每轮（每轮最长一轮长轮询）都会走到这里，线程死亡
            # 最迟在下轮轮询返回时被发现；卡死型故障由心跳路径兜底。
            # 重启前先回收 sending/：此刻能往 sending/ 放任务的只有刚
            # 死掉的 flusher（新线程还没起、主循环不认领），里面的任务
            # 必然是它没发完的遗留，移回 pending 由新线程接着发，
            # 语义与启动回收一致。
            if not flusher.is_alive():
                log("flusher 线程已死，回收在途任务并进程内重启"
                    "（回复发送曾中断）")
                _recover_sending(store)
                flusher = _start_flusher()
            url = baseurl + "/ilink/bot/getupdates"
            body = {"get_updates_buf": buf, "base_info": {"channel_version": "2.4.8", "bot_agent": "Muse"}}
            try:
                resp = http_json("POST", url, auth_headers(token), body, timeout=poll_timeout)
            except Exception as e:
                consec_failures += 1
                delay = 30 if consec_failures >= 3 else 2
                log("getupdates 出错，%d 秒后重试 (连续失败 %d 次，%s)"
                    % (delay, consec_failures, type(e).__name__))
                time.sleep(delay)
                continue
            # 审查第 6 项：先判形状再取字段（旧实现先 .get 后判 dict，
            # 服务端返回 JSON 数组能直接打崩 serve）；错误响应与连接
            # 异常同等对待——计数、退避、不存游标、不 flush。
            if _poll_response_bad(resp) and not is_token_invalid(resp):
                consec_failures += 1
                delay = 30 if consec_failures >= 3 else 2
                log("getupdates 返回异常响应，%d 秒后重试 (连续失败 %d 次)"
                    % (delay, consec_failures))
                time.sleep(delay)
                continue
            try:
                suggested = int(resp.get("longpolling_timeout_ms") or 0)
                if suggested > 0:
                    poll_timeout = min(suggested // 1000 + 10, 120)
            except (TypeError, ValueError):
                pass
            if is_token_invalid(resp):
                # -14 也可能是限流：先暂停 5 分钟重试一次，仍失败才判 token 死亡
                log("收到 -14，暂停 5 分钟后重试一次…")
                time.sleep(300)
                try:
                    resp = http_json("POST", url, auth_headers(token), body, timeout=poll_timeout)
                except Exception:
                    resp = {}
                if is_token_invalid(resp):
                    mark_needs_relogin(store, "getupdates 返回 -14，token 失效")
                    log("token 确认失效，已写 NEEDS_RELOGIN 标记，退出。")
                    return 1
                if _poll_response_bad(resp):
                    continue  # 重试后仍是坏响应：下轮按失败计数处理
            # P2 + 审查第 7 项：整批消息全部落 inbox 后，才保存新游标；
            # 任一消息记录落盘失败（handle_incoming 返回 False 或抛出
            # 未被它兜住的异常），本批不保存游标，消息下轮重新投递。
            batch_ok = True
            messages = resp.get("msgs")
            if messages is None:
                messages = []
            elif not isinstance(messages, list):
                # A schema-invalid batch is acknowledged only after its raw
                # contents are durably quarantined and a visible status exists.
                batch_ok = _quarantine_incoming(store, resp, "msgs_not_array", reference_gap=True)
                messages = []
            from .attachment_runtime import reference_continuity_active
            for msg in messages:
                try:
                    if handle_incoming(store, msg, owner_id) is False:
                        batch_ok = False
                        log("消息记录落盘失败，本批游标不推进")
                except Exception as e:
                    batch_ok = False
                    log("处理消息出错，本批游标不推进（%s）" % type(e).__name__)
                if not batch_ok and reference_continuity_active(store):
                    # Later events must not leapfrog an unacknowledged event.
                    break
            new_buf = resp.get("get_updates_buf")
            if new_buf is not None and not isinstance(new_buf, str):
                _quarantine_incoming(store, resp, "cursor_not_string")
                batch_ok = False  # There is no safe usable cursor to advance to.
            if batch_ok and new_buf:
                try:
                    atomic_write_text(store.buf_path, new_buf)
                    buf = new_buf  # Never advance in memory before persistence.
                except Exception as e:
                    batch_ok = False
                    log("写入轮询游标失败，保留旧游标（%s）" % type(e).__name__)
            if not batch_ok:
                consec_failures += 1
                delay = 30 if consec_failures >= 3 else 2
                log("本批尚未安全接收，%d 秒后重试 (连续失败 %d 次)"
                    % (delay, consec_failures))
                time.sleep(delay)
                continue
            consec_failures = 0
            # 提速 A：发送已拆给 flusher 线程，主循环不再调用 flush。
    except KeyboardInterrupt:
        log("收到中断，退出 serve。")
        return 0
    finally:
        # 通知 flusher 收尾并等它退出（daemon 线程，超时也不挂死主流程）
        stop_event.set()
        flusher.join(timeout=10)
        if backend_thread is not None:
            # v1 driver.close is bounded to 30s. This non-daemon worker keeps
            # Python alive if a broken driver exceeds that contract; do not
            # silently abandon cleanup and leave provider children running.
            backend_thread.join(timeout=35)
            if backend_thread.is_alive():
                log("后端清理超出30秒约定；保留进程等待清理，未确认停止")
        try:
            os.remove(store.pid_path)
        except OSError:
            pass
