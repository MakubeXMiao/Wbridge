"""Private durable jobs; transactions are short ownership, never execution leases."""
import contextlib
import hashlib
import json
import os
import sqlite3
import stat
import time
import urllib.parse


def _output_object(raw):
    if not isinstance(raw, (str, bytes)) or len(raw) > (1 << 20):
        raise ValueError("managed_output_metadata_invalid")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("managed_output_metadata_invalid")
            result[key] = value
        return result
    def constant(value):
        raise ValueError("managed_output_metadata_invalid")
    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    if not isinstance(value, dict):
        raise ValueError("managed_output_metadata_invalid")
    return value


def managed_output_admitted(store, name, envelope):
    """Read the durable publication fence before any managed send.

    This never constructs BackendState, creates a DB, or changes an unknown
    publication. Files left by a publishing crash are not sending authority.
    """
    if "backend_v1" not in envelope:
        return True
    if not isinstance(envelope["backend_v1"], dict) or not envelope["backend_v1"]:
        raise ValueError("managed_output_identity_invalid")
    identity = envelope.get("message_id")
    if not isinstance(identity, str) or name != identity + ".json":
        raise ValueError("managed_output_identity_invalid")
    path = os.path.join(store.state_dir, "backend_jobs.sqlite3")
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("managed_output_database_invalid")
    with open(store.session_path, "rb") as handle:
        session = _output_object(handle.read((1 << 20) + 1))
    uri = "file:%s?mode=ro" % urllib.parse.quote(path, safe="/")
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
        db.execute("PRAGMA query_only=ON")
        row = db.execute("SELECT substr(value,1,1048577) FROM metadata WHERE key='binding'").fetchone()
        binding = _output_object(row[0]) if row else None
        if (not isinstance(binding, dict) or type(binding.get("version")) is not int
                or binding["version"] != 1 or binding.get("base") != os.path.realpath(store.base)
                or not session.get("ilink_user_id") or not session.get("ilink_bot_id")
                or binding.get("owner") != session["ilink_user_id"]
                or binding.get("bot") != session["ilink_bot_id"]):
            raise ValueError("managed_output_session_mismatch")
        row = db.execute("SELECT phase,substr(payload,1,1048577) FROM outputs WHERE id=?", (identity,)).fetchone()
    if row is None or row[0] != "admitted":
        return False
    expected = _output_object(row[1])
    if not isinstance(expected, dict) or any(expected.get(key) != envelope.get(key) for key in (
            "message_id", "to_user_id", "text", "media_path", "client_key", "backend_v1")):
        raise ValueError("managed_output_envelope_mismatch")
    return True


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


class BackendState:
    def __init__(self, store, config, owner_id, bot_id):
        self.path = os.path.join(store.state_dir, "backend_jobs.sqlite3")
        self.binding = {"version": 1, "owner": owner_id, "bot": bot_id,
                        "config_digest": digest(config), "base": os.path.realpath(store.base)}
        connection = sqlite3.connect(self.path, timeout=2)
        try:
            os.chmod(self.path, 0o600)
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript('''
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, sender TEXT NOT NULL,
                    status TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS inputs (id TEXT PRIMARY KEY, sender TEXT NOT NULL,
                    kind TEXT NOT NULL, job_id TEXT, record TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY, status TEXT NOT NULL,
                    payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS outputs (id TEXT PRIMARY KEY, phase TEXT NOT NULL,
                    payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS routes (sender TEXT PRIMARY KEY, backend TEXT NOT NULL,
                    revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, session_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS remote_tasks (execution_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL, request_key TEXT NOT NULL, task_id TEXT,
                    identity TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS remote_tasks_scope_request
                    ON remote_tasks(scope_id, request_key);
                CREATE UNIQUE INDEX IF NOT EXISTS remote_tasks_scope_task
                    ON remote_tasks(scope_id, task_id) WHERE task_id IS NOT NULL;
            ''')
            row = connection.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
            if row and json.loads(row[0]) != self.binding:
                raise ValueError("managed state identity/config changed; use its original profile or a fresh bot/state")
            if not row:
                connection.execute("INSERT INTO metadata VALUES ('binding',?)", (encode(self.binding),))
            connection.commit()
        finally:
            connection.close()

    @contextlib.contextmanager
    def transaction(self):
        # External provider operations must occur AFTER leaving this block.
        # No refresh or approval wait extends this short transaction/ownership.
        connection = sqlite3.connect(self.path, timeout=2)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=FULL")
        started = time.monotonic()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            if time.monotonic() - started >= 90:
                raise TimeoutError("short state transaction exceeded ownership deadline")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def get_job(connection, job_id):
        row = connection.execute("SELECT payload FROM jobs WHERE id=?", (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def put_job(connection, job):
        connection.execute("INSERT OR REPLACE INTO jobs VALUES (?,?,?,?)", (
            job['execution_id'], job['sender_key'], job['status'], encode(job)))

    def recover(self, now):
        with self.transaction() as connection:
            for row in connection.execute("SELECT payload FROM jobs WHERE status IN "
                    "('running','waiting_approval','cancelling')").fetchall():
                job = json.loads(row[0])
                job.update(status="unknown", error_code="restart_requires_reconciliation", updated_at=now)
                self.put_job(connection, job)
            connection.execute("UPDATE approvals SET status='invalidated' WHERE status IN ('pending','deciding')")
            # A crash between intent and filesystem publication cannot prove send state.
            connection.execute("UPDATE outputs SET phase='unknown' WHERE phase='publishing'")
