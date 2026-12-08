"""Isolated Chromium / actual Core WS + HTTP / PostgreSQL. No provider process or live model."""
import asyncio
from contextlib import suppress
import importlib.util
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import uvicorn
import websockets
from playwright.async_api import async_playwright, expect

# Reuse the guarded loopback DB and static Vue app bootstrapping of the session fixture.
spec = importlib.util.spec_from_file_location("workspace_browser_fixture", Path(__file__).with_name("dev-workspace-session.browser.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
DEV, RUNS = fixture.DEV, fixture.RUNS
CAPS = ["history", "models", "orch.worktree.v1", "orch.dispatch.v2"]
MODEL = "opencode-go/deepseek-v4.1-flash"  # Catalog fixture only; no provider is called.


async def route_scenario(base, directory):
    async with httpx.AsyncClient(base_url=base, trust_env=False) as http, async_playwright() as pw:
        async def post(path, data, headers=None):
            return fixture.checked(await http.post(path, headers=headers, json=data), 201)

        owner = await post("/api/v1/auth/register", {"username": "route_" + uuid4().hex[:12], "password": "test-only-route-76"})
        headers = fixture.bearer(owner["access_token"])
        registration = await post("/api/v1/fleet/nodes", {"name": "Target host", "platform": "linux"}, headers)
        node_id = registration["node"]["id"]
        repo_key = "git:" + "e" * 64
        project = await post(f"{DEV}/projects", {"name": "Browser route fixture", "repoKey": repo_key}, headers)
        await post(f"{DEV}/workspaces", {"name": "Bound route", "clientKey": "ready-check", "projectId": project["id"],
                                         "desiredNodeId": node_id, "desiredBaseSha": "a" * 40}, headers)

        async with websockets.connect(base.replace("http://", "ws://", 1) + "/ws/fleet/node") as ws:
            def adapters(caps):
                return [{"provider": "opencode", "status": "ready", "capabilities": caps, "version": "fixture-only"}]
            await ws.send(json.dumps({"type": "auth", "token": registration["nodeToken"],
                                      "hello": {"platform": "linux", "adapters": adapters(CAPS), "allowedRoots": [str(directory)]}}))
            assert json.loads(await ws.recv())["type"] == "NodeReady"
            received = asyncio.Queue()
            async def fixture_node():
                async for raw in ws:
                    event = json.loads(raw)
                    if event["type"] == "sessions.list":
                        reply = {"type": "SessionsSnapshot", "provider": "opencode", "sessions": [{
                            "sessionId": "source-only", "provider": "opencode", "title": "Source",
                            "cwd": str(directory), "projectKey": repo_key,
                            "projectDirectory": str(directory), "projectName": "Browser route fixture",
                        }]}
                    elif event["type"] == "models.list":
                        reply = {"type": "ModelsSnapshot", "provider": "opencode", "models": [
                            {"id": MODEL, "label": "Isolated catalog fixture", "efforts": []}]}
                    elif event["type"] == "orch.dispatch":
                        await received.put(event)
                        # Terminate intentionally before any filesystem or prompt execution.
                        reply = {"type": "OrchDispatchResult", "ok": False, "code": "isolation_unsupported"}
                    else:
                        continue
                    await ws.send(json.dumps({**reply, **{key: event[key] for key in ("requestId", "_clientConnId", "_rpcId") if key in event}}))

            async def update(caps, expected):
                await ws.send(json.dumps({"type": "NodeHeartbeat", "adapters": adapters(caps)}))
                async with asyncio.timeout(5):
                    while True:
                        reply = await http.get(f"{DEV}/projects/{project['id']}/execution-hosts",
                                               params={"provider": "opencode", "nodeId": node_id}, headers=headers)
                        rows = fixture.checked(reply)["items"]
                        if len(rows) == 1 and rows[0]["state"] == expected:
                            return
                        await asyncio.sleep(.03)

            node = asyncio.create_task(fixture_node())
            try:
                await update(CAPS, "ready")
                browser = await pw.chromium.launch(executable_path=os.environ["SMOKE_CHROMIUM"], headless=True,
                          args=["--no-sandbox", "--no-zygote", "--single-process", "--disable-gpu", "--disable-dev-shm-usage"])
                try:
                    page = await browser.new_page()
                    async def only_local(route):
                        if route.request.url.startswith(base + "/"):
                            await route.continue_()
                        else:
                            await route.abort()
                    await page.route("**/*", only_local)
                    posted = []
                    page.on("request", lambda r: posted.append(r) if r.method == "POST" and r.url.endswith(RUNS) else None)
                    await page.add_init_script("if (location.origin === " + json.dumps(base)
                        + ") localStorage.setItem('studiolo:access-token'," + json.dumps(owner["access_token"]) + ");")
                    await page.goto(base + "/dev-workspaces")
                    await page.get_by_role("button", name="在此项目下新建工作区", exact=True).click()
                    picker = page.get_by_role("dialog", name="新建工作区")
                    await expect(picker.get_by_text("常驻节点已声明支持 OpenCode 隔离派工。")).to_be_visible()
                    await picker.get_by_role("button", name="取消", exact=True).click()
                    await page.get_by_role("button", name="进入工作区 Bound route", exact=True).click()
                    await page.get_by_role("button", name="准备任务", exact=True).click()
                    modal = page.get_by_role("form", name="行动节点草稿")
                    await modal.get_by_label("任务标题").fill("No provider call")
                    await modal.get_by_label("任务要求").fill("Route test fixture")
                    models = modal.get_by_role("combobox", name="OpenCode 模型", exact=True)
                    await expect(models.locator(f'option[value="{MODEL}"]')).to_be_attached()
                    await models.select_option(MODEL)
                    await modal.get_by_role("button",name="保存草稿",exact=True).click()
                    await update(["orch.dispatch.v2"], "capability_missing")
                    submit = modal.get_by_role("button", name="提交任务", exact=True)
                    await submit.click()
                    await expect(modal.get_by_text("当前宿主不支持完整的工作树隔离和持久派工。")).to_be_visible()
                    assert len(posted) == 0 and received.empty()
                    await update(CAPS, "ready")
                    async with page.expect_response(lambda r: r.url.endswith(RUNS) and r.request.method == "POST") as event:
                        await submit.click()
                    assert (await event.value).status == 201
                    delivered = await asyncio.wait_for(received.get(), timeout=8)
                    assert delivered["devWorkspaceId"] == posted[0].post_data_json["tasks"][0]["devWorkspaceId"]
                    assert delivered["model"] == MODEL and len(posted) == 1
                    print("PASS: host picker live hint; stale-ready click submitted zero runs; restored chosen host received one isolated attempt; no provider called.")
                finally:
                    await browser.close()
            finally:
                node.cancel()
                with suppress(asyncio.CancelledError):
                    await node


async def main():
    with TemporaryDirectory(prefix="route-browser-") as stage, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(fixture.app, lifespan="on", log_level="error", access_log=False))
        work = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if work.done():
                        work.result()
                    await asyncio.sleep(.03)
            await route_scenario(f"http://127.0.0.1:{sock.getsockname()[1]}", Path(stage))
        finally:
            server.should_exit = True
            await work


if __name__ == "__main__":
    asyncio.run(main())
