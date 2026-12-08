#!/usr/bin/env python3
"""Start a real, credential-free OpenCode 2.x and check Node's fail-closed worktrees."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent-node"))

from agent_node.adapters.opencode import OpenCodeAdapter  # noqa: E402
from agent_node.config import DirectTransferConfig, NodeConfig  # noqa: E402
from agent_node.daemon import AgentNodeDaemon  # noqa: E402


MODEL = "opencode-go/deepseek-v4.1-flash"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf-8").strip()


class CapturedSocket:
    def __init__(self):
        self.frames = []

    async def send(self, raw):
        self.frames.append(json.loads(raw))


class NoModelCalls(httpx.AsyncBaseTransport):
    """Real localhost transport; refuses any accidental upstream model execution."""
    def __init__(self):
        self.pool = httpx.AsyncHTTPTransport(trust_env=False)
        self.records = []

    async def handle_async_request(self, request):
        self.records.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path.endswith(("/prompt", "/prompt_async", "/model")):
            raise AssertionError("The credential-free fixture must never cause a provider call")
        return await self.pool.handle_async_request(request)

    async def aclose(self):
        # The adapter creates short-lived clients; close transport once in main.
        pass

    async def finish(self):
        await self.pool.aclose()


async def verify(directory, executable):
    repo = directory / "repo"
    repo.mkdir()
    hooks = directory / "no-hooks"
    hooks.mkdir()
    git(repo, "-c", "init.templateDir=", "init", "-q")
    (repo / "shared.txt").write_text("ORIGINAL", encoding="utf-8")
    git(repo, "add", "shared.txt")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={hooks}", "commit", "-qm", "baseline")
    base = git(repo, "rev-parse", "HEAD")
    status = git(repo, "status", "--porcelain=v1")
    index = git(repo, "write-tree")

    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("OPENCODE_", "DEEPSEEK_", "OPENAI_"))}
    env.update({
        "HOME": str(directory / "home"), "USERPROFILE": str(directory / "home"),
        "APPDATA": str(directory / "appdata"), "LOCALAPPDATA": str(directory / "localappdata"),
        "XDG_CONFIG_HOME": str(directory / "config"), "XDG_DATA_HOME": str(directory / "data"),
        "XDG_CACHE_HOME": str(directory / "cache"), "XDG_STATE_HOME": str(directory / "state"),
    })
    password = uuid4().hex
    env.update(OPENCODE_SERVER_USERNAME="opencode", OPENCODE_SERVER_PASSWORD=password)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    proc = await asyncio.create_subprocess_exec(
        executable, "serve", "--hostname", "127.0.0.1", "--port", str(port),
        cwd=directory, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    transport = NoModelCalls()
    try:
        async with httpx.AsyncClient(auth=("opencode", password), trust_env=False, timeout=1) as client:
            for _ in range(100):
                if proc.returncode is not None:
                    raise RuntimeError(f"Local OpenCode exited with code {proc.returncode}")
                try:
                    response = await client.get(f"{origin}/api/info")
                    if response.is_success:
                        version = response.json().get("version")
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.12)
            else:
                raise RuntimeError("Local OpenCode did not become ready")

        adapter = OpenCodeAdapter((repo,), serve_url=origin, password=password, transport=transport)
        assert (await adapter.probe()).status == "ready" and adapter.supports_orch_worktree
        node_config = NodeConfig("http://127.0.0.1:1", "fixture-node-token", (repo,),
                                 DirectTransferConfig(enabled=False), orch_dispatch_enabled=True)
        node = AgentNodeDaemon(node_config, adapters={"opencode": adapter}, staging_dir=directory / "node")
        node_id = str(uuid4())
        ws = CapturedSocket()
        reports = []

        def core_response(request):
            if request.url.path.endswith("/start"):
                return httpx.Response(200, json={"started": True})
            assert request.url.path.endswith("/report")
            reports.append(json.loads(request.content))
            return httpx.Response(200, json={"changed": True})

        node._orch_dispatcher._transport = httpx.MockTransport(core_response)
        payloads = [
            {"type": "orch.dispatch", "dispatchId": (dispatch_id := str(uuid4())), "requestId": dispatch_id,
             "runId": str(uuid4()), "taskId": str(uuid4()), "attempt": 1, "provider": "opencode",
             "prompt": "Fixture only; this prompt must not be delivered.", "cwd": str(repo),
             "isolation": "worktree", "baseSha": base, "model": MODEL}
            for _ in range(2)
        ]
        await asyncio.gather(*(node.handle_command(ws, f, node_id=node_id) for f in payloads))
        await node._orch_dispatcher.finish_reports()
        acks = [f for f in ws.frames if f["type"] == "OrchDispatchResult"]
        assert len(acks) == 2 and all(r["ok"] for r in acks), acks
        assert len({r["cwd"] for r in acks}) == 2
        assert all(r["ok"] and r["baseSha"] == base and r["requestId"] == r["worktreeId"] for r in acks)
        assert all(git(Path(r["cwd"]), "rev-parse", "HEAD") == base for r in acks)
        assert len(reports) == 2 and all(r["errorCode"] == "opencode_model_unavailable" for r in reports), reports
        assert not any(f["type"] == "Accepted" for f in ws.frames)
        assert transport.records.count(("POST", "/api/session")) == 2
        assert not any(verb == "POST" and path.endswith(("/prompt", "/prompt_async", "/model"))
                       for verb, path in transport.records)
        await node.handle_command(ws, payloads[0], node_id=node_id)
        replay = ws.frames[-1]
        first = next(a for a in acks if a["requestId"] == payloads[0]["dispatchId"])
        assert replay == first
        assert transport.records.count(("POST", "/api/session")) == 2
        assert sum(line.startswith("worktree ") for line in git(repo, "worktree", "list", "--porcelain").splitlines()) == 3
        assert git(repo, "write-tree") == index and git(repo, "rev-parse", "HEAD") == base
        assert git(repo, "status", "--porcelain=v1") == status
        assert (repo / "shared.txt").read_text(encoding="utf-8") == "ORIGINAL"
        return {"runtime": version, "requestedModel": MODEL, "worktrees": len(acks),
                "distinctNativeSessions": len({r["sessionId"] for r in acks}),
                "baseSha": base, "sameDispatchReused": True, "original": "ORIGINAL",
                "modelPromptSubmissions": 0, "negativeCheck": "opencode_model_unavailable"}
    finally:
        await transport.finish()
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=6)
            except TimeoutError:
                proc.kill()
                await proc.wait()


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--opencode", default="opencode", help="Path to the installed native OpenCode executable")
    options = args.parse_args()
    os.environ["STUDIOLO_SESSION_EVENTS"] = "off"
    with TemporaryDirectory(prefix="studiolo-native-opencode-qa-") as t:
        result = asyncio.run(asyncio.wait_for(verify(Path(t).resolve(), options.opencode), 90))
    print(json.dumps(result, indent=2))
