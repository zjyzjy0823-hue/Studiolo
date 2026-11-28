import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_node.adapters.codex import CodexAdapter
from agent_node.adapters.jsonrpc import JsonRpcError
from agent_node.adapters.mock import MockAdapter
from agent_node.adapters.opencode import OpenCodeAdapter
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon


@pytest.fixture
def codex_fork(tmp_path, monkeypatch):
    adapter = CodexAdapter((tmp_path,))
    call = AsyncMock()
    monkeypatch.setattr(adapter, "_ensure_proc", AsyncMock(return_value=Mock(call=call)))
    return adapter, call


def test_codex_fork_sends_turn_and_name(codex_fork):
    adapter, call = codex_fork
    call.return_value = {"thread": {"id": "thr-new", "name": "Upstream Title", "cwd": "/tmp/repo"}}

    assert asyncio.run(adapter.fork_session(session_id="thr-old", last_turn_id="turn-1", name="Branch")) == {
        "sessionId": "thr-new", "provider": "codex", "sourceSessionId": "thr-old",
        "title": "Branch", "cwd": "/tmp/repo",
    }
    call.assert_awaited_once_with("thread/fork", {
        "threadId": "thr-old", "excludeTurns": True, "lastTurnId": "turn-1", "name": "Branch",
    }, timeout=30)


@pytest.mark.parametrize("result, title", [
    ({"thread": {"id": "thr-new", "name": "Saved Title"}}, "Saved Title"),
    ({"threadId": "thr-new"}, "thr-new"),
    ({"id": "thr-new"}, "thr-new"),
])
def test_codex_fork_result_variants(codex_fork, result, title):
    adapter, call = codex_fork
    call.return_value = result

    assert asyncio.run(adapter.fork_session(session_id="thr-old")) == {
        "sessionId": "thr-new", "provider": "codex", "sourceSessionId": "thr-old",
        "title": title, "cwd": None,
    }
    call.assert_awaited_once_with("thread/fork", {"threadId": "thr-old", "excludeTurns": True}, timeout=30)


def test_codex_fork_without_id(codex_fork):
    adapter, call = codex_fork
    call.return_value = {"thread": {"name": "Branch"}}

    assert asyncio.run(adapter.fork_session(session_id="thr-old")) is None


@pytest.mark.parametrize("error", [JsonRpcError(-32601, "Method not found"), TimeoutError()])
def test_codex_fork_unavailable(codex_fork, error):
    adapter, call = codex_fork
    call.side_effect = error

    assert asyncio.run(adapter.fork_session(session_id="thr-old")) is None


def test_codex_fork_propagates_other_rpc_errors(codex_fork):
    adapter, call = codex_fork
    call.side_effect = JsonRpcError(-32602, "Invalid params")

    with pytest.raises(JsonRpcError, match="Invalid params"):
        asyncio.run(adapter.fork_session(session_id="thr-old"))


@pytest.fixture
def opencode_1_fork(tmp_path):
    directory = str(tmp_path.resolve())

    def make_adapter(fork_response):
        def respond(request):
            if request.url.path == "/api/info":
                assert request.method == "GET"
                return httpx.Response(404)
            if request.url.path == "/session/ses-old":
                assert request.method == "GET"
                return httpx.Response(200, json={"id": "ses-old", "directory": directory})
            assert request.method == "POST"
            assert request.url.path == "/session/ses-old/fork"
            assert dict(request.url.params) == {"directory": directory}
            return fork_response(request)

        return OpenCodeAdapter((tmp_path,), serve_url="http://opencode.test", transport=httpx.MockTransport(respond))

    return make_adapter, directory


def test_opencode_1_fork_sends_message_id(opencode_1_fork):
    make_adapter, directory = opencode_1_fork

    def respond(request):
        assert json.loads(request.content) == {"messageID": "msg-1"}
        return httpx.Response(200, json={"id": "ses-new", "title": "Branch"})

    adapter = make_adapter(respond)
    assert asyncio.run(adapter.fork_session(session_id="ses-old", message_id="msg-1", name="Local Title")) == {
        "sessionId": "ses-new", "provider": "opencode", "sourceSessionId": "ses-old",
        "title": "Branch", "cwd": directory,
    }


def test_opencode_1_fork_without_message_id_uses_returned_directory(opencode_1_fork):
    make_adapter, directory = opencode_1_fork
    fork_directory = f"{directory}/fork"

    def respond(request):
        assert json.loads(request.content) == {}
        return httpx.Response(200, json={"id": "ses-new", "directory": fork_directory})

    adapter = make_adapter(respond)
    assert asyncio.run(adapter.fork_session(session_id="ses-old", name="Local Title")) == {
        "sessionId": "ses-new", "provider": "opencode", "sourceSessionId": "ses-old",
        "title": "Local Title", "cwd": fork_directory,
    }


@pytest.mark.parametrize("status", [404, 405, 501, 200])
def test_opencode_1_fork_unavailable(opencode_1_fork, status):
    make_adapter, _ = opencode_1_fork
    adapter = make_adapter(lambda request: httpx.Response(status, headers={"content-type": "text/html"}, text="<html>"))

    assert asyncio.run(adapter.fork_session(session_id="ses-old")) is None


def test_opencode_1_fork_propagates_other_http_errors(opencode_1_fork):
    make_adapter, _ = opencode_1_fork
    adapter = make_adapter(lambda request: httpx.Response(500))

    with pytest.raises(httpx.HTTPStatusError) as exc:
        asyncio.run(adapter.fork_session(session_id="ses-old"))
    assert exc.value.response.status_code == 500


def test_opencode_2_fork_does_not_post(tmp_path):
    def respond(request):
        assert request.method == "GET"
        assert request.url.path == "/api/info"
        return httpx.Response(200, json={"version": "2.0.0"})

    adapter = OpenCodeAdapter((tmp_path,), serve_url="http://opencode.test", transport=httpx.MockTransport(respond))

    assert asyncio.run(adapter.fork_session(session_id="ses-old")) is None


def run_daemon_fork(tmp_path, adapter, provider, **fields):
    config = NodeConfig(
        core_url="http://127.0.0.1:48197", node_token="test-node-token",
        allowed_roots=(tmp_path,), direct=DirectTransferConfig(enabled=False),
    )
    daemon = AgentNodeDaemon(config, adapters={provider: adapter}, staging_dir=tmp_path / "stage")
    ws = Mock(send=AsyncMock())
    asyncio.run(daemon.handle_command(ws, {
        "type": "session.fork", "provider": provider, "requestId": "fork-1", **fields,
    }))
    ws.send.assert_awaited_once()
    return daemon, json.loads(ws.send.await_args.args[0])


@pytest.mark.parametrize("provider, anchor, with_cwd", [
    ("codex", {"last_turn_id": "turn-1"}, True),
    ("opencode", {"message_id": "msg-1"}, False),
])
def test_daemon_fork_sends_metadata(tmp_path, monkeypatch, provider, anchor, with_cwd):
    monkeypatch.setattr("agent_node.daemon.current_session_ref", lambda cwd: "main")
    monkeypatch.setattr("agent_node.daemon.project_identity", lambda cwd, roots: {"projectName": "Repo"})
    cwd = str(tmp_path.resolve()) if with_cwd else None
    adapter = MockAdapter((tmp_path,))
    fork = AsyncMock(return_value={"sessionId": "session-new", "title": "Branch", "cwd": cwd})
    monkeypatch.setattr(adapter, "fork_session", fork, raising=False)

    daemon, response = run_daemon_fork(
        tmp_path, adapter, provider, sessionId="session-old", lastTurnId="turn-1", messageId="msg-1", title="Branch",
    )

    fork.assert_awaited_once_with(session_id="session-old", name="Branch", **anchor)
    checkout = {"projectDirectory": cwd, "projectName": "Repo", "branch": "main"} if with_cwd else {}
    assert response == {
        "type": "SessionForked", "provider": provider, "sourceSessionId": "session-old",
        "sessionId": "session-new", "title": "Branch", "cwd": cwd, "requestId": "fork-1", **checkout,
    }
    assert daemon._session_cwds == ({(provider, "session-new"): tmp_path.resolve()} if with_cwd else {})


@pytest.mark.parametrize("session_id, supported, message", [
    ("", True, "缺少会话 ID"),
    ("session-old", False, "当前适配器不支持原生 fork"),
    ("session-old", True, "上游未接受 fork（可能版本不支持或会话不存在）"),
])
def test_daemon_fork_failure(tmp_path, monkeypatch, session_id, supported, message):
    adapter = MockAdapter((tmp_path,))
    fork = AsyncMock(return_value=None)
    if supported:
        monkeypatch.setattr(adapter, "fork_session", fork, raising=False)

    _, response = run_daemon_fork(tmp_path, adapter, "codex", sessionId=session_id)

    assert response == {
        "type": "Failed", "provider": "codex", "sessionId": session_id, "requestId": "fork-1",
        "code": "node_execution_error", "message": message,
    }
    if supported and session_id:
        fork.assert_awaited_once_with(session_id=session_id, name=None, last_turn_id=None)
    else:
        fork.assert_not_awaited()
