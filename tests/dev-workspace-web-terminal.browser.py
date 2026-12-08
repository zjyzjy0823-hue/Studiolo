"""Two Chromium clients sharing only an existing, disposable workspace PTY."""
import asyncio
import json
import os
from pathlib import Path
import runpy
import shlex
import sys
from uuid import uuid4

import httpx
from playwright.async_api import async_playwright, expect

ctl = runpy.run_path(str(Path(__file__).with_name("dev-workspace-control.smoke.py")))
fixture = ctl["fixture"]
checked, bearer = ctl["checked"], ctl["bearer"]
DEV, RUNS, Node, Client = (ctl[k] for k in ("DEV", "RUNS", "TargetNode", "FleetClient"))
ACQUIRE, RELEASE, ACTION = (ctl[k] for k in ("ACQUIRE", "RELEASE", "ACTION"))
ENABLED = os.getenv("STUDIOLO_WORKSPACE_CONTROL") == "1"


async def bootstrap(http, base, repo, commit, state):
    token = checked(await http.post("/api/v1/auth/register", json={
        "username": f"d04web_{uuid4().hex[:12]}", "password": "temporary-fixture-only-42",
    }), 201)["access_token"]
    auth = bearer(token)
    host = checked(await http.post("/api/v1/fleet/nodes", headers=auth, json={"name": "Web fixture Node"}), 201)
    node_id, node_token = host["node"]["id"], host["nodeToken"]
    project = checked(await http.post(f"{DEV}/projects", headers=auth, json={
        "repoKey": fixture["project_identity"](repo, (repo,))["projectKey"], "name": "Web lease fixture",
    }), 201)
    workspace = checked(await http.post(f"{DEV}/workspaces", headers=auth, json={
        "projectId": project["id"], "clientKey": "web-lease-fixture", "name": "Web lease fixture workspace",
        "desiredNodeId": node_id, "desiredBaseSha": commit,
    }), 201)
    node = Node(base, node_token, repo, state, enable_control=True)
    await node.connect()
    try:
        checked(await http.post(RUNS, headers=auth, json={"title": "Web lease fixture", "tasks": [{
            "key": "web-fixture", "title": "Web terminal test attempt", "provider": "opencode", "isolation": "worktree",
            "devWorkspaceId": workspace["id"], "workspaceGeneration": 1, "baseSha": commit,
            "payload": {"nodeId": node_id, "cwd": str(repo), "model": "opencode-go/deepseek-v4.1-flash",
                        "prompt": "Synthetic test; no model or remote shell"},
        }]}), 201)
        frame, receipt, scope, journal = await asyncio.wait_for(node.delivered.get(), 12)
        op, session = frame["operationId"], receipt["sessionId"]
        async with asyncio.timeout(9):
            while True:
                started = checked(await http.post(f"/api/v1/orch/dispatches/{op}/start", headers=bearer(node_token), json={
                    "sessionId": session, "operationId": op, "deliveryFence": frame["deliveryFence"],
                }))
                if started.get("started") is True:
                    break
                assert started.get("pending") is True, started
                await asyncio.sleep(.04)
        assert journal.update(scope, op, "ready", "claimed")
        node.record({"sessionId": session, "dispatchId": op, "provider": "opencode"})
        target = {"devWorkspaceId": workspace["id"], "dispatchId": op, "workspaceGeneration": 1}
        return token, node, target
    except BaseException:
        await node.disconnect()
        raise


async def init_browser(browser, base, token, link, *, mobile=False):
    page = await browser.new_page(viewport={"width": 390 if mobile else 1300, "height": 844 if mobile else 900},
                                  is_mobile=mobile, has_touch=mobile)
    page.set_default_timeout(13000)
    commands, errors = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))

    async def same_origin(route):
        if route.request.url.startswith(base + "/"):
            await route.continue_()
        else:
            await route.abort()

    await page.route("**/*", same_origin)
    # Instrument the local fixture-origin Fleet socket only.
    await page.add_init_script(f"""
    if (location.origin === {json.dumps(base)}) {{
      localStorage.setItem('studiolo:access-token', {json.dumps(token)});
      window.fixtureControlReplies = {{}};
      window.fixtureTerminalEvents = [];
      window.WebSocket = new Proxy(window.WebSocket, {{
        construct(target, args) {{
          const socket = Reflect.construct(target, args);
          if (String(args[0]).endsWith('/ws/fleet/client')) {{
            window.fixtureFleetSocket = socket;
            socket.addEventListener('message', event => {{
              const data = JSON.parse(event.data);
              if (['WorkspaceControlResult', 'Pong'].includes(data.type)) window.fixtureControlReplies[data.requestId] = data;
              if (['TerminalOutput', 'TerminalClosed'].includes(data.type)) window.fixtureTerminalEvents.push(data);
            }});
          }}
          return socket;
        }}
      }});
    }}
    """)

    def socket_opened(socket):
        if socket.url.endswith("/ws/fleet/client"):
            def sent(payload):
                wire = json.loads(payload)
                if wire.get("type") in (ACQUIRE, RELEASE, ACTION, "workspace.control.renew"):
                    commands.append(wire)
            socket.on("framesent", sent)

    page.on("websocket", socket_opened)
    await page.goto(link, wait_until="domcontentloaded")
    await expect(page.get_by_text(fixture["TEXT"], exact=True)).to_be_visible()
    await page.get_by_role("button", name="受控终端", exact=True).click()
    panel = page.get_by_role("region", name="工作区 Web 终端")
    await expect(panel.get_by_role("heading", name="工作区终端")).to_be_visible()
    return page, panel, commands, errors


async def terminal_wire(page):
    # Await a round-trip on exactly this client's FIFO before inspecting its
    # observations, not timing or what the Vue panel happened to render.
    marker = str(uuid4())
    await page.evaluate("(id) => window.fixtureFleetSocket.send(JSON.stringify({type: 'node.ping', requestId: id}))", marker)
    await page.wait_for_function("(id) => window.fixtureControlReplies[id]?.type === 'Pong'", arg=marker)
    return await page.evaluate("window.fixtureTerminalEvents")


async def scenario(base, repo, commit, state):
    home = state.parent / "fixture-home"
    home.mkdir()
    (home / ".zshrc").write_text("PROMPT='fixture> '\n", encoding="utf-8")
    (home / ".bashrc").write_text("PS1='fixture> '\n", encoding="utf-8")
    os.environ.update(HOME=str(home), ZDOTDIR=str(home), LC_ALL="C.UTF-8")
    async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=12) as http, async_playwright() as playwright:
        token, node, target = await bootstrap(http, base, repo, commit, state)
        browser = None
        try:
            original = None
            if ENABLED:
                # Start one disposable workspace PTY through the authorized
                # D04 flow before the two independent browsers connect.
                seeder = await Client.connect(base, token)
                try:
                    acquired = ctl["accepted"](await seeder.call(ACQUIRE, target))["lease"]
                    params = {**target, "fence": acquired["fence"]}
                    original = ctl["accepted"](await seeder.call(ACTION, {**params, "action": "open"}))["terminal"]
                    assert original["pty"]
                    await seeder.text("fixture> ")
                    ctl["accepted"](await seeder.call(RELEASE, params))
                finally:
                    await seeder.ws.close()
            browser = await playwright.chromium.launch(
                executable_path=os.environ["SMOKE_CHROMIUM"], headless=True,
                args=["--no-sandbox", "--no-zygote", "--single-process", "--disable-gpu", "--disable-dev-shm-usage"],
            )
            link = f"{base}/dev-workspaces?workspace={target['devWorkspaceId']}&session={target['dispatchId']}"
            a, pa, sent_a, errors_a = await init_browser(browser, base, token, link)
            if not ENABLED:
                await expect(pa.get_by_text("当前 Core 未启用 Web 受控终端。会话摘录仍可读取。")).to_be_visible()
                await expect(pa.get_by_role("button", name="取得终端控制")).to_be_disabled()
                assert not sent_a and not errors_a
                print("PASS: default-off Core keeps D05 readable, sends no writable action.")
                return
            assert original is not None
            b, pb, sent_b, errors_b = await init_browser(browser, base, token, link, mobile=True)
            assert await b.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not sent_a and not sent_b
            await pa.get_by_role("button", name="取得终端控制").click()
            await expect(pa.get_by_test_id("workspace-terminal-id")).to_have_text(original["terminalId"])
            await pb.get_by_role("button", name="取得终端控制").click()
            await expect(pb.get_by_role("alert")).to_contain_text("另一个客户端持有控制权")
            assert not await pb.get_by_role("textbox", name="工作区终端输入").count()

            async def line(panel, value, expected):
                field = panel.get_by_role("textbox", name="工作区终端输入")
                await field.fill(value)
                await field.press("Enter")
                await expect(panel.get_by_role("log", name="工作区终端输出")).to_contain_text(expected)

            await line(pa, "printf 'WEB_A:%s\\n' '中文'", "WEB_A:中文")
            await pa.get_by_role("spinbutton", name="列数").fill("73")
            await pa.get_by_role("spinbutton", name="行数").fill("25")
            await pa.get_by_role("button", name="设置尺寸").click()
            await expect(pa.get_by_role("status")).to_have_text("工作区终端尺寸已设为 73 列 × 25 行。")
            await line(pa, "stty size", "25 73")
            assert not await terminal_wire(b), "an observing connection must receive no terminal frames"
            # Read the actual terminal bytes for a direction key and Ctrl+C in raw mode.
            # This is not a claim about full-screen rendering or Windows ConPTY.
            program = ("import os,tty,termios; old=termios.tcgetattr(0); tty.setraw(0); "
                       "print('KEY_'+'READY',flush=True); data=b''.join(os.read(0, 1) for _ in range(4)); "
                       "termios.tcsetattr(0,termios.TCSANOW,old); print('KEY_GOT:'+data.hex(),flush=True)")
            await line(pa, f'{shlex.quote(sys.executable)} -c "{program}"', "KEY_READY")
            await pa.get_by_role("button", name="↑", exact=True).click()
            await pa.get_by_role("button", name="Ctrl+C", exact=True).click()
            await expect(pa.get_by_role("log", name="工作区终端输出")).to_contain_text("KEY_GOT:1b5b4103")
            old = next(command["body"] for command in sent_a if command.get("body", {}).get("action") == "input")
            await pa.get_by_role("button", name="释放终端控制").click()
            await expect(pa.get_by_role("status")).to_have_text("已释放控制。原终端未关闭。")
            await pb.get_by_role("button", name="取得终端控制").click()
            await expect(pb.get_by_test_id("workspace-terminal-id")).to_have_text(original["terminalId"])
            assert await b.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

            stale_id = str(uuid4())
            await a.evaluate("(frame) => window.fixtureFleetSocket.send(JSON.stringify(frame))", {
                "type": ACTION, "requestId": stale_id,
                "body": {**old, "data": "printf 'STALE_WEB_INPUT\\n'\n"},
            })
            await a.wait_for_function("(id) => window.fixtureControlReplies[id]?.code === 'workspace_control_not_owned'",
                                      arg=stale_id)
            await line(pb, "printf 'WEB_B:%s\\n' 'same terminal'", "WEB_B:same terminal")
            assert "STALE_WEB_INPUT" not in (await pb.get_by_role("log", name="工作区终端输出").inner_text())
            assert all(frame.get("body", {}).get("action") != "open" for frame in [*sent_a, *sent_b])

            assert not any("WEB_B:" in x.get("data", "") for x in await terminal_wire(a)), "former owner received output"
            await node.disconnect()
            await expect(pb.get_by_role("button", name="取得终端控制")).to_be_disabled()
            await expect(pb.get_by_role("textbox", name="工作区终端输入")).to_have_count(0)
            # Keeping the Node process alive is intentional; its WebSocket is replaced.
            acquire_count = sum(frame["type"] == ACQUIRE for frame in sent_b)
            await node.connect()
            take_b = pb.get_by_role("button", name="取得终端控制")
            await expect(take_b).to_be_enabled()
            assert sum(frame["type"] == ACQUIRE for frame in sent_b) == acquire_count
            await take_b.click()
            await expect(pb.get_by_test_id("workspace-terminal-id")).to_have_text(original["terminalId"])
            await line(pb, "printf 'RECONNECTED:%s\\n' '原终端'", "RECONNECTED:原终端")

            # On a fresh browser transport, no writes or retakes are replayed.
            acquire_count = sum(frame["type"] == ACQUIRE for frame in sent_b)
            await b.reload(wait_until="domcontentloaded")
            await b.get_by_role("button", name="受控终端", exact=True).click()
            await expect(take_b).to_be_enabled()
            assert sum(frame["type"] == ACQUIRE for frame in sent_b) == acquire_count
            await take_b.click()
            await expect(pb.get_by_test_id("workspace-terminal-id")).to_have_text(original["terminalId"])
            field = pb.get_by_role("textbox", name="工作区终端输入")
            await field.fill("exit")
            await field.press("Enter")
            await expect(pb.get_by_role("status")).to_contain_text("终端已退出")
            await expect(field).to_have_count(0)
            assert not any(x["type"] == "TerminalClosed" for x in await terminal_wire(a))
            await pb.get_by_role("button", name="释放终端控制").click()
            await expect(pb.get_by_role("status")).to_have_text("已释放控制。")
            await pa.get_by_role("button", name="取得终端控制").click()
            await expect(pa.get_by_role("status")).to_contain_text("没有可复用的原终端")
            assert not any(x.get("body", {}).get("action") == "open" for x in [*sent_a, *sent_b])
            await pa.get_by_role("button", name="打开工作区终端").click()
            await expect(pa.get_by_test_id("workspace-terminal-id")).to_be_visible()
            assert await pa.get_by_test_id("workspace-terminal-id").inner_text() != original["terminalId"]
            assert sum(x.get("body", {}).get("action") == "open" for x in [*sent_a, *sent_b]) == 1
            await line(pa, "printf 'NEW:%s\\n' 'explicit'", "NEW:explicit")
            assert not any("NEW:" in x.get("data", "") for x in await terminal_wire(b))
            await a.get_by_role("button", name="对应会话", exact=True).click()
            await a.get_by_role("button", name="只看 Core 历史").click()
            await a.get_by_role("button", name="受控终端", exact=True).click()
            await expect(pa.get_by_text("历史会话只读，不能取得终端控制。")).to_be_visible()
            await expect(pa.get_by_role("log", name="工作区终端输出")).to_have_count(0)
            assert node.delivered.empty()
            await b.get_by_role("button", name="对应会话", exact=True).click()
            await b.get_by_role("button", name="只看 Core 历史").click()
            await b.get_by_role("button", name="受控终端", exact=True).click()
            await expect(pb.get_by_text("历史会话只读，不能取得终端控制。")).to_be_visible()
            assert not await pb.get_by_role("textbox", name="工作区终端输入").count()
            assert not errors_a and not errors_b, [*errors_a, *errors_b]
            assert fixture["git"](repo, "status", "--porcelain") == ""
            print("PASS: two Chromium clients (one at 390px), Core/Postgres/Node/WS + one existing PTY; exclusive lease, "
                  "same ID across Node reconnect and browser reload, Unicode, stty dimensions, raw arrow/Ctrl+C bytes, stale write rejected, "
                  "private output/close checked on both sockets, history read-only, dead PTY replaced only on explicit open.")
        finally:
            if browser:
                await browser.close()
            await node.disconnect()
            await node.node().terminal_manager.close_all()
            node.node()._session_event_log.store.close()


if __name__ == "__main__":
    fixture["main"].__globals__["scenario"] = scenario
    asyncio.run(fixture["main"]())
