"""Private installation config and fixed-origin JSON transport for Studiolo MCP (stdlib only)."""
from __future__ import annotations

from http.client import HTTPException
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request


MAX = 1024 * 1024
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
TOKEN = {"core": re.compile(rf"sdt1_{_UUID}\.{_UUID}\.[A-Za-z0-9_-]{{43}}"),
         "local": re.compile(r"na_live_[A-Za-z0-9_-]{43}")}
# Return actionable codes, never text, URLs, headers, validation inputs or unknown error bodies.
ERROR_CODES = frozenset({
    "agent_disabled", "conflict", "unsupported_action", "dev_agent_tools_disabled", "dev_tool_request_changed", "graph_revision_conflict",
    "idempotency_conflict", "invalid_dev_grant", "invalid_ticket_transition", "invalid_tool_arguments",
    "link_requires_ticket_read", "local_only", "not_found", "permission_denied", "proposal_node_already_exists",
    "scope_denied", "stale_generation", "ticket_event_request_conflict", "ticket_not_found",
    "ticket_request_conflict", "ticket_revision_changed", "unauthorized", "validation_error",
    "workspace_archived", "workspace_generation_not_found", "workspace_not_found",
})


class Failure(Exception):
    """Only curated messages from the bridge should reach the client."""


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate JSON member")
        obj[key] = value
    return obj


def _invalid_constant(value):
    raise ValueError("Invalid JSON number")


def _number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _load_json(value):
    return json.loads(value, object_pairs_hook=_unique, parse_float=_number, parse_constant=_invalid_constant)


def decode(raw):
    # Strict UTF-8 on the wire, including Windows pipes, not automatic UTF-16/32 detection.
    return _load_json(raw.decode("utf-8"))


def origin(value):
    if (not isinstance(value, str) or not value.isascii() or
            any(ord(c) < 33 or ord(c) == 127 or c in "\\?#%" for c in value)):
        raise Failure("Expected a fixed origin without credentials, query or path")
    try:
        u = urlsplit(value)
        host, port = u.hostname, u.port  # accessing the port also validates its range
        if (not host or u.username is not None or u.password is not None or u.path not in ("", "/")
                or port == 0 or not re.fullmatch(r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::[0-9]{1,5})?", u.netloc)):
            raise Failure("Expected a fixed origin without credentials, query or path")
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not (u.scheme == "https" or (u.scheme == "http" and loopback)):
            raise Failure("Use HTTPS or literal loopback HTTP")
    except ValueError:
        raise Failure("Invalid configured origin") from None
    return value.rstrip("/")


def read_private_config(path):
    if not Path(path).is_absolute():
        raise Failure("Absolute private configuration path required")
    # Include O_BINARY for Windows; ACLs must be set by the installer on that platform.
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    with os.fdopen(os.open(path, flags), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > 4096:
            raise Failure("Private config must be a small regular file")
        if os.name == "posix" and (st.st_mode & 0o077 or st.st_uid != os.geteuid()):
            raise Failure("Private config must be owner-only (0600)")
        raw = f.read(4097)
        if len(raw) > 4096:
            raise Failure("Private config exceeds limit")
    # Keep the original private-file encoding support (including Windows PowerShell BOM).
    # Only protocol/HTTP wire bytes are required to be UTF-8.
    cfg = _load_json(raw)
    if isinstance(cfg, dict) and set(cfg) == {"coreUrl", "token"}:
        cfg = {"core": {"url": cfg["coreUrl"], "token": cfg["token"]}}
    if not isinstance(cfg, dict) or not cfg or cfg.keys() - (TOKEN.keys() | {"ops"}):
        raise Failure("Expected a configured core, local or ops group")
    result = {}
    for group, entry in cfg.items():
        if group == "ops":
            if (not isinstance(entry, dict) or set(entry) != {"readOnly", "operatorUid"}
                    or entry["readOnly"] is not True or type(entry["operatorUid"]) is not int
                    or not 0 < entry["operatorUid"] <= 2**31 - 1):
                raise Failure("Ops requires an explicit non-root operator UID and read-only mode")
            result[group] = (entry["operatorUid"],)
            continue
        if not isinstance(entry, dict) or entry.keys() != {"url", "token"}:
            raise Failure("Invalid connection configuration")
        token = entry["token"]
        if not isinstance(token, str) or not TOKEN[group].fullmatch(token):
            raise Failure("Wrong credential type for configured connection")
        result[group] = (origin(entry["url"]), token)
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never re-send an authorization header or a write, even to the same origin


class FixedHTTP:
    def __init__(self, origin, token, label):
        self._origin, self._token, self.label = origin, token, label
        self._client = build_opener(ProxyHandler({}), NoRedirect())

    def json(self, path, payload=None):
        # Paths come exclusively from product adapter code. No urljoin, absolute URL, query or dot segments.
        if not re.fullmatch(r"/[A-Za-z0-9_/-]+", path) or "//" in path:
            raise Failure("Invalid internal route")
        try:
            body = None if payload is None else json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (UnicodeError, ValueError, RecursionError):
            raise Failure("Invalid tool arguments") from None
        req = Request(self._origin + path, data=body, headers={
            "Authorization": "Bearer " + self._token, "Content-Type": "application/json", "Accept": "application/json",
        })
        try:
            with self._client.open(req, timeout=3 if payload is None else 12) as f:
                raw = f.read(MAX + 1)
            if len(raw) > MAX:
                raise Failure(self.label + " result exceeds bridge limit")
            return decode(raw)
        except HTTPError as exc:
            reason = ""
            try:
                error = decode(exc.read(2048)).get("detail")
                code = error.get("code") if isinstance(error, dict) else error
                if isinstance(code, str) and code in ERROR_CODES:
                    reason = ": " + code
            except (AttributeError, ValueError, RecursionError, OSError, HTTPException):
                pass
            finally:
                exc.close()
            raise Failure(f"{self.label} HTTP {exc.code}{reason}") from None
        except (URLError, OSError, HTTPException, ValueError, RecursionError):
            message = self.label + " unavailable or invalid JSON"
            if payload is not None:
                key = "requestKey" if self.label == "Core" else "actionId"
                message += f"; if writing, outcome unknown: retry only with identical {key} and arguments"
            raise Failure(message) from None
