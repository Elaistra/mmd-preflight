import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(os.name == "nt", "Windows batch launcher")
class LauncherTests(unittest.TestCase):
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
