"""Black-box MCP acceptance. Requires backend/requirements-postgres.txt and PostgreSQL binaries.

    python tests/unified-mcp.integration.py --pg-bin "$(pg_config --bindir)"

Creates a NEW loopback PostgreSQL cluster, a restricted role, a SQLite database and two
real migrated Studiolo servers. Never uses DATABASE_URL, installed user data, an external
agent, or a production credential. Runs the public and old Hermes stdio entry points.
"""
import argparse
import asyncio
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Queue
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "agent-adapters/mcp/studiolo_mcp.py"
HERMES = ROOT / "agent-adapters/hermes/dev_tools_mcp.py"
CORE_API = "/api/v1/agent/dev-tools"
LOCAL_API = "/api/agent/actions"
DEV = "/api/v1/fleet/dev"
AGENTS = "/api/v1/agents"
CORE_TOOLS = {
    "ticket_list", "ticket_get", "ticket_create", "ticket_note", "ticket_start", "ticket_defer",
    "ticket_resolve", "ticket_reopen", "ticket_set_labels", "workspace_graph", "workspace_receipts",
    "workspace_propose",
}
LOCAL_READ = {"ledger_categories_list", "ledger_transactions_list", "ledger_summary_get"}
LOCAL_TOOLS = LOCAL_READ | {"ledger_transaction_create"}
SCOPES = ["ticket:read", "ticket:create", "ticket:note", "ticket:status:write", "ticket:labels:write",
          "workspace:graph:read", "workspace:receipt:read", "workspace:draft:write"]


def uid():
    return str(uuid4())


def write_private(path, contents):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(contents)


def child_environment(root):
    return {**{k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR") if k in os.environ},
            "HOME": str(root), "USERPROFILE": str(root), "PYTHON_DOTENV_DISABLED": "1"}


@contextmanager
def postgres(root, bindir):
    """initdb owns this entire directory; never create/drop anything in an existing cluster."""
    data, pwfile = root / "pgdata", root / "init-pw"
    admin_password, app_password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    env = child_environment(root)
    write_private(pwfile, admin_password + "\n")
    def run(program, *args):
        subprocess.run([str(bindir / program), *map(str, args)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, check=True, timeout=40, env=env)
    run("initdb", "-D", data, "-U", "fixture_admin", "--pwfile", pwfile, "-A", "scram-sha-256",
        "--encoding", "UTF8", "--no-locale")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    run("pg_ctl", "-D", data, "-l", root / "pg.log", "-o",
        f"-h 127.0.0.1 -p {port} -c unix_socket_directories=''", "-w", "start")
    try:
        with psycopg.connect(host="127.0.0.1", port=port, dbname="postgres", user="fixture_admin",
                             password=admin_password, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE ROLE fixture LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}")
                         .format(sql.Literal(app_password)))
            conn.execute("CREATE DATABASE studiolo_mcp OWNER fixture")
        yield f"postgresql+psycopg://fixture:{app_password}@127.0.0.1:{port}/studiolo_mcp"
    finally:
        run("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")


def serve_fixture(root, mode):
    """Observe the credential family and endpoint at the real receiving service, never secrets."""
    import uvicorn
    from app.main import app

    @app.middleware("http")
    async def record_agent_route(request, call_next):
        auth = request.headers.get("authorization", "")
        family = next((k for k, prefix in (("core", "sdt1_"), ("local", "na_live_"))
                       if auth.startswith("Bearer " + prefix)), None)
        if family:
            with (root / f"{mode}.wire").open("a", encoding="utf-8") as out:
                out.write(json.dumps([family, request.method, request.url.path]) + "\n")
        return await call_next(request)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        (root / f"{mode}.port").write_text(str(sock.getsockname()[1]))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", log_level="warning", access_log=False))
        asyncio.run(server.serve(sockets=[sock]))


@contextmanager
def host(root, mode, db):
    # Import paths are limited to repository backend + installed psycopg (also supports pip --target).
    env = child_environment(root) | {
        "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "backend", Path(psycopg.__file__).resolve().parents[1]))),
        "DATABASE_URL": db, "JWT_SECRET": secrets.token_urlsafe(32), "STUDIOLO_MODE": mode,
        "STUDIOLO_DEV_INBOX": "1", "STUDIOLO_DEV_AGENT_TOOLS": "1", "ALLOW_REGISTRATION": "true",
        "STUDIOLO_SPACE_BLOB_DIR": str(root / (mode + "-blobs")),
        "STUDIOLO_VAULT_MASTER_KEY": secrets.token_urlsafe(48),
    }
    with (root / f"{mode}.log").open("wb") as log:
        proc = subprocess.Popen([sys.executable, __file__, "--serve", mode], cwd=root, env=env,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            with httpx.Client(trust_env=False, timeout=12) as client:
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        raise RuntimeError(f"{mode} fixture exited before serving its migrated database")
                    try:
                        port = int((root / f"{mode}.port").read_text())
                        base = f"http://127.0.0.1:{port}"
                        if client.get(base + "/api/health", timeout=.5).status_code == 200:
                            break
                    except (FileNotFoundError, ValueError, httpx.RequestError):
                        pass
                    time.sleep(.05)
                else:
                    raise TimeoutError(f"{mode} fixture startup")
                client.base_url = base
                yield client, base
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def api(http, method, path, owner=None, body=None, expected=200):
    headers = {"Authorization": "Bearer " + owner} if owner else {}
    res = http.request(method, path, headers=headers, **({"json": body} if body is not None else {}))
    assert res.status_code == expected, (method, path, res.status_code)
    return res.json() if res.content else None


class Mcp:
    def __init__(self, proc, forbidden):
        self.proc, self.forbidden, self.n = proc, forbidden, 0
        self.lines = Queue()
        def read():
            for line in proc.stdout:
                self.lines.put(line)
            self.lines.put(None)
        self.reader = Thread(target=read, daemon=True)
        self.reader.start()

    def rpc(self, method, params=None, *, notify=False):
        self.n += 1
        frame = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            frame["id"] = self.n
        self.proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        if not notify:
            wire = self.lines.get(timeout=20)
            assert wire is not None, "MCP closed stdout before replying"
            line = wire.decode("utf-8")
            assert not any(x in line for x in self.forbidden), "MCP disclosed fixture credentials/path"
            reply = json.loads(line)
            assert reply["id"] == self.n and reply["jsonrpc"] == "2.0"
            return reply

    def tools(self):
        tools = self.rpc("tools/list")["result"]["tools"]
        names = {t["name"] for t in tools}
        assert len(names) == len(tools)
        return names

    def call(self, name, args=None, *, denied=False):
        reply = self.rpc("tools/call", {"name": name, "arguments": args or {}})
        if denied:
            assert "error" in reply or reply.get("result", {}).get("isError") is True, f"unexpected allowance: {name}"
            return
        assert "result" in reply and not reply["result"].get("isError"), f"unexpected denial: {name}"
        return json.loads(reply["result"]["content"][0]["text"])


@contextmanager
def bridge(root, config, forbidden, entry=BRIDGE):
    path = root / f"mcp-{uid()}.json"
    write_private(path, json.dumps(config))
    with (root / "stdio.log").open("ab") as log:
        proc = subprocess.Popen([sys.executable, "-I", str(entry), str(path)], env=child_environment(root),
                                cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
        mcp = Mcp(proc, forbidden)
        try:
            negotiated = mcp.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                 "clientInfo": {"name": "studiolo-qa", "version": "1"}})
            assert negotiated["result"]["protocolVersion"] == "2025-06-18"
            mcp.rpc("notifications/initialized", notify=True)
            yield mcp
        finally:
            proc.stdin.close()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            mcp.reader.join(2)
            proc.stdout.close()


def test_scenario(root, core_host, local_host):
    core, core_url = core_host
    local, local_url = local_host
    password = secrets.token_urlsafe(24)
    def owner_and_agent(http, name, scopes):
        owner = api(http, "POST", "/api/v1/auth/register", body={"username": "mcp_qa", "password": password},
                    expected=201)["access_token"]
        agent = api(http, "POST", AGENTS, owner, {"name": name, "dataScopes": scopes}, 201)
        return owner, agent["id"]
    owner, agent = owner_and_agent(core, "隔离测试员", [])
    other_owner, local_agent = owner_and_agent(local, "Local test agent",
        ["ledger:read", "ledger:write", "ledger:delete", "space:read", "websites:read"])
    local_key = api(local, "POST", f"{AGENTS}/{local_agent}/token", other_owner, expected=201)["token"]
    node = api(core, "POST", "/api/v1/fleet/nodes", owner, {"name": "No live Node or model"}, 201)["node"]
    project = api(core, "POST", DEV + "/projects", owner, {"repoKey": "fixture", "name": "Isolated"}, 201)
    def workspace(key):
        return api(core, "POST", DEV + "/workspaces", owner, {"projectId": project["id"], "clientKey": key,
                   "name": key, "desiredNodeId": node["id"], "desiredBaseSha": "f" * 40}, 201)
    ws, sibling = workspace("permitted"), workspace("not-permitted")
    def grant(scopes, wids=()):
        return api(core, "POST", CORE_API + "/grants", owner,
                   {"agentId": agent, "scopes": scopes, "devWorkspaceIds": list(wids)}, 201)
    ordinary = grant(["ticket:create", "ticket:note"])
    full = grant(SCOPES, [ws["id"]])
    cfg = {"core": {"url": core_url, "token": full["token"]}, "local": {"url": local_url, "token": local_key}}
    legacy = {"coreUrl": core_url, "token": ordinary["token"]}
    canary = secrets.token_urlsafe(32)
    private_path = root / "fixture-private.txt"
    write_private(private_path, canary)
    vault_password = secrets.token_urlsafe(24)
    encoded = base64.b64encode(canary.encode()).decode()
    vault_id = api(local, "POST", "/api/v1/spaces", other_owner, {"name": "MCP fixture vault",
                   "tier": "protected", "password": vault_password}, 201)["id"]
    protected = api(local, "POST", f"/api/v1/spaces/{vault_id}/entries", other_owner, {"entryType": "file",
                    "title": "fixture.txt", "fileName": "fixture.txt", "mime": "text/plain",
                    "contentBase64": encoded, "password": vault_password}, 201)
    assert protected["locked"] and not protected.get("contentBase64")
    entry_id = protected["id"]
    forbidden = (vault_password, encoded, full["token"], ordinary["token"], local_key, owner, other_owner, canary, password,
                 str(root).replace("\\", "\\\\"))

    with bridge(root, legacy, forbidden, HERMES) as old:
        assert old.tools() == {"ticket_create", "ticket_note"}
        ticket = old.call("ticket_create", {"requestKey": uid(), "title": "双端验收 🧪"})
        tid = ticket["ticketId"]
        def change(rev, **kw):
            return {"ticketId": tid, "requestKey": uid(), "expectedRevision": rev, **kw}
        old.call("ticket_resolve", change(1), denied=True)
        old.call("ticket_set_labels", change(1, labels=["no"]), denied=True)
        old.call("ledger_summary_get", denied=True)
        assert old.call("ticket_note", change(1, note="旧配置仍可用"))["revision"] == 2

    status_names = {"ticket_start", "ticket_defer", "ticket_resolve", "ticket_reopen"}
    for scope, allowed, denied_name in (
            ("ticket:status:write", status_names, "ticket_set_labels"),
            ("ticket:labels:write", {"ticket_set_labels"}, "ticket_resolve"),
            ("ticket:read", {"ticket_get", "ticket_list"}, "ticket_note")):
        key = grant([scope])["token"]
        with bridge(root, {"core": {"url": core_url, "token": key}}, (*forbidden, key)) as restricted:
            assert restricted.tools() == allowed
            restricted.call(denied_name, change(2), denied=True)
            if scope == "ticket:read":
                plain = restricted.call("ticket_get", {"ticketId": tid})["ticket"]
                assert plain["permalink"] == "/dev-inbox?ticket=" + tid and "linkedRuns" not in plain

    data = {"actionId": uid(), "type": "expense", "description": "仅测试 ½", "amount": "5.20",
            "occurredAt": "2026-01-10T09:00:00Z"}
    with bridge(root, cfg, forbidden) as m:
        assert m.tools() == CORE_TOOLS | LOCAL_TOOLS
        assert m.call("ticket_list")["items"][0]["id"] == tid
        revision = 2
        for name, status in [("ticket_start", "active"), ("ticket_defer", "pending"),
                             ("ticket_resolve", "resolved"), ("ticket_reopen", "pending")]:
            args = change(revision)
            result = m.call(name, args)
            revision += 1
            assert result["revision"] == revision and m.call(name, args) == result
            detail = m.call("ticket_get", {"ticketId": tid})
            assert detail["ticket"]["permalink"] == "/dev-inbox?ticket=" + tid
            assert detail["ticket"]["status"] == status
            event = next(e for e in detail["events"] if e["revision"] == revision)
            assert (event["authorKind"], event["authorName"]) == ("agent", "隔离测试员")
        m.call("ticket_resolve", change(2), denied=True)
        label_req = change(revision, labels=["验证"])
        tags = m.call("ticket_set_labels", label_req)
        assert m.call("ticket_set_labels", label_req) == tags
        m.call("ticket_set_labels", change(revision, labels=[]), denied=True)
        detail = m.call("ticket_get", {"ticketId": tid})
        assert detail["ticket"]["labels"] == ["验证"] and detail["ticket"]["revision"] == revision + 1
        label_event = next(e for e in detail["events"] if e["revision"] == revision + 1)
        assert (label_event["authorKind"], label_event["previousLabels"], label_event["labels"]) == ("agent", [], ["验证"])
        assert detail["ticket"]["linkedRuns"] == []

        target = {"workspaceId": ws["id"], "generation": ws["generation"]}
        draft = {**target, "expectedRevision": 0, "requestKey": uid(),
                 "nodes": [{"id": uid(), "title": "Draft only", "prompt": "不派工", "sourceTicketId": tid}]}
        assert m.call("workspace_propose", draft)["revision"] == 1
        assert m.call("workspace_graph", target)["nodes"][0]["title"] == "Draft only"
        assert m.call("workspace_receipts", target)["nodes"][0]["attempts"] == []
        m.call("workspace_graph", {**target, "workspaceId": sibling["id"]}, denied=True)
        for name in ("file_read", "space_entry_get", "http_request", "ledger_transaction_delete", "agent_dispatch",
                     "workspace_dispatch", "ticket_delete", "grant_create", "shell_exec"):
            m.call(name, {"path": str(private_path), "password": password}, denied=True)
        m.call("space_entry_get", {"spaceId": vault_id, "id": entry_id, "password": vault_password}, denied=True)
        m.call("ledger_transactions_list", denied=True)  # no unbounded history
        m.call("ledger_summary_get", {"path": str(private_path), "password": password}, denied=True)
        assert api(core, "GET", "/api/v1/fleet/orch/runs", owner)["items"] == []
        m.call("ledger_categories_list")
        assert m.call("ledger_transactions_list", {"month": "2026-01"})["data"] == []
        assert m.call("ledger_summary_get", {"month": "2026-01"})["status"] == "ok"
        receipt = m.call("ledger_transaction_create", data)
        assert receipt["actionId"] == data["actionId"] and receipt["replayed"] is False

    with bridge(root, cfg, forbidden) as m:
        retry = m.call("ledger_transaction_create", data)
        assert retry["replayed"] is True and retry["data"] == receipt["data"]
        m.call("ledger_transaction_create", {**data, "amount": "6.00"}, denied=True)
        page = m.call("ledger_transactions_list", {"month": "2026-01", "limit": 1, "offset": 0})
        assert page["page"] == {"offset": 0, "limit": 1, "nextOffset": None}
        rows = page["data"]
        assert [(r["id"], r["description"]) for r in rows] == [(receipt["data"]["entityId"], data["description"])]
        api(local, "PATCH", f"{AGENTS}/{local_agent}", other_owner, {"dataScopes": ["ledger:read"]})
        assert m.tools() == CORE_TOOLS | LOCAL_READ
        m.call("ledger_transaction_create", data, denied=True)  # no stale-scope receipt replay
        api(core, "DELETE", CORE_API + "/grants/" + full["id"], owner, expected=204)
        assert m.tools() == LOCAL_READ
        m.call("ticket_get", {"ticketId": tid}, denied=True)
        m.call("ledger_summary_get")
        api(local, "DELETE", f"{AGENTS}/{local_agent}/token", other_owner, expected=204)
        m.call("ledger_categories_list", denied=True)
        assert not m.rpc("tools/list").get("result", {}).get("tools")

    # Each credential must also be rejected structurally in the other configuration slot.
    route_files = [root / f"{k}.wire" for k in ("core", "local")]
    prior = [p.read_bytes() for p in route_files]
    for group, url, wrong in (("local", local_url, full["token"]), ("core", core_url, local_key),
                              ("local", local_url, other_owner), ("core", core_url, owner)):
        path = root / f"bad-{uid()}"
        write_private(path, json.dumps({group: {"url": url, "token": wrong}}))
        stopped = subprocess.run([sys.executable, "-I", str(BRIDGE), str(path)], input=b"",
                                 cwd=root, env=child_environment(root), capture_output=True, timeout=5)
        assert stopped.returncode != 0 and not stopped.stdout
        assert all(s.encode() not in stopped.stderr for s in forbidden)
    assert [p.read_bytes() for p in route_files] == prior
    for mode, raw in zip(("core", "local"), prior):
        paths = {(family, method, path) for family, method, path in map(json.loads, raw.splitlines())}
        allowed = {("local", "GET", LOCAL_API + "/catalog"), ("local", "POST", LOCAL_API + "/execute")}
        if mode == "core":
            allowed = {("core", "GET", CORE_API + "/catalog")}
            allowed.update(("core", "POST", CORE_API + "/call/" + name) for name in CORE_TOOLS)
        assert paths == allowed, "credential family crossed services, unexpected route, or untested action"
    stdio_log = (root / "stdio.log").read_bytes()
    assert all(s.encode() not in stdio_log for s in forbidden)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path, help="directory containing installed initdb/pg_ctl")
    parser.add_argument("--serve", choices=("core", "local"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        serve_fixture(Path.cwd(), args.serve)
    elif not args.pg_bin:
        parser.error("pass --pg-bin; no existing database or connection URL is accepted")
    else:
        with TemporaryDirectory(prefix="studiolo-mcp-") as scratch:
            root = Path(scratch)
            with postgres(root, args.pg_bin.resolve()) as url, host(root, "core", url) as core:
                with host(root, "local", "sqlite:///" + (root / "local.db").as_posix()) as local:
                    test_scenario(root, core, local)
        print("PASS: isolated PostgreSQL Core + SQLite Local, real unified and legacy stdio MCP")
