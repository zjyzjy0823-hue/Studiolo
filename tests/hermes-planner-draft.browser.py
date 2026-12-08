"""Browser acceptance for the planner boundary on local Core and a fixture Node.

Uses a synthetic Hermes response over the Fleet socket; never contacts a provider.
"""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import re
import socket
import unicodedata
from uuid import uuid4

import httpx
import uvicorn
import websockets
from playwright.async_api import async_playwright, expect

spec = importlib.util.spec_from_file_location(
    "workspace_browser_fixture", Path(__file__).with_name("dev-workspace-session.browser.py")
)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)  # refuses a non-fixture DB

DEV, RUNS = fixture.DEV, fixture.RUNS
GOAL = "核对隔离测试发布；只拟定计划"
TITLE = "验证安装包"
CRITERION = "签名与校验值一致"
DEPENDENT = "记录结果"
MODEL = "opencode-go/deepseek-v4.1-flash"
REPO_KEY = "git:" + "a" * 64


class PlannerNode:
    """Only handles a read-only planning command; mistakes must not execute."""
    def __init__(self, base, token, node_id, directory):
        self.ws_url = base.replace("http://", "ws://", 1) + "/ws/fleet/node"
        self.token = token
        self.node_id = node_id
        self.repo = directory / "repo"
        self.repo.mkdir()
        home = directory / "studiolo-planner"
        home.mkdir(mode=0o700)
        self.config = fixture.NodeConfig(base, token, (self.repo,), direct=fixture.DirectTransferConfig(enabled=False),
                                         hermes_planner_home=home)
        self.daemon = fixture.AgentNodeDaemon(self.config, adapters={}, staging_dir=directory / "node-state")
        self.directory = str(self.repo)
        self.frames = []
        self.delivered = asyncio.Queue()
        self.allow_dispatch = False

    async def run(self, ready):
        capabilities = ["workspace.plan_draft.v1"]
        async with websockets.connect(self.ws_url) as ws:
            await ws.send(json.dumps({"type": "auth", "token": self.token, "hello": {
                "platform": "linux", "hostname": "planner-fixture", "allowedRoots": [self.directory],
                "adapters": [
                    {"provider": "hermes", "status": "ready", "version": "fixture", "capabilities": capabilities},
                    {"provider": "opencode", "status": "ready", "version": "fixture",
                     "capabilities": ["history", "models", "orch.worktree.v1", "orch.dispatch.v2"]},
                ],
            }}))
            assert json.loads(await ws.recv())["type"] == "NodeReady"
            self.daemon._planner_connection = (ws, self.node_id)
            ready.set()
            async for raw in ws:
                frame = json.loads(raw)
                kind = frame["type"]
                context = {k: frame[k] for k in ("_rpcId", "_clientConnId", "requestId") if k in frame}
                if kind == "prompt.send" or (kind == "orch.dispatch" and not self.allow_dispatch):
                    raise AssertionError("A draft must not start an execution")
                if kind == "orch.dispatch":
                    await self.delivered.put(frame)
                    # The fixture observes dispatch, never runs a program or prompts a model.
                    await ws.send(json.dumps({**context, "type": "OrchDispatchResult",
                        "ok": False, "code": "isolation_unsupported"}))
                    continue
                if kind == "sessions.list":
                    await ws.send(json.dumps({**context, "type": "SessionsSnapshot", "provider": "opencode",
                        "sessions": [{"sessionId": "source-only", "provider": "opencode", "title": "Fixture",
                            "cwd": self.directory, "projectKey": REPO_KEY, "projectDirectory": self.directory}]}))
                    continue
                if kind == "models.list":
                    await ws.send(json.dumps({**context, "type": "ModelsSnapshot", "provider": "opencode",
                        "models": [{"id": MODEL, "label": "Fixture model", "efforts": []}]}))
                    continue
                if kind != "workspace.plan_draft":
                    continue
                self.frames.append(frame)
                draft = {"tasks": [
                    {"id": "t1", "title": TITLE, "description": "仅使用本地测试包",
                     "dependsOn": [], "acceptanceCriteria": [CRITERION],
                     "recommendation": {"nodeId": None, "provider": None, "model": None}},
                    {"id": "t2", "title": DEPENDENT, "description": "记录测试结果",
                     "dependsOn": ["t1"], "acceptanceCriteria": ["留存验收记录"],
                     "recommendation": {"nodeId": None, "provider": None, "model": None}},
                ]}
                async def inference_fixture(home, operation, data=b""):
                    assert operation == "plan"
                    payload = json.loads(data)
                    assert set(payload) == {"goal", "candidates"}
                    assert payload["goal"] == unicodedata.normalize("NFKC", GOAL)
                    assert payload["candidates"] == [{"nodeId": self.node_id, "provider": "opencode", "models": []}]
                    return 0, json.dumps(draft, ensure_ascii=False).encode()
                self.daemon.workspace_planner._run = inference_fixture
                await self.daemon.handle_command(ws, frame, node_id=self.node_id)


async def scenario(base, directory):
    async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10) as http, async_playwright() as pw:
        checked = fixture.checked
        owner = checked(await http.post("/api/v1/auth/register", json={
            "username": f"plan_{uuid4().hex[:12]}", "password": "local-test-only-92",
        }), 201)
        headers = fixture.bearer(owner["access_token"])
        registration = checked(await http.post("/api/v1/fleet/nodes", headers=headers,
            json={"name": "Planner fixture", "platform": "linux"}), 201)
        node_id = registration["node"]["id"]
        project = checked(await http.post(f"{DEV}/projects", headers=headers,
            json={"name":"Planner project", "repoKey": REPO_KEY}), 201)
        rows = [checked(await http.post(f"{DEV}/workspaces", headers=headers, json={
            "projectId": project["id"], "name": name, "clientKey": f"planner-{i}",
            "desiredNodeId": node_id, "desiredBaseSha": "b"*40,
        }), 201) for i, name in enumerate(("Planner workspace", "Other workspace"))]
        node = PlannerNode(base, registration["nodeToken"], node_id, directory)
        ready = asyncio.Event()
        work = asyncio.create_task(node.run(ready))
        await asyncio.wait_for(ready.wait(), timeout=8)
        browser = await pw.chromium.launch(executable_path=os.environ["SMOKE_CHROMIUM"], headless=True,
            args=["--no-sandbox", "--no-zygote", "--single-process", "--disable-gpu", "--disable-dev-shm-usage"])
        requests, problems, posts, first_commits = [], [], [], []
        try:
            page = await browser.new_page(viewport={"width":1280,"height":880})
            page.on("pageerror", lambda error: problems.append(str(error)))
            async def route_request(route):
                if not route.request.url.startswith(base + "/"):
                    await route.abort()
                    return
                if route.request.method == "POST":
                    path = route.request.url.split(base, 1)[1]
                    requests.append(path)
                    if path == RUNS:
                        posts.append(route.request.post_data_json)
                        if len(posts) == 1:
                            response = await route.fetch()
                            first_commits.append((response.status, (await response.json())["id"]))
                            await route.abort("failed")  # Core saved it; client did not receive the response.
                            return
                await route.continue_()
            await page.route("**/*", route_request)
            await page.add_init_script(
                f"if (location.origin === {json.dumps(base)}) localStorage.setItem('studiolo:access-token',"
                f" {json.dumps(owner['access_token'])});")
            page.set_default_timeout(12000)
            await page.goto(f"{base}/dev-workspaces?workspace={rows[0]['id']}", wait_until="domcontentloaded")
            await expect(page.get_by_role("heading", name="Planner workspace", exact=True)).to_be_visible()
            await page.get_by_role("button", name="帮我拆任务", exact=True).click()
            dialog = page.get_by_role("dialog", name="Hermes 拆任务")
            await dialog.get_by_label("工作目标", exact=True).fill(GOAL)
            await dialog.get_by_role("button", name="生成草案", exact=True).click()
            await expect(dialog.get_by_label("任务标题", exact=True).first).to_have_value(TITLE)
            await expect(dialog.get_by_label("验收标准（每行一条）", exact=True).first).to_have_value(CRITERION)
            await expect(dialog.get_by_label("任务标题", exact=True).last).to_have_value(DEPENDENT)
            assert len(node.frames) == 1
            assert len([p for p in requests if p.endswith("/plan-drafts")]) == 1
            assert not any(p.split("?")[0] == RUNS for p in requests)
            await dialog.get_by_label("任务标题", exact=True).first.fill("人工复核测试包")
            await dialog.get_by_role("button", name="收起草案", exact=True).click()
            await page.get_by_role("button", name="帮我拆任务", exact=True).click()
            await expect(dialog.get_by_label("任务标题", exact=True).first).to_have_value("人工复核测试包")
            stages = dialog.get_by_role("button", name="预填这条任务", exact=True)
            await expect(stages.last).to_be_disabled()
            await stages.first.click()
            submit_dialog = page.get_by_role("form", name="行动节点草稿")
            await expect(submit_dialog.get_by_label("任务标题", exact=True)).to_have_value("人工复核测试包")
            await expect(submit_dialog.get_by_label("任务要求", exact=True)).to_have_value(re.compile(CRITERION))
            model = submit_dialog.get_by_role("combobox", name="OpenCode 模型", exact=True)
            await expect(model.locator(f'option[value="{MODEL}"]')).to_be_attached()
            await expect(model).to_have_value("")
            submit = submit_dialog.get_by_role("button", name="提交任务", exact=True)
            await expect(submit).to_be_disabled()
            assert node.delivered.empty() and not any(p.split("?")[0] == RUNS for p in requests)
            await model.select_option(MODEL)
            await expect(submit).to_be_disabled()
            await submit_dialog.get_by_role("button",name="保存草稿",exact=True).click()
            await expect(submit).to_be_enabled()
            assert node.delivered.empty() and not any(p.split("?")[0] == RUNS for p in requests)
            node.allow_dispatch = True
            await submit.click()
            restore = submit_dialog.get_by_role("button", name="恢复上次提交内容", exact=True)
            await expect(restore).to_be_visible()
            assert len(first_commits) == 1 and first_commits[0][0] == 201
            attempt = await asyncio.wait_for(node.delivered.get(), timeout=8)
            assert attempt["devWorkspaceId"] == rows[0]["id"] and attempt["model"] == MODEL
            await submit_dialog.get_by_label("任务标题", exact=True).fill("不应覆盖上次提交")
            await expect(submit).to_be_disabled()
            assert len(posts) == 1
            await restore.click()
            await expect(submit_dialog.get_by_label("任务标题", exact=True)).to_have_value("人工复核测试包")
            async with page.expect_response(lambda r: r.url.endswith(RUNS) and r.request.method == "POST") as event:
                await submit.click()
            replay = await event.value
            assert replay.status == 200 and (await replay.json())["id"] == first_commits[0][1]
            assert posts[0] == posts[1]
            await page.get_by_role("button", name="帮我拆任务", exact=True).click()
            await expect(stages.first).to_be_disabled()
            await dialog.get_by_role("button", name="收起草案", exact=True).click()
            await page.get_by_role("button", name="返回工作区大厅").click()
            await page.get_by_role("button", name="进入工作区 Other workspace", exact=True).click()
            await expect(page.get_by_role("heading", name="Other workspace", exact=True)).to_be_visible()
            await page.get_by_role("button", name="帮我拆任务", exact=True).click()
            await expect(dialog.get_by_label("工作目标", exact=True)).to_have_value("")
            assert len(node.frames) == 1 and len([p for p in requests if p.split("?")[0] == RUNS]) == 2
            assert node.delivered.empty()
            work.cancel()
            try:
                await work
            except asyncio.CancelledError:
                pass
            async with asyncio.timeout(5):
                while True:
                    hosts = checked(await http.get(f"{DEV}/projects/{project['id']}/execution-hosts",
                        headers=headers, params={"provider": "opencode", "nodeId": node_id}))["items"]
                    if hosts and hosts[0]["state"] == "offline":
                        break
                    await asyncio.sleep(.03)
            await dialog.get_by_label("工作目标", exact=True).fill("离线时不得创建任务")
            await dialog.get_by_role("button", name="生成草案", exact=True).click()
            await expect(dialog.get_by_role("alert")).to_contain_text("Hermes 不在线")
            assert len(posts) == 2 and node.delivered.empty() and not problems, problems
            print("PASS: real Core, Fleet, Node handler + browser planner generation, editable draft, "
                  "workspace isolation, zero dispatch until explicit confirmation, lost-response replay deduplicated, "
                  "and offline failure creates no run.")
        finally:
            work.cancel()
            try:
                await work
            except asyncio.CancelledError:
                pass
            await browser.close()


async def main():
    with TemporaryDirectory(prefix="planner-fixture-") as stage, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(fixture.app, lifespan="on", log_level="error", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(.05)
            await scenario(f"http://127.0.0.1:{listener.getsockname()[1]}", Path(stage))
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    asyncio.run(main())
