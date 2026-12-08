"""Operator-only transactional code switches. No background or MCP write entry point."""
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import secrets
import sys
import time

from .launch import Launch
from .managed import Block, Layout, PART, atomic, file_sha, fsync_dir, need, private, read_json, remove


def _reason(exc):
    if isinstance(exc, Block):
        return str(exc)
    # Never forward library exception text, paths, subprocess output or a DSN.
    from .pg import PgError
    if isinstance(exc, PgError):
        import re
        code = str(exc)
        return code if re.fullmatch(r"[a-z][a-z_]{2,70}", code) else "postgres_verification_failed"
    return "deployment_evidence_unavailable"


def _layout():
    need(sys.platform == "darwin" and os.geteuid() != 0, "requires_macos_login_user")
    import pwd
    return Layout(Path(pwd.getpwuid(os.geteuid()).pw_dir))


def _pg(layout):
    from .pg import Backup
    return Backup(*layout.pg_settings(), layout.backups)


def managed_revision(component):
    if component not in PART:
        return None
    try:
        return _layout().active(component)
    except Exception:
        return None


def managed_db_observation():
    try:
        layout = _layout()
        # An optional designated observer can see only narrow read telemetry.
        # Never use the backup role or open launch plists/node configuration here.
        from .pg import Backup
        pg = Backup(*layout.pg_settings(observer=True), layout.backups)
        need(pg.observer_safe(), "observer_role_not_restricted")
        stamp = pg.heartbeat(layout.node_id)
        return {"revision": pg.schema(),
                "node_last_seen": datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else None,
                "node_connected": bool(stamp and 0 <= time.time() - stamp <= 75)}
    except Exception:
        return {"revision": None, "node_last_seen": None, "node_connected": None}


def _plan(layout, op, target, ref):
    need(op in ("upgrade", "rollback"), "invalid_operation")
    need(file_sha(layout.profile_path) == layout.profile_digest, "confirmed_plan_changed")
    parts = list(PART) if target == "both" and op == "upgrade" else [target]
    need(all(p in PART for p in parts), "invalid_target")
    need(not (layout.state / "transaction.json").exists() and
         not (layout.state / "maintenance.request").exists(), "maintenance_already_pending")
    layout.cache.clear()
    before = {p: layout.active(p) for p in PART}
    history_path = layout.state / "history.json"
    history = read_json(history_path) if history_path.exists() else {}
    if op == "upgrade":
        revision = layout.resolve(ref)
    else:
        h = history.get(target) or {}
        need(h.get("to") == before[target], "no_verified_rollback_record")
        revision = layout.resolve(h.get("from"))
    layout.release(revision)
    after = {**before, **{p: revision for p in parts}}
    changes = [p for p in parts if before[p] != after[p]]
    for p in changes:
        layout.compatible(p, before[p], after[p])
    # A Core restart also disconnects its Node. Protect even a Core-only upgrade.
    need((layout.path(before["node"]) / "agent-node/agent_node/maintenance.py").is_file(),
         "runtime_drain_not_supported")
    head = layout.release(before["core"])["schema_head"]
    need(head == layout.release(after["core"])["schema_head"], "schema_change_requires_rehearsal")
    return {"op": op, "target": target, "ref": ref, "resolved": revision, "before": before,
            "after": after, "changes": changes, "head": head, "history": history}


def _live_checks(layout, host, pg, plan):
    stamps = layout.config_stamps()
    for part in PART:
        host.loaded_config(part)
    need(pg.schema() == plan["head"], "observed_schema_not_compatible")
    if "core" in plan["changes"]:
        need(pg.only_node(layout.node_id), "other_or_unverified_nodes")
    host.core(plan["before"]["core"])
    host.live("node", plan["before"]["node"])
    return stamps


def preflight(target, to):
    """No locks/files, migrations, gate requests, external fetches, dumps or restarts."""
    out = {"target": target if target in ("core","node","both") else None, "requested_revision": None,
           "resolved_revision": None, "current": {}, "blockers": [], "ok": False}
    try:
        from .managed import SHA, TAG
        if isinstance(to, str) and (SHA.fullmatch(to) or TAG.fullmatch(to)):
            out["requested_revision"] = to
        layout = _layout()
        plan = _plan(layout, "upgrade", target, to)
        out.update(ok=True, resolved_revision=plan["resolved"], current=plan["before"], changes=plan["changes"],
                   remaining_checks=["local_tty_confirmation","live_jobs_db_schema_and_configuration","continuous_node_drain","verified_backup",
                                     "post_restart_health_and_heartbeat"] if plan["changes"] else [])
    except Exception as exc:
        out["blockers"] = [_reason(exc)]
    return out


@contextmanager
def _lock(layout):
    import fcntl
    p = layout.state / "controller.lock"
    fd = os.open(p, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        private(p)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Block("controller_busy") from None
        yield
    finally:
        os.close(fd)


def _local_tty(plan):
    # No stdin/stdout redirection, --yes, env override, MCP confirmation token
    # or unattended pipe stands in for the interactive foreground operator.
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    phrase = f"{plan['op']} {plan['target']} {plan['resolved']}"
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
        with os.fdopen(fd, "rb", buffering=0) as tty:
            if os.tcgetpgrp(fd) != os.getpgrp():
                return False
            lines = [f"{p}: {plan['before'][p]} -> {plan['after'][p]}" for p in plan["changes"]]
            lines += ["Node admissions will pause. Local backup files are private but not encrypted by this tool.",
                      "Use protected storage. No automatic database restore.",
                      "Type exactly to continue: " + phrase, ""]
            os.write(fd, "\n".join(lines).encode())
            return tty.readline(160).rstrip(b"\r\n") == phrase.encode("ascii")
    except (OSError, ValueError):
        return False


def execute(layout, host, pg, op, target, ref, confirm):
    """Internal harness; the public CLI always supplies the real local TTY guard."""
    plan = _plan(layout, op, target, ref)
    if not plan["changes"]:
        return {"ok": True, "result": "already_current_on_disk", "runtime_verified": False, "target": target, "revision": plan["resolved"]}
    need(confirm(plan), "local_confirmation_required")
    with _lock(layout):
        fresh = _plan(layout, op, target, ref)
        need(fresh == plan, "confirmed_plan_changed")
        pg = _pg(layout) if pg is None else pg
        plan["stamps"] = _live_checks(layout, host, pg, plan)
        return _transaction(layout, host, pg, plan)


def _transaction(l, host, pg, plan):
    nonce = secrets.token_hex(16)
    request = l.state / "maintenance.request"
    journal = l.state / "transaction.json"
    before, after, changes = plan["before"], plan["after"], plan["changes"]
    h = plan["history"]
    known_node = before["node"]
    touched, pg_fingerprint, sqlite_schema, finished = [], None, None, False
    tx = {"op": plan["op"], "target": plan["target"], "nonce": nonce, "from": before,
          "to": after, "changes": changes, "head": plan["head"]}
    def step(name):
        tx["phase"] = name
        atomic(journal, tx)

    def check_profile():
        need(l.config_stamps() == plan["stamps"], "deployment_configuration_changed")
        l.cache.clear()
        for revision in set(before.values()) | set(after.values()):
            l.release(revision)

    def unchanged():
        check_profile()
        if "core" in changes:
            need(pg.schema() == plan["head"] and pg.schema_fingerprint() == pg_fingerprint,
                 "schema_changed_manual_recovery")
            need(pg.only_node(l.node_id), "other_or_unverified_nodes")
        if "node" in changes:
            need(l.sqlite() == sqlite_schema, "node_store_changed_manual_recovery")

    def switch(part, new, old):
        nonlocal known_node
        check_profile()
        # Stop a loaded job (KeepAlive=true) only after the daemon itself has
        # fenced admissions; later bootstrap exactly its verified saved plist.
        current = l.active(part)
        need(current == old, "component_changed_concurrently")
        if part == "node":
            host.core(l.active("core"))
        host.fenced(nonce, known_node, pg)
        host.live(part, old)
        step("stopping_" + part)
        if part not in touched:
            touched.append(part)
        host.bootout(part)
        step("switching_" + part)
        l.switch(part, new)
        step("starting_" + part)
        start = time.time()
        host.bootstrap(part)
        if part == "core":
            host.wait_core(new)
            # The same enrolled Node must reconnect under the same maintenance lease,
            # before proceeding to Node even if both upgrades are one command.
            host.fenced(nonce, known_node, pg, after=start)
        else:
            known_node = new
            host.fenced(nonce, new, pg, after=start)
        unchanged()

    def recover():
        nonlocal known_node
        unchanged()  # No down migrations, database restores, or blind pointer flips.
        for part in PART:  # Core health must precede bringing Node up.
            if part not in touched:
                continue
            step("recovering_" + part)
            current = l.active(part)
            need(current in (before[part], after[part]), "component_changed_concurrently")
            pid = host.pid(part)
            if pid is not None:
                host.live(part, current)
                if current != before[part]:
                    if part == "node":
                        host.fenced(nonce, current, pg)
                    else:
                        node_pid = host.pid("node")
                        if node_pid is not None:
                            host.fenced(nonce, l.active("node"), pg)
                        else:
                            need("node" in touched, "node_quiescence_unverified")
                    host.bootout(part)
                    pid = None
            if current != before[part]:
                l.switch(part, before[part])
            start = time.time()
            if pid is None:
                host.bootstrap(part)
            if part == "core":
                host.wait_core(before["core"])
                if "node" not in touched:
                    host.fenced(nonce, before["node"], pg, after=start)
            else:
                known_node = before["node"]
                host.fenced(nonce, known_node, pg, after=start)
            unchanged()
        host.wait_core(before["core"])
        host.fenced(nonce, before["node"], pg, after=time.time())
        need(all(l.active(p) == before[p] for p in PART), "rollback_unverified")

    step("requesting_node_drain")
    try:
        atomic(request, {"nonce": nonce})
        host.fenced(nonce, known_node, pg)
        step("verifying_backups")
        if "core" in changes:
            pg_fingerprint = pg.schema_fingerprint()
            archive = pg.verify(plan["head"])
            # Never mistake an unverified archive or another directory for the verified backup.
            need(isinstance(archive, Path) and archive.parent == l.backups, "backup_invalid")
            private(archive)
            tx["postgres_backup"] = archive.name
        if "node" in changes:
            node_backup = l.backups / ("node-" + nonce)
            node_backup.mkdir(mode=0o700)
            sqlite_schema = l.sqlite(node_backup)
            fsync_dir(node_backup)
            tx["node_backup"] = node_backup.name
        tx["schema_fingerprint"] = pg_fingerprint
        tx["node_schema"] = sqlite_schema
        step("backup_verified")
        unchanged()
        if plan["op"] == "rollback":
            old = h[plan["target"]]
            need(("core" not in changes or old.get("schema_fingerprint") == pg_fingerprint)
                 and ("node" not in changes or old.get("node_schema") == sqlite_schema),
                 "rollback_schema_evidence_changed")
        # With a single request (--target both), never touch Node if Core fails.
        for part in changes:
            switch(part, after[part], before[part])
        check_profile()
        host.core(after["core"])
        host.fenced(nonce, after["node"], pg)
        updated = dict(h)
        for part in changes:
            if plan["op"] == "rollback":
                del updated[part]
            else:
                updated[part] = {"from": before[part], "to": after[part],
                                 "schema_fingerprint": pg_fingerprint if part == "core" else None,
                                 "node_schema": sqlite_schema if part == "node" else None}
        step("verified")
        # Once the result is verified, failures saving/reporting history must NOT reapply old code.
        finished = True
        atomic(l.state / "history.json", updated)
        remove(request)
        remove(journal)
        return {"ok": True, "result": "verified", "target": plan["target"], "revision": plan["resolved"],
                "changed": changes, "backup": {k:v for k,v in tx.items() if k.endswith("_backup")}}
    except (Exception, KeyboardInterrupt) as exc:
        code = _reason(exc)
        if not touched and not finished:
            # No service or pointer was changed. Release only our exact gate.
            if request.exists():
                need(read_json(request).get("nonce") == nonce, "unexpected_maintenance_lease")
                remove(request)
            remove(journal)
            return {"ok": False, "error": code, "recovery": "no_service_changed"}
        if not finished:
            try:
                recover()
                remove(request)
                remove(journal)
                return {"ok": False, "error": code, "recovery": "previous_code_verified"}
            except (Exception, KeyboardInterrupt):
                pass
        # Incomplete/uncertain transition: durable evidence and quiescence are
        # deliberately left in place. Never toggle the gate to hide an error.
        return {"ok": False, "error": code, "recovery": "manual_recovery_required",
                "journal": "transaction.json", "backup": {k:v for k,v in tx.items() if k.endswith("_backup")}}


def _apply(op, target, to):
    try:
        l = _layout()
        return execute(l, Launch(l), None, op, target, to, _local_tty)
    except (Exception, KeyboardInterrupt) as exc:
        return {"ok": False, "error": _reason(exc)}


def apply_upgrade(target, to):
    return _apply("upgrade", target, to)


def apply_rollback(target):
    return _apply("rollback", target, None)
