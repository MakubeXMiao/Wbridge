"""命令行入口：login / wait-login / serve / send / status。"""

import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
import stat
import json
import os
import sqlite3
import sys
import time
from types import SimpleNamespace
import urllib.parse
import uuid

from . import __version__
from .ilink import (
    DEFAULT_API, QR_MAX_REFRESH, auth_headers, fetch_qrcode, http_json,
    is_token_invalid, resp_ok, send_message, app_headers,
)
from .media import media_type_from_path, send_media_message
from .serve import probe_token_invalid
from .serve import run as serve_run
from .store import (
    RELOGIN_NOTIFIED_PATH, Store, atomic_write_json, load_json,
    mark_needs_relogin,
)


def get_store():
    base = os.environ.get("WECHAT_BRIDGE_DIR",
                          os.path.join(os.path.expanduser("~"), "workspace", "wechat-bridge"))
    return Store(base)


def _pending_setup(store):
    from .onboarding import setup_pending
    if setup_pending(store.state_dir):
        print("此目录的首次设置尚未完成。请运行 doctor，沿用原 setup 参数续办，不要重新绑定。")
        return True
    return False


def cmd_login(args):
    try:
        store = get_store()
        with _login_lock(store):
            if _pending_setup(store):
                return 1
            qrcode, _ = fetch_qrcode(
                lambda obj: atomic_write_json(store.qr_path, obj),
                store.qr_img_path,
            )
    except Exception:
        print("生成二维码失败，请确认服务和其他登录已停止，检查目录权限后重试。")
        return 1
    if not qrcode:
        return 1
    print("二维码已保存到数据目录的 qrcode.png（默认 ~/workspace/wechat-bridge，可用 WECHAT_BRIDGE_DIR 指定）。")
    print("请用手机微信扫码，扫完后运行: python3 -m wechat_bridge wait-login")
    return 0


@contextmanager
def _login_lock(store):
    """与 serve 共用锁，整个确认流程不允许运行中的服务重绑凭据。"""
    with open(store.lock_path, "a") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("serve 正在运行或另一个登录正在确认；请先停止服务再登录。")
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _valid_session(session):
    return (isinstance(session, dict)
            and isinstance(session.get("bot_token"), str)
            and bool(session["bot_token"].strip())
            and isinstance(session.get("ilink_user_id"), str)
            and bool(session["ilink_user_id"].strip()))


def _has_account_state(store):
    """只检查是否存在账号数据；不清空、不迁移任何现有状态。"""
    for name in os.listdir(store.state_dir):
        if name == "qr.json":
            continue
        path = os.path.join(store.state_dir, name)
        if name == "media_usage_clients":
            from .media_retention import client_pins_are_control_files
            if client_pins_are_control_files(path):
                continue
        # Hook 在首登前也会取收件锁；仅明确、空的常规锁文件可忽略。
        if (name in ("serve.lock", "message_receipts.lock", "media_usage.lock")
                and os.path.isfile(path) and not os.path.islink(path)
                and os.path.getsize(path) == 0):
            continue
        # Store 会预建空的 received/quarantine 等目录，它们不是旧账号数据。
        if os.path.isdir(path) and not os.path.islink(path) and not os.listdir(path):
            continue
        return True
    return any(os.listdir(path) for path in (
        store.inbox_dir, store.pending_dir, store.sending_dir,
        store.sent_dir, store.failed_dir, store.media_dir))


def _relogin_notice_path(store):
    """Keep a new bot login from clearing another instance's Hook notice."""
    config = load_json(os.path.join(store.state_dir, "backends.json"), {})
    if isinstance(config, dict) and config:
        legacy = config.get("legacy_state_dir")
        backends = config.get("backends")
        if (isinstance(backends, dict) and "muse" in backends and isinstance(legacy, str)
                and os.path.isabs(legacy)):
            return os.path.join(legacy, "wechat_relogin_notified")
        return os.path.join(store.state_dir, "wechat_relogin_notified")
    historical = os.path.join(os.path.expanduser("~"), "workspace", "wechat-bridge")
    if os.path.realpath(store.base) == os.path.realpath(historical):
        return RELOGIN_NOTIFIED_PATH
    return os.path.join(store.state_dir, "wechat_relogin_notified")


def _save_login_session(store, session):
    if not _valid_session(session):
        print("登录响应缺少有效 bot_token 或机主 ID，未保存会话。")
        return False
    previous = load_json(store.session_path)
    if previous:
        same_owner = (_valid_session(previous)
                      and previous["ilink_user_id"] == session["ilink_user_id"])
        old_bot = previous.get("ilink_bot_id") if isinstance(previous, dict) else None
        new_bot = session.get("ilink_bot_id")
        if not same_owner or (old_bot and new_bot and old_bot != new_bot):
            print("当前目录属于其他或无法确认的账号；请停止服务，并为新账号设置独立 WECHAT_BRIDGE_DIR。现有状态已保留。")
            return False
    elif _has_account_state(store):
        print("当前目录已有无法确认归属的运行数据；请停止服务，并使用独立 WECHAT_BRIDGE_DIR。现有状态已保留。")
        return False
    # Authentication generation is independent of the token and rotates only
    # after a successful login, never on ordinary process restart.
    session = dict(session, login_epoch=uuid.uuid4().hex,
        attachment_runtime_id=(previous or {}).get("attachment_runtime_id") or uuid.uuid4().hex)
    atomic_write_json(store.session_path, session)
    for path in (store.qr_path, store.needs_relogin_path, _relogin_notice_path(store)):
        try:
            os.remove(path)
        except OSError:
            pass
    return True


def cmd_wait_login(args):
    try:
        store = get_store()
        with _login_lock(store):
            if _pending_setup(store):
                return 1
            return _wait_login_locked(args, store)
    except Exception:
        print("扫码确认未完成，请检查数据目录权限、二维码和登录锁，确认服务已停止再重试。")
        return 1


def _qr_matches(store, qr):
    if "image_sha256" not in qr:
        return True  # Legacy records predate paired publication.
    try:
        fd = os.open(store.qr_img_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
                    and not info.st_mode & 0o077 and 0 < info.st_size <= 1 << 20
                    and hashlib.sha256(stream.read((1 << 20) + 1)).hexdigest() == qr["image_sha256"])
    except OSError:
        return False


def _wait_login_locked(args, store, *, save_session=None, check_setup=None, refresh_qr=None):
    save_session = save_session or _save_login_session
    retry = "沿用原 setup 参数加 --resume --scan" if check_setup else "重新运行 login"

    qr = load_json(store.qr_path)
    if not isinstance(qr, dict) or not isinstance(qr.get("qrcode"), str) or not qr["qrcode"].strip():
        print("没有待扫码的二维码，请先运行: python3 -m wechat_bridge login")
        return 1
    if not _qr_matches(store, qr):
        print("二维码与登录记录不匹配，请重新运行 login 后扫码。")
        return 1
    qrcode = qr["qrcode"]
    api = qr.get("api") or DEFAULT_API
    refresh_left = QR_MAX_REFRESH
    deadline = time.time() + 600
    print("等待扫码确认（最长 10 分钟，二维码过期自动刷新 %d 次）…" % QR_MAX_REFRESH)
    while time.time() < deadline:
        url = api + "/ilink/bot/get_qrcode_status?qrcode=" + urllib.parse.quote(qrcode, safe="")
        try:
            resp = http_json("GET", url, app_headers(), None, timeout=45)
        except Exception:
            print("扫码状态请求失败，2 秒后重试。若持续失败请检查网络。")
            time.sleep(2)
            continue
        if not isinstance(resp, dict):
            # 二次审查 P3-5：服务端偶发返回 JSON 数组体，旧实现下一行
            # resp.get(...) 直接 AttributeError 把 wait-login 打崩。
            # 按轮询失败处理：记一笔、等 2 秒继续，dict 行为完全不变。
            print("扫码状态响应格式异常，2 秒后重试。")
            time.sleep(2)
            continue
        if check_setup is not None:
            check_setup()
        status = resp.get("status")
        if status == "expired" and refresh_left > 0:
            refresh_left -= 1
            print("二维码已过期，自动刷新（剩余 %d 次）…" % refresh_left)
            if refresh_qr is not None:
                qrcode = refresh_qr()
            else:
                qrcode, _ = fetch_qrcode(
                    lambda obj: atomic_write_json(store.qr_path, obj), store.qr_img_path,
                )
            if not qrcode:
                print("刷新二维码失败，请检查网络和目录权限后%s。" % retry)
                return 1
            api = DEFAULT_API
            print("新二维码已保存到数据目录的 qrcode.png，请重新扫码。")
            continue
        if status == "wait":
            pass
        elif status == "scaned":
            print("已扫码，等待在手机上确认…")
        elif status == "confirmed":
            session = {
                "bot_token": resp.get("bot_token"),
                "baseurl": resp.get("baseurl") or DEFAULT_API,
                "ilink_bot_id": resp.get("ilink_bot_id"),
                "ilink_user_id": resp.get("ilink_user_id"),
                "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if not save_session(store, session):
                return 1
            print("登录成功，会话已保存到本地受限权限文件。")
            return 0
        elif status == "expired":
            print("二维码已过期且刷新次数用完，请%s。" % retry)
            return 1
        elif status == "need_verifycode":
            print("当前版本不支持提交手机验证码，本次登录已停止。请勿反复扫码或分享验证码。")
            return 1
        elif status == "verify_code_blocked":
            print("验证次数已受限，请停止重试并按手机提示处理。")
            return 1
        elif status == "scaned_but_redirect":
            host = resp.get("redirect_host")
            if not isinstance(host, str) or not host.strip():
                print("扫码重定向响应格式异常，请%s。" % retry)
                return 1
            api = host if host.startswith("http") else "https://" + host
            if check_setup is not None:
                from .onboarding import check_login_url
                check_login_url(api)
            print("扫码服务已重定向，继续等待确认。")
            continue
        elif status == "binded_redirect":
            # 审查第 8 项：带 bot_token 时与 confirmed 一样落盘保存会话。
            # 旧实现只打印「已绑定」就返回，会出现命令行说已登录、
            # serve 却拿不到会话的自相矛盾状态。
            if resp.get("bot_token"):
                session = {
                    "bot_token": resp.get("bot_token"),
                    "baseurl": resp.get("baseurl") or api,
                    "ilink_bot_id": resp.get("ilink_bot_id"),
                    "ilink_user_id": resp.get("ilink_user_id"),
                    "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                if not save_session(store, session):
                    return 1
                print("该 Bot 已绑定到当前实例，会话已保存。")
                return 0
            previous = load_json(store.session_path)
            same_owner = (_valid_session(previous)
                          and resp.get("ilink_user_id") == previous["ilink_user_id"])
            old_bot = previous.get("ilink_bot_id") if isinstance(previous, dict) else None
            new_bot = resp.get("ilink_bot_id")
            if (not same_owner or (old_bot and new_bot and old_bot != new_bot)
                    or os.path.exists(store.needs_relogin_path)):
                print("已绑定响应没有新 token，且无法确认可沿用的同账号有效会话；请重新登录。")
                return 1
            print("该 Bot 已绑定到当前实例，无需重复登录（未返回新 token，沿用已有会话）。")
            return 0
        else:
            print("扫码状态暂时无法识别，继续等待确认。")
        time.sleep(1)
    print("等待超时（10 分钟），请%s。" % retry)
    return 1


def cmd_serve(args):
    store = get_store()
    if _pending_setup(store):
        return 1
    session = load_json(store.session_path)
    if not _valid_session(session):
        print("缺少有效登录凭据或机主 ID，请先运行 login / wait-login。")
        return 1
    if os.path.exists(store.needs_relogin_path):
        print("检测到 NEEDS_RELOGIN 标记，token 已失效，请重新扫码登录。")
        return 1
    from .backends.registry import BackendError, load_config, preflight
    try:
        backend_config = load_config(store)
        if backend_config is not None:
            preflight(store, backend_config, session)
    except BackendError as error:
        print("后端预检失败: %s" % error)
        return 1
    baseurl = (session.get("baseurl") or DEFAULT_API).rstrip("/")
    return serve_run(store, baseurl, session["bot_token"], session.get("ilink_user_id"))


def _backend_readonly_store():
    """Status must not create a new runtime directory as Store normally does."""
    base = os.path.abspath(os.environ.get(
        "WECHAT_BRIDGE_DIR", os.path.join(os.path.expanduser("~"), "workspace", "wechat-bridge")))
    state_dir = os.path.join(base, "state")
    return SimpleNamespace(base=base, state_dir=state_dir,
                           session_path=os.path.join(state_dir, "session.json"))


def _backend_database_status(store):
    path = os.path.join(store.state_dir, "backend_jobs.sqlite3")
    if not os.path.isfile(path):
        return {"database": "not_created", "jobs": {}}
    # URI mode=ro prevents accidental creation and SQL writes. Never read job,
    # approval or output payloads, which contain private user input.
    uri = "file:%s?mode=ro" % urllib.parse.quote(path, safe="/")
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as connection:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall()
        allowed = {"queued", "running", "waiting_approval", "cancelling", "succeeded",
                   "failed", "cancelled", "unknown", "cancel_requested"}
        counts = {}
        for status, count in rows:
            label = status if isinstance(status, str) and status in allowed else "unrecognized"
            counts[label] = counts.get(label, 0) + count
        return {"database": "available", "jobs": counts}
    except sqlite3.Error:
        return {"database": "unavailable_or_incompatible", "jobs": {}}


def cmd_backend_check(args):
    from .backends.registry import BackendError, load_config, preflight
    store = _backend_readonly_store()
    try:
        config = load_config(store)
        session = load_json(store.session_path) if config is not None else None
        result = preflight(store, config, session)
    except (BackendError, OSError, UnicodeError) as error:
        # Config validation errors deliberately contain no config values. Raw
        # filesystem errors may include private paths, so use a fixed message.
        detail = str(error) if isinstance(error, BackendError) else "cannot read saved WeChat identity"
        result = {"ok": False, "error": detail}
    result["state"] = _backend_database_status(store)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if result["ok"] and result["state"]["database"] != "unavailable_or_incompatible" else 1


_REVIEW_ARGS = {
    "output-review-capture": set(),
    "output-review-plan": {"output_id"},
    "output-review-import": {"plan_sha256"},
    "output-review-revoke": {"decision_id"},
    "output-abandon": {"output_id", "decision_id"},
}


def _cmd_output_review(args):
    from . import output_maintenance_profile as authority, output_review
    try:
        if args.action == "output-review-capture":
            result = {"window": authority.capture_writer(args.base)}
        elif args.action == "output-review-plan":
            result = output_review.plan_output(args.base, args.output_id)
        elif args.action == "output-review-import":
            result = {"decision_id": authority.import_decision(args.base, args.plan_sha256)}
        elif args.action == "output-review-revoke":
            authority.revoke_decision(args.base, args.decision_id)
            result = {"revoked": True}
        elif args.action == "output-abandon":
            result = output_review.abandon_output(args.base, args.output_id, args.decision_id)
        else:
            return 1
    except Exception as error:
        # Neither transcript nor process/SQLite/filesystem exception text is public.
        code = str(error) if isinstance(error, authority.ReviewError) else "output_review_unavailable"
        print(json.dumps({"ok": False, "error": code, "restart_authorized": False}))
        return 1
    print(json.dumps(dict(result, ok=True, restart_authorized=False), sort_keys=True))
    return 0


def cmd_backends(args):
    if args.action == "status":
        return cmd_backend_check(args)
    from .remote_inspect import RemoteInspectError, inspect_remote_task
    from .output_inspect import OutputInspectError, inspect_output
    base = _backend_readonly_store().base if args.base is None else args.base
    try:
        result = (inspect_output(base, args.output_id) if args.action == "output-inspect"
                  else inspect_remote_task(base, args.execution_id))
    except (RemoteInspectError, OutputInspectError) as error:
        result = {"ok": False, "error": str(error), "inspection_only": True}
        if args.action == "output-inspect":
            result["execution_allowed"] = False
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if result["ok"] else 1


def _send_target(store, session, args):
    ctx = load_json(store.last_ctx_path) or {}
    to_user_id = args.to or ctx.get("to_user_id") or session.get("ilink_user_id")
    context_token = args.context or ctx.get("context_token") or ""
    return to_user_id, context_token


def _handle_send_token_invalid(store, baseurl, session):
    """send 侧 -14（P4）：先探活，探活也 -14 才判失效，与 serve 行为一致。"""
    if probe_token_invalid(store, baseurl, session["bot_token"]):
        mark_needs_relogin(store, "send 返回 -14 且探活 -14，token 确认失效")
        print("token 失效，已写 NEEDS_RELOGIN 标记，请重新扫码。")
    else:
        print("发送返回 -14，但探活正常（可能限流），未标记失效，稍后再试。")
    return 1


def _cli_send_callbacks(stage, budget, observed):
    """Observe existing physical-send boundaries without adding retry state."""
    units = observed.setdefault(stage, {})

    def before(index, total):
        # The sender has not crossed its HTTP boundary while admission runs.
        # A rejected reservation/epoch check is therefore definitely unsent.
        units[index] = "proven_unsent"
        allowed = budget.before(index, total) if budget is not None else True
        units[index] = "accepted" if allowed is False else "submitting"
        return allowed

    def result(index, total, response):
        if budget is not None:
            budget.result(index, total, response)
        units[index] = "accepted" if resp_ok(response) else "unknown"
    return {"before_send": before, "on_result": result}


def _cli_send_result(store, operation_key, observed, current, *, failed=False, response=False):
    """Safe bounded diagnostics; API acceptance never means phone receipt."""
    units = observed.setdefault(current, {})
    if failed:
        if not units:
            units[0] = "unknown" if response else "proven_unsent"
        else:
            for index, state in list(units.items()):
                if state == "submitting":
                    units[index] = "unknown"
    elif not units:
        # A completed return can carry acceptance evidence without new calls.
        units[0] = "accepted"
    for stage, values in observed.items():
        counts = {state: list(values.values()).count(state)
                  for state in ("accepted", "unknown", "proven_unsent")}
        try:
            print("%s: accepted=%d unknown=%d proven_unsent=%d（accepted 仅指 API 接纳）" % (
                stage, counts["accepted"], counts["unknown"], counts["proven_unsent"]))
        except Exception:
            pass
        # Reuse the bounded diagnostic sink; no body, context or credentials.
        try:
            from .runtime_logs import append_supervision_event
            append_supervision_event(store.state_dir, dict(
                event="cli_send_result", operation_key=operation_key, stage=stage,
                **counts, observation="operation_snapshot", evidence_scope="api_not_phone"))
        except Exception:
            pass


def cmd_send(args):
    store = get_store()
    session = load_json(store.session_path)
    if not _valid_session(session):
        print("缺少有效登录凭据或机主 ID，请先运行 login / wait-login。")
        return 1
    if os.path.exists(store.needs_relogin_path):
        print("token 已失效，请重新扫码登录。")
        return 1
    if not args.text and not args.image and not args.file and not args.video:
        print("请用 --text / --image / --file / --video 指定内容。")
        return 1
    media_path = args.image or args.file or args.video
    from .attachment_runtime import is_catalog_original_path
    try:
        if media_path and is_catalog_original_path(store, media_path):
            print("受管原件及暂存文件须通过附件 ID 回传。")
            return 1
    except Exception:
        print("媒体路径无法安全核验。")
        return 1
    to_user_id, context_token = _send_target(store, session, args)
    baseurl = (session.get("baseurl") or DEFAULT_API).rstrip("/")
    # 每次新的 CLI 操作有独立身份；本次操作的配文和媒体也各自独立。
    operation_key = "cli:%s" % uuid.uuid4().hex
    print("本次操作: %s；新命令是新发送，不是同操作重试。" % operation_key, flush=True)
    from .attachment_runtime import send_budget, initialize
    budget = None
    observed = {}
    stage = "prepare"
    try:
        # CLI is a supported first entry point too. An old/unregistered
        # context has no proven balance and must not bypass cutover.
        initialize(store)
        if media_path:
            if not os.path.exists(media_path):
                _cli_send_result(store, operation_key, observed, "media", failed=True)
                print("文件不存在，未发送。")
                return 1
            from .attachment_caution import append_download_caution
            caption_text = append_download_caution(args.text or "", [
                {"original_name": os.path.basename(media_path), "declared_type": None}])
            # P3：配文先作为独立文本发（媒体函数不再发配文，避免重试重复发）
            # 审查第 8 项：配文响应也要判成败，旧实现完全不查。
            if caption_text:
                stage = "caption"
                budget = send_budget(store, to_user_id, session["bot_token"],
                                     context_token, operation_key + ":caption")
                options = _cli_send_callbacks(stage, budget, observed)
                resp = send_message(baseurl, session["bot_token"], to_user_id,
                                    caption_text, context_token,
                                    client_key=operation_key + ":caption", pace=0, **options)
                if is_token_invalid(resp):
                    _cli_send_result(store, operation_key, observed, stage, failed=True, response=True)
                    return _handle_send_token_invalid(store, baseurl, session)
                if not resp_ok(resp):
                    _cli_send_result(store, operation_key, observed, stage, failed=True, response=True)
                    print("配文未获 API 接纳；不要把新命令当作原操作重试。")
                    return 1
                _cli_send_result(store, operation_key, observed, stage)
            stage = "media"
            budget = send_budget(store, to_user_id, session["bot_token"],
                                 context_token, operation_key + ":media")
            options = _cli_send_callbacks(stage, budget, observed)
            if budget is not None:
                budget.prepare()
            resp = send_media_message(baseurl, session["bot_token"], to_user_id,
                                      context_token, media_path,
                                      media_type_from_path(media_path),
                                      client_key=operation_key + ":media", **options)
        else:
            stage = "text"
            budget = send_budget(store, to_user_id, session["bot_token"],
                                 context_token, operation_key + ":text")
            options = _cli_send_callbacks(stage, budget, observed)
            resp = send_message(baseurl, session["bot_token"], to_user_id,
                                args.text, context_token,
                                client_key=operation_key + ":text", pace=0, **options)
    except Exception:
        if budget is not None:
            try:
                budget.abort()
            except Exception:
                pass
        _cli_send_result(store, operation_key, observed, stage, failed=True)
        print("发送未完成；配文可能已接纳，结果不明单元不能自动重发。")
        return 1
    if is_token_invalid(resp):
        _cli_send_result(store, operation_key, observed, stage, failed=True, response=True)
        return _handle_send_token_invalid(store, baseurl, session)
    # 审查第 8 项：旧实现只查 -14，其余一律打印结果返回 0 ——服务端回
    # {"ret": -2} 也报「发送成功」。改用 resp_ok 与 serve 同一判据。
    if not resp_ok(resp):
        _cli_send_result(store, operation_key, observed, stage, failed=True, response=True)
        print("发送未获 API 接纳；本次操作需核对。")
        return 1
    _cli_send_result(store, operation_key, observed, stage)
    print("发送结果: API 已接纳；手机实收需另行确认。")
    return 0


def cmd_status(args):
    store = get_store()
    status_unavailable = False
    session = load_json(store.session_path)
    print("== 登录状态 ==")
    if _valid_session(session):
        print("本地已保存登录凭据，未检查在线有效性。")
    else:
        print("未登录（请先运行 login / wait-login）")
    if os.path.exists(store.needs_relogin_path):
        print("!! 需要重新扫码登录，请运行 login / wait-login。")
    print("== 运行状态 ==")
    pid = None
    if os.path.exists(store.pid_path):
        with open(store.pid_path, encoding="utf-8") as f:
            pid = f.read().strip()
    alive = bool(pid and pid.isdigit())
    if alive:
        try:
            os.kill(int(pid), 0)
        except OSError:
            alive = False
    if alive:
        # P7：防 pid 被无关进程复用误判——校验 cmdline 确是 wechat-bridge
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                alive = b"wechat-bridge" in f.read()
        except OSError:
            pass  # /proc 不可读时退回 kill -0 的结果
    print("serve: %s" % ("运行中 (pid %s)" % pid if alive else "未运行"))
    try:
        inbox_n = len([f for f in os.listdir(store.inbox_dir) if f.endswith(".json")])
    except OSError:
        inbox_n = 0
    try:
        pending_n = len([f for f in os.listdir(store.pending_dir) if f.endswith(".json")])
    except OSError:
        pending_n = 0
    # 审查第 1 项：sending/ 也计数显示——滞留任务不能再隐形
    try:
        sending_n = len([f for f in os.listdir(store.sending_dir) if f.endswith(".json")])
    except OSError:
        sending_n = 0
    try:
        failed_n = len([f for f in os.listdir(store.failed_dir) if f.endswith(".json")])
    except OSError:
        failed_n = 0
    print("inbox: %d 条，outbox/pending: %d 条待发送，outbox/sending: %d 条发送中，outbox/failed: %d 条死信"
          % (inbox_n, pending_n, sending_n, failed_n))
    from .delivery_failures import unresolved_unknown
    try:
        unknown = unresolved_unknown(store.base)
        print("发送结果待核对: %d 条（failed/）" % len(unknown))
        if unknown:
            print("未决文件: %s%s" % (", ".join(row["file"] for row in unknown[:10]),
                                    " 等" if len(unknown) > 10 else ""))
    except (OSError, ValueError, TypeError, RecursionError):
        status_unavailable = True
        print("发送结果待核对: 无法读取，不能视为 0；请保留账本并本机核对。")
    try:
        quarantine_n = len([name for name in os.listdir(store.quarantine_dir)
                            if name.endswith(".json")])
    except OSError:
        quarantine_n = None
    quarantine_notice = os.path.exists(store.quarantine_status_path)
    print("接收隔离: %s；隔离提示标记: %s" % (
        "%d 条" % quarantine_n if quarantine_n is not None else "无法读取",
        "存在" if quarantine_notice else "无"))
    if quarantine_n or quarantine_n is None or quarantine_notice:
        # 不读取或显示原始隔离内容，其中可能含消息正文与认证信息。
        print("!! 接收数据需人工检查，请在本机查看 state/quarantine。")
    ctx = load_json(store.last_ctx_path)
    print("最近会话: %s" % ("有" if ctx else "无（需先在微信里发一条消息）"))
    return 1 if status_unavailable else 0


def cmd_media_gc(args):
    from .media_retention import MediaRetention
    base = args.base or os.environ.get("WECHAT_BRIDGE_DIR", os.path.expanduser("~/workspace/wechat-bridge"))
    try:
        collector = MediaRetention(base, ttl_seconds=args.ttl_seconds,
            quota_bytes=args.quota_bytes, min_age_seconds=args.min_age_seconds,
            worker_roots=args.worker_root)
        result = collector.run(apply=args.apply, offline_maintenance=args.offline_maintenance)
    except (ValueError, OSError):
        result = {"status": "blocked", "reason": "configuration_invalid", "dry_run": not args.apply}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("planned", "applied") else 1


def main(argv=None):
    p = argparse.ArgumentParser(description="微信 iLink / Clawbot Bot 桥接")
    p.add_argument("--version", action="version", version="wechat-bridge " + __version__,
                   help="显示当前命令使用的公共包版本并退出")
    sub = p.add_subparsers(dest="cmd", required=True)
    from . import onboarding
    onboarding.add_commands(sub)
    sub.add_parser("login", help="获取登录二维码")
    sub.add_parser("wait-login", help="轮询扫码状态完成登录")
    sub.add_parser("serve", help="常驻收发消息")
    sp = sub.add_parser("send", help="发送消息")
    sp.add_argument("--text", default="", help="消息文本（发媒体时作为配文）")
    sp.add_argument("--image", default=None, help="图片路径")
    sp.add_argument("--file", default=None, help="文件路径")
    sp.add_argument("--video", default=None, help="视频路径")
    sp.add_argument("--to", default=None, help="目标用户 ID（默认用缓存的）")
    sp.add_argument("--context", default=None, help="context_token（默认用缓存的）")
    sub.add_parser("status", help="查看登录和运行状态")
    sub.add_parser("backend-check", help="只读检查后端配置、安装和本地状态；不运行模型")
    bp = sub.add_parser("backends", help="后端诊断")
    bp.add_argument("--decision-id", help="已导入的单条决定 ID")
    bp.add_argument("--plan-sha256", help="本机维护计划摘要")
    bp.add_argument("action", choices=("status", "remote-inspect", "output-inspect", *_REVIEW_ARGS),
                    help="status 检查配置；remote-inspect/output-inspect 零写检查指定记录，不恢复任务")
    bp.add_argument("--execution-id", help="remote-inspect 必填：原 execution ID")
    bp.add_argument("--output-id", help="output-inspect、output-review-plan、output-abandon 必填的原 output ID")
    bp.add_argument("--base", help="原状态根目录，离线维护时必填")
    gc = sub.add_parser("media-gc", help="媒体保留计划；默认只读，清理须离线维护")
    gc.add_argument("--base")
    gc.add_argument("--ttl-seconds", type=int, default=7*86400)
    gc.add_argument("--quota-bytes", type=int, default=512 << 20)
    gc.add_argument("--min-age-seconds", type=int, default=86400)
    gc.add_argument("--worker-root", action="append", default=[])
    gc.add_argument("--apply", action="store_true")
    gc.add_argument("--offline-maintenance", action="store_true")
    args = p.parse_args(argv)
    if args.cmd == "backends":
        if args.action in _REVIEW_ARGS:
            supplied = {k for k in ("decision_id", "plan_sha256", "output_id", "execution_id")
                        if getattr(args, k) is not None}
            if not args.base or supplied != _REVIEW_ARGS[args.action]:
                p.error("invalid output review arguments, explicit --base required")
            return _cmd_output_review(args)
        if args.decision_id is not None or args.plan_sha256 is not None:
            p.error("decision and plan apply only to output review")
        if args.action == "remote-inspect" and not args.execution_id:
            p.error("backends remote-inspect requires --execution-id")
        if args.action == "output-inspect" and not args.output_id:
            p.error("backends output-inspect requires --output-id")
        if args.action != "remote-inspect" and args.execution_id is not None:
            p.error("--execution-id applies only to backends remote-inspect")
        if args.action != "output-inspect" and args.output_id is not None:
            p.error("--output-id applies only to backends output-inspect")
        if args.action == "status" and args.base is not None:
            p.error("--base applies only to backends remote-inspect/output-inspect")
    fn = {
        "setup": onboarding.setup,
        "doctor": onboarding.doctor,
        "login": cmd_login,
        "wait-login": cmd_wait_login,
        "serve": cmd_serve,
        "send": cmd_send,
        "status": cmd_status,
        "backend-check": cmd_backend_check,
        "backends": cmd_backends,
        "media-gc": cmd_media_gc,
    }
    return fn[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
