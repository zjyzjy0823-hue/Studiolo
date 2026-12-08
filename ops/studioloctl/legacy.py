"""Optional read telemetry for the known pre-managed Mac jobs.

Only an independently configured, local restricted observer can supply heartbeat.
The production environment, Node configuration/token and normal password files
are not a fallback. These observations never establish upgrade eligibility.
"""
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from .pg import Backup, PgError
from .managed import PGBIN, PGNAME


def _private(path, directory):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    return (kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
            and (directory or info.st_nlink == 1))


class _Observer(Backup):
    def _sql(self, sql, **kwargs):
        return super()._sql(sql, **{**kwargs, "timeout": 4})

    def single_heartbeat(self, node_id):
        if not isinstance(node_id, str) or str(UUID(node_id)) != node_id:
            raise PgError("invalid_node_identity")
        data = self._sql(
            "SELECT CASE WHEN count(*)=1 THEN "
            "max(extract(epoch FROM last_seen_at)) FILTER "
            f"(WHERE id='{node_id}' AND runtime_status='online') END "
            "FROM public.agent_nodes WHERE revoked_at IS NULL;"
        ).strip()
        if not data:
            return None
        stamp = float(data)
        return stamp if math.isfinite(stamp) and stamp >= 0 else None

    def _env(self, conn=None, readonly=True):
        env = super()._env(conn, readonly)
        env["PGOPTIONS"] += " -c statement_timeout=2000 -c lock_timeout=1000"
        return env


def observer(home):
    base = home / ".studiolo/ctl-legacy-observer"
    profile = base / "profile.json"
    pgpass = base / "pgpass"
    try:
        if (base.resolve(strict=True) != base or not _private(base, True)
                or not _private(profile, False) or not _private(pgpass, False)):
            return None
        with os.fdopen(os.open(profile, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                return None
            raw = handle.read(4097)
        if len(raw) > 4096:
            return None
        cfg = json.loads(raw)
        if not isinstance(cfg, dict) or set(cfg) != {"node_id", "bin_dir", "port", "database", "user"}:
            return None
        if (not isinstance(cfg["node_id"], str) or str(UUID(cfg["node_id"])) != cfg["node_id"]
                or type(cfg["port"]) is not int or not 1 <= cfg["port"] <= 65535
                or not all(isinstance(cfg[k], str) and PGNAME.fullmatch(cfg[k]) for k in ("database", "user"))):
            return None
        root = str(home / "Applications/Postgres.app/Contents/Versions")
        app_bin = isinstance(cfg["bin_dir"], str) and re.fullmatch(
            re.escape(root) + r"/(?:14|15|16|17|18)/bin", cfg["bin_dir"])
        if not isinstance(cfg["bin_dir"], str) or not (app_bin or PGBIN.fullmatch(cfg["bin_dir"])):
            return None
        if app_bin:
            psql = Path(cfg["bin_dir"]) / "psql"
            if not stat.S_ISREG(psql.lstat().st_mode):
                return None
            for part in (home / "Applications", *pg_parents(home, cfg["bin_dir"])):
                info = part.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                        or info.st_mode & 0o022):
                    return None
        db = _Observer(cfg["bin_dir"], {
            "PGHOST": "127.0.0.1", "PGPORT": str(cfg["port"]), "PGDATABASE": cfg["database"],
            "PGUSER": cfg["user"], "PGPASSFILE": str(pgpass),
        }, base)
        if not db.observer_safe():
            return None
        result = {}
        try:
            result["revision"] = db.schema()
        except PgError:
            pass
        # Without an unambiguous enrolled Node, no heartbeat is attributed.
        try:
            stamp = db.single_heartbeat(cfg["node_id"])
            if stamp is not None:
                result["node_last_seen"] = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
        except (PgError, OSError, ValueError, OverflowError):
            pass
        return result
    except (OSError, ValueError, OverflowError, RecursionError, PgError):
        return None


def pg_parents(home, path):
    current = home / "Applications"
    for name in path.removeprefix(str(current) + "/").split("/"):
        current /= name
        yield current
