"""Hosted rehearsal: one unique user launchd job, no installed service or credentials."""
import os
from pathlib import Path
import plistlib
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
from studioloctl import host


@unittest.skipUnless(sys.platform == "darwin", "native test requires a disposable Mac")
class NativeObservation(unittest.TestCase):
    def test_read_fixture_without_inspecting_launch_environment(self):
        self.assertEqual(os.environ.get("GITHUB_ACTIONS"), "true",
                         "This rehearsal is for a disposable GitHub runner")
        self.assertNotEqual(os.getuid(), 0)
        label = "com.studiolo.qa.observer." + secrets.token_hex(10)
        domain = f"gui/{os.getuid()}"
        probe = host.NativeProbes()
        with tempfile.TemporaryDirectory(prefix="studiolo-native-") as d:
            probe.home = Path(d).resolve()
            agents = probe.home / "Library/LaunchAgents"
            agents.mkdir(mode=0o700, parents=True)
            path = agents / (label + ".plist")
            path.write_bytes(plistlib.dumps({
                "Label": label,
                "WorkingDirectory": str(probe.home),
                "ProgramArguments": ["/bin/sleep", "60"],
                "RunAtLoad": True,
                "EnvironmentVariables": {"STUDIOLO_QA_FAKE_SECRET": "native-fixture-sentinel"},
            }))
            path.chmod(0o600)

            def launch(*args):
                return subprocess.run(("/bin/launchctl", *map(str, args)), env=probe._env,
                                      text=True, capture_output=True, timeout=8, check=False,
                                      cwd=probe.home)

            created = launch("bootstrap", domain, path)
            self.assertEqual(created.returncode, 0, created.stderr)
            try:
                with mock.patch.dict(host.LEGACY_LABEL, {"core": label}):
                    deadline = time.monotonic() + 12
                    pid = None
                    while time.monotonic() < deadline:
                        row = probe.legacy_job(label, path)
                        pid = host._pid(row, path)
                        if pid:
                            break
                        time.sleep(.25)
                    self.assertIsNotNone(pid, "native launchd did not return the expected job PID/path")
                    self.assertEqual(set(row), {"path", "state", "pid"})
                    self.assertEqual(probe.process_cwd(pid), probe.home)
                    self.assertNotIn("native-fixture-sentinel", repr(row))
            finally:
                result = launch("bootout", f"{domain}/{label}")
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
