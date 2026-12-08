"""Exercise the Codex adapter's isolated working-directory binding, not a mock adapter."""

import asyncio
from unittest.mock import AsyncMock, call

import pytest

from agent_node.adapters.codex import CodexAdapter
from agent_node.adapters.jsonrpc import JsonRpcError, StdioJsonRpcProcess


SID = "thread-isolated"
TID = "turn-isolated"


@pytest.mark.parametrize("bad_reply", ["wrong-cwd", "missing-cwd", "missing-id"])
def test_open_orch_session_requires_provider_attestation(tmp_path, monkeypatch, bad_reply):
    tree = tmp_path / "worktree"
    tree.mkdir()
    adapter = CodexAdapter((tmp_path,))
    thread = {"id": SID, "cwd": str(tree)}
    if bad_reply == "wrong-cwd":
        thread["cwd"] = str(tmp_path)  # also allowed, but not the leased checkout
    else:
        thread.pop("cwd" if bad_reply == "missing-cwd" else "id")
    proc = AsyncMock(spec=StdioJsonRpcProcess)
    proc.call.return_value = {"thread": thread}
    monkeypatch.setattr(adapter, "_ensure_proc", AsyncMock(return_value=proc))

    with pytest.raises(RuntimeError, match="did not attest"):
        asyncio.run(adapter.open_orch_session(cwd=str(tree)))

    proc.call.assert_awaited_once_with("thread/start", {"cwd": str(tree), "approvalPolicy": "on-request"})
    assert not adapter._defaults


@pytest.mark.parametrize("resume", ["not-needed", "attested", "wrong-cwd", "wrong-id", "missing-cwd"])
def test_isolated_turn_sends_lease_cwd_and_validates_any_resume(tmp_path, monkeypatch, resume):
    tree = tmp_path / "worktree"
    tree.mkdir()
    adapter = CodexAdapter((tmp_path,))
    proc = AsyncMock(spec=StdioJsonRpcProcess)
    monkeypatch.setattr(adapter, "_ensure_proc", AsyncMock(return_value=proc))
    emit, approval = AsyncMock(), AsyncMock()
    starts = 0

    async def rpc(method, params):
        nonlocal starts
        if method == "thread/start":
            return {"thread": {"id": SID, "cwd": str(tree)}}
        if method == "thread/resume":
            thread = {"id": SID, "cwd": str(tree)}
            if resume == "wrong-cwd":
                thread["cwd"] = str(tmp_path)
            elif resume == "wrong-id":
                thread["id"] = "another-thread"
            elif resume == "missing-cwd":
                thread.pop("cwd")
            return {"thread": thread}
        assert method == "turn/start"
        assert params["threadId"] == SID and params["cwd"] == str(tree)
        starts += 1
        if starts == 1 and resume != "not-needed":
            raise JsonRpcError(-32600, "Thread not loaded")
        await adapter._on_notification("turn/completed", {
            "threadId": SID, "turn": {"id": TID, "status": "completed"},
        })
        return {"turn": {"id": TID}}

    async def wait_forever():
        await asyncio.Event().wait()

    proc.call.side_effect = rpc
    proc.wait_closed.side_effect = wait_forever

    async def run():
        assert await adapter.open_orch_session(cwd=str(tree)) == {
            "sessionId": SID, "provider": "codex", "cwd": str(tree),
        }
        await asyncio.wait_for(adapter.send_prompt(
            session_id=SID, text="Different worktree", request_id="dispatch-fixture",
            emit=emit, request_approval=approval, options={"_orchWorktreeCwd": str(tree)},
        ), timeout=5)

    bad_resume = resume not in ("not-needed", "attested")
    if bad_resume:
        with pytest.raises(RuntimeError, match="did not attest"):
            asyncio.run(run())
        emit.assert_not_awaited()  # failed attestation may not retry the turn
    else:
        asyncio.run(run())
        assert [evt.args[0]["type"] for evt in emit.await_args_list] == ["Accepted", "Completed"]
    if resume != "not-needed":
        assert call("thread/resume", {
            "threadId": SID, "cwd": str(tree), "approvalPolicy": "on-request", "excludeTurns": True,
        }) in proc.call.await_args_list
    assert starts == (2 if resume == "attested" else 1)
