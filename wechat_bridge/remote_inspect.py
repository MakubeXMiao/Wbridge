"""Single-execution local diagnostics, never remote recovery or submission.

Use from a separate CLI process on the normal local POSIX SQLite VFS. WAL and
all journal sidecars are deliberately refused; mode=ro alone does not promise
that SQLite will leave WAL shared-memory files untouched.
"""
import contextlib
import fcntl
import os
import re
import sqlite3
import stat
import time
from types import SimpleNamespace
import urllib.parse

from .backend_state import digest
from .backends.contract import BackendError
from .pepe_core import validate_pepe_input
from .remote_tasks import RemoteTaskJournal, _decode, _text

_DATABASE = "backend_jobs.sqlite3"
_PENDING = 0x40000000
_SHARED_FIRST, _SHARED_SIZE = _PENDING + 2, 510
_MAX_VALUE = 400000
_STATUSES = frozenset(("queued", "running", "waiting_approval", "cancelling",
                       "cancel_requested", "succeeded", "failed", "cancelled",
                       "abandoned", "unknown"))
_SCHEMA = {
    "metadata": (("key", "TEXT", 0, 1), ("value", "TEXT", 1, 0)),
    "jobs": (("id", "TEXT", 0, 1), ("sender", "TEXT", 1, 0),
             ("status", "TEXT", 1, 0), ("payload", "TEXT", 1, 0)),
    "remote_tasks": (("execution_id", "TEXT", 0, 1), ("scope_id", "TEXT", 1, 0),
                     ("request_key", "TEXT", 1, 0), ("task_id", "TEXT", 0, 0),
                     ("identity", "TEXT", 1, 0), ("payload", "TEXT", 1, 0)),
}


class RemoteInspectError(BackendError):
    """Fixed public failure; never include SQLite errors or stored values."""


def _fail(code):
    raise RemoteInspectError("remote_inspect_" + code) from None


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _check_source(fd, state, original):
    if (_stamp(os.fstat(fd)) != original
            or _stamp(os.stat(_DATABASE, dir_fd=state, follow_symlinks=False)) != original):
        _fail("source_changed")
    header = os.pread(fd, 100, 0)
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00":
        _fail("database_invalid")
    if header[18] == 2 or header[19] == 2:
        _fail("wal_requires_review")
    if header[18:20] != b"\x01\x01":
        _fail("database_invalid")
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            os.stat(_DATABASE + suffix, dir_fd=state, follow_symlinks=False)
        except FileNotFoundError:
            continue
        _fail("sidecars_require_review")


@contextlib.contextmanager
def _read_transaction(base):
    state_path = os.path.join(base, "state")
    state = os.open(state_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fd, connection = None, None
    try:
        directory = os.fstat(state)
        if directory.st_uid != os.geteuid() or directory.st_mode & 0o022:
            _fail("unsafe_state")
        fd = os.open(_DATABASE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            _fail("unsafe_database")
        original = _stamp(info)
        # Bridge header inspection to SQLite's first SHARED read transaction.
        # Never open/close a second raw fd for this inode: POSIX locks belong
        # to the process, and any such close can release the bridge lock.
        fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, _PENDING, os.SEEK_SET)
        fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB,
                    _SHARED_SIZE, _SHARED_FIRST, os.SEEK_SET)
        fcntl.lockf(fd, fcntl.LOCK_UN, 1, _PENDING, os.SEEK_SET)
        _check_source(fd, state, original)
        uri = "file:%s?mode=ro&cache=private" % urllib.parse.quote(
            os.path.join(state_path, _DATABASE), safe="/")
        connection = sqlite3.connect(uri, uri=True, timeout=0.1, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        # No schema-reading PRAGMA or autocommit SELECT before this BEGIN:
        # finishing an autocommit read can release the raw POSIX bridge lock.
        connection.execute("BEGIN")
        deadline = time.monotonic() + 2
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        yield connection
        # Freeze the result and finish every source check while the SQLite
        # read transaction is alive. rollback/close may release ALL raw locks.
        _check_source(fd, state, original)
    finally:
        if connection is not None:
            connection.close()
        if fd is not None:
            os.close(fd)
        os.close(state)


def _schema(db):
    for table, expected in _SCHEMA.items():
        rows = db.execute("SELECT type,substr(sql,1,4097) FROM sqlite_master WHERE name=?", (table,)).fetchall()
        if (len(rows) != 1 or rows[0][0] != "table" or type(rows[0][1]) is not str
                or not rows[0][1].lstrip().upper().startswith("CREATE TABLE ")):
            _fail("schema_incompatible")
        actual = tuple((row[1], row[2], row[3], row[5])
                       for row in db.execute("PRAGMA table_info(%s)" % table))
        if actual != expected:
            _fail("schema_incompatible")


def _bounded_row(db, table, key, value, fields):
    # Table/column names are fixed local constants, never operator input.
    columns = ",".join("length(CAST(%s AS BLOB))" % field for field in fields)
    rows = db.execute("SELECT %s FROM %s WHERE %s=?" % (columns, table, key), (value,)).fetchall()
    if len(rows) != 1:
        _fail("%s_missing" % table)
    if any(type(size) is not int or not 0 < size <= _MAX_VALUE for size in rows[0]):
        _fail("metadata_unavailable")


def _read_one(db, base, execution_id):
    _schema(db)
    _bounded_row(db, "metadata", "key", "binding", ("value",))
    binding = _decode(db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()[0])
    if (type(binding) is not dict or set(binding) != {"version", "owner", "bot", "config_digest", "base"}
            or type(binding["version"]) is not int or binding["version"] != 1
            or binding["base"] != base or type(binding["config_digest"]) is not str
            or re.fullmatch(r"[a-f0-9]{64}", binding["config_digest"]) is None):
        _fail("identity_mismatch")
    for key in ("owner", "bot"):
        _text(binding[key], 16384, identifier=True)
    _bounded_row(db, "jobs", "id", execution_id, ("payload",))
    job = _decode(db.execute("SELECT payload FROM jobs WHERE id=?", (execution_id,)).fetchone()[0])
    if (type(job) is not dict or job.get("backend_id") != "pepe"
            or type(job.get("status")) is not str or job["status"] not in _STATUSES
            or job.get("sender_key") != binding["owner"]):
        _fail("job_incompatible")
    _bounded_row(db, "remote_tasks", "execution_id", execution_id, ("identity", "payload"))
    # This lightweight state has NO transaction/open/recover operation. Only
    # the journal's existing SELECT-only validators are used, never snapshot.
    journal = RemoteTaskJournal(SimpleNamespace(binding=binding), execution_id,
                                job.get("attempt_id"), job.get("backend_instance_ref"))
    identity = journal._identity(db)
    raw_identity = _decode(db.execute("SELECT identity FROM remote_tasks WHERE execution_id=?",
                                      (execution_id,)).fetchone()[0])
    # Dict equality conflates bool/int/float (True == 1 == 1.0). The frozen
    # identity must retain its exact canonical JSON types as well as values.
    if digest(raw_identity) != digest(identity):
        _fail("identity_mismatch")
    frozen = journal._load(db, identity)
    messages = validate_pepe_input(job)
    if (frozen["input_digest"] != digest(messages)
            or frozen["submit"]["payload"] != {"messages": [{"role": "user", "content": messages[0]["text"]}]}
            or frozen["submit"]["idempotency_key"] != "wbr-" + digest([
                job[key] for key in ("account_scope", "sender_key", "backend_instance_ref",
                                     "execution_id", "attempt_id")] + [frozen["input_digest"]])):
        _fail("frozen_input_mismatch")
    if any(record.get("from_user_id") != binding["owner"] for record in job["records"]):
        _fail("identity_mismatch")
    for column, value in (("request_key", frozen["submit"]["idempotency_key"]),
                          ("task_id", frozen["task_id"])):
        if value is not None and db.execute(
                "SELECT COUNT(*) FROM remote_tasks WHERE scope_id=? AND %s=?" % column,
                (digest(frozen["binding"]), value)).fetchone()[0] != 1:
            _fail("mapping_inconsistent")
    task_id = frozen["task_id"]
    if task_id is not None and re.fullmatch(r"[A-Za-z0-9_.:-]{1,512}", task_id) is None:
        _fail("task_id_not_displayable")
    return {"schema_version": 1, "ok": True, "execution_id": execution_id,
            "submit_state": frozen["state"], "task_id": task_id, "job_status": job["status"],
            "inspection_only": True, "remote_result": "not_checked",
            "mapping": {"state_binding_digest": digest(binding),
                        "attempt_digest": digest(job["attempt_id"]),
                        "instance_digest": digest(job["backend_instance_ref"]),
                        "scope_digest": digest(frozen["binding"]),
                        "request_key_digest": digest(frozen["submit"]["idempotency_key"]),
                        "submit_digest": frozen["submit_digest"], "input_digest": frozen["input_digest"]}}


def inspect_remote_task(base, execution_id):
    """Inspect one saved PEPE mapping without credentials or state recovery.

    Local consistency is checked, not provider identity/authentication, remote
    result, or submission absence. No source reads occur after SQLite closes.
    """
    try:
        if type(execution_id) is not str or re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", execution_id) is None:
            _fail("execution_id_invalid")
        if type(base) is not str or not os.path.isabs(base) or "\x00" in base:
            _fail("base_invalid")
        base = os.path.realpath(base)
        with _read_transaction(base) as db:
            result = _read_one(db, base, execution_id)
        return result
    except RemoteInspectError:
        raise
    except (OSError, sqlite3.Error):
        _fail("storage_unavailable")
    except (BackendError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        _fail("inconsistent")
