"""Real stdio with an isolated, synthetic operator bundle; no installed service/credential."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_bridge import CORE, Failure, HERE, READER, endpoint, frame, private, service, wire


UID = os.geteuid() if os.name == "posix" else None
NAMES = {"core_status", "node_status", "deployment_doctor", "upgrade_plan"}
MARK = "DO_NOT_LEAK_OPERATOR_DATA"
CONFIG = {"ops": {"operatorUid": UID, "readOnly": True}}

# This stands in for the read-only *native sensor*, not another mutation-capable command.
# The authorized install exposes no protocol configuration for picking a module or fixture.
SENSOR = '''
import os, sys, json
CURRENT = "0" * 40
RESOLVED = "a" * 40
MARK = "DO_NOT_LEAK_OPERATOR_DATA"

def quiet():
    assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
    assert os.getcwd() == "/" and "UNSAFE_MCP_TOKEN" not in os.environ
    assert "studioloctl.upgrade" not in sys.modules
    assert not os.read(0, 1)
    os.write(1, MARK.encode())
    os.write(2, (MARK + "/Users/secret").encode())

def component_status(component):
    quiet()
    assert component in ("core", "node")
    return {"schema":1, "operation":component+"_status", "component":component, "ok":True,
            "launch_state":"running", "layout":"managed", "pid":194829,
            "version_source":"managed_process", "runtime_version":"1.0.0-rc.1",
            "runtime_revision":CURRENT, "checkout_revision":CURRENT,
            "health":"healthy" if component=="core" else "not_applicable",
            "database_revision":"0038_dev_ticket_labels" if component=="core" else None,
            "heartbeat":"fresh" if component=="node" else "not_applicable",
            "blockers":[], "warnings":[MARK], "log":MARK, "environment":{"PASSWORD":MARK}}
def doctor():
    return {"schema":1, "operation":"deployment_doctor", "ok":True, "blockers":[], "warnings":[],
            "components":{c:component_status(c) for c in ("core","node")}, "debug":MARK}
def upgrade_plan(target,to):
    cs = ("core","node") if target=="both" else (target,)
    return {"schema":1, "operation":"upgrade_plan", "ok":True, "blockers":[], "warnings":[],
            "target":target, "requested_revision":to, "resolved_revision":RESOLVED if to.startswith("v") else to,
            "current":dict.fromkeys(("core","node"),CURRENT), "components":{c:component_status(c) for c in ("core","node")},
            "changes":list(cs), "remaining_checks":["local_tty_confirmation","live_jobs_db_schema_and_configuration",
                "continuous_node_drain","verified_backup","post_restart_health_and_heartbeat"],
            "dry_run":True, "host":MARK}
'''


def fake_bundle(root):
    dest = root / "install/agent-adapters/mcp"
    dest.mkdir(parents=True)
    for py in HERE.glob("*.py"):
        shutil.copyfile(py, dest / py.name)
    pkg = root / "install/ops/studioloctl"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "host.py").write_text(SENSOR, encoding="utf-8")
    return dest / "studiolo_mcp.py", pkg / "host.py"


def call(ident, name, args=None):
    return frame(ident, "tools/call", {"name": name, "arguments": {} if args is None else args})


class OpsConfig(unittest.TestCase):
    def test_opt_in_is_positive_only_and_does_not_repurpose_business_credentials(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(READER(private(root, {"core": endpoint(CORE)})), {"core": ("http://127.0.0.1:17800", CORE)})
            self.assertEqual(READER(private(root, {"ops": {"readOnly": True, "operatorUid": 502}})), {"ops": (502,)})
            for bad in ({}, None, {"readOnly": False, "operatorUid": 501},
                        {"readOnly": True, "operatorUid": True}, {"readOnly": 1, "operatorUid": 501},
                        {"readOnly": True, "operatorUid": 0}, {"readOnly": True, "operatorUid": -1},
                        {"readOnly": True, "operatorUid": 501, "executable": "/not/a/tool"},
                        {"readOnly": True, "operatorUid": 501, "url": "http://127.0.0.1"}, endpoint(CORE)):
                with self.subTest(bad=bad), self.assertRaises(Failure):
                    READER(private(root, {"ops": bad}))

    def test_positive_success_requires_matching_evidence(self):
        ops = sys.modules["studiolo_ops"]
        missing_rows = {"schema": 1, "operation": "deployment_doctor", "ok": True, "components": {}}
        with self.assertRaises(ValueError):
            ops._project("deployment_doctor", (), missing_rows)
        with self.assertRaises(ValueError):
            ops._project("upgrade_plan", ("node", "v1.2.3"), {"schema": 1, "operation": "upgrade_plan", "ok": True,
                         "target": "core", "requested_revision": "v1.2.3", "dry_run": True})
        with self.assertRaises(ValueError):
            ops._project("core_status", (), {"schema": 1, "operation": "core_status", "component": "core",
                         "ok": True, "launch_state": "stopped"})


@unittest.skipUnless(UID, "Operator mode requires a non-root POSIX account")
class OpsWire(unittest.TestCase):
    def test_all_four_reads_with_positive_managed_evidence_and_no_raw_output(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            entry, _ = fake_bundle(root)
            cfg = private(root, CONFIG)
            with patch.dict(os.environ, {"UNSAFE_MCP_TOKEN": MARK}):
                p, frames = wire(entry, cfg, [frame(1, "initialize"), frame(2, "tools/list"),
                    call(3, "core_status"), call(4, "node_status"), call(5, "deployment_doctor"),
                    call(6, "upgrade_plan", {"target": "both", "to": "v1.0.1"}),
                    call(7, "upgrade_plan", {"target": "core", "to": "b"*40})])
            self.assertEqual(p.returncode, 0, p.stderr)
            catalog = frames[1]["result"]["tools"]
            self.assertEqual({t["name"] for t in catalog}, NAMES)
            for t in catalog:
                self.assertTrue(t["annotations"]["readOnlyHint"])
                self.assertFalse(t["inputSchema"]["additionalProperties"])
            values = [json.loads(f["result"]["content"][0]["text"]) for f in frames[2:]]
            self.assertTrue(all(v["ok"] for v in values))
            core, node, doc, both, single = values
            self.assertEqual(core["runtime_version"], "1.0.0-rc.1")
            self.assertTrue(core["database_revision_known"])
            self.assertEqual(core["warnings"], ["other_warning"])
            self.assertNotIn("pid", core)
            self.assertEqual(node["heartbeat"], "fresh")
            self.assertEqual(doc["components"], {"core": core, "node": node})
            self.assertTrue(both["dry_run"])
            self.assertEqual(both["resolved_revision"], "a"*40)
            self.assertEqual(both["changes"], ["core", "node"])
            self.assertIn("verified_backup", both["remaining_checks"])
            self.assertEqual(set(single["components"]), {"core", "node"})
            self.assertEqual(single["changes"], ["core"])
            self.assertEqual(single["resolved_revision"], "b"*40)
            for secret in (MARK, "194829", str(root), "0038_dev_ticket_labels", "/Users/secret"):
                self.assertNotIn(secret.encode(), p.stdout + p.stderr)

    def test_invalid_calls_never_reach_native_sensors(self):
        denied = [("upgrade", {}), ("rollback", {}), ("restart", {}), ("backup", {}),
                  ("node_status", {"command": "status"}), ("core_status", {"path": "x"}),
                  ("deployment_doctor", {"url": "http://127.0.0.1"}), ("upgrade_plan", {})]
        denied.extend(("upgrade_plan", {"target": "core", "to": x})
                      for x in ["HEAD", "latest", "--help", "v1.0.0\n", "../tag", "a"*39, "A"*40, {}, []])
        denied.extend(("upgrade_plan", {"target": "both", "to": "v1.2.3", flag: v})
                      for flag, v in [("dry_run", False), ("dryRun", True), ("apply", True), ("args", [])])
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            entry, native = fake_bundle(root)
            # If invalid args ever invoke even a read function, this file would appear.
            marker = root / "unexpected-call"
            native.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8")
            p, results = wire(entry, private(root, CONFIG), [frame(1, "initialize"),
                              *(call(i, name, args) for i, (name, args) in enumerate(denied, start=2))])
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(marker.exists())
            for r in results[1:]:
                self.assertTrue(r.get("result", {}).get("isError") or "error" in r)

    def test_code_trust_and_explicit_profile_revocation_are_checked_on_calls(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            script, native = fake_bundle(root)
            cfg = private(root, CONFIG)
            p = subprocess.Popen([sys.executable, "-I", "-B", str(script), str(cfg)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=root)
            def rpc(obj):
                p.stdin.write(json.dumps(obj).encode() + b"\n")
                p.stdin.flush()
                return json.loads(p.stdout.readline())
            try:
                rpc(frame(1, "initialize"))
                self.assertEqual(len(rpc(frame(2, "tools/list"))["result"]["tools"]), 4)
                native.chmod(0o666)
                self.assertTrue(rpc(call(3, "core_status"))["result"]["isError"])
                native.chmod(0o644)
                self.assertTrue(json.loads(rpc(call(4, "node_status"))["result"]["content"][0]["text"])["ok"])
                private(root, {"core": endpoint(CORE)})
                self.assertTrue(rpc(call(5, "node_status"))["result"]["isError"])
                self.assertIn("error", rpc(frame(6, "tools/list")))
            finally:
                p.stdin.close()
                try:
                    p.wait(timeout=4)
                finally:
                    if p.poll() is None:
                        p.kill()
                        p.wait()
                    p.stdout.close()
                    p.stderr.close()

    def test_unavailable_ops_does_not_hide_business_tools_or_fall_back_to_core(self):
        catalog = {"version":1, "tools":[{"name":n, "inputSchema":{"type":"object"}} for n in ("ticket_list","core_status")]}
        with TemporaryDirectory() as tmp, service(lambda entry: (200, {}, catalog)) as (url, calls):
            root = Path(tmp).resolve()
            entry, native = fake_bundle(root)
            cfg = private(root, {**CONFIG, "core": endpoint(CORE, url)})
            _, both = wire(entry, cfg, [frame(1, "initialize"), frame(2, "tools/list")])
            self.assertEqual({t["name"] for t in both[1]["result"]["tools"]}, NAMES | {"ticket_list"})
            native.chmod(0o666)
            p, frames = wire(entry, cfg, [frame(1, "initialize"), frame(2, "tools/list"), call(3, "core_status")])
            self.assertEqual([t["name"] for t in frames[1]["result"]["tools"]], ["ticket_list"])
            self.assertTrue(frames[2]["result"]["isError"])
            self.assertEqual([c[1] for c in calls], ["/api/v1/agent/dev-tools/catalog"] * 2)
            self.assertNotIn(CORE.encode(), p.stdout + p.stderr)

    def test_missing_config_or_wrong_operator_cannot_observe(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            entry, _ = fake_bundle(root)
            cfg = private(root, {"ops": {"operatorUid": UID + 1, "readOnly": True}})
            p, frames = wire(entry, cfg, [frame(1, "initialize"), frame(2, "tools/list"), call(3, "core_status")])
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("error", frames[1])
            self.assertTrue(frames[2]["result"]["isError"])
            cfg = private(root, {"core": endpoint(CORE)})
            _, frames = wire(entry, cfg, [frame(1, "initialize"), call(2, "core_status")])
            self.assertTrue(frames[1]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
