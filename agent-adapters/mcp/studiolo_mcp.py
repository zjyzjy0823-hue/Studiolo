#!/usr/bin/env python3
"""Studiolo scoped MCP server, stdio, Python >= 3.10. No SDK or server on the network."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from uuid import UUID

# -I deliberately ignores the cwd, PYTHONPATH *and* the script directory. Allow bundled siblings
# in this admin-installed directory only, not modules in the workspace where an agent is running.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from studiolo_transport import Failure, FixedHTTP, MAX, decode, read_private_config
    from studiolo_local import LOCAL_NAMES, Local
    from studiolo_ops import OPS_NAMES, Ops
finally:
    sys.path.pop(0)


CORE_NAMES = frozenset((
    "ticket_list", "ticket_get", "ticket_create", "ticket_note", "ticket_start", "ticket_defer",
    "ticket_resolve", "ticket_reopen", "ticket_set_labels", "workspace_graph", "workspace_receipts", "workspace_propose",
))
NAMES = CORE_NAMES | LOCAL_NAMES | OPS_NAMES
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def workspace_ids(values):
    if not isinstance(values, list) or len(values) > 64:
        return []
    try:
        return [str(UUID(v)) for v in values if isinstance(v, str)]
    except ValueError:
        return []


class Core:
    def __init__(self, origin, token):
        self.http = FixedHTTP(origin, token, "Core")

    def catalog(self):
        data = self.http.json("/api/v1/agent/dev-tools/catalog")
        if (not isinstance(data, dict) or type(data.get("version")) is not int or
                data["version"] != 1 or not isinstance(data.get("tools"), list)):
            raise Failure("Unsupported Core tool catalog")
        targets = workspace_ids(data.get("devWorkspaceIds"))
        visible = {}
        for tool in data["tools"]:
            if not isinstance(tool, dict):
                continue
            name, schema, desc = tool.get("name"), tool.get("inputSchema"), tool.get("description", "")
            if (not isinstance(name, str) or name not in CORE_NAMES or name in visible or
                    not isinstance(schema, dict) or schema.get("type") != "object" or not isinstance(desc, str)):
                continue
            if name.startswith("workspace_"):
                if not targets:
                    continue
                desc += " Allowed workspace IDs: " + ", ".join(targets)
            visible[name] = {"name": name, "inputSchema": schema, "description": desc}
        return {"tools": list(visible.values())}

    def request(self, name, args):
        if name not in CORE_NAMES:
            raise Failure("Unknown Core tool")
        return self.http.json("/api/v1/agent/dev-tools/call/" + name, args)


class Router:
    def __init__(self, config, config_path=None):
        self.groups = {}
        for label, names, cls in (("Core", CORE_NAMES, Core), ("Local", LOCAL_NAMES, Local)):
            if label.lower() in config:
                self.groups[label] = (names, cls(*config[label.lower()]))
        if "ops" in config:
            self.groups["Ops"] = (OPS_NAMES, Ops(config["ops"][0], config_path))
        self.unavailable = set()

    def catalog(self):
        tools, errors = [], []
        for label, (_, adapter) in self.groups.items():
            try:
                tools.extend(adapter.catalog()["tools"])
                self.unavailable.discard(label)
            except Failure as e:
                errors.append(str(e))
                if label not in self.unavailable:
                    print(f"Studiolo MCP: {label} tools unavailable ({e}).", file=sys.stderr, flush=True)
                    self.unavailable.add(label)
        if len(errors) == len(self.groups):
            raise Failure("; ".join(errors))
        return {"tools": tools}

    def request(self, name, args):
        for names, adapter in self.groups.values():
            if name in names:
                # Discovery and invocation check the *same* fixed authority. A stale client, guessed name,
                # revoked scope, or failed upstream can never trigger a call to a different installation.
                if not any(t["name"] == name for t in adapter.catalog()["tools"]):
                    raise Failure("Tool not available to current credential")
                return adapter.request(name, args)
        raise Failure("Tool group not configured")


def respond(ident, *, result=None, code=None, message=None):
    out = {"jsonrpc": "2.0", "id": ident}
    if code is None:
        out["result"] = result
    else:
        out["error"] = {"code": code, "message": message}
    line = json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8", "backslashreplace"))
    sys.stdout.buffer.flush()


def serve(router, stream, server_name="studiolo"):
    initialized = False
    while raw := stream.readline(MAX + 2):
        if len(raw) > MAX:
            raise Failure("MCP input exceeds limit")
        try:
            obj = decode(raw)
        except (ValueError, RecursionError):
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
                          "capabilities": {"tools": {}}, "serverInfo": {"name": server_name, "version": "1.1"}}
            elif method == "ping":
                result = {}
            elif not initialized:
                respond(ident, code=-32600, message="Initialize first")
                continue
            elif method == "tools/list":
                result = router.catalog()
            elif method == "tools/call":
                name, args = p.get("name"), p.get("arguments", {})
                if not isinstance(name, str) or name not in NAMES or not isinstance(args, dict):
                    respond(ident, code=-32602, message="Unknown tool or invalid arguments")
                    continue
                try:
                    value = router.request(name, args)
                    result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, allow_nan=False)}]}
                except Failure as e:
                    result = {"isError": True, "content": [{"type": "text", "text": str(e)}]}
            else:
                respond(ident, code=-32601, message="Method not found")
                continue
            respond(ident, result=result)
        except Failure as e:
            respond(ident, code=-32603, message=str(e))


def main(server_name="studiolo"):
    try:
        if len(sys.argv) != 2:
            raise Failure("Expected an absolute private config path")
        serve(Router(read_private_config(sys.argv[1]), sys.argv[1]), sys.stdin.buffer, server_name)
    except (OSError, Failure, ValueError, TypeError, RecursionError):
        # Do not echo the config, a header or an uncontrolled exception.
        print("Studiolo MCP stopped: check the private config, permissions and protocol.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
