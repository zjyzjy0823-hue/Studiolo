"""Query-only macOS deployment inventory. Never import a service or run its interpreter.

The CLI and the optional local operations MCP share these four public read functions.
No argument can select a host, executable, command, filesystem root, URL or credential.
NativeProbes is a Python-only testing seam, not a CLI configuration mechanism.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time


LABEL = {"core": "com.studiolo.core", "node": "com.studiolo.agent-node"}
LEGACY_LABEL = {"core": "ai.riri.studiolo-core", "node": "ai.riri.studiolo-agent-node"}
SUBDIR = {"core": "backend", "node": "agent-node"}
SHA = re.compile(r"[0-9a-f]{40}\Z")
NUM = r"(?:0|[1-9][0-9]{0,8})"
STABLE = re.compile(rf"v{NUM}\.{NUM}\.{NUM}\Z")
VERSION = re.compile(rf"{NUM}\.{NUM}\.{NUM}(?:-(?:alpha|beta|rc)(?:\.{NUM})?)?\Z")
# This repository uses e.g. "0038_dev_ticket_labels". Neither URIs nor free text are evidence.
ALEMBIC = re.compile(r"(?:[0-9]{4}_[a-z][a-z0-9_]{0,55}|[0-9a-f]{12})\Z")
REMAINING = ("local_tty_confirmation", "live_jobs_db_schema_and_configuration",
             "continuous_node_drain", "verified_backup", "post_restart_health_and_heartbeat")
# The static planner returns fixed program reason codes, never backend error text.
STATIC_BLOCKERS = frozenset("""
requires_macos_login_user invalid_target maintenance_already_pending runtime_drain_not_supported
schema_change_requires_rehearsal no_verified_rollback_record insecure_enrollment metadata_invalid
invalid_release unsupported_migration_graph unsafe_release_entry mutable_release_entry legacy_or_unenrolled
unsupported_profile invalid_pins invalid_node_identity release_not_pinned invalid_target_ref
unmanaged_service_pointer runtime_dependencies_changed unsafe_enrollment_path invalid_release_pin
invalid_release_layout release_digest_mismatch release_schema_head_mismatch deployment_evidence_unavailable
""".split())
_MISSING = object()
_ERRORS = (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError)


def _match(value, pattern):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def valid_revision(value):
    return bool(_match(value, SHA) or _match(value, STABLE))


def _safe_path(value):
    return (isinstance(value, str) and len(value) < 2048 and os.path.isabs(value)
            and value == os.path.normpath(value) and not any(ord(ch) < 32 for ch in value))


def _private_launch_file(path, home):
    """Fixed, real LaunchAgents file. Do not follow a link into a credential or FIFO."""
    try:
        parts = path.relative_to(home).parts
        current = home
        for name in parts:
            current /= name
            s = current.lstat()
            if s.st_uid not in (0, os.getuid()) or s.st_mode & 0o022:
                return None
            if current != path and not stat.S_ISDIR(s.st_mode):
                return None
        if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_size > 128 * 1024:
            return None
        return (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_size)
    except (OSError, ValueError):
        return None


class NativeProbes:
    """Narrow native reads only; no inherited proxies, password files, Git helpers or hooks."""

    def __init__(self):
        self.platform = sys.platform
        self.home = None
        self._db = _MISSING
        self._legacy_db = _MISSING
        self._expected = {}
        self._listeners = {}
        if self.platform == "darwin":
            import pwd
            self.home = Path(pwd.getpwuid(os.getuid()).pw_dir)

    @property
    def _env(self):
        return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}

    def _capture(self, argv, *, stdin=None, limit=16384):
        try:
            p = subprocess.run(argv, stdin=subprocess.DEVNULL if stdin is None else stdin,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env=self._env, cwd="/", timeout=3, check=False)
            if p.returncode == 0 and len(p.stdout) <= limit:
                return p.stdout.decode("utf-8", errors="strict")
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return None

    def job(self, label):
        # launchctl print also contains environment variables. A fixed filter
        # returns only three harmless fields plus a yes/no result: did the
        # actually-loaded program and argument vector equal the recognized plist?
        # A valid file replacing an old, still-loaded job is NOT live provenance.
        args = self._expected.get(label)
        if not args:
            return None
        project = r'''BEGIN { n=split(expected, want, "\037"); i=0; good=1 }
          /^\t(path|state|pid) = / { print; next }
          /^\tprogram = / { if (substr($0,12)==want[1]) prog++; next }
          $0=="\targuments = {" { group++; inside=1; next }
          inside && $0=="\t}" { inside=0; next }
          inside { i++; if (substr($0,1,2)!="\t\t" || substr($0,3)!=want[i]) good=0; next }
          END { if (group==1 && prog==1 && !inside && good && i==n) print "\targv_match = yes" }'''
        try:
            with subprocess.Popen(
                ["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=self._env, cwd="/",
            ) as producer:
                try:
                    filtered = self._capture(
                        ["/usr/bin/awk", "-v", "expected=" + "\037".join(args), project],
                        stdin=producer.stdout, limit=4096)
                    producer.stdout.close()
                    if producer.wait(timeout=2) != 0 or not filtered:
                        return None
                finally:
                    if producer.poll() is None:
                        producer.kill()
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        result = {}
        for line in filtered.splitlines():
            k, sep, v = line.lstrip("\t").partition(" = ")
            if not sep or k not in ("state", "pid", "path", "argv_match") or k in result:
                return None
            result[k] = v
        if result.get("state") == "running" and result.get("argv_match") != "yes":
            return None
        return result

    def legacy_job(self, label, path):
        if label not in LEGACY_LABEL.values():
            return None
        before = _private_launch_file(path, self.home)
        if not before:
            return None
        value = self._capture(["/usr/bin/plutil", "-extract", "Label", "raw", "-o", "-", str(path)])
        if not value or value.rstrip("\n") != label:
            return None
        # Only top-level path/state/pid; nested environment and arguments are never copied.
        project = r'/^\t(path|state|pid) = / { print }'
        try:
            with subprocess.Popen(
                ["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=self._env, cwd="/",
            ) as producer:
                try:
                    filtered = self._capture(["/usr/bin/awk", project], stdin=producer.stdout, limit=4096)
                    producer.stdout.close()
                    if producer.wait(timeout=2) != 0 or not filtered:
                        return None
                finally:
                    if producer.poll() is None:
                        producer.kill()
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if _private_launch_file(path, self.home) != before:
            return None
        result = {}
        for line in filtered.splitlines():
            key, sep, value = line.lstrip("\t").partition(" = ")
            if not sep or key not in ("state", "pid", "path") or key in result:
                return None
            result[key] = value
        return result

    def plist(self, path, component):
        before = _private_launch_file(path, self.home)
        if not before:
            return {}
        # plutil extracts individual keys instead of dumping the plist/environment.
        # DATABASE_URL, node credentials, .env, log files and node config are never opened.
        def field(key, fmt="raw"):
            value = self._capture(["/usr/bin/plutil", "-extract", key, fmt, "-o", "-", str(path)])
            return None if value is None else value.rstrip("\n")
        try:
            data = {"Label": field("Label"), "WorkingDirectory": field("WorkingDirectory"),
                    "ProgramArguments": json.loads(field("ProgramArguments", "json") or "null"),
                    "Program": field("Program")}
            if component == "core":
                data["mode"] = field("EnvironmentVariables.STUDIOLO_MODE")
            if _private_launch_file(path, self.home) != before:
                return {}
            # Store only already recognized fixed command forms; never pass
            # arbitrary user args to a host probe or keep secret-bearing argv.
            if _recognized(data, component, self.home):
                self._expected[LABEL[component]] = data["ProgramArguments"]
            return data
        except (ValueError, TypeError, RecursionError):
            return {}

    def process_cwd(self, pid):
        text = self._capture(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-d", "cwd", "-Fn"])
        if text is None:
            return None
        lines = text.splitlines()
        values = [s[1:] for s in lines if s.startswith("n")]
        return (Path(values[0]) if [x for x in lines if x.startswith("p")] == [f"p{pid}"]
                and len(values) == 1 and _safe_path(values[0]) else None)

    def listener(self, pid, host, port):
        text = self._capture(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                              f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn"])
        if text is None:
            return False
        lines = text.splitlines()
        name = f"[::1]:{port}" if host == "::1" else f"127.0.0.1:{port}"
        valid = [s for s in lines if s.startswith("p")] == [f"p{pid}"] and {
            s[1:] for s in lines if s.startswith("n")} == {name}
        if valid:
            self._listeners[(host, port)] = pid
        return valid

    def legacy_listener(self, pid):
        # Wildcard listen is acceptable only for reading an attributed local
        # health response. Keep the managed listener check above unchanged.
        port = 8000
        text = self._capture(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                              "-i4TCP:8000", "-sTCP:LISTEN", "-Fn"])
        lines = (text or "").splitlines()
        valid = [s for s in lines if s.startswith("p")] == [f"p{pid}"] and {
            s for s in lines if s.startswith("n")} in ({"n127.0.0.1:8000"}, {"n*:8000"}, {"n0.0.0.0:8000"})
        if valid:
            self._listeners[("127.0.0.1", port)] = pid
        return valid

    def legacy_core_link(self, node_pid, core_pid):
        # A matching pair of established loopback sockets proves a transport,
        # not a fresh application heartbeat or that the gateway can drain.
        def sockets(pid):
            result = self._capture(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                                    "-i4TCP:8000", "-sTCP:ESTABLISHED", "-Fn"])
            lines = (result or "").splitlines()
            if [s for s in lines if s.startswith("p")] != [f"p{pid}"]:
                return set()
            return {s[1:] for s in lines if re.fullmatch(
                r"n127\.0\.0\.1:[1-9][0-9]{0,4}->127\.0\.0\.1:[1-9][0-9]{0,4}", s)}
        node, core = sockets(node_pid), sockets(core_pid)
        return any(dst == "127.0.0.1:8000" and f"{dst}->{src}" in core
                   for src, dst in (pair.split("->") for pair in node))

    def _accepted(self, pid, host, port, peer_port):
        # A listener is not exclusive proof (SO_REUSEPORT). Confirm the actual
        # accepted socket for our particular TCP connection belongs to this PID.
        addr = "[::1]" if host == "::1" else "127.0.0.1"
        pair = f"n{addr}:{port}->{addr}:{peer_port}"
        text = self._capture(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                              f"-iTCP:{port}", "-sTCP:ESTABLISHED", "-Fn"])
        if text is None:
            return False
        lines = text.splitlines()
        return [x for x in lines if x.startswith("p")] == [f"p{pid}"] and pair in lines

    def health(self, host, port):
        # Direct IP socket; no DNS, proxies, credentials, redirect handling or URL input.
        if host not in ("127.0.0.1", "::1") or type(port) is not int or not 1 <= port <= 65535:
            return None
        pid = self._listeners.get((host, port))
        if pid is None:
            return None
        client = http.client.HTTPConnection(host, port, timeout=2)
        try:
            client.connect()
            peer_port = client.sock.getsockname()[1]
            deadline = time.monotonic() + 1
            while not self._accepted(pid, host, port, peer_port):
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.03)
            client.request("GET", "/api/health", headers={"Accept": "application/json", "Connection": "close"})
            response = client.getresponse()
            if response.status != 200:
                return None
            raw = response.read(4097)
            if len(raw) <= 4096:
                body = json.loads(raw.decode("utf-8"))
                if isinstance(body, dict) and body.get("status") == "ok" and body.get("service") == "studiolo":
                    return {"version": _match(body.get("version"), VERSION)}
        except (OSError, ValueError, http.client.HTTPException, RecursionError):
            pass
        finally:
            client.close()
        return None

    def checkout_revision(self, workdir):
        # Read only HEAD and its one literal branch ref. Even read-only Git
        # commands can follow repository config includes into other files, or
        # invoke the macOS developer tools shim. Never invoke Git or read its
        # config/hooks/index. External gitdirs and reftable are unknown in v1.
        root = workdir.parent
        if not ((root / "backend/app/main.py").is_file()
                and (root / "agent-node/agent_node/__main__.py").is_file()):
            return None

        def read_ref(relative, limit):
            # Pin every directory during traversal; reject links, special files
            # and hard links instead of opening unrelated data through a ref.
            with ExitStack() as stack:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(root / ".git", flags | os.O_DIRECTORY)
                stack.callback(os.close, fd)
                for name in (*relative.parts[:-1], None):
                    info = os.fstat(fd)
                    if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
                        raise ValueError("untrusted_ref")
                    if name is None:
                        break
                    fd = os.open(name, flags | os.O_DIRECTORY, dir_fd=fd)
                    stack.callback(os.close, fd)
                filefd = os.open(relative.name, flags, dir_fd=fd)
                stack.callback(os.close, filefd)
                info = os.fstat(filefd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid())
                        or info.st_nlink != 1 or info.st_mode & 0o022 or info.st_size > limit):
                    raise ValueError("untrusted_ref")
                with os.fdopen(filefd, "rb", closefd=False) as f:
                    data = f.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("oversized_ref")
                return data.decode("ascii", errors="strict")

        try:
            head = read_ref(Path("HEAD"), 512).rstrip("\n")
            if _match(head, SHA):
                return head
            ref = head.removeprefix("ref: ")
            if (ref == head or not re.fullmatch(r"refs/heads/(?:[A-Za-z0-9_][A-Za-z0-9._-]{0,63}/){0,8}"
                                                r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}", ref) or ".." in ref):
                return None
            try:
                sha = read_ref(Path(ref), 512).rstrip("\n")
            except FileNotFoundError:
                rows = read_ref(Path("packed-refs"), 2 * 1024 * 1024).splitlines()
                matches = [r.partition(" ")[0] for r in rows if r.partition(" ")[2] == ref]
                sha = matches[0] if len(matches) == 1 else None
            if read_ref(Path("HEAD"), 512).rstrip("\n") != head:
                return None
            return _match(sha, SHA)
        except (OSError, ValueError):
            return None

    def legacy_db_observation(self):
        from .legacy import observer
        if self._legacy_db is _MISSING:
            self._legacy_db = observer(self.home)
        return self._legacy_db

    def managed_revision(self, component):
        from . import upgrade
        return upgrade.managed_revision(component)

    def db_observation(self):
        if self._db is _MISSING:
            self._db = None
            from . import upgrade
            self._db = upgrade.managed_db_observation()
        return self._db

    def preflight(self, target, to):
        from . import upgrade
        return upgrade.preflight(target, to)


def _recognized(data, component, home):
    if not isinstance(data, dict) or data.get("Label") != LABEL[component]:
        return None
    work = data.get("WorkingDirectory")
    args = data.get("ProgramArguments")
    if not (_safe_path(work) and isinstance(args, list) and 3 <= len(args) <= 16
            and all(isinstance(a, str) and len(a) < 2048 for a in args)):
        return None
    work = Path(work)
    if work.name != SUBDIR[component] or not work.is_relative_to(home):
        return None
    managed = work == home / ".studiolo-core/ctl/current" / component / SUBDIR[component]
    python_dir = (home / ".studiolo-core/ctl/runtimes" / component / "bin" if managed
                  else work / ".venv/bin")
    if args[0] not in {str(python_dir / "python"), str(python_dir / "python3")} or (
        data.get("Program") is not None and data["Program"] != args[0]
    ):
        return None
    if component == "node":
        if args[1:] != ["-m", "agent_node", "--config", str(home / ".studiolo-core/node-config.json")]:
            return None
        return work, managed, None
    if data.get("mode") != "core" or args[1:4] != ["-m", "uvicorn", "app.main:app"]:
        return None
    i, flags = 4, {}
    while i < len(args):
        flag = args[i]
        if flag in flags:
            return None
        if flag == "--no-access-log":
            flags[flag] = True
            i += 1
        elif flag in ("--host", "--port") and i + 1 < len(args):
            flags[flag] = args[i + 1]
            i += 2
        else:
            return None
    raw = flags.get("--port", "")
    if flags.get("--host") not in ("127.0.0.1", "::1") or not re.fullmatch(r"[1-9][0-9]{0,4}", raw):
        return None
    port = int(raw)
    return (work, managed, (flags["--host"], port)) if port <= 65535 else None


def _pid(job, path):
    if not isinstance(job, dict) or job.get("path") != str(path) or job.get("state") != "running":
        return None
    s = str(job.get("pid", ""))
    return int(s) if re.fullmatch(r"[1-9][0-9]{0,8}", s) else None


def _observed_heartbeat(db, now):
    if not isinstance(db, dict):
        return "unknown"
    stamp = db.get("node_last_seen")
    if not isinstance(stamp, str) or len(stamp) > 48:
        return "unknown"
    try:
        seen = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if seen.tzinfo is None:
            return "unknown"
        age = (now - seen).total_seconds()
    except (ValueError, OverflowError):
        return "unknown"
    if age < 0:
        return "unknown"
    if db.get("node_connected") is False or age > 90:
        return "stale"
    # A recent persisted timestamp proves recent Core-side evidence, not that
    # the socket will stay open. Explicitly offline is never "fresh".
    return "fresh"


def _empty(component):
    return {"schema": 1, "operation": f"{component}_status", "ok": False, "component": component,
            "launch_state": "unknown", "pid": None, "layout": "unknown", "checkout_revision": None,
            "runtime_version": None, "runtime_revision": None, "version_source": "unknown",
            "health": "unknown" if component == "core" else "not_applicable",
            "database_revision": None, "heartbeat": "unknown" if component == "node" else "not_applicable",
            "core_link": "unknown" if component == "node" else "not_applicable",
            "blockers": [], "warnings": []}


def _legacy_status(component, p, r):
    """Observe the historical user jobs without qualifying them for any mutation."""
    label = LEGACY_LABEL[component]
    path = p.home / "Library/LaunchAgents" / (label + ".plist")
    job = p.legacy_job(label, path) if hasattr(p, "legacy_job") else None

    def blocked(reason):
        r["blockers"].append(reason)
        return r

    if not isinstance(job, dict):
        return blocked("unrecognized_launch_profile")
    if job.get("path") != str(path):
        return blocked("launch_profile_mismatch")
    r["layout"] = "legacy"
    r["warnings"].append("legacy_layout_not_managed")
    pid = _pid(job, path)
    if pid is None:
        if job.get("state") in ("not running", "waiting", "exited", "spawn scheduled"):
            r["launch_state"] = "stopped"
            return blocked("service_stopped")
        return blocked("launch_state_unverified")
    observed = p.process_cwd(pid)
    roots = tuple(p.home / "Projects" / name for name in ("Nexa-LumaDock", "Studiolo"))
    root = next((base for base in roots if observed == base / SUBDIR[component]
                 or (component == "core" and observed == base)), None)
    if root is None or observed.resolve(strict=True) != observed:
        return blocked("process_directory_mismatch")
    checkout = p.checkout_revision(root / SUBDIR[component])
    version, link = None, "unknown"
    db = None
    if component == "core":
        if not p.legacy_listener(pid):
            return blocked("loopback_listener_unverified")
        health = p.health("127.0.0.1", 8000)
        if not isinstance(health, dict):
            r["health"] = "unhealthy"
            return blocked("core_health_unavailable")
        version = _match(health.get("version"), VERSION)
        if not p.legacy_listener(pid):
            return blocked("loopback_listener_unverified")
        db = p.legacy_db_observation()
    else:
        core_label = LEGACY_LABEL["core"]
        core_path = p.home / "Library/LaunchAgents" / (core_label + ".plist")
        core_pid = _pid(p.legacy_job(core_label, core_path), core_path)
        if core_pid is not None:
            core_cwd = p.process_cwd(core_pid)
            if (core_cwd in (root, root / "backend") and core_cwd.resolve(strict=True) == core_cwd
                    and p.legacy_listener(core_pid)
                    and p.legacy_core_link(pid, core_pid)
                    and _pid(p.legacy_job(core_label, core_path), core_path) == core_pid
                    and p.process_cwd(core_pid) == core_cwd):
                link = "loopback_connected"
                # A designated observer alone does not identify this running Node.
                # Require same-checkout local peer and recheck both processes.
                db = p.legacy_db_observation()
                if (_pid(p.legacy_job(core_label, core_path), core_path) != core_pid
                        or p.process_cwd(core_pid) != core_cwd):
                    db, link = None, "unknown"
    if _pid(p.legacy_job(label, path), path) != pid or p.process_cwd(pid) != observed:
        return blocked("service_changed_during_probe")
    r.update(launch_state="running", pid=pid, checkout_revision=_match(checkout, SHA))
    if component == "core":
        r["health"] = "healthy"
        if version:
            r.update(runtime_version=version, version_source="loopback_http")
        r["database_revision"] = _match(db.get("revision"), ALEMBIC) if isinstance(db, dict) else None
        if r["database_revision"] is None:
            r["warnings"].append("database_revision_unavailable")
    else:
        r["core_link"] = link
        r["heartbeat"] = _observed_heartbeat(db, datetime.now(timezone.utc))
        if r["heartbeat"] == "unknown":
            r["warnings"].append("node_heartbeat_unknown")
        elif r["heartbeat"] == "stale":
            return blocked("node_heartbeat_stale")
    if version is None:
        r["warnings"].append("running_version_unavailable")
    r["ok"] = True
    return r


def component_status(component, *, probes=None):
    if component not in LABEL:
        raise ValueError("invalid_component")
    p = probes if probes is not None else NativeProbes()
    r = _empty(component)

    def blocked(reason):
        r["blockers"].append(reason)
        return r

    if p.platform != "darwin":
        r["launch_state"] = "unsupported"
        return blocked("not_macos")
    try:
        path = p.home / "Library/LaunchAgents" / (LABEL[component] + ".plist")
        spec = _recognized(p.plist(path, component), component, p.home)
        if not spec:
            return _legacy_status(component, p, r)
        work, managed, endpoint = spec
        r["layout"] = "managed" if managed else "legacy"
        real_work = work.resolve(strict=True)
        if managed and (real_work.parent.parent != p.home / ".studiolo-core/ctl/releases"
                        or not _match(real_work.parent.name, SHA) or real_work.name != SUBDIR[component]):
            return blocked("managed_release_unverified")
        if not managed and real_work != work:
            return blocked("deployment_directory_unavailable")
        if not real_work.is_dir():
            return blocked("deployment_directory_unavailable")
        if not managed:
            r["checkout_revision"] = _match(p.checkout_revision(real_work), SHA)
        job = p.job(LABEL[component])
        if not isinstance(job, dict):
            return blocked("launch_job_unavailable")
        if job.get("path") != str(path):
            return blocked("launch_profile_mismatch")
        pid = _pid(job, path)
        if pid is None:
            if job.get("state") in ("not running", "waiting", "exited", "spawn scheduled"):
                r["launch_state"] = "stopped"
                return blocked("service_stopped")
            return blocked("launch_state_unverified")
        r["launch_state"], r["pid"] = "running", pid
        if p.process_cwd(pid) != real_work:
            return blocked("process_directory_mismatch")
        if managed:
            verified = _match(p.managed_revision(component), SHA)
            if not verified or real_work != p.home / ".studiolo-core/ctl/releases" / verified / SUBDIR[component]:
                return blocked("managed_release_unverified")
            r["checkout_revision"] = verified
        local_version = None
        if endpoint is not None:
            if not p.listener(pid, *endpoint):
                return blocked("loopback_listener_unverified")
            health = p.health(*endpoint)
            if not isinstance(health, dict):
                r["health"] = "unhealthy"
                return blocked("core_health_unavailable")
            local_version = _match(health.get("version"), VERSION)
            if not p.listener(pid, *endpoint):
                return blocked("loopback_listener_unverified")
        # A concurrent restart/pointer change cannot make a stale observation
        # a successful status. A mutable checkout's HEAD is NEVER live evidence.
        if (_pid(p.job(LABEL[component]), path) != pid or p.process_cwd(pid) != real_work
                or work.resolve(strict=True) != real_work):
            r["launch_state"], r["pid"] = "unknown", None
            return blocked("service_changed_during_probe")
        if managed:
            r["runtime_revision"], r["version_source"] = r["checkout_revision"], "managed_process"
        if endpoint:
            r["health"] = "healthy"
            if local_version:
                r["runtime_version"], r["version_source"] = local_version, "loopback_http"
        if not (r["runtime_revision"] or r["runtime_version"]):
            r["warnings"].append("running_version_unavailable")
        try:
            # A leftover observer profile cannot identify a legacy service's DB or Node.
            db = p.db_observation() if managed else None
        except _ERRORS:
            db = None
        if component == "core":
            r["database_revision"] = _match(db.get("revision"), ALEMBIC) if isinstance(db, dict) else None
            if r["database_revision"] is None:
                r["warnings"].append("database_revision_unavailable")
        else:
            r["heartbeat"] = _observed_heartbeat(db, datetime.now(timezone.utc))
            if r["heartbeat"] == "unknown":
                r["warnings"].append("node_heartbeat_unknown")
            elif r["heartbeat"] == "stale":
                return blocked("node_heartbeat_stale")
        r["ok"] = True
        return r
    except _ERRORS:
        return blocked("host_observation_unavailable")


def component_version(component, *, probes=None):
    status = component_status(component, probes=probes)
    result = {k: status[k] for k in ("schema", "ok", "component", "layout", "runtime_version", "runtime_revision",
                                     "version_source", "checkout_revision", "database_revision",
                                     "blockers", "warnings")}
    result["operation"] = component + "_version"
    if not (result["runtime_version"] or result["runtime_revision"]):
        result["ok"] = False
        if not result["blockers"]:
            result["blockers"] = ["running_version_unavailable"]
    return result


def _inventory(operation, probes):
    p = probes if probes is not None else NativeProbes()
    components = {c: component_status(c, probes=p) for c in LABEL}
    blockers = list(dict.fromkeys(b for s in components.values() for b in s["blockers"]))
    warnings = list(dict.fromkeys(w for s in components.values() for w in s["warnings"]))
    if operation == "deployment_doctor":
        if components["core"]["ok"] and not components["core"]["database_revision"]:
            blockers.append("database_revision_unavailable")
        if components["node"]["ok"] and components["node"]["heartbeat"] == "unknown":
            blockers.append("node_heartbeat_unknown")
    return {"schema": 1, "operation": operation, "ok": not blockers,
            "components": components, "blockers": list(dict.fromkeys(blockers)), "warnings": warnings}


def doctor(*, probes=None):
    return _inventory("deployment_doctor", probes)


def deployment_status(*, probes=None):
    return _inventory("deployment_status", probes)


def upgrade_plan(target, to, *, probes=None):
    p = probes if probes is not None else NativeProbes()
    result = {"schema": 1, "operation": "upgrade_plan", "ok": False, "dry_run": True,
              "target": target if target in ("core", "node", "both") else None,
              "requested_revision": to if valid_revision(to) else None, "resolved_revision": None,
              "current": {}, "components": {}, "changes": [], "remaining_checks": [], "blockers": [], "warnings": []}
    if result["target"] is None or result["requested_revision"] is None:
        result["blockers"].append("invalid_upgrade_request")
        return result
    targets = ("core", "node") if target == "both" else (target,)
    # Even a Core-only switch must drain this Node; Node-only resumes need
    # the running Core. Inspect both, but never broaden the requested changes.
    observed = tuple(LABEL)
    for c in observed:
        status = result["components"][c] = component_status(c, probes=p)
        result["blockers"].extend(status["blockers"])
        result["warnings"].extend(status["warnings"])
        if status["layout"] == "legacy":
            result["blockers"].append("legacy_layout_not_managed")
        if status["ok"] and status["layout"] == "managed":
            if c == "core" and not status["database_revision"]:
                result["blockers"].append("database_revision_unavailable")
            if c == "node" and status["heartbeat"] != "fresh":
                result["blockers"].append("node_heartbeat_unknown")
    # No managed profile, no target resolution. In particular this never
    # fetches tags, creates an adoption record, refreshes an index, or runs a hook.
    if all(result["components"][c]["layout"] == "managed" and
           result["components"][c]["runtime_revision"] for c in observed):
        try:
            plan = p.preflight(target, to)
            if (not isinstance(plan, dict) or type(plan.get("ok")) is not bool
                    or plan.get("target") != target or plan.get("requested_revision") != to
                    or not isinstance(plan.get("blockers"), list)):
                raise ValueError("invalid_preflight")
            result["resolved_revision"] = _match(plan.get("resolved_revision"), SHA)
            if isinstance(plan.get("current"), dict):
                result["current"] = {c: rev for c in observed if (rev := _match(plan["current"].get(c), SHA))}
            result["blockers"].extend(c if isinstance(c, str) and c in STATIC_BLOCKERS else "managed_preflight_blocked"
                                      for c in plan["blockers"][:32])
            if not plan["ok"] and not result["blockers"]:
                result["blockers"].append("managed_preflight_blocked")
            if plan["ok"]:
                expected_changes = [c for c in targets if result["current"].get(c) != result["resolved_revision"]]
                expected_checks = list(REMAINING) if expected_changes else []
                if plan.get("changes") != expected_changes or plan.get("remaining_checks") != expected_checks:
                    result["blockers"].append("plan_evidence_incomplete")
                else:
                    result["changes"], result["remaining_checks"] = expected_changes, expected_checks
            if plan["ok"] and (not result["resolved_revision"]
                               or (_match(to, SHA) and to != result["resolved_revision"])
                               or any(result["current"].get(c) != result["components"][c]["runtime_revision"]
                                      or not result["current"].get(c) for c in observed)):
                result["blockers"].append("plan_evidence_incomplete")
        except _ERRORS:
            result["blockers"].append("managed_preflight_unavailable")
    result["blockers"] = list(dict.fromkeys(result["blockers"]))
    result["warnings"] = list(dict.fromkeys(result["warnings"]))
    result["ok"] = not result["blockers"]
    return result
