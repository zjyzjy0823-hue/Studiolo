import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node.adapters.codex import CodexAdapter
from agent_node.adapters.opencode import OpenCodeAdapter
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon
from agent_node.metrics import MetricsRegistry
from agent_node.session_events import EventStore, SessionEventLog


def test_registry_snapshot():
    metrics = MetricsRegistry(timings={"empty": []})
    metrics.inc("prompts")
    metrics.inc("prompts", 2)
    for ms in range(20, 0, -1):
        metrics.observe("prompt_duration_ms", ms)

    expected = {
        "counters": {"prompts": 3},
        "timings": {"prompt_duration_ms": {"count": 20, "avgMs": 10.5, "p95Ms": 19.0, "maxMs": 20.0}},
    }
    snapshot = metrics.snapshot()
    assert snapshot == expected
    assert type(snapshot["counters"]["prompts"]) is int
    assert all(type(value) in (int, float) for value in snapshot["timings"]["prompt_duration_ms"].values())
    snapshot["counters"]["prompts"] = 0
    snapshot["timings"]["prompt_duration_ms"]["count"] = 0
    assert metrics.snapshot() == expected


def test_registry_retains_latest_200_samples():
    metrics = MetricsRegistry()
    for ms in range(1, 211):
        metrics.observe("prompt_duration_ms", ms)

    assert metrics.snapshot()["timings"]["prompt_duration_ms"] == {
        "count": 200, "avgMs": 110.5, "p95Ms": 200.0, "maxMs": 210.0,
    }


def test_codex_counts_server_requests_and_approvals(tmp_path):
    adapter = CodexAdapter((tmp_path,))

    async def run():
        assert await adapter._on_server_request("item/tool/call", {}) == {"contentItems": [], "success": False}
        assert adapter.metrics.snapshot()["counters"] == {"server_requests": 1}
        assert await adapter._on_server_request("item/commandExecution/requestApproval", {}) == {"decision": "decline"}

    asyncio.run(run())
    assert adapter.metrics.snapshot()["counters"] == {"server_requests": 2, "approvals": 1}


@pytest.mark.parametrize("failure", [None, "turn", "startup"])
def test_codex_records_prompt_duration(tmp_path, monkeypatch, failure):
    adapter = CodexAdapter((tmp_path,))
    error = RuntimeError("prompt failed")
    emit = AsyncMock()

    async def wait_closed():
        await asyncio.Future()

    async def start_turn(method, params):
        assert method == "turn/start"
        if failure == "turn":
            adapter._turns["thread-1"].done.set_exception(error)
        else:
            await adapter._on_notification("turn/completed", {
                "threadId": "thread-1", "turn": {"id": "turn-1", "status": "completed"},
            })
        return {"turn": {"id": "turn-1"}}

    proc = SimpleNamespace(call=start_turn, wait_closed=wait_closed)
    ensure_proc = AsyncMock(return_value=proc, side_effect=error if failure == "startup" else None)
    monkeypatch.setattr(adapter, "_ensure_proc", ensure_proc)

    async def run():
        await asyncio.wait_for(adapter.send_prompt(
            session_id="thread-1", text="hello", request_id="req-1", emit=emit, request_approval=AsyncMock(),
        ), timeout=1)

    if failure:
        with pytest.raises(RuntimeError) as exc:
            asyncio.run(run())
        assert exc.value is error
    else:
        asyncio.run(run())
        assert [call.args[0]["type"] for call in emit.await_args_list] == ["Accepted", "Completed"]

    snapshot = adapter.metrics.snapshot()
    expected = {"prompts": 1}
    if failure is None:
        expected["notifications"] = 1
    assert snapshot["counters"] == expected
    assert snapshot["timings"]["prompt_duration_ms"]["count"] == 1
    assert snapshot["timings"]["prompt_duration_ms"]["maxMs"] >= 0
    assert not adapter._turns


def test_opencode_prompt_wrapper_counts_success_and_exception(tmp_path, monkeypatch):
    adapter = OpenCodeAdapter((tmp_path,))
    error = RuntimeError("prompt failed")
    implementation = AsyncMock(side_effect=[None, error])
    monkeypatch.setattr(adapter, "_send_prompt_impl", implementation)
    args = {
        "session_id": "session-1", "text": "hello", "request_id": "req-1",
        "emit": AsyncMock(), "request_approval": AsyncMock(),
        "attachments": [{"fileName": "notes.txt"}], "options": {"model": "provider/model"},
    }

    asyncio.run(adapter.send_prompt(**args))
    assert adapter.metrics.snapshot()["counters"] == {"prompts": 1}
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(adapter.send_prompt(**args))
    assert exc.value is error
    assert implementation.await_count == 2
    assert all(call.kwargs == args for call in implementation.await_args_list)
    snapshot = adapter.metrics.snapshot()
    assert snapshot["counters"] == {"prompts": 2, "prompt_failures": 1}
    assert snapshot["timings"]["prompt_duration_ms"]["count"] == 2


def test_opencode_counts_permission_requests(tmp_path):
    def respond(request):
        assert request.method == "POST"
        assert request.url.path == "/api/session/session-1/permission/perm-1/reply"
        assert json.loads(request.content) == {"reply": "once"}
        return httpx.Response(204)

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))
    approve = AsyncMock(return_value="allow_once")

    async def run():
        async with adapter._client() as client:
            await adapter._reply_to_permission(client, "/api", "session-1", "perm-1", {"action": "read"}, approve)

    asyncio.run(run())
    approve.assert_awaited_once_with("session-1", "perm-1", "read", "medium")
    assert adapter.metrics.snapshot()["counters"] == {"permission_requests": 1}


@pytest.mark.parametrize(("stream_status", "history_status", "terminal_event", "counter"), [
    (500, None, "Failed", "upstream_errors"),
    (200, 200, "Completed", "stream_reconciles"),
    (200, 503, "Failed", "stream_reconciles"),
])
def test_opencode_v2_stream_counters(tmp_path, stream_status, history_status, terminal_event, counter):
    session = "/api/session/session-1"
    responses = {
        ("GET", "/api/info"): httpx.Response(200, json={"version": "2.0.0"}),
        ("GET", session): httpx.Response(200, json={"id": "session-1", "directory": str(tmp_path)}),
        ("GET", "/api/event"): httpx.Response(stream_status, headers={"content-type": "text/event-stream"}),
    }
    if history_status is not None:
        responses["POST", session + "/prompt"] = httpx.Response(204)
        responses["GET", session + "/history"] = httpx.Response(
            history_status, json={"data": [{"type": "session.execution.succeeded"}]},
        )

    def respond(request):
        return responses[request.method, request.url.path]

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))
    emit = AsyncMock()
    asyncio.run(adapter.send_prompt(
        session_id="session-1", text="hello", request_id="req-1", emit=emit, request_approval=AsyncMock(),
    ))

    assert [call.args[0]["type"] for call in emit.await_args_list] == ["Accepted", terminal_event]
    assert adapter.metrics.snapshot()["counters"] == {"prompts": 1, counter: 1}


@pytest.mark.parametrize("has_metrics", [True, False])
def test_daemon_provider_metrics_snapshot(tmp_path, caplog, has_metrics):
    config = NodeConfig(
        core_url="http://127.0.0.1:48197", node_token="test-node-token",
        allowed_roots=(tmp_path,), direct=DirectTransferConfig(enabled=False),
    )
    adapter = SimpleNamespace()
    if has_metrics:
        adapter.metrics = MetricsRegistry()
        adapter.metrics.inc("prompts")
        adapter.metrics.observe("prompt_duration_ms", 10.0)
    daemon = AgentNodeDaemon(config, adapters={"codex": adapter}, staging_dir=tmp_path / "stage")
    store = EventStore(tmp_path / "session-events.db")
    daemon._session_event_log = SessionEventLog(store)
    ws = SimpleNamespace(send=AsyncMock())
    secrets = {
        "token": "sk-test-value", "apiKey": "sk-test-api-key",
        "cookie": "test-cookie-value", "authorization": "Bearer test-auth",
        "password": "test-password", "email": "example@example.com", "userId": "test-user-id",
    }
    asyncio.run(daemon.handle_command(ws, {
        "type": "provider.metrics.snapshot", "provider": "codex",
        "requestId": "req-1", "_clientConnId": "conn-1",
        "sessionId": "session-1", "config": secrets,
    }))

    ws.send.assert_awaited_once()
    raw = ws.send.await_args.args[0]
    frame = json.loads(raw)
    assert frame["provider"] == "codex"
    assert frame["requestId"] == "req-1"
    assert frame["_clientConnId"] == "conn-1"
    if has_metrics:
        assert frame["type"] == "ProviderMetricsSnapshot"
        assert frame["metrics"] == adapter.metrics.snapshot()
    else:
        assert frame["type"] == "Failed"
        assert frame["code"] == "node_execution_error"
        assert frame["message"] == "当前适配器没有指标"
    assert not store.path.exists()
    for sample in (*secrets, *secrets.values(), "sk-", "@", config.node_token):
        assert sample not in raw
        assert sample not in caplog.text
