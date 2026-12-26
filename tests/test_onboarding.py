"""Real CLI, Store, QR, binding and local checks with isolated synthetic edges."""
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from wechat_bridge import backend_state, cli, ilink, onboarding, serve
from wechat_bridge.backends import registry
from wechat_bridge.store import atomic_write_json

spec = importlib.util.spec_from_file_location("installer", ROOT / "install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
PRIVATE = "PRIVATE-SYNTHETIC-MARKER"
QR = {"qrcode": PRIVATE, "qrcode_img_content": "https://example.invalid/" + PRIVATE}
BOUND = {"status": "confirmed", "bot_token": PRIVATE, "ilink_bot_id": "bot-" + PRIVATE,
         "ilink_user_id": "owner-" + PRIVATE, "baseurl": "https://example.invalid"}


def snapshot(root):
    return {str(p.relative_to(root)): (p.lstat().st_mode, p.lstat().st_ino, p.lstat().st_mtime_ns,
                                      p.read_bytes() if p.is_file() and not p.is_symlink() else None)
            for p in root.rglob("*")}


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        stack = self.stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.base = self.home / "new account"
        self.work = self.home / "wbridge-work"
        self.state = self.base / "state"
        self.session = self.state / "session.json"
        self.config = self.state / "backends.json"
        self.codex = self.home / "codex"
        self.codex.write_text("SYNTHETIC never run")
        self.codex.chmod(0o700)
        stack.enter_context(patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.home),
            "WECHAT_BRIDGE_DIR": str(self.base), "TMPDIR": str(self.home)}, clear=True))
        stack.enter_context(patch.object(serve, "_bot_lock_root", return_value=str(self.home / "bot-locks")))
        self.spawn = stack.enter_context(patch.object(subprocess, "run", side_effect=AssertionError("process")))
        self.serve = stack.enter_context(patch.object(cli, "serve_run", side_effect=AssertionError("service")))
        self.fetch = stack.enter_context(patch.object(ilink, "http_json", return_value=QR))
        self.poll = stack.enter_context(patch.object(cli, "http_json", return_value=BOUND))
        stack.enter_context(patch.object(cli.time, "sleep"))
        self.addCleanup(self.serve.assert_not_called)

    def command(self, *args, code=0, install=False):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(output):
            try:
                result = (installer.main if install else cli.main)(list(args))
            except SystemExit as exc:
                result = exc.code
        message = output.getvalue()
        self.assertEqual(result, code, message)
        for secret in (PRIVATE, str(self.home), "example.invalid"):
            self.assertNotIn(secret, message)
        return message

    def no_contact(self):
        self.fetch.assert_not_called()
        self.poll.assert_not_called()
        self.spawn.assert_not_called()

    def test_preflight_help_and_empty_doctor_never_write_or_call_out(self):
        before = snapshot(self.home)
        self.command("--help")
        self.command("setup", "--help")
        self.command("doctor", "--help")
        for _ in range(2):
            self.assertIn("尚未绑定", self.command("setup"))
            self.assertIn("尚未设置", self.command("doctor", code=1))
        self.assertEqual(snapshot(self.home), before)
        self.base.mkdir(mode=0o700)
        before = snapshot(self.home)
        self.command("setup")
        self.command("doctor", code=1)
        self.assertEqual(snapshot(self.home), before)
        self.command("setup", "--sc", code=2)
        self.no_contact()

    def test_codex_confirm_first_real_png_then_private_config_no_service(self):
        def confirm(*args, **kw):
            self.assertFalse(self.config.exists() or self.session.exists())
            image = self.base / "qrcode.png"
            self.assertEqual(image.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(image.stat().st_mode & 0o777, 0o600)
            self.assertIn(PRIVATE, args[1])
            return BOUND
        self.poll.side_effect = confirm
        self.assertIn("尚未启动", self.command("setup", "--scan"))
        self.assertEqual(self.poll.call_count, 1)
        self.assertFalse((self.base / "qrcode.png").exists())
        self.assertFalse((self.state / "qr.json").exists())
        for path in (self.config, self.session, self.base / onboarding._MARKER):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.base.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(PRIVATE, self.config.read_text())
        config = registry.validate_config(json.loads(self.config.read_text()))
        selected = config["backends"]["codex"]
        self.assertEqual(selected["command"], [str(self.codex)])
        self.assertEqual(selected["cwd"], str(self.work))
        self.assertEqual(selected["attachment_roots"], [str(self.work)])
        self.assertEqual(selected["execution_policy"], {"approval": "explicit", "sandbox": "workspace-write"})
        self.assertEqual(config["default_backend"], "codex")
        self.assertFalse((self.state / "backend_jobs.sqlite3").exists())
        before = snapshot(self.home)
        for _ in range(2):
            self.assertIn("未验证", self.command("doctor"))
        self.command("setup", "--scan", code=1)
        self.command("setup", "--resume", code=1)
        self.assertEqual(snapshot(self.home), before)
        self.assertEqual(self.fetch.call_count, 1)
        self.spawn.assert_not_called()

    def test_missing_codex_unsafe_paths_existing_state_and_home_rejected(self):
        for workspace in (self.base, self.base / "child", self.home, Path("/")):
            self.command("setup", "--workspace", str(workspace), "--scan", code=1)
        self.command("setup", "--codex", str(self.home / "missing"), "--scan", code=1)
        self.assertFalse(self.base.exists())
        self.base.symlink_to(self.home)
        self.command("setup", "--scan", code=1)
        self.base.unlink()
        self.base.mkdir(mode=0o700)
        (self.base / "keep").write_text(PRIVATE)
        before = snapshot(self.home)
        self.command("setup", "--scan", code=1)
        self.command("setup", "--resume", "--scan", code=1)
        self.assertEqual(snapshot(self.home), before)
        for value in ("", "relative", str(self.home / "a/../x")):
            with patch.dict(os.environ, WECHAT_BRIDGE_DIR=value):
                self.command("setup", "--scan", code=1)
        self.no_contact()

    def test_qr_failure_resume_same_choice_only_and_no_leaks(self):
        self.fetch.side_effect = OSError(PRIVATE)
        self.command("setup", "--scan", code=1)
        self.assertFalse(self.session.exists() or self.config.exists())
        self.assertIn("--resume", self.command("doctor", code=1))
        self.fetch.side_effect = None
        self.command("setup", "--resume", code=1)
        self.command("setup", "--resume", "--scan", "--workspace", str(self.home / "changed"), code=1)
        self.assertEqual(self.fetch.call_count, 1)
        self.command("setup", "--resume", "--scan")
        self.assertEqual(self.fetch.call_count, 2)

    def test_refresh_and_verification_never_create_premature_config(self):
        self.poll.side_effect = [{"status": "expired"}, {"status": "need_verifycode", "extra": PRIVATE}]
        self.assertIn("不支持", self.command("setup", "--scan", code=1))
        self.assertFalse(self.config.exists() or self.session.exists())
        self.assertEqual(self.fetch.call_count, 2)

    def test_changed_qr_during_confirmation_cannot_bind_or_remove_replacement(self):
        def substitute(*args, **kwargs):
            record = self.state / "qr.json"
            atomic_write_json(str(record), dict(json.loads(record.read_text()), qrcode="other"))
            return BOUND
        self.poll.side_effect = substitute
        self.assertIn("二维码记录发生变化", self.command("setup", "--scan", code=1))
        self.assertFalse(self.config.exists() or self.session.exists())
        self.assertEqual(json.loads((self.state / "qr.json").read_text())["qrcode"], "other")
        self.assertTrue((self.base / "qrcode.png").exists())
        self.assertIn("doctor", self.command("serve", code=1))

    def test_interrupted_config_resumes_without_relogin_and_blocks_legacy_start(self):
        publish = onboarding._publish
        def interrupt(path, value):
            if path == self.config:
                raise OSError(PRIVATE)
            publish(path, value)
        with patch.object(onboarding, "_publish", side_effect=interrupt):
            self.command("setup", "--scan", code=1)
        before = self.session.read_bytes()
        self.assertIn("--resume", self.command("doctor", code=1))
        self.command("serve", code=1)
        self.command("setup", "--resume")
        self.assertEqual(self.session.read_bytes(), before)
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.poll.call_count, 1)
        self.command("doctor")

    def test_racing_config_never_overwritten(self):
        publish = onboarding._publish
        def conflict(path, value):
            if path == self.config:
                path.write_text(PRIVATE)
            publish(path, value)
        with patch.object(onboarding, "_publish", side_effect=conflict):
            self.command("setup", "--scan", code=1)
        self.assertEqual(self.config.read_text(), PRIVATE)
        self.command("setup", "--resume", code=1)
        self.assertEqual(self.config.read_text(), PRIVATE)

    def test_missing_identity_or_active_bot_refuses_binding(self):
        self.poll.return_value = dict(BOUND, ilink_bot_id=None)
        self.command("setup", "--scan", code=1)
        self.assertFalse(self.config.exists() or self.session.exists())
        self.poll.return_value = BOUND
        lock = Path(serve._bot_lock_root()) / (hashlib.sha256(BOUND["ilink_bot_id"].encode()).hexdigest() + ".lock")
        lock.parent.mkdir()
        lock.touch(mode=0o600)
        with lock.open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            self.assertIn("已有收件", self.command("setup", "--resume", "--scan", code=1))
        self.assertFalse(self.config.exists() or self.session.exists())

    def test_resume_does_not_follow_state_links_or_take_over_login_lock(self):
        self.fetch.return_value = {}
        self.command("setup", "--scan", code=1)
        with (self.state / "serve.lock").open() as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.command("setup", "--resume", "--scan", code=1)
        self.session.symlink_to(self.codex)
        before = snapshot(self.home)
        self.command("setup", "--resume", "--scan", code=1)
        self.assertEqual(snapshot(self.home), before)
        self.assertEqual(self.fetch.call_count, 1)

    def test_replaced_workspace_during_scan_cannot_become_data_root(self):
        def switch(*args, **kwargs):
            self.work.rmdir()
            self.work.symlink_to(self.base)
            return BOUND
        self.poll.side_effect = switch
        self.command("setup", "--scan", code=1)
        self.assertFalse(self.session.exists() or self.config.exists())

    def test_replaced_state_during_scan_never_accepts_or_overwrites(self):
        def switch(*args, **kwargs):
            self.state.rename(self.home / "original-state")
            self.state.mkdir(mode=0o700)
            self.session.write_text(PRIVATE)
            return BOUND
        self.poll.side_effect = switch
        self.command("setup", "--scan", code=1)
        self.assertEqual(self.session.read_text(), PRIVATE)
        self.assertFalse(self.config.exists())

    def test_unfinished_setup_cannot_switch_to_legacy_login(self):
        self.poll.return_value = {"status": "need_verifycode"}
        self.command("setup", "--scan", code=1)
        self.command("wait-login", code=1)
        self.command("login", code=1)
        self.assertFalse(self.session.exists() or self.config.exists())
        self.assertEqual((self.poll.call_count, self.fetch.call_count), (1, 1))

    def test_bad_redirect_stops_before_second_poll(self):
        self.poll.side_effect = [{"status": "scaned_but_redirect", "redirect_host": "http://example.invalid"}, BOUND]
        self.command("setup", "--scan", code=1)
        self.assertEqual(self.poll.call_count, 1)
        self.assertFalse(self.session.exists() or self.config.exists())

    def test_doctor_refuses_damaged_json_without_changes(self):
        self.command("setup", "--scan")
        self.config.write_text(PRIVATE)
        before = snapshot(self.home)
        self.assertIn("配置", self.command("doctor", code=1))
        self.assertEqual(snapshot(self.home), before)

    def test_doctor_refuses_journal_sidecars_and_reports_active_lock(self):
        self.command("setup", "--scan")
        with (self.state / "serve.lock").open() as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            self.assertIn("占用", self.command("doctor"))
        (self.state / "backend_jobs.sqlite3-wal").write_text(PRIVATE)
        before = snapshot(self.home)
        self.command("doctor", code=1)
        self.assertEqual(snapshot(self.home), before)

    def test_dot_requires_external_config_native_policy_and_existing_env(self):
        path = self.home / "dot.json"
        args = ["setup", "--assistant", "dot", "--config", str(path)]
        data = json.loads((ROOT / "docs/lines/03-codex/backends.pepe.example.json").read_text())
        selected = data["backends"]["pepe"]
        selected.update(principal="sample-user", credential_env="SYNTHETIC_TOKEN")
        atomic_write_json(path, data)
        self.assertIn("环境变量", self.command(*args, "--scan", code=1))
        os.environ["SYNTHETIC_TOKEN"] = PRIVATE
        selected["execution_policy"] = {"mode": "text_only", "enforcement": "unverified"}
        atomic_write_json(path, data)
        self.command(*args, "--scan", code=1)
        selected["execution_policy"] = {"mode": "native_delegate", "approval": "platform_native"}
        selected["api_key"] = PRIVATE
        atomic_write_json(path, data)
        self.command(*args, "--scan", code=1)
        del selected["api_key"]
        atomic_write_json(path, data)
        before = path.read_bytes()
        self.command(*args)
        self.no_contact()
        self.command(*args, "--scan")
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn(PRIVATE, self.config.read_text())
        self.assertIn("SYNTHETIC_TOKEN", self.config.read_text())
        self.assertFalse(self.work.exists())
        self.command("doctor")
        del os.environ["SYNTHETIC_TOKEN"]
        self.command("doctor", code=1)

    def test_muse_stays_manual_even_with_scan(self):
        before = snapshot(self.home)
        self.assertIn("Hook", self.command("setup", "--assistant", "muse", "--scan", code=1))
        self.no_contact()
        self.assertEqual(snapshot(self.home), before)

    def test_doctor_detects_invalid_login_and_database_without_mutating_state(self):
        self.command("setup", "--scan")
        config, session = json.loads(self.config.read_bytes()), json.loads(self.session.read_bytes())
        store = cli._backend_readonly_store()
        state = backend_state.BackendState(store, config, session["ilink_user_id"], session["ilink_bot_id"])
        before = snapshot(self.home)
        self.command("doctor")
        self.assertEqual(snapshot(self.home), before)
        with state.transaction() as db:
            db.execute("INSERT INTO outputs VALUES ('unknown','unknown','{}')")
        before = snapshot(self.home)
        self.assertIn("结果不明", self.command("doctor", code=1))
        self.assertEqual(snapshot(self.home), before)
        (self.state / "NEEDS_RELOGIN").write_text(PRIVATE)
        self.assertIn("失效", self.command("doctor", code=1))
        self.assertEqual(self.fetch.call_count, 1)

    def test_installer_check_refusals_and_no_overwrite(self):
        before = snapshot(self.home)
        self.command("--help", install=True)
        self.command("--check", install=True)
        self.command("--wheelhouse", str(self.home), code=1, install=True)
        self.command("--venv", str(self.base), code=1, install=True)
        self.assertEqual(snapshot(self.home), before)
        target = self.home / ".wbridge-venv"
        target.mkdir()
        (target / "keep").write_text(PRIVATE)
        before = snapshot(self.home)
        self.command(install=True, code=1)
        self.assertEqual(snapshot(self.home), before)
        self.no_contact()

    def test_installer_stages_only_local_source_and_isolates_dependency_processes(self):
        wheels = self.home / "local wheels"
        wheels.mkdir()
        (wheels / "dummy.whl").touch()
        target = self.home / "private env"
        commands = []
        def simulate(argv, **kwargs):
            commands.append(argv)
            self.assertNotIn("PIP_TARGET", kwargs["env"])
            self.assertNotIn(PRIVATE, str(kwargs["env"]))
            self.assertEqual(kwargs["env"]["PIP_CONFIG_FILE"], os.devnull)
            if "install" in argv:
                stage = Path(argv[-1])
                self.assertTrue((stage / "wechat_bridge/onboarding.py").is_file())
                self.assertEqual({p.name for p in stage.iterdir()}, {"pyproject.toml", "setup.cfg", "README.md", "LICENSE", "wechat_bridge"})
                self.assertIn("--only-binary=:all:", argv)
                self.assertIn("--no-index", argv)
                self.assertIn(str(wheels), argv)
            return subprocess.CompletedProcess(argv, 0)
        self.spawn.side_effect = simulate
        os.environ["PIP_TARGET"] = PRIVATE
        self.command("--wheelhouse", str(wheels), "--venv", str(target), install=True)
        self.assertEqual(len(commands), 4)
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(target.iterdir()), [])

    def test_failed_venv_does_not_retry_or_change_existing_directory(self):
        self.spawn.side_effect = None
        self.spawn.return_value = subprocess.CompletedProcess([], 1)
        self.command(install=True, code=1)
        self.command(install=True, code=1)
        self.spawn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
