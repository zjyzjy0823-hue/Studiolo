"""Private, local enrollment for an explicitly prepared macOS deployment.

This module never fetches/executes a release. A local operator pins the exact
archive bytes independently. Unmanaged installations are intentionally read-only.
"""
import ast
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import sqlite3
import stat
import time
from urllib.parse import unquote, urlsplit
from uuid import UUID


PART = {"core": "backend", "node": "agent-node"}
LABEL = {"core": "com.studiolo.core", "node": "com.studiolo.agent-node"}
SHA = re.compile(r"[a-f0-9]{40}")
TAG = re.compile(r"v(?:0|[1-9]\d{0,8})\.(?:0|[1-9]\d{0,8})\.(?:0|[1-9]\d{0,8})", re.ASCII)
HEX = re.compile(r"[a-f0-9]{64}")
REV = re.compile(r"[a-zA-Z0-9_]{1,64}")
PGNAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}")
PGBIN = re.compile(r"/(?:usr/local|opt/homebrew)/opt/postgresql@(?:14|15|16|17|18)/bin")
NODE_FILES = (".studiolo/agent-node/chat-commands.sqlite3", ".studiolo/agent-node/orch-dispatches.sqlite3",
              ".hermes/studiolo-node/session_events.db")


class Block(Exception):
    """Only fixed safe reason codes should cross the CLI/MCP boundary."""


def need(valid, reason):
    if not valid:
        raise Block(reason)


def private(path, directory=False):
    s = path.lstat()
    need((stat.S_ISDIR if directory else stat.S_ISREG)(s.st_mode)
         and s.st_uid == os.geteuid() and (s.st_mode & 0o077) == 0
         and (directory or s.st_nlink == 1), "insecure_enrollment")
    return path


def read_json(path):
    private(path)
    need(path.stat().st_size <= 1024 * 1024, "metadata_invalid")
    data = json.loads(path.read_bytes())
    need(isinstance(data, dict), "metadata_invalid")
    return data


def fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, data):
    private(path.parent, True)
    temporary = path.with_name(".write-" + secrets.token_hex(12))
    fd = os.open(temporary, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, sort_keys=True, separators=(",", ":"), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
        fsync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def remove(path):
    path.unlink()
    fsync_dir(path.parent)


def file_sha(path):
    h = sha256()
    with path.open("rb") as f:
        for buf in iter(lambda: f.read(1024 * 1024), b""):
            h.update(buf)
    return h.hexdigest()


def digest_release(root):
    """Digest of names, types, executable bits, content. Reject links/special files."""
    need(root.is_dir() and not root.is_symlink(), "invalid_release")
    h = sha256(b"studiolo-release-v1\0")
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        s = path.lstat()
        need(not path.is_symlink() and not s.st_mode & 0o022 and s.st_uid in {0, os.geteuid()}
             and (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode) and s.st_nlink == 1), "unsafe_release_entry")
        name = path.relative_to(root).as_posix()
        need(not set(path.relative_to(root).parts).intersection({".git", ".venv", "__pycache__", ".env"}),
             "mutable_release_entry")
        kind = "d" if path.is_dir() else ("x" if s.st_mode & 0o111 else "f")
        h.update(os.fsencode(name) + b"\0" + kind.encode() + b"\0")
        if kind != "d":
            h.update(bytes.fromhex(file_sha(path)))
    return h.hexdigest()


def migration_head(root):
    # Parse literals only: inspecting a release must never import its Python.
    graph = {}
    for file in (root / "backend/migrations/versions").glob("*.py"):
        if file.name.startswith("_"):
            continue
        values = {}
        for a in ast.parse(file.read_bytes()).body:
            if isinstance(a, (ast.Assign, ast.AnnAssign)):
                names = a.targets if isinstance(a, ast.Assign) else [a.target]
                for name in names:
                    if isinstance(name, ast.Name) and name.id in {"revision", "down_revision", "depends_on"}:
                        values[name.id] = ast.literal_eval(a.value)
        r, d = values.get("revision"), values.get("down_revision")
        need(isinstance(r, str) and REV.fullmatch(r) and "down_revision" in values and
             (d is None or isinstance(d, str) and REV.fullmatch(d)) and r not in graph
             and values.get("depends_on") is None, "unsupported_migration_graph")
        graph[r] = d
    heads = set(graph) - set(graph.values())
    need(len(heads) == 1, "unsupported_migration_graph")
    head = next(iter(heads))
    seen, node = set(), head
    while node is not None:
        need(node in graph and node not in seen, "unsupported_migration_graph")
        seen.add(node)
        node = graph[node]
    need(seen == set(graph), "unsupported_migration_graph")
    return head


class Layout:
    def __init__(self, home):
        self.home = Path(home)
        self.base = self.home / ".studiolo-core/ctl"
        self.state = self.base / "state"
        self.releases = self.base / "releases"
        self.current = self.base / "current"
        self.backups = self.base / "backups"
        self.profile_path = self.base / "profile.json"
        need(self.base.is_dir(), "legacy_or_unenrolled")
        for p in (self.base, self.state, self.releases, self.current, self.backups, self.base / "runtimes"):
            private(p, True)
            need(p.resolve() == p, "unsafe_enrollment_path")
        private(self.profile_path)
        need(self.profile_path.stat().st_size <= 1024*1024, "invalid_pins")
        raw = self.profile_path.read_bytes()
        self.profile_digest = sha256(raw).hexdigest()
        self.profile = json.loads(raw)
        need(isinstance(self.profile, dict), "unsupported_profile")
        need(self.profile.get("format") == 1, "unsupported_profile")
        self.pins = self.profile["releases"]
        need(isinstance(self.pins, dict) and 0 < len(self.pins) <= 512, "invalid_pins")
        self.node_id = self.profile["node_id"]
        need(str(UUID(self.node_id)) == self.node_id, "invalid_node_identity")
        self.cache = {}

    def path(self, revision):
        need(isinstance(revision, str) and SHA.fullmatch(revision) and revision in self.pins,
             "release_not_pinned")
        return self.releases / revision

    def resolve(self, ref):
        need(isinstance(ref, str), "invalid_target_ref")
        if TAG.fullmatch(ref):
            ref = self.profile.get("tags", {}).get(ref)
        return self.path(ref).name

    def release(self, revision):
        if revision not in self.cache:
            path = self.path(revision)
            pin = self.pins[revision]
            need(isinstance(pin, dict) and isinstance(pin.get("tree_sha256"), str)
                 and HEX.fullmatch(pin["tree_sha256"]) and isinstance(pin.get("core_version"), str)
                 and TAG.fullmatch("v" + pin["core_version"]), "invalid_release_pin")
            # Pointers never lead outside the enrolled store; no executable files
            # or environment are contributed by the operational CLI/caller.
            need(path.resolve() == path and {p.name for p in path.iterdir()} == set(PART.values()),
                 "invalid_release_layout")
            need(digest_release(path) == pin["tree_sha256"], "release_digest_mismatch")
            need(migration_head(path) == pin["schema_head"], "release_schema_head_mismatch")
            self.cache[revision] = pin
        return self.cache[revision]

    def active(self, part):
        pointer = self.current / part
        need(pointer.is_symlink(), "unmanaged_service_pointer")
        path = pointer.resolve(strict=True)
        need(path == self.path(path.name), "unmanaged_service_pointer")
        self.release(path.name)
        return path.name

    def switch(self, part, revision):
        expected = self.path(revision)
        self.release(revision)
        pointer = self.current / part
        need(pointer.is_symlink(), "unmanaged_service_pointer")
        tmp = self.current / (".link-" + secrets.token_hex(12))
        try:
            tmp.symlink_to(expected, target_is_directory=True)
            os.replace(tmp, pointer)
            fsync_dir(self.current)
        finally:
            tmp.unlink(missing_ok=True)

    def pg_settings(self, observer=False):
        c = self.profile["postgres"]
        need(isinstance(c, dict) and isinstance(c.get("bin_dir"), str)
             and PGBIN.fullmatch(c["bin_dir"]), "unsupported_pg_runtime")
        need(isinstance(c.get("port"), int) and 0 < c["port"] < 65536 and
             all(isinstance(c.get(k), str) and PGNAME.fullmatch(c[k]) for k in ("user", "database")),
             "invalid_pg_profile")
        env = {"PGHOST": "127.0.0.1", "PGPORT": str(c["port"]), "PGUSER": c["user"], "PGDATABASE": c["database"]}
        if observer:
            user = c.get("observer_user")
            need(isinstance(user, str) and PGNAME.fullmatch(user) and user != c["user"],
                 "readonly_observer_not_configured")
            env["PGUSER"] = user
            env["PGPASSFILE"] = str(private(self.base / "observer.pgpass"))
        elif c.get("use_passfile", True):
            env["PGPASSFILE"] = str(private(self.base / "backup.pgpass"))
        return Path(c["bin_dir"]), env

    def plist(self, part):
        return self.home / "Library/LaunchAgents" / (LABEL[part] + ".plist")

    def config_stamps(self):
        config = self.home / ".studiolo-core/node-config.json"
        config_doc = read_json(config)
        need(config_doc.get("coreUrl") == "http://127.0.0.1:8000", "unsupported_node_core_topology")
        _, conn = self.pg_settings()
        hashes = []
        for part in PART:
            p = private(self.plist(part))
            with p.open("rb") as f:
                doc = plistlib.load(f)
            wd = self.current / part / PART[part]
            py = self.base / "runtimes" / part / "bin/python"
            need(py.parent.resolve() == py.parent and py.is_file() and os.access(py, os.X_OK),
                 "runtime_missing")
            interpreter = py.resolve(strict=True)
            bin_stat = interpreter.stat()
            need(bin_stat.st_uid in (0, os.geteuid()) and not bin_stat.st_mode & 0o022
                 and not interpreter.is_relative_to(self.releases), "untrusted_runtime")
            hashes.append(file_sha(interpreter))
            env = doc.get("EnvironmentVariables", {})
            need(isinstance(doc, dict) and doc.get("Label") == LABEL[part]
                 and not any(k in doc for k in ("Program", "RootDirectory", "Sockets", "MachServices", "UserName"))
                 and doc.get("RunAtLoad") is True and doc.get("KeepAlive") is True
                 and doc.get("WorkingDirectory") == str(wd) and isinstance(env, dict)
                 and env.get("PYTHONDONTWRITEBYTECODE") == "1" and not any(
                     k.startswith(("DYLD_", "LD_", "PG")) or k.startswith("PYTHON") and
                     k not in ("PYTHONDONTWRITEBYTECODE", "PYTHON_DOTENV_DISABLED")
                     or k in ("HOME", "__PYVENV_LAUNCHER__") for k in env), "unsupported_launch_job")
            if part == "core":
                args = [str(py), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000",
                        "--no-access-log"]
                url = urlsplit(env.get("DATABASE_URL", ""))
                need(env.get("STUDIOLO_MODE") == "core" and url.scheme == "postgresql+psycopg" and
                     url.hostname == "127.0.0.1" and (url.port or 5432) == int(conn["PGPORT"]) and
                     unquote(url.path) == "/" + conn["PGDATABASE"] and not url.query and not url.fragment,
                     "backup_target_does_not_match_core")
                data = self.home / ".studiolo-core/data"
                blob = Path(env.get("STUDIOLO_SPACE_BLOB_DIR") or data)
                need(env.get("STUDIOLO_DATA_DIR") == str(data) and not data.resolve().is_relative_to(self.base)
                     and blob.is_absolute() and not blob.resolve().is_relative_to(self.base),
                     "mutable_state_in_release")
            else:
                args = [str(py), "-m", "agent_node", "--config", str(config)]
                need(env.get("STUDIOLO_CTL_STATE_DIR") == str(self.state), "runtime_drain_not_configured")
                need(env.get("STUDIOLO_CORE_URL", config_doc["coreUrl"]) == "http://127.0.0.1:8000",
                     "unsupported_node_core_topology")
            need(doc.get("ProgramArguments") == args, "unsupported_launch_job")
            hashes.append(file_sha(p))
        return (*hashes, file_sha(config), file_sha(self.profile_path))

    def compatible(self, part, before, after):
        a, b = self.path(before), self.path(after)
        for root in (a, b):
            self.release(root.name)
        old_deps = sorted(p.name for p in (a / PART[part]).glob("requirements*.txt"))
        new_deps = sorted(p.name for p in (b / PART[part]).glob("requirements*.txt"))
        need(old_deps and old_deps == new_deps and all(file_sha(a / PART[part] / n) == file_sha(
            b / PART[part] / n) for n in old_deps), "runtime_dependencies_changed")
        if part == "core":
            need(all(file_sha(root / "backend/alembic.ini") == file_sha(a / "backend/alembic.ini")
                     for root in (a, b)) and digest_release(a / "backend/migrations") ==
                 digest_release(b / "backend/migrations"), "schema_change_requires_rehearsal")
        else:
            # If a release does not implement the native gate, a replacement
            # could reconnect and accept real work before any health check.
            for root in (a, b):
                need((root / "agent-node/agent_node/maintenance.py").is_file(), "runtime_drain_not_supported")

    def sqlite(self, destination=None):
        """Snapshot known default local stores without modifying/resurrecting them."""
        results = []
        for rel in NODE_FILES:
            p = self.home / rel
            if not p.exists() and not p.is_symlink():
                results.append(None)
                continue
            need(p.resolve() == p and p.is_file(), "unknown_node_store")
            with closing(sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=3)) as src:
                src.execute("PRAGMA trusted_schema=OFF")
                schema = src.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()
                metadata = [src.execute("PRAGMA user_version").fetchone(), src.execute("PRAGMA application_id").fetchone()]
                results.append(sha256(json.dumps([metadata, schema]).encode()).hexdigest())
                if destination is not None:
                    copy = destination / p.name
                    fd = os.open(copy, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                    with closing(sqlite3.connect(copy)) as dst:
                        deadline = time.monotonic() + 65
                        def progress(status, remaining, total):
                            need(time.monotonic() < deadline, "node_store_backup_timeout")
                        src.backup(dst, pages=1024, progress=progress, sleep=0.05)
                        dst.execute("PRAGMA trusted_schema=OFF")
                        need(dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "node_backup_invalid")
                    with copy.open("rb") as f:
                        os.fsync(f.fileno())
        return results
