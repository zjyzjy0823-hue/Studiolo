import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock

import pytest

from agent_node.adapters.codex import ActiveTurn, CodexAdapter
from agent_node.adapters.codex_server_requests import UnsupportedServerRequest, build_response
from agent_node.adapters.jsonrpc import JsonRpcServerError, StdioJsonRpcProcess


@pytest.mark.parametrize("method", ["item/commandExecution/requestApproval", "item/fileChange/requestApproval"])
@pytest.mark.parametrize("decision, expected", [
    ("allow_once", "accept"), ("allow_session", "acceptForSession"),
    ("allow_trust", "acceptForSession"), ("deny", "decline"), ("cancel", "cancel"),
])
def test_item_approval_response(method, decision, expected):
    assert build_response(method, {}, decision) == {"decision": expected}


@pytest.mark.parametrize("method", ["applyPatchApproval", "execCommandApproval"])
@pytest.mark.parametrize("decision, expected", [
    ("allow_once", "approved"), ("allow_session", "approved_for_session"),
    ("deny", {"denied": {"rejection": "User declined the request"}}), ("cancel", "abort"),
])
def test_legacy_approval_response(method, decision, expected):
    assert build_response(method, {}, decision) == {"decision": expected}


def test_permission_grants_match_the_request_and_scope():
    method = "item/permissions/requestApproval"
    permissions = {"network": {"enabled": True}}
    params = {"permissions": permissions}
    assert build_response(method, params, "allow_once") == {"permissions": permissions, "scope": "turn"}
    assert build_response(method, params, "allow_session") == {"permissions": permissions, "scope": "session"}
    assert build_response(method, params, "deny") == {"permissions": {}, "scope": "turn"}


def test_input_elicitation_and_dynamic_tool_responses():
    fields = {"questions": [{"id": "env"}, {"id": "mode"}]}
    assert build_response("item/tool/requestUserInput", fields, "deny") == {
        "answers": {"env": {"answers": []}, "mode": {"answers": []}},
    }
    assert build_response("item/tool/requestUserInput", fields, "allow_once", answers={"env": ["test"]}) == {
        "answers": {"env": {"answers": ["test"]}, "mode": {"answers": []}},
    }
    assert build_response("mcpServer/elicitation/request", {}, "allow_session", content={"env": "test"}) == {
        "action": "accept", "content": {"env": "test"},
    }
    assert build_response("mcpServer/elicitation/request", {}, "cancel") == {"action": "cancel", "content": {}}
    assert build_response("item/tool/call", {}, "allow_once") == {"contentItems": [], "success": False}


@pytest.mark.parametrize("method", [
    "account/chatgptAuthTokens/refresh", "attestation/generate", "item/future/requestApproval",
])
def test_unsupported_blocking_requests_return_jsonrpc_method_not_found(tmp_path, method):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        rpc = StdioJsonRpcProcess([], cwd=tmp_path, on_request=adapter._on_server_request)
        rpc._write = AsyncMock()
        proc = object()
        await asyncio.wait_for(rpc._handle_server_request(proc, 9, method, {}), timeout=1)
        rpc._write.assert_awaited_once_with({"jsonrpc": "2.0", "id": 9, "error": {
            "code": -32601, "message": f"Unsupported server request: {method}",
        }}, proc)
        with pytest.raises(UnsupportedServerRequest) as exc:
            build_response(method, {}, "deny")
        assert exc.value.blocking is True

    asyncio.run(run())


def test_nonblocking_unknown_and_unanswered_requests_finish_without_approval(tmp_path, caplog):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        approve = AsyncMock()
        adapter._turns["thr"] = ActiveTurn("req", "", AsyncMock(), approve, asyncio.get_running_loop().create_future())
        rpc = StdioJsonRpcProcess([], cwd=tmp_path, on_request=adapter._on_server_request)
        rpc._write = AsyncMock()
        params = {"threadId": "thr", "questions": [{"id": "target"}]}
        proc = object()
        await asyncio.wait_for(rpc._handle_server_request(proc, 1, "future/requestApproval", {**params, "isBlocking": False}), 1)
        rpc._write.assert_not_awaited()
        for method, result in (
            ("item/tool/requestUserInput", {"answers": {"target": {"answers": []}}}),
            ("mcpServer/elicitation/request", {"action": "decline", "content": {}}),
        ):
            await asyncio.wait_for(rpc._handle_server_request(proc, 2, method, params), 1)
            rpc._write.assert_awaited_with({"jsonrpc": "2.0", "id": 2, "result": result}, proc)
        approve.assert_not_awaited()

    asyncio.run(run())
    assert "blocking=False" in caplog.text
    assert caplog.text.count("has no answer channel") == 2


@pytest.mark.parametrize("error, expected_code", [(JsonRpcServerError(17, "failure"), 17), (ValueError("failure"), -32000)])
def test_jsonrpc_preserves_explicit_errors(tmp_path, error, expected_code):
    async def run():
        rpc = StdioJsonRpcProcess([], cwd=tmp_path, on_request=AsyncMock(side_effect=error))
        rpc._write = AsyncMock()
        proc = object()
        await rpc._handle_server_request(proc, "req", "method", {})
        rpc._write.assert_awaited_once_with({"jsonrpc": "2.0", "id": "req", "error": {
            "code": expected_code, "message": "failure",
        }}, proc)

    asyncio.run(run())


def test_resolved_and_completed_clear_pending_and_error_stays_with_turn(tmp_path, caplog):
    async def run():
        adapter = CodexAdapter((tmp_path,))
        emit = AsyncMock()
        started = asyncio.Queue()
        finished = asyncio.Queue()

        async def approve(session_id, call_id, command, risk):
            started.put_nowait((session_id, call_id, command, risk))
            try:
                await asyncio.Future()
            finally:
                finished.put_nowait(call_id)

        turn = ActiveTurn("r1", "", emit, approve, asyncio.get_running_loop().create_future(), run_id="t1", ready=True)
        adapter._turns["thr"] = turn
        proc = Mock(stdout=asyncio.StreamReader())
        rpc = adapter._proc = StdioJsonRpcProcess([], cwd=tmp_path, on_request=adapter._on_server_request, on_notification=adapter._on_notification)
        rpc._proc = proc
        rpc._write = AsyncMock()
        reader = asyncio.create_task(rpc._read_frames(proc))

        def frame(method, params, **extra):
            payload = {"method": method, "params": {"threadId": "thr", **params}, **extra}
            proc.stdout.feed_data(json.dumps(payload).encode() + b"\n")

        try:
            # Resolution can be read in the same batch before the request coroutine starts.
            frame("item/commandExecution/requestApproval", {"itemId": "fast"}, id=8)
            frame("serverRequest/resolved", {"requestId": 8})
            frame("execCommandApproval", {"conversationId": "thr", "callId": "legacy", "command": "status"}, id="rpc-9")
            assert await asyncio.wait_for(started.get(), 1) == ("thr", "legacy", "status", "high")
            assert list(turn.approvals) == ["rpc-9"]
            frame("serverRequest/resolved", {"requestId": "rpc-9"})
            assert await asyncio.wait_for(finished.get(), 1) == "legacy"
            assert not turn.approvals
            frame("item/fileChange/requestApproval", {"itemId": "files"}, id=10)
            assert (await asyncio.wait_for(started.get(), 1))[1] == "files"
            frame("turn/started", {"turn": {"id": "t1"}})
            frame("thread/status/changed", {"status": {"type": "active"}})
            assert adapter._turns["thr"] is turn
            frame("error", {"turnId": "t1", "willRetry": True, "error": {"message": "upstream overloaded"}})
            frame("error", {"turnId": "old", "willRetry": False, "error": {"message": "stale"}})
            frame("turn/completed", {"turn": {"id": "t1", "status": "failed", "error": {"message": "generic failure"}}})
            await asyncio.wait_for(turn.done, 1)
            assert await asyncio.wait_for(finished.get(), 1) == "files"
            assert not turn.approvals
            assert turn.last_error == "upstream overloaded"
            emit.assert_awaited_once_with({"type": "Failed", "code": "codex_turn_failed", "message": "upstream overloaded",
                                          "sessionId": "thr", "runId": "t1", "requestId": "r1"})
            rpc._write.assert_not_awaited()

            next_emit = AsyncMock()
            next_turn = ActiveTurn("r2", "", next_emit, approve, asyncio.get_running_loop().create_future(), run_id="t2", ready=True)
            adapter._turns["thr"] = next_turn
            frame("serverRequest/resolved", {"requestId": "rpc-9"})
            frame("turn/completed", {"turn": {"id": "t2", "status": "interrupted"}})
            await asyncio.wait_for(next_turn.done, 1)
            assert next_turn.last_error is None
            assert next_emit.await_args.args[0]["code"] == "cancelled"
        finally:
            proc.stdout.feed_eof()
            await reader

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())
    assert "willRetry=True" in caplog.text
    assert "status changed" in caplog.text
