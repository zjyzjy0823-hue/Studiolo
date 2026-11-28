import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_node.adapters import codex
from agent_node.adapters.codex_server_requests import UnsupportedServerRequest
from agent_node.adapters.opencode import OpenCodeAdapter


SESSION = "ses-chaos"
SESSION_PATH = f"/api/session/{SESSION}"
HTML = "<html><body>Fallback page</body></html>"


@pytest.fixture
def opencode(tmp_path):
    responses = {
        ("GET", "/api/info"): httpx.Response(200, json={"version": "2.0.0"}),
        ("GET", SESSION_PATH): httpx.Response(200, json={"id": SESSION, "directory": str(tmp_path)}),
        ("POST", f"{SESSION_PATH}/prompt"): httpx.Response(204),
    }

    def respond(request):
        return responses[request.method, request.url.path]

    adapter = OpenCodeAdapter((tmp_path,), serve_url="http://opencode.test", transport=httpx.MockTransport(respond))
    return adapter, responses


@pytest.mark.parametrize("params", [{"threadId": "t", "itemId": "i", "command": "echo"}, {}])
def test_codex_declines_approval_without_active_turn(tmp_path, params):
    async def run():
        adapter = codex.CodexAdapter((tmp_path,))
        result = await asyncio.wait_for(
            adapter._on_server_request("item/commandExecution/requestApproval", params), timeout=1,
        )
        assert result == {"decision": "decline"}

    asyncio.run(run())


def test_codex_unknown_server_request_finishes(tmp_path):
    async def run():
        adapter = codex.CodexAdapter((tmp_path,))
        with pytest.raises(UnsupportedServerRequest) as exc:
            await asyncio.wait_for(adapter._on_server_request("unknown/method", {}), timeout=1)
        assert exc.value.code == -32601
        assert await asyncio.wait_for(
            adapter._on_server_request("unknown/method", {"isBlocking": False}), timeout=1,
        ) is None

    asyncio.run(run())


def test_codex_initialize_timeout_stops_process(tmp_path, monkeypatch):
    proc = Mock(spec=codex.StdioJsonRpcProcess)
    proc.start.return_value = True
    proc.call.side_effect = TimeoutError
    monkeypatch.setattr(codex, "StdioJsonRpcProcess", Mock(return_value=proc))

    async def run():
        adapter = codex.CodexAdapter((tmp_path,))
        with pytest.raises(RuntimeError, match="^Codex app-server initialize timed out$"):
            await asyncio.wait_for(adapter._ensure_proc(), timeout=1)
        proc.start.assert_awaited_once_with()
        proc.call.assert_awaited_once()
        assert proc.call.await_args.args[0] == "initialize"
        proc.stop.assert_awaited_once_with()
        assert adapter._proc is None

    asyncio.run(run())


def test_opencode_v2_event_stream_500_fails_before_prompt(opencode):
    adapter, responses = opencode
    responses["GET", "/api/event"] = httpx.Response(500)
    emit = AsyncMock()
    posted = []

    def respond(request):
        posted.append((request.method, request.url.path))
        return responses[request.method, request.url.path]

    adapter._transport = httpx.MockTransport(respond)

    async def run():
        await asyncio.wait_for(adapter.send_prompt(
            session_id=SESSION, text="hello", request_id="req-1", emit=emit, request_approval=AsyncMock(),
        ), timeout=1)

    asyncio.run(run())
    assert [call.args[0]["type"] for call in emit.await_args_list] == ["Accepted", "Failed"]
    assert emit.await_args_list[-1].args[0]["code"] == "upstream_error"
    assert ("POST", f"{SESSION_PATH}/prompt") not in posted


def test_opencode_html_info_falls_back_to_v2_global_health(opencode):
    adapter, responses = opencode
    responses["GET", "/api/info"] = httpx.Response(200, text=HTML, headers={"content-type": "text/html"})
    responses["GET", "/global/health"] = httpx.Response(200, json={"healthy": True, "version": "2.0.0"})

    probe = asyncio.run(adapter.probe())
    assert probe.version == "opencode-2.x"
    assert probe.status == "ready"


def test_opencode_html_history_has_no_terminal_event(opencode):
    adapter, responses = opencode
    responses["GET", f"{SESSION_PATH}/history"] = httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    async def run():
        async with adapter._client() as client:
            assert await adapter._reconcile_v2_terminal(client, session_id=SESSION, after=None) is None

    asyncio.run(run())


def test_opencode_v2_stream_ends_without_terminal_event(opencode):
    adapter, responses = opencode
    responses["GET", "/api/event"] = httpx.Response(200, headers={"content-type": "text/event-stream"})
    responses["GET", f"{SESSION_PATH}/history"] = httpx.Response(200, json={"data": []})
    emit = AsyncMock()

    async def run():
        await asyncio.wait_for(adapter.send_prompt(
            session_id=SESSION, text="hello", request_id="req-1", emit=emit, request_approval=AsyncMock(),
        ), timeout=1)

    asyncio.run(run())
    assert [call.args[0]["type"] for call in emit.await_args_list] == ["Accepted", "Failed"]
    assert emit.await_args.args[0]["code"] == "stream_closed"


def test_opencode_html_skills_and_config_are_absent(opencode):
    adapter, responses = opencode
    for path in ("/api/skill", "/config"):
        responses["GET", path] = httpx.Response(200, text=HTML, headers={"content-type": "text/html"})

    async def run():
        assert await adapter.list_skills() == []
        assert await adapter.read_config() is None

    asyncio.run(run())
