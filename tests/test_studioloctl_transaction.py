"""Real split release files/pointers, fsynced journal, SQLite stores; fake launchd + PG here.

The independent PG acceptance restores a real full archive; this test never connects to any service.
"""
from contextlib import closing
import json
from pathlib import Path
import plistlib
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ops.studioloctl import upgrade
from ops.studioloctl.managed import Block, LABEL, Layout, NODE_FILES, PART, atomic, digest_release, read_json


OLD, NEW = "a" * 40, "b" * 40
NODE = "b0000000-1111-4222-8333-555555555555"


class Database:
    def __init__(self, f):
        self.f, self.fp, self.calls, self.one = f, "stable", [], True

    def schema(self):
        return "h1"

    def only_node(self, node):
        assert node == NODE
        return self.one

    def heartbeat(self, node):
        assert node == NODE
        return time.time()

    def schema_fingerprint(self):
        self.calls.append("fingerprint")
        return self.fp

    def verify(self, head):
        self.calls.append("restore:" + head)
        p = self.f.layout.backups / "test.dump"
        p.write_bytes(b"dummy; real db tested independently")
        p.chmod(0o600)
        return p


class Services:
    def __init__(self, f):
        self.f = f
        self.running = {p: OLD for p in PART}
        self.log, self.fail, self.busy, self.drift = [], False, False, False

    def loaded_config(self, p):
        self.log.append("loaded:" + p)

    def pid(self, p):
        return None if self.running[p] is None else 123 if p == "core" else 456

    def live(self, p, revision):
        assert self.running[p] == revision == self.f.layout.active(p)
        return self.pid(p)

    def core(self, revision):
        self.live("core", revision)
        self.log.append("health:" + revision)

    def wait_core(self, rev):
        if self.fail and rev == NEW:
            if self.drift:
                self.f.db.fp = "unexpected changed DDL"
            raise Block("core_health_timeout")
        self.core(rev)

    def fenced(self, nonce, rev, pg, after=None):
        assert read_json(self.f.layout.state / "maintenance.request")["nonce"] == nonce
        self.live("node", rev)
        if self.busy:
            raise Block("node_busy_or_quiescence_unverified")
        self.log.append(("freshbeat:" if after else "gate:") + rev)

    def bootout(self, p):
        assert self.f.layout.active(p) == self.running[p]
        assert (self.f.layout.state / "maintenance.request").exists()
        self.running[p] = None
        self.log.append("stop:" + p)

    def bootstrap(self, p):
        assert self.running[p] is None
        self.running[p] = self.f.layout.active(p)
        self.log.append("start:" + p)


class Transaction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        root = self.home / ".studiolo-core/ctl"
        for p in ("", "releases", "current", "state", "backups", "runtimes"):
            (root / p).mkdir(exist_ok=True, mode=0o700, parents=True)
        profile = {"format": 1, "node_id": NODE, "tags":{"v1.0.1":NEW}, "releases":{},
                   "postgres":{"bin_dir":"/opt/homebrew/opt/postgresql@16/bin","port":5432,
                               "database":"studiolo","user":"backup","use_passfile":False}}
        for revision in (OLD, NEW):
            d = root / "releases" / revision
            for file, content in {
                "backend/alembic.ini":"[alembic]\n", "backend/requirements.txt":"same",
                "backend/migrations/versions/h1.py":"revision='h1'\ndown_revision=None\n",
                "backend/app/main.py":revision, "agent-node/requirements.txt":"same",
                "agent-node/agent_node/maintenance.py":"guard", "agent-node/agent_node/foo.py":revision,
            }.items():
                path = d / file
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            profile["releases"][revision] = {"tree_sha256":digest_release(d),"schema_head":"h1",
                                             "core_version":"1.0.0" if revision == OLD else "1.0.1"}
        atomic(root / "profile.json", profile)
        cfg = self.home / ".studiolo-core/node-config.json"
        cfg.write_text('{"coreUrl":"http://127.0.0.1:8000"}')
        cfg.chmod(0o600)
        for component in PART:
            (root / "current" / component).symlink_to(root / "releases" / OLD)
            exe = root / "runtimes" / component / "bin/python"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"fixture interpreter (not executed)")
            exe.chmod(0o700)
            args = [str(exe), "-m"]
            env = {"PYTHONDONTWRITEBYTECODE":"1"}
            if component == "core":
                args += ["uvicorn","app.main:app","--host","127.0.0.1","--port","8000","--no-access-log"]
                env.update(STUDIOLO_MODE="core",DATABASE_URL="postgresql+psycopg://app@127.0.0.1/studiolo",
                           STUDIOLO_DATA_DIR=str(self.home / ".studiolo-core/data"))
            else:
                args += ["agent_node","--config",str(cfg)]
                env["STUDIOLO_CTL_STATE_DIR"] = str(root / "state")
            p = self.home / "Library/LaunchAgents" / (LABEL[component]+".plist")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(plistlib.dumps({"Label":LABEL[component],"RunAtLoad":True,"KeepAlive":True,
                        "ProgramArguments":args, "EnvironmentVariables":env,
                        "WorkingDirectory":str(root / "current" / component / PART[component])}))
            p.chmod(0o600)
        self.store = self.home / NODE_FILES[0]
        self.store.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.store)) as db, db:
            db.executescript("CREATE TABLE item(value TEXT); INSERT INTO item VALUES ('user data');")
        self.layout = Layout(self.home)
        self.db, self.jobs = Database(self), Services(self)

    def apply(self, target, yes=True, ref="v1.0.1", op="upgrade"):
        return upgrade.execute(self.layout, self.jobs, self.db, op, target, ref, lambda plan: yes)

    def test_both_forward_then_individual_rollback_preserving_data_and_roles(self):
        r = self.apply("both")
        self.assertTrue(r["ok"],r)
        self.assertEqual(self.jobs.running, {"core":NEW,"node":NEW})
        self.assertEqual(self.jobs.log.count("stop:core"),1)
        events = self.jobs.log
        self.assertLess(events.index("start:core"), events.index("health:"+NEW))
        self.assertLess(events.index("health:"+NEW), events.index("stop:node"))
        self.assertLess(events.index("freshbeat:"+OLD),events.index("stop:node"))
        self.assertEqual(self.db.calls.count("restore:h1"), 1)
        backup = self.layout.backups / r["backup"]["node_backup"] / self.store.name
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT * FROM item").fetchall(),[("user data",)])
        self.assertEqual(backup.stat().st_mode & 0o777,0o600)
        self.assertFalse((self.layout.state / "maintenance.request").exists())
        self.assertTrue(self.apply("node",op="rollback",ref=None)["ok"])
        self.assertEqual(self.jobs.running, {"core":NEW,"node":OLD})
        self.assertEqual(self.db.calls.count("restore:h1"),1)
        self.assertTrue(self.apply("core",op="rollback",ref=None)["ok"])
        self.assertEqual(self.jobs.running, {"core":OLD,"node":OLD})
        self.assertEqual(read_json(self.layout.state / "history.json"),{})
        with closing(sqlite3.connect(self.store)) as db:
            self.assertEqual(db.execute("SELECT * FROM item").fetchall(),[("user data",)])

    def test_node_does_not_restart_or_dump_core(self):
        self.assertTrue(self.apply("node")["ok"])
        self.assertEqual(self.db.calls,[])
        self.assertEqual([x for x in self.jobs.log if x.startswith("stop:")],["stop:node"])

    def test_busy_preflight_releases_own_fence(self):
        self.jobs.busy = True
        r = self.apply("both")
        self.assertEqual(r["recovery"],"no_service_changed")
        self.assertNotIn("stop:core",self.jobs.log)
        self.assertFalse((self.layout.state / "maintenance.request").exists())

    def test_health_failure_restores_only_core_before_advancing_node(self):
        self.jobs.fail = True
        r = self.apply("both")
        self.assertEqual(r["recovery"],"previous_code_verified",r)
        self.assertEqual(self.jobs.running,{"core":OLD,"node":OLD})
        self.assertNotIn("stop:node",self.jobs.log)
        self.assertFalse((self.layout.state / "transaction.json").exists())

    def test_changed_schema_never_automatically_reverted(self):
        self.jobs.fail, self.jobs.drift = True, True
        r = self.apply("both")
        self.assertEqual(r["recovery"],"manual_recovery_required",r)
        self.assertEqual(self.jobs.running, {"core":NEW,"node":OLD})
        self.assertTrue((self.layout.state/"maintenance.request").exists())
        with self.assertRaisesRegex(Block,"pending"):
            self.apply("both")

    def test_action_does_not_read_secrets_or_write_without_confirmation(self):
        before = list(self.layout.state.iterdir())
        with patch.object(self.layout, "config_stamps", side_effect=AssertionError("opened secret")):
            with self.assertRaisesRegex(Block,"confirmation"):
                self.apply("core",yes=False)
            with patch.object(upgrade, "_layout", return_value=self.layout):
                self.assertTrue(upgrade.preflight("core",NEW)["ok"])
        self.assertEqual(list(self.layout.state.iterdir()),before)
        self.assertEqual(self.db.calls,[])

    def test_refuses_tamper_unknown_ref_other_nodes_and_schema_changes(self):
        with self.assertRaisesRegex(Block,"pinned"):
            self.apply("core",ref="main")
        self.db.one=False
        with self.assertRaisesRegex(Block,"other_or_unverified_nodes"):
            self.apply("core")
        self.db.one=True
        (self.layout.path(NEW)/"backend/app/main.py").write_text("modified")
        with self.assertRaisesRegex(Block,"digest"):
            self.apply("core")
        v = self.layout.path(NEW)/"backend/migrations/versions/h2.py"
        v.write_text("revision='h2'\ndown_revision='h1'\n")
        self.layout.pins[NEW].update(tree_sha256=digest_release(self.layout.path(NEW)),schema_head="h2")
        atomic(self.layout.profile_path,self.layout.profile)
        self.layout = Layout(self.home)
        with self.assertRaisesRegex(Block,"schema_change_requires_rehearsal"):
            self.apply("core")
        self.assertFalse((self.layout.state/"maintenance.request").exists())
        self.assertNotIn("stop:core",self.jobs.log)

    def test_verified_rollback_refuses_later_ddl_before_restarting(self):
        self.assertTrue(self.apply("core")["ok"])
        self.db.fp = "new ddl"
        r = self.apply("core",op="rollback",ref=None)
        self.assertEqual(r["recovery"],"no_service_changed",r)
        self.assertEqual(r["error"],"rollback_schema_evidence_changed")
        self.assertEqual(self.jobs.running,{"core":NEW,"node":OLD})

    def test_tag_swap_is_not_authorized_as_original_plan(self):
        def swap(plan):
            changed = read_json(self.layout.profile_path)
            changed["tags"]["v1.0.1"] = OLD
            atomic(self.layout.profile_path,changed)
            return True
        with self.assertRaisesRegex(Block,"confirmed_plan_changed"):
            upgrade.execute(self.layout,self.jobs,self.db,"upgrade","core","v1.0.1",swap)
        self.assertNotIn("stop:core",self.jobs.log)


if __name__ == "__main__":
    unittest.main()
