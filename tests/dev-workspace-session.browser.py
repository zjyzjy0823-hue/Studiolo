"""Local Chromium + Core + Postgres + actual Node-era receipt read. Never calls a model."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import uvicorn
import websockets
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import async_playwright, expect

database = urlsplit(os.environ["DATABASE_URL"])
if (database.hostname != "127.0.0.1" or database.username != "fixture"
        or not database.path.startswith("/studiolo_m2_")):
    raise RuntimeError("Use a disposable local Postgres database (fixture@127.0.0.1/studiolo_m2_*)")

os.environ["STUDIOLO_SESSION_EVENTS"] = "off"
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon
from agent_node.session_events import EventStore, SessionEventLog
from agent_node.worktree import create_orch_worktree, project_identity
from app.main import app


DIST = Path(os.environ.get("STUDIOLO_QA_WEB_DIST", Path.cwd() / "dist"))
DEV = "/api/v1/fleet/dev"
RUNS = "/api/v1/fleet/orch/runs"
TEXT, ARCHIVE, NEW_TEXT = ("Synthetic Node excerpt, exact attempt", "Synthetic Core retained excerpt",
                           "Updated excerpt on the replacement socket")

app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="workspace_smoke_assets")


@app.get("/dev-workspaces", include_in_schema=False)
def frontend():
    return FileResponse(DIST / "index.html")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, timeout=10).stdout.strip()


def checked(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class FixtureNode:
    def __init__(self, base, token, repo, state, *, enable_control=False):
        self.config = NodeConfig(base, token, (repo,), direct=DirectTransferConfig(enabled=False))
        self.repo, self.state = repo, state
        self.delivered = asyncio.Queue()
        self.reads = []
        self.task = None
        self.enable_control = enable_control
        self._daemon = None
        self._control_ws = None
        self.last_control_action = None

    async def connect(self):
        ready = asyncio.Event()
        self.task = asyncio.create_task(self.run(ready))
        await asyncio.wait_for(ready.wait(), timeout=8)

    async def disconnect(self):
        if self.task is not None:
            if not self.task.done():
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass
            else:
                self.task.result()
            self.task = None
        if self._control_ws is not None:
            self.node().workspace_terminal_control.disconnect(self._control_ws)
            self._control_ws = None

    def node(self):
        if self._daemon is not None:
            return self._daemon
        daemon = AgentNodeDaemon(self.config, adapters={}, staging_dir=self.state)
        daemon._session_event_log = SessionEventLog(EventStore(self.state / "events.sqlite"))
        if self.enable_control:
            self._daemon = daemon
        return daemon

    async def run(self, ready):
        daemon = self.node()
        hello = {"platform": "linux", "hostname": "m2-smoke", "allowedRoots": [str(self.repo)],
                 "adapters": [{"provider": "opencode", "status": "ready", "version": "fixture-only",
                               "capabilities": ["orch.worktree.v1", "orch.dispatch.v2"]}]}
        if self.enable_control:
            hello["adapters"][0]["capabilities"].extend([
                "workspace.control.v1", "workspace.terminal.attach.v1", "workspace.terminal.private-output.v1",
            ])
        async with websockets.connect(self.config.ws_url) as ws:
            await ws.send(json.dumps({"type": "auth", "token": self.config.node_token, "hello": hello}))
            auth = json.loads(await ws.recv())
            assert auth["type"] == "NodeReady", auth
            node_id = auth["nodeId"]
            if self.enable_control:
                self._control_ws = ws
                daemon.workspace_terminal_control.connect(ws, node_id, auth["controlConnectionId"], auth.get("serverCapabilities"))
            ready.set()
            async for raw in ws:
                frame = json.loads(raw)
                if frame["type"] == "orch.dispatch":
                    op = frame["operationId"]
                    scope = daemon._orch_dispatcher._scope(node_id)
                    checkout = await asyncio.to_thread(
                        create_orch_worktree, str(self.repo), op, scope, frame["baseSha"], (self.repo,),
                        on_plan=lambda data: None,
                    )
                    receipt = {
                        "ok": True, "sessionId": f"synthetic-session-{op}", **checkout.receipt(), **{
                            field: frame[field] for field in (
                                "devWorkspaceId", "workspaceGeneration", "checkoutId", "workspaceRepoKey",
                            )
                        },
                    }
                    journal = daemon._orch_dispatcher._journal
                    assert journal.reserve(scope, op, sha256(op.encode()).hexdigest())[0] == "new"
                    assert journal.update(scope, op, "preparing", "ready", receipt)
                    await ws.send(json.dumps({
                        "type": "OrchDispatchResult", "_rpcId": frame["_rpcId"], "nodeState": "prepared",
                        "operationId": op, "deliveryFence": frame["deliveryFence"], **receipt,
                    }))
                    await self.delivered.put((frame, receipt, scope, journal))
                elif frame["type"] == "orch.session.read":
                    self.reads.append(frame["operationId"])
                    await daemon.handle_command(ws, frame, node_id=node_id)
                elif self.enable_control and frame["type"] in ("workspace.control.probe", "workspace.control.action"):
                    if frame["type"] == "workspace.control.action":
                        self.last_control_action = frame
                    await daemon.handle_command(ws, frame, node_id=node_id)
                elif frame["type"] == "prompt.send":
                    raise AssertionError("The read smoke must never submit a real prompt")

    def record(self, metadata, *, reconnect=False):
        with EventStore(self.state / "events.sqlite") as store:
            log = SessionEventLog(store)
            if not reconnect:
                log.record({"type": "SessionOpened", **metadata})
            log.record({"type": "Completed", **metadata, "runId": str(uuid4()) if reconnect else metadata["dispatchId"],
                        "text": NEW_TEXT if reconnect else TEXT})


async def scenario(base, repo, commit, state):
    async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10) as http, async_playwright() as playwright:
        account = checked(await http.post("/api/v1/auth/register", json={
            "username": f"m2_{uuid4().hex[:12]}", "password": "local-smoke-Only-54",
        }), 201)
        headers = bearer(account["access_token"])
        registration = checked(await http.post("/api/v1/fleet/nodes", headers=headers, json={"name": "Fixture node"}), 201)
        node_id, node_token = registration["node"]["id"], registration["nodeToken"]
        project = checked(await http.post(f"{DEV}/projects", headers=headers, json={
            "repoKey": project_identity(repo, (repo,))["projectKey"], "name": "Workspace recovery smoke",
        }), 201)

        async def workspace(name, key):
            return checked(await http.post(f"{DEV}/workspaces", headers=headers, json={
                "projectId": project["id"], "clientKey": key, "name": name, "desiredNodeId": node_id,
                "desiredBaseSha": commit,
            }), 201)

        await workspace("Other workspace", "other-workspace")
        chosen = await workspace("Exact recovery workspace", "exact-workspace")
        node = FixtureNode(base, node_token, repo, state)
        browser = await playwright.chromium.launch(
            executable_path=os.environ["SMOKE_CHROMIUM"], headless=True,
            args=["--no-sandbox", "--no-zygote", "--single-process", "--disable-gpu", "--disable-dev-shm-usage"],
        )
        errors = []
        try:
            await node.connect()
            run = checked(await http.post(RUNS, headers=headers, json={"title": "Recovery fixture", "tasks": [{
                "key": "task", "title": "Read this exact attempt", "provider": "opencode", "isolation": "worktree",
                "devWorkspaceId": chosen["id"], "workspaceGeneration": 1, "baseSha": commit,
                "payload": {"nodeId": node_id, "cwd": str(repo), "model": "opencode-go/deepseek-v4.1-flash",
                            "prompt": "Fixture only; no model is called"},
            }]}), 201)
            frame, receipt, scope, journal = await asyncio.wait_for(node.delivered.get(), 15)
            op, session = frame["operationId"], receipt["sessionId"]
            node_headers = bearer(node_token)
            start_url = f"/api/v1/orch/dispatches/{op}/start"
            async with asyncio.timeout(12):
                while True:
                    reply = checked(await http.post(start_url, headers=node_headers, json={
                        "sessionId": session, "operationId": op, "deliveryFence": frame["deliveryFence"],
                    }))
                    if reply.get("started") is True:
                        break
                    assert reply.get("pending") is True, reply
                    await asyncio.sleep(.08)
            assert journal.update(scope, op, "ready", "claimed")
            metadata = {"sessionId": session, "dispatchId": op, "provider": "opencode"}
            node.record(metadata)
            checked(await http.post(f"/api/v1/orch/dispatches/{op}/report", headers=node_headers, json={
                "state": "succeeded", "sessionId": session, "operationId": op, "deliveryFence": frame["deliveryFence"],
                "turnId": op, "summary": "Fixture completed",
            }))
            checked(await http.post("/api/v1/fleet/ingest/batch", headers=node_headers, json={
                "session": {"externalSessionId": session, "provider": "opencode", "dispatchId": op,
                            "headEpoch": "m2-ingest-fixture", "headNodeSeq": 2},
                "messages": [{"messageKey": "archive-1", "role": "assistant", "text": ARCHIVE, "nodeSeq": 1}],
            }))

            async def init(page):
                page.on("pageerror", lambda error: errors.append(str(error)))
                async def same_origin(route):
                    if route.request.url.startswith(base + "/"):
                        await route.continue_()
                    else:
                        await route.abort()
                await page.route("**/*", same_origin)
                await page.add_init_script(
                    f"if (location.origin === {json.dumps(base)}) localStorage.setItem('studiolo:access-token', {json.dumps(account['access_token'])});"
                )
                page.set_default_timeout(12000)

            page = await browser.new_page(viewport={"width": 1280, "height": 880})
            await init(page)
            await page.goto(f"{base}/dev-workspaces", wait_until="domcontentloaded")
            await page.get_by_role("button", name="进入工作区 Exact recovery workspace", exact=True).click()
            await page.get_by_role("button", name=re.compile("^Read this exact attempt")).click()
            await expect(page.get_by_text(TEXT, exact=True)).to_be_visible()
            deep_link = page.url
            assert f"workspace={chosen['id']}" in deep_link and f"session={op}" in deep_link
            reads_before = len(node.reads)
            await page.reload(wait_until="domcontentloaded")
            await expect(page.get_by_role("heading", name="Exact recovery workspace", level=1, exact=True)).to_be_visible()
            await expect(page.get_by_text(TEXT, exact=True)).to_be_visible()
            assert len(node.reads) > reads_before

            # Make the exact attempt fall off the first page: the actual by-ID route must still be used.
            async def no_list(route):
                response = await route.fetch()
                await route.fulfill(response=response, json={"items": [], "nextCursor":"fixture-next"})
            await page.route("**/sessions?*", no_list)
            await page.reload(wait_until="domcontentloaded")
            await expect(page.get_by_text(TEXT, exact=True)).to_be_visible()
            # Bogus attempt must not silently display this workspace's latest transcript/checkout.
            await page.goto(deep_link.replace(op, str(uuid4())))
            await expect(page.get_by_text("找不到这个工作区的指定尝试。不会自动切到另一个会话。", exact=True)).to_be_visible()
            await expect(page.get_by_text(TEXT, exact=True)).to_have_count(0)
            await expect(page.get_by_text("本次暂无可核对的工作树回执。")).to_be_visible()
            await page.goto(deep_link)
            await expect(page.get_by_text(TEXT, exact=True)).to_be_visible()
            await node.disconnect()
            await expect(page.get_by_text(ARCHIVE, exact=True)).to_be_visible()
            await expect(page.get_by_text("原节点未连接。", exact=True)).to_be_visible()
            reads_before = len(node.reads)
            node.record(metadata, reconnect=True)
            await node.connect()
            await expect(page.get_by_text(NEW_TEXT, exact=True)).to_be_visible()
            assert len(node.reads) > reads_before and set(node.reads) == {op}

            await page.get_by_role("button", name="工作区更多操作", exact=True).click()
            await page.get_by_role("menuitem", name="开启新一代", exact=True).click()
            await page.get_by_role("button", name="确认开启", exact=True).click()
            await expect(page.get_by_role("combobox", name="切换代数").locator('option[value="2"]')).to_have_text(re.compile("当前"))
            await expect(page.get_by_text("这是旧代会话，不再读取节点。", exact=True)).to_be_visible()
            await expect(page.get_by_text(ARCHIVE, exact=True)).to_be_visible()
            reads_before = len(node.reads)
            await page.reload(wait_until="domcontentloaded")
            await expect(page.get_by_text(ARCHIVE, exact=True)).to_be_visible()
            mobile = await browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            await init(mobile)
            await mobile.goto(deep_link, wait_until="domcontentloaded")
            await expect(mobile.get_by_text(ARCHIVE, exact=True)).to_be_visible()
            assert await mobile.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert len(node.reads) == reads_before
            run_detail = checked(await http.get(f"{RUNS}/{run['id']}", headers=headers))
            assert len(run_detail["tasks"][0]["dispatches"]) == 1
            assert node.delivered.empty() and not errors, errors
            assert git(repo, "status", "--porcelain") == "" and git(repo, "rev-parse", "HEAD") == commit
            print("PASS: Chromium exact refresh, Node offline/reconnect, old-generation archive, 390px viewport; no duplicate dispatch.")
            print("Real Core/Postgres, Node read/SQLite and Git; synthetic provider messages. No model, Windows or native Android.")
        finally:
            await node.disconnect()
            await browser.close()


async def main():
    with TemporaryDirectory(prefix="studiolo-m2-") as staging, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        repo = Path(staging) / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "marker.txt").write_text("Fixture only\n")
        git(repo, "add", "marker.txt")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "-c", "commit.gpgsign=false",
            "commit", "-qm", "Fixture")
        git(repo, "remote", "add", "origin", "https://example.test/fixtures/workspace.git")
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="error", access_log=False))
        work = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if work.done():
                        work.result()
                    await asyncio.sleep(.05)
            await scenario(f"http://127.0.0.1:{listener.getsockname()[1]}", repo, git(repo, "rev-parse", "HEAD"),
                           Path(staging) / "node-state")
        finally:
            server.should_exit = True
            await work


if __name__ == "__main__":
    asyncio.run(main())
