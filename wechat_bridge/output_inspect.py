"""Zero-write observations of one managed output; never a recovery plan.

Two stable observations are not an exclusive maintenance window. No result
from this module authorizes a write, changes a gate, or proves remote delivery.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
from types import SimpleNamespace

from .backends.contract import BackendError
from . import context_files
from . import delivery_failures
from .remote_inspect import RemoteInspectError, _read_transaction, _read_one as _remote_read_one
from .remote_tasks import _text
from .store import safe_message_id

_QUEUES = ("pending", "sending", "sent", "failed")
_MAX_ENTRIES = 10000
_MAX_VALUE = 1 << 20
_PHASES = frozenset(("prepared", "publishing", "admitted", "unknown"))
_JOB_STATES = frozenset(("queued", "running", "waiting_approval", "cancelling",
    "cancel_requested", "succeeded", "failed", "cancelled", "abandoned", "unknown"))
_TERMINAL = frozenset(("succeeded", "failed", "cancelled", "abandoned"))
_AUTHORITY = ("message_id", "to_user_id", "text", "media_path", "client_key", "backend_v1")
_REFS = ("execution_id", "attempt_id", "backend_id", "backend_instance_ref", "conversation_key")
_SCHEMA = {
    "metadata": (("key", "TEXT", 0, 1), ("value", "TEXT", 1, 0)),
    "outputs": (("id", "TEXT", 0, 1), ("phase", "TEXT", 1, 0), ("payload", "TEXT", 1, 0)),
    "jobs": (("id", "TEXT", 0, 1), ("sender", "TEXT", 1, 0),
             ("status", "TEXT", 1, 0), ("payload", "TEXT", 1, 0)),
    "remote_tasks": (("execution_id", "TEXT", 0, 1), ("scope_id", "TEXT", 1, 0),
                     ("request_key", "TEXT", 1, 0), ("task_id", "TEXT", 0, 0),
                     ("identity", "TEXT", 1, 0), ("payload", "TEXT", 1, 0)),
}


class OutputInspectError(BackendError):
    """A fixed public code, without source paths, values or SQLite errors."""


def _fail(code):
    raise OutputInspectError("output_inspect_" + code) from None


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _decode(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                _fail("inconsistent")
            value[key] = item
        return value

    def constant(_):
        _fail("inconsistent")

    if type(raw) not in (str, bytes) or len(raw) > _MAX_VALUE:
        _fail("metadata_unavailable")
    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    _canonical(value)  # Reject overflow floats and invalid escaped Unicode.
    if type(value) is not dict:
        _fail("inconsistent")
    return value


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_nlink)


@contextmanager
def _sources(base):
    fds = {}
    try:
        fds["root"] = context_files._root_path(SimpleNamespace(base=base))
        fds["state"] = context_files._directory("state", fds["root"], private=True)
        fcntl.flock(fds["state"], fcntl.LOCK_SH | fcntl.LOCK_NB)
        fds["outbox"] = context_files._directory("outbox", fds["root"])
        for name in _QUEUES:
            fds[name] = context_files._directory(name, fds["outbox"], private=True)
        yield fds
    finally:
        for fd in reversed(list(fds.values())):
            os.close(fd)


def _paths(base, fds):
    values = {"root": _stamp(os.stat(base, follow_symlinks=False))}
    for parent, name in (("root", "state"), ("root", "outbox"),
                         *(("outbox", name) for name in _QUEUES)):
        current = os.stat(name, dir_fd=fds[parent], follow_symlinks=False)
        pinned = os.fstat(fds[name])
        if (_stamp(current) != _stamp(pinned) or not stat.S_ISDIR(current.st_mode)
                or current.st_uid != os.geteuid()
                or current.st_mode & (0o022 if name == "outbox" else 0o077)):
            _fail("inconsistent")
        values[name] = _stamp(current)
    if (values["root"] != _stamp(os.fstat(fds["root"]))
            or not stat.S_ISDIR(values["root"][5]) or values["root"][6] != os.geteuid()
            or values["root"][5] & 0o022):
        _fail("inconsistent")
    values["database"] = _stamp(os.stat("backend_jobs.sqlite3", dir_fd=fds["state"],
                                         follow_symlinks=False))
    return values


def _entries(directory):
    rows = []
    with os.scandir(directory) as entries:
        for count, entry in enumerate(entries, 1):
            if count > _MAX_ENTRIES:
                _fail("metadata_unavailable")
            rows.append((os.fsencode(entry.name).hex(), _stamp(entry.stat(follow_symlinks=False))))
    return tuple(sorted(rows))


def _copy(directory, name, expected, entries):
    key = os.fsencode(name).hex()
    if any(os.fsdecode(bytes.fromhex(entry)).casefold() == name.casefold() and entry != key
           for entry, _ in entries):
        _fail("inconsistent")
    present = dict(entries).get(key)
    if present is None:
        return {"status": "absent", "sha256": None}, None
    with delivery_failures._private_file(directory, name) as (stream, info):
        if _stamp(info) != present:
            _fail("inconsistent")
        if info.st_size > _MAX_VALUE:
            _fail("metadata_unavailable")
        raw = stream.read(_MAX_VALUE + 1)
        if len(raw) != info.st_size:
            _fail("inconsistent")
    sha = hashlib.sha256(raw).hexdigest()
    try:
        value = _decode(raw)
        matches = _canonical({key: value.get(key) for key in _AUTHORITY}) == _canonical(
            {key: expected.get(key) for key in _AUTHORITY})
        status = "matching" if matches else "conflict"
    except (OutputInspectError, ValueError, TypeError, UnicodeError, RecursionError):
        value, status = None, "invalid"
    return {"status": status, "sha256": sha}, value


def _journal(directory):
    try:
        with delivery_failures._private_file(directory, "dead_letter_reviews.json") as (_, info):
            before = _stamp(info)
    except FileNotFoundError:
        before = None
    rows = delivery_failures._load_journal(directory)
    delivery_failures._validate_journal_rows(rows)
    try:
        with delivery_failures._private_file(directory, "dead_letter_reviews.json") as (_, info):
            after = _stamp(info)
    except FileNotFoundError:
        after = None
    if before != after:
        _fail("inconsistent")
    return rows, before


def _observe(base, fds, name, payload):
    paths = _paths(base, fds)
    entries, copies, values = {}, {}, {}
    for queue in _QUEUES:
        entries[queue] = _entries(fds[queue])
        copies[queue], values[queue] = _copy(fds[queue], name, payload, entries[queue])
    rows, journal_stamp = _journal(fds["state"])
    failed = copies["failed"]
    if failed["status"] == "absent":
        review = "not_present"
    else:
        row = delivery_failures._record(rows, name, failed["sha256"])
        sender = values["failed"]
        outcome = sender.get("delivery_outcome") if sender is not None else None
        evidence = (outcome, None) if outcome in ("unknown", "proven_unsent") else None
        view = delivery_failures._view(row, evidence)
        review = "closed" if view["review_state"] == "closed" else "open"
        if review == "open" and view["delivery_outcome"] == "unknown":
            review = "unknown_open"
    return {"paths": paths, "entries": entries, "copies": copies,
            "journal_stamp": journal_stamp, "failed_review": review}


def _schema(db):
    for table, expected in _SCHEMA.items():
        rows = db.execute("SELECT type,substr(sql,1,4097) FROM sqlite_master WHERE name=?", (table,)).fetchall()
        if (len(rows) != 1 or rows[0][0] != "table" or type(rows[0][1]) is not str
                or not rows[0][1].lstrip().upper().startswith("CREATE TABLE ")):
            _fail("schema_incompatible")
        columns = db.execute("PRAGMA table_xinfo(%s)" % table).fetchall()
        if any(row[6] != 0 for row in columns):
            _fail("schema_incompatible")
        actual = tuple((row[1], row[2], row[3], row[5]) for row in columns)
        if actual != expected:
            _fail("schema_incompatible")


def _db_json(db, table, key, identity, column):
    rows = db.execute("SELECT length(CAST(%s AS BLOB)),substr(%s,1,1048577) FROM %s WHERE %s=?"
                      % (column, column, table, key), (identity,)).fetchall()
    if len(rows) != 1:
        _fail("record_missing")
    size, raw = rows[0]
    if type(size) is not int or not 0 < size <= _MAX_VALUE:
        _fail("metadata_unavailable")
    return _decode(raw)


def _read_output(db, base, output_id):
    _schema(db)
    binding = _db_json(db, "metadata", "key", "binding", "value")
    if (set(binding) != {"version", "owner", "bot", "config_digest", "base"}
            or type(binding["version"]) is not int or binding["version"] != 1
            or binding["base"] != base or type(binding["config_digest"]) is not str
            or re.fullmatch(r"[a-f0-9]{64}", binding["config_digest"]) is None):
        _fail("identity_mismatch")
    for name in ("owner", "bot"):
        _text(binding[name], 16384, identifier=True)
    payload = _db_json(db, "outputs", "id", output_id, "payload")
    phase = db.execute("SELECT phase FROM outputs WHERE id=?", (output_id,)).fetchone()[0]
    if type(phase) is not str or phase not in _PHASES:
        _fail("phase_incompatible")
    if (payload.get("message_id") != output_id or payload.get("to_user_id") != binding["owner"]
            or type(payload.get("text")) is not str or type(payload.get("client_key")) is not str
            or payload["client_key"] != "backend-v1:" + output_id
            or payload.get("media_path") is not None and type(payload["media_path"]) is not str):
        _fail("identity_mismatch")
    meta = payload.get("backend_v1")
    if type(meta) is not dict or type(meta.get("account_scope")) is not str or not meta["account_scope"]:
        _fail("identity_mismatch")
    job_keys = set(_REFS)
    if set(meta) == {"account_scope", "output_kind"} and meta.get("output_kind") == "control":
        related = {"state": "control", "backend": "control", "attempt_digest": None,
                   "instance_digest": None, "remote_state": "not_applicable", "remote_result": "not_checked"}
        return binding, payload, phase, related, None
    if (set(meta) != {"account_scope", "output_kind"} | job_keys
            or meta.get("output_kind") not in ("error", "status", "approval", "final")):
        _fail("identity_mismatch")
    for name in (*_REFS, "account_scope"):
        _text(meta[name], 512, identifier=True)
    job = _db_json(db, "jobs", "id", meta["execution_id"], "payload")
    row = db.execute("SELECT sender,status FROM jobs WHERE id=?", (meta["execution_id"],)).fetchone()
    if (any(job.get(name) != meta[name] for name in (*_REFS, "account_scope"))
            or job.get("sender_key") != binding["owner"] or row["sender"] != binding["owner"]
            or type(job.get("status")) is not str or job["status"] not in _JOB_STATES
            or row["status"] != job["status"] or meta["backend_id"] not in ("codex", "claude_code", "pepe")):
        _fail("identity_mismatch")
    if "deadline_at" in job and (type(job["deadline_at"]) not in (int, float)
            or not math.isfinite(job["deadline_at"]) or job["deadline_at"] <= 0):
        _fail("identity_mismatch")
    count = db.execute("SELECT COUNT(*) FROM remote_tasks WHERE execution_id=?", (meta["execution_id"],)).fetchone()[0]
    if count not in (0, 1) or count and meta["backend_id"] != "pepe":
        _fail("mapping_incompatible")
    remote = _remote_read_one(db, base, meta["execution_id"]) if count else None
    related = {"state": job["status"], "backend": meta["backend_id"],
               "attempt_digest": _digest(meta["attempt_id"]),
               "instance_digest": _digest(meta["backend_instance_ref"]),
               "remote_state": remote["submit_state"] if remote is not None else "not_recorded",
               "remote_result": "not_checked"}
    return binding, payload, phase, related, meta["execution_id"]


def inspect_output(base, output_id):
    """Observe one frozen output without credentials, recovery or new gates."""
    try:
        if type(base) is not str or not os.path.isabs(base) or "\x00" in base:
            _fail("base_invalid")
        if type(output_id) is not str or safe_message_id(output_id) != output_id:
            _fail("output_id_invalid")
        base = os.path.realpath(base)
        with _sources(base) as fds, _read_transaction(base) as db:
            binding, payload, phase, related, execution = _read_output(db, base, output_id)
            first = _observe(base, fds, output_id + ".json", payload)
            blockers = {"global_gates_not_evaluated", "local_writer_exclusion_not_verified"}
            blockers.add("output_publication_unknown" if phase == "unknown" else "output_not_unknown")
            if related["state"] not in _TERMINAL | {"control"}:
                blockers.add("related_job_nonterminal")
            for queue, value in first["copies"].items():
                if value["status"] in ("conflict", "invalid"):
                    blockers.add("copy_" + value["status"])
                if queue in ("sending", "sent", "failed") and value["status"] != "absent":
                    blockers.add(queue + "_copy_present")
            if first["failed_review"] == "unknown_open":
                blockers.add("failed_unknown_unreviewed")
            if db.execute("SELECT 1 FROM outputs WHERE id<>? AND phase IN ('prepared','publishing','unknown') LIMIT 1",
                          (output_id,)).fetchone():
                blockers.add("other_output_gate_present")
            if db.execute("SELECT 1 FROM jobs WHERE id<>? AND status NOT IN ('succeeded','failed','cancelled','abandoned') LIMIT 1",
                          (execution or "",)).fetchone():
                blockers.add("other_job_gate_present")
            second = _observe(base, fds, output_id + ".json", payload)
            if first != second:
                _fail("inconsistent")
            eligible = (phase == "unknown" and all(first["copies"][name]["status"] == "absent"
                        for name in ("sending", "sent", "failed"))
                        and first["copies"]["pending"]["status"] in ("absent", "matching"))
            result = {"schema_version": 1, "ok": True, "output_id": output_id, "phase": phase,
                      "inspection_only": True, "execution_allowed": False,
                      "local_action_candidate": "review_only" if eligible else "blocked",
                      "would_clear_output_gate": "not_evaluated", "copies": first["copies"],
                      "failed_review": first["failed_review"], "related_job": related,
                      "other_blockers": sorted(blockers),
                      "digests": {"binding": _digest(binding), "payload": _digest(payload),
                                  "snapshot": _digest({"observation": first, "phase": phase,
                                                       "related": related, "payload": _digest(payload)})}}
        return result
    except OutputInspectError:
        raise
    except RemoteInspectError as error:
        code = str(error)
        if code in ("remote_inspect_wal_requires_review", "remote_inspect_sidecars_require_review"):
            _fail("sqlite_auxiliary_requires_review")
        if code == "remote_inspect_source_changed":
            _fail("inconsistent")
        _fail("storage_unavailable" if code == "remote_inspect_storage_unavailable" else "inconsistent")
    except (FileNotFoundError, NotADirectoryError):
        _fail("source_unavailable")
    except (OSError, sqlite3.Error):
        _fail("storage_unavailable")
    except (BackendError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        _fail("inconsistent")
