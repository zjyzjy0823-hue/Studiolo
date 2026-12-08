"""Restart and loss boundaries for the worktree dispatch transport."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from test_orch_worktree import Harness, frame, git, repo  # noqa: F401


def delivery(repo_path, sha):
    command = frame(repo_path, sha, "ALPHA")
    return {**command, "operationId": command["dispatchId"], "deliveryFence": 1}


def retry(command, fence):
    return {**command, "_rpcId": str(uuid4()), "deliveryFence": fence}


def assert_single_checkout(cwd, sha):
    assert git(cwd, "rev-parse", "HEAD") == sha
    assert git(cwd, "status", "--porcelain=v1") == ""
    assert (cwd / "shared.txt").read_text(encoding="utf-8") == "ORIGINAL"
    assert sum(line.startswith("worktree ") for line in git(cwd, "worktree", "list", "--porcelain").splitlines()) == 2


def test_dropped_websocket_ack_reuses_prepared_checkout(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, sha = repo
    h = Harness(cwd, tmp_path)
    command = delivery(cwd, sha)
    duplicate = retry(command, 2)
    sent = []

    async def lose_ack(raw):
        data = json.loads(raw)
        if data["type"] == "OrchDispatchResult" and data["_rpcId"] == command["_rpcId"]:
            sent.append(data)
            raise OSError("connection lost before acknowledgement was delivered")
        await h.record_frame(raw)

    async def run():
        daemon = h.daemon()
        h.socket.send.side_effect = lose_ack
        with pytest.raises(OSError):
            await h.dispatch(daemon, command)
        h.adapter.send_prompt.assert_not_awaited()
        assert h.requests == []
        await h.dispatch(daemon, duplicate)
        await daemon._orch_dispatcher.finish_reports()

    asyncio.run(run())
    received = h.ack(duplicate)
    assert received["nodeState"] == "prepared" and received["deliveryFence"] == 2
    assert received["sessionId"] == sent[0]["sessionId"]
    assert received["cwd"] == sent[0]["cwd"]
    assert received["operationId"] == command["operationId"]
    assert h.adapter.open_orch_session.await_count == h.adapter.send_prompt.await_count == 1
    assert len(h.writes) == 1
    assert_single_checkout(cwd, sha)


def test_lost_start_grant_never_assumes_execution_permission(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, sha = repo
    h = Harness(cwd, tmp_path)
    command = delivery(cwd, sha)
    duplicate = retry(command, 1)
    grants = []
    start_requests = []

    def core(request):
        assert request.url.path.endswith("/start")
        data = json.loads(request.content)
        start_requests.append(data)
        if not grants:
            grants.append(data)
            raise httpx.ReadError("start claim committed but response was lost")
        return httpx.Response(200, json={"started": False})

    async def run():
        daemon = h.daemon()
        daemon._orch_dispatcher._transport = httpx.MockTransport(core)
        await h.dispatch(daemon, command)
        await h.dispatch(daemon, duplicate)
        await daemon._orch_dispatcher.finish_reports()

    asyncio.run(run())
    assert len(grants) == 1 and start_requests == grants * 2
    assert grants[0]["operationId"] == command["operationId"]
    assert grants[0]["deliveryFence"] == 1
    assert h.ack(duplicate)["sessionId"] == h.ack(command)["sessionId"]
    h.adapter.open_orch_session.assert_awaited_once()
    h.adapter.send_prompt.assert_not_awaited()
    assert not h.writes
    assert_single_checkout(cwd, sha)


def test_terminal_report_is_reconciled_after_node_restart_without_launch(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    cwd, sha = repo
    h = Harness(cwd, tmp_path)
    command = delivery(cwd, sha)
    replay = retry(command, 1)
    attempts = []

    def old_transport(request):
        h.requests.append(request.url.path)
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"started": True})
        assert request.url.path.endswith("/report")
        attempts.append(json.loads(request.content))
        raise httpx.ReadError("terminal report response lost")

    def new_transport(request):
        assert request.url.path.endswith("/report")
        attempts.append(json.loads(request.content))
        return httpx.Response(200, json={"changed": False})

    async def run():
        daemon = h.daemon()
        daemon._orch_dispatcher._transport = httpx.MockTransport(old_transport)
        await h.dispatch(daemon, command)
        await daemon._orch_dispatcher.finish_reports()
        assert len(attempts) == 1

        restarted = h.daemon()
        restarted._orch_dispatcher._transport = httpx.MockTransport(new_transport)
        await restarted._orch_dispatcher.reconcile_reports(h.node_id)
        await restarted._orch_dispatcher.reconcile_reports(h.node_id)
        await h.dispatch(restarted, replay)

    asyncio.run(run())
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0]["operationId"] == command["operationId"]
    assert attempts[0]["deliveryFence"] == 1 and attempts[0]["state"] == "succeeded"
    assert h.ack(replay)["nodeState"] == "delivery_claimed"
    assert h.ack(replay)["cwd"] == h.ack(command)["cwd"]
    assert h.adapter.open_orch_session.await_count == h.adapter.send_prompt.await_count == 1
    assert_single_checkout(cwd, sha)
