"""Offline version checks, including imports in a fresh interpreter."""
import ast
import configparser
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_bridge import __version__


# Install the guard before importing the package, even for the module entry.
PROBE = """
import runpy, sys
def guard(event, args):
    if event.startswith('socket.') or event in ('os.mkdir', 'subprocess.Popen'):
        raise AssertionError('unexpected version side effect: ' + event)
sys.addaudithook(guard)
sys.path.insert(0, sys.argv[1])
entry = sys.argv[2]
sys.argv = ['wechat-bridge', '--version']
if entry == 'module':
    runpy.run_module('wechat_bridge', run_name='__main__', alter_sys=True)
else:
    from wechat_bridge.cli import main
    sys.exit(main())
"""


class VersionTests(unittest.TestCase):
    def test_static_version_source(self):
        tree = ast.parse((ROOT / "wechat_bridge/__init__.py").read_text(encoding="utf-8"))
        values = [ast.literal_eval(node.value) for node in tree.body
                  if isinstance(node, ast.Assign) and any(
                      isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)]
        self.assertEqual(values, [__version__])
        self.assertIsInstance(__version__, str)
        self.assertTrue(__version__.strip())

    @unittest.skipUnless(sys.version_info >= (3, 11), "TOML reader available in Python 3.11+")
    def test_metadata_and_console_entry_point(self):
        import tomllib
        with (ROOT / "pyproject.toml").open("rb") as stream:
            config = tomllib.load(stream)
        project = config["project"]
        self.assertEqual(project["name"], "wechat-bridge")
        self.assertEqual(project["scripts"]["wechat-bridge"], "wechat_bridge.cli:main")
        self.assertNotIn("version", project)
        self.assertIn("version", project["dynamic"])
        self.assertIn("license", project["dynamic"])
        self.assertEqual(project["requires-python"], ">=3.8")
        self.assertEqual(config["tool"]["setuptools"]["dynamic"]["version"],
                         {"attr": "wechat_bridge.__version__"})

    def test_source_distribution_uses_explicit_paths_and_compatible_license(self):
        config = configparser.ConfigParser()
        config.read(ROOT / "setup.cfg", encoding="utf-8")
        self.assertEqual(config["metadata"]["license"], "MIT")
        self.assertEqual(config["metadata"]["license_files"], "LICENSE")
        lines = [line for line in (ROOT / "MANIFEST.in").read_text().splitlines()
                 if line and not line.startswith("#")]
        self.assertEqual(lines[0], "global-exclude *")
        names = set()
        for line in lines[1:]:
            action, name = line.split()
            self.assertEqual(action, "include")
            self.assertRegex(name, r"^[a-zA-Z0-9_./-]+$")
            self.assertFalse(Path(name).is_absolute() or ".." in Path(name).parts)
            self.assertNotIn(name, names)
            names.add(name)
        self.assertTrue({"install.py", "LICENSE", "README.md", "setup.cfg", "pyproject.toml",
                         "hooks/wechat-inbox-watch.sh", "hooks/wechat-inbox-watch.json",
                         "hooks/muse-worker.py", "docs/lines/01-core/FIRST-RUN.md",
                         "docs/lines/02-muse/README.md", "docs/lines/03-codex/LOCAL-TESTING.md",
                         "docs/lines/03-codex/backends.pepe.example.json"} <= names)
        runner = ast.parse((ROOT / "tests/run_offline.py").read_text(encoding="utf-8"))
        suites, = [ast.literal_eval(n.value) for n in runner.body if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "SUITES" for t in n.targets)]
        self.assertTrue({"tests/" + suite for suite in suites} <= names)

    def test_version_exits_before_network_or_state_creation(self):
        for entry in ("module", "console"):
            for override in (False, True):
                with self.subTest(entry=entry, override=override), tempfile.TemporaryDirectory() as home:
                    env = {"HOME": home, "TMPDIR": home, "PATH": os.defpath}
                    if override:
                        env["WECHAT_BRIDGE_DIR"] = str(Path(home) / "missing" / "private")
                    result = subprocess.run([sys.executable, "-I", "-B", "-c", PROBE, str(ROOT), entry],
                                            env=env, cwd=home, capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.stdout, "wechat-bridge " + __version__ + "\n")
                    self.assertEqual(list(Path(home).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
