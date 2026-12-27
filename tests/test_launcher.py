import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(os.name == "nt", "Windows batch launcher")
class LauncherTests(unittest.TestCase):
    def test_drop_shows_report_and_keeps_exit_code(self):
        launcher = Path(__file__).resolve().parents[1] / "mmd_preflight_drop.cmd"
        env = {**os.environ, "PREFLIGHT_PYTHON": sys.executable}
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "中文 & 工程^!"
            project.mkdir()
            for args, expected in [([], 2), ([project], 1)]:
                result = subprocess.run([launcher, *args], input=b"\r\n", capture_output=True,
                                        cwd=temp, env=env, timeout=20)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                self.assertIn(f"Exit code {expected}".encode(), result.stdout)
                if args:
                    self.assertIn(b"preflight_report.md", result.stdout)
            self.assertTrue((Path(temp) / "_preflight" / "preflight_report.json").is_file())
            self.assertFalse(list(project.iterdir()))
            detached = Path(temp) / launcher.name
            detached.write_bytes(launcher.read_bytes())
            result = subprocess.run([detached, project], input=b"\r\n", capture_output=True,
                                    cwd=temp, env=env, timeout=20)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"shortcut", result.stdout)

    def test_configured_python_forwards_exit_codes(self):
        launcher = Path(__file__).resolve().parents[1] / "mmd_preflight.cmd"
        env = {**os.environ, "PREFLIGHT_PYTHON": sys.executable}
        with tempfile.TemporaryDirectory() as temp:
            def check(expected, *args):
                result = subprocess.run([launcher, *args], env=env, cwd=temp, capture_output=True)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

            check(0, "--help")
            check(2, "missing project")
            project = Path(temp) / "empty project"
            project.mkdir()
            check(1, project)
            self.assertTrue((Path(temp) / "_preflight" / "preflight_report.json").is_file())
