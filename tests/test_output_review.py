"""Single-output maintenance. Only host authority and provider edges are synthetic."""
import contextlib
import datetime
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_qa368_core_state as core
import test_pepe_core_dispatcher as pepe
from wechat_bridge import backend_state, cli, output_review as review
from wechat_bridge import output_maintenance_profile as authority
from wechat_bridge.media_retention import MediaRetention
from wechat_bridge.store import Store, atomic_write_json


class ReviewTests(unittest.TestCase):
    def setUp(self):
        f = self.f = core.CoreStateTests("runTest")
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.oid, self.envelope = f.prepared_output()
        f.set_phase(self.oid, "unknown")
        f.d.close()
        f.store.close()
        self.base = os.path.realpath(f.store.base)
        self.state = Path(self.base) / "state"
        self.reviews = self.state / review._REVIEW_ROOT
        self.pending = Path(f.store.pending_dir) / (self.oid + ".json")
        atomic_write_json(self.state / "backends.json", f.config)
        for name in review._LOCKS:
            (self.state / name).touch(mode=0o600, exist_ok=True)
            (self.state / name).chmod(0o600)
        self.root = Path(f.temp.name) / "authority"
        self.root.mkdir()
        for name in ("decisions", "revoked", "system", "cgroup/wbridge.slice/wbridge-managed.service"):
            (self.root / name).mkdir(parents=True)
        self.process = self.root / "proc/123"
        self.process.mkdir(parents=True)
        (self.process / "cmdline").write_bytes(os.fsencode(sys.executable) + b"\0-I\0-B\0-m\0wechat_bridge\0serve\0")
        (self.process / "exe").symlink_to(sys.executable)
        (self.process / "cwd").symlink_to(self.base)
        self.mask = self.root / "system" / authority._UNIT
        self.events = self.root / "cgroup/wbridge.slice/cgroup.events"
        self.events.write_text("populated 1\n")
        (self.root / "cgroup/cgroup.controllers").touch()
        (self.events.parent / authority._UNIT / "cgroup.procs").write_text("123\n")
        self.source = self.root / "00.jsonl"
        self.session_id = str(uuid.uuid4())
        self.uid = os.geteuid() + 1
        self.profile = dict(version=1, uid=self.uid, session_uid=os.geteuid(), base=self.base,
                            session=str(self.source), session_id=self.session_id, runtime=authority.runtime_identity())
        atomic_write_json(self.root / "profile.json", self.profile)
        stack = f.patches
        for name, value in (("_ROOT", self.root), ("_SYSTEM", self.mask.parent),
                            ("_CGROUP", self.root / "cgroup"), ("_PROC", self.process.parent),
                            ("_ADMIN", os.geteuid())):
            stack.enter_context(patch.object(authority, name, value))
        # Model distinct OS principals only at the authority boundary.
        mock_os = stack.enter_context(patch.object(authority, "os", wraps=os))
        for name in ("O_RDONLY", "O_WRONLY", "O_DIRECTORY", "O_CREAT", "O_EXCL", "O_NOFOLLOW", "O_NONBLOCK"):
            setattr(mock_os, name, getattr(os, name))
        mock_os.path = os.path
        self.euid = mock_os.geteuid
        self.euid.return_value = self.uid
        system = stack.enter_context(patch.object(authority, "sys", wraps=sys))
        system.platform, system.version, system.executable = "linux", sys.version, sys.executable
        stack.enter_context(patch.object(authority, "_trusted", side_effect=lambda p, **kw: p))
        stack.enter_context(patch.object(authority, "launch_identity", return_value="b" * 64))
        self.live = dict(Id=authority._UNIT, ActiveState="active", User=str(self.uid),
                         ControlGroup="/wbridge.slice/" + authority._UNIT, Slice="wbridge.slice",
                         KillMode="control-group", Delegate="no", InvocationID="a"*32, MainPID="123")
        self.off = dict(LoadState="masked", ActiveState="inactive", UnitFileState="masked", Job="")
        stack.enter_context(patch.object(authority, "_show", side_effect=self.show))
        with self.admin():
            authority.capture_writer(self.base)
        self.mask.symlink_to("/dev/null")
        self.events.write_text("populated 0\n")

    def show(self, unit, *keys):
        if unit == authority._SLICE:
            return {"ActiveState": "active", "ControlGroup": "/wbridge.slice"}
        return self.live if "InvocationID" in keys else self.off

    @contextlib.contextmanager
    def admin(self):
        self.euid.return_value = authority._ADMIN
        try:
            yield
        finally:
            self.euid.return_value = self.uid

    def source_turn(self, digest, role="user", age=0):
        stamp = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age)
        text = "批准 WBR-00-20261226-OSS do_not_send %s 同版本可续办，直至本机撤回" % digest
        event = {"type": "response_item", "timestamp": stamp.isoformat(),
                 "payload": {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}}
        header = {"type": "session_meta", "payload": {"id": self.session_id}}
        self.source.write_text(json.dumps(header) + "\n" + json.dumps(event) + "\n")
        self.source.chmod(0o600)

    def approve(self, oid=None):
        plan = review.plan_output(self.base, oid or self.oid)
        self.source_turn(plan["plan_sha256"])
        with self.admin():
            return authority.import_decision(self.base, plan["plan_sha256"])

    def apply(self, decision):
        return review.abandon_output(self.base, self.oid, decision)

    def blocked(self):
        with self.f.d.state.transaction() as db:
            return review.blocks_unknown(self.f.store, db)

    def record(self):
        return next((self.reviews / "records").iterdir())

    def command(self, action, *args, success=True):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.main(["backends", action, "--base", self.base, *args])
        self.assertEqual(code, 0 if success else 1, out.getvalue())
        for private in (self.base, core.CONTEXT, core.TOKEN, core.OWNER, self.envelope["text"]):
            self.assertNotIn(private, out.getvalue())
        return json.loads(out.getvalue())

    def test_cli_pending_preserves_inode_and_unknown_no_provider_or_post(self):
        atomic_write_json(self.pending, self.envelope)
        before = (self.pending.stat().st_ino, self.pending.read_bytes())
        db = Path(self.f.d.state.path)
        original = db.read_bytes()
        args = ["--output-id", self.oid]
        plan = self.command("output-review-plan", *args)
        self.assertTrue(plan["preserve_pending"])
        self.source_turn(plan["plan_sha256"])
        with self.admin():
            decision = self.command("output-review-import", "--plan-sha256", plan["plan_sha256"])["decision_id"]
        self.assertTrue(self.blocked())
        args += ["--decision-id", decision]
        self.assertEqual(self.command("output-abandon", *args)["state"], "closed_no_send")
        self.assertFalse(self.pending.exists())
        target = self.record() / review._SOURCE
        self.assertEqual(before, (target.stat().st_ino, target.read_bytes()))
        snapshots = {p: (p.stat().st_ino, p.read_bytes()) for p in self.record().iterdir()}
        self.assertTrue(self.command("output-abandon", *args)["preserved"])
        self.assertEqual(snapshots, {p: (p.stat().st_ino, p.read_bytes()) for p in self.record().iterdir()})
        self.assertEqual(db.read_bytes(), original)
        self.assertEqual(self.f.phase(self.oid), "unknown")
        self.assertFalse(backend_state.managed_output_admitted(self.f.store, self.pending.name, self.envelope))
        self.assertFalse(self.blocked())
        self.assertEqual(self.f.created, [])
        self.assertEqual(self.f.http.calls, [])
        with self.admin():
            self.command("output-review-revoke", "--decision-id", decision)
        self.assertTrue(self.blocked())
        self.command("output-abandon", *args, success=False)

    def test_runtime_hash_only_for_present_records_once_per_scan_never_cached(self):
        self.reviews.mkdir(mode=0o700)
        (self.reviews / "records").mkdir(mode=0o700)
        with patch.object(review, "runtime_identity", wraps=review.runtime_identity) as hashed:
            self.assertTrue(self.blocked())
            hashed.assert_not_called()
        self.apply(self.approve())
        second, _ = self.f.prepared_output()
        self.f.set_phase(second, "unknown")
        review.abandon_output(self.base, second, self.approve(second))
        with patch.object(review, "runtime_identity", wraps=review.runtime_identity) as hashed, \
                patch.object(authority, "runtime_identity", side_effect=AssertionError("extra hash")):
            self.assertFalse(self.blocked())
            hashed.assert_called_once_with()
            hashed.return_value = "c" * 64
            self.assertTrue(self.blocked())
            self.assertEqual(hashed.call_count, 2)

    def test_empty_only_clears_selected_gate_and_never_replays(self):
        f = self.f
        second, _ = f.prepared_output()
        f.set_phase(second, "unknown")
        self.assertFalse(self.apply(self.approve())["preserved"])
        self.assertTrue(self.blocked())
        with f.d.state.transaction() as db:
            self.assertTrue(f.d._busy(db, core.OWNER))
        review.abandon_output(self.base, second, self.approve(second))
        self.assertFalse(self.blocked())
        with f.d.state.transaction() as db:
            self.assertFalse(f.d._busy(db, core.OWNER))
        f.d.publish()
        self.assertFalse(list(self.pending.parent.iterdir()))
        _, message = f.prepared_output()
        self.assertNotIn("后端输出发布结果不明", message["text"])
        self.assertEqual(f.http.calls, [])

    def test_nonterminal_job_remains_blocked_and_unmodified(self):
        f = self.f
        f.set_phase(self.oid, "admitted")
        f.receive("synthetic-job", "private")
        f.d.ingest()
        f.d._start_next()
        self.assertTrue(f.started.wait(1))
        f.d._unknown(f.rows("jobs")[0]["id"], "synthetic")
        self.oid = f.rows("outputs")[-1]["id"]
        f.set_phase(self.oid, "unknown")
        jobs = f.rows("jobs")
        self.apply(self.approve())
        self.assertFalse(self.blocked())
        f.receive("synthetic-next", "next")
        f.d.ingest()
        f.d._start_next()
        self.assertEqual(f.rows("jobs")[0], jobs[0])
        self.assertEqual(f.rows("jobs")[-1]["status"], "queued")
        self.assertEqual(len(f.created), 1)

    def test_other_failed_evidence_still_blocks_new_work(self):
        f = self.f
        self.apply(self.approve())
        f.receive("synthetic-next", "next")
        f.d.ingest()
        atomic_write_json(Path(f.store.failed_dir) / "unknown.json", {"delivery_outcome": "unknown"})
        f.d._start_next()
        self.assertFalse(f.created)
        with f.d.state.transaction() as db:
            self.assertTrue(f.d._busy(db, core.OWNER))

    def test_all_nonpending_copies_aliases_and_attempts_rejected(self):
        for queue in ("sending", "sent", "failed"):
            path = self.pending.parent.parent / queue / self.pending.name
            atomic_write_json(path, self.envelope)
            with self.assertRaises(ValueError):
                review.plan_output(self.base, self.oid)
            path.unlink()
        for path, value in ((self.pending.with_name(self.pending.name.upper()), self.envelope),
                            (self.pending, dict(self.envelope, attempts=1)),
                            (self.pending, dict(self.envelope, context_token="other"))):
            atomic_write_json(path, value)
            with self.assertRaises(ValueError):
                review.plan_output(self.base, self.oid)
            path.unlink()
        self.assertFalse(self.reviews.exists())

    def test_wrong_plan_or_untrusted_decision_never_creates_audit(self):
        decision = self.approve()
        atomic_write_json(self.pending, self.envelope)
        for bad in (decision, "yes", "0"*64):
            with self.assertRaises((OSError, ValueError)):
                self.apply(bad)
        self.assertFalse(self.reviews.exists())
        self.assertTrue(self.pending.exists())

    def test_import_requires_exact_fresh_human_turn_and_admin(self):
        digest = review.plan_output(self.base, self.oid)["plan_sha256"]
        self.source_turn(digest)
        with self.assertRaises(ValueError):
            authority.import_decision(self.base, digest)
        with self.admin():
            for value, role, age in ((digest, "assistant", 0), (digest, "tool", 0),
                                     ("a"*64, "user", 0), (digest, "user", 4000)):
                self.source_turn(value, role, age)
                with self.assertRaises(ValueError):
                    authority.import_decision(self.base, digest)
        self.assertFalse(list((self.root / "decisions").iterdir()))

    def test_live_writer_mask_and_lock_evidence_required(self):
        plan = lambda: review.plan_output(self.base, self.oid)
        for name in review._LOCKS:
            with (self.state / name).open() as fd:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    plan()
        with contextlib.closing(Store(self.base)), self.assertRaises(BlockingIOError):
            plan()
        for key, value in (("ActiveState", "active"), ("UnitFileState", "masked-runtime"), ("Job", "9")):
            with patch.dict(self.off, {key: value}), self.assertRaises(ValueError):
                plan()
        self.events.write_text("populated 1\n")
        with self.assertRaises(ValueError):
            plan()
        self.events.write_text("populated 0\n")
        self.mask.unlink()
        with self.assertRaises(ValueError):
            plan()

    def test_pre_move_failure_resumes_same_plan_without_replacing_original(self):
        atomic_write_json(self.pending, self.envelope)
        decision = self.approve()
        with patch.object(review, "_rename_pending", side_effect=OSError()), self.assertRaises(OSError):
            self.apply(decision)
        self.assertTrue(self.blocked())
        self.assertTrue(self.pending.is_file())
        self.apply(decision)
        self.assertFalse(self.blocked())

    def test_after_move_and_visible_close_require_resync_before_release(self):
        atomic_write_json(self.pending, self.envelope)
        decision = self.approve()
        with patch.object(review, "_sync_preserved", side_effect=OSError()), self.assertRaises(OSError):
            self.apply(decision)
        self.assertFalse(self.pending.exists())
        self.assertTrue(self.blocked())
        with patch.object(review, "_sync_record", side_effect=[None, OSError()]), self.assertRaises(OSError):
            self.apply(decision)
        closed = self.record() / "closed.json"
        before = closed.read_bytes()
        self.assertFalse((self.record() / "released.json").exists())
        self.assertTrue(self.blocked())
        with patch.object(authority, "launch_identity", return_value="c"*64):
            self.apply(decision)
        self.assertEqual(closed.read_bytes(), before)
        self.assertFalse(self.blocked())
        target = self.record() / review._SOURCE
        target.write_bytes(target.read_bytes() + b" ")
        self.assertTrue(self.blocked())
        with self.assertRaises(ValueError):
            self.apply(decision)

    def test_closed_evidence_drift_and_config_changes_freeze(self):
        self.apply(self.approve())
        self.assertFalse(self.blocked())
        atomic_write_json(self.pending, self.envelope)
        self.assertTrue(self.blocked())
        self.pending.unlink()
        atomic_write_json(self.state / "backends.json", dict(self.f.config, legacy_state_dir=self.base))
        self.assertTrue(self.blocked())
        atomic_write_json(self.state / "backends.json", self.f.config)
        self.assertFalse(self.blocked())
        auth = self.record() / "authorization.json"
        atomic_write_json(auth, dict(json.loads(auth.read_bytes()), version=True))
        self.assertTrue(self.blocked())

    def test_original_provider_mapping_frozen_no_submit_or_replay(self):
        fixture = pepe.PepeCoreDispatcherTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        rt = fixture.runtime()
        fixture.receive(rt)
        rt.dispatcher.tick()
        driver = rt.created[0]
        driver.emit("final", text="synthetic remote")
        rt.dispatcher.tick()
        self.oid = fixture.outputs(rt, "final")[0]["message_id"]
        with rt.dispatcher.state.transaction() as db:
            db.execute("UPDATE outputs SET phase='unknown' WHERE id=?", (self.oid,))
        rt.dispatcher.close()
        rt.store.close()
        self.base = os.path.realpath(rt.store.base)
        self.state = Path(self.base) / "state"
        atomic_write_json(self.state / "backends.json", rt.config)
        for name in review._LOCKS:
            (self.state / name).touch(mode=0o600, exist_ok=True)
            (self.state / name).chmod(0o600)
        (self.process / "cwd").unlink()
        (self.process / "cwd").symlink_to(self.base)
        self.profile["base"] = self.base
        atomic_write_json(self.root / "profile.json", self.profile)
        (self.root / "window.json").unlink()
        self.events.write_text("populated 1\n")
        with self.admin():
            authority.capture_writer(self.base)
        self.events.write_text("populated 0\n")
        before = [fixture.rows(rt, table) for table in ("jobs", "outputs", "remote_tasks")]
        self.apply(self.approve())
        self.assertEqual(before, [fixture.rows(rt, table) for table in ("jobs", "outputs", "remote_tasks")])
        self.assertEqual(len(driver.wire), 1)
        with rt.dispatcher.state.transaction() as db:
            self.assertFalse(review.blocks_unknown(rt.store, db))
            db.execute("UPDATE remote_tasks SET task_id='different'")
            self.assertTrue(review.blocks_unknown(rt.store, db))

    def test_prepared_or_admitted_and_legacy_profile_cannot_be_planned(self):
        for phase in ("prepared", "publishing", "admitted"):
            self.f.set_phase(self.oid, phase)
            with self.assertRaises(ValueError):
                review.plan_output(self.base, self.oid)
        self.f.set_phase(self.oid, "unknown")
        atomic_write_json(self.state / "backends.json", dict(self.f.config, legacy_state_dir=self.base))
        with self.assertRaises(ValueError):
            review.plan_output(self.base, self.oid)
        self.assertFalse(self.reviews.exists())

    def test_lost_mask_before_preservation_freezes_without_move(self):
        atomic_write_json(self.pending, self.envelope)
        decision = self.approve()
        publish = review._publish
        def interrupt(fd, name, value):
            publish(fd, name, value)
            if name == "planned.json":
                self.mask.unlink()
        with patch.object(review, "_publish", side_effect=interrupt), self.assertRaises(ValueError):
            self.apply(decision)
        self.assertTrue(self.pending.exists())
        self.assertTrue(self.blocked())
        self.assertFalse((self.record() / "closed.json").exists())

    def test_no_replace_existing_destination_or_duplicate_after_interruption(self):
        atomic_write_json(self.pending, self.envelope)
        decision = self.approve()
        rename = review._rename_pending
        def conflict(source, name, destination):
            target = self.record() / review._SOURCE
            target.write_bytes(b"unrelated")
            target.chmod(0o600)
            rename(source, name, destination)
        with patch.object(review, "_rename_pending", side_effect=conflict), self.assertRaises(FileExistsError):
            self.apply(decision)
        with self.assertRaises(ValueError):
            self.apply(decision)
        self.assertEqual((self.record() / review._SOURCE).read_bytes(), b"unrelated")
        self.assertTrue(self.pending.exists())
        self.assertTrue(self.blocked())

    def test_retention_dry_run_and_authority_loss(self):
        atomic_write_json(self.pending, self.envelope)
        before = MediaRetention(self.base).run()
        decision = self.approve()
        self.apply(decision)
        after = MediaRetention(self.base).run()
        self.assertEqual((before["status"], after["status"]), ("planned", "planned"))
        self.assertEqual(after["deleted_files"], 0)
        authority._grant_path(decision).unlink()
        self.assertTrue(self.blocked())

    def test_processor_runtime_and_database_identity_must_match(self):
        decision = self.approve()
        with patch.object(authority, "runtime_identity", return_value="c"*64), self.assertRaises(ValueError):
            self.apply(decision)
        self.apply(decision)
        db = Path(self.f.d.state.path)
        backup = db.with_suffix(".other")
        backup.write_bytes(db.read_bytes())
        backup.chmod(0o600)
        os.replace(backup, db)
        self.assertTrue(self.blocked())

    def test_bad_ownership_profile_or_missing_window_cannot_write(self):
        with patch.dict(self.live, {"Slice": "another.slice"}), self.admin(), self.assertRaises(ValueError):
            authority.capture_writer(self.base)
        (self.root / "window.json").unlink()
        self.command("output-review-plan", "--output-id", self.oid, success=False)
        self.assertFalse(self.reviews.exists())

    def test_new_job_can_start_once_after_review_only(self):
        f = self.f
        f.receive("synthetic-next", "new")
        f.d.ingest()
        f.d._start_next()
        self.assertFalse(f.created)
        self.apply(self.approve())
        f.d._start_next()
        f.d._start_next()
        self.assertEqual(len(f.created), 1)
        self.assertEqual(f.http.calls, [])


if __name__ == "__main__":
    unittest.main()
