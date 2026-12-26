"""Offline, local abandonment of one frozen output. Nothing here can send."""
import ctypes
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import hashlib
import itertools
import os
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace
import uuid

from . import context_files, output_inspect as inspect
from .delivery_failures import _private_file
from .media_retention import _check_client_pins
from .output_maintenance_profile import (
    check_offline, grant, hex_id, require, runtime_identity,
)
from .remote_inspect import _read_transaction
from .backends.registry import validate_config


_REVIEW_ROOT = "output_reviews_v1"
_LOCKS = ("media_usage.lock", "serve.lock", "message_receipts.lock", "backend-worker.lock")
_SOURCE = "original.pending.json"
_MAX_RECORD_BYTES = 65536


def _read(directory, name, limit=_MAX_RECORD_BYTES):
    with _private_file(directory, name) as (stream, info):
        require(0 < info.st_size <= limit, "record_invalid")
        data = stream.read(limit + 1)
        require(len(data) == info.st_size, "record_changed")
        return inspect._decode(data), _file_evidence(info, data)


def _file_evidence(info, raw):
    return {"stamp": list(inspect._stamp(info)), "sha256": hashlib.sha256(raw).hexdigest()}


def _exists(directory, name):
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _mkdir(parent, name):
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    fd = context_files._directory(name, parent, private=True)
    try:
        os.fsync(parent)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _publish(directory, name, value):
    # link cannot replace an existing record. A crash between link and unlink
    # leaves a non-private two-link record, which all readers reject.
    temporary = ".tmp-" + uuid.uuid4().hex
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(inspect._canonical(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    os.unlink(temporary, dir_fd=directory)
    os.fsync(directory)


def _rename_pending(source, name, destination):
    # Both platform APIs implement no-replace inside the filesystem operation.
    # Never emulate this with exists()+rename().
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        operation = getattr(libc, "renameatx_np", None)
        flags = 4  # RENAME_EXCL
    else:
        operation = getattr(libc, "renameat2", None)
        flags = 1  # RENAME_NOREPLACE
    require(operation is not None, "rename_unavailable")
    operation.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    operation.restype = ctypes.c_int
    if operation(source, os.fsencode(name), destination, os.fsencode(_SOURCE), flags):
        error = ctypes.get_errno()
        require(error not in (errno.ENOSYS, errno.EINVAL, errno.EXDEV, errno.ENOTSUP),
                "rename_unavailable")
        raise OSError(error, "output preservation failed")


def _pin(stack, parent, name, private=True):
    fd = context_files._directory(name, parent, private=private)
    stack.callback(os.close, fd)
    return fd


@contextmanager
def _paths(base, *, offline=False):
    with ExitStack() as stack:
        root = context_files._root_path(SimpleNamespace(base=base))
        stack.callback(os.close, root)
        state = _pin(stack, root, "state")
        outbox = _pin(stack, root, "outbox", private=False)
        fds = {"root": root, "state": state, "outbox": outbox}
        for name in inspect._QUEUES:
            fds[name] = _pin(stack, outbox, name)
        if offline:
            for name in _LOCKS:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state)
                stack.callback(os.close, fd)
                info = os.fstat(fd)
                require(context_files._private(info), "lock_invalid")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                current = os.stat(name, dir_fd=state, follow_symlinks=False)
                require(inspect._stamp(current) == inspect._stamp(info), "lock_replaced")
                fds[name] = fd
            fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fds["clients"] = _pin(stack, state, "media_usage_clients")
            fds["db_stamp"] = inspect._stamp(os.stat("backend_jobs.sqlite3", dir_fd=state,
                                                     follow_symlinks=False))
            _check_client_pins(Path(base) / "state")
        yield fds


def _identity(base, fds):
    paths = inspect._paths(base, fds)
    require(context_files._private(os.stat("backend_jobs.sqlite3", dir_fd=fds["state"],
                                           follow_symlinks=False)), "database_invalid")
    if "db_stamp" in fds:
        require(paths["database"] == fds["db_stamp"] and not any(
            _exists(fds["state"], "backend_jobs.sqlite3" + suffix)
            for suffix in ("-wal", "-shm", "-journal")), "database_changed")
        require(os.path.samestat(os.fstat(fds["clients"]), os.stat(
            "media_usage_clients", dir_fd=fds["state"], follow_symlinks=False)), "lock_replaced")
    for name in _LOCKS:
        if name in fds:
            opened = os.fstat(fds[name])
            current = os.stat(name, dir_fd=fds["state"], follow_symlinks=False)
            require(inspect._stamp(opened) == inspect._stamp(current)
                    and context_files._private(opened), "lock_replaced")
    # DB content can legitimately change after maintenance. The immutable
    # binding/payload and inode are checked again separately in the gate.
    return {name: [s[0], s[1], s[5], s[6]] for name, s in paths.items()}


def _inventory(fds):
    result = {}
    for queue in inspect._QUEUES:
        entries = inspect._entries(fds[queue])
        index = {}
        for key, stamp in entries:
            filename = os.fsdecode(bytes.fromhex(key))
            index.setdefault(filename.casefold(), []).append((filename, stamp))
        result[queue] = index
    return result


def _copies(fds, output_id, payload, inventory):
    name = output_id + ".json"
    pending = None
    for queue in inspect._QUEUES:
        matches = inventory[queue].get(name.casefold())
        if not matches:
            continue
        require(len(matches) == 1 and matches[0][0] == name, "copy_conflict")
        require(queue == "pending", "terminal_or_sending_copy")
        value, pending = _read(fds[queue], name, inspect._MAX_VALUE)
        require(inspect._canonical(value) == inspect._canonical(payload)
                and pending["stamp"] == list(matches[0][1]), "pending_mismatch")
    return pending


def _plan(base, fds, db, output_id, inventory=None):
    identities = _identity(base, fds)
    binding, payload, phase, _, execution = inspect._read_output(db, base, output_id)
    require(phase == "unknown", "phase_invalid")
    raw, _ = _read(fds["state"], "backends.json", inspect._MAX_VALUE)
    config = validate_config(raw, check_runtime=False)
    require(config["legacy_state_dir"] is None and "muse" not in config["backends"]
            and inspect._digest(config) == binding["config_digest"]
            and config["account_scope"] + ":" + inspect._digest([binding["bot"], binding["owner"]])[:24]
            == payload["backend_v1"]["account_scope"], "config_invalid")
    require(set(payload) == {"message_id", "to_user_id", "text", "context_token",
                             "client_key", "backend_v1", "enqueued_at"}
            and type(payload["context_token"]) is str and type(payload["enqueued_at"]) in (int, float),
            "envelope_invalid")
    # Job phase is separately gated. Bind the immutable execution/attempt
    # from the frozen envelope without making job status an authorization.
    mapping = None
    if execution:
        row = db.execute("SELECT scope_id,request_key,task_id,identity,payload FROM remote_tasks WHERE execution_id=?", (execution,)).fetchone()
        mapping = inspect._digest(list(row)) if row else None
    return {
        "version": 1, "output_id": output_id, "binding": inspect._digest(binding),
        "payload": inspect._digest(payload), "paths": identities, "mapping": mapping,
        "pending": _copies(fds, output_id, payload, inventory or _inventory(fds)),
    }


def _record_key(plan):
    return inspect._digest(["output_review_v1", plan["binding"], plan["output_id"], plan["payload"]])


def _validate_saved(plan, current):
    require(type(plan) is dict and set(plan) == set(current)
            and all(plan[k] == current[k] for k in current if k != "pending"), "plan_changed")


def _preserved(directory, planned):
    if planned is None:
        require(not _exists(directory, _SOURCE), "preservation_conflict")
        return None
    _, found = _read(directory, _SOURCE, inspect._MAX_VALUE)
    expected = planned["stamp"]
    stamp = found["stamp"]
    # Rename retains inode and all attributes except ctime.
    require(found["sha256"] == planned["sha256"] and stamp[:4] == expected[:4]
            and stamp[5:] == expected[5:], "preservation_conflict")
    return found


def _sync_preserved(directory, pending, preserved):
    if preserved:
        with _private_file(directory, _SOURCE) as (stream, info):
            require(list(inspect._stamp(info)) == preserved["stamp"], "preservation_conflict")
            os.fsync(stream.fileno())
        os.fsync(directory)
        os.fsync(pending)


def _names(directory):
    with os.scandir(directory) as entries:
        result = set()
        for entry in entries:
            require(len(result) < 5, "record_invalid")
            result.add(entry.name)
        return result


def _chain(directory, base, current, window=None, runtime=None):
    auth, _ = _read(directory, "authorization.json")
    planned, _ = _read(directory, "planned.json")
    require(set(auth) == {"version", "decision", "grant"} and type(auth["version"]) is int
            and auth["version"] == 1 and hex_id(auth["decision"])
            and set(planned) == {"version", "plan", "authorization", "window", "executor"}
            and hex_id(planned["window"]) and hex_id(planned["executor"])
            and (window is None or planned["window"] == window["window"])
            and type(planned["version"]) is int and planned["version"] == 1
            and planned["authorization"] == inspect._digest(auth), "record_invalid")
    plan = planned["plan"]
    _validate_saved(plan, current)
    accepted = grant(base, auth["decision"], _approval_hash(plan, planned["window"]), runtime=runtime)
    require(inspect._digest(accepted) == auth["grant"], "decision_unavailable")
    return auth, planned


def _closed(directory, planned, preserved):
    closed, _ = _read(directory, "closed.json")
    expected = {"version": 1, "state": "closed_no_send", "planned": inspect._digest(planned),
                "original": preserved, "executor": closed.get("executor")}
    require(inspect._canonical(closed) == inspect._canonical(expected)
            and hex_id(closed["executor"]), "closed_invalid")
    return closed


def _sync_record(directory, name):
    with _private_file(directory, name) as (stream, _):
        os.fsync(stream.fileno())


def _release(directory, closed):
    released, _ = _read(directory, "released.json")
    require(set(released) == {"version", "closed", "executor"}
            and type(released["version"]) is int and released["version"] == 1
            and released["closed"] == inspect._digest(closed)
            and hex_id(released["executor"]), "closed_invalid")


def _validated_id(output_id):
    require(type(output_id) is str and re.fullmatch(r"v1-[0-9a-f]{48}", output_id), "id_invalid")


def _approval_hash(plan, window):
    return inspect._digest(["do_not_send", window, plan])


def _existing(state, key):
    with ExitStack() as stack:
        for name in (_REVIEW_ROOT, "records", key):
            if not _exists(state, name):
                return False
            state = _pin(stack, state, name)
        return True


def plan_output(base, output_id):
    """Freeze a digest for an exact 00 decision, while the writer is offline."""
    _validated_id(output_id)
    first = check_offline(base)
    with _paths(base, offline=True) as fds, _read_transaction(base) as db:
        plan = _plan(base, fds, db, output_id)
        require(not _existing(fds["state"], _record_key(plan)), "review_exists")
        require(first == check_offline(base) and plan == _plan(base, fds, db, output_id), "plan_changed")
        return {"plan_sha256": _approval_hash(plan, first["window"]), "output_id": output_id,
                "action": "do_not_send", "phase": "unknown", "preserve_pending": plan["pending"] is not None}


def _complete(directory, base, current, window=None, runtime=None):
    require(current["pending"] is None, "preservation_conflict")
    _, planned = _chain(directory, base, current, window, runtime)
    preserved = _preserved(directory, planned["plan"]["pending"])
    closed = _closed(directory, planned, preserved)
    _release(directory, closed)
    names = {"authorization.json", "planned.json", "closed.json", "released.json"}
    if preserved:
        names.add(_SOURCE)
    require(_names(directory) == names, "record_invalid")
    return closed


def abandon_output(base, output_id, decision):
    """Apply/resume one imported decision within the supported offline profile."""
    _validated_id(output_id)
    require(hex_id(decision), "decision_invalid")
    window = check_offline(base)
    with _paths(base, offline=True) as fds, _read_transaction(base) as db, ExitStack() as stack:
        current = _plan(base, fds, db, output_id)
        state, pending = fds["state"], fds["pending"]
        key = _record_key(current)
        if not _existing(state, key):
            grant(base, decision, _approval_hash(current, window["window"]))
        require(window == check_offline(base) and current == _plan(base, fds, db, output_id), "plan_changed")
        pins = []
        directory = state
        for name in (_REVIEW_ROOT, "records", key):
            child = _mkdir(directory, name)
            stack.callback(os.close, child)
            pins.append((directory, name, child))
            directory = child

        def recheck():
            require(check_offline(base) == window, "writer_exclusion_unproven")
            for parent, name, fd in pins:
                opened = os.fstat(fd)
                require(os.path.samestat(opened, os.stat(name, dir_fd=parent, follow_symlinks=False))
                        and opened.st_uid == os.geteuid() and not opened.st_mode & 0o077, "record_changed")
            _check_client_pins(Path(base) / "state")
            return _plan(base, fds, db, output_id)

        names = _names(directory)
        allowed = {"authorization.json", "planned.json", _SOURCE, "closed.json", "released.json"}
        require(names <= allowed, "record_invalid")
        if names in (set(), {"authorization.json"}):
            accepted = grant(base, decision, _approval_hash(current, window["window"]))
            auth = {"version": 1, "decision": decision, "grant": inspect._digest(accepted)}
            if not names:
                _publish(directory, "authorization.json", auth)
            else:
                stored, _ = _read(directory, "authorization.json")
                require(inspect._canonical(stored) == inspect._canonical(auth), "decision_conflict")
                _sync_record(directory, "authorization.json")
                os.fsync(directory)
            require(current == recheck(), "plan_changed")
            _publish(directory, "planned.json",
                     {"version": 1, "plan": current, "authorization": inspect._digest(auth),
                      "window": window["window"], "executor": window["launch"]})
        _sync_record(directory, "planned.json")
        os.fsync(directory)
        require(current == recheck(), "plan_changed")
        auth, planned = _chain(directory, base, current, window)
        require(auth["decision"] == decision, "decision_conflict")
        plan = planned["plan"]
        if current["pending"] is not None:
            require(current["pending"] == plan["pending"] and _names(directory) ==
                    {"authorization.json", "planned.json"}, "preservation_conflict")
            _rename_pending(pending, output_id + ".json", directory)
        preserved = _preserved(directory, plan["pending"])
        _sync_preserved(directory, pending, preserved)
        last = recheck()
        require(last["pending"] is None and _chain(directory, base, last, window) == (auth, planned)
                and _preserved(directory, plan["pending"]) == preserved, "plan_changed")
        if not _exists(directory, "closed.json"):
            require(not _exists(directory, "released.json"), "closed_invalid")
            _publish(directory, "closed.json", {"version": 1, "state": "closed_no_send",
                     "planned": inspect._digest(planned), "original": preserved, "executor": window["launch"]})
        closed = _closed(directory, planned, preserved)
        _sync_record(directory, "closed.json")
        os.fsync(directory)
        require(recheck() == last and _chain(directory, base, last, window) == (auth, planned)
                and _closed(directory, planned, _preserved(directory, plan["pending"])) == closed,
                "record_changed")
        if not _exists(directory, "released.json"):
            _publish(directory, "released.json", {"version": 1, "closed": inspect._digest(closed),
                     "executor": window["launch"]})
        _sync_record(directory, "released.json")
        os.fsync(directory)
        require(_complete(directory, base, recheck(), window) == closed, "record_changed")
        return {"output_id": output_id, "state": "closed_no_send", "preserved": preserved is not None,
                "phase": "unknown", "other_gates": "unchanged"}


def blocks_unknown(store, db):
    """Check every contributing row against live evidence. No positive cache."""
    try:
        rows = db.execute("SELECT id FROM outputs WHERE phase='unknown'")
        first = rows.fetchone()
        if not first:
            return False
        base = os.path.realpath(store.base)
        with _paths(base) as fds, ExitStack() as outer:
            fcntl.flock(fds["state"], fcntl.LOCK_SH | fcntl.LOCK_NB)
            root = _pin(outer, fds["state"], _REVIEW_ROOT)
            records = _pin(outer, root, "records")
            inventory = _inventory(fds)
            paths = _identity(base, fds)
            runtime = None
            for (output_id,) in itertools.chain((first,), rows):
                _validated_id(output_id)
                current = _plan(base, fds, db, output_id, inventory)
                with ExitStack() as stack:
                    directory = _pin(stack, records, _record_key(current))
                    # A missing review blocks without hashing the runtime. Share
                    # one fresh digest only within this locked traversal.
                    if runtime is None:
                        runtime = runtime_identity()
                    _complete(directory, base, current, runtime=runtime)
            return inventory != _inventory(fds) or paths != _identity(base, fds)
    except (OSError, ValueError, KeyError, IndexError, TypeError, RuntimeError, OverflowError, sqlite3.Error):
        return True
