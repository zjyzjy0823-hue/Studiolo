"""Black-box managed deployment transactions with real private files and simulated launchd.

    python3 -B tests/studioloctl-managed.integration.py -v
The public CLI/parser, disk journal, symlink switches, SQLite backup, and rollback run
unchanged. Native launchd/HTTP/drain/PG are simulated only in this suite; independent
real PostgreSQL/stdio tests are in studioloctl.integration.py. No real service is touched.
"""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import runpy
import select
import signal
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts/studioloctl"
sys.path.insert(0, str(ROOT / "ops"))
from studioloctl import managed, upgrade
from studioloctl.pg import PgError

OLD, NEW = "a" * 40, "b" * 40
HEAD = "4242abcd0001"
NODE = "01234567-89ab-4def-8123-0123456789ab"


def private(path, value, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = value if isinstance(value, bytes) else value.encode()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as out:
        out.write(data)


class ManagedHome:
    def __init__(self, home):
        self.home = home
        base = home / ".studiolo-core/ctl"
        for path in [base, *(base / n for n in ("releases", "runtimes", "current", "state", "backups"))]:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        pins = {}
        for sha, version in ((OLD, "1.0.0"), (NEW, "1.0.1")):
            rel = base / "releases" / sha
            for name, contents in {
                "backend/requirements.txt": "# pinned exactly",
                "backend/alembic.ini": "[alembic]",
                "backend/migrations/versions/init.py": f"revision='{HEAD}'\ndown_revision=None",
                "backend/app/main.py": f"# immutable fixture core {version}",
                "agent-node/requirements.txt": "# pinned exactly",
                "agent-node/agent_node/maintenance.py": "# provisioned gate simulated by host",
                "agent-node/agent_node/__main__.py": f"# immutable fixture node {version}"}.items():
                private(rel / name, contents)
            pins[sha] = {"core_version": version, "schema_head": HEAD,
                         "tree_sha256": managed.digest_release(rel)}
        cfg = self.home / ".studiolo-core/node-config.json"
        private(cfg, json.dumps({"coreUrl": "http://127.0.0.1:8000", "identity_fixture": "never-print-fixture-id"}))
        private(base / "profile.json", json.dumps({"format": 1, "node_id": NODE, "releases": pins,
                "tags": {"v1.0.0": OLD, "v1.0.1": NEW}, "postgres": {"bin_dir": "/opt/homebrew/opt/postgresql@16/bin",
                "port": 5432, "user": "qa_backup", "database": "qa_fixture", "use_passfile": False}}))
        self.layout = managed.Layout(home)
        for part, dirname in managed.PART.items():
            (self.layout.current / part).symlink_to(base / "releases" / OLD)
            py = base / "runtimes" / part / "bin/python"
            private(py, "# marker only: never invoke", 0o700)
            env = {"PYTHONDONTWRITEBYTECODE": "1"}
            if part == "core":
                args = ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000", "--no-access-log"]
                env.update(STUDIOLO_MODE="core", STUDIOLO_DATA_DIR=str(home / ".studiolo-core/data"),
                           DATABASE_URL="postgresql+psycopg://qa_app:example@127.0.0.1:5432/qa_fixture")
            else:
                args = ["-m", "agent_node", "--config", str(cfg)]
                env["STUDIOLO_CTL_STATE_DIR"] = str(self.layout.state)
            private(self.layout.plist(part), plistlib.dumps({
                "Label": managed.LABEL[part], "WorkingDirectory": str(self.layout.current / part / dirname),
                "ProgramArguments": [str(py), *args], "EnvironmentVariables": env,
                "RunAtLoad": True, "KeepAlive": True}))
        self.store = home / ".studiolo/agent-node/chat-commands.sqlite3"
        self.store.parent.mkdir(parents=True)
        with sqlite3.connect(self.store) as conn:
            conn.execute("CREATE TABLE identity(id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO identity VALUES (?)", (NODE,))
        self.original = self.layout.config_stamps()


class SimulatedRuntime:
    def __init__(self, fixture):
        self.l = fixture.layout
        self.services = {"core": OLD, "node": OLD}
        self.events, self.failures = [], set()
        self.fingerprint = "initial"
        self.next_pid = {"core": 72, "node": 73}

    def loaded_config(self, part):
        if part not in self.services or not self.services[part]:
            raise managed.Block("loaded_configuration_unverified")

    def schema(self):
        return HEAD

    def schema_fingerprint(self):
        return self.fingerprint

    def only_node(self, node_id):
        return node_id == NODE

    def verify(self, head):
        self.events.append(("backup", head))
        if "bad-backup" in self.failures:
            raise PgError("full_backup_blocked_by_rls")
        result = self.l.backups / ("core-" + str(time.time_ns()) + ".dump")
        private(result, "stub; the real archive is verified in the PG acceptance test")
        return result

    def pid(self, part):
        return self.next_pid[part] if self.services[part] else None

    def live(self, part, revision):
        if self.services[part] != revision:
            raise managed.Block("running_revision_unverified")
        return self.next_pid[part]

    def bootout(self, part):
        self.events.append(("stop", part))
        self.services[part] = None

    def bootstrap(self, part):
        sha = self.l.active(part)
        self.events.append(("start", part, sha))
        self.services[part] = sha
        self.next_pid[part] += 2

    def core(self, revision):
        self.live("core", revision)
        self.events.append(("health", "core", revision))
        if "bad-core" in self.failures and revision == NEW:
            if "schema-drift" in self.failures:
                self.fingerprint = "changed-externally"
            raise managed.Block("core_health_failed")

    wait_core = core

    def fenced(self, nonce, revision, pg, after=None):
        self.live("node", revision)
        request = json.loads((self.l.state / "maintenance.request").read_text())
        if request["nonce"] != nonce or "busy" in self.failures:
            raise managed.Block("node_busy_or_quiescence_unverified")
        self.events.append(("new-heartbeat" if after is not None else "idle", "node", revision))
        if after is not None and revision == NEW and "bad-heartbeat" in self.failures:
            if "node-drift" in self.failures:
                with sqlite3.connect(self.l.home / ".studiolo/agent-node/chat-commands.sqlite3") as conn:
                    conn.execute("PRAGMA user_version=7")
            raise managed.Block("node_heartbeat_unverified")
        return self.pid("node")


@unittest.skipUnless(os.name == "posix", "Scoped use of POSIX file permissions and flock")
class ManagedTransactions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fixture = ManagedHome(Path(self.temp.name))
        self.l = self.fixture.layout
        self.sim = SimulatedRuntime(self.fixture)

    def entry(self, *args, confirm=True):
        capture = io.StringIO()
        with mock.patch.object(upgrade, "_layout", lambda: self.l), \
                mock.patch.object(upgrade, "Launch", lambda layout: self.sim), \
                mock.patch.object(upgrade, "_pg", lambda layout: self.sim), \
                mock.patch.object(upgrade, "_local_tty", lambda plan: confirm), \
                mock.patch.object(sys, "argv", [str(ENTRY), "--json", *args]), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("attempted real host process")), \
                redirect_stdout(capture):
            try:
                runpy.run_path(str(ENTRY), run_name="__main__")
            except SystemExit:
                pass
        self.assertNotIn("never-print-fixture-id", capture.getvalue())
        self.assertNotIn(str(self.fixture.home), capture.getvalue())
        return json.loads(capture.getvalue())

    def upgrade(self, target="both", confirm=True):
        return self.entry("upgrade", "--target", target, "--to", "v1.0.1", confirm=confirm)

    def assert_preserved(self):
        self.assertEqual(self.l.config_stamps(), self.fixture.original)
        with sqlite3.connect(self.fixture.store) as db:
            self.assertEqual(db.execute("SELECT id FROM identity").fetchone(), (NODE,))


    def test_managed_dry_run_resolves_real_pins_touches_nothing_and_rejects_altered_release(self):
        from datetime import datetime, timezone
        from studioloctl import host
        fixture, layout = self.fixture, self.l

        def state():
            snapshot = {}
            for p in fixture.home.rglob("*"):
                if p.is_symlink():
                    content = os.readlink(p)
                elif p.is_file():
                    content = hashlib.sha256(p.read_bytes()).hexdigest()
                else:
                    content = None
                snapshot[p.relative_to(fixture.home)] = (p.lstat().st_mode, content)
            return snapshot

        class ReadProbes:
            platform, home = "darwin", fixture.home
            def job(self, label):
                part = {k:v for v,k in managed.LABEL.items()}[label]
                return {"pid": 61 if part=="core" else 62, "state":"running",
                        "path":str(layout.plist(part))}
            def plist(self, path, component):
                with path.open("rb") as f:
                    doc = plistlib.load(f)
                return {k:doc[k] for k in ("Label","WorkingDirectory","ProgramArguments")} | {
                    "mode": doc["EnvironmentVariables"].get("STUDIOLO_MODE")}
            def process_cwd(self,pid):
                return layout.releases / OLD / ("backend" if int(pid)==61 else "agent-node")
            def managed_revision(self, component):
                return layout.active(component)
            def listener(self,pid,address,port):
                return (pid,address,port)==(61,"127.0.0.1",8000)
            def health(self,address,port):
                return {"version":"1.0.0"}
            def db_observation(self):
                return {"revision":HEAD,"node_connected":True,"node_last_seen":datetime.now(timezone.utc).isoformat()}
            def preflight(self,target,to):
                return upgrade.preflight(target,to)

        def resolve():
            before, out = state(), io.StringIO()
            with mock.patch.object(host,"NativeProbes",ReadProbes), mock.patch.object(upgrade,"_layout",lambda:layout), \
                    mock.patch.object(upgrade,"_pg",side_effect=AssertionError("planner opened backup authority")), \
                    mock.patch.object(upgrade,"Launch",side_effect=AssertionError("planner opened mutation host")), \
                    mock.patch.object(upgrade,"_local_tty",side_effect=AssertionError("planner solicited approval")), \
                    mock.patch.object(sys,"argv",[str(ENTRY),"--json","upgrade","--to","v1.0.1",
                                                  "--target","node","--dry-run"]), redirect_stdout(out):
                try:
                    runpy.run_path(str(ENTRY),run_name="__main__")
                except SystemExit:
                    pass
            self.assertEqual(before,state())
            return json.loads(out.getvalue())

        valid = resolve()
        self.assertTrue(valid["ok"], valid)
        self.assertEqual(valid["resolved_revision"], NEW)
        self.assertEqual(valid["changes"], ["node"])
        self.assertIn("verified_backup", valid["remaining_checks"])
        (layout.releases / NEW / "agent-node/agent_node/__main__.py").write_text("# unpublished alteration")
        wrong = resolve()
        self.assertFalse(wrong["ok"])
        self.assertFalse(wrong["changes"])

    def test_new_node_store_schema_never_triggers_automatic_downgrade(self):
        self.sim.failures = {"bad-heartbeat", "node-drift"}
        res = self.upgrade("node")
        self.assertEqual(res.get("recovery"), "manual_recovery_required", res)
        self.assertEqual(self.l.active("node"), NEW)
        self.assertNotIn(("start", "node", OLD), self.sim.events)
        self.assertTrue((self.l.state / "maintenance.request").exists())
        with sqlite3.connect(self.fixture.store) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (7,))
        self.assert_preserved()


    def test_combined_upgrade_and_manual_rollback_keep_data_and_order(self):
        result = self.upgrade()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.sim.services, {"core": NEW, "node": NEW})
        events = self.sim.events
        i1 = events.index(("start", "core", NEW))
        i2 = events.index(("health", "core", NEW), i1)
        i3 = events.index(("new-heartbeat", "node", OLD), i2)
        i4 = events.index(("stop", "node"), i3)
        i5 = events.index(("start", "node", NEW), i4)
        self.assertIn(("new-heartbeat", "node", NEW), events[i5+1:])
        snapshot = list(self.l.backups.glob("node-*/chat-commands.sqlite3"))
        self.assertEqual(len(snapshot), 1)
        with sqlite3.connect(snapshot[0]) as conn:
            self.assertEqual(conn.execute("SELECT id FROM identity").fetchone(), (NODE,))
        self.assertTrue(self.entry("rollback", "--target", "core")["ok"])
        self.assertTrue(self.entry("rollback", "--target", "node")["ok"])
        self.assertEqual(self.sim.services, {"core": OLD, "node": OLD})
        self.assertFalse((self.l.state / "maintenance.request").exists())
        self.assert_preserved()

    def test_refusing_confirmation_leaves_all_state_untouched(self):
        before = {p.name for p in self.l.state.iterdir()}
        result = self.upgrade(confirm=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("error"), "local_confirmation_required")
        self.assertEqual({p.name for p in self.l.state.iterdir()}, before)
        self.assertFalse(list(self.l.backups.iterdir()))
        self.assertEqual(self.sim.events, [])
        self.assert_preserved()

    def test_busy_and_bad_backup_leave_original_processes_running(self):
        for failure in ("busy", "bad-backup"):
            with self.subTest(failure=failure):
                self.sim.failures = {failure}
                self.sim.events.clear()
                res = self.upgrade()
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["recovery"], "no_service_changed")
                self.assertFalse(any(x[0] in ("start", "stop") for x in self.sim.events))
                self.assertFalse((self.l.state / "maintenance.request").exists())
                self.assertEqual(self.sim.services, {"core": OLD, "node": OLD})
                self.assert_preserved()

    def test_failed_core_never_touches_node_and_safe_rollback_is_verified(self):
        self.sim.failures = {"bad-core"}
        res = self.upgrade()
        self.assertEqual(res.get("recovery"), "previous_code_verified", res)
        self.assertEqual(self.sim.services, {"core": OLD, "node": OLD})
        self.assertFalse(any(e[:2] in (("start","node"), ("stop","node")) for e in self.sim.events))
        self.assertTrue(("health", "core", OLD) in self.sim.events)
        self.assertFalse((self.l.state / "transaction.json").exists())
        self.assert_preserved()

    def test_changed_schema_blocks_auto_rollback_and_retains_gate_for_operator(self):
        self.sim.failures = {"bad-core", "schema-drift"}
        res = self.upgrade()
        self.assertFalse(res["ok"])
        self.assertEqual(res["recovery"], "manual_recovery_required")
        # A blind binary rollback against a different schema would be unsafe.
        self.assertEqual(self.l.active("core"), NEW)
        self.assertNotIn(("start", "core", OLD), self.sim.events)
        self.assertNotIn(("stop", "node"), self.sim.events)
        self.assertTrue((self.l.state / "transaction.json").is_file())
        self.assertTrue((self.l.state / "maintenance.request").is_file())
        self.assert_preserved()

    def test_missing_fresh_heartbeat_never_reports_success(self):
        self.sim.failures = {"bad-heartbeat"}
        outcome = self.upgrade("node")
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["recovery"], "previous_code_verified")
        self.assertEqual(self.sim.services, {"core": OLD, "node": OLD})
        self.assertNotIn(("stop", "core"), self.sim.events)
        self.assert_preserved()


@unittest.skipUnless(os.name == "posix", "Foreground controlling-terminal semantics")
class HumanConfirmation(unittest.TestCase):
    def exercise(self, reply):
        import pty
        phrase = "upgrade core " + NEW
        plan = {"op": "upgrade", "target":"core", "resolved": NEW, "before":{"core":OLD},
                "after":{"core":NEW}, "changes":["core"]}
        pid, master = pty.fork()
        if not pid:
            try:
                accepted = upgrade._local_tty(plan)
                os.write(1, b"ACCEPTED\n" if accepted else b"REJECTED\n")
            finally:
                os._exit(0)
        data, answered, end = b"", False, time.monotonic() + 4
        try:
            while time.monotonic() < end:
                ready, _, _ = select.select([master], [], [], min(0.2, max(0, end - time.monotonic())))
                if not ready:
                    continue
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                data += chunk
                if not answered and phrase.encode() in data:
                    os.write(master, reply.encode() + b"\n")
                    answered = True
                if b"ACCEPTED" in data or b"REJECTED" in data:
                    break
        finally:
            os.close(master)
            if os.waitpid(pid, os.WNOHANG)[0] == 0:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.waitpid(pid, 0)
        self.assertTrue(answered, "confirmation did not work on a real foreground pseudo-terminal")
        return data

    def test_exact_phrase_works_and_yes_does_not(self):
        self.assertIn(b"ACCEPTED", self.exercise("upgrade core " + NEW))
        self.assertIn(b"REJECTED", self.exercise("yes"))


if __name__ == "__main__":
    unittest.main()
