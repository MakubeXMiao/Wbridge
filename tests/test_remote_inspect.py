"""Single-execution inspection against synthetic, original PEPE journal state.

Fixtures use the real writer before inspection. Inspection may neither construct
runtime state nor call the journal's transactional snapshot/write helpers.
"""
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_bridge import backend_state, cli, remote_tasks
from wechat_bridge.backend_state import BackendState, digest, encode
from wechat_bridge.pepe_core import prepare_pepe_request
from wechat_bridge.store import Store


class RemoteInspectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="remote-inspect-synthetic-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "original-runtime"
        self.store = Store(str(self.base))
        self.addCleanup(self.store.close)
        self.owner = "SYNTHETIC_PRIVATE_OWNER"
        self.bot = "SYNTHETIC_PRIVATE_BOT"
        self.body = "SYNTHETIC_PRIVATE_BODY do not print"
        self.context = "SYNTHETIC_PRIVATE_CONTEXT"
        self.instructions = "SYNTHETIC_PRIVATE_INSTRUCTIONS do not print"
        self.selected = {
            "provider": "pepe", "transport": "http", "instance_id": "synthetic-instance",
            "base_url": "https://synthetic-private-service.example.invalid",
            "credential_env": "SYNTHETIC_PRIVATE_CREDENTIAL",
            "tenant": "SYNTHETIC_PRIVATE_TENANT", "principal": "SYNTHETIC_PRIVATE_PRINCIPAL",
            "queue": "synthetic-private-queue", "queue_ownership": "single_store",
            "instructions": self.instructions,
            "execution_policy": {"mode": "native_delegate", "approval": "platform_native"},
        }
        self.state = BackendState(self.store, {"schema_version": 1, "account_scope": "synthetic-account"},
                                  self.owner, self.bot)
        self.path = Path(self.state.path)
        self.job = {
            "execution_id": "job-synthetic-inspect", "attempt_id": "attempt-original",
            "backend_instance_ref": self.selected["instance_id"],
            "account_scope": "synthetic-account", "sender_key": self.owner,
            "backend_id": "pepe", "conversation_key": "synthetic-conversation",
            "route_revision": 1, "status": "running", "deadline_at": 2000.0, "events": [],
            "records": [{"message_id": "source-original", "from_user_id": self.owner,
                         "context_token": self.context, "text": self.body,
                         "input_provenance": {"schema_version": 1, "single_chat": True,
                                              "item_types": [1]}}],
        }
        with self.state.transaction() as db:
            self.state.put_job(db, self.job)
        prepared = prepare_pepe_request(self.state, self.job, self.selected, 1000.0,
                                        clock=lambda: 1000.0)
        self.journal = prepared["remote_task_journal"]
        self.frozen = prepared["remote_task"]
        self.execution = self.job["execution_id"]
        self.task = "provider-task-original-17"
        # These files deliberately are not needed to inspect the frozen DB.
        Path(self.store.session_path).write_text("SYNTHETIC_PRIVATE_TOKEN unreadable identity")
        (Path(self.store.state_dir) / "backends.json").write_text("SYNTHETIC_PRIVATE_CONFIG")
        self.private = [self.owner, self.bot, self.body, self.context, self.instructions,
                        self.selected["base_url"], self.selected["tenant"],
                        self.selected["principal"], self.selected["queue"],
                        self.selected["credential_env"], self.frozen["submit"]["idempotency_key"],
                        "SYNTHETIC_PRIVATE_TOKEN", "SYNTHETIC_PRIVATE_CONFIG"]

    def module(self):
        from wechat_bridge import remote_inspect
        return remote_inspect

    def tree(self, base=None):
        base = Path(base or self.base)
        paths = [base] + sorted(base.rglob("*")) if base.exists() else []
        result = {}
        for path in paths:
            info = path.lstat()
            entry = {"mode": stat.S_IMODE(info.st_mode), "mtime_ns": info.st_mtime_ns,
                     "ctime_ns": info.st_ctime_ns,
                     "kind": stat.S_IFMT(info.st_mode)}
            if path.is_file():
                entry.update(size=info.st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            elif path.is_symlink():
                entry["target"] = os.readlink(path)
            result[str(path.relative_to(base))] = entry
        return result

    @contextlib.contextmanager
    def no_runtime_writes(self):
        with contextlib.ExitStack() as stack:
            for owner, name in ((cli, "get_store"), (Store, "__init__"),
                                (BackendState, "__init__"), (BackendState, "transaction"),
                                (remote_tasks.RemoteTaskJournal, "snapshot"),
                                (remote_tasks.RemoteTaskJournal, "_transaction"),
                                (remote_tasks.RemoteTaskJournal, "prepare"),
                                (remote_tasks.RemoteTaskJournal, "begin_submit"),
                                (remote_tasks.RemoteTaskJournal, "bind_task")):
                stack.enter_context(patch.object(owner, name,
                    side_effect=AssertionError("inspection called runtime/write helper " + name)))
            yield

    def inspect(self, execution=None, base=None):
        module = self.module()
        with self.no_runtime_writes():
            return module.inspect_remote_task(str(base or self.base),
                                              self.execution if execution is None else execution)

    def command(self, *extra, base=None):
        args = ["backends", "remote-inspect", "--execution-id", self.execution,
                "--base", str(self.base if base is None else base), *extra]
        output, errors = io.StringIO(), io.StringIO()
        with self.no_runtime_writes(), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(errors):
            code = cli.main(args)
        self.assertEqual(errors.getvalue(), "")
        return code, output.getvalue()

    def assert_private(self, value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        for secret in self.private:
            self.assertNotIn(secret, text)

    def assert_error(self, *, execution=None, base=None):
        before = self.tree(base)
        with self.assertRaises(self.module().RemoteInspectError) as caught:
            self.inspect(execution=execution, base=base)
        self.assertRegex(str(caught.exception), r"^remote_inspect_[a-z0-9_]+$")
        self.assert_private(str(caught.exception))
        self.assertEqual(before, self.tree(base))

    def replace_job(self, **changes):
        with self.state.transaction() as db:
            job = self.state.get_job(db, self.execution)
            job.update(changes)
            self.state.put_job(db, job)

    def change_frozen(self, change, *, row_change=None):
        with self.state.transaction() as db:
            value = json.loads(db.execute("SELECT payload FROM remote_tasks WHERE execution_id=?",
                                          (self.execution,)).fetchone()[0])
            change(value)
            db.execute("UPDATE remote_tasks SET payload=? WHERE execution_id=?", (encode(value), self.execution))
            if row_change:
                row_change(db, value)

    def test_prepared_submitting_bound_and_unknown_are_inspected_without_transition(self):
        for phase, status in (("prepared", "running"), ("submitting", "running"),
                              ("bound", "running"), ("bound", "unknown")):
            with self.subTest(phase=phase, status=status):
                if phase == "submitting":
                    self.journal.begin_submit()
                elif phase == "bound" and status == "running":
                    self.journal.bind_task(self.task)
                if status == "unknown":
                    self.replace_job(status=status)
                before = self.tree()
                result = self.inspect()
                self.assertIs(result["ok"], True)
                self.assertEqual(set(result), {"schema_version", "ok", "execution_id", "submit_state",
                    "job_status", "task_id", "inspection_only", "remote_result", "mapping"})
                self.assertIs(type(result["schema_version"]), int)
                self.assertEqual(result["schema_version"], 1)
                self.assertEqual(result["execution_id"], self.execution)
                self.assertEqual(result["submit_state"], phase)
                self.assertEqual(result["job_status"], status)
                self.assertEqual(result.get("task_id"), self.task if phase == "bound" else None)
                self.assertIs(result["inspection_only"], True)
                self.assertEqual(result["remote_result"], "not_checked")
                self.assertTrue(result["mapping"])
                for key, value in result["mapping"].items():
                    self.assertRegex(key, r"^[a-z_]+_digest$")
                    self.assertIs(type(value), str)
                    self.assertRegex(value, r"^[a-f0-9]{64}$")
                self.assertEqual(result["mapping"]["input_digest"], self.frozen["input_digest"])
                self.assertEqual(result["mapping"]["submit_digest"], self.frozen["submit_digest"])
                self.assert_private(result)
                self.assertEqual(before, self.tree())

    def test_cli_outputs_only_mapping_metadata_and_preserves_original_database(self):
        self.journal.begin_submit()
        self.journal.bind_task(self.task)
        before = self.tree()
        with patch.dict(os.environ, {self.selected["credential_env"]: "SYNTHETIC_PRIVATE_PROVIDER_TOKEN"}):
            code, output = self.command()
        self.assertEqual(code, 0)
        result = json.loads(output)
        self.assertEqual(result["task_id"], self.task)
        self.assert_private(output)
        self.assertNotIn("SYNTHETIC_PRIVATE_PROVIDER_TOKEN", output)
        self.assertEqual(before, self.tree())

    def test_missing_runtime_and_missing_database_do_not_create_any_directory(self):
        for base in (Path(self.temp.name) / "not-created" / "nested", self.base / "empty-runtime"):
            with self.subTest(base=base.name):
                before = self.tree(Path(self.temp.name))
                self.assert_error(base=base)
                self.assertFalse(base.exists())
                self.assertEqual(before, self.tree(Path(self.temp.name)))
        self.path.unlink()
        before = self.tree()
        self.assert_error()
        self.assertFalse(self.path.exists())
        self.assertEqual(before, self.tree())

    def test_wrong_execution_and_missing_journal_are_not_reported_as_unsubmitted(self):
        self.assert_error(execution="unknown-execution")
        with self.state.transaction() as db:
            db.execute("DELETE FROM remote_tasks WHERE execution_id=?", (self.execution,))
        self.assert_error()
        code, output = self.command()
        self.assertEqual(code, 1)
        result = json.loads(output)
        self.assertIs(result["ok"], False)
        self.assertNotIn("task_id", result)
        self.assertNotIn("submit_state", result)
        self.assert_private(output)

    def test_invalid_or_absent_execution_is_rejected_without_lookup_or_creation(self):
        for identity in ("", "../traversal", "bad\nID", "x" * 257, None, True):
            with self.subTest(identity_type=type(identity).__name__):
                if identity is None:
                    with self.assertRaises(self.module().RemoteInspectError):
                        self.module().inspect_remote_task(str(self.base), None)
                else:
                    self.assert_error(execution=identity)
        before = self.tree()
        with self.no_runtime_writes(), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_code:
            cli.main(["backends", "remote-inspect", "--base", str(self.base)])
        self.assertEqual(exit_code.exception.code, 2)
        self.assertEqual(before, self.tree())
        # An explicitly empty path must not silently select a valid runtime
        # from the environment, which would inspect a different source.
        with patch.dict(os.environ, {"WECHAT_BRIDGE_DIR": str(self.base)}):
            code, output = self.command(base="")
        self.assertEqual(code, 1)
        self.assertRegex(json.loads(output)["error"], r"^remote_inspect_[a-z0-9_]+$")
        self.assertEqual(before, self.tree())

    def test_bad_table_schema_and_view_are_rejected_without_repair(self):
        original = self.path.read_bytes()
        for sql in ("DROP TABLE remote_tasks", "ALTER TABLE jobs RENAME COLUMN status TO hidden_status",
                    "DROP TABLE remote_tasks; CREATE VIEW remote_tasks AS SELECT * FROM jobs"):
            with self.subTest(sql=sql.split()[0:3]):
                self.path.write_bytes(original)
                with sqlite3.connect(str(self.path)) as db:
                    db.executescript(sql)
                self.assert_error()

    def test_binding_type_original_root_and_frozen_binding_are_checked(self):
        original = self.path.read_bytes()
        cases = ({"version": True}, {"version": 2}, {"base": str(self.base / "wrong-root")},
                 {"config_digest": "not-a-sha"}, {"owner": "other-owner"},
                 {"unexpected_secret": self.body})
        for change in cases:
            with self.subTest(field=next(iter(change))):
                self.path.write_bytes(original)
                with self.state.transaction() as db:
                    binding = json.loads(db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()[0])
                    binding.update(change)
                    db.execute("UPDATE metadata SET value=? WHERE key='binding'", (encode(binding),))
                self.assert_error()

    def test_changed_job_attempt_instance_or_sender_cannot_reuse_original_frozen_mapping(self):
        original = self.path.read_bytes()
        for key, value in (("attempt_id", "other-attempt"), ("backend_instance_ref", "other-instance"),
                           ("sender_key", "SYNTHETIC_OTHER_OWNER"),
                           ("account_scope", "other-account")):
            with self.subTest(key=key):
                self.path.write_bytes(original)
                self.replace_job(**{key: value})
                self.assert_error()

    def test_frozen_identity_binding_version_bool_or_float_cannot_equal_original_integer(self):
        original = self.path.read_bytes()
        for version in (True, 1.0):
            with self.subTest(version_type=type(version).__name__):
                self.path.write_bytes(original)
                with self.state.transaction() as db:
                    identity = json.loads(db.execute("SELECT identity FROM remote_tasks").fetchone()[0])
                    identity["state_binding"]["version"] = version
                    db.execute("UPDATE remote_tasks SET identity=?", (encode(identity),))
                self.assert_error()

    def test_job_input_and_frozen_input_digest_are_actually_bound(self):
        original = self.path.read_bytes()
        for target in ("job-body", "record-owner", "input-digest", "submit-body-with-recomputed-digest"):
            with self.subTest(target=target):
                self.path.write_bytes(original)
                if target in ("job-body", "record-owner"):
                    records = copy.deepcopy(self.job["records"])
                    if target == "job-body":
                        records[0]["text"] = "SYNTHETIC_PRIVATE_CHANGED_BODY"
                    else:
                        records[0]["from_user_id"] = "SYNTHETIC_PRIVATE_FOREIGN_RECORD_OWNER"
                    self.replace_job(records=records)
                elif target == "input-digest":
                    self.change_frozen(lambda frozen: frozen.update(input_digest="b" * 64))
                else:
                    def changed(frozen):
                        frozen["submit"]["payload"]["messages"][0]["content"] = "SYNTHETIC_PRIVATE_CHANGED_BODY"
                        frozen["submit_digest"] = digest(frozen["submit"])
                    self.change_frozen(changed)
                self.assert_error()

    def test_frozen_submit_scope_and_derived_request_key_must_be_consistent(self):
        original = self.path.read_bytes()
        for target in ("submit-digest", "scope-digest", "derived-key"):
            with self.subTest(target=target):
                self.path.write_bytes(original)
                if target == "submit-digest":
                    self.change_frozen(lambda frozen: frozen.update(submit_digest="c" * 64))
                elif target == "scope-digest":
                    with self.state.transaction() as db:
                        db.execute("UPDATE remote_tasks SET scope_id=?", ("d" * 64,))
                else:
                    def changed(frozen):
                        frozen["submit"]["idempotency_key"] = "wbr-" + "e" * 64
                        frozen["submit_digest"] = digest(frozen["submit"])
                    self.change_frozen(changed, row_change=lambda db, value: db.execute(
                        "UPDATE remote_tasks SET request_key=?", (value["submit"]["idempotency_key"],)))
                self.assert_error()

    def test_arbitrary_status_or_non_pepe_job_is_not_echoed_or_accepted(self):
        original = self.path.read_bytes()
        for changes in ({"status": self.body}, {"backend_id": "codex"}):
            with self.subTest(field=next(iter(changes))):
                self.path.write_bytes(original)
                self.replace_job(**changes)
                self.assert_error()
                code, output = self.command()
                self.assertEqual(code, 1)
                self.assertIs(json.loads(output)["ok"], False)
                self.assert_private(output)

    def test_readonly_database_and_directory_are_inspected_without_content_metadata_changes(self):
        root_mode, state_mode = self.base.stat().st_mode, Path(self.store.state_dir).stat().st_mode
        db_mode = self.path.stat().st_mode
        self.path.chmod(0o400)
        Path(self.store.state_dir).chmod(0o500)
        self.base.chmod(0o500)
        try:
            before = self.tree()
            result = self.inspect()
            self.assertIs(result["ok"], True)
            self.assertEqual(before, self.tree())
        finally:
            self.base.chmod(stat.S_IMODE(root_mode))
            Path(self.store.state_dir).chmod(stat.S_IMODE(state_mode))
            self.path.chmod(stat.S_IMODE(db_mode))

    def test_existing_journal_or_shm_is_preserved_and_never_recovered(self):
        for suffix in ("-journal", "-shm", "-wal"):
            with self.subTest(suffix=suffix):
                sidecar = Path(str(self.path) + suffix)
                sidecar.write_bytes(b"SYNTHETIC retained recovery evidence")
                sidecar.chmod(0o600)
                try:
                    self.assert_error()
                finally:
                    sidecar.unlink()

    def test_wal_only_new_mapping_is_rejected_instead_of_returning_stale_task_id(self):
        self.journal.begin_submit()
        self.journal.bind_task(self.task)
        db = sqlite3.connect(str(self.path))
        self.addCleanup(db.close)
        self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        row = db.execute("SELECT payload FROM remote_tasks").fetchone()
        payload = json.loads(row[0])
        payload["task_id"] = "provider-task-new-in-uncheckpointed-wal"
        db.execute("UPDATE remote_tasks SET task_id=?,payload=?",
                   (payload["task_id"], encode(payload)))
        db.commit()
        self.assertGreater(Path(str(self.path) + "-wal").stat().st_size, 32)
        before = self.tree()
        self.assert_error()
        code, output = self.command()
        self.assertEqual(code, 1)
        result = json.loads(output)
        self.assertIs(result["ok"], False)
        self.assertNotIn(self.task, output)
        self.assertNotIn(payload["task_id"], output)
        self.assertNotIn("task_id", result)
        self.assertEqual(before, self.tree())

    def test_actual_sqlite_connection_is_readonly_and_uses_no_immediate_transaction(self):
        actual_connect = sqlite3.connect
        connections, sql, denials = [], [], []

        class Observe(sqlite3.Connection):
            probed = False

            def execute(connection, statement, *args, **kwargs):
                sql.append(statement)
                result = super().execute(statement, *args, **kwargs)
                if statement.lstrip().upper().startswith("SELECT") and connection.in_transaction and not connection.probed:
                    connection.probed = True
                    try:
                        super().execute("UPDATE remote_tasks SET task_id='SYNTHETIC_FORBIDDEN_WRITE'")
                    except sqlite3.DatabaseError as error:
                        denials.append(type(error).__name__)
                    else:
                        raise AssertionError("inspection's actual SQLite connection permitted a write")
                return result

        def tracked(database, *args, **kwargs):
            connections.append((database, kwargs.get("uri")))
            return actual_connect(database, *args, factory=Observe, **kwargs)

        before = self.tree()
        with patch.object(sqlite3, "connect", tracked):
            result = self.inspect()
        self.assertIs(result["ok"], True)
        self.assertTrue(connections)
        self.assertTrue(denials)
        for uri, is_uri in connections:
            self.assertIs(is_uri, True)
            self.assertIn("mode=ro", uri)
            self.assertNotIn("immutable", uri)
            self.assertNotIn("nolock", uri)
        self.assertFalse(any("BEGIN IMMEDIATE" in statement.upper() for statement in sql))
        self.assertTrue(any(statement.strip().upper() == "BEGIN" for statement in sql))
        self.assertEqual(before, self.tree())

    def test_actual_guard_blocks_independent_wal_switch_before_and_during_snapshot_only(self):
        actual_connect = sqlite3.connect
        attempts = []
        writer = """import json,sqlite3,sys
db=sqlite3.connect(sys.argv[1],timeout=0,isolation_level=None)
try:
 try:
  mode=db.execute('PRAGMA journal_mode=WAL').fetchone()[0]
  print(json.dumps({'status':'changed','mode':mode}))
 except sqlite3.Error as error:
  print(json.dumps({'status':'blocked','code':getattr(error,'sqlite_errorcode',None)}))
finally: db.close()
"""

        def try_writer():
            # Do not open/read/close the source inode in this parent while
            # the production POSIX bridge is held. Only another process may
            # contend here, since POSIX locks belong to the calling process.
            completed = subprocess.run([sys.executable, "-I", "-B", "-c", writer, str(self.path)],
                                       text=True, capture_output=True, timeout=5)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(completed.stdout)

        class Observe(sqlite3.Connection):
            checked = False

            def execute(connection, statement, *args, **kwargs):
                result = super().execute(statement, *args, **kwargs)
                if statement.lstrip().upper().startswith("SELECT") and connection.in_transaction and not connection.checked:
                    connection.checked = True
                    attempts.append(("sqlite_snapshot", try_writer()))
                return result

        def tracked(database, *args, **kwargs):
            attempts.append(("before_sqlite_connect", try_writer()))
            return actual_connect(database, *args, factory=Observe, **kwargs)

        before = self.tree()
        with patch.object(sqlite3, "connect", tracked):
            result = self.inspect()
        self.assertIs(result["ok"], True)
        self.assertEqual([stage for stage, result in attempts],
                         ["before_sqlite_connect", "sqlite_snapshot"])
        for stage, result in attempts:
            with self.subTest(stage=stage):
                self.assertEqual(result, {"status": "blocked", "code": sqlite3.SQLITE_BUSY})
        self.assertEqual(before, self.tree())
        self.assertEqual(try_writer(), {"status": "changed", "mode": "wal"})

    def test_cli_help_clearly_describes_inspection_not_recovery(self):
        text = io.StringIO()
        with contextlib.redirect_stdout(text), self.assertRaises(SystemExit) as exit_code:
            cli.main(["backends", "--help"])
        self.assertEqual(exit_code.exception.code, 0)
        self.assertIn("remote-inspect", text.getvalue())


if __name__ == "__main__":
    unittest.main()
