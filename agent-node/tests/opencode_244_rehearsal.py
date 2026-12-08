"""Run a real OpenCode 2.4.4 with a synthetic loopback-only text model and real Agent Node.

On Linux with user/network namespaces, Node requirements, and a trusted 2.4.4 binary:
    unshare -Urn python -B agent-node/tests/opencode_244_rehearsal.py --opencode /path/to/opencode
    unshare -Urn python -B agent-node/tests/opencode_244_rehearsal.py --opencode /path/to/opencode --drop-sse

No installed HOME, tokens, model provider, shared checkout writes, Mac or real Core.
The short-lived Core WebSocket peer and HTTP model are test fixtures, not emulations of
OpenCode. The optional proxy cuts its *real* SSE after the admitted inbox ID is delivered.
This is an acceptance test of receipts and a negative test of global gateway maintenance.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import suppress
import fcntl
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import struct
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler, Request
from uuid import uuid4

import websockets

NODE_SOURCE = Path(__file__).resolve().parents[1]
FIRST, BLOCKED, DIRECT = "fixture_before_hold", "fixture_rejected_by_node", "fixture_direct_gateway"
REPLY = "deterministic text for "


def loopback_only():
    interfaces = [line.split(":", 1)[0].strip() for line in Path("/proc/net/dev").read_text().splitlines()[2:]]
    routes = Path("/proc/net/route").read_text().splitlines()[1:]
    if interfaces != ["lo"] or any(line.split()[0] != "lo" for line in routes if line.strip()):
        raise SystemExit("Run inside a new Linux network namespace (unshare -Urn). No external NIC/route allowed.")
    # unshare leaves lo down. No external capability or host network setting is altered.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        ioctl_format = "16sh14x"
        data = struct.pack(ioctl_format, b"lo", 0)
        flags = struct.unpack(ioctl_format, fcntl.ioctl(sock, 0x8913, data))[1]
        fcntl.ioctl(sock, 0x8914, struct.pack(ioctl_format, b"lo", flags | 1))


def host(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", "0")))

    def reply(self, body, mime):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def model_fixture():
    seen = {label: Event() for label in (FIRST, BLOCKED, DIRECT)}
    release = {label: Event() for label in seen}

    class Model(QuietHandler):
        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            data = self.body()
            label = next((k for k in seen if k.encode() in data), "title")
            if label in seen:
                seen[label].set()
                if not release[label].wait(30):
                    self.send_error(503)
                    return
            opts = json.loads(data)
            usage = {"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9}
            common = {"id": "chatcmpl-" + uuid4().hex, "created": int(time.time()), "model": "fixture-text"}
            if opts.get("stream"):
                events = [
                    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": REPLY + label},
                                  "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage},
                ]
                wire = "".join("data: " + json.dumps(common | {"object": "chat.completion.chunk"} | e) + "\n\n"
                               for e in events)
                self.reply((wire + "data: [DONE]\n\n").encode(), "text/event-stream")
            else:
                self.reply(json.dumps(common | {"object": "chat.completion", "usage": usage, "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": REPLY + label}, "finish_reason": "stop"}
                ]}).encode(), "application/json")

    return host(Model), seen, release


def sse_cut_proxy(upstream_port):
    # Private test-only fixed destination. Count submissions and reconciliation GETs;
    # this is not a production admission gate and cannot attest maintenance.
    stats = {"cut": 0, "prompt_posts": 0, "message_gets": 0}

    class Proxy(QuietHandler):
        def forward(self):
            path = self.path.split("?", 1)[0]
            sse = self.command == "GET" and path == "/api/event"
            if self.command == "POST" and path.endswith("/prompt"):
                stats["prompt_posts"] += 1
            if self.command == "GET" and path.endswith("/message"):
                stats["message_gets"] += 1
            up = HTTPConnection("127.0.0.1", upstream_port, timeout=30)
            try:
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() in ("authorization", "content-type", "accept")}
                up.request(self.command, self.path, self.body() or None, headers)
                response = up.getresponse()
                self.send_response(response.status)
                if mime := response.headers.get("Content-Type"):
                    self.send_header("Content-Type", mime)
                self.send_header("Connection", "close")
                if sse and response.status == 200:
                    self.end_headers()
                    while line := response.readline():
                        self.wfile.write(line)
                        self.wfile.flush()
                        if line.startswith(b"data:"):
                            event = json.loads(line[5:])
                            if event.get("type") == "session.inbox.delivered":
                                stats["cut"] += 1
                                return
                else:
                    raw = response.read()
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
            finally:
                up.close()
                self.close_connection = True

        do_GET = do_POST = forward

    return host(Proxy), stats


def private_json(path, value):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
        json.dump(value, f)


async def rehearsal(folder, binary, drop):
    password, token, node_id = uuid4().hex, "sn_live_fixture_" + uuid4().hex, str(uuid4())
    project = folder / "project"
    project.mkdir(mode=0o700)
    model, seen, release = model_fixture()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    oc_url = f"http://127.0.0.1:{port}"
    proxy, stats = sse_cut_proxy(port) if drop else (None, None)
    node_oc = f"http://127.0.0.1:{proxy.server_port}" if proxy else oc_url
    opener = build_opener(ProxyHandler({}))
    basic = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()

    def api(path, body=None):
        headers = {"Accept": "application/json", "Authorization": basic}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = Request(oc_url + path, json.dumps(body).encode() if body is not None else None, headers)
        with opener.open(req, timeout=5) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}

    def env(home):
        return {"HOME": str(home), "PATH": os.defpath, "LC_ALL": "C.UTF-8", "TMPDIR": str(folder),
                **{f"XDG_{k}_HOME": str(home / k.lower()) for k in ("CONFIG", "STATE", "CACHE", "DATA")}}

    oc_home, nd_home = folder / "open", folder / "node"
    oc_home.mkdir(mode=0o700)
    state = nd_home / ".studiolo-core/ctl/state"
    state.mkdir(mode=0o700, parents=True)
    conf = oc_home / "opencode.json"
    private_json(conf, {"model": "loopback/fixture-text", "share": "disabled", "autoupdate": False,
        "permission": {"*": "deny"},
        "providers": {"loopback": {"name": "fixture only", "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{model.server_port}/v1"}, "models": {"fixture-text": {
                "modelID": "fixture-text", "capabilities": {"tools": False, "input": ["text"], "output": ["text"]},
                "limit": {"context": 32768, "output": 8192}}}}},
        "plugins": ["-opencode.provider.ollama", "-opencode.provider.vllm", "-opencode.provider.lmstudio"]})
    children = []

    async def start(name, cmd, child_env):
        with (folder / (name + ".log")).open("wb") as log:
            p = await asyncio.create_subprocess_exec(*cmd, cwd=project, env=child_env, stdout=log, stderr=log)
        children.append(p)
        return p

    try:
        oc = await start("open", (str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(port)),
                         env(oc_home) | {"OPENCODE_CONFIG": str(conf), "OPENCODE_PASSWORD": password,
                                        "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
                                        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1"})
        async with asyncio.timeout(15):
            while True:
                assert oc.returncode is None, "OpenCode process exited"
                try:
                    code, info = await asyncio.to_thread(api, "/api/info")
                except OSError:
                    await asyncio.sleep(.1)
                    continue
                assert code == 200 and info["version"] == "2.4.4", "Expected pinned upstream 2.4.4"
                break
        socket_ready, frames, log = asyncio.Queue(), asyncio.Queue(), []

        async def core(ws):
            with suppress(websockets.ConnectionClosed):
                auth = json.loads(await ws.recv())
                assert auth["type"] == "auth" and auth["token"] == token
                assert any(a.get("provider") == "opencode" and a.get("status") == "ready"
                           for a in auth["hello"]["adapters"])
                await ws.send(json.dumps({"type": "NodeReady", "nodeId": node_id}))
                await socket_ready.put(ws)
                async for raw in ws:
                    frame = json.loads(raw)
                    log.append(frame)
                    await frames.put(frame)

        async with websockets.serve(core, "127.0.0.1", 0) as server:
            providers = {p: {"enabled": p == "opencode"} for p in
                         ("codex", "antigravity", "hermes", "dsh", "mock", "openclaw", "opencode")}
            providers["opencode"].update(serveUrl=node_oc, password=password, username="opencode", autoStart=False)
            config = nd_home / "config.json"
            private_json(config, {"coreUrl": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                                  "nodeToken": token, "allowedRoots": [str(project)], "providers": providers,
                                  "directTransfer": {"enabled": False}, "coreIngestEnabled": False})
            node = await start("node", (sys.executable, "-B", "-m", "agent_node", "--config", str(config)),
                               env(nd_home) | {"PYTHONPATH": str(NODE_SOURCE), "STUDIOLO_SESSION_EVENTS": "0",
                                               "STUDIOLO_CTL_STATE_DIR": str(state)})
            ws = await asyncio.wait_for(socket_ready.get(), 15)
            async def send(typ, **args):
                await ws.send(json.dumps({"type": typ, "provider": "opencode", "cwd": str(project)} | args))
            async def frame(predicate):
                async with asyncio.timeout(15):
                    while True:
                        value = await frames.get()
                        if predicate(value):
                            return value
            nonce = uuid4().hex
            async def held(after=0):
                async with asyncio.timeout(10):
                    while True:
                        with suppress(FileNotFoundError):
                            ack = json.loads((state / "maintenance.ack").read_text())
                            if (ack["nonce"], ack["node_id"], ack["pid"]) == (nonce, node_id, node.pid) and ack["ts"] > after:
                                assert ack["idle"] is False  # Never relax the real controller safety gate.
                                return ack["ts"]
                        await asyncio.sleep(.04)
            await send("session.open", requestId="open")
            sid = (await frame(lambda f: f["type"] == "SessionOpened"))["sessionId"]
            await send("prompt.send", requestId="before", sessionId=sid, text=FIRST)
            assert await asyncio.to_thread(seen[FIRST].wait, 12), "Original Node prompt did not reach the model"
            await frame(lambda f: f["type"] == "Accepted" and f.get("requestId") == "before")
            assert not any(f["type"] in ("Completed", "Failed") and f.get("requestId") == "before" for f in log)
            private_json(state / "lease.tmp", {"nonce": nonce})
            (state / "lease.tmp").replace(state / "maintenance.request")
            before = await held()
            await send("prompt.send", requestId="blocked", sessionId=sid, text=BLOCKED)
            blocked = await frame(lambda f: f.get("requestId") == "blocked")
            assert (blocked["type"], blocked.get("code")) == ("Failed", "node_maintenance")
            assert not seen[BLOCKED].is_set()
            await asyncio.sleep(1.1)
            release[FIRST].set()
            terminal = await frame(lambda f: f.get("requestId") == "before" and f["type"] in ("Completed", "Failed"))
            assert terminal["type"] == "Completed", terminal
            assert any(f.get("sessionId") == sid and REPLY + FIRST in json.dumps(f) for f in log)
            before = await held(before)
            if stats:
                assert stats["cut"] == 1 and stats["prompt_posts"] == 1 and stats["message_gets"] >= 2, stats
            print("PASS: admitted Node turn returned its own text and Completed under maintenance;"
                  + (" dropped SSE recovered with GET only." if drop else " second Node prompt rejected."))

            query = "?" + urlencode({"location[directory]": str(project)})
            _, direct = await asyncio.to_thread(api, "/api/session" + query, {"title": "direct fixture"})
            direct_id = direct["data"]["id"]
            base = f"/api/session/{direct_id}"
            status, _ = await asyncio.to_thread(api, base + "/prompt" + query, {"text": DIRECT})
            assert status == 200 and await asyncio.to_thread(seen[DIRECT].wait, 10)
            release[DIRECT].set()
            status, _ = await asyncio.to_thread(api, f"/api/experimental/session/{direct_id}/wait" + query, {})
            assert status == 204
            _, transcript = await asyncio.to_thread(api, base + "/message" + query)
            assert REPLY + DIRECT in json.dumps(transcript)
            await held(before)
            assert sum(f["type"] == "Completed" and f.get("requestId") == "before" for f in log) == 1
            print("PASS safe-negative: direct OpenCode still admits work while the Node ACK remains idle=false.")
            await ws.close()
    finally:
        for event in release.values():
            event.set()
        for p in reversed(children):
            if p.returncode is None:
                with suppress(ProcessLookupError):
                    p.terminate()
                try:
                    await asyncio.wait_for(p.wait(), 4)
                except TimeoutError:
                    p.kill()
                    await p.wait()
        for server in (proxy, model):
            if server is not None:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", required=True, type=Path)
    parser.add_argument("--drop-sse", action="store_true")
    args = parser.parse_args()
    if not __debug__ or sys.platform != "linux":
        parser.error("Needs Linux/private network namespaces and Python assertions enabled")
    loopback_only()
    with TemporaryDirectory(prefix="studiolo-opencode-244-") as scratch:
        asyncio.run(rehearsal(Path(scratch), args.opencode.resolve(strict=True), args.drop_sse))
