"""Integration checks for automatic isolation (real Git, no external provider/Core)."""

import asyncio
import json
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon


def git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "repository"
    path.mkdir()
    git(path, "init", "-q")
    (path / "shared.txt").write_text("ORIGINAL", encoding="utf-8")
    git(path, "add", "shared.txt")
    git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Initial")
    return path, git(path, "rev-parse", "HEAD")


def frame(cwd: Path, base: str, prompt: str, **overrides) -> dict:
    dispatch = str(uuid4())
    return {
        "type": "orch.dispatch", "requestId": dispatch, "_rpcId": str(uuid4()),
        "runId": str(uuid4()), "taskId": str(uuid4()), "dispatchId": dispatch,
        "attempt": 1, "leaseSeconds": 600, "provider": "codex", "prompt": prompt,
        "cwd": str(cwd), "baseSha": base, "isolation": "worktree", **overrides,
    }


class Harness:
    def __init__(self, repo: Path, tmp_path: Path, *, supported: bool = True, start: bool = True):
        self.config = NodeConfig(
            "https://test-core.example", "test-node-token", (repo,),
            DirectTransferConfig(enabled=False), orch_dispatch_enabled=True,
        )
        self.staging = tmp_path / "node-state"
        self.node_id = str(uuid4())
        self.paths = {}
        self.writes = []
        self.requests = []
        self.frames = []
        self.started = start
        self.opened = asyncio.Event()
        self.can_open = asyncio.Event()
        self.can_open.set()
        self.adapter = Mock(
            supports_orch_worktree=supported,
            open_orch_session=AsyncMock(side_effect=self.open_session),
            open_session=AsyncMock(side_effect=AssertionError("must not use legacy session open")),
            send_prompt=AsyncMock(side_effect=self.send_prompt),
            rename_session=AsyncMock(),
        )
        self.socket = Mock(send=AsyncMock(side_effect=self.record_frame))

    async def record_frame(self, text: str):
        self.frames.append(json.loads(text))

    async def open_session(self, *, cwd: str) -> dict:
        self.opened.set()
        await self.can_open.wait()
        session_id = str(uuid4())
        self.paths[session_id] = Path(cwd)
        return {"cwd": cwd, "sessionId": session_id, "provider": "codex"}

    async def send_prompt(self, *, session_id: str, request_id: str, text: str, emit, **_):
        assert request_id in {r["requestId"] for r in self.frames
                              if r["type"] == "OrchDispatchResult" and r["ok"]}
        assert any(path.endswith(f"/{request_id}/start") for path in self.requests)
        cwd = self.paths[session_id]
        assert (cwd / "shared.txt").read_text(encoding="utf-8") == "ORIGINAL"
        (cwd / "shared.txt").write_text(text, encoding="utf-8")
        self.writes.append((cwd, text))
        await emit({"type": "Accepted", "sessionId": session_id, "runId": request_id})
        await emit({"type": "Completed", "sessionId": session_id, "runId": request_id})

    def daemon(self) -> AgentNodeDaemon:
        daemon = AgentNodeDaemon(self.config, adapters={"codex": self.adapter}, staging_dir=self.staging)

        def post(request: httpx.Request):
            assert request.method == "POST" and request.url.host == "test-core.example"
            self.requests.append(request.url.path)
            if request.url.path.endswith("/start"):
                assert any(
                    item["type"] == "OrchDispatchResult" and item["ok"]
                    and f"/{item['requestId']}/start" in request.url.path for item in self.frames
                )
                return httpx.Response(200, json={"started": self.started})
            assert request.url.path.endswith("/report")
            return httpx.Response(200, json={"changed": True})

        daemon._orch_dispatcher._transport = httpx.MockTransport(post)
        return daemon

    async def dispatch(self, daemon: AgentNodeDaemon, payload: dict):
        await daemon.handle_command(self.socket, payload, node_id=self.node_id)

    def ack(self, payload: dict) -> dict:
        responses = [r for r in self.frames
                     if r["type"] == "OrchDispatchResult" and r["_rpcId"] == payload["_rpcId"]]
        ack, = responses
        return {k: v for k, v in ack.items() if k not in {"_rpcId", "requestId", "type"}}


def test_same_repo_dispatches_isolate_and_redelivery_reuses_receipt(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, sha = repo
    original_status = git(cwd, "status", "--porcelain=v1")
    original_index = git(cwd, "write-tree")
    harness = Harness(cwd, tmp_path)
    a, b = frame(cwd, sha, "ALPHA"), frame(cwd, sha, "BETA")
    concurrent_a, later_a = ({**a, "_rpcId": str(uuid4())} for _ in range(2))

    async def run():
        daemon = harness.daemon()
        harness.can_open.clear()
        first = asyncio.create_task(harness.dispatch(daemon, a))
        await asyncio.wait_for(harness.opened.wait(), timeout=10)
        retry = asyncio.create_task(harness.dispatch(daemon, concurrent_a))
        second = asyncio.create_task(harness.dispatch(daemon, b))
        await asyncio.sleep(0)
        harness.can_open.set()
        await asyncio.wait_for(asyncio.gather(first, retry, second), timeout=30)
        await daemon._orch_dispatcher.finish_reports()

        restarted = harness.daemon()
        await harness.dispatch(restarted, later_a)
        await restarted._orch_dispatcher.finish_reports()

    asyncio.run(run())
    assert harness.ack(a) == harness.ack(concurrent_a) == harness.ack(later_a)
    paths = []
    for payload in (a, b):
        receipt = harness.ack(payload)
        assert receipt["ok"] and receipt["worktreeId"] == payload["dispatchId"]
        assert receipt["baseSha"] == sha
        path = Path(receipt["cwd"]).resolve()
        assert path == Path(receipt["worktreePath"]).resolve()
        assert path != cwd.resolve() and git(path, "rev-parse", "HEAD") == sha
        assert (path / "shared.txt").read_text(encoding="utf-8") == payload["prompt"]
        paths.append(path)
    assert len(set(paths)) == 2
    assert harness.adapter.open_orch_session.await_count == harness.adapter.send_prompt.await_count == 2
    assert len([path for path in harness.requests if path.endswith("/start")]) == 2
    assert len([x for x in git(cwd, "worktree", "list", "--porcelain").splitlines()
                if x.startswith("worktree ")]) == 3  # original plus exactly two
    assert git(cwd, "status", "--porcelain=v1") == original_status
    assert git(cwd, "write-tree") == original_index
    assert git(cwd, "rev-parse", "HEAD") == sha
    assert (cwd / "shared.txt").read_text(encoding="utf-8") == "ORIGINAL"


@pytest.mark.parametrize(("supported", "base_override"), [(False, None), (True, "HEAD"), (True, "f" * 40)])
def test_isolation_unavailable_or_invalid_base_never_opens_session(
    repo, tmp_path, monkeypatch, supported, base_override,
):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, sha = repo
    harness = Harness(cwd, tmp_path, supported=supported)
    payload = frame(cwd, base_override or sha, "MUST NOT RUN")
    before = git(cwd, "worktree", "list", "--porcelain")
    asyncio.run(harness.dispatch(harness.daemon(), payload))
    assert harness.ack(payload)["ok"] is False
    harness.adapter.open_orch_session.assert_not_awaited()
    harness.adapter.open_session.assert_not_awaited()
    harness.adapter.send_prompt.assert_not_awaited()
    assert not harness.requests
    assert git(cwd, "worktree", "list", "--porcelain") == before


def test_rejected_core_start_never_runs_provider(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, sha = repo
    harness = Harness(cwd, tmp_path, start=False)
    payload = frame(cwd, sha, "MUST NOT RUN")
    daemon = harness.daemon()

    async def run():
        await harness.dispatch(daemon, payload)
        await daemon._orch_dispatcher.finish_reports()

    asyncio.run(run())
    assert harness.ack(payload)["ok"]
    harness.adapter.open_orch_session.assert_awaited_once()
    harness.adapter.send_prompt.assert_not_awaited()
    assert any(path.endswith("/start") for path in harness.requests)
    assert (cwd / "shared.txt").read_text(encoding="utf-8") == "ORIGINAL"


def test_pinned_base_does_not_follow_original_checkout_head(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, pin = repo
    (cwd / "shared.txt").write_text("NEWER", encoding="utf-8")
    git(cwd, "add", "shared.txt")
    git(cwd, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Newer")
    newer = git(cwd, "rev-parse", "HEAD")
    assert newer != pin
    harness = Harness(cwd, tmp_path)
    payload = frame(cwd, pin, "ON PINNED BASE")
    daemon = harness.daemon()

    async def run():
        await harness.dispatch(daemon, payload)
        await daemon._orch_dispatcher.finish_reports()

    asyncio.run(run())
    receipt = harness.ack(payload)
    assert receipt["ok"] and receipt["baseSha"] == pin
    tree = Path(receipt["cwd"])
    assert git(tree, "rev-parse", "HEAD") == pin
    assert (tree / "shared.txt").read_text(encoding="utf-8") == "ON PINNED BASE"
    assert git(cwd, "rev-parse", "HEAD") == newer
    assert (cwd / "shared.txt").read_text(encoding="utf-8") == "NEWER"
    assert git(cwd, "status", "--porcelain=v1") == ""
