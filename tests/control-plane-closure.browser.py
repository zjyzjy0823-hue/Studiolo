"""End-to-end Core control-plane acceptance; requires fresh, loopback fixture Postgres.

Run from a built checkout. Set DATABASE_URL (fixture@127.0.0.1/studiolo_m2_*),
STUDIOLO_MODE=core, ALLOW_REGISTRATION=true, a disposable JWT_SECRET,
STUDIOLO_DEV_INBOX=1, STUDIOLO_DEV_AGENT_TOOLS=1, STUDIOLO_ORCH_OUTBOX=1,
STUDIOLO_ORCH_DISPATCH=1, SMOKE_CHROMIUM, PYTHONPATH=backend:agent-node.
The real stdio MCP bridge, Vue bundle, Core, Fleet websocket, authenticated Node
report and actual Git worktree are used. The MCP client is scripted, not Hermes
ACP or a model; no external inference, network fetch or production account.
"""
import asyncio
from contextlib import asynccontextmanager
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import uvicorn
import websockets
from fastapi.responses import FileResponse
from playwright.async_api import async_playwright, expect

spec = importlib.util.spec_from_file_location(
    "signed_local_workspace_fixture", Path(__file__).with_name("dev-workspace-session.browser.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)  # refuses non-loopback or non-fixture DB before importing app

MODEL = "opencode-go/deepseek-v4.1-flash"
DEV, RUNS = fixture.DEV, fixture.RUNS
TICKETS = DEV + "/inbox/tickets"
TOOLS = "/api/v1/agent/dev-tools"
ALL_SCOPES = ["ticket:read", "ticket:create", "ticket:note", "workspace:graph:read",
              "workspace:receipt:read", "workspace:draft:write"]
BRIDGE = Path("agent-adapters/hermes/dev_tools_mcp.py").resolve()
TITLE, TASK, NOTE = "隔离验收：原始工单", "验证源文件与基线相符 🧪", "Hermes 工具回执用例"
ACCEPT = "检查隔离工作树中的 marker.txt"
uid = lambda: str(uuid4())
ok = fixture.checked

@fixture.app.get("/dev-inbox", include_in_schema=False)
def inbox_frontend():
    return FileResponse(fixture.DIST / "index.html")


class Mcp:
    """Tiny MCP JSONL client for the actual repository-owned server subprocess."""
    def __init__(self, proc):
        self.proc, self.serial = proc, 0

    async def rpc(self, method, params, *, notify=False):
        self.serial += 1
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            message["id"] = self.serial
        self.proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()
        if not notify:
            async with asyncio.timeout(20):
                line = await self.proc.stdout.readline()
            assert line, "stdio MCP bridge closed before replying"
            data = json.loads(line)
            assert data["id"] == self.serial and "result" in data, (method, data.get("error"))
            return data["result"]

    async def call(self, name, args, *, denied=False):
        result = await self.rpc("tools/call", {"name": name, "arguments": args})
        if denied:
            assert result.get("isError") is True, f"Unexpected allowance for {name}"
            return
        assert not result.get("isError"), (name, result)
        return json.loads(result["content"][0]["text"])

@asynccontextmanager
async def mcp(base, token, state, suffix):
    config = state / ("tool-" + suffix + ".json")
    with os.fdopen(os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        json.dump({"coreUrl": base, "token": token}, out)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(state)}
    if os.name == "nt":
        # Winsock loads its TCP providers from SystemRoot; keep the rest of the user environment private.
        env["SystemRoot"] = os.environ["SystemRoot"]
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(BRIDGE), str(config),
        env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        client = Mcp(proc)
        await client.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                         "clientInfo": {"name":"closure-test", "version":"1"}})
        await client.rpc("notifications/initialized", {}, notify=True)
        yield client
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except TimeoutError:
            proc.kill()
            await proc.wait()


class EvidenceNode:
    """A local Fleet test node: discover a real Git repo, create a real worktree.

    It does NOT start a model. The runner below reads the real marker, then
    submits a fenced report under this Node's token, not via the agent tool API.
    """
    def __init__(self, base, repo, node_id, token):
        self.wsurl = base.replace("http://","ws://",1) + "/ws/fleet/node"
        self.repo, self.node_id, self.token = repo, node_id, token
        self.key = fixture.project_identity(repo, (repo,))["projectKey"]
        self.ready, self.delivered = asyncio.Event(), asyncio.Queue()
        self.approved = False
        self.count = 0

    async def run(self):
        async with websockets.connect(self.wsurl) as ws:
            await ws.send(json.dumps({"type":"auth","token":self.token,"hello":{
                "platform":"windows" if os.name == "nt" else "linux","hostname":"disposable-closure","allowedRoots":[str(self.repo)],
                "adapters":[{"provider":"opencode","status":"ready","version":"test","capabilities":
                             ["history","models","orch.worktree.v1","orch.dispatch.v2"]}]}}))
            assert json.loads(await ws.recv())["type"] == "NodeReady"
            self.ready.set()
            async for raw in ws:
                frame = json.loads(raw)
                context = {k:frame[k] for k in ("_rpcId","_clientConnId","requestId") if k in frame}
                kind = frame["type"]
                if kind == "sessions.list":
                    payload = {"type":"SessionsSnapshot","provider":"opencode","sessions":[
                        {"sessionId":"discovery-only","provider":"opencode","title":"QA checkout",
                         "projectKey":self.key,"projectDirectory":str(self.repo),"cwd":str(self.repo)}]}
                elif kind == "models.list":
                    payload = {"type":"ModelsSnapshot","provider":"opencode","models":[
                        {"id":MODEL,"label":"Local fixture (no inference)","efforts":[]}]}
                elif kind == "orch.dispatch":
                    assert self.approved, "unexpected automatic dispatch"
                    self.count += 1
                    operation = frame["operationId"]
                    checkout = await asyncio.to_thread(fixture.create_orch_worktree, str(self.repo), operation,
                        "closure-local-fixture", frame["baseSha"], (self.repo,), on_plan=lambda _:None)
                    data = checkout.receipt()
                    payload = {"type":"OrchDispatchResult","ok":True,"nodeState":"prepared",
                        "sessionId":"fixture-"+operation,"operationId":operation, "deliveryFence":frame["deliveryFence"],
                        **data, **{k:frame[k] for k in ("devWorkspaceId","workspaceGeneration","checkoutId","workspaceRepoKey")}}
                    await self.delivered.put((frame, payload))
                elif kind == "prompt.send":
                    raise AssertionError("fixture must not call real inference")
                else:
                    continue
                await ws.send(json.dumps({**context, **payload}))

    async def __aenter__(self):
        self.job = asyncio.create_task(self.run())
        await asyncio.wait_for(self.ready.wait(), 10)
        return self

    async def __aexit__(self, *args):
        self.job.cancel()
        try:
            await self.job
        except asyncio.CancelledError:
            pass


async def register(http, name):
    data = ok(await http.post("/api/v1/auth/register", json={
        "username":name+uuid4().hex[:10], "password":"local-disposable-Closure-51"}), 201)
    return fixture.bearer(data["access_token"]), data["access_token"]


async def run_local_check(http, node, frame, receipt, commit):
    op = frame["operationId"]
    path = Path(receipt["worktreePath"])
    assert path != node.repo and path.is_dir()
    assert fixture.git(path, "rev-parse", "HEAD") == commit
    assert (path / "marker.txt").read_text() == "This checkout belongs to the closure fixture.\n"
    root = "/api/v1/orch/dispatches/" + op
    binding = {"sessionId":receipt["sessionId"], "operationId":op, "deliveryFence":frame["deliveryFence"]}
    node_headers = fixture.bearer(node.token)
    async with asyncio.timeout(12):
        while True:
            status = ok(await http.post(root+"/start", headers=node_headers, json=binding))
            if status.get("started"):
                break
            assert status.get("pending") is True, status
            await asyncio.sleep(.06)
    assert ok(await http.post(root+"/report", headers=node_headers, json={**binding, "state":"succeeded",
        "turnId":op,"summary":"Verified the marker in the isolated worktree; no new Git commit."}))["changed"]


async def scenario(base, root):
    repo = root / "repo"
    repo.mkdir()
    fixture.git(repo, "init", "-q")
    (repo/"marker.txt").write_text("This checkout belongs to the closure fixture.\n")
    fixture.git(repo, "add", "marker.txt")
    fixture.git(repo, "-c", "user.name=Test", "-c","user.email=test@example.test",
                "-c", "commit.gpgsign=false", "commit", "-qm", "QA fixture")
    fixture.git(repo, "remote", "add", "origin", "https://example.test/qa/closure.git")
    commit = fixture.git(repo, "rev-parse", "HEAD")
    async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=15) as http, async_playwright() as pw:
        owner, access = await register(http, "closure")
        other, _ = await register(http, "other")
        async def create(route, body):
            return ok(await http.post(route, headers=owner, json=body), 201)
        agent = await create("/api/v1/agents", {"name":"Hermes QA"})
        reg = await create("/api/v1/fleet/nodes", {"name":"Isolated receipt producer"})
        node = EvidenceNode(base, repo, reg["node"]["id"], reg["nodeToken"])
        project = await create(DEV+"/projects", {"name":"Closure project", "repoKey":node.key})
        work = await create(DEV+"/workspaces", {"projectId":project["id"], "clientKey":"closure",
            "name":"闭环验收工作区", "desiredNodeId":node.node_id, "desiredBaseSha":commit})
        wid, gen = work["id"], work["generation"]
        grant = await create(TOOLS+"/grants", {"agentId":agent["id"],"scopes":ALL_SCOPES,"devWorkspaceIds":[wid]})
        node_id = uid()
        graph_path = f"{DEV}/workspaces/{wid}/graph"
        async with mcp(base,grant["token"],root,"primary") as tools, node:
            listed = (await tools.rpc("tools/list",{}))["tools"]
            assert {t["name"] for t in listed} == {"ticket_list","ticket_get","ticket_create","ticket_note",
                                                   "workspace_graph","workspace_receipts","workspace_propose"}
            write = {"requestKey":uid(),"title":TITLE,"description":"仅隔离环境","type":"bug",
                     "labels":["qa","core"],"rationale":"验证主机回执与原工单的对应关系"}
            ticket = await tools.call("ticket_create", write)
            tid = ticket["ticketId"]
            assert await tools.call("ticket_create", write) == ticket
            note_input = {"requestKey":uid(),"ticketId":tid,"expectedRevision":ticket["revision"],"note":NOTE}
            note = await tools.call("ticket_note", note_input)
            assert await tools.call("ticket_note", note_input) == note
            draft = {"id":node_id,"title":TASK, "prompt":ACCEPT,"acceptanceCriteria":[ACCEPT],"dependsOn":[],
                     "sourceTicketId":tid,"agentProvider":"opencode"}
            write_graph = {"requestKey":uid(),"workspaceId":wid,"generation":gen,"expectedRevision":0,"nodes":[draft]}
            installed = await tools.call("workspace_propose", write_graph)
            assert await tools.call("workspace_propose", write_graph) == installed
            revision = installed["revision"]
            graph = ok(await http.get(graph_path, headers=owner, params={"generation":gen}))
            assert graph["revision"] == revision and graph["nodes"][0]["sourceTicketId"] == tid
            detail = ok(await http.get(f"{TICKETS}/{tid}", headers=owner))
            assert detail["title"] == TITLE and set(detail["labels"]) == {"qa","core"}
            assert detail["rationale"] == write["rationale"] and detail["type"] == "bug"
            assert detail["authorName"] == "Hermes QA" and detail["authorKind"] == "agent"
            events = ok(await http.get(f"{TICKETS}/{tid}/events", headers=owner))["items"]
            assert [(e["note"], e["authorKind"], e["authorName"]) for e in events if e["kind"] == "note"] == [(NOTE, "agent", "Hermes QA")]
            assert (await http.get(f"{TICKETS}/{tid}", headers=other)).status_code == 404
            assert (await http.get(graph_path, headers=other, params={"generation":gen})).status_code == 404
            assert (await http.get(graph_path, params={"generation":gen})).status_code in (401,403)
            assert (await http.put(graph_path, headers=owner,json={"generation":gen,
                "expectedRevision":0,"nodes":[draft]})).status_code == 409
            bad_draft = {**write_graph,"requestKey":uid(),"expectedRevision":revision,
                         "nodes":[{**draft,"state":"succeeded","headSha":commit}]}
            await tools.call("workspace_propose",bad_draft,denied=True)
            wire_graph = await tools.call("workspace_graph",{"workspaceId":wid,"generation":gen})
            assert wire_graph["revision"] == revision and wire_graph["nodes"][0]["title"] == TASK
            no_targets = await create(TOOLS+"/grants",{"agentId":agent["id"],"scopes":["ticket:create"]})
            async with mcp(base,no_targets["token"],root,"write-only") as limited:
                offered = (await limited.rpc("tools/list",{}))["tools"]
                assert [t["name"] for t in offered] == ["ticket_create"]
                await limited.call("ticket_get",{"ticketId":tid},denied=True)
                await limited.call("workspace_graph",{"workspaceId":wid,"generation":gen},denied=True)
            # Register a legitimate sibling dev workspace outside this grant's explicit allowlist.
            sibling = await create(DEV+"/workspaces",{"projectId":project["id"],"clientKey":"sibling",
                "name":"其他工作区","desiredNodeId":node.node_id,"desiredBaseSha":commit})
            await tools.call("workspace_graph", {"workspaceId":sibling["id"],"generation":gen},denied=True)
            assert ok(await http.get(RUNS, headers=owner))["items"] == [] and node.count == 0

            browser = await pw.chromium.launch(executable_path=os.environ["SMOKE_CHROMIUM"], headless=True,
                args=[] if os.name == "nt" else ["--no-sandbox","--no-zygote","--single-process","--disable-gpu","--disable-dev-shm-usage"])
            try:
                page = await browser.new_page(viewport={"width":1440,"height":930})
                problems, sends, committed = [], [], []
                page.on("pageerror",lambda exc:problems.append(str(exc)))
                async def local_only(route):
                    req = route.request
                    if not req.url.startswith(base + "/"):
                        return await route.abort()
                    if req.method == "POST" and req.url == base+RUNS:
                        sends.append(req.post_data_json)
                        if len(sends) == 1:
                            saved = await route.fetch()
                            assert saved.status == 201
                            committed.append((await saved.json())["id"])
                            return await route.abort("failed")
                    await route.continue_()
                await page.route("**/*",local_only)
                await page.add_init_script(f"if (location.origin==={json.dumps(base)}) "
                    f"localStorage.setItem('studiolo:access-token',{json.dumps(access)});")
                page.set_default_timeout(16000)
                await page.goto(base+f"/dev-inbox?ticket={tid}")
                await expect(page.get_by_role("heading",name=re.compile("^"+re.escape(TITLE)+r"([ ]|$)"))).to_be_visible()
                await expect(page.get_by_text(NOTE,exact=False).last).to_be_visible()
                await page.goto(base+f"/dev-workspaces?workspace={wid}")
                graph_button = page.locator(f'button[data-graph-node="{node_id}"]:visible').first
                await expect(graph_button).to_be_visible()
                await page.reload()
                await expect(graph_button).to_be_visible()
                await graph_button.click()
                form = page.get_by_role("form",name="行动节点草稿")
                model = form.get_by_role("combobox",name="OpenCode 模型")
                await expect(model.locator(f'option[value="{MODEL}"]')).to_be_attached()
                await model.select_option(MODEL)
                submit = form.get_by_role("button",name="提交任务",exact=True)
                await expect(submit).to_be_enabled()
                assert node.count == 0 and not sends and ok(await http.get(RUNS,headers=owner))["items"] == []
                node.approved = True
                await submit.click()
                frame, receipt = await asyncio.wait_for(node.delivered.get(), 18)
                assert len(sends) == 1 and committed and sends[0]["tasks"][0]["actionNodeId"] == node_id
                assert frame["devWorkspaceId"] == wid and frame["workspaceGeneration"] == gen
                # Capture a real start + final report after reading the actual file at the checkout.
                await run_local_check(http,node,frame,receipt,commit)
                async with page.expect_response(lambda r:r.url == base+RUNS and r.request.method == "POST") as replayed:
                    await submit.click()
                replay = await replayed.value
                assert replay.status == 200 and (await replay.json())["id"] == committed[0]
                assert len(sends)==2 and sends[0]==sends[1] and node.count==1
                changed = {**sends[0], "title":"Different intent with previously used key"}
                assert (await http.post(RUNS, headers=owner,json=changed)).status_code==409
                op = frame["operationId"]
                graph = ok(await http.get(graph_path,headers=owner,params={"generation":gen}))
                attempts = graph["nodes"][0]["attempts"]
                assert len(attempts)==1 and attempts[0]["dispatchId"]==op and attempts[0]["receiptReceived"]
                assert attempts[0]["checkoutId"]==frame["checkoutId"] and graph["nodes"][0]["runId"]==committed[0]
                assert not attempts[0].get("headSha"), "Baseline SHA is not evidence of a new commit"
                projection = await tools.call("workspace_receipts",{"workspaceId":wid,"generation":gen})
                assert projection["nodes"][0]["attempts"][0]["dispatchId"]==op
                assert str(repo) not in json.dumps(projection,ensure_ascii=False)
                await page.goto(base+f"/dev-inbox?ticket={tid}")
                await expect(page.get_by_role("heading",name=re.compile("^"+re.escape(TITLE)+r"([ ]|$)"))).to_be_visible()
                link = page.locator(f'a[href*="workspace={wid}"][href*="session={op}"]')
                await expect(link).to_be_visible()
                href = await link.get_attribute("href")
                await link.click()
                assert href and op in page.url
                credentials = page.locator("details.cred-details")
                await credentials.locator("summary").click()
                await expect(credentials.get_by_text(op,exact=True)).to_be_visible()
                await expect(credentials.get_by_text(frame["checkoutId"],exact=True)).to_be_visible()
                # A missing deep link must not fall back to the one real attempt we just made.
                missing = uid()
                async with page.expect_response(lambda r:r.url.endswith("/sessions/"+missing) and r.request.method=="GET") as lookup:
                    await page.goto(base+f"/dev-workspaces?workspace={wid}&session={missing}")
                assert (await lookup.value).status==404
                await expect(page.get_by_text("本次暂无可核对的工作树回执。",exact=True)).to_be_visible()
                await expect(page.locator("details.cred-details")).to_have_count(0)
                assert (await http.get(f"{DEV}/workspaces/{sibling['id']}/sessions/{op}",headers=owner)).status_code==404
                # Old generations remain readable, never rewritten by the new generation.
                ok(await http.post(f"{DEV}/workspaces/{wid}/renew",headers=owner,json={"expectedGeneration":gen,
                    "desiredNodeId":node.node_id,"desiredBaseSha":commit}))
                await tools.call("workspace_propose",{**write_graph,"requestKey":uid(),
                    "expectedRevision":revision,"nodes":[]},denied=True)
                current = await tools.call("workspace_graph",{"workspaceId":wid,"generation":gen+1})
                assert current["nodes"]==[] and current["revision"]==0
                historical = await tools.call("workspace_receipts",{"workspaceId":wid,"generation":gen})
                assert historical==projection
                await page.goto(base+href)
                await credentials.locator("summary").click()
                await expect(credentials.get_by_text(op,exact=True)).to_be_visible()
                await expect(page.get_by_role("complementary",name="节点属性与工作树回执").get_by_text("G1 · 历史",exact=True)).to_be_visible()
                assert (await http.delete(f"{TOOLS}/grants/{grant['id']}",headers=owner)).status_code==204
                await tools.call("ticket_create",write,denied=True)
                runs = ok(await http.get(RUNS,headers=owner))["items"]
                assert len(runs)==1 and runs[0]["id"]==committed[0]
                assert not problems, problems
                print("PASS: real stdio MCP ticket, note and graph, authenticated Core + PostgreSQL, "
                      "cross-refresh Vue graph, zero pre-approval runs, single manual delivery with loss/replay, "
                      "real Git worktree and fenced Node report, scoped and revoked grants, exact historical backlink, "
                      "missing deep link stays empty, no invented commit. "
                      "Scripted MCP client; no actual Hermes model or Windows native app.")
            finally:
                await browser.close()


async def main():
    with TemporaryDirectory(prefix="studiolo-control-closure-") as temp, socket.socket() as listener:
        listener.bind(("127.0.0.1",0))
        server = uvicorn.Server(uvicorn.Config(fixture.app,lifespan="on",log_level="error",access_log=False,
            timeout_graceful_shutdown=4))  # Edge can close a loopback socket after its Proactor callback.
        runner = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(30):
                while not server.started:
                    if runner.done():
                        runner.result()
                    await asyncio.sleep(.05)
            await scenario(f"http://127.0.0.1:{listener.getsockname()[1]}",Path(temp))
        finally:
            server.should_exit=True
            await runner


if __name__ == "__main__":
    asyncio.run(main())
