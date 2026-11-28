import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from agent_node.adapters.mock import MockAdapter
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon


@pytest.fixture
def make_node(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIOLO_SESSION_EVENTS", raising=False)
    monkeypatch.setattr("agent_node.session_events.Path.home", lambda: tmp_path)

    def make():
        config = NodeConfig("http://127.0.0.1:48197", "local-test", (tmp_path,),
                            direct=DirectTransferConfig(enabled=False))
        adapters = {provider: MockAdapter(config.allowed_roots) for provider in ("mock", "opencode")}
        return AgentNodeDaemon(config, adapters=adapters,
                               staging_dir=tmp_path)

    return make


def form_request(session_id, title="Pick an option"):
    return {"type": "FormRequest", "sessionId": session_id, "formId": "form-1", "title": title,
            "runId": "run-1", "requestId": "prompt-1", "fields": [{"id": "choice", "type": "text"}]}


async def command(node, method, session_id, provider="mock", **fields):
    ws = AsyncMock()
    await node.handle_command(ws, {"type": method, "provider": provider, "sessionId": session_id, **fields})
    ws.send.assert_awaited_once()
    return json.loads(ws.send.await_args.args[0])


def test_pending_forms_replay_and_resolution_are_scoped(make_node):
    async def run():
        node = make_node()
        ws = AsyncMock()
        emit, _ = node._build_run_callbacks(ws, provider="mock", options={})
        emit_other_provider, _ = node._build_run_callbacks(ws, provider="opencode", options={})
        first = form_request("first")
        second = form_request("second", "Other session")
        other_provider = form_request("first", "Other provider")
        await emit(first)
        await emit(second)
        await emit_other_provider(other_provider)
        resolved = {"type": "FormResolved", "sessionId": "first", "formId": first["formId"]}

        replay = await command(node, "session.subscribe", "first")
        assert replay["type"] == "SessionStreamReplay"
        assert replay["pendingForms"] == [{**first, "provider": "mock"}]
        gap = await command(node, "session.subscribe", "first", streamId="expired", afterSequence=1)
        assert gap["snapshotRequired"] is True
        assert gap["pendingForms"] == replay["pendingForms"]

        await emit(resolved)
        assert [json.loads(call.args[0]) for call in ws.send.await_args_list] == [
            {**first, "provider": "mock"}, {**second, "provider": "mock"},
            {**other_provider, "provider": "opencode"}, {**resolved, "provider": "mock"},
        ]
        assert (await command(node, "session.subscribe", "first"))["pendingForms"] == []
        assert (await command(node, "session.subscribe", "second"))["pendingForms"] == [{**second, "provider": "mock"}]
        assert (await command(node, "session.subscribe", "first", "opencode"))["pendingForms"] == [
            {**other_provider, "provider": "opencode"},
        ]

    asyncio.run(run())


def test_epoch_snapshot_scopes_pending_forms_and_approvals(make_node, monkeypatch):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "1")

    async def run():
        node = make_node()
        for provider, session_id in [("mock", "first"), ("mock", "second"), ("opencode", "first")]:
            emit, _ = node._build_run_callbacks(AsyncMock(), provider=provider, options={})
            await emit(form_request(session_id, f"{provider}/{session_id}"))
            call_id = f"{provider}-{session_id}"
            node._pending_approval_events[call_id] = {
                "type": "PermissionRequest", "provider": provider, "sessionId": session_id, "callId": call_id,
            }

        frame = await command(node, "session.snapshot", "first", _rpcId="snapshot")
        assert frame["type"] == "SessionReplayResult"
        assert frame["_rpcId"] == "snapshot"
        result = frame["result"]
        assert result["pendingForms"] == [{**form_request("first", "mock/first"), "provider": "mock"}]
        assert result["pendingApprovals"] == [node._pending_approval_events["mock-first"]]
        assert result["todos"] == []
        assert {"pendingForms", "pendingApprovals", "todos"}.isdisjoint(result["snapshot"])
        events = (await command(node, "session.events.since", "first", _rpcId="events",
                                epoch=result["epoch"], lastSeq=0))["result"]
        assert {"pendingForms", "pendingApprovals", "todos"}.isdisjoint(events)

    asyncio.run(run())


@pytest.mark.parametrize("case", ["available", "none", "error", "timeout"])
def test_epoch_snapshot_reads_todos_with_fallback(make_node, monkeypatch, case):
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "1")
    todos = [{"id": "1", "content": "Work", "status": "pending"}]

    async def read_todo(*, session_id):
        if case == "timeout":
            await asyncio.Future()
        if case == "error":
            raise RuntimeError("todo read failed")
        return todos if case == "available" else None

    async def run():
        node = make_node()
        get_todo = AsyncMock(side_effect=read_todo)
        monkeypatch.setattr(node.adapters["opencode"], "get_todo", get_todo, raising=False)
        result = (await command(node, "session.snapshot", "todo-session", "opencode", _rpcId="snapshot"))["result"]
        assert result["todos"] == (todos if case == "available" else [])
        get_todo.assert_awaited_once_with(session_id="todo-session")

    asyncio.run(run())


@pytest.mark.parametrize("reply_fails", [False, True])
def test_form_reply_clears_pending(make_node, monkeypatch, reply_fails):
    async def run():
        node = make_node()
        emit, _ = node._build_run_callbacks(AsyncMock(), provider="mock", options={})
        await emit(form_request("first"))
        await emit(form_request("second"))
        reply = AsyncMock(return_value={}, side_effect=RuntimeError("reply failed") if reply_fails else None)
        monkeypatch.setattr(node.adapters["mock"], "reply_form", reply)
        answer = {"choice": "A"}
        result = await command(node, "form.reply", "first", formId="form-1", answer=answer)
        reply.assert_awaited_once_with(session_id="first", form_id="form-1", answer=answer, cancel=False)
        if reply_fails:
            assert result["type"] == "Failed"
            assert result["message"] == "reply failed"
        else:
            assert result == {"type": "FormResolved", "provider": "mock", "sessionId": "first",
                              "formId": "form-1", "cancelled": False}
        assert (await command(node, "session.subscribe", "first"))["pendingForms"] == []
        assert (await command(node, "session.subscribe", "second"))["pendingForms"] == [
            {**form_request("second"), "provider": "mock"},
        ]

    asyncio.run(run())


@pytest.mark.parametrize("event_log", [False, True])
def test_run_forms_replay_until_session_is_deleted(make_node, monkeypatch, event_log):
    async def run():
        if event_log:
            monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "1")
        node = make_node()
        adapter = node.adapters["mock"]
        event = form_request("first")

        async def send_prompt(*, emit, **kwargs):
            await emit(event)

        monkeypatch.setattr(adapter, "send_prompt", send_prompt)
        live = await command(node, "prompt.send", "first", text="Ask a question", requestId="prompt-1")
        assert live["type"] == "FormRequest"
        assert live["sequence"] == 1
        replay = await command(node, "session.subscribe", "first")
        assert [{key: row[key] for key in (*event, "provider")} for row in replay["pendingForms"]] == [
            {**event, "provider": "mock"},
        ]
        result = await command(node, "session.delete", "first")
        assert result["type"] == "SessionDeleted"
        assert (await command(node, "session.subscribe", "first"))["pendingForms"] == []

    asyncio.run(run())
