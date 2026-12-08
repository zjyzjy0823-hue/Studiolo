"""Real Linux Node → isolated OpenCode → exact gateway and Core-channel receipts.

Use the pinned OpenCode 2.4.4 executable, agent-node/requirements.txt, and Linux
user/network namespaces. No installed gateway, model key, or real Core is used.

    unshare -Urn python -B agent-adapters/opencode/maintenance/node_rehearsal.py OPENCODE_ELF APPROVED_SHA256

Exercises legacy shared orchestration (no worktree) and ordinary prompt.send.
The local Core protocol fixture verifies the Node report, not production Core.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import uvicorn

from broker import enable_loopback, hashlib_file
from rehearsal import AttachedModel, FIRST, SECOND, controller, request, wait


NODE_SOURCE = Path(__file__).resolve().parents[3] / "agent-node"


def private(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
        file.write(data)


@contextmanager
def launch(root, binary, sha):
    with binary.open("rb") as file:
        assert hashlib_file(file) == sha, "OpenCode binary does not match supplied pin"
    enable_loopback()
    model_peer, model_fd = socket.socketpair()
    ctl_peer, ctl_fd = socket.socketpair()
    ctl_peer.settimeout(8)
    ctl_input = ctl_peer.makefile("r", encoding="utf-8")
    model = AttachedModel(model_peer)
    secret = uuid4().hex
    key = root / "client.secret"
    private(key, secret)
    state = root / "gateway"
    state.mkdir(mode=0o700)
    broker = Path(__file__).resolve().with_name("broker.py")
    proc = subprocess.Popen([sys.executable, "-IB", str(broker), "serve", "--state", str(state),
        "--opencode", str(binary), "--sha256", sha, "--client-secret", str(key),
        "--model-fd", str(model_fd.fileno()), "--control-fd", str(ctl_fd.fileno()), "--model", "fixture-model"],
        cwd=root, pass_fds=(model_fd.fileno(), ctl_fd.fileno()))
    model_fd.close()
    ctl_fd.close()
    try:
        ready = state / "ready.json"

        def started():
            assert proc.poll() is None, "isolated OpenCode broker refused to start"
            return ready.is_file()

        wait(started, 20, "no broker readiness")
        info = json.loads(ready.read_text())
        assert info["port"] != info["upstreamPortForIsolationCheck"]
        try:
            with socket.create_connection(("127.0.0.1", info["upstreamPortForIsolationCheck"]), timeout=.25):
                raise AssertionError("raw OpenCode listener was reachable outside the private namespace")
        except OSError:
            pass

        def control(command, nonce=None):
            return controller(ctl_peer, ctl_input, command, nonce)

        def public(method, path, body=None):
            return request(info["port"], method, path, body, secret)

        yield control, public, state, info, secret, model
    finally:
        for event in model.release.values():
            event.set()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        ctl_input.close()
        ctl_peer.close()
        model_peer.close()


class CoreProtocol:
    """One disposable auth/WS peer and ledger for actual Node report POSTs."""

    def __init__(self, journal):
        self.node_token = "sn_live_isolated_" + uuid4().hex
        self.node_id = str(uuid4())
        self.ready, self.frames, self.reports = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        self.wire = []
        self.journal = journal

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            assert scope["path"] == "/ws/fleet/node"
            assert (await receive())["type"] == "websocket.connect"
            await send({"type": "websocket.accept"})
            auth = json.loads((await receive())["text"])
            assert auth["type"] == "auth" and auth["token"] == self.node_token
            assert any(a["provider"] == "opencode" and a["status"] == "ready" for a in auth["hello"]["adapters"])
            await send({"type": "websocket.send", "text": json.dumps({"type": "NodeReady", "nodeId": self.node_id})})
            await self.ready.put(send)
            while (message := await receive())["type"] != "websocket.disconnect":
                frame = json.loads(message["text"])
                self.wire.append(frame)
                await self.frames.put(frame)
            return
        assert scope["type"] == "http"
        route = re.fullmatch(r"/api/v1/orch/dispatches/([a-f0-9]{32})/report", scope["path"])
        authenticated = (b"authorization", ("Bearer " + self.node_token).encode()) in scope["headers"]
        if scope["method"] == "POST" and route and authenticated:
            raw = b""
            while True:
                event = await receive()
                raw += event.get("body", b"")
                assert len(raw) <= 8192
                if not event.get("more_body", False):
                    break
            body = json.loads(raw)
            # Durable fixture capture of the real WS task's Node HTTP report.
            with self.journal.open("a", encoding="utf-8") as file:
                file.write(json.dumps({"dispatchId": route[1], "report": body}) + "\n")
                file.flush()
                os.fsync(file.fileno())
            await self.reports.put((route[1], body))
            status = 200
        else:
            status = 404
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    async def frame(self, select):
        async with asyncio.timeout(18):
            while True:
                event = await self.frames.get()
                if select(event):
                    return event


async def exercise(root, control, public, state, ready, secret, model):
    def captured():
        return json.loads((state / "journal.json").read_text())["completedReceipts"]

    async def controlled(command, nonce=None):
        return await asyncio.to_thread(control, command, nonce)

    async def drained(nonce):
        async with asyncio.timeout(12):
            while True:
                status = await controlled("status")
                assert status["held"] and status["mode"] != "proof_lost", status
                if status["nonce"] == nonce and status["idle"]:
                    return status
                await asyncio.sleep(.1)

    nonce = uuid4().hex
    assert (await controlled("hold", nonce))["idle"]
    assert (await controlled("release", nonce))["admitting"]
    assert public("GET", "/")[0] == 404 and public("POST", "/api/pair", {})[0] == 404
    home = root / "node-home"
    node_state = home / ".studiolo-core/ctl/state"
    node_state.mkdir(mode=0o700, parents=True)
    app = CoreProtocol(root / "received-reports.ndjson")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(32)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
        service = asyncio.create_task(server.serve(sockets=[listener]))
        config = home / "node-config.json"
        prov = {k: {"enabled": k == "opencode"} for k in
                ("codex", "dsh", "antigravity", "hermes", "openclaw", "opencode", "mock")}
        prov["opencode"].update(serveUrl=f"http://127.0.0.1:{ready['port']}", username="opencode",
                                password=secret, autoStart=False)
        project = ready["project"]
        private(config, json.dumps({"coreUrl": f"http://127.0.0.1:{listener.getsockname()[1]}",
            "nodeToken": app.node_token, "providers": prov, "allowedRoots": [project],
            "orchDispatchEnabled": True, "coreIngestEnabled": False, "directTransfer": {"enabled": False}}))
        with (root / "node.log").open("wb") as log:
            proc = await asyncio.create_subprocess_exec(sys.executable, "-B", "-m", "agent_node", "--config", str(config),
                      cwd=project, env={"PATH": "/usr/bin:/bin", "HOME": str(home), "PYTHONPATH": str(NODE_SOURCE),
                                       "STUDIOLO_CTL_STATE_DIR": str(node_state)},
                      stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            emit = await asyncio.wait_for(app.ready.get(), 16)

            async def send(typ, **args):
                await emit({"type": "websocket.send", "text": json.dumps(
                    {"type": typ, "provider": "opencode", "cwd": project, **args})})

            async def find(rid, *types):
                return await app.frame(lambda f: f.get("requestId") == rid and f["type"] in types)

            # Create a spare idle session to test the broker fail independently
            # of Node's own per-session busy check and its separate local gate.
            await send("session.open", requestId="spare")
            spare = (await find("spare", "SessionOpened"))["sessionId"]
            dispatch = uuid4().hex
            await send("orch.dispatch", requestId=dispatch, _rpcId=uuid4().hex, dispatchId=dispatch,
                       isolation="shared", runId=uuid4().hex, taskId=uuid4().hex, prompt=FIRST)
            routed = await find(dispatch, "OrchDispatchResult")
            assert routed["ok"], routed
            sid = routed["sessionId"]
            await find(dispatch, "Accepted")
            assert await asyncio.to_thread(model.seen[FIRST].wait, 8), "real dispatch did not reach the model"

            held = uuid4().hex
            initial = await controlled("hold", held)
            assert initial["held"] and not initial["idle"] and initial["pendingReceipts"] == 1
            assert not (await controlled("release", held))["ok"], "could reopen before receipt"
            assert not any(e["type"] == "Completed" and e.get("requestId") == dispatch for e in app.wire)
            # A real Node submission while its own fence is unset still cannot
            # reach the upstream provider. This isolates the two gate checks.
            await send("prompt.send", requestId="broker-held", sessionId=spare, text="must not be admitted")
            denied = await find("broker-held", "Failed")
            assert "503" in denied.get("message", ""), denied
            assert not any(e["type"] == "Accepted" and e.get("requestId") == "broker-held" for e in app.wire)
            spare_route = f"/api/session/{spare}"
            assert public("GET", spare_route + "/message")[1]["data"] == []
            assert public("POST", spare_route + "/synthetic", {"text": "alternate route"})[0] == 404

            private(node_state / "prv-lease", json.dumps({"nonce": held}))
            (node_state / "prv-lease").replace(node_state / "maintenance.request")
            denied_dispatch = uuid4().hex
            denied_rpc = uuid4().hex
            await send("orch.dispatch", requestId=denied_dispatch, _rpcId=denied_rpc, dispatchId=denied_dispatch,
                       isolation="shared", runId="isolation-fixture", taskId="no-new-work", prompt="must not start")
            refused = await app.frame(lambda e: e["type"] == "OrchDispatchResult" and e.get("_rpcId") == denied_rpc)
            assert refused["code"] == "node_maintenance"

            await asyncio.sleep(.75)
            model.release[FIRST].set()
            assert (await find(dispatch, "Completed", "Failed"))["type"] == "Completed"
            sent_id, report = await asyncio.wait_for(app.reports.get(), 12)
            assert sent_id == dispatch and report["state"] == "succeeded" and report["sessionId"] == sid
            assert "receipt for " + FIRST in report["summary"], report
            assert (await drained(held))["completedReceipts"] == 1
            first, = captured()
            first_projection = public("GET", f"/api/session/{sid}/message")[1]["data"]
            assert first["session"] == sid and first["outcome"] == "succeeded"
            assert any(e.get("id") == first["receipt"] and e.get("text") == FIRST for e in first_projection)
            assert {"dispatchId": dispatch, "report": report} == json.loads(app.journal.read_text())
            # Confirm that a Linux proof is not secretly a macOS controller
            # permission. Actual stock Node deliberately doesn't certify it.
            async with asyncio.timeout(8):
                while True:
                    with suppress(FileNotFoundError):
                        ack = json.loads((node_state / "maintenance.ack").read_text())
                        if ack["nonce"] == held:
                            assert ack["pid"] == proc.pid and ack["idle"] is False
                            break
                    await asyncio.sleep(.05)

            assert (await controlled("release", held))["admitting"]
            (node_state / "maintenance.request").unlink()
            await send("prompt.send", requestId="after", sessionId=sid, text=SECOND)
            await find("after", "Accepted")
            assert await asyncio.to_thread(model.seen[SECOND].wait, 8), "new post-release turn never reached model"
            model.release[SECOND].set()
            assert (await find("after", "Completed", "Failed"))["type"] == "Completed"
            again = uuid4().hex
            assert (await controlled("hold", again))["held"]
            assert (await drained(again))["completedReceipts"] == 2
            assert len({e["receipt"] for e in captured()}) == 2
            projection = public("GET", f"/api/session/{sid}/message")[1]["data"]
            assert any(e.get("id") == captured()[-1]["receipt"] and e.get("text") == SECOND for e in projection)
            assert all(sum(e["type"] == "Completed" and e.get("requestId") == rid for e in app.wire) == 1
                       for rid in (dispatch, "after"))
            print("PASS: actual Node shared dispatch → OpenCode → exact broker receipt and real Core-channel report under hold.")
            print("PASS: broker-only and Node fences deny new work; authorized release resumes with a distinct exact receipt.")
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 4)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            server.should_exit = True
            await asyncio.wait_for(service, 5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("sha256")
    args = parser.parse_args()
    if not __debug__ or sys.platform != "linux":
        parser.error("Requires Linux private network namespaces and Python assertions enabled")
    with TemporaryDirectory(prefix="stud-node-broker-") as tmp:
        box = Path(tmp)
        with launch(box, args.binary.resolve(strict=True), args.sha256) as fixture:
            asyncio.run(exercise(box, *fixture))
