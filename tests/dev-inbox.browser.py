"""Chromium test on a disposable loopback Core and PostgreSQL; no external connector."""
import asyncio
import json
import os
import re
from pathlib import Path
import socket
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import uvicorn
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import async_playwright, expect

db = urlsplit(os.environ["DATABASE_URL"])
if (db.hostname, db.username, db.path) != ("127.0.0.1", "fixture", "/studiolo_test_dev_inbox"):
    raise RuntimeError("Requires disposable fixture@127.0.0.1/studiolo_test_dev_inbox; never use production")
if os.environ.get("STUDIOLO_DEV_INBOX") != "1":
    raise RuntimeError("Enable the isolated development inbox")
from app.main import app

DIST = Path(os.environ.get("STUDIOLO_INBOX_SMOKE_DIST", Path.cwd() / "dist"))
app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="dev_inbox_assets")


@app.get("/dev-inbox", include_in_schema=False)
def inbox_app():
    return FileResponse(DIST / "index.html")


async def exercise(base):
    async with async_playwright() as pw, httpx.AsyncClient(base_url=base, trust_env=False) as http:
        async def signup():
            r = await http.post("/api/v1/auth/register", json={"username": "d07_" + uuid4().hex[:12],
                                                               "password": "fixtures-only-No1!"})
            r.raise_for_status()
            return r.json()["access_token"]
        owner, other = await signup(), await signup()
        browser = await pw.chromium.launch(executable_path=os.environ["SMOKE_CHROMIUM"], headless=True,
                    args=["--no-sandbox", "--no-zygote", "--single-process", "--disable-gpu", "--disable-dev-shm-usage"])
        errors = []
        async def init(context, token):
            async def local_only(route):
                if route.request.url.startswith(base + "/"):
                    await route.continue_()
                else:
                    await route.abort()
            await context.route("**/*", local_only)
            await context.add_init_script(
                f"if(location.origin === {json.dumps(base)}) localStorage.setItem('studiolo:access-token', {json.dumps(token)});")
            page = await context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(10000)
            return page
        try:
            user_context = await browser.new_context(viewport={"width": 1280, "height": 850})
            page = await init(user_context, owner)
            await page.goto(base + "/dev-inbox", wait_until="domcontentloaded")
            await page.get_by_role("button", name="新建工单", exact=True).click()
            dlg = page.get_by_role("dialog", name="新建工单")
            await dlg.get_by_role("button", name="Bug 反馈", exact=True).click()
            await dlg.get_by_label("工单标题", exact=True).fill("编译后的浏览器工单")
            await dlg.get_by_label("为什么要开这个工单", exact=True).fill("保存结构化动机")
            await dlg.get_by_label("详细说明", exact=True).fill("保留精确工单链接")
            await dlg.get_by_role("button", name="os:windows", exact=True).click()
            await page.get_by_role("button", name="创建工单").click()
            heading = page.get_by_role("heading", name=re.compile("编译后的浏览器工单"))
            await expect(heading).to_be_visible()
            await expect(dlg).not_to_be_visible()
            await expect(page.get_by_text("保存结构化动机", exact=True)).to_be_visible()
            await expect(page.locator(".issue-hero").get_by_text("os:windows", exact=True)).to_be_visible()
            await page.get_by_role("button", name="开始处理", exact=True).click()
            await expect(page.get_by_role("button", name="退回待处理", exact=True)).to_be_visible()
            await page.get_by_label("处理中", exact=True).click()
            await expect(page.locator(".gh-row")).to_have_count(1)
            await page.get_by_label("工单类型筛选").select_option("feature")
            await expect(page.locator(".gh-row")).to_have_count(0)
            await page.get_by_label("工单类型筛选").select_option("bug")
            await expect(page.locator(".gh-row")).to_have_count(1)
            deep = page.url
            assert "?ticket=" in deep
            await page.get_by_label("跟进备注").fill("第一次跟进")
            await page.get_by_role("button", name="添加备注").click()
            await expect(page.get_by_text("第一次跟进", exact=True)).to_be_visible()
            # A second tab holds the original revision when the first tab resolves the ticket.
            peer = await user_context.new_page()
            await peer.goto(deep)
            await expect(peer.get_by_text("第一次跟进", exact=True)).to_be_visible()
            await expect(peer.get_by_text("保存结构化动机", exact=True)).to_be_visible()
            await expect(peer.locator(".issue-hero").get_by_text("os:windows", exact=True)).to_be_visible()
            await page.get_by_role("button", name="标记已处理").click()
            await expect(page.get_by_role("button", name="重新打开", exact=True)).to_be_visible()
            await peer.get_by_role("button", name="标记已处理").click()
            await expect(peer.get_by_role("alert")).to_contain_text("已变更")
            await peer.reload()
            await expect(peer.get_by_role("button", name="重新打开", exact=True)).to_be_visible()
            await peer.get_by_role("button", name="重新打开", exact=True).click()
            await expect(peer.get_by_role("button", name="标记已处理", exact=True)).to_be_visible()
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.reload()
            await expect(heading).to_be_visible()
            assert await page.get_by_text("第一次跟进", exact=True).count() == 1
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            foreign_context = await browser.new_context()
            stranger = await init(foreign_context, other)
            await stranger.goto(deep)
            await expect(stranger.get_by_role("alert")).to_contain_text("无权查看")
            assert await stranger.get_by_text("第一次跟进", exact=True).count() == 0
            assert not errors, errors
            print("PASS: typed ticket creation, structured metadata, underlying queue filters, stable detail link, note, stale second-tab refusal, reopen, mobile-width refresh and foreign-tenant denial.")
        finally:
            await browser.close()


async def main():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="error", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(.05)
            await exercise(f"http://127.0.0.1:{listener.getsockname()[1]}")
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    asyncio.run(main())
