"""Independent A inspection QA: real synthetic writers, immutable observations.

Fixtures prepare original SQLite/output state before the read-only boundary.
Only transport is synthetic. Changes injected between real observations are
explicit races, never evidence that inspection itself wrote source state.
"""
import contextlib
import copy
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_qa368_core_state as core
import test_remote_inspect as remote_fixture
from wechat_bridge import backend_state, cli, delivery_failures, dispatcher, ilink, media
from wechat_bridge import output_inspect as inspect_module, remote_tasks
from wechat_bridge.store import Store, atomic_write_json


def tree(base):
    base = Path(base)
    result = {}
    if not base.exists():
        return result
    for path in [base] + sorted(base.rglob("*")):
        info = path.lstat()
        row = dict(mode=info.st_mode, dev=info.st_dev, ino=info.st_ino,
            uid=info.st_uid, nlink=info.st_nlink, size=info.st_size,
            mtime_ns=info.st_mtime_ns, ctime_ns=info.st_ctime_ns)
        if stat.S_ISREG(info.st_mode):
            row["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        elif stat.S_ISLNK(info.st_mode):
            row["target"] = os.readlink(path)
        result[str(path.relative_to(base))] = row
    return result


@contextlib.contextmanager
def no_writers():
    with contextlib.ExitStack() as stack:
        for owner, name in ((Store, "__init__"), (backend_state.BackendState, "__init__"),
                (backend_state.BackendState, "transaction"), (backend_state.BackendState, "recover"),
                (cli, "get_store"), (dispatcher.Dispatcher, "acquire"),
                (dispatcher.Dispatcher, "publish"), (dispatcher.Dispatcher, "_start_next"),
                (remote_tasks.RemoteTaskJournal, "snapshot"), (remote_tasks.RemoteTaskJournal, "_transaction"),
                (remote_tasks.RemoteTaskJournal, "prepare"), (remote_tasks.RemoteTaskJournal, "begin_submit"),
                (remote_tasks.RemoteTaskJournal, "bind_task"), (ilink, "http_json"),
                (media, "http_json"), (media.urllib.request, "urlopen"),
                (os, "mkdir"), (os, "chmod"), (os, "unlink"), (os, "rename"), (os, "replace")):
            stack.enter_context(patch.object(owner, name,
                side_effect=AssertionError("inspection used forbidden writer/transport " + name)))
        yield


@contextlib.contextmanager
def core_case():
    fixture = core.CoreStateTests("runTest")
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.doCleanups()


class OutputInspectTests(unittest.TestCase):
    def setUp(self):
        self.fixture = core.CoreStateTests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.base = Path(self.fixture.store.base)
        self.output_id = self.envelope = None

    def unknown(self):
        if self.output_id is None:
            self.output_id, self.envelope = self.fixture.prepared_output()
            self.fixture.set_phase(self.output_id, "unknown")
        return self.output_id, self.envelope

    def copy(self, queue, value=None, *, raw=None):
        self.unknown()
        path = self.base / "outbox" / queue / (self.output_id + ".json")
        if raw is None:
            atomic_write_json(str(path), self.envelope if value is None else value)
        else:
            path.write_bytes(raw)
            path.chmod(0o600)
        return path

    def inspect(self, *, base=None, output_id=None, unchanged=True):
        self.unknown()
        chosen = self.base if base is None else Path(base)
        before = tree(chosen)
        try:
            with no_writers():
                return inspect_module.inspect_output(str(chosen), self.output_id if output_id is None else output_id)
        finally:
            if unchanged:
                self.assertEqual(tree(chosen), before, "inspection changed source bytes/identity/mode/stamps")

    def error(self, code=None, **kwargs):
        with self.assertRaises(inspect_module.OutputInspectError) as caught:
            self.inspect(**kwargs)
        self.assertRegex(str(caught.exception), r"^output_inspect_[a-z_]+$")
        if code:
            self.assertEqual(str(caught.exception), "output_inspect_" + code)
        return str(caught.exception)

    def assert_a_only(self, result):
        self.assertEqual(set(result), {"schema_version", "ok", "output_id", "phase", "inspection_only",
            "execution_allowed", "local_action_candidate", "would_clear_output_gate", "copies", "failed_review",
            "related_job", "other_blockers", "digests"})
        self.assertIs(result["inspection_only"], True)
        self.assertIs(result["execution_allowed"], False)
        self.assertEqual(result["would_clear_output_gate"], "not_evaluated")
        self.assertTrue({"global_gates_not_evaluated", "local_writer_exclusion_not_verified"} <= set(result["other_blockers"]))
        for digest in result["digests"].values():
            self.assertRegex(digest, r"^[a-f0-9]{64}$")
        self.assertEqual(result["related_job"]["remote_result"], "not_checked")

    def command(self, *, base=None, output_id=None):
        self.unknown()
        chosen = str(self.base if base is None else base)
        args = ["backends", "output-inspect", "--base", chosen,
                "--output-id", self.output_id if output_id is None else output_id]
        before = tree(Path(chosen))
        out, err = io.StringIO(), io.StringIO()
        with no_writers(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(args)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(tree(Path(chosen)), before)
        return code, out.getvalue()

    def test_real_publisher_crashes_before_and_after_pending_remain_unknown_and_immutable(self):
        for after_write in (False, True):
            with self.subTest(after_write=after_write), core_case() as f:
                oid, payload = f.prepared_output()
                original = dispatcher.atomic_write_json
                def crash(path, value):
                    if Path(path).parent == Path(f.store.pending_dir):
                        if after_write:
                            original(path, value)
                        raise core.InterruptedPublish()
                    return original(path, value)
                with patch.object(dispatcher, "atomic_write_json", side_effect=crash):
                    with self.assertRaises(core.InterruptedPublish):
                        f.d.publish()
                self.assertEqual(f.phase(oid), "publishing")
                f.restart(abrupt=True)
                self.assertEqual(f.phase(oid), "unknown")
                before = tree(f.store.base)
                with no_writers():
                    result = inspect_module.inspect_output(f.store.base, oid)
                self.assertEqual(tree(f.store.base), before)
                self.assertEqual(result["copies"]["pending"]["status"], "matching" if after_write else "absent")
                self.assertEqual(result["local_action_candidate"], "review_only")
                self.assert_a_only(result)
                self.assertEqual(f.http.calls, [])

    def test_four_queue_copies_report_real_raw_hashes_and_never_authorize_action(self):
        self.unknown()
        result = self.inspect()
        self.assertEqual(result["local_action_candidate"], "review_only")
        for queue in ("pending", "sending", "sent", "failed"):
            path = self.copy(queue)
            result = self.inspect()
            self.assertEqual(result["copies"][queue], {"status": "matching", "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
            self.assertEqual(result["local_action_candidate"], "review_only" if queue == "pending" else "blocked")
            self.assert_a_only(result)
        self.assertEqual({row["status"] for row in result["copies"].values()}, {"matching"})

    def test_matching_is_only_six_authority_fields_not_full_pending_or_b_eligibility(self):
        self.unknown()
        partial = {key:self.envelope.get(key) for key in
            ("message_id", "to_user_id", "text", "client_key", "backend_v1")}
        partial["context_token"] = "SYNTHETIC_CHANGED_CONTEXT_NOT_AUTHORITY"
        partial["arbitrary_extra"] = "SYNTHETIC not a complete sender envelope"
        self.copy("pending", partial)
        result = self.inspect()
        self.assertEqual(result["copies"]["pending"]["status"], "matching")
        self.assertEqual(result["local_action_candidate"], "review_only")
        self.assert_a_only(result)
        for field in ("message_id", "to_user_id", "text", "media_path", "client_key", "backend_v1"):
            changed = copy.deepcopy(self.envelope)
            changed[field] = {"account_scope": True, "output_kind": "control"} if field == "backend_v1" else "SYNTHETIC_CONFLICT"
            self.copy("pending", changed)
            with self.subTest(authority=field):
                result = self.inspect()
                self.assertEqual(result["copies"]["pending"]["status"], "conflict")
                self.assertEqual(result["local_action_candidate"], "blocked")
                self.assertIn("copy_conflict", result["other_blockers"])

    def test_invalid_target_json_is_a_blocked_copy_not_an_empty_queue(self):
        for raw in (b"not JSON", b"[]", b'{"message_id":"a","message_id":"b"}'):
            with self.subTest(raw_size=len(raw)):
                self.copy("pending", raw=raw)
                result = self.inspect()
                self.assertEqual(result["copies"]["pending"]["status"], "invalid")
                self.assertEqual(result["local_action_candidate"], "blocked")
                self.assertIn("copy_invalid", result["other_blockers"])

    def test_failed_review_uses_real_file_sha_decision_and_never_clears_output_gate(self):
        self.unknown()
        value = dict(self.envelope, delivery_outcome="unknown")
        path = self.copy("failed", value)
        self.assertEqual(self.inspect()["failed_review"], "unknown_open")
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        delivery_failures.reconcile(str(self.base), path.name, sha, "received", self.fixture.now)
        result = self.inspect()
        self.assertEqual(result["failed_review"], "closed")
        self.assertEqual(result["local_action_candidate"], "blocked")
        self.assert_a_only(result)
        self.copy("failed", dict(value, synthetic_revision="new exact bytes, same six authority"))
        result = self.inspect()
        self.assertEqual(result["failed_review"], "unknown_open")
        self.assertIn("failed_unknown_unreviewed", result["other_blockers"])

    def test_related_unknown_job_is_bound_and_reported_without_any_recovery(self):
        f = self.fixture
        f.receive("synthetic-job-inspect", "SYNTHETIC_PRIVATE_INPUT")
        f.d.ingest(); f.d._start_next()
        self.assertTrue(f.started.wait(1))
        execution = f.rows("jobs")[0]["id"]
        f.d._unknown(execution, "SYNTHETIC uncertainty")
        row = f.rows("outputs")[-1]
        self.output_id, self.envelope = row["id"], json.loads(row["payload"])
        f.set_phase(self.output_id, "unknown")
        result = self.inspect()
        self.assertEqual(result["related_job"]["state"], "unknown")
        self.assertIn("related_job_nonterminal", result["other_blockers"])
        self.assert_a_only(result)
        text = json.dumps(result)
        for secret in (execution, self.envelope["backend_v1"]["attempt_id"],
                       self.envelope["backend_v1"]["backend_instance_ref"], "SYNTHETIC_PRIVATE_INPUT"):
            self.assertNotIn(secret, text)

    def test_original_pepe_mapping_is_select_only_and_remote_result_stays_not_checked(self):
        rf = remote_fixture.RemoteInspectTests("runTest")
        rf.setUp()
        try:
            with rf.state.transaction() as db:
                job = rf.state.get_job(db, rf.execution)
                dispatcher.Dispatcher._output(SimpleNamespace(account=job["account_scope"], clock=lambda:1001),
                    db, "synthetic-pepe-output", job["records"][-1], rf.body, "final", job)
                row = db.execute("SELECT id,payload FROM outputs ORDER BY rowid DESC LIMIT 1").fetchone()
                oid = row["id"]
                db.execute("UPDATE outputs SET phase='unknown' WHERE id=?", (oid,))
            for phase in ("prepared", "submitting", "bound"):
                if phase == "submitting": rf.journal.begin_submit()
                if phase == "bound": rf.journal.bind_task(rf.task)
                before = tree(rf.base)
                with no_writers():
                    result = inspect_module.inspect_output(str(rf.base), oid)
                self.assertEqual(tree(rf.base), before)
                self.assertEqual(result["related_job"]["remote_state"], phase)
                self.assertEqual(result["related_job"]["backend"], "pepe")
                self.assert_a_only(result)
                for secret in rf.private + [rf.execution, rf.job["attempt_id"], rf.job["backend_instance_ref"], rf.task]:
                    self.assertNotIn(secret, json.dumps(result))
        finally:
            rf.doCleanups()

    def test_cli_success_and_errors_never_echo_private_body_credentials_paths_or_attempts(self):
        self.unknown()
        secrets = ("SYNTHETIC_PRIVATE_BODY", "SYNTHETIC_PRIVATE_CONTEXT", "SYNTHETIC_PRIVATE_TOKEN",
                   str(self.base), "/SYNTHETIC_PRIVATE_MEDIA_PATH", core.OWNER, core.BOT)
        self.envelope.update(text=secrets[0], context_token=secrets[1], media_path=secrets[4])
        with self.fixture.d.state.transaction() as db:
            db.execute("UPDATE outputs SET payload=? WHERE id=?", (json.dumps(self.envelope), self.output_id))
        self.copy("pending")
        with patch.dict(os.environ, {"SYNTHETIC_PROVIDER_CREDENTIAL": secrets[2]}):
            code, output = self.command()
        self.assertEqual(code, 0)
        self.assert_a_only(json.loads(output))
        for secret in secrets:
            self.assertNotIn(secret, output)
        self.assertEqual(self.fixture.http.calls, [])
        self.envelope["text"] = {"bad": secrets[0]}
        with self.fixture.d.state.transaction() as db:
            db.execute("UPDATE outputs SET payload=? WHERE id=?", (json.dumps(self.envelope), self.output_id))
        code, output = self.command()
        self.assertEqual(code, 1)
        self.assertEqual(set(json.loads(output)), {"ok", "error", "inspection_only", "execution_allowed"})
        for secret in secrets:
            self.assertNotIn(secret, output)

    def test_missing_roots_ids_and_cli_parameter_errors_do_not_construct_runtime(self):
        self.unknown()
        missing = Path(self.fixture.temp.name) / "absent" / "nested"
        self.error(base=missing)
        self.assertFalse(missing.exists())
        for identity in ("absent-output", "../bad", "x" * 181, True, "bad\nID"):
            self.error(output_id=identity)
        for args in (["backends", "output-inspect"],
                     ["backends", "output-inspect", "--output-id", self.output_id, "--execution-id", "bad"],
                     ["backends", "remote-inspect", "--execution-id", "bad", "--output-id", self.output_id]):
            before = tree(self.base)
            with no_writers(), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as caught:
                cli.main(args)
            self.assertEqual(caught.exception.code, 2)
            self.assertEqual(tree(self.base), before)

    def test_existing_sqlite_auxiliary_objects_and_wal_are_refused_without_cleanup(self):
        self.unknown()
        path = Path(self.fixture.d.state.path)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(path) + suffix)
            sidecar.write_bytes(b"SYNTHETIC retained auxiliary evidence")
            sidecar.chmod(0o600)
            try:
                self.error("sqlite_auxiliary_requires_review")
            finally:
                sidecar.unlink()
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        self.error("sqlite_auxiliary_requires_review")

    def test_real_state_flock_and_independent_sqlite_exclusive_lock_fail_closed(self):
        self.unknown()
        fd = os.open(self.base / "state", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.error("storage_unavailable")
        finally:
            os.close(fd)
        script = "import sqlite3,sys;d=sqlite3.connect(sys.argv[1]);d.execute('BEGIN EXCLUSIVE');print('READY',flush=True);sys.stdin.read(1);d.rollback();d.close()"
        writer = subprocess.Popen([sys.executable, "-I", "-B", "-c", script, self.fixture.d.state.path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(writer.stdout.readline().strip(), "READY")
            self.error("storage_unavailable")
        finally:
            writer.communicate("x", timeout=10)
        self.assertEqual(writer.returncode, 0)

    def test_target_file_safety_case_alias_and_size_bounds_never_report_empty(self):
        path = self.copy("pending")
        path.chmod(0o644)
        self.error()
        path.chmod(0o600)
        alias = path.with_name(self.output_id.upper() + ".json")
        path.rename(alias)
        self.error("inconsistent")
        alias.rename(path)
        path.write_bytes(b"x" * ((1 << 20) + 1))
        self.error("metadata_unavailable")
        path.unlink()
        path.symlink_to(self.base / "session.json")
        self.error()

    def test_bad_canonical_journal_is_not_ignored_when_failed_is_empty(self):
        self.unknown()
        journal = self.base / "state/dead_letter_reviews.json"
        atomic_write_json(str(journal), {"schema_version": 1, "records": {"SYNTHETIC-invalid-key": {}}})
        self.error("inconsistent")

    def test_observed_file_directory_database_and_root_changes_return_inconsistent(self):
        for mutation in ("inplace", "unrelated-entry", "database", "root-replace"):
            with self.subTest(mutation=mutation), core_case() as f:
                oid, envelope = f.prepared_output(); f.set_phase(oid, "unknown")
                base = Path(f.store.base); target = base / "outbox/pending" / (oid + ".json")
                atomic_write_json(str(target), envelope)
                original = inspect_module._observe; calls = []
                moved = base.with_name("moved-original")
                def change_after_first(*args, **kwargs):
                    result = original(*args, **kwargs); calls.append(True)
                    if len(calls) == 1:
                        if mutation == "inplace":
                            info = target.stat(); raw = target.read_bytes()
                            changed = raw.replace(b"context_token", b"context_tokeN", 1)
                            self.assertEqual(len(changed), len(raw))
                            with target.open("r+b") as stream: stream.write(changed)
                            os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
                        elif mutation == "unrelated-entry":
                            atomic_write_json(str(base / "outbox/sent/unrelated.json"), {"synthetic": True})
                        elif mutation == "database":
                            info = Path(f.d.state.path).stat()
                            os.utime(f.d.state.path, ns=(info.st_atime_ns, info.st_mtime_ns + 1000000))
                        else:
                            base.rename(moved); base.mkdir(mode=0o700)
                    return result
                try:
                    # Actual sources are read twice; only the race checkpoint is wrapped.
                    with patch.object(inspect_module, "_observe", side_effect=change_after_first):
                        with self.assertRaisesRegex(inspect_module.OutputInspectError, "^output_inspect_inconsistent$"):
                            inspect_module.inspect_output(str(base), oid)
                finally:
                    if moved.exists():
                        base.rmdir(); moved.rename(base)

    def test_generated_column_is_rejected_despite_matching_table_info(self):
        self.unknown()
        with self.fixture.d.state.transaction() as db:
            db.execute("ALTER TABLE outputs ADD COLUMN extra TEXT GENERATED ALWAYS AS (id) VIRTUAL")
            self.assertEqual(len(db.execute("PRAGMA table_info(outputs)").fetchall()), 3)
        self.error("schema_incompatible")

    def test_bad_database_schema_and_binding_return_fixed_errors_without_writes(self):
        self.unknown()
        with self.fixture.d.state.transaction() as db:
            value = json.loads(db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()[0])
            value["owner"] = "SYNTHETIC_WRONG_BINDING_OWNER"
            db.execute("UPDATE metadata SET value=? WHERE key='binding'", (json.dumps(value),))
        self.error("identity_mismatch")
        with self.fixture.d.state.transaction() as db:
            db.execute("ALTER TABLE outputs RENAME TO old_outputs")
            db.execute("CREATE TABLE outputs(id TEXT PRIMARY KEY,phase BLOB NOT NULL,payload TEXT NOT NULL)")
            db.execute("INSERT INTO outputs SELECT * FROM old_outputs")
        self.error("schema_incompatible")


if __name__ == "__main__":
    unittest.main()
