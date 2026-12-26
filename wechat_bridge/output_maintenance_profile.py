"""Trusted local authority for a dedicated systemd-managed installation.

The host administrator enrolls the sole writer and the original 00 source.
The service UID cannot issue decisions or assert that maintenance is offline.
"""
import datetime
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import uuid

from .output_inspect import _canonical, _decode, _digest, _stamp


_ROOT = Path("/etc/wbridge/output-maintenance")
_SYSTEM = Path("/etc/systemd/system")
_CGROUP = Path("/sys/fs/cgroup")
_PROC = Path("/proc")
_UNIT = "wbridge-managed.service"
_SLICE = "wbridge.slice"
_TASK = "WBR-00-20261226-OSS"
_ADMIN = 0


class ReviewError(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise ReviewError("output_review_" + code)


def hex_id(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _trusted(path, *, directory=False):
    current = Path("/")
    for part in path.parts[1:]:
        current /= part
        info = current.lstat()
        leaf = current == path
        kind = stat.S_ISDIR if not leaf or directory else stat.S_ISREG
        require(kind(info.st_mode) and info.st_uid == _ADMIN and not info.st_mode & 0o022
                and (not leaf or directory or info.st_nlink == 1), "authority_unavailable")
    return current


def _read(path):
    with _trusted(path).open("rb") as stream:
        return _decode(stream.read((1 << 20) + 1))


def runtime_identity():
    root = Path(__file__).resolve().parent
    files = []
    for path in sorted(root.rglob("*.py")):
        require(not path.is_symlink() and path.is_file(), "runtime_incompatible")
        files.append([str(path.relative_to(root)), hashlib.sha256(path.read_bytes()).hexdigest()])
    executable = Path(sys.executable).resolve()
    binary = hashlib.sha256()
    with executable.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            binary.update(chunk)
    return _digest([sys.version, str(executable), binary.hexdigest(), str(root), files])


def launch_identity():
    ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    require(ticks.isdigit(), "runtime_incompatible")
    return _digest([Path("/proc/sys/kernel/random/boot_id").read_text().strip(), os.getpid(), ticks])


def _profile(base):
    require(sys.platform == "linux", "profile_unavailable")
    p = _read(_ROOT / "profile.json")
    require(set(p) == {"version", "base", "uid", "runtime", "session", "session_id", "session_uid"}
            and type(p["version"]) is int and p["version"] == 1
            and p["base"] == base == os.path.realpath(base) and os.path.isabs(base)
            and type(p["uid"]) is int and p["uid"] > 0
            and type(p["session_uid"]) is int and p["session_uid"] >= 0
            and p["session_uid"] != p["uid"] and hex_id(p["runtime"])
            and type(p["session"]) is str and Path(p["session"]).is_absolute()
            and type(p["session_id"]) is str and str(uuid.UUID(p["session_id"])) == p["session_id"],
            "profile_unavailable")
    return p


def _show(unit, *keys):
    cmd = ["/usr/bin/systemctl", "--system", "show", "--all", unit, *["-p" + k for k in keys]]
    output = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, timeout=2, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    lines = output.stdout.splitlines()
    props = dict(line.split("=", 1) for line in lines)
    require(len(lines) == len(keys) and set(props) == set(keys), "writer_exclusion_unproven")
    return props


def _slice(populated):
    props = _show(_SLICE, "ActiveState", "ControlGroup")
    events = _CGROUP / _SLICE / "cgroup.events"
    require(props == {"ActiveState": "active", "ControlGroup": "/" + _SLICE}
            and (_CGROUP / "cgroup.controllers").is_file() and not events.parent.is_symlink()
            and not events.is_symlink() and events.is_file(), "writer_exclusion_unproven")
    rows = [line for line in events.read_text().splitlines() if line.startswith("populated ")]
    require(rows == ["populated %d" % populated], "writer_exclusion_unproven")


def capture_writer(base):
    """Before masking, record the actual running instance, once per window."""
    require(os.geteuid() == _ADMIN, "import_denied")
    profile = _profile(base)
    require(profile["runtime"] == runtime_identity(), "executor_mismatch")
    props = _show(_UNIT, "Id", "ActiveState", "User", "ControlGroup", "Slice", "KillMode",
                  "Delegate", "InvocationID", "MainPID")
    require(props["Id"] == _UNIT and props["ActiveState"] == "active"
            and props["User"] == str(profile["uid"]) and props["Slice"] == _SLICE
            and props["ControlGroup"] == "/" + _SLICE + "/" + _UNIT
            and props["KillMode"] == "control-group" and props["Delegate"] == "no"
            and re.fullmatch("[0-9a-f]{32}", props["InvocationID"])
            and re.fullmatch("[1-9][0-9]*", props["MainPID"]), "writer_exclusion_unproven")
    _slice(1)
    require(props["MainPID"] in (_CGROUP / _SLICE / _UNIT / "cgroup.procs").read_text().splitlines(),
            "writer_exclusion_unproven")
    process = _PROC / props["MainPID"]
    with (process / "cmdline").open("rb") as stream:
        argv = stream.read(8193).split(b"\0")
    require(argv == [os.fsencode(sys.executable), b"-I", b"-B", b"-m", b"wechat_bridge", b"serve", b""]
            and (process / "exe").samefile(sys.executable)
            and (process / "cwd").samefile(base)
            and _show(_UNIT, *props) == props, "writer_exclusion_unproven")
    receipt = {"profile": _digest(profile), "writer": _digest(props), "version": 1}
    _publish(_ROOT / "window.json", receipt)
    return _digest(receipt)


def check_offline(base):
    profile = _profile(base)
    require(profile["uid"] == os.geteuid() and profile["runtime"] == runtime_identity(),
            "executor_mismatch")
    receipt = _read(_ROOT / "window.json")
    require(set(receipt) == {"profile", "writer", "version"} and hex_id(receipt["writer"])
            and type(receipt["version"]) is int and receipt["version"] == 1
            and receipt["profile"] == _digest(profile), "writer_exclusion_unproven")
    marker = _SYSTEM / _UNIT
    _trusted(marker.parent, directory=True)
    require(marker.is_symlink() and marker.lstat().st_uid == _ADMIN
            and os.readlink(marker) == "/dev/null", "writer_exclusion_unproven")
    directory = os.open(_SYSTEM, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    props = _show(_UNIT, "LoadState", "ActiveState", "UnitFileState", "Job")
    require(props["LoadState"] == props["UnitFileState"] == "masked"
            and props["ActiveState"] == "inactive" and props["Job"] in ("", "0"),
            "writer_exclusion_unproven")
    _slice(0)
    return {"window": _digest(receipt), "launch": launch_identity()}


def _grant_path(decision):
    require(hex_id(decision), "decision_invalid")
    return _ROOT / "decisions" / (decision + ".json")


def _not_revoked(decision):
    parent = _trusted(_ROOT / "revoked", directory=True)
    try:
        (parent / (decision + ".json")).lstat()
    except FileNotFoundError:
        return
    raise ReviewError("output_review_decision_revoked")


def grant(base, decision, plan_hash, *, runtime=None):
    value = _read(_grant_path(decision))
    p = _profile(base)
    expected = _decision(p, plan_hash, value.get("source"))
    require(hex_id(plan_hash) and hex_id(value.get("source"))
            and _canonical(expected) == _canonical(value) and _digest(value) == decision
            and p["uid"] == os.geteuid() and p["runtime"] == (runtime or runtime_identity()),
            "decision_unavailable")
    _not_revoked(decision)
    return value


def _approved_turn(profile, plan_hash):
    # Only the latest direct user turn in a bounded tail of the pinned 00
    # transcript can authorize. No caller-supplied source or delegated text.
    path = Path(profile["session"])
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and info.st_uid == profile["session_uid"] and not info.st_mode & 0o077,
                "source_unavailable")
        header = _decode(stream.readline(1 << 20))
        require(header.get("type") == "session_meta" and type(header.get("payload")) is dict
                and header["payload"].get("id") == profile["session_id"], "source_unavailable")
        start = max(stream.tell(), info.st_size - (2 << 20))
        if start > stream.tell():
            stream.seek(start - 1)
            stream.readline(2 << 20)
        raw = stream.read((2 << 20) + 1)
        require(len(raw) <= (2 << 20) and raw.endswith(b"\n")
                and _stamp(info) == _stamp(os.fstat(fd)) == _stamp(path.lstat()), "source_unavailable")
    text = "批准 %s do_not_send %s 同版本可续办，直至本机撤回" % (_TASK, plan_hash)
    for line in reversed(raw.splitlines(keepends=True)):
        event = _decode(line)
        item = event.get("payload")
        if (event.get("type") != "response_item" or type(item) is not dict
                or item.get("type") != "message" or item.get("role") != "user"):
            continue
        require(item.get("content") == [{"type": "input_text", "text": text}]
                and type(event.get("timestamp")) is str, "human_decision_missing")
        timestamp = datetime.datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
        require(timestamp.tzinfo and 0 <= time.time() - timestamp.timestamp() <= 3600,
                "human_decision_missing")
        return _digest([profile["session_id"], event["timestamp"], hashlib.sha256(line).hexdigest()])
    raise ReviewError("output_review_human_decision_missing")


def _publish(path, value):
    directory = _trusted(path.parent, directory=True)
    data = _canonical(value)
    temporary = directory / (".tmp-" + uuid.uuid4().hex)
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fchmod(fd, 0o644)
        os.fsync(fd)
    os.link(str(temporary), str(path), follow_symlinks=False)
    temporary.unlink()
    fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _decision(profile, plan_hash, source):
    return {"version": 1, "task": _TASK, "action": "do_not_send", "base": profile["base"],
            "profile": _digest(profile), "plan": plan_hash, "runtime": profile["runtime"],
            "uid": profile["uid"], "source": source, "resume": True, "validity": "until_revoked"}


def import_decision(base, plan_hash):
    require(os.geteuid() == _ADMIN and hex_id(plan_hash), "import_denied")
    profile = _profile(base)
    require(profile["runtime"] == runtime_identity(), "executor_mismatch")
    value = _decision(profile, plan_hash, _approved_turn(profile, plan_hash))
    decision = _digest(value)
    _not_revoked(decision)
    _publish(_grant_path(decision), value)
    return decision


def revoke_decision(base, decision):
    require(os.geteuid() == _ADMIN and hex_id(decision), "import_denied")
    value = _read(_grant_path(decision))
    require(value.get("base") == base and _digest(value) == decision, "decision_unavailable")
    _publish(_ROOT / "revoked" / (decision + ".json"), {"version": 1, "decision": decision})
