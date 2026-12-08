"""Opt-in, local operator diagnostics: a closed stdio capability, not a CLI/shell proxy."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys

# When invoked with -I -S as the read worker, no sibling, cwd or user site path is imported.
if __name__ != "__main__":
    from studiolo_transport import Failure, decode, read_private_config


_HERE = Path(__file__).resolve()
_OPS = _HERE.parents[2] / "ops"
_PKG = _OPS / "studioloctl"
_SEMVER = r"(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})"
_SHA = r"[0-9a-f]{40}"
_RUNTIME = rf"v?{_SEMVER}(?:-(?:alpha|beta|rc)(?:\.(?:0|[1-9][0-9]{{0,8}}))?)?"
_DB_REV = r"(?:[0-9]{4}_[a-z][a-z0-9_]{0,55}|[0-9a-f]{12})"
_PIN = rf"(?:v{_SEMVER}|{_SHA})"
_TARGETS = ("core", "node", "both")
_EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}
_PLAN = {"type": "object", "properties": {
    "target": {"type": "string", "enum": list(_TARGETS)},
    "to": {"type": "string", "maxLength": 40, "pattern": f"^{_PIN}$"},
}, "required": ["target", "to"], "additionalProperties": False}
_TOOLS = {
    "core_status": ("Inspect this operator host's Core. Checkout and verified running versions are separate.", _EMPTY),
    "node_status": ("Inspect this operator host's Node, including whether heartbeat evidence is known.", _EMPTY),
    "deployment_doctor": ("Read local Core/Node deployment checks. Unknown evidence is not success.", _EMPTY),
    "upgrade_plan": ("Check an exact local release tag or commit without changing anything. Never executes an upgrade.", _PLAN),
}
OPS_NAMES = frozenset(_TOOLS)
_MAX_OUTPUT = 16384
_REMAINING = ("local_tty_confirmation", "live_jobs_db_schema_and_configuration", "continuous_node_drain",
              "verified_backup", "post_restart_health_and_heartbeat")
_ENUMS = {
    "launch_state": {"running", "stopped", "unknown", "unsupported"},
    "layout": {"legacy", "managed", "unknown"},
    "version_source": {"loopback_http", "managed_process", "unknown"},
    "health": {"healthy", "unhealthy", "unknown", "not_applicable"},
    "heartbeat": {"fresh", "stale", "unknown", "not_applicable"},
    "core_link": {"loopback_connected", "unknown", "not_applicable"},
}
# Unknown vendor text is reduced to one fixed code, never returned verbatim.
_CHECK_CODES = frozenset({
    "not_macos", "unrecognized_launch_profile", "deployment_directory_unavailable", "launch_job_unavailable",
    "launch_profile_mismatch", "service_stopped", "launch_state_unverified", "process_directory_mismatch",
    "managed_release_unverified", "loopback_listener_unverified", "core_health_unavailable",
    "service_changed_during_probe", "running_version_unavailable", "database_revision_unavailable",
    "node_heartbeat_unknown", "node_heartbeat_stale", "host_observation_unavailable",
    "invalid_upgrade_request", "legacy_layout_not_managed", "managed_preflight_blocked",
    "plan_evidence_incomplete", "managed_preflight_unavailable", "deployment_evidence_unavailable",
    "requires_macos_login_user", "legacy_or_unenrolled", "unsafe_enrollment_path", "insecure_enrollment",
    "metadata_invalid", "unsupported_profile", "invalid_pins", "invalid_node_identity", "release_not_pinned",
    "invalid_target_ref", "invalid_release", "invalid_release_pin", "invalid_release_layout",
    "unsafe_release_entry", "mutable_release_entry", "release_digest_mismatch", "unsupported_migration_graph",
    "release_schema_head_mismatch", "unmanaged_service_pointer", "maintenance_already_pending",
    "runtime_dependencies_changed", "runtime_drain_not_supported", "schema_change_requires_rehearsal",
    "invalid_target", "no_verified_rollback_record", "other_check_failed", "other_warning",
})


def _arguments(name, args):
    if name not in OPS_NAMES or not isinstance(args, dict):
        raise ValueError
    if name == "upgrade_plan":
        if (set(args) != {"target", "to"} or args["target"] not in _TARGETS
                or not isinstance(args["to"], str) or not re.fullmatch(_PIN, args["to"])):
            raise ValueError
        return (args["target"], args["to"])
    if args:
        raise ValueError
    return ()


def _codes(values, unknown):
    if not isinstance(values, list) or len(values) > 64:
        raise ValueError
    result = []
    for code in values:
        safe = code if isinstance(code, str) and code in _CHECK_CODES else unknown
        if safe not in result:
            result.append(safe)
    return result


def _base(raw, op):
    if (not isinstance(raw, dict) or type(raw.get("schema")) is not int or raw["schema"] != 1
            or raw.get("operation") != op or type(raw.get("ok")) is not bool):
        raise ValueError
    if raw["ok"] and raw.get("blockers"):
        raise ValueError
    return {"schema": 1, "operation": op, "ok": raw["ok"],
            "blockers": _codes(raw.get("blockers", []), "other_check_failed"),
            "warnings": _codes(raw.get("warnings", []), "other_warning")}


def _sha(value):
    return value if isinstance(value, str) and re.fullmatch(_SHA, value) else None


def _status(name, raw):
    out = _base(raw, name)
    component = name.split("_", 1)[0]
    if raw.get("component") != component:
        raise ValueError
    out["component"] = component
    for k, allowed in _ENUMS.items():
        value = raw.get(k, "unknown")
        if not isinstance(value, str) or value not in allowed:
            raise ValueError
        out[k] = value
    version = raw.get("runtime_version")
    out["runtime_version"] = version if isinstance(version, str) and re.fullmatch(_RUNTIME, version) else None
    out["runtime_revision"] = _sha(raw.get("runtime_revision"))
    out["checkout_revision"] = _sha(raw.get("checkout_revision"))
    native_db = raw.get("database_revision")
    out["database_revision_known"] = (raw.get("database_revision_known") is True
                                      or isinstance(native_db, str) and bool(re.fullmatch(_DB_REV, native_db)))
    if out["ok"] and (out["launch_state"] != "running" or out["layout"] == "unknown"
                      or (component == "core" and out["health"] != "healthy")):
        raise ValueError
    return out


def _project(operation, args, raw):
    """Positive response schema; never pass even a successful native result, exception or log through."""
    if operation in ("core_status", "node_status"):
        return _status(operation, raw)
    if operation not in ("deployment_doctor", "upgrade_plan"):
        raise ValueError
    both = ("core", "node")
    targets = both if operation == "deployment_doctor" or args[0] == "both" else (args[0],)
    result = _base(raw, operation)
    observed = raw.get("components", {})
    if not isinstance(observed, dict):
        raise ValueError
    result["components"] = {c: _status(c + "_status", observed[c])
                            for c in both if c in observed}
    # Even a single-component switch fences Node admissions. Inspect dependencies; only
    # explicitly requested components may occur in "changes".
    if result["ok"]:
        rows = result["components"]
        if (set(rows) != {"core", "node"} or not all(r["ok"] for r in rows.values())
                or not rows["core"]["database_revision_known"] or rows["node"]["heartbeat"] != "fresh"):
            raise ValueError
    if operation == "upgrade_plan":
        if (raw.get("target") != args[0] or raw.get("requested_revision") != args[1]
                or raw.get("dry_run") is not True):
            raise ValueError
        current = raw.get("current", {})
        if not isinstance(current, dict):
            raise ValueError
        result.update(target=args[0], requested_revision=args[1], dry_run=True,
                      resolved_revision=_sha(raw.get("resolved_revision")),
                      current={c: _sha(current[c]) for c in both if c in current})
        changes, remaining = raw.get("changes", []), raw.get("remaining_checks", [])
        if (not isinstance(changes, list) or len(changes) > 2 or any(c not in targets for c in changes)
                or not isinstance(remaining, list) or len(remaining) > len(_REMAINING)
                or any(c not in _REMAINING for c in remaining)):
            raise ValueError
        result.update(changes=list(dict.fromkeys(changes)), remaining_checks=list(dict.fromkeys(remaining)))
        if result["ok"] and (not result["resolved_revision"] or (_sha(args[1]) and args[1] != result["resolved_revision"])
                             or set(result["current"]) != set(both)
                             or set(changes) != {c for c in targets if result["current"][c] != result["resolved_revision"]}
                             or set(remaining) != (set(_REMAINING) if changes else set())
                             or any(not result["current"][c] or not result["components"][c]["ok"]
                                    or result["current"][c] != result["components"][c]["runtime_revision"]
                                    or result["components"][c]["layout"] != "managed" for c in both)):
            raise ValueError
    return result


def _trusted(path, uid, directory=False):
    """Protect the selected code/authority against substitution by other local principals."""
    for item in (path, *path.parents):
        info = item.lstat()
        is_dir = directory or item != path
        if not (stat.S_ISDIR(info.st_mode) if is_dir else stat.S_ISREG(info.st_mode)):
            raise ValueError
        if info.st_uid not in (0, uid):
            raise ValueError
        # A system sticky tmp parent protects a child owned by the trusted UID.
        if info.st_mode & 0o022 and not (is_dir and info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise ValueError


class Ops:
    def __init__(self, uid, config_path):
        self.uid, self.config_path = uid, config_path

    def _authority(self):
        try:
            # Windows ACLs, elevated identities, interactive shell profiles and remote credentials
            # are not an operator identity for this native macOS maintenance adapter.
            if (os.name != "posix" or not sys.flags.isolated or self.uid <= 0
                    or os.geteuid() != self.uid or os.getuid() != self.uid or os.getegid() != os.getgid()
                    or not self.config_path):
                raise ValueError
            cfg = Path(self.config_path)
            _trusted(cfg, self.uid)
            if read_private_config(cfg).get("ops") != (self.uid,):
                raise ValueError
            _trusted(_HERE, self.uid)
            _trusted(_PKG / "host.py", self.uid)
            # The read implementation may use bundled Python siblings. No path comes from MCP.
            for path in (*_OPS.glob("studioloctl.*"), *_PKG.iterdir()):
                if path.suffix in (".py", ".pyc", ".so", ".pyd"):
                    _trusted(path, self.uid)
        except (Failure, OSError, TypeError, ValueError, RecursionError):
            raise Failure("Local read-only operator profile unavailable or revoked") from None

    def catalog(self):
        self._authority()
        return {"tools": [{"name": n, "description": desc, "inputSchema": schema, "annotations": {
            "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False,
        }} for n, (desc, schema) in _TOOLS.items()]}

    def request(self, name, args):
        try:
            argv = _arguments(name, args)
        except (TypeError, ValueError):
            raise Failure("Invalid read-only deployment tool arguments") from None
        self._authority()
        try:
            import pwd  # the bridge still supports Windows for Core/Local
            env = {"HOME": pwd.getpwuid(self.uid).pw_dir, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
            # Dedicated, immutable read entrypoint: in particular there is no parser for an apply
            # command here. No stdin, network token, PYTHONPATH, test fixture, or caller's env/cwd.
            cmd = [sys.executable, "-I", "-B", "-S", "-X", "pycache_prefix=/dev/null", str(_HERE), name, *argv]
            with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  close_fds=True, start_new_session=True, cwd="/", env=env) as proc:
                try:
                    raw, _ = proc.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    # Read probes (e.g. git) must not outlive the observation indefinitely.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                    raise
                if proc.returncode or len(raw) > _MAX_OUTPUT:
                    raise ValueError
            return _project(name, argv, decode(raw))
        except (OSError, KeyError, TypeError, ValueError, RecursionError, subprocess.SubprocessError):
            raise Failure("Local deployment observation unavailable") from None


def _worker(argv):
    # This process is never given a terminal or the private MCP config. Its only stdout is an
    # already-projected bounded message; native subprocess output and errors cannot leak through.
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode and os.name == "posix"
            and os.getuid() == os.geteuid() != 0 and argv):
        return 2
    operation = argv[0]
    params = {"target": argv[1], "to": argv[2]} if operation == "upgrade_plan" and len(argv) == 3 else {}
    if list(_arguments(operation, params)) != argv[1:]:
        return 2
    with os.fdopen(os.dup(1), "wb") as output, open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        sys.path.append(str(_OPS))
        from studioloctl import host
        if operation == "core_status":
            raw = host.component_status("core")
        elif operation == "node_status":
            raw = host.component_status("node")
        elif operation == "deployment_doctor":
            raw = host.doctor()
        elif operation == "upgrade_plan":
            raw = host.upgrade_plan(params["target"], params["to"])
        else:
            return 2
        safe = json.dumps(_project(operation, tuple(argv[1:]), raw), allow_nan=False).encode("ascii")
        if len(safe) > _MAX_OUTPUT:
            return 2
        output.write(safe)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(_worker(sys.argv[1:]))
    except Exception:
        # Never print provider errors, controls, paths, addresses, credentials or raw checks.
        sys.exit(2)
