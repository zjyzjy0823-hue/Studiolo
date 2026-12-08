"""Local Chromium against authenticated Core + PostgreSQL. No Node or provider work."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
from uuid import uuid4

import httpx
import uvicorn
from playwright.async_api import async_playwright, expect

spec = importlib.util.spec_from_file_location("workspace_browser_fixture", Path(__file__).with_name("dev-workspace-session.browser.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)  # checks DATABASE_URL is a disposable loopback fixture

DEV = fixture.DEV
PREFIX = "studiolo:dev-workspace-layout:v1:"


async def account(http, names):
    async def post(path, payload, headers=None):
        return fixture.checked(await http.post(path, json=payload, headers=headers), 201)

    login = await post("/api/v1/auth/register", {"username": "layout_" + uuid4().hex[:12], "password": "local-fixture-only-98"})
    token = login["access_token"]
    owner = fixture.bearer(token)
    node = await post("/api/v1/fleet/nodes", {"name": "Offline fixture", "platform": "linux"}, owner)
    project = await post(f"{DEV}/projects", {"name": "Layout fixture", "repoKey": "git:" + "a" * 64}, owner)
    rows = [await post(f"{DEV}/workspaces", {"projectId": project["id"], "clientKey": name.replace(" ", "-"),
                       "name": name, "desiredNodeId": node["node"]["id"], "desiredBaseSha": "b" * 40}, owner)
            for name in names]
    return token, rows


async def scenario(base):
    async with httpx.AsyncClient(base_url=base, trust_env=False) as http, async_playwright() as pw:
        owner, (a, b) = await account(http, ["Layout A", "Layout B"])
        peer, (affiliate,) = await account(http, ["Layout A"])
        browser = await pw.chromium.launch(executable_path=os.environ["SMOKE_CHROMIUM"], headless=True,
            args=["--no-sandbox", "--no-zygote", "--single-process", "--disable-gpu", "--disable-dev-shm-usage"])
        try:
            page = await browser.new_page(viewport={"width": 1460, "height": 960})
            async def same_origin(route):
                if route.request.url.startswith(base + "/"):
                    await route.continue_()
                else:
                    await route.abort()
            await page.route("**/*", same_origin)
            await page.add_init_script(
                f"if (location.origin === {json.dumps(base)} && !localStorage.getItem('studiolo:access-token'))"
                f" localStorage.setItem('studiolo:access-token',{json.dumps(owner)});")
            layout = page.get_by_role("group", name="工作区布局", exact=True)
            split = layout.get_by_role("button", name="宽屏分栏", exact=True)
            stacked = layout.get_by_role("button", name="纵向", exact=True)

            async def view(workspace, selected):
                await expect(page.get_by_role("heading", name=workspace["name"], exact=True)).to_be_visible()
                if not await layout.is_visible():
                    await page.get_by_role("button", name="工作区更多操作").click()
                await expect(selected).to_have_attribute("aria-pressed", "true")

            def url(row):
                return f"{base}/dev-workspaces?workspace={row['id']}"

            async def pref_rows():
                return await page.evaluate("(prefix) => Object.keys(localStorage).filter(k => k.startsWith(prefix))"
                                     ".map(k => [k, localStorage.getItem(k)])", PREFIX)

            async def columns():
                return await page.locator(".bottom-split").evaluate(
                    "(el) => getComputedStyle(el).gridTemplateColumns.trim().split(/ +/).length")
            await page.goto(url(a))
            await view(a, split)
            assert await columns() == 2
            assert await pref_rows() == []
            await stacked.click()
            await view(a, stacked)
            assert await columns() == 1
            rows = await pref_rows()
            assert len(rows) == 1 and re.fullmatch(re.escape(PREFIX) + "[a-f0-9]{64}", rows[0][0]) and rows[0][1] == "stacked"
            assert all(raw not in rows[0][0] for raw in (owner, base, a["id"], a["workspaceId"]))

            await page.set_viewport_size({"width": 390, "height": 844})
            await view(a, stacked)
            assert await columns() == 1
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            await page.set_viewport_size({"width":1460,"height":960})
            await page.reload()
            await view(a, stacked)
            assert await columns() == 1

            # Another record/account must not inherit or overwrite A's preference.
            await page.goto(url(b))
            await view(b, split)
            assert await pref_rows() == rows
            await page.evaluate("token => localStorage.setItem('studiolo:access-token', token)", peer)
            await page.goto(url(affiliate))
            await view(affiliate, split)
            assert await pref_rows() == rows
            await page.evaluate("token => localStorage.setItem('studiolo:access-token', token)", owner)
            await page.goto(url(a))
            await view(a, stacked)
            await split.click()
            await view(a, split)
            assert await pref_rows() == []
            await page.set_viewport_size({"width":390,"height":844})
            assert await columns() == 1
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            await page.set_viewport_size({"width":1460,"height":960})
            await page.reload()
            await view(a, split)

            # A policy denying storage still permits this view's temporary choice.
            await page.evaluate("""prefix => {
                const original = Storage.prototype.setItem;
                Storage.prototype.setItem = function(key, value) {
                    if (key.startsWith(prefix)) throw new DOMException('blocked fixture', 'QuotaExceededError');
                    return original.call(this, key, value);
                }
            }""", PREFIX)
            await stacked.click()
            await view(a, stacked)
            await expect(page.get_by_text("临时布局，离开此页后不保留。窄屏始终纵向。")).to_be_visible()
            assert await pref_rows() == []
            await page.reload()
            await view(a, split)
        finally:
            await browser.close()


async def main():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(fixture.app, lifespan="on", log_level="error", access_log=False))
        work = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if work.done():
                        work.result()
                    await asyncio.sleep(.03)
            await scenario(f"http://127.0.0.1:{listener.getsockname()[1]}")
            print("PASS: same-browser reload, workspace and account isolation, 390 px single-column, reset, storage denial.")
        finally:
            server.should_exit = True
            await work


if __name__ == "__main__":
    asyncio.run(main())
