"""Independent acceptance of the public deployment CLI and the MCP stdio boundary.

Run with: python3 tests/studioloctl.integration.py -v
A freshly created, disposable PostgreSQL cluster is used when --pg-bin is supplied.
The harness never contacts an installed Core/Node, uses the user's HOME or credentials,
runs real launchctl, or installs/restarts a managed service.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import plistlib
import runpy
from unittest import mock
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts/studioloctl"
MCP = ROOT / "agent-adapters/mcp/studiolo_mcp.py"
LEGACY = ROOT / "agent-adapters/hermes/dev_tools_mcp.py"
READ_TOOLS = {"core_status", "node_status", "deployment_doctor", "upgrade_plan"}
PG_BIN = None


def clean_env(home):
    # No live credentials, package-manager variables, hooks, proxy, DSN, or launchd session.
    return {"HOME": str(home), "USERPROFILE": str(home),
            "PATH": os.pathsep.join((str(Path(sys.executable).resolve().parent), os.defpath)),
            "LC_ALL": "C", "PYTHON_DOTENV_DISABLED": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def fingerprint(root):
    """Inventory content, mode and link destination; never follow symlinks."""
    entries = {}
    for path in root.rglob("*"):
        name = path.relative_to(root).as_posix()
        st = path.lstat()
        if path.is_symlink():
            data = os.readlink(path)
        elif path.is_file():
            data = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            data = None
        entries[name] = (st.st_mode, data)
    return entries


def private(path, text):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
                   encoding="utf-8") as stream:
        stream.write(text)


def rpc_sequence(path, cfg, home, requests):
    def frame(i, method, params):
        return json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
    frames = [frame(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "deployment-acceptance", "version": "1"}})]
    frames.extend(frame(n, method, args) for n, (method, args) in enumerate(requests, start=2))
    p = subprocess.run([sys.executable, "-I", "-B", str(path), str(cfg)],
                       input=("\n".join(frames) + "\n").encode(), capture_output=True,
                       cwd=home, env=clean_env(home), timeout=max(15, len(frames) * 3), check=True)
    replies = [json.loads(line) for line in p.stdout.splitlines()]
    if [reply.get("id") for reply in replies] != list(range(1, len(frames) + 1)):
        raise AssertionError("stdio replies do not correspond to request IDs")
    return replies[1:], p.stdout + p.stderr


class PublicCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def cli(self, *args, stdin=b""):
        return subprocess.run([str(ENTRY), *args], cwd=self.home, env=clean_env(self.home),
                              input=stdin, capture_output=True, timeout=12)

    def test_version_without_install(self):
        before = fingerprint(self.home)
        proc = self.cli("--version")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout.decode(), r"\d+\.\d+\.\d+")
        self.assertEqual(fingerprint(self.home), before)

    @unittest.skipIf(platform.system() == "Darwin", "Direct real-host commands are excluded on a Mac")
    def test_cli_off_host_never_claims_an_install_or_creates_state(self):
        private(self.home / "unrelated", "untouched")
        before = fingerprint(self.home)
        for args in (("core", "status"), ("core", "version"), ("node", "status"), ("node", "version"),
                     ("doctor",), ("upgrade", "--target", "both", "--to", "v9.9.9", "--dry-run")):
            with self.subTest(args=args):
                p = self.cli("--json", *args)
                result = json.loads(p.stdout)
                self.assertIs(result["ok"], False)
                self.assertEqual(before, fingerprint(self.home))

    @unittest.skipIf(platform.system() == "Darwin", "Direct real-host commands are excluded on a Mac")
    def test_piped_confirmation_or_flag_cannot_mutate(self):
        before = fingerprint(self.home)
        for args in (("upgrade", "--target", "both", "--to", "v9.9.9"),
                     ("rollback", "--target", "core"), ("rollback", "--target", "node"),
                     ("upgrade", "--target", "core", "--to", "v9.9.9", "--yes")):
            with self.subTest(args=args):
                p = self.cli("--json", *args, stdin=b"yes\ny\nUPGRADE core v9.9.9\n")
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual(before, fingerprint(self.home))


class SimulatedMacCLI(unittest.TestCase):
    """Use the actual parser/entry point; stub *only* macOS observations.

    The cwd and Git HEAD can be unchanged paths after an in-place git pull.
    Neither a launchd PID nor that HEAD proves the commit already loaded by Python.
    """
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.apps = self.home / "Studiolo"
        self.agents = self.home / "Library/LaunchAgents"
        self.agents.mkdir(parents=True)
        self.local = self.home / ".studiolo-core"
        self.local.mkdir(mode=0o700)
        private(self.local / "node-config.json", '{"private_test_marker":"never-serialize-this-detail"}')
        self.plists = {}
        for component, dirname, label in (("core", "backend", "com.studiolo.core"),
                                          ("node", "agent-node", "com.studiolo.agent-node")):
            cwd = self.apps / dirname
            (cwd / ".venv/bin").mkdir(parents=True)
            exe = cwd / ".venv/bin/python"
            private(exe, "# fixture marker, never execute")
            exe.chmod(0o700)
            args = ([str(exe), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port",
                     "8000"] if component == "core" else
                    [str(exe), "-m", "agent_node", "--config", str(self.local / "node-config.json")])
            plist = {"Label": label, "ProgramArguments": args, "WorkingDirectory": str(cwd),
                     "EnvironmentVariables": {"STUDIOLO_MODE": "core", "JWT_SECRET": "never-serialize-this-detail"}}
            path = self.agents / (label + ".plist")
            with path.open("wb") as f:
                plistlib.dump(plist, f)
            self.plists[label] = (component, plist, path)
        sys.path.insert(0, str(ROOT / "ops"))
        self.addCleanup(sys.path.remove, str(ROOT / "ops"))

    def observe(self, *args):
        from studioloctl import host
        base = self
        class Fake:
            platform = "darwin"
            home = base.home
            calls = []
            def job(self, label):
                self.calls.append(("job", label))
                if label not in base.plists:
                    return None
                component, _, path = base.plists[label]
                return {"state": "running", "pid": 61 if component == "core" else 62, "path": str(path)}
            def plist(self, path, component):
                label = "com.studiolo.core" if component == "core" else "com.studiolo.agent-node"
                _, data, expected = base.plists[label]
                if Path(path).resolve() != expected.resolve():
                    return None
                return {k: data[k] for k in ("Label", "WorkingDirectory", "ProgramArguments")} | {
                    "mode": "core" if component == "core" else None}
            def process_cwd(self, pid):
                return base.apps / {61: "backend", 62: "agent-node"}[int(pid)]
            def listener(self, pid, host, port):
                return (int(pid), host, int(port)) == (61, "127.0.0.1", 8000)
            def health(self, host, port):
                return {"status": "ok", "service": "studiolo", "version": "0.1.2"}
            def checkout_revision(self, workdir):
                self.calls.append(("git", str(workdir)))
                return "b" * 40
            def managed_revision(self, component):
                return None
            def db_observation(self):
                return None
            def preflight(self, target, to):
                return {}
        before = fingerprint(self.home)
        stdout = io.StringIO()
        with mock.patch.object(host, "NativeProbes", Fake), mock.patch.object(sys, "argv", [str(ENTRY), *args]), \
                mock.patch("subprocess.run", side_effect=AssertionError("unexpected real command")), \
                contextlib.redirect_stdout(stdout):
            try:
                runpy.run_path(str(ENTRY), run_name="__main__")
            except SystemExit:
                pass
        self.assertEqual(before, fingerprint(self.home))
        self.assertNotIn("never-serialize-this-detail", stdout.getvalue())
        return json.loads(stdout.getvalue())

    def test_worktree_sha_is_not_a_runtime_commit(self):
        core = self.observe("--json", "core", "version")
        self.assertEqual(core["runtime_version"], "0.1.2")
        self.assertEqual(core["version_source"], "loopback_http")
        self.assertEqual(core["checkout_revision"], "b" * 40)
        self.assertIsNone(core["runtime_revision"])
        node = self.observe("--json", "node", "version")
        self.assertEqual(node["checkout_revision"], "b" * 40)
        self.assertIs(node["ok"], False)
        self.assertIsNone(node["runtime_revision"])
        self.assertIsNone(node["runtime_version"])

    def test_no_heartbeat_or_backup_evidence_cannot_pass_legacy_plan(self):
        doctor = self.observe("--json", "doctor")
        self.assertFalse(doctor["ok"])
        self.assertEqual(doctor["components"]["node"]["heartbeat"], "unknown")
        self.assertEqual(doctor["components"]["core"]["health"], "healthy")
        plan = self.observe("--json", "upgrade", "--target", "both", "--to", "v1.2.3", "--dry-run")
        self.assertFalse(plan["ok"])
        self.assertIs(plan["dry_run"], True)
        self.assertIn("legacy_layout_not_managed", plan["blockers"])
        self.assertIsNone(plan["resolved_revision"])


class PublicOpsMCP(unittest.TestCase):
    def setUp(self):
        if os.name != "posix" or os.geteuid() == 0 or platform.system() == "Darwin":
            self.skipTest("Run direct stdio tests on non-macOS as a private unprivileged uid")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.cfg = self.home / "stdio-private.json"
        private(self.cfg, json.dumps({"ops": {"readOnly": True, "operatorUid": os.geteuid()}}))

    def test_live_stdio_lists_only_four_ops_and_cannot_upgrade_or_restart(self):
        def call(name, **args):
            return ("tools/call", {"name": name, "arguments": args})
        valid = [call("core_status"), call("node_status"), call("deployment_doctor"),
                 call("upgrade_plan", target="both", to="v1.2.3"),
                 call("upgrade_plan", target="node", to="1" * 40)]
        invalid = [call("upgrade_apply", target="both", to="v1.2.3"),
                   call("restart"), call("core_restart"), call("rollback", target="core"),
                   call("upgrade_plan", target="both", to="v1.2.3", dry_run=False),
                   call("upgrade_plan", target="both", to="v1.2.3", apply=True),
                   call("upgrade_plan", target="core", to="HEAD"),
                   call("upgrade_plan", target="core", to="--yes"),
                   call("upgrade_plan", target="wrong", to="v1.2.3"),
                   call("upgrade_plan", to="v1.2.3"), call("core_status", path="/tmp/not-authorized")]
        requests = [("tools/list", {})] + valid + invalid
        before = fingerprint(self.home)
        for bridge in (MCP, LEGACY):
            with self.subTest(bridge=bridge.name):
                responses, wire = rpc_sequence(bridge, self.cfg, self.home, requests)
                tools = responses[0]["result"]["tools"]
                self.assertEqual({s["name"] for s in tools}, READ_TOOLS)
                self.assertEqual(len(tools), 4)
                for response in responses[1:1 + len(valid)]:
                    self.assertNotIn("error", response)
                    self.assertFalse(response["result"].get("isError"), response)
                    value = json.loads(response["result"]["content"][0]["text"])
                    # No real install: never turn this into a "safe to upgrade" verdict.
                    self.assertIs(value["ok"], False)
                for response in responses[1 + len(valid):]:
                    self.assertTrue("error" in response or response["result"].get("isError"), response)
                self.assertNotIn(os.fsencode(self.home), wire)
                self.assertEqual(before, fingerprint(self.home))

    def test_private_uid_is_required_not_implied_by_other_mcp_groups(self):
        for i, cfg in enumerate(({"ops": {"readOnly": True}},
                                 {"ops": {"readOnly": True, "operatorUid": os.geteuid() + 1}},
                                 {"ops": {"readOnly": False, "operatorUid": os.geteuid()}},
                                 {"ops": {"readOnly": True, "operatorUid": os.geteuid(), "cmd": "/bin/date"}})):
            with self.subTest(i=i):
                path = self.home / f"invalid-{i}.json"
                private(path, json.dumps(cfg))
                # Invalid config may be rejected at startup or ops can be unavailable,
                # but none of its tools may be advertised.
                try:
                    replies, _ = rpc_sequence(MCP, path, self.home, [("tools/list", {})])
                except subprocess.CalledProcessError:
                    continue
                self.assertFalse(READ_TOOLS.intersection(
                    t["name"] for t in replies[0].get("result", {}).get("tools", [])))


@contextmanager
def disposable_source(root, bindir):
    """Live is a private fixture; psql service variables from the caller are not inherited."""
    admin, app = "fixture_admin", "fixture"
    adminpw, apppw = secrets.token_hex(24), secrets.token_hex(24)
    env = clean_env(root)
    initpw, data = root / "init.pw", root / "source"
    private(initpw, adminpw + "\n")
    def run(tool, *argv):
        return subprocess.run([str(bindir / tool), *map(str, argv)], capture_output=True,
                              stdin=subprocess.DEVNULL, env=env, check=True, timeout=45)
    run("initdb", "--no-locale", "-E", "UTF8", "-A", "scram-sha-256",
        "-U", admin, "--pwfile", initpw, "-D", data)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    run("pg_ctl", "-D", data, "-l", root / "source.log", "-w", "-o",
        f"-h 127.0.0.1 -p {port} -c unix_socket_directories=''", "start")
    try:
        passwd = root / "source.pgpass"
        private(passwd, f"127.0.0.1:{port}:*:{admin}:{adminpw}\n127.0.0.1:{port}:*:{app}:{apppw}\n")
        admin_cfg = {"PGHOST":"127.0.0.1", "PGPORT":str(port), "PGUSER":admin,
                     "PGDATABASE":"postgres", "PGPASSFILE":str(passwd)}
        cfg = {**admin_cfg, "PGUSER":app, "PGDATABASE":"studiolo_fixture"}
        def query(config, sql):
            proc = subprocess.run([str(bindir / "psql"), "-X", "-v", "ON_ERROR_STOP=1", "-At", "-w"],
                                  input=sql, capture_output=True, text=True, env=env | config, timeout=20)
            if proc.returncode:
                # Don't echo SQL that may contain fixture credentials.
                raise RuntimeError("fixture psql failed (exit " + str(proc.returncode) + ")")
            return proc.stdout.strip()
        query(admin_cfg, f"CREATE ROLE {app} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '{apppw}'")
        query(admin_cfg, f"CREATE DATABASE studiolo_fixture OWNER {app}")
        query(cfg, """CREATE TABLE public.alembic_version (version_num text PRIMARY KEY);
                      INSERT INTO public.alembic_version VALUES ('4242abcd0001');
                      CREATE TABLE public.backup_sentinel (value text PRIMARY KEY);
                      INSERT INTO public.backup_sentinel VALUES ('survives-restore');""")
        yield cfg, admin_cfg, query
    finally:
        run("pg_ctl", "-D", data, "-m", "immediate", "-w", "stop")


class PostgreSQLBackup(unittest.TestCase):
    def setUp(self):
        if not PG_BIN:
            self.skipTest("Use --pg-bin to verify a real dump, restore and RLS rejection")
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("initdb must run as an unprivileged account")
        for binary in ("initdb", "pg_ctl", "pg_dump", "pg_restore", "psql", "postgres"):
            self.assertTrue((PG_BIN / binary).is_file(), binary)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.backups = self.root / "backups"
        self.backups.mkdir(mode=0o700)
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from ops.studioloctl.pg import Backup
        self.Backup = Backup

    def test_verified_backup_is_reusable_and_preserves_rows_and_owner(self):
        with disposable_source(self.root, PG_BIN) as (cfg, admin, query):
            backup = self.Backup(PG_BIN, cfg, self.backups)
            current = backup.schema()
            self.assertEqual(current, "4242abcd0001")
            initial = backup.schema_fingerprint()
            # Debug proof comparisons only for this generated fixture, never production dumps.
            from ops.studioloctl import pg
            captured = []
            def record_schema(blob):
                import re
                captured.append(re.sub(rb"(\\\\(?:un)?restrict )[A-Za-z0-9]+", rb"\\1[fixture]", blob))
                return canonical_schema(blob)
            canonical_schema = pg._canonical_schema
            try:
                with mock.patch.object(pg, "_canonical_schema", side_effect=record_schema):
                    archive = backup.verify(current)
            except pg.PgError:
                if len(captured) >= 3:
                    import difflib
                    for i in range(1, len(captured)):
                        diff = difflib.unified_diff(
                            captured[i-1].decode().splitlines(), captured[i].decode().splitlines(),
                            f"fixture schema {i-1}", f"fixture schema {i}", n=2)
                        print("\\n".join(list(diff)[:60]), flush=True)
                raise
            self.assertIsInstance(archive, Path)
            self.assertTrue(archive.is_file() and not archive.is_symlink())
            self.assertEqual(archive.parent.resolve(), self.backups.resolve())
            self.assertEqual(archive.stat().st_mode & 0o077, 0)
            with archive.open("rb") as stream:
                self.assertEqual(stream.read(5), b"PGDMP")
            # Independently consume the exact exported archive with the native utility. This is a
            # second disposable DB in *this fixture's* new cluster, not the source database.
            query(admin, "CREATE DATABASE restore_acceptance")
            restore = admin | {"PGDATABASE": "restore_acceptance"}
            proc = subprocess.run([str(PG_BIN / "pg_restore"), "-w", "--exit-on-error",
                                   "-d", "restore_acceptance", str(archive)],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=45,
                                  env=clean_env(self.root) | restore)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            sentinel = "SELECT value FROM public.backup_sentinel"
            owner = "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='public.backup_sentinel'::regclass"
            self.assertEqual(query(restore, sentinel), "survives-restore")
            self.assertEqual(query(restore, owner), query(cfg, owner))
            self.assertEqual(query(restore, "SELECT version_num FROM alembic_version"), current)
            self.assertEqual(query(cfg, sentinel), "survives-restore")
            self.assertEqual(backup.schema_fingerprint(), initial)

    def test_bad_head_and_failed_forced_rls_never_become_a_successful_backup(self):
        from ops.studioloctl.pg import PgError
        with disposable_source(self.root, PG_BIN) as (cfg, _admin, query):
            backup = self.Backup(PG_BIN, cfg, self.backups)
            with self.assertRaises(PgError):
                backup.verify("4242abcd9999")
            self.assertFalse(list(self.backups.glob("*.dump")))
            # FORCE is essential: a table's normally unprivileged owner otherwise bypasses RLS.
            query(cfg, """ALTER TABLE backup_sentinel ENABLE ROW LEVEL SECURITY;
                          ALTER TABLE backup_sentinel FORCE ROW LEVEL SECURITY;
                          CREATE POLICY choose_visible ON backup_sentinel USING (false)""")
            with self.assertRaises(PgError):
                backup.verify("4242abcd0001")
            self.assertFalse(list(self.backups.glob("*.dump")))
            self.assertEqual(query(cfg, "SELECT version_num FROM alembic_version"), "4242abcd0001")


if __name__ == "__main__":
    opts = argparse.ArgumentParser(add_help=False)
    opts.add_argument("--pg-bin", type=Path)
    args, remaining = opts.parse_known_args()
    PG_BIN = args.pg_bin.resolve() if args.pg_bin is not None else None
    unittest.main(argv=[sys.argv[0], *remaining])
