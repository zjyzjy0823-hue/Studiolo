"""PostgreSQL evidence tests. No existing server, credentials or HOME are used.

python3 -B tests/studioloctl-pg.integration.py --pg-bin "$(pg_config --bindir)" -v
Add --app-schema with backend/requirements-postgres.txt to verify the real migrations.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ops.studioloctl.pg import Backup, PgError, _canonical_schema  # noqa: E402

BINDIR = None
APP_SCHEMA = False


def private(path, contents):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as f:
        f.write(contents)


@contextmanager
def source_cluster(temp):
    """Fixture's own source on a fresh port, separate from the verifier's scratch cluster."""
    data, passwd, passfile = temp/"source-data", temp/"initpw", temp/"fixture.pgpass"
    pw = secrets.token_urlsafe(32)
    private(passwd, pw+"\n")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    private(passfile, "".join(f"127.0.0.1:{port}:*:{who}:{pw}\n" for who in ("proof_admin","app_owner","safe_observer")))
    env = {"PATH":os.defpath, "LC_ALL":"C", "HOME":str(temp), "PGPASSFILE":str(passfile),
           "PGHOST":"127.0.0.1", "PGPORT":port, "PGUSER":"proof_admin", "PGDATABASE":"postgres"}
    def run(p, *args, query=None, cfg=None, checked=True):
        got = subprocess.run([str(BINDIR/p),*map(str,args)], env={**env, **(cfg or {})},
                             input=query.encode() if query is not None else b"", capture_output=True,
                             cwd=temp, timeout=50)
        if checked and got.returncode:
            raise RuntimeError("test fixture command failed: "+p)  # No statements, path or credentials.
        return got
    def sql(q, cfg=None, check=True):
        return run("psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-f", "-", query=q,
                   cfg=cfg, checked=check)
    run("initdb", "-D", data, "-U", "proof_admin", "--pwfile", passwd, "-A", "scram-sha-256",
        "--encoding=UTF8", "--no-locale")
    proc = subprocess.Popen([str(BINDIR/"postgres"),"-D",str(data),"-h","127.0.0.1","-p",port,
                             "-c","unix_socket_directories="], env=env, cwd=temp, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if sql("SELECT 1;", check=False).returncode == 0:
                break
            if proc.poll() is not None:
                raise RuntimeError("isolated test source exited")
            time.sleep(.05)
        else:
            raise RuntimeError("isolated test source did not start")
        sql("CREATE ROLE app_owner LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '" + pw + "';"
            "CREATE ROLE safe_observer LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS PASSWORD '" + pw + "';"
            'CREATE ROLE "ops "" reader" NOLOGIN; CREATE DATABASE proof OWNER app_owner;')
        cfg = {k:env[k] for k in ("PGHOST","PGPORT","PGUSER","PGDATABASE","PGPASSFILE")}
        cfg["PGDATABASE"] = "proof"
        yield cfg, lambda q, opts=None: sql(q, {**cfg, **(opts or {})}).stdout.strip()
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=15)


class Pure(unittest.TestCase):
    def test_only_local_explicit_source(self):
        good = {"PGHOST":"127.0.0.1","PGPORT":"5432","PGUSER":"app","PGDATABASE":"studiolo"}
        for bad in ({"PGSERVICE":"prod"},{"PGHOST":"somewhere.invalid"},{"PGPASSWORD":"never-echo-this"},
                    {"PGDATABASE":"host=localhost password=never-echo-this"},{"PGPORT":"5432 -c test"},
                    {"PGHOST":"/tmp"}):
            with self.subTest(key=next(iter(bad))), self.assertRaises(PgError) as err:
                Backup(Path("/tmp"),{**good,**bad},Path("/tmp"))
            self.assertNotIn("never-echo-this", str(err.exception))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/"pass"
            private(p, "fake")
            p.chmod(0o640)
            with self.assertRaisesRegex(PgError, "^unsafe_pgpassfile$"):
                Backup(Path(tmp), {**good,"PGPASSFILE":str(p)},Path(tmp))
            p.chmod(0o600)
            link = Path(tmp)/"symlink"
            link.symlink_to(p)
            with self.assertRaisesRegex(PgError, "^unsafe_pgpassfile$"):
                Backup(Path(tmp), {**good,"PGPASSFILE":str(link)},Path(tmp))
        with mock.patch.dict(os.environ, {"PGSERVICE":"prod","PGPASSWORD":"never-echo-this",
                                         "PGOPTIONS":"unsafe","LD_PRELOAD":"fake"}):
            b = Backup(Path("/tmp"),good,Path("/tmp"))
            env = b._env(b.conn)
            self.assertFalse(set(env) & {"PGSERVICE","LD_PRELOAD","PGPASSWORD"})
            self.assertIn("default_transaction_read_only=on",env["PGOPTIONS"])
            self.assertEqual(env["PGPASSFILE"], os.devnull)

    def test_pg_restrict_randomness_is_not_schema_drift(self):
        def dump(key, body=b"SELECT 99;"):
            return (b"--\n-- PostgreSQL database dump\n--\n\n\\restrict "+key+
                    b"\n\n-- Dumped from database version 16.11\n"
                    b"-- Dumped by pg_dump version 16.11\n\n"+body+
                    b"\n\n--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict "+key+b"\n\n")
        self.assertEqual(_canonical_schema(dump(b"R1")), _canonical_schema(dump(b"R2")))
        self.assertNotEqual(_canonical_schema(dump(b"R1")), _canonical_schema(dump(b"R2",b"SELECT 100;")))
        with self.assertRaises(PgError):
            _canonical_schema(dump(b"R2").replace(b"\\unrestrict R2",b"\\unrestrict R3"))


class RealPG(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if BINDIR is None:
            raise unittest.SkipTest("supply --pg-bin to run disposable PostgreSQL acceptance")

    def test_shared_snapshot_role_acl_epoch_and_private_promotion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with source_cluster(root) as (cfg, sql):
                h = "0037_probe"
                node = "a80db8ce-e5ca-46d4-8921-2b21d468ef38"
                sql("SET ROLE app_owner;"
                    "CREATE TABLE public.alembic_version (version_num text);"
                    f"INSERT INTO public.alembic_version VALUES ('{h}');"
                    'CREATE TABLE public."recovery proof" (id integer PRIMARY KEY, body text);'
                    'INSERT INTO public."recovery proof" VALUES (1,\'must survive\');'
                    'GRANT SELECT ON public."recovery proof" TO "ops "" reader";'
                    "CREATE TABLE public.agent_nodes (id text PRIMARY KEY, token_hash text, runtime_status text,"
                    "last_seen_at timestamptz, revoked_at timestamptz);"
                    f"INSERT INTO public.agent_nodes VALUES ('{node}','testhash','online',now(),null);")
                b = Backup(BINDIR, cfg, root/"backups")
                self.assertEqual(b.schema(), h)
                self.assertTrue(b.only_node(node))
                self.assertIsInstance(b.heartbeat(node), float)
                self.assertFalse(b.observer_safe(), "the backup superuser is never an acceptable observer")
                self.assertFalse(Backup(BINDIR,{**cfg,"PGUSER":"app_owner"},root/"unused").observer_safe())
                obs = Backup(BINDIR, {**cfg,"PGUSER":"safe_observer"}, root/"unused")
                sql("GRANT SELECT(version_num) ON public.alembic_version TO safe_observer;"
                    "GRANT SELECT(id,revoked_at,runtime_status,last_seen_at) ON public.agent_nodes TO safe_observer;")
                self.assertTrue(obs.observer_safe())
                self.assertEqual(obs.schema(), h)
                self.assertIsInstance(obs.heartbeat(node), float)
                sql("GRANT UPDATE(last_seen_at) ON public.agent_nodes TO safe_observer;")
                self.assertFalse(obs.observer_safe(), "column write grant must be detected")
                sql("REVOKE UPDATE(last_seen_at) ON public.agent_nodes FROM safe_observer;")
                sql('GRANT "ops "" reader" TO safe_observer;')
                self.assertFalse(obs.observer_safe(), "even a NOINHERIT membership can grant SET ROLE")
                sql('REVOKE "ops "" reader" FROM safe_observer;')
                self.assertTrue(obs.observer_safe())
                self.assertIsNone(b.heartbeat("another"))
                self.assertFalse(b.only_node("another"))
                with self.assertRaises(PgError):
                    b.heartbeat("'or true")
                sig = b.schema_fingerprint()
                self.assertEqual(sig,b.schema_fingerprint())
                sql('REVOKE SELECT ON public."recovery proof" FROM "ops "" reader";')
                self.assertNotEqual(sig,b.schema_fingerprint(), "fingerprint must cover ACLs")
                sql('GRANT SELECT ON public."recovery proof" TO "ops "" reader";')
                self.assertEqual(sig,b.schema_fingerprint())
                def after_dump(program, args, **opts):
                    result = original(program, args, **opts)
                    if program=="pg_dump" and "--format=custom" in args and "--schema-only" not in args:
                        self.assertNotIn("--enable-row-security",args)
                        self.assertNotIn("--no-acl",args)
                        self.assertNotIn("--no-owner",args)
                        # Non-sequence row arrives AFTER pg_dump, BEFORE our count probe.
                        # Separate unsynchronized source reads would spuriously disagree.
                        sql('INSERT INTO public."recovery proof" VALUES (2,\'not in snapshot\');')
                    return result
                original = b._run
                with mock.patch.object(b,"_run",side_effect=after_dump):
                    archive = b.verify(h)
                self.assertEqual(archive.suffix,".dump")
                self.assertEqual(archive.read_bytes()[:5],b"PGDMP")
                self.assertEqual(stat.S_IMODE(archive.stat().st_mode),0o600)
                self.assertEqual(stat.S_IMODE(archive.parent.stat().st_mode),0o700)
                self.assertEqual(list(archive.parent.iterdir()),[archive])
                self.assertEqual(sql('SELECT count(*) FROM public."recovery proof";'),b"2")
                # Node id is still enrolled but must not report a stale disconnected heartbeat.
                sql(f"UPDATE public.agent_nodes SET runtime_status='offline' WHERE id='{node}';")
                self.assertIsNone(b.heartbeat(node))
                self.assertTrue(b.only_node(node))
                sql("INSERT INTO public.agent_nodes VALUES ('second','hash','online',now(),null);")
                self.assertFalse(b.only_node(node))
                sql("UPDATE public.agent_nodes SET revoked_at=now() WHERE id='second';")
                self.assertTrue(b.only_node(node))
                sql("ALTER TABLE public.agent_nodes ENABLE ROW LEVEL SECURITY;"
                    "ALTER TABLE public.agent_nodes FORCE ROW LEVEL SECURITY;"
                    "CREATE POLICY hidden ON public.agent_nodes USING(false);")
                restricted = Backup(BINDIR,{**cfg,"PGUSER":"app_owner"},root/"other")
                with self.assertRaises(PgError):
                    restricted.only_node(node)
                with self.assertRaisesRegex(PgError,"full_backup_blocked_by_rls"):
                    restricted.verify(h)
                self.assertFalse(list((root/"other").iterdir()))
                # Fail closed on foreign data; local pg_dump does not include it by default.
                sql("CREATE FOREIGN DATA WRAPPER dummy NO HANDLER;"
                    "CREATE SERVER dummy FOREIGN DATA WRAPPER dummy;"
                    "CREATE FOREIGN TABLE unsupported(id int) SERVER dummy;")
                with self.assertRaisesRegex(PgError,"external_database_objects_unsupported"):
                    b.verify(h)
                self.assertEqual(list(archive.parent.iterdir()),[archive])

    def test_full_actual_studiolo_schema(self):
        if not APP_SCHEMA:
            self.skipTest("request --app-schema to load the backend's actual Alembic chain")
        import psycopg
        from alembic.script import ScriptDirectory
        expected_heads = ScriptDirectory(str(ROOT / "backend/migrations")).get_heads()
        self.assertEqual(len(expected_heads), 1, "this operator cannot assume a branched Alembic history")
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            with source_cluster(root) as (cfg, sql):
                url=f"postgresql+psycopg://app_owner@127.0.0.1:{cfg['PGPORT']}/proof"
                envy={"PATH":os.defpath, "HOME":str(root), "LC_ALL":"C","PGPASSFILE":cfg["PGPASSFILE"],
                      "PYTHONPATH":os.pathsep.join((str(ROOT/"backend"),str(Path(psycopg.__file__).resolve().parents[1]))),
                      "PYTHON_DOTENV_DISABLED":"1","PYTHONDONTWRITEBYTECODE":"1","DATABASE_URL":url,
                      "STUDIOLO_MODE":"core","JWT_SECRET":secrets.token_urlsafe(42)}
                proc=subprocess.run([sys.executable,"-B","-m","alembic","-c","alembic.ini","upgrade","head"],
                                    cwd=ROOT/"backend",env=envy,capture_output=True,timeout=80)
                self.assertEqual(proc.returncode,0,"actual isolated source Alembic migration failed")
                head=sql("SELECT version_num FROM public.alembic_version;").decode()
                self.assertEqual([head], expected_heads, "live fixture and this checkout must be at precisely the same head")
                self.assertRegex(head,r"^[0-9]{4}_[A-Za-z0-9_]+$")
                self.assertGreater(int(sql("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON "
                                           "n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind='r';")),30)
                self.assertGreater(int(sql("SELECT count(*) FROM pg_class WHERE relforcerowsecurity;")),1)
                b=Backup(BINDIR,cfg,root/"backups")
                self.assertTrue(b.verify(head).is_file())


    def test_rehearse_legacy_restore_then_migrate_only_the_clone(self):
        """Run the real upgrade path on synthetic 0034 data, never on a live DB."""
        if not APP_SCHEMA:
            self.skipTest("request --app-schema for the real legacy-to-head rehearsal")
        import psycopg
        from alembic.script import ScriptDirectory
        old = "0034_dev_inbox"
        expected, = ScriptDirectory(str(ROOT / "backend/migrations")).get_heads()

        def migrate(cfg, home, revision):
            self.assertEqual(cfg["PGHOST"], "127.0.0.1")
            self.assertEqual(cfg["PGDATABASE"], "proof")
            url = f"postgresql+psycopg://app_owner@127.0.0.1:{cfg['PGPORT']}/proof"
            env = {"PATH": os.defpath, "HOME": str(home), "LC_ALL": "C", "PGPASSFILE": cfg["PGPASSFILE"],
                   "PYTHONPATH": os.pathsep.join((str(ROOT/"backend"), str(Path(psycopg.__file__).resolve().parents[1]))),
                   "PYTHON_DOTENV_DISABLED": "1", "PYTHONDONTWRITEBYTECODE": "1", "DATABASE_URL": url,
                   "STUDIOLO_MODE": "core", "JWT_SECRET": secrets.token_urlsafe(42)}
            got = subprocess.run([sys.executable, "-B", "-m", "alembic", "-c", "alembic.ini", "upgrade", revision],
                                 cwd=ROOT/"backend", env=env, capture_output=True, timeout=100)
            self.assertEqual(got.returncode, 0, "isolated Alembic migration failed")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            original, clone = root/"legacy", root/"clone"
            original.mkdir(mode=0o700); clone.mkdir(mode=0o700)
            with source_cluster(original) as (source, source_sql):
                migrate(source, original, old)
                source_sql("""
                  INSERT INTO users(id, username, email, password_hash, created_at, updated_at)
                    VALUES(101, 'fixture-owner', 'owner@fixture.invalid', 'fixture-hash', now(),now());
                  INSERT INTO workspaces(id, owner_user_id, name, kind, created_at, updated_at)
                    VALUES ('fixture-tenant-a',101,'Rehearsal A','personal',now(),now()),
                           ('fixture-tenant-b',101,'Rehearsal B','personal',now(),now());
                  INSERT INTO dev_inbox_tickets(id,workspace_id,source,source_key,title,description,created_at,status,revision)
                    VALUES ('fixture-ticket-a','fixture-tenant-a','studiolo','a','Original ticket A','fixture',now(),'pending',1),
                           ('fixture-ticket-b','fixture-tenant-b','studiolo','b','Original ticket B','fixture',now(),'pending',1);
                  INSERT INTO dev_inbox_events(id,workspace_id,ticket_id,request_key,kind,note,revision,status,actor_user_id,created_at)
                    VALUES ('fixture-event-a','fixture-tenant-a','fixture-ticket-a','key-a','note','Preserve this note',1,'pending',101,now());
                  GRANT SELECT (id,title) ON public.dev_inbox_tickets TO safe_observer;
                """)
                backup = Backup(BINDIR, source, root/"backups")
                source_fingerprint = backup.schema_fingerprint()
                archive = backup.verify(old)
                self.assertTrue(archive.is_file())
                with source_cluster(clone) as (restored, clone_sql):
                    self.assertNotEqual(restored["PGPORT"], source["PGPORT"])
                    ident = "SELECT system_identifier FROM pg_control_system();"
                    self.assertNotEqual(clone_sql(ident), source_sql(ident))
                    pg_env = {"PATH": os.defpath, "HOME": str(clone), "LC_ALL": "C", **restored}
                    result = subprocess.run(
                        [str(BINDIR/"pg_restore"), "-w", "--exit-on-error", "--dbname=proof", str(archive)],
                        cwd=clone, env=pg_env, stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
                    )
                    self.assertEqual(result.returncode, 0, "archive could not be restored to second cluster")
                    self.assertEqual(clone_sql("SELECT version_num FROM alembic_version;"), old.encode())
                    migrate(restored, clone, expected)
                    self.assertEqual(clone_sql("SELECT version_num FROM alembic_version;"), expected.encode())
                    self.assertEqual(
                        clone_sql("SELECT number || ':' || actor_key || ':' || comment_count || ':' || title "
                                  "FROM dev_inbox_tickets WHERE id='fixture-ticket-a';"),
                        b"1:user:101:1:Original ticket A")
                    self.assertEqual(
                        clone_sql("SELECT actor_key || ':' || note FROM dev_inbox_events WHERE id='fixture-event-a' "
                                  "AND labels IS NULL AND previous_labels IS NULL;"),
                        b"user:101:Preserve this note")
                    scoped = "SET app.workspace_id='fixture-tenant-a'; SET ROLE app_owner; " \
                             "SELECT count(*) FROM dev_inbox_tickets;"
                    self.assertEqual(clone_sql(scoped), b"1")
                    self.assertEqual(clone_sql("SELECT has_column_privilege('safe_observer','dev_inbox_tickets',"
                                               "'title','SELECT');"), b"t")
                    self.assertEqual(clone_sql("SELECT pg_get_userbyid(relowner) FROM pg_class "
                                               "WHERE oid='public.dev_inbox_tickets'::regclass;"), b"app_owner")
                self.assertEqual(backup.schema(), old)
                self.assertEqual(backup.schema_fingerprint(), source_fingerprint)
                self.assertEqual(source_sql("SELECT count(*) FROM dev_inbox_tickets;"), b"2")


if __name__ == "__main__":
    ap=argparse.ArgumentParser(add_help=False)
    ap.add_argument("--pg-bin",type=Path)
    ap.add_argument("--app-schema",action="store_true")
    opts,rest=ap.parse_known_args()
    BINDIR=opts.pg_bin.resolve() if opts.pg_bin else None
    APP_SCHEMA=opts.app_schema
    unittest.main(argv=[sys.argv[0],*rest])
