#!/usr/bin/env python3
"""Studiolo's optional stdio MCP server (Python >=3.10, stdlib only).

Run from the ordinary Hermes profile, NOT the isolated planner. Endpoint, credential,
and HTTP method are installation configuration and cannot be selected by tool arguments.
"""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request


NAMES = frozenset(("ticket_list", "ticket_get", "ticket_create", "ticket_note", "workspace_graph",
                   "workspace_receipts", "workspace_propose"))
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX = 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a credential must never follow a different destination, even on HTTP 307/308


class Failure(Exception):
    pass


def read_private_config(path):
    if not Path(path).is_absolute():
        raise Failure("Absolute private configuration path required")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > 4096:
            raise Failure("Private config must be a small regular file")
        if os.name == "posix" and (st.st_mode & 0o077 or st.st_uid != os.geteuid()):
            raise Failure("Private config must be owner-only (0600)")
        cfg = json.loads(f.read(4097))
    if not isinstance(cfg, dict) or set(cfg) != {"coreUrl", "token"}:
        raise Failure("Invalid private configuration")
    url, token = cfg["coreUrl"], cfg["token"]
    if not isinstance(url, str) or not isinstance(token, str) or not re.fullmatch(
        r"sdt1_[0-9a-f-]{36}\.[0-9a-f-]{36}\.[A-Za-z0-9_-]{43}", token
    ):
        raise Failure("Invalid Core configuration or grant type")
    u = urlsplit(url)
    if (not u.hostname or u.username is not None or u.password is not None or u.path not in ("", "/")
            or u.query or u.fragment or any(ord(c) < 33 or c == '\\' for c in url)):
        raise Failure("Expected fixed Core origin with no credentials, query or path")
    try:
        loopback = ipaddress.ip_address(u.hostname).is_loopback
    except ValueError:
        loopback = False
    # Literal loopback only for TLS-free development; never make production grants travel in cleartext.
    if not (u.scheme == "https" or (u.scheme == "http" and loopback)):
        raise Failure("Use HTTPS or literal loopback")
    return url.rstrip("/") + "/api/v1/agent/dev-tools", token


class Core:
    def __init__(self, cfg_path):
        self.base, self.token = read_private_config(cfg_path)
        self.client = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, name, args=None):
        if name != "catalog" and name not in NAMES:
            raise Failure("Unknown development tool")
        path = "/catalog" if name == "catalog" else "/call/" + name
        data = None if args is None else json.dumps(args, ensure_ascii=False, allow_nan=False).encode()
        request = Request(self.base + path, data=data, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json", "Accept": "application/json",
        })
        try:
            with self.client.open(request, timeout=12) as f:
                raw = f.read(MAX + 1)
                if len(raw) > MAX:
                    raise Failure("Core result exceeds bridge limit")
                return json.loads(raw)
        except HTTPError as e:
            reason = ""
            try:
                code = json.loads(e.read(2048)).get("detail", "")
                if isinstance(code, str) and re.fullmatch(r"[a-z][a-z_]{0,50}", code):
                    reason = ": " + code
            except (ValueError, AttributeError, UnicodeError):
                pass
            raise Failure(f"Core HTTP {e.code}{reason}") from None
        except (URLError, TimeoutError, OSError, ValueError, UnicodeError):
            raise Failure("Core unreachable or invalid JSON; write outcome unknown; retry only with identical requestKey and arguments") from None

    def catalog(self):
        data = self.request("catalog")
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("tools"), list):
            raise Failure("Unsupported Core tool catalog")
        targets = data.get("devWorkspaceIds", [])
        visible = []
        for tool in data["tools"]:
            if not isinstance(tool, dict) or tool.get("name") not in NAMES or not isinstance(tool.get("inputSchema"), dict):
                continue
            desc = str(tool.get("description", ""))
            if tool["name"].startswith("workspace_") and isinstance(targets, list):
                desc += " Allowed workspace IDs: " + ", ".join(str(i) for i in targets[:64])
            visible.append({"name": tool["name"], "inputSchema": tool["inputSchema"], "description": desc})
        return {"tools": visible}


def respond(ident, *, result=None, code=None, message=None):
    out = {"jsonrpc": "2.0", "id": ident}
    if code is None:
        out["result"] = result
    else:
        out["error"] = {"code": code, "message": message}
    # MCP stdio is UTF-8 even when a Windows pipe uses a legacy system code page.
    line = json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8"))
    sys.stdout.buffer.flush()


def serve(core, stream):
    initialized = False
    while raw := stream.readline(MAX + 2):
        if len(raw) > MAX:
            raise Failure("MCP input exceeds limit")
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            respond(None, code=-32700, message="Parse error")
            continue
        if not isinstance(obj, dict) or obj.get("jsonrpc") != "2.0" or not isinstance(obj.get("method"), str):
            respond(None, code=-32600, message="Invalid JSON-RPC request")
            continue
        if "id" not in obj:
            continue
        ident, method, p = obj["id"], obj["method"], obj.get("params", {})
        if type(ident) not in (str, int) or not isinstance(p, dict):
            respond(None, code=-32602, message="Invalid params")
            continue
        try:
            if method == "initialize":
                version = p.get("protocolVersion")
                initialized = True
                result = {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                          "capabilities": {"tools": {}}, "serverInfo": {"name": "studiolo-dev", "version": "1.0"}}
            elif method == "ping":
                result = {}
            elif not initialized:
                respond(ident, code=-32600, message="Initialize first")
                continue
            elif method == "tools/list":
                result = core.catalog()
            elif method == "tools/call":
                name, args = p.get("name"), p.get("arguments", {})
                if not isinstance(name, str) or name not in NAMES or not isinstance(args, dict):
                    respond(ident, code=-32602, message="Unknown tool or invalid arguments")
                    continue
                try:
                    value = core.request(name, args)
                    result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
                except Failure as e:
                    result = {"isError": True, "content": [{"type": "text", "text": str(e)}]}
            else:
                respond(ident, code=-32601, message="Method not found")
                continue
            respond(ident, result=result)
        except Failure as e:
            respond(ident, code=-32603, message=str(e))


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise Failure("Usage: dev_tools_mcp.py ABSOLUTE_PRIVATE_CONFIG")
        serve(Core(sys.argv[1]), sys.stdin.buffer)
    except (OSError, Failure, ValueError, TypeError, UnicodeError):
        # In particular, never log configuration contents, headers, or raw exception strings.
        print("Studiolo MCP stopped: check the private config, permissions and protocol.", file=sys.stderr)
        sys.exit(1)
