"""Read-only CLI, host attribution and native projection tests; no real services needed."""
import contextlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "ops"))
from studioloctl import cli, host

A, B = "a" * 40, "b" * 40


class Fixture:
    platform = "darwin"
    def __init__(self, home, managed=False):
        self.home = home
        self.managed = managed
        self.specs, self.jobs, self.cwd = {}, {}, {}
        self.calls = []
        self.version = "0.9.22"
        self.seen = datetime.now(timezone.utc).isoformat()
        self.connected = True
        self.plan = None
        for i, component in enumerate(("core", "node")):
            pid, label, name = i + 123, host.LABEL[component], host.SUBDIR[component]
            if managed:
                base = home / ".studiolo-core/ctl"
                root = base / "releases" / A
                (base / "current").mkdir(parents=True, exist_ok=True)
                (base / "current" / component).symlink_to(root, target_is_directory=True)
                work = base / "current" / component / name
                python = base / "runtimes" / component / "bin/python"
            else:
                root = home / "Studiolo"
                work = root / name
                python = work / ".venv/bin/python"
            (root / name).mkdir(parents=True)
            path = home / "Library/LaunchAgents" / (label + ".plist")
            args = ([str(python), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000",
                     "--no-access-log"] if component == "core" else
                    [str(python), "-m", "agent_node", "--config", str(home / ".studiolo-core/node-config.json")])
            self.specs[component] = {"Label": label, "WorkingDirectory": str(work), "ProgramArguments": args,
                                     "mode": "core", "Program": None}
            self.jobs[label] = {"path": str(path), "state": "running", "pid": str(pid)}
            self.cwd[pid] = root / name

    def job(self, label):
        return self.jobs[label]
    def plist(self, _path, component):
        return self.specs[component]
    def process_cwd(self, pid):
        return self.cwd[pid]
    def listener(self, pid, ip, port):
        self.calls.append("listener")
        return (pid, ip, port) == (123, "127.0.0.1", 8000)
    def health(self, ip, port):
        self.calls.append("http")
        return {"version": self.version}
    def checkout_revision(self, _dir):
        self.calls.append("legacy_git")
        return B
    def managed_revision(self, _component):
        self.calls.append("pin")
        return A
    def db_observation(self):
        self.calls.append("db")
        return {"revision": "0038_dev_ticket_labels", "node_last_seen": self.seen, "node_connected":self.connected}
    def preflight(self, target, to):
        self.calls.append("static_plan")
        return self.plan if self.plan is not None else {
            "ok":True, "target":target, "requested_revision":to, "resolved_revision":B,
            "current":{"core":A, "node":A}, "blockers":[],
            "changes":["core","node"] if target=="both" else [target], "remaining_checks":list(host.REMAINING)}


class TestObservations(unittest.TestCase):
    def fixture(self, managed=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Fixture(Path(temp.name).resolve(), managed)

    def test_legacy_node_status_not_version_or_connectivity(self):
        f = self.fixture()
        s = host.component_status("node", probes=f)
        self.assertTrue(s["ok"])
        self.assertEqual(s["checkout_revision"], B)
        self.assertIsNone(s["runtime_revision"])
        self.assertIsNone(s["runtime_version"])
        self.assertEqual(s["heartbeat"], "unknown")
        self.assertNotIn("db", f.calls)
        self.assertFalse(host.component_version("node", probes=f)["ok"])

    def test_legacy_core_version_from_actual_http_not_source(self):
        f = self.fixture()
        r = host.component_version("core", probes=f)
        self.assertEqual(r["runtime_version"], "0.9.22")
        self.assertIsNone(r["runtime_revision"])
        self.assertEqual(r["version_source"], "loopback_http")
        self.assertNotIn("db", f.calls)

    def test_legacy_is_not_auto_adopted(self):
        f = self.fixture()
        plan = host.upgrade_plan("both", B, probes=f)
        self.assertIn("legacy_layout_not_managed", plan["blockers"])
        self.assertNotIn("static_plan", f.calls)

    def test_core_listener_must_belong_to_named_pid(self):
        f = self.fixture()
        f.listener = lambda *_: False
        r = host.component_status("core", probes=f)
        self.assertEqual(r["blockers"], ["loopback_listener_unverified"])
        self.assertNotIn("http", f.calls)
        self.assertIsNone(r["runtime_version"])

    def test_restart_between_probes_invalidates_evidence(self):
        f = self.fixture()
        job = f.job(host.LABEL["core"])
        f.job = mock.Mock(side_effect=[job, {**job, "pid":"127"}])
        r = host.component_status("core", probes=f)
        self.assertIn("service_changed_during_probe", r["blockers"])
        self.assertIsNone(r["runtime_version"])
        self.assertIsNone(r["pid"])

    def test_mismatched_workdir_label_and_stopped_fail(self):
        for expected, setup in (
            ("process_directory_mismatch", lambda f: f.cwd.update({124:f.home})),
            ("launch_profile_mismatch", lambda f: f.jobs[host.LABEL["node"]].update(path="/tmp/rogue")),
            ("service_stopped", lambda f: f.jobs[host.LABEL["node"]].update(state="not running")),
            ("unrecognized_launch_profile", lambda f: f.specs["node"].update(Label="not.the.job")),
        ):
            f = self.fixture()
            setup(f)
            with self.subTest(code=expected):
                self.assertIn(expected, host.component_status("node",probes=f)["blockers"])

    def test_no_remote_host_or_non_template_invocation(self):
        variants = (["--host","127.0.0.1","--host","remote.test","--port","8000"],
                    ["--host","0.0.0.0","--port","8000"], ["--host","127.0.0.1","--port","65536"],
                    ["--host","127.0.0.1","--port","8000","--app-dir","/elsewhere"])
        for extra in variants:
            f = self.fixture()
            f.specs["core"]["ProgramArguments"][4:] = extra
            with self.subTest(extra=extra):
                self.assertIn("unrecognized_launch_profile", host.component_status("core",probes=f)["blockers"])
                self.assertFalse(f.calls)

    def test_link_outside_legacy_root_does_not_query_git(self):
        f = self.fixture()
        work = f.home/"Studiolo/backend"
        work.rmdir()
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        work.symlink_to(outside.name, target_is_directory=True)
        r = host.component_status("core",probes=f)
        self.assertFalse(r["ok"])
        self.assertNotIn("legacy_git", f.calls)

    def test_managed_pin_cwd_and_post_check_prove_revision_only(self):
        f = self.fixture(True)
        r = host.component_version("node", probes=f)
        self.assertTrue(r["ok"])
        self.assertEqual(r["runtime_revision"], A)
        self.assertIsNone(r["runtime_version"])
        self.assertEqual(r["version_source"],"managed_process")
        self.assertNotIn("legacy_git", f.calls)
        f.managed_revision = lambda _: B
        self.assertFalse(host.component_status("node", probes=f)["ok"])

    def test_heartbeat_stale_or_invalid_not_ok_in_doctor(self):
        for stamp, connected, expected in ((datetime.now(timezone.utc).isoformat(),False,"stale"),
             ((datetime.now(timezone.utc)-timedelta(seconds=180)).isoformat(),True,"stale"),
             (None,True,"unknown"),((datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),True,"unknown"),
             ("not a date",True,"unknown"),("2020-01-01",True,"unknown")):
            f = self.fixture(True)
            f.seen, f.connected = stamp, connected
            r = host.doctor(probes=f)
            with self.subTest(stamp=stamp):
                self.assertFalse(r["ok"])
                self.assertEqual(r["components"]["node"]["heartbeat"],expected)

    def test_missing_observer_blocks_but_retains_static_plan(self):
        f = self.fixture(True)
        f.db_observation = lambda: None
        r = host.upgrade_plan("both","v0.9.23",probes=f)
        self.assertFalse(r["ok"])
        self.assertEqual(r["resolved_revision"],B)
        self.assertIn("database_revision_unavailable",r["blockers"])
        self.assertIn("node_heartbeat_unknown", r["blockers"])

    def test_checked_plan_matches_pins_changes_and_outstanding_gates(self):
        f = self.fixture(True)
        for target, changes in (("both",["core","node"]),("core",["core"]),("node",["node"])):
            r=host.upgrade_plan(target,"v0.9.23",probes=f)
            self.assertTrue(r["ok"], r)
            self.assertTrue(r["dry_run"])
            self.assertEqual(r["changes"], changes)
            self.assertEqual(r["remaining_checks"], list(host.REMAINING))
        f.plan = {"ok":True,"target":"both","requested_revision":B,"current":{"core":A},
                  "resolved_revision":"c"*40,"blockers":[],"changes":["node"],"remaining_checks":[]}
        self.assertIn("plan_evidence_incomplete",host.upgrade_plan("both",B,probes=f)["blockers"])

    def test_invalid_refs_never_reach_probes(self):
        f=self.fixture(True)
        for ref in ("main", "HEAD~1","v01.2.3","A"*40,"file:///tmp/a","--help","0.9.22","abc"):
            r=host.upgrade_plan("both",ref,probes=f)
            self.assertFalse(r["ok"])
            self.assertIsNone(r["requested_revision"])
        self.assertFalse(f.calls)

    def test_core_only_plan_still_checks_the_node_it_must_drain(self):
        f=self.fixture(True)
        f.connected=False
        r=host.upgrade_plan("core",B,probes=f)
        self.assertFalse(r["ok"])
        self.assertIn("node_heartbeat_stale",r["blockers"])
        self.assertEqual(list(r["components"]),["core","node"])
        self.assertEqual(r["changes"],["core"])

    def test_noop_and_manual_recovery_print_the_actual_outcome(self):
        noop={"operation":"apply_upgrade","ok":True,"result":"already_current_on_disk","runtime_verified":False}
        manual={"operation":"apply_upgrade","ok":False,"error":"backup_invalid","recovery":"manual_recovery_required"}
        for result, text in ((noop,"未验证运行版本"),(manual,"transaction.json")):
            out=io.StringIO()
            with contextlib.redirect_stdout(out):
                cli._write(result,False)
            self.assertIn(text,out.getvalue())
            self.assertNotIn("操作完成",out.getvalue())

    def test_untrusted_fields_never_echo_in_status_or_plan(self):
        f=self.fixture(True)
        marker="sn_live_should_never_escape"
        f.version=marker
        f.db_observation=lambda: {"revision":marker, "node_last_seen":marker}
        f.plan={"ok":False,"target":"core","requested_revision":B,"current":{ "core":marker},
                "resolved_revision":marker,"blockers":[marker]}
        r=host.upgrade_plan("core",B,probes=f)
        self.assertNotIn(marker,json.dumps(r))
        self.assertIn("managed_preflight_blocked",r["blockers"])

    def test_cli_fresh_version_and_read_routing_no_mutating_call(self):
        f=self.fixture(True)
        with mock.patch.object(host,"NativeProbes",return_value=f), \
             mock.patch("studioloctl.upgrade.apply_upgrade",side_effect=AssertionError("mutation")), \
             mock.patch("studioloctl.upgrade.apply_rollback",side_effect=AssertionError("mutation")):
            for args, op in ((["--json","--version"],"ctl_version"),
                             (["--json","status"],"deployment_status"),(["doctor","--json"],"deployment_doctor"),
                             (["node","version","--json"],"node_version"),
                             (["--json","upgrade","--target","both","--to",B,"--dry-run"],"upgrade_plan")):
                out=io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli.main(args),0)
                self.assertEqual(json.loads(out.getvalue())["operation"],op)


class TestNativeSurface(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name).resolve()
        self.native=host.NativeProbes()
        self.native.home=self.home
        self.label=host.LABEL["core"]
        self.path=self.home/"Library"/"LaunchAgents"/(self.label+".plist")
        self.path.parent.mkdir(parents=True)
        self.path.write_text("private credential data must never reach stdout")
        self.path.chmod(0o600)

    def test_link_fifo_writable_or_hardlink_not_a_trusted_plist(self):
        self.assertIsNotNone(host._private_launch_file(self.path,self.home))
        self.path.chmod(0o666)
        self.assertIsNone(host._private_launch_file(self.path,self.home))
        self.path.chmod(0o600)
        self.path.rename(self.home/"source")
        self.path.symlink_to(self.home/"source")
        self.assertIsNone(host._private_launch_file(self.path,self.home))
        self.path.unlink()
        os.link(self.home/"source", self.path)
        self.assertIsNone(host._private_launch_file(self.path,self.home))
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertIsNone(host._private_launch_file(self.path,self.home))

    def test_plutil_requests_only_safe_fields(self):
        f=Fixture(self.home)
        spec=f.specs["core"]
        data={"Label":self.label,"WorkingDirectory":spec["WorkingDirectory"],
              "ProgramArguments":json.dumps(spec["ProgramArguments"]),
              "EnvironmentVariables.STUDIOLO_MODE":"core","Program":None}
        keys=[]
        def capture(args,**_kwargs):
            self.assertEqual(args[0],"/usr/bin/plutil")
            keys.append(args[2])
            return data[args[2]]
        self.native._capture=capture
        result=self.native.plist(self.path,"core")
        self.assertEqual(set(keys),set(data))
        self.assertEqual(result["ProgramArguments"],spec["ProgramArguments"])
        self.assertEqual(self.native._expected[self.label],spec["ProgramArguments"])

    def test_launchd_awk_does_not_disclose_env_or_accept_stale_config(self):
        args=[str(self.home/"with spaces/python"),"-m","uvicorn","app.main:app"]
        self.native._expected[self.label]=args
        prog=(f"gui/501/{self.label} = {{\n\tpath = {self.path}\n\tstate = running\n\tprogram = {args[0]}\n"
              "\targuments = {\n"+"".join("\t\t"+arg+"\n" for arg in args)+"\t}\n"
              "\tenvironment = {\n\t\tJWT_SECRET => sn_live_never_print\n\t}\n\tpid = 123\n}\n")
        fixture=self.home/"printed.txt"
        real_popen=subprocess.Popen
        def fake_popen(argv,*a,**kw):
            if argv[0]=="/bin/launchctl":
                return real_popen(["/bin/cat",str(fixture)],*a,**kw)
            return real_popen(argv,*a,**kw)
        with mock.patch.object(subprocess,"Popen",side_effect=fake_popen):
            fixture.write_text(prog)
            observed=self.native.job(self.label)
            self.assertEqual(observed["pid"],"123")
            self.assertNotIn("sn_live",repr(observed))
            fixture.write_text(prog.replace("\t\tuvicorn","\t\tunrelated"))
            self.assertIsNone(self.native.job(self.label))

    def test_git_head_only_never_executes_or_follows_refs_to_private_files(self):
        root=self.home/"Studiolo"
        for name in ("backend/app/main.py","agent-node/agent_node/__main__.py",".git/refs/heads/main"):
            file=root/name
            file.parent.mkdir(parents=True)
            file.touch()
        git=root/".git"; ref=git/"refs/heads/main"; head=git/"HEAD"; work=root/"backend"
        (git/"config").write_text("[include]\n path = /not/a/real/credential\n")
        self.native._capture=lambda *args,**kwargs: self.fail("must not invoke Git")
        head.write_text("ref: refs/heads/main\n"); ref.write_text(B+"\n")
        self.assertEqual(self.native.checkout_revision(work),B)
        ref.unlink(); (git/"packed-refs").write_text(f"{A} refs/heads/main\n")
        self.assertEqual(self.native.checkout_revision(work),A)
        secret=self.home/"unrelated"; secret.write_text(B)
        ref.symlink_to(secret)
        self.assertIsNone(self.native.checkout_revision(work))
        head.write_text(A+"\n")
        self.assertEqual(self.native.checkout_revision(work),A)
        head.write_text("ref: ../../unrelated\n")
        self.assertIsNone(self.native.checkout_revision(work))

    def test_exact_tcp_connection_owner_not_just_shared_port(self):
        n=self.native
        n._capture=lambda *a,**kw:"p123\nf10\nn127.0.0.1:8000->127.0.0.1:56101\n"
        self.assertTrue(n._accepted(123, "127.0.0.1",8000,56101))
        self.assertFalse(n._accepted(124, "127.0.0.1",8000,56101))
        self.assertFalse(n._accepted(123, "127.0.0.1",8000,56102))

    def test_loopback_http_bounded_without_proxy_or_redirects(self):
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(self.path)
                self.send_response(self.server.code)
                self.send_header("Location","http://remote.invalid/secret")
                self.end_headers()
                self.wfile.write(self.server.body)
            def log_message(self,*args):
                pass
        server=HTTPServer(("127.0.0.1",0),Handler)
        server.code=200
        self.native._listeners[("127.0.0.1",server.server_port)]=os.getpid()
        self.native._accepted=lambda *_: True
        server.body=b'{"service":"studiolo","status":"ok","version":"1.2.3"}'
        t=threading.Thread(target=server.serve_forever,daemon=True)
        t.start()
        try:
            with mock.patch.dict(os.environ,{"http_proxy":"http://remote.invalid"}):
                self.assertEqual(self.native.health("127.0.0.1",server.server_port),{"version":"1.2.3"})
                server.code=302
                self.assertIsNone(self.native.health("127.0.0.1",server.server_port))
                server.code=200
                server.body=b" " * 5000
                self.assertIsNone(self.native.health("127.0.0.1",server.server_port))
                self.assertIsNone(self.native.health("remote.invalid",8000))
                self.assertEqual(calls,["/api/health"]*3)
        finally:
            server.shutdown(); server.server_close(); t.join(timeout=2)


if __name__=="__main__":
    unittest.main()
