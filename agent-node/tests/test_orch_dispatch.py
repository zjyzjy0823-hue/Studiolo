import asyncio
from dataclasses import replace
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_node.config import DirectTransferConfig, NodeConfig, load_node_config
from agent_node.daemon import AgentNodeDaemon


CORE_URL = "https://core.example"
TOKEN = "sn_live_test_token"
SESSION = "session-1"
TURN = "turn-1"


def dispatch(**overrides):
    return {
        "type": "orch.dispatch", "requestId": "dispatch-1", "_rpcId": "rpc-1",
        "runId": "run-1", "taskId": "task-1", "dispatchId": "dispatch-1",
        "attempt": 1, "provider": "codex", "prompt": "Do the work", "cwd": None,
        "leaseSeconds": 600, **overrides,
    }


def wire_frames(ws):
    return [json.loads(call.args[0]) for call in ws.send.await_args_list]


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDIOLO_SESSION_EVENTS", raising=False)
    config = NodeConfig(CORE_URL, TOKEN, (tmp_path,), DirectTransferConfig(enabled=False), orch_dispatch_enabled=True)
    adapter = Mock(
        open_session=AsyncMock(return_value={"sessionId": SESSION, "cwd": str(tmp_path)}),
        send_prompt=AsyncMock(),
    )
    daemon = AgentNodeDaemon(config, adapters={"codex": adapter}, staging_dir=tmp_path / "stage")
    yield daemon, adapter, Mock(send=AsyncMock())
    if daemon._session_event_log is not None:
        daemon._session_event_log.store.close()


def test_dispatch_flag_config(tmp_path):
    path = tmp_path / "node.json"
    config = {"coreUrl": CORE_URL, "nodeToken": TOKEN, "allowedRoots": [str(tmp_path)]}
    path.write_text(json.dumps(config))
    assert not load_node_config(path, environ={}).orch_dispatch_enabled
    assert load_node_config(path, environ={"STUDIOLO_ORCH_DISPATCH": "1"}).orch_dispatch_enabled
    path.write_text(json.dumps({**config, "orchDispatchEnabled": True}))
    assert load_node_config(path, environ={}).orch_dispatch_enabled
    assert not load_node_config(path, environ={"STUDIOLO_ORCH_DISPATCH": "false"}).orch_dispatch_enabled
    path.write_text(json.dumps({**config, "orchDispatchEnabled": "false"}))
    assert not load_node_config(path, environ={}).orch_dispatch_enabled


def test_disabled_dispatch_does_not_open_a_session(node, tmp_path):
    daemon, adapter, ws = node
    disabled = AgentNodeDaemon(
        replace(daemon.config, orch_dispatch_enabled=False),
        adapters=daemon.adapters, staging_dir=tmp_path / "disabled",
    )
    asyncio.run(disabled.handle_command(ws, dispatch(provider="unknown")))
    assert wire_frames(ws) == [
        {"type": "OrchDispatchResult", "requestId": "dispatch-1", "_rpcId": "rpc-1",
         "ok": False, "code": "disabled"},
    ]
    adapter.open_session.assert_not_awaited()
    adapter.send_prompt.assert_not_awaited()


def test_dispatch_opens_session_and_acks_before_running_prompt(node, tmp_path):
    daemon, adapter, ws = node
    cwd = tmp_path / "project"
    cwd.mkdir()

    async def run():
        sending_ack = asyncio.Event()
        finish_ack = asyncio.Event()

        async def send(raw):
            if json.loads(raw)["type"] == "OrchDispatchResult":
                sending_ack.set()
                await finish_ack.wait()

        ws.send.side_effect = send
        task = asyncio.create_task(daemon.handle_command(ws, dispatch(cwd=str(cwd))))
        await asyncio.wait_for(sending_ack.wait(), 2)
        adapter.open_session.assert_awaited_once_with(cwd=str(cwd))
        adapter.send_prompt.assert_not_awaited()
        entry = daemon._orch_dispatcher._dispatches["dispatch-1"]
        assert (entry.session_id, entry.run_id, entry.task_id, entry.provider) == (SESSION, "run-1", "task-1", "codex")
        assert wire_frames(ws)[0] == {
            "type": "OrchDispatchResult", "requestId": "dispatch-1", "_rpcId": "rpc-1",
            "ok": True, "sessionId": SESSION,
        }
        finish_ack.set()
        await task

    asyncio.run(run())
    adapter.send_prompt.assert_awaited_once()
    assert adapter.send_prompt.await_args.kwargs["text"] == "Do the work"
    assert adapter.send_prompt.await_args.kwargs["session_id"] == SESSION
    assert wire_frames(ws)[1]["type"] == "SessionOpened"


def test_duplicate_dispatch_reuses_session_even_during_creation(node):
    daemon, adapter, ws = node

    async def run():
        opening = asyncio.Event()
        finish_open = asyncio.Event()
        duplicate_waiting = asyncio.Event()
        handle = daemon._orch_dispatcher.handle

        async def open_session(**kwargs):
            opening.set()
            await finish_open.wait()
            return {"sessionId": SESSION, **kwargs}

        async def handle_dispatch(frame):
            if frame["_rpcId"] == "rpc-2":
                duplicate_waiting.set()
            return await handle(frame)

        daemon._orch_dispatcher.handle = handle_dispatch
        adapter.open_session.side_effect = open_session
        first = asyncio.create_task(daemon.handle_command(ws, dispatch()))
        await asyncio.wait_for(opening.wait(), 2)
        duplicate = asyncio.create_task(daemon.handle_command(ws, dispatch(_rpcId="rpc-2", provider="unknown")))
        await asyncio.wait_for(duplicate_waiting.wait(), 2)
        finish_open.set()
        await asyncio.gather(first, duplicate)
        await daemon.handle_command(ws, dispatch(_rpcId="rpc-3", provider="unknown"))

    asyncio.run(run())
    acks = {f["_rpcId"]: f["sessionId"] for f in wire_frames(ws) if f["type"] == "OrchDispatchResult"}
    assert acks == {"rpc-1": SESSION, "rpc-2": SESSION, "rpc-3": SESSION}
    adapter.open_session.assert_awaited_once()
    adapter.send_prompt.assert_awaited_once()
    assert not daemon._command_db.exists()


@pytest.mark.parametrize(("overrides", "expected"), [
    ({"provider": "dsh"}, "unsupported_provider"),
    ({"sessionId": SESSION}, "busy"),
])
def test_dispatch_checks_provider_and_session_busy(node, overrides, expected):
    daemon, adapter, ws = node
    daemon._active_runs.add(("codex", SESSION))
    asyncio.run(daemon.handle_command(ws, dispatch(**overrides)))
    assert wire_frames(ws)[0]["code"] == expected
    adapter.open_session.assert_not_awaited()
    adapter.send_prompt.assert_not_awaited()


def test_dispatch_rejects_cwd_outside_allowed_roots(node, tmp_path):
    daemon, adapter, ws = node
    asyncio.run(daemon.handle_command(ws, dispatch(cwd=str(tmp_path.parent))))
    assert wire_frames(ws)[0]["code"] == "rejected"
    adapter.open_session.assert_not_awaited()
    adapter.send_prompt.assert_not_awaited()


def terminal_events(terminal, *messages):
    async def send_prompt(*, emit, session_id, **kwargs):
        async def event(event_type, **fields):
            await emit({"type": event_type, "sessionId": session_id, "turnId": TURN, **fields})

        await event("Accepted")
        for event_type, fields in messages:
            await event(event_type, **fields)
        await event(terminal, **({"code": "provider_failed"} if terminal == "Failed" else {}))

    return send_prompt


def test_completed_report_is_async_and_cleans_up_mapping(node):
    daemon, adapter, ws = node
    adapter.send_prompt.side_effect = terminal_events(
        "Completed",
        ("TextCompleted", {"text": "Earlier assistant message"}),
        ("TextDelta", {"text": "provisional"}),
        ("TextCompleted", {"text": "结果" * 110}),
        ("ThoughtCompleted", {"text": "private thought"}),
        ("TokenUsage", {"scope": "turn", "inputTokens": 10, "outputTokens": 20}),
    )

    async def run():
        reporting = asyncio.Event()
        release = asyncio.Event()
        requests = []

        async def post(request):
            requests.append(request)
            reporting.set()
            await release.wait()
            return httpx.Response(200, json={"changed": True})

        dispatcher = daemon._orch_dispatcher
        dispatcher._transport = httpx.MockTransport(post)
        await asyncio.wait_for(daemon.handle_command(ws, dispatch()), 2)
        await asyncio.wait_for(reporting.wait(), 2)
        assert "dispatch-1" in dispatcher._dispatches
        assert wire_frames(ws)[-1]["type"] == "Completed"
        assert len(requests) == 1
        request = requests[0]
        assert request.method == "POST"
        assert str(request.url) == f"{CORE_URL}/api/v1/orch/dispatches/dispatch-1/report"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert json.loads(request.content) == {
            "state": "succeeded", "sessionId": SESSION, "turnId": TURN,
            "summary": "结果" * 100, "errorCode": None, "usage": {"in": 10, "out": 20},
        }
        release.set()
        await dispatcher.finish_reports()
        assert not dispatcher._dispatches

    asyncio.run(run())


def test_failed_turn_reports_failed_with_empty_summary(node):
    daemon, adapter, ws = node
    adapter.send_prompt.side_effect = terminal_events("Failed")
    requests = []

    def post(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200)

    async def run():
        daemon._orch_dispatcher._transport = httpx.MockTransport(post)
        await daemon.handle_command(ws, dispatch(sessionId=SESSION))
        await daemon._orch_dispatcher.finish_reports()

    asyncio.run(run())
    adapter.open_session.assert_not_awaited()
    assert requests == [{
        "state": "failed", "sessionId": SESSION, "turnId": TURN,
        "summary": "", "errorCode": "provider_failed", "usage": None,
    }]


def test_post_failure_is_logged_once_and_never_retried(node, caplog):
    daemon, adapter, ws = node
    adapter.send_prompt.side_effect = terminal_events("Completed", ("TextDelta", {"text": "private-summary"}))
    post = Mock(side_effect=httpx.ConnectError(f"private-summary {TOKEN}"))

    async def run():
        dispatcher = daemon._orch_dispatcher
        dispatcher._transport = httpx.MockTransport(post)
        await daemon.handle_command(ws, dispatch())
        await dispatcher.finish_reports()
        assert "dispatch-1" in dispatcher._dispatches
        completed = wire_frames(ws)[-1]
        assert completed["type"] == "Completed"
        await daemon._send_ws(ws, completed)
        await dispatcher.finish_reports()

    asyncio.run(run())
    post.assert_called_once()
    assert [record.getMessage() for record in caplog.records if record.name == "agent_node.orch"] == [
        "Could not report orchestration turn to Core",
    ]
    assert TOKEN not in caplog.text and "private-summary" not in caplog.text


def test_report_still_works_when_session_log_is_disabled(node, tmp_path, monkeypatch):
    daemon, adapter, ws = node
    monkeypatch.setenv("STUDIOLO_SESSION_EVENTS", "off")
    daemon = AgentNodeDaemon(daemon.config, adapters=daemon.adapters, staging_dir=tmp_path / "no-log")
    adapter.send_prompt.side_effect = terminal_events(
        "Completed", ("TextDelta", {"text": "first"}), ("TextDelta", {"text": " second"}),
    )
    post = Mock(return_value=httpx.Response(200))

    async def run():
        daemon._orch_dispatcher._transport = httpx.MockTransport(post)
        await daemon.handle_command(ws, dispatch())
        await daemon._orch_dispatcher.finish_reports()

    asyncio.run(run())
    assert daemon._session_event_log is None
    assert json.loads(post.call_args.args[0].content)["summary"] == "first second"
