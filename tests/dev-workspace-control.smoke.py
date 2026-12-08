"""Local Fleet clients + Core/PostgreSQL + actual Node POSIX terminal. Synthetic provider."""
import asyncio
import json
import os
from pathlib import Path
import runpy
from uuid import uuid4

import httpx
import websockets

fixture = runpy.run_path(str(Path(__file__).with_name("dev-workspace-session.browser.py")))
checked, bearer, git = (fixture[key] for key in ("checked", "bearer", "git"))
DEV, RUNS = fixture["DEV"], fixture["RUNS"]
TargetNode = fixture["FixtureNode"]
ACQUIRE, RENEW, RELEASE = ("workspace.control.acquire", "workspace.control.renew", "workspace.control.release")
ACTION = "workspace.terminal.action"


class FleetClient:
    def __init__(self, ws):
        self.ws, self.output = ws, ""

    @classmethod
    async def connect(cls, base, token):
        ws = await websockets.connect(base.replace("http:", "ws:", 1) + "/ws/fleet/client")
        await ws.send(json.dumps({"type": "auth", "token": token}))
        assert json.loads(await asyncio.wait_for(ws.recv(), timeout=5))["type"] == "FleetSnapshot"
        return cls(ws)

    async def read(self):
        frame = json.loads(await self.ws.recv())
        if frame["type"] == "TerminalOutput":
            self.output = (self.output + frame["data"])[-32768:]
        return frame

    async def call(self, cmd, body, request_id=None):
        identity = request_id or str(uuid4())
        await self.ws.send(json.dumps({"type": cmd, "requestId": identity, "body": body}))
        async with asyncio.timeout(9):
            while True:
                result = await self.read()
                if result.get("requestId") == identity:
                    assert result["type"] == "WorkspaceControlResult", result
                    return result

    async def text(self, expected):
        try:
            async with asyncio.timeout(8):
                while expected not in self.output:
                    await self.read()
        except TimeoutError as exc:
            raise AssertionError(f"expected {expected!r} in fixture PTY output {self.output[-600:]!r}") from exc


def accepted(result):
    assert result["ok"] is True, result
    return result


def denied(result, *codes):
    assert result["ok"] is False and result["code"] in codes, result


async def scenario(base, repo, commit, state):
    home = state.parent / "fixture-home"
    home.mkdir()
    # Prevent the Zsh first-run wizard consuming the first bytes of the test.
    (home / ".zshrc").write_text("PROMPT='fixture> '\n", encoding="utf-8")
    (home / ".bashrc").write_text("PS1='fixture> '\n", encoding="utf-8")
    os.environ.update(HOME=str(home), ZDOTDIR=str(home), LC_ALL="C.UTF-8")
    async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=12) as http:
        async def account():
            reply = checked(await http.post("/api/v1/auth/register", json={
                "username": f"d04_{uuid4().hex[:12]}", "password": "temporary-d04-smoke-only",
            }), 201)
            return reply["access_token"]

        token = await account()
        auth = bearer(token)
        host = checked(await http.post("/api/v1/fleet/nodes", headers=auth, json={"name": "Test Node"}), 201)
        node_id, node_token = host["node"]["id"], host["nodeToken"]
        project = checked(await http.post(f"{DEV}/projects", headers=auth, json={
            "repoKey": fixture["project_identity"](repo, (repo,))["projectKey"], "name": "Lease integration",
        }), 201)
        workspace = checked(await http.post(f"{DEV}/workspaces", headers=auth, json={
            "projectId": project["id"], "clientKey": "lease-smoke", "name": "Lease integration",
            "desiredNodeId": node_id, "desiredBaseSha": commit,
        }), 201)
        node = TargetNode(base, node_token, repo, state, enable_control=True)
        fleet = []
        try:
            await node.connect()
            task = {"key": "lease-fixture", "title": "Lease fixture", "provider": "opencode", "isolation": "worktree",
                    "devWorkspaceId": workspace["id"], "workspaceGeneration": 1, "baseSha": commit,
                    "payload": {"nodeId": node_id, "cwd": str(repo), "model": "opencode-go/deepseek-v4.1-flash",
                                "prompt": "Synthetic provider. No model or spend."}}
            checked(await http.post(RUNS, headers=auth, json={"title": "Lease integration", "tasks": [task]}), 201)
            frame, receipt, scope, journal = await asyncio.wait_for(node.delivered.get(), 15)
            op, session = frame["operationId"], receipt["sessionId"]
            node_auth = bearer(node_token)
            async with asyncio.timeout(10):
                while True:
                    result = checked(await http.post(f"/api/v1/orch/dispatches/{op}/start", headers=node_auth, json={
                        "sessionId": session, "operationId": op, "deliveryFence": frame["deliveryFence"],
                    }))
                    if result.get("started") is True:
                        break
                    assert result.get("pending") is True, result
                    await asyncio.sleep(.05)
            assert journal.update(scope, op, "ready", "claimed")
            node.record({"sessionId": session, "dispatchId": op, "provider": "opencode"})
            target = {"devWorkspaceId": workspace["id"], "dispatchId": op, "workspaceGeneration": 1}
            a, b = await FleetClient.connect(base, token), await FleetClient.connect(base, token)
            foreign = await FleetClient.connect(base, await account())
            fleet.extend((a, b, foreign))
            denied(await foreign.call(ACQUIRE, target), "workspace_not_found")
            denied(await a.call(ACTION, {**target, "fence": 1, "action": "open"}), "workspace_control_not_owned")
            ra, rb = await asyncio.gather(a.call(ACQUIRE, target), b.call(ACQUIRE, target))
            winner, loser, won, lost = (a, b, ra, rb) if ra["ok"] else (b, a, rb, ra)
            denied(lost, "workspace_control_held")
            fence = accepted(won)["lease"]["fence"]
            owned = {**target, "fence": fence}
            assert accepted(await winner.call(RENEW, owned))["lease"]["fence"] == fence
            opened = accepted(await winner.call(ACTION, {**owned, "action": "open"}))["terminal"]
            assert opened["pty"] is True, "This smoke requires a real POSIX PTY"
            tid = opened["terminalId"]
            await winner.text("fixture> ")
            denied(await loser.call(ACTION, {**owned, "action": "input", "terminalId": tid, "data": "wrong owner"}),
                   "workspace_control_not_owned")

            async def write(client, lease_fields, line):
                return accepted(await client.call(ACTION, {**lease_fields, "action": "input", "terminalId": tid, "data": line}))

            key = str(uuid4())
            command = {**owned, "action": "input", "terminalId": tid, "data": "printf 'D04_RECV:%s\\n' '中文'\n"}
            accepted(await winner.call(ACTION, command, key))
            await winner.text("D04_RECV:中文")
            permit = node.last_control_action
            assert permit is not None
            replay = await http.post(f"{DEV}/internal/terminal-permits/{permit['actionId']}/claim", headers=node_auth,
                                     json={"connectionId": permit["connectionId"], "nodeEpoch": permit["nodeEpoch"]})
            assert replay.status_code == 409, replay.text
            denied(await winner.call(ACTION, command, key), "workspace_control_duplicate_action")
            accepted(await winner.call(ACTION, {**owned, "action": "resize", "terminalId": tid, "cols": 111, "rows": 37}))
            await write(winner, owned, "stty size\n")
            await winner.text("37 111")

            # D05 stays read-only and works even while somebody else holds control.
            read = checked(await http.post(f"{DEV}/workspaces/{workspace['id']}/sessions/{op}/read", headers=auth,
                                          json={"workspaceGeneration": 1, "source": "node"}))
            assert read["source"] == "node" and read["session"]["dispatchId"] == op

            accepted(await winner.call(RELEASE, owned))
            successor = accepted(await loser.call(ACQUIRE, target))["lease"]["fence"]
            assert successor > fence
            second = {**target, "fence": successor}
            assert accepted(await loser.call(ACTION, {**second, "action": "open"}))["terminal"]["terminalId"] == tid
            denied(await winner.call(ACTION, {**owned, "action": "open"}), "workspace_control_not_owned")
            await node.disconnect()
            await node.connect()
            await asyncio.sleep(.08)
            denied(await loser.call(ACTION, {**second, "action": "open"}), "workspace_control_node_replaced")
            renewed = accepted(await loser.call(ACQUIRE, target))["lease"]["fence"]
            assert renewed > successor
            current = {**target, "fence": renewed}
            assert accepted(await loser.call(ACTION, {**current, "action": "open"}))["terminal"]["terminalId"] == tid
            await write(loser, current, "printf 'D04_RECONNECTED:%s\\n' 'same PTY'\n")
            await loser.text("D04_RECONNECTED:same PTY")

            node.node()._session_event_log.store.bump_epoch("D04 fixture epoch change")
            denied(await loser.call(ACTION, {**current, "action": "open"}), "workspace_control_epoch_changed")
            newest = accepted(await loser.call(ACQUIRE, target))["lease"]["fence"]
            assert newest > renewed
            current = {**target, "fence": newest}
            # Pause a valid input after Core delivered it, before the Node claims
            # authority. A change between the two validations must prevent I/O.
            control = node.node().workspace_terminal_control
            original = control._claim
            arrived, resume = asyncio.Event(), asyncio.Event()

            async def delayed_claim(*args):
                arrived.set()
                await resume.wait()
                return await original(*args)

            control._claim = delayed_claim
            pending = asyncio.create_task(loser.call(ACTION, {
                **current, "action": "input", "terminalId": tid, "data": "printf 'MUST_NOT_REACH_PTY\\n'\n",
            }))
            try:
                await asyncio.wait_for(arrived.wait(), timeout=3)
                checked(await http.post(f"{DEV}/workspaces/{workspace['id']}/renew", headers=auth, json={
                    "expectedGeneration": 1, "desiredNodeId": node_id, "desiredBaseSha": commit,
                }))
            finally:
                resume.set()
            denied(await pending, "workspace_control_action_denied")
            assert "MUST_NOT_REACH_PTY" not in loser.output
            denied(await loser.call(ACTION, {**current, "action": "open"}), "stale_generation")
            assert git(repo, "status", "--porcelain") == "" and git(repo, "rev-parse", "HEAD") == commit
            print("PASS: real Core WS + PostgreSQL, two-client contest, no unleased/foreign write, one-shot replay rejection, "
                  "actual POSIX PTY Unicode input and resize, release/reacquire, same PTY after Node reconnect, "
                  "stale epoch/generation rejected, D05 unaffected.")
        finally:
            for client in fleet:
                await client.ws.close()
            await node.disconnect()
            await node.node().terminal_manager.close_all()
            node.node()._session_event_log.store.close()


if __name__ == "__main__":
    fixture["main"].__globals__["scenario"] = scenario
    asyncio.run(fixture["main"]())
