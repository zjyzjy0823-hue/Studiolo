"""Local PostgreSQL evidence for the operator-only deployment CLI (stdlib only).

Source connections are always explicitly loopback and read-only. Only verify() writes,
and its only writable database is a NEW private cluster it creates itself. It accepts no
archive to restore. A successful .dump is a full logical *single-database* archive, not
a backup of cluster-wide login secrets/memberships, server config, or external files.
It is NOT encrypted; the containing directory must be private and on protected storage.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import stat
import subprocess
import tempfile
import time


class PgError(Exception):
    """Only fixed, non-secret-bearing error codes cross the CLI boundary."""


_ALLOWED = {"PGHOST", "PGPORT", "PGUSER", "PGDATABASE", "PGPASSFILE"}
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}\Z")
_REV = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}\Z")
_NODE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,35}\Z")
_PROGRAMS = frozenset({"psql", "pg_dump", "pg_restore", "postgres", "initdb"})
_SRC_OPTIONS = "-c default_transaction_read_only=on -c row_security=off -c search_path=pg_catalog"
_PSQL = ("-X", "-w", "-qAt", "--set=ON_ERROR_STOP=1", "-f", "-")
_DBID = """SELECT json_build_array(current_database(),
    (SELECT oid::text FROM pg_database WHERE datname=current_database()),
    (SELECT system_identifier::text FROM pg_control_system()),
    current_setting('server_version_num')::int / 10000)"""
_ROLES = """SELECT DISTINCT r.rolname FROM pg_catalog.pg_shdepend d
    JOIN pg_catalog.pg_roles r ON r.oid=d.refobjid
    WHERE d.refclassid='pg_catalog.pg_authid'::regclass AND
    (d.dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
     OR (d.dbid=0 AND d.classid='pg_catalog.pg_database'::regclass AND
       d.objid=(SELECT oid FROM pg_database WHERE datname=current_database())))
    AND left(r.rolname,3) <> 'pg_'"""
# SQL is *generated from escaped identifiers*, never executed as user-supplied text.
# ONLY avoids counting inherited/partitioned rows twice. Sequences are intentionally
# checked too: concurrent nontransactional nextval may conservatively fail validation.
_MANIFEST = r"""
SELECT format('SELECT json_build_array(%L,%L,%L,count(*)) FROM ONLY %I.%I',
    'table',n.nspname,c.relname,n.nspname,c.relname)
  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND left(n.nspname,3)<>'pg_'
 AND (c.relkind='r' OR (c.relkind='m' AND c.relispopulated)) ORDER BY n.nspname,c.relname
\gexec
SELECT format('SELECT json_build_array(%L,%L,%L,last_value,is_called) FROM %I.%I',
    'sequence',n.nspname,c.relname,n.nspname,c.relname)
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND left(n.nspname,3)<>'pg_'
 AND c.relkind='S' ORDER BY n.nspname,c.relname
\gexec
SELECT json_build_array('large_objects',count(*)) FROM pg_largeobject_metadata;
"""
_UNSUPPORTED = """SELECT EXISTS(SELECT FROM pg_catalog.pg_class WHERE relkind='f')
 OR EXISTS(SELECT FROM pg_catalog.pg_subscription WHERE subdbid=
     (SELECT oid FROM pg_catalog.pg_database WHERE datname=current_database()))"""
_HEAD = "SELECT version_num FROM public.alembic_version ORDER BY version_num;"


def _abs(path, code):
    if not isinstance(path, (str, os.PathLike)):
        raise PgError(code)
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts:
        raise PgError(code)
    return p


def _private_file(path):
    try:
        p = _abs(path, "unsafe_pgpassfile")
        st = p.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise PgError("unsafe_pgpassfile")
        return str(p)
    except (OSError, ValueError):
        raise PgError("unsafe_pgpassfile") from None


def _connection(values):
    if not isinstance(values, dict) or set(values) - _ALLOWED or not all(
            isinstance(v, str) for v in values.values()):
        raise PgError("invalid_pg_connection")
    host, port, user, db = (values.get(key, "") for key in ("PGHOST", "PGPORT", "PGUSER", "PGDATABASE"))
    if (host != "127.0.0.1" or not re.fullmatch(r"[1-9][0-9]{0,4}", port)
            or int(port) > 65535 or not _NAME.fullmatch(user) or not _NAME.fullmatch(db)):
        raise PgError("invalid_pg_connection")
    result = dict(values)
    if "PGPASSFILE" in result:
        result["PGPASSFILE"] = _private_file(result["PGPASSFILE"])
    else:
        result["PGPASSFILE"] = os.devnull  # Never fall through to the operator's ~/.pgpass.
    return result


def _private_dir(path):
    """Create only the final component. Reject symlinks / unprotected parent chains."""
    try:
        p = _abs(path, "unsafe_backup_directory")
        for d in reversed(p.parents):
            st = d.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid not in {0, os.geteuid()} or (
                    st.st_mode & 0o022 and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX)):
                raise PgError("unsafe_backup_directory")
        try:
            p.mkdir(mode=0o700)
        except FileExistsError:
            pass
        st = p.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise PgError("unsafe_backup_directory")
        return p
    except (OSError, ValueError):
        raise PgError("unsafe_backup_directory") from None


def _json(data, code):
    try:
        return json.loads(data)
    except (ValueError, UnicodeError):
        raise PgError(code) from None


def _head(data):
    try:
        raw = data.decode("ascii").strip()
    except UnicodeError:
        raw = ""
    if not _REV.fullmatch(raw):
        raise PgError("invalid_database_head")
    return raw


def _private_write(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
        f.write(data)


def _fsync_dir(p):
    fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _canonical_schema(data):
    # Only ignore the *envelope* fields inserted by the running client. Do not erase
    # arbitrary SQL or comments inside function bodies. PG 16.10+/17.6+ restrict keys
    # are random per dump; both guards, if present, must occur and match.
    lines = data.splitlines(keepends=True)
    if lines[:2] == [b"--\n", b"-- PostgreSQL database dump\n"]:
        for i, line in enumerate(lines[:14]):
            if line.startswith((b"-- Dumped from database version ", b"-- Dumped by pg_dump version ")):
                lines[i] = b""
        guard = next(((i, re.fullmatch(rb"\\restrict ([A-Za-z0-9]+)\r?\n", line))
                      for i, line in enumerate(lines[:12]) if line.startswith(b"\\restrict ")), None)
        if guard:
            idx, match = guard
            if not match:
                raise PgError("invalid_schema_dump")
            end = (b"\\unrestrict " + match.group(1))
            tail = next((i for i in range(len(lines)-1, max(-1, len(lines)-12), -1)
                         if lines[i].rstrip(b"\r\n") == end), None)
            if tail is None:
                raise PgError("invalid_schema_dump")
            lines[idx] = lines[tail] = b""
    else:
        raise PgError("invalid_schema_dump")
    return hashlib.sha256(b"".join(lines)).hexdigest()


class Backup:
    def __init__(self, bindir: Path, connection: dict[str, str], backups: Path):
        self.bindir = _abs(bindir, "invalid_pg_bindir")
        self.conn = _connection(connection)
        self.backups = _abs(backups, "unsafe_backup_directory")
        self._fingerprint_key_supported = None

    def _bin(self, name):
        if name not in _PROGRAMS:
            raise PgError("invalid_pg_program")
        try:
            p = (self.bindir / name).resolve(strict=True)
            st = p.stat()
            if (not stat.S_ISREG(st.st_mode) or st.st_uid not in {0, os.geteuid()} or
                    st.st_mode & 0o022 or not os.access(p, os.X_OK)):
                raise PgError("untrusted_pg_program")
            return str(p)
        except (OSError, ValueError):
            raise PgError("missing_pg_program") from None

    def _env(self, conn=None, readonly=True):
        # No inherited DSN/service, HOME, PGPASSWORD, .psqlrc, LD_*, shell or PATH.
        env = {"PATH": os.defpath, "LC_ALL": "C", "TZ": "UTC", "PGCONNECT_TIMEOUT": "4",
               "PGSERVICEFILE": os.devnull, "PGPASSFILE": os.devnull, "PGAPPNAME": "studioloctl",
               "PGGSSENCMODE": "disable", "PGCLIENTENCODING": "UTF8"}
        if conn is not None:
            env.update(conn)
        if readonly:
            env["PGOPTIONS"] = _SRC_OPTIONS
        return env

    def _run(self, name, args, *, conn=None, data=None, output=subprocess.PIPE, code,
             readonly=True, timeout=300, cwd=None):
        try:
            p = subprocess.run([self._bin(name), *map(str, args)], input=data,
                               stdin=subprocess.DEVNULL if data is None else None, stdout=output,
                               stderr=subprocess.PIPE, cwd=cwd, timeout=timeout, check=False,
                               env=self._env(conn, readonly))
            if p.returncode:
                if b"row-level security" in p.stderr.lower():
                    raise PgError("full_backup_blocked_by_rls")
                raise PgError(code)
            return p.stdout or b""
        except (OSError, subprocess.SubprocessError, ValueError):
            raise PgError(code) from None

    def _sql(self, sql, *, conn=None, readonly=True, code="database_probe_failed", timeout=60):
        return self._run("psql", _PSQL, conn=self.conn if conn is None else conn, data=sql.encode(),
                         code=code, readonly=readonly, timeout=timeout)

    def schema(self) -> str:
        return _head(self._sql(_HEAD))

    def _fingerprint(self, conn, snapshot=None):
        flags = ["-w", "--format=plain", "--schema-only", "--create", "--lock-wait-timeout=5s"]
        if self._fingerprint_key_supported is None:
            help_text = self._run("pg_dump", ["--help"], code="schema_dump_failed", timeout=5)
            self._fingerprint_key_supported = re.search(rb"(?m)^[ \t]+--restrict-key(?:[= \t]|$)", help_text) is not None
        if self._fingerprint_key_supported:
            # Newer clients emit more than one random guard for --create, including
            # a pair around the database reconnect. This plain output is printed to
            # a private pipe and hashed only: it is NEVER persisted or executed by
            # psql. The real custom archive/restore never receives a fixed key.
            flags.append("--restrict-key=StudioloCtlFingerprint")

        if snapshot is not None:
            flags += ["--snapshot", snapshot]
        return _canonical_schema(self._run("pg_dump", flags, conn=conn, code="schema_dump_failed"))

    def schema_fingerprint(self) -> str:
        return self._fingerprint(self.conn)

    def observer_safe(self) -> bool:
        """Conservative test for an independently configured, direct-login probe role.

        This checks access to durable application data, not ownership of session-local
        temp objects. It grants/revokes nothing. Fixed read-only transactions still
        apply independently of these role checks. Failures are not proof of safety.
        """
        raw = self._sql("""
          WITH me AS (SELECT * FROM pg_catalog.pg_roles WHERE rolname=current_user),
          db AS (SELECT oid,datdba FROM pg_catalog.pg_database WHERE datname=current_database()),
          app_ns AS (SELECT oid FROM pg_catalog.pg_namespace
                     WHERE nspname <> 'information_schema' AND left(nspname,3)<>'pg_')
          SELECT session_user=current_user AND me.rolcanlogin AND
            NOT (me.rolsuper OR me.rolcreaterole OR me.rolcreatedb OR me.rolreplication OR me.rolbypassrls)
            AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member=me.oid)
            AND db.datdba<>me.oid AND NOT has_database_privilege(db.oid,'CREATE')
            AND NOT EXISTS (SELECT FROM pg_catalog.pg_shdepend d
              WHERE d.dbid=db.oid AND d.refclassid='pg_catalog.pg_authid'::regclass
                AND d.refobjid=me.oid AND d.deptype='o')
            AND NOT EXISTS (SELECT FROM app_ns WHERE has_schema_privilege(oid,'CREATE'))
            AND NOT EXISTS (SELECT FROM pg_catalog.pg_class c JOIN app_ns n ON n.oid=c.relnamespace
              WHERE CASE WHEN c.relkind IN ('r','p','v','m','f') THEN
                  has_table_privilege(c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                  OR has_any_column_privilege(c.oid,'INSERT,UPDATE,REFERENCES')
                  OR (CASE WHEN current_setting('server_version_num')::int >= 170000
                           THEN has_table_privilege(c.oid,'MAINTAIN') ELSE false END)
                WHEN c.relkind='S' THEN has_sequence_privilege(c.oid,'UPDATE,USAGE') ELSE false END)
            AND NOT EXISTS (SELECT FROM pg_catalog.pg_proc p JOIN app_ns n ON n.oid=p.pronamespace
              WHERE p.prosecdef AND has_function_privilege(p.oid,'EXECUTE'))
          FROM me, db;""", code="observer_privileges_unverified").strip()
        if raw not in (b"t", b"f"):
            raise PgError("observer_privileges_unverified")
        return raw == b"t"

    def heartbeat(self, node_id: str) -> float | None:
        if not isinstance(node_id, str) or not _NODE.fullmatch(node_id):
            raise PgError("invalid_node_identity")
        data = self._sql("SELECT extract(epoch FROM last_seen_at) FROM public.agent_nodes "
                         f"WHERE id='{node_id}' AND runtime_status='online' AND revoked_at IS NULL "
                         "AND last_seen_at IS NOT NULL;").strip()
        if not data:
            return None
        try:
            epoch = float(data)
        except (ValueError, OverflowError):
            raise PgError("invalid_heartbeat") from None
        if not math.isfinite(epoch) or epoch < 0:
            raise PgError("invalid_heartbeat")
        return epoch

    def only_node(self, node_id: str) -> bool:
        if not isinstance(node_id, str) or not _NODE.fullmatch(node_id):
            raise PgError("invalid_node_identity")
        value = self._sql("SELECT count(*)=1 AND coalesce(bool_and("
                          f"id='{node_id}'),false) FROM public.agent_nodes "
                          "WHERE token_hash IS NOT NULL AND revoked_at IS NULL;").strip()
        if value not in (b"t", b"f"):
            raise PgError("node_inventory_unverified")
        return value == b"t"

    @contextmanager
    def _snapshot(self, work):
        """Keep one reference transaction open; pg_dump, source identity and counts share its snapshot."""
        proc = subprocess.Popen([self._bin("psql"), *_PSQL], cwd=work, env=self._env(self.conn),
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            expr = _DBID.replace("json_build_array(current_database()", "json_build_array(pg_export_snapshot(),current_database()")
            proc.stdin.write(("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n" + expr +
                              "\n\\g identity.json\n").encode())
            proc.stdin.flush()
            identity = work / "identity.json"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and proc.poll() is None:
                if identity.is_file():
                    content = identity.read_bytes()
                    if content.endswith(b"\n"):
                        break
                time.sleep(0.035)
            else:
                raise PgError("source_snapshot_identity_unavailable")
            found = _json(content, "source_snapshot_identity_unavailable")
            if (not isinstance(found, list) or len(found) != 5 or not isinstance(found[0], str)
                    or not re.fullmatch(r"[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+", found[0])
                    or found[1] != self.conn["PGDATABASE"] or not re.fullmatch(r"[0-9]+", str(found[2]))
                    or not re.fullmatch(r"[0-9]+", str(found[3])) or not isinstance(found[4], int)):
                raise PgError("source_snapshot_identity_mismatch")
            yield found[0], found[1:]
        finally:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _manifest(self, conn, prefix=""):
        raw = self._sql(prefix + _MANIFEST, conn=conn, code="row_inventory_failed", timeout=900)
        rows = [_json(line, "row_inventory_failed") for line in raw.splitlines()]
        # Order-independent across source and recovery collations.
        return sorted(json.dumps(row, ensure_ascii=True, separators=(",", ":")) for row in rows)

    @contextmanager
    def _cluster(self, work, source_port):
        # New initdb, random username/password/port, explicit PGDATA, loopback only.
        # Never call dropdb/dropuser, pg_ctl on a running service, or pg_restore using
        # any field/password from the source. Keep the actual child handle to stop it.
        user, password = "ctl_" + secrets.token_hex(10), secrets.token_urlsafe(36)
        pwfile, passfile, data = work / "init-pass", work / "proof.pgpass", work / "pgdata"
        _private_write(pwfile, password.encode() + b"\n")
        self._run("initdb", ["-D", data, "-U", user, "--pwfile", pwfile, "-A", "scram-sha-256",
                            "--encoding=UTF8", "--no-locale"], code="verification_cluster_init_failed",
                  readonly=False, timeout=90, cwd=work)
        pwfile.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        if port == source_port:
            raise PgError("verification_port_collision")
        _private_write(passfile, f"127.0.0.1:{port}:*:{user}:{password}\n".encode())
        conn = {"PGHOST":"127.0.0.1", "PGPORT":port, "PGUSER":user, "PGDATABASE":"postgres",
                "PGPASSFILE":str(passfile)}
        proc = subprocess.Popen([self._bin("postgres"), "-D", str(data), "-h", "127.0.0.1", "-p", port,
                                 "-c", "unix_socket_directories=", "-c", "shared_buffers=16MB",
                                 "-c", "max_connections=16"], cwd=work, env=self._env(readonly=False),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    if self._sql("SELECT 1;", conn=conn, timeout=5).strip() == b"1":
                        break
                except PgError:
                    pass
                time.sleep(0.06)
            else:
                raise PgError("verification_cluster_not_ready")
            yield conn
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.send_signal(signal.SIGQUIT)
                    proc.wait(timeout=10)

    def verify(self, head: str) -> Path:
        if not isinstance(head, str) or not _REV.fullmatch(head):
            raise PgError("invalid_expected_head")
        if self.conn["PGDATABASE"] in {"postgres", "template0", "template1"}:
            raise PgError("dedicated_application_database_required")
        try:
            backups = _private_dir(self.backups)
            with tempfile.TemporaryDirectory(prefix=".verify-", dir=backups) as tmp:
                work = Path(tmp)
                dump, reference = work / "recovery.dump", work / "reference.schema"
                with self._snapshot(work) as (snap, source):
                    prefix = ("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                              f"SET TRANSACTION SNAPSHOT '{snap}';\n")
                    if _head(self._sql(prefix + _HEAD)) != head:
                        raise PgError("source_revision_mismatch")
                    if self._sql(prefix + _UNSUPPORTED + ";").strip() != b"f":
                        raise PgError("external_database_objects_unsupported")
                    roles = _json(self._sql(prefix + "SELECT coalesce(json_agg(rolname),'[]') FROM ("
                                           + _ROLES + ") relevant;"), "role_inventory_failed")
                    if not isinstance(roles, list) or not all(isinstance(r,str) and 0<len(r.encode())<=63
                                                           and "\x00" not in r for r in roles):
                        raise PgError("role_inventory_failed")
                    fingerprint = self._fingerprint(self.conn, snap)
                    # Independent schema-only export from exactly the same source snapshot.
                    # Some valid PG expressions deparse differently after replay; replaying
                    # *both* captures on the same fresh server proves equality without ever
                    # discarding SQL, constraints, RLS, ownership, or grants.
                    with os.fdopen(os.open(reference, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as ref:
                        self._run("pg_dump", ["-w", "--format=custom", "--schema-only", "--lock-wait-timeout=5s",
                                              "--snapshot", snap], conn=self.conn, output=ref, code="schema_dump_failed")
                    with os.fdopen(os.open(dump, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
                        # No filters, no --enable-row-security, no --no-owner/--no-acl.
                        self._run("pg_dump", ["-w", "--format=custom", "--lock-wait-timeout=5s", "--snapshot", snap],
                                  conn=self.conn, output=stream, code="full_database_dump_failed", timeout=1800)
                        stream.flush()
                        os.fsync(stream.fileno())
                    manifest = self._manifest(self.conn, prefix)
                with self._cluster(work, self.conn["PGPORT"]) as scratch:
                    fresh = _json(self._sql(_DBID + ";", conn=scratch), "scratch_identity_unavailable")
                    if (len(fresh) != 4 or fresh[0] != "postgres" or fresh[2] == source[2]
                            or fresh[3] != source[3]):
                        raise PgError("scratch_cluster_not_independent_or_major_mismatch")
                    def quote_ident(s):
                        return '"' + s.replace('"', '""') + '"'
                    # Placeholders exist ONLY inside the proof cluster. Source role passwords,
                    # memberships or SUPERUSER flags are never queried, backed up or replicated.
                    for role in roles:
                        self._sql("CREATE ROLE " + quote_ident(role) + " NOLOGIN NOSUPERUSER NOCREATEROLE NOBYPASSRLS;",
                                  conn=scratch, readonly=False, code="scratch_role_setup_failed")
                    self._run("pg_restore", ["-w", "--exit-on-error", "--create", "--dbname=postgres", dump],
                              conn=scratch, readonly=False, code="scratch_full_restore_failed", timeout=1800)
                    recovered = {**scratch, "PGDATABASE":self.conn["PGDATABASE"]}
                    ident = _json(self._sql(_DBID + ";", conn=recovered), "restore_identity_unavailable")
                    if (len(ident) != 4 or ident[0] != source[0] or ident[2:] != fresh[2:]
                            or _head(self._sql(_HEAD, conn=recovered)) != head):
                        raise PgError("restored_database_identity_or_revision_mismatch")
                    recovered_fingerprint = self._fingerprint(recovered)
                    if self._manifest(recovered) != manifest:
                        raise PgError("restored_data_inventory_mismatch")
                    if recovered_fingerprint != fingerprint:
                        # ONLY the newly-created loopback scratch cluster is writable.
                        # Keep the full recovery copy; move its *scratch* name aside so
                        # the independent reference can be restored under the true DB
                        # name and its DB-level ACL, settings, and owner compared too.
                        alternate = "ctl_proven_" + secrets.token_hex(12)
                        if alternate == source[0]:
                            raise PgError("scratch_name_collision")
                        self._sql("ALTER DATABASE " + quote_ident(source[0]) + " RENAME TO " + quote_ident(alternate) + ";",
                                  conn=scratch, readonly=False, code="scratch_reference_setup_failed")
                        self._run("pg_restore", ["-w", "--exit-on-error", "--create", "--dbname=postgres", reference],
                                  conn=scratch, readonly=False, code="scratch_reference_restore_failed", timeout=900)
                        if self._fingerprint(recovered) != recovered_fingerprint:
                            raise PgError("restored_schema_ownership_or_grants_mismatch")
                if _json(self._sql(_DBID + ";"), "source_identity_unavailable") != source or self.schema() != head:
                    raise PgError("source_database_changed")
                # Bind the promoted file to the proven inode, never overwrite an old good
                # archive. TemporaryDirectory removes unverified dumps even on exceptions.
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                dest = backups / f"core-{stamp}-{secrets.token_hex(8)}.dump"
                os.link(dump, dest)
                try:
                    _fsync_dir(backups)
                except OSError:
                    dest.unlink()
                    raise
                return dest
        except (OSError, ValueError, TypeError, subprocess.SubprocessError, IndexError, UnicodeError):
            raise PgError("database_backup_verification_failed") from None
