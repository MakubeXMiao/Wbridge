"""First use of a single backend. Inspection never constructs a Store."""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
from types import SimpleNamespace
import urllib.parse
import uuid

from . import serve
from .backend_state import digest
from .backends import registry
from .backends.contract import BackendError
from .pepe_core import require_pepe_dispatch_policy
from .store import Store, atomic_write_json

_MARKER = ".wbridge-setup.json"
_MUSE = ("Muse 需人工核对完整源码、平台 Hook 运行环境、旁聊投递目标和实际提示词。"
         "请按 docs/lines/02-muse/README.md 操作，勿直接导入占位模板。")
_EXISTING = "发现已有数据或配置，已停止。先运行 doctor 核对原实例，首次设置请另选全新目录。"
_PRIVATE = "请使用本人拥有的独立私有目录和文件，核对权限、链接与归属后重试。"
_OFFLINE = "只检查本机。微信登录有效性、助理认证、实际回复和手机收件均未验证。"


class SetupError(Exception):
    """Only fixed, displayable guidance. Never use user input in messages."""


def _require(ok, message):
    if not ok:
        raise SetupError(message)


def add_commands(sub):
    setup_parser = sub.add_parser("setup", help="首次设置，默认只预检，加 --scan 才申请微信二维码",
                                  allow_abbrev=False, description="先设置 WECHAT_BRIDGE_DIR 指向全新绝对路径。"
                                  "默认本机 Codex，绑定后另行运行 serve。")
    setup_parser.add_argument("--assistant", choices=("codex", "dot", "muse"), default="codex",
                              help="选择一个助理，Muse 仅提供人工核对说明")
    setup_parser.add_argument("--workspace", help="本机 Codex 专用工作目录，默认 ~/wbridge-work")
    setup_parser.add_argument("--codex", help="已安装的 Codex CLI 绝对路径，默认从 PATH 查找")
    setup_parser.add_argument("--config", help="Dot 专用的外部单后端配置文件绝对路径")
    setup_parser.add_argument("--scan", action="store_true", help="申请微信二维码并等待确认，成功后写入配置")
    setup_parser.add_argument("--resume", action="store_true", help="仅续办本向导中断的原设置，未绑定时需同时指定 --scan")
    sub.add_parser("doctor", help="只读检查当前实例和本地配置，不登录、不启动服务")


def _path(raw):
    _require(raw and os.path.isabs(raw) and ".." not in Path(raw).parts, "请使用不含上级引用的绝对路径。")
    path = Path(raw)
    # Only accept the standard macOS aliases, never aliases into an old instance.
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        path = Path(os.path.realpath("/" + path.parts[1]), *path.parts[2:])
    _require(path == path.resolve(), _PRIVATE)
    return path


def _private(path, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    _require(valid and info.st_uid == os.geteuid() and not info.st_mode & 0o077, _PRIVATE)
    return info


def _identity(path):
    info = _private(path, directory=True)
    return [info.st_dev, info.st_ino]


def _separate(a, b):
    return a != b and a not in b.parents and b not in a.parents


def _destination(path, *, workspace=False):
    home = Path.home().resolve()
    _require(path != home and path not in home.parents and path != Path("/"), _PRIVATE)
    _require(not any((p / ".git").exists() or (p / "pyvenv.cfg").exists()
                     or (p / "wechat_bridge/__init__.py").is_file() for p in (path, *path.parents)),
             "请把数据和工作目录放在源码、Git 仓库及虚拟环境之外。")
    if path.exists():
        if workspace:
            info = path.lstat()
            _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                     and not info.st_mode & 0o022 and os.access(path, os.W_OK | os.X_OK), _PRIVATE)
            _require(not any(path.iterdir()), "请为首次文字测试准备空的 Codex 专用工作目录。")
        else:
            _private(path, directory=True)
    else:
        _require(path.parent.is_dir() and os.access(path.parent, os.W_OK | os.X_OK),
                 "请先准备可写的父目录，然后重试。")
        info = path.parent.stat()
        _require(info.st_uid == os.geteuid() and not info.st_mode & 0o022, _PRIVATE)


def _read(path):
    before = _private(path)
    _require(0 < before.st_size <= 1 << 20, "本地记录大小异常，保留原件并核对配置。")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        _require(os.path.samestat(before, os.fstat(stream.fileno())), _PRIVATE)
        data = stream.read((1 << 20) + 1)
    _require(len(data) == before.st_size and os.path.samestat(before, _private(path)), _PRIVATE)
    return json.loads(data.decode("utf-8"), object_pairs_hook=registry._object_pairs,
                      parse_constant=registry._invalid_json_constant)


def _publish(path, value):
    """Durable, private, no-replace publication, including against dangling links."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".setup-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, path, follow_symlinks=False)
    finally:
        os.unlink(temp)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def setup_pending(state):
    return os.path.lexists(Path(state).parent / _MARKER) and not os.path.lexists(Path(state) / "backends.json")


def _dependencies():
    _require(sys.platform in ("linux", "darwin") and all(
        importlib.util.find_spec(name) for name in ("qrcode", "PIL", "Crypto")),
        "需要 macOS 或 Linux 和完整的 Python 依赖，请核对安装使用的虚拟环境。")


def _dot(config):
    _require(set(config["backends"]) == {"pepe"} and not config["legacy_state_dir"],
             "请使用只启用 pepe 的 Dot 专用配置。")
    selected = config["backends"]["pepe"]
    _require(not any(selected[key].startswith("replace-with-") for key in ("principal", "tenant", "instance_id")),
             "请先替换 Dot 示例中的占位身份。")
    try:
        require_pepe_dispatch_policy(selected)
    except BackendError:
        raise SetupError("Dot 策略未确认。请核对平台原生委派权限，向导不会替你开启。") from None
    from .backends.pepe import _credential_env
    try:
        _credential_env(selected["credential_env"])
    except BackendError:
        raise SetupError("Dot 凭据环境变量缺失或格式无效。请在服务环境中设置，配置只填变量名。") from None
    print("Dot 只接入文字。请确认队列独占、监听正常，工具权限和确认由 Dot 平台管理。")


def _proposal(args, base, instance):
    if args.assistant == "dot":
        _require(not args.codex and not args.workspace and args.config,
                 "Dot 需要 --config 指向外部私有配置，参见 docs/lines/03-codex/PEPE-QUICKSTART.md。")
        source = _path(args.config)
        _require(_separate(source, base) and source.is_file(), "Dot 配置须为数据目录外已有的私有文件。")
        try:
            config = registry.validate_config(_read(source))
        except (ValueError, RecursionError):
            raise SetupError("Dot 配置无效，请核对单一 pepe 配置、服务地址及字段，不要写入密钥。") from None
        _dot(config)
        registry._factory("pepe")
        return config, None

    _require(args.config is None, "本机 Codex 由向导生成配置，请去掉 --config。")
    executable = args.codex if args.codex is not None else shutil.which("codex")
    _require(executable and os.path.isabs(executable) and os.path.isfile(executable)
             and os.access(executable, os.X_OK), "未找到可执行的 Codex CLI。请自行安装并登录，或用 --codex 指定绝对路径。")
    work = _path(args.workspace if args.workspace is not None else str(Path.home() / "wbridge-work"))
    _require(_separate(work, base), "Codex 工作目录和微信数据目录必须分开，不能相互包含。")
    _destination(work, workspace=True)
    registry._factory("codex")
    print("本机 Codex 文字接入。请先自行登录 Codex，并确认所选工作目录可用于测试。"
          "使用 workspace-write 和显式审批，工作目录以外的读取仍需留意。")
    selected = {"instance_id": "codex-" + instance, "command": [executable], "cwd": str(work),
                "attachment_roots": [str(work)], "execution_policy": {"approval": "explicit", "sandbox": "workspace-write"}}
    config = {"schema_version": 1, "account_scope": "bridge-" + instance, "default_backend": "codex",
              "approval_timeout_seconds": 120, "backends": {"codex": selected}}
    return registry.validate_config(config, check_runtime=work.exists()), work


def _unfinished(base):
    """Resume only the small pre-service layout created by this installer."""
    folders = {"state", "state/received", "state/quarantine", "state/media_usage_clients",
               "inbox", "media", "outbox", "outbox/pending", "outbox/sending", "outbox/sent", "outbox/failed"}
    files = {_MARKER, "qrcode.png", "state/qr.json", "state/session.json", "state/serve.lock",
             "state/media_usage.lock", "state/message_receipts.lock"}
    for parent in [""] + sorted(folders):
        path = base / parent
        if not path.exists():
            continue
        if parent == "state/media_usage_clients":
            from .media_retention import client_pins_are_control_files
            _require(client_pins_are_control_files(path), _EXISTING)
            continue
        for child in path.iterdir():
            name = str(child.relative_to(base))
            if name in folders:
                _private(child, directory=True)
            else:
                _require(name in files, _EXISTING)
                info = _private(child)
                _require(not name.endswith(".lock") or not info.st_size, _EXISTING)


def _bot_available(session):
    bot = session.get("ilink_bot_id")
    _require(isinstance(bot, str) and bot.strip(), "微信未返回完整机器人身份，不能保存配置。")
    name = hashlib.sha256(bot.encode("utf-8")).hexdigest() + ".lock"
    path = Path(serve._bot_lock_root()) / name
    if os.path.lexists(path):
        _private(path)
        with path.open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SetupError("该机器人已有收件服务。请保留原实例，另用独立机器人。") from None


def check_login_url(value):
    message = "微信登录地址异常，请保留现场核对，勿启动服务。"
    _require(type(value) is str and not any(c.isspace() or ord(c) < 32 for c in value), message)
    url = urllib.parse.urlsplit(value)
    _require(url.scheme == "https" and url.hostname and url.port != 0 and url.username is None
             and url.password is None and not url.query and not url.fragment, message)


def _validate_session(store, config, session):
    check_login_url(session.get("baseurl"))
    registry.preflight(store, config, session)
    _bot_available(session)


def _bind(store, config, marker, args, recheck):
    from . import cli

    expected = None

    def check_pair():
        recheck()
        _require(expected and _read(Path(store.qr_path)) == expected and cli._qr_matches(store, expected),
                 "二维码记录发生变化，请运行 doctor。")

    def save(current, session):
        check_pair()
        _validate_session(current, config, session)
        _publish(Path(current.session_path), dict(session, login_epoch=marker["instance"],
                                                attachment_runtime_id=uuid.uuid4().hex))
        return True

    def save_qr(obj):
        nonlocal expected
        recheck(staging_qr=True)
        atomic_write_json(store.qr_path, obj)
        expected = obj

    def issue_qr():
        code, _ = cli.fetch_qrcode(save_qr, store.qr_img_path)
        _require(code, "申请二维码失败。检查网络后，按原参数加 --resume --scan 重试。")
        check_pair()
        return code

    issue_qr()
    print("请用手机微信扫描 $WECHAT_BRIDGE_DIR/qrcode.png，并在手机确认。不要分享图片或验证码。", flush=True)
    result = cli._wait_login_locked(args, store, save_session=save, check_setup=check_pair, refresh_qr=issue_qr)
    _require(result == 0, "未完成扫码。请先处理上面的提示，未绑定时沿用原参数加 --resume --scan。")
    # The successful scan is now durable. Only remove our own paired QR files.
    check_pair()
    Path(store.qr_path).unlink()
    Path(store.qr_img_path).unlink()


@contextmanager
def _locked_root(base):
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _require(os.path.samestat(os.fstat(fd), _private(base, directory=True)), _PRIVATE)
        yield
    finally:
        os.close(fd)


def _setup(args):
    from .cli import _login_lock
    if args.assistant == "muse":
        raise SetupError(_MUSE)
    _dependencies()
    _require(os.environ.get("WECHAT_BRIDGE_DIR"), "请先设置 WECHAT_BRIDGE_DIR 为全新数据目录的绝对路径。")
    base = _path(os.environ.get("WECHAT_BRIDGE_DIR"))
    _destination(base)
    marker_path = base / _MARKER
    if args.resume:
        _require(marker_path.is_file(), "未找到原向导记录，请运行 doctor。不能接管已有实例。")
        _unfinished(base)
        marker = _read(marker_path)
        _require(type(marker) is dict and set(marker) == {"version", "root", "instance", "plan"}
                 and type(marker["version"]) is int and marker["version"] == 1
                 and marker["root"] == _identity(base) and type(marker["instance"]) is str
                 and uuid.UUID(marker["instance"]).hex == marker["instance"], _EXISTING)
        instance = marker["instance"]
    else:
        _require(not base.exists() or not any(base.iterdir()), _EXISTING)
        instance = uuid.uuid4().hex
    config, work = _proposal(args, base, instance)
    plan = digest([str(base), config])
    if args.resume:
        _require(marker["plan"] == plan, "与原设置不一致，请恢复原路径、助理和配置，勿切换实例。")
    if not args.scan and not args.resume:
        print("本机准备条件通过，尚未绑定。请确认使用新的独立机器人，再用相同参数加 --scan 扫码。")
        return 0
    if not base.exists():
        base.mkdir(mode=0o700)
    with _locked_root(base):
        if args.resume:
            _unfinished(base)
            _require(_read(marker_path) == marker, _EXISTING)
            _require(args.scan or (base / "state/session.json").is_file(),
                     "尚未绑定。确认准备好扫码后，在原参数上加 --resume --scan。")
        else:
            _require(not any(base.iterdir()), _EXISTING)
            marker = {"version": 1, "root": _identity(base), "instance": instance, "plan": plan}
            _publish(marker_path, marker)
        if work and not work.exists():
            work.mkdir(mode=0o700)
        if work:
            _destination(work, workspace=True)
        # Keep all ancestors private even under a permissive caller umask.
        (base / "state").mkdir(mode=0o700, exist_ok=True)
        (base / "outbox").mkdir(mode=0o700, exist_ok=True)
        lock = base / "state/serve.lock"
        if not os.path.lexists(lock):
            lock.touch(mode=0o600, exist_ok=False)
        _unfinished(base)
        with closing(Store(str(base))) as store, _login_lock(store):
            state_id = _identity(base / "state")
            lock_info = _private(lock)
            work_info = work.stat() if work else None

            def recheck(*, staging_qr=False):
                _require(_identity(base) == marker["root"] and _identity(base / "state") == state_id
                         and os.path.samestat(lock_info, _private(lock))
                         and _read(marker_path) == marker, _EXISTING)
                # During the JSON callback the renderer still has a temporary
                # PNG in base. Check the full layout on either side of that write.
                if not staging_qr:
                    _unfinished(base)
                if work:
                    _require(_path(str(work)) == work and os.path.samestat(work_info, work.stat()),
                             "工作目录发生变化，已停止。请核对原路径。")
                    _destination(work, workspace=True)

            recheck()
            config = registry.validate_config(config)
            session_path = Path(store.session_path)
            if not session_path.exists():
                _require(args.scan, "尚未绑定，请明确使用 --scan。")
                _bind(store, config, marker, args, recheck)
            session = _read(session_path)
            _require(session.get("login_epoch") == instance, _EXISTING)
            _validate_session(store, config, session)
            recheck()
            _publish(Path(store.state_dir) / "backends.json", config)
            registry.preflight(store, registry.load_config(store), session)
    print("绑定和本地配置完成，服务尚未启动。先运行 wechat-bridge doctor，"
          "再自行决定是否运行 wechat-bridge serve。首次只发一条无隐私文字，等待手机收到回复。")
    return 0


def setup(args):
    if args.scan:
        print("首次扫码仅用于新的独立机器人。已有机器人请先核对原服务，勿重复绑定。")
    else:
        print(_OFFLINE)
    try:
        return _setup(args)
    except SetupError as error:
        print(error)
    except BackendError:
        print("微信身份或助理配置检查未通过。请核对原设置，运行 doctor 后再处理。")
    except Exception:
        print("设置未完成。请运行 doctor 检查权限、登录锁及配置。保留原目录，勿重复绑定。")
    return 1


def _doctor(base):
    _dependencies()
    state = base / "state"
    marker = base / _MARKER
    if not base.exists() or not any(base.iterdir()):
        raise SetupError("尚未设置微信和助理。请指定全新的 WECHAT_BRIDGE_DIR，再运行 wechat-bridge setup。")
    _private(base, directory=True)
    if not state.is_dir():
        raise SetupError("向导中断，请沿用原参数加 --resume --scan。" if marker.is_file()
                         else "未找到状态目录。请核对 WECHAT_BRIDGE_DIR，不要覆盖现有文件。")
    _private(state, directory=True)
    if os.path.lexists(state / "NEEDS_RELOGIN"):
        raise SetupError("登录已标记失效。请停服、核对原账号后按原登录流程处理，不要新建绑定覆盖它。")
    session_path, config_path = state / "session.json", state / "backends.json"
    if not os.path.lexists(session_path):
        if marker.is_file():
            raise SetupError("扫码尚未完成。确认没有其他登录后，沿用原 setup 参数加 --resume --scan。")
        if (state / "qr.json").is_file():
            raise SetupError("等待微信确认。请核对原二维码后运行 wait-login。")
        raise SetupError("未找到微信登录记录。请核对原目录，首次接入可在新目录运行 setup。")
    if not os.path.lexists(config_path):
        if marker.is_file() and not (state / "backend_jobs.sqlite3").exists():
            raise SetupError("已有登录记录，配置未完成。沿用原 setup 参数加 --resume，不需重复扫码。")
        raise SetupError("缺少受管配置。请核对原实例并恢复原配置。若使用 Muse，需按平台说明人工检查 Hook。")
    session = _read(session_path)
    _require(isinstance(session, dict), "登录记录格式异常，请保留现场核对原账号。")
    check_login_url(session.get("baseurl"))
    try:
        config = registry.validate_config(_read(config_path))
    except (ValueError, RecursionError):
        raise SetupError("后端配置不可用。请检查 JSON、助理可执行文件、工作目录与权限。") from None
    backend = config["default_backend"]
    if backend == "muse":
        raise SetupError(_MUSE)
    _require(set(config["backends"]) == {backend} and not config["legacy_state_dir"],
             "本向导只检查单助理。请按原有接入说明核对配置和路由。")
    if backend == "pepe":
        _dot(config)
    elif backend == "codex":
        selected = config["backends"]["codex"]
        work = _path(selected["cwd"])
        _require(_separate(work, base) and len(selected["command"]) == 1
                 and selected["execution_policy"] == {"approval": "explicit", "sandbox": "workspace-write"},
                 "请核对 Codex 独立工作目录、单一可执行路径、显式审批与 workspace-write 策略。")
        print("本机 Codex 可执行文件与工作目录存在。请自行确认 CLI 已登录。")
    else:
        raise SetupError("该助理请用原有 backend-check 和专用接入说明核对。")
    store = SimpleNamespace(base=str(base), state_dir=str(state))
    database = state / "backend_jobs.sqlite3"
    if os.path.lexists(database):
        from .remote_inspect import _read_transaction
        from .output_review import blocks_unknown
        with _read_transaction(str(base)) as db:
            registry.preflight(store, config, session)
            if blocks_unknown(store, db) or db.execute("SELECT 1 FROM jobs WHERE status='unknown' LIMIT 1").fetchone():
                raise SetupError("发现结果不明的输出或任务。请用只读检查核对原记录，不要重复提交。")
    else:
        _require(not any(os.path.lexists(str(database) + suffix) for suffix in ("-journal", "-shm", "-wal"))
                 and not os.path.lexists(base / "backend_inbox"),
                 "已有受管任务痕迹但缺少数据库，请保留现场核对，勿重建。")
        registry.preflight(store, config, session)
    print("本地微信身份与配置检查通过。")
    for directory in ("sending", "failed"):
        folder = base / "outbox" / directory
        if os.path.lexists(folder):
            _private(folder, directory=True)
            if any(folder.iterdir()):
                print("发现发送中或失败记录。请在本机运行 status 核对，不要重复发送。")
    lock = state / "serve.lock"
    if os.path.lexists(lock):
        _private(lock)
        with lock.open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                print("本目录服务或登录锁正被占用。请勿再启动第二个服务。")
                return
    _bot_available(session)
    print("未发现本机服务锁冲突。请先确认没有其他机器在收件，需要启动时另行运行 wechat-bridge serve。")


def doctor(args):
    from . import __version__
    print("Wbridge " + __version__ + " 本地诊断。" + _OFFLINE)
    try:
        _doctor(_path(os.environ.get("WECHAT_BRIDGE_DIR", str(Path.home() / "workspace/wechat-bridge"))))
        return 0
    except SetupError as error:
        print(error)
    except BackendError:
        print("本地身份、配置或任务账本无法核对，请检查原账号、原配置和数据库，保留现有数据。")
    except Exception:
        print("本地检查未完成。请核对目录、私有文件、权限和数据库占用情况，勿重复启动。")
    return 1
