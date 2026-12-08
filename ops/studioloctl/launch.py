"""Fixed launchctl and loopback observations. No shell or caller-defined executable/URL."""
import http.client
import json
import math
import os
import plistlib
from pathlib import Path
import re
import subprocess
import time

from .managed import Block, LABEL, PART, need, read_json


class Launch:
    def __init__(self, layout):
        self.l = layout
        self.domain = f"gui/{os.geteuid()}"

    def cmd(self, exe, *args):
        try:
            return subprocess.run([exe, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=18, env={"LC_ALL":"C", "PATH":"/usr/bin:/bin"},
                                  check=False)
        except (OSError, subprocess.SubprocessError):
            raise Block("launch_control_unavailable") from None

    def pid(self, part):
        r = self.cmd("/bin/launchctl", "print", self.domain + "/" + LABEL[part])
        if r.returncode:
            if b"Could not find service" in r.stderr or b"Could not find specified service" in r.stderr:
                return None
            raise Block("launch_query_failed")
        text = r.stdout.decode("utf-8", errors="replace")
        # launchctl print can contain every secret in the plist. Never return,
        # log, include in exceptions or otherwise expose its contents.
        path = re.search(r"(?m)^\s*path = (.+)$", text)
        need(path and Path(path[1].strip()) == self.l.plist(part), "unexpected_loaded_job")
        hits = re.findall(r"(?m)^\s*pid = ([1-9][0-9]*)\s*$", text)
        need(len(hits) == 1, "launch_job_not_running")
        return int(hits[0])

    def live(self, part, revision):
        pid = self.pid(part)
        need(pid is not None, "launch_job_not_loaded")
        r = self.cmd("/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn")
        wanted = str(self.l.path(revision) / PART[part])
        need(r.returncode == 0 and ("n" + wanted).encode() in r.stdout.splitlines()
             and self.pid(part) == pid, "running_revision_unverified")
        return pid

    def loaded_config(self, part):
        """Match the *loaded* startup identity, not just the plist presently on disk."""
        label = self.domain + "/" + LABEL[part]
        pid = self.pid(part)
        need(pid is not None, "launch_job_not_loaded")
        r = self.cmd("/bin/launchctl", "print", label)
        need(r.returncode == 0, "launch_query_failed")
        lines = [x.strip() for x in r.stdout.decode("utf-8", errors="replace").splitlines()]
        with self.l.plist(part).open("rb") as f:
            plist = plistlib.load(f)
        args = plist["ProgramArguments"]
        need("working directory = " + plist["WorkingDirectory"] in lines and
             "program = " + args[0] in lines, "loaded_job_configuration_mismatch")
        try:
            i = lines.index("arguments = {")
        except ValueError:
            raise Block("loaded_job_configuration_mismatch") from None
        need(lines[i + 1:i + 1 + len(args)] == args and lines[i+1+len(args)] == "}",
             "loaded_job_configuration_mismatch")
        try:
            i = lines.index("environment = {")
            environment = lines[i+1:lines.index("}", i+1)]
        except ValueError:
            raise Block("loaded_job_configuration_unverified") from None
        # Explicit launchd env applies on top of its inherited/default env. An
        # unresolvable/redacted identity is not a safe basis for backup selection.
        expected = plist["EnvironmentVariables"]
        # A per-user launchctl setenv or inherited launchd variable can change
        # the effective endpoint or interpreter without changing the plist on disk.
        for title in ("inherited environment = {", "default environment = {"):
            if title in lines:
                begin = lines.index(title) + 1
                for item in lines[begin:lines.index("}",begin)]:
                    key = item.partition(" => ")[0]
                    if key.startswith(("STUDIOLO_", "DATABASE_", "PG", "DYLD_", "LD_", "PYTHON")):
                        need(key in expected, "loaded_job_configuration_mismatch")
                    if key == "HOME":
                        need(item == "HOME => " + str(self.l.home), "loaded_job_configuration_mismatch")
        for item in environment:
            key = item.partition(" => ")[0]
            if key.startswith(("STUDIOLO_", "DATABASE_", "PG", "DYLD_", "LD_", "PYTHON")):
                need(key in expected, "loaded_job_configuration_mismatch")
        need(all(isinstance(v, str) and k + " => " + v in environment for k, v in expected.items()) and
             self.pid(part) == pid, "loaded_job_configuration_mismatch")

    def bootout(self, part):
        r = self.cmd("/bin/launchctl", "bootout", self.domain + "/" + LABEL[part])
        need(r.returncode == 0 and self.pid(part) is None, "launch_bootout_unverified")

    def bootstrap(self, part):
        need(self.pid(part) is None, "launch_job_not_unloaded")
        r = self.cmd("/bin/launchctl", "bootstrap", self.domain, str(self.l.plist(part)))
        need(r.returncode == 0, "launch_bootstrap_failed")

    def core(self, revision):
        pid = self.live("core", revision)
        r = self.cmd("/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-iTCP:8000", "-sTCP:LISTEN", "-Fn")
        need(r.returncode == 0 and [line for line in r.stdout.splitlines() if line.startswith(b"n")]
             == [b"n127.0.0.1:8000"], "core_listener_unverified")
        conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=2)
        try:
            conn.request("GET", "/api/health")
            response = conn.getresponse()
            data = response.read(4097)
            need(response.status == 200 and len(data) <= 4096, "core_health_failed")
            obj = json.loads(data)
            need(isinstance(obj, dict) and obj.get("status") == "ok" and obj.get("service") == "studiolo"
                 and obj.get("version") == self.l.release(revision)["core_version"]
                 and self.pid("core") == pid, "core_health_unverified")
        except (ValueError, http.client.HTTPException, OSError):
            raise Block("core_health_unavailable") from None
        finally:
            conn.close()

    def wait_core(self, revision):
        deadline = time.monotonic() + 55
        while True:
            try:
                self.core(revision)
                return
            except Block:
                if time.monotonic() >= deadline:
                    raise Block("core_health_timeout") from None
                time.sleep(0.5)

    def fenced(self, nonce, revision, pg, after=None):
        deadline = time.monotonic() + 72
        while True:
            try:
                pid = self.live("node", revision)
                req = read_json(self.l.state / "maintenance.request")
                ack = read_json(self.l.state / "maintenance.ack")
                t = ack.get("ts")
                valid = (req.get("nonce") == nonce and ack.get("nonce") == nonce
                         and type(ack.get("pid")) == int and ack["pid"] == pid
                         and ack.get("node_id") == self.l.node_id
                         and type(t) in (int, float) and math.isfinite(t) and 0 <= time.time() - t <= 8)
                need(valid, "node_quiescence_unverified")
                if ack.get("idle") is False and ack.get("blocker") == "external_gateway_drain_unsupported":
                    # Only a fresh authenticated Node's negative ends the wait.
                    # Untrusted, stale, malformed or conflicting fields are not proof.
                    break
                need(ack.get("idle") is True and "blocker" not in ack, "node_quiescence_unverified")
                if after is not None:
                    beat = ack.get("last_heartbeat")
                    need(type(beat) in (float, int) and after < beat <= time.time() + 1, "node_heartbeat_pending")
                    observed = pg.heartbeat(self.l.node_id)
                    need(observed is not None and after < observed <= time.time() + 1, "node_heartbeat_pending")
                    # Phase two: the process must still own this job after the Core-side read.
                    need(self.live("node", revision) == pid, "node_identity_changed")
                return pid
            except (Block, OSError, ValueError):
                if time.monotonic() >= deadline:
                    raise Block("node_heartbeat_unverified" if after is not None else
                                "node_busy_or_quiescence_unverified") from None
                time.sleep(0.6)
        raise Block("external_gateway_drain_unsupported")
