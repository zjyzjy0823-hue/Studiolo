"""Hosted rehearsal: one unique user launchd job, no installed service or credentials."""
import http.client
import json
import os
from pathlib import Path
import plistlib
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
from studioloctl import host, launch, managed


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


    def test_native_switch_with_failed_health_restores_previous_version(self):
        """Real launchd + release pointers + socket/PID health; tiny HTTP data, no live service."""
        self.assertEqual(os.environ.get("GITHUB_ACTIONS"), "true")
        self.assertNotEqual(os.getuid(), 0)
        label = "com.studiolo.qa.switch." + secrets.token_hex(10)
        old, bad = "a" * 40, "b" * 40
        # Production launch health uses a fixed port. Do not touch a runner
        # which already has anything serving that port.
        with socket.socket() as port:
            port.bind(("127.0.0.1", 8000))

        with tempfile.TemporaryDirectory(prefix="studiolo-native-switch-") as directory:
            home = Path(directory).resolve()
            ctl = home / ".studiolo-core/ctl"
            for child in ("releases", "current", "state", "backups", "runtimes"):
                (ctl / child).mkdir(mode=0o700, parents=True)
            ctl.chmod(0o700)
            pins = {}
            for revision, claimed, actual in ((old, "1.0.0", "1.0.0"), (bad, "1.0.1", "0.0.1")):
                rel = ctl / "releases" / revision
                for file, body in {
                    "backend/qa_core.pl": r"""use strict;
use warnings;
use IO::Socket::INET;
my $listener = IO::Socket::INET->new(LocalAddr => '127.0.0.1', LocalPort => 8000,
                                    Proto => 'tcp', Listen => 8, ReuseAddr => 1)
    or die "failed to create fixture listener: $!";
my $payload = 'PAYLOAD';
while (my $client = $listener->accept()) {
    $client->autoflush(1);
    while (defined(my $line = <$client>)) { last if $line =~ /^\r?$/; }
    print {$client} "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                  . length($payload) . "\r\nConnection: close\r\n\r\n" . $payload;
    close($client);
}
""".replace("PAYLOAD", json.dumps({"service": "studiolo", "status": "ok", "version": actual})),
                    "backend/migrations/versions/base.py": "revision='qa_base'\ndown_revision=None\n",
                    "agent-node/qa_marker": "no real provider",
                }.items():
                    dest = rel / file
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(body)
                pins[revision] = {"tree_sha256": managed.digest_release(rel), "core_version": claimed,
                                  "schema_head": "qa_base"}

            profile = ctl / "profile.json"
            profile.write_text(json.dumps({"format": 1, "node_id": "01234567-89ab-4def-8123-0123456789ab",
                                           "releases": pins}))
            profile.chmod(0o600)
            pointer = ctl / "current/core"
            pointer.symlink_to(ctl / "releases" / old)
            layout = managed.Layout(home)

            def until(probe, timeout=12):
                end = time.monotonic() + timeout
                while True:
                    try:
                        return probe()
                    except (managed.Block, OSError):
                        if time.monotonic() >= end:
                            raise
                        time.sleep(.15)

            with mock.patch.dict(launch.LABEL, {"core": label}):
                plist = layout.plist("core")
                plist.parent.mkdir(parents=True)
                plist.write_bytes(plistlib.dumps({"Label": label,
                    "ProgramArguments": ["/usr/bin/perl", "qa_core.pl"],
                    "WorkingDirectory": str(pointer/"backend"), "RunAtLoad": True, "KeepAlive": True,
                    "StandardErrorPath": str(home / "qa-core.stderr")}))
                plist.chmod(0o600)
                native = launch.Launch(layout)
                try:
                    self.assertIsNone(native.pid("core"))
                    native.bootstrap("core")
                    before = until(lambda: native.core(old))
                    native.bootout("core")
                    layout.switch("core", bad)
                    native.bootstrap("core")
                    candidate = until(lambda: native.live("core", bad))
                    self.assertNotEqual(candidate, before)

                    def rejected_candidate():
                        try:
                            native.core(bad)
                        except managed.Block as exc:
                            if str(exc) == "core_health_unverified":
                                return True
                            raise
                        self.fail("wrong release health was incorrectly accepted")

                    self.assertTrue(until(rejected_candidate))
                    native.bootout("core")
                    layout.switch("core", old)
                    native.bootstrap("core")
                    recovered = until(lambda: native.core(old))
                    self.assertNotEqual(recovered, candidate)
                    self.assertEqual(layout.active("core"), old)
                except Exception:
                    # This job starts only a tiny synthetic service. Surface only
                    # its own lsof rows and bounded fixture stderr on failure.
                    stderr = home / "qa-core.stderr"
                    if stderr.is_file():
                        print("fixture stderr:", stderr.read_bytes()[-2048:].decode(errors="replace"))
                    pid = native.pid("core")
                    if pid is not None:
                        observed = native.cmd("/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                                              "-iTCP:8000", "-sTCP:LISTEN", "-Fn")
                        print("fixture listener rc:", observed.returncode,
                              "rows:", [line.decode(errors="replace") for line in observed.stdout.splitlines()
                                        if line.startswith((b"n", b"p"))])
                        conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=.4)
                        try:
                            conn.request("GET", "/api/health")
                            print("fixture loopback status:", conn.getresponse().status)
                        except OSError:
                            print("fixture loopback unavailable")
                        finally:
                            conn.close()
                    raise
                finally:
                    # Only the randomly named QA job in this disposable runner.
                    native.cmd("/bin/launchctl", "bootout", f"{native.domain}/{label}")


if __name__ == "__main__":
    unittest.main()
