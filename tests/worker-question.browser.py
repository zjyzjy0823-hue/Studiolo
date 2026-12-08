"""Real browser/Core/PG/WS/Git, with an explicit fixture worker using the D06 API."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
from uuid import uuid4

import httpx
from playwright.async_api import async_playwright, expect

fixture = importlib.util.spec_from_file_location("session_smoke", Path(__file__).with_name("dev-workspace-session.browser.py"))
smoke = importlib.util.module_from_spec(fixture)
fixture.loader.exec_module(smoke)  # same disposable database guard as the session smoke
smoke.app.add_api_route("/universe", smoke.frontend)


async def scenario(base, repo, commit, state):
    checked, bearer = smoke.checked, smoke.bearer
    async with httpx.AsyncClient(base_url=base, trust_env=False) as http, async_playwright() as pw:
        account = checked(await http.post("/api/v1/auth/register", json={
            "username": f"d06_{uuid4().hex[:12]}", "password":"isolated-local-fixture",
        }), 201)
        owner = bearer(account["access_token"])
        reg = checked(await http.post("/api/v1/fleet/nodes", headers=owner, json={"name":"Fixture worker"}), 201)
        node_id, auth = reg["node"]["id"], bearer(reg["nodeToken"])
        project = checked(await http.post(smoke.DEV + "/projects", headers=owner, json={
            "name":"Question fixture", "repoKey":smoke.project_identity(repo,(repo,))["projectKey"],
        }), 201)
        workspace = checked(await http.post(smoke.DEV + "/workspaces", headers=owner, json={
            "name":"D06", "projectId":project["id"], "clientKey":"fixture", "desiredNodeId":node_id,
            "desiredBaseSha":commit,
        }), 201)
        node = smoke.FixtureNode(base, reg["nodeToken"], repo, state)
        browser = await pw.chromium.launch(executable_path=os.environ["SMOKE_CHROMIUM"], headless=True,
            args=["--no-sandbox", "--no-zygote", "--single-process", "--disable-gpu", "--disable-dev-shm-usage"])
        try:
            await node.connect()
            run = checked(await http.post(smoke.RUNS, headers=owner, json={"title":"Question demo", "tasks":[{
                "key":"worker", "title":"Worker", "provider":"opencode", "isolation":"worktree",
                "devWorkspaceId":workspace["id"], "workspaceGeneration":1, "baseSha":commit,
                "payload":{"nodeId":node_id,"cwd":str(repo),"prompt":"fixture only"},
            }]}), 201)
            frame, receipt, scope, journal = await asyncio.wait_for(node.delivered.get(), 15)
            op, session = frame["operationId"], receipt["sessionId"]
            dispatch = f"/api/v1/orch/dispatches/{op}"
            proof = {"sessionId":session, "deliveryFence":frame["deliveryFence"]}
            async with asyncio.timeout(12):
                while True:
                    value = checked(await http.post(dispatch+"/start",headers=auth,json={**proof,"operationId":op}))
                    if value.get("started"): break
                    assert value.get("pending")
                    await asyncio.sleep(.08)
            assert journal.update(scope, op, "ready", "claimed")
            proof["requestKey"] = "design-step:1"
            gate = checked(await http.post(dispatch+"/questions",headers=auth,json={**proof,"question":"应选择哪种夹具？"}))
            profile = await browser.new_context(viewport={"width":1280,"height":900})
            page = await profile.new_page()
            async def local_only(route):
                if route.request.url.startswith(base + "/"):
                    await route.continue_()
                else:
                    await route.abort()
            await page.route("**/*", local_only)
            await page.add_init_script(f"if(location.origin === {json.dumps(base)}) localStorage.setItem('studiolo:access-token',{json.dumps(account['access_token'])})")
            page.set_default_timeout(14000)
            await page.goto(base+"/universe", wait_until="domcontentloaded")
            await page.get_by_role("button",name=re.compile("定位待.*Gate")).click()
            await expect(page.get_by_text("应选择哪种夹具？", exact=True)).to_be_visible()
            await expect(page.get_by_role("button",name="批准",exact=True)).to_have_count(0)
            await expect(page.get_by_role("button",name="拒绝",exact=True)).to_have_count(0)
            await page.get_by_role("textbox",name="给本次 Worker 尝试的答复").fill("使用夹具 B")
            async with page.expect_response(lambda res: res.url.endswith(f"/gates/{gate['id']}/answer")) as response:
                await page.get_by_role("button",name="回复本次尝试").click()
            assert (await response.value).status == 200
            stored = checked(await http.post(dispatch+"/questions/read",headers=auth,json=proof))
            assert stored["status"]=="answered" and stored["decisionNote"]=="使用夹具 B"
            duplicate = await http.post(f"/api/v1/fleet/orch/gates/{gate['id']}/answer", headers=owner, json={
                "dispatchId":op, "requestKey":proof["requestKey"], "answer":"different answer"})
            assert duplicate.status_code==409
            saved = checked(await http.get(smoke.RUNS+"/"+run["id"], headers=owner))
            assert len(saved["gates"])==1 and len(saved["tasks"][0]["dispatches"])==1 and node.delivered.empty()
            print("PASS real Chromium answer UI, PostgreSQL/Core + registered worktree dispatch, fixture Worker reads exact Unicode reply, duplicate 409; no model or native client.")
        finally:
            await node.disconnect()
            await browser.close()


if __name__ == "__main__":
    smoke.scenario = scenario
    asyncio.run(smoke.main())
