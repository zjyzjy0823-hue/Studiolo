import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_node.adapters.codex import CodexAdapter
from agent_node.adapters.jsonrpc import JsonRpcError
from agent_node.adapters.opencode import OpenCodeAdapter
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon


@pytest.fixture
def codex_rpc(tmp_path, monkeypatch):
    adapter = CodexAdapter((tmp_path,))
    call = AsyncMock()
    monkeypatch.setattr(adapter, "_ensure_proc", AsyncMock(return_value=SimpleNamespace(call=call)))
    return adapter, call


def test_codex_read_account_only_returns_safe_fields(codex_rpc):
    adapter, call = codex_rpc
    account = {
        "type": "chatgpt", "email": "user@example.test", "planType": "plus", "workspaceName": "Example",
    }
    call.return_value = {
        "account": {**account, "userId": "u-1", "workspaceRouting": {"id": "w-1"},
                    "accessToken": "test-token", "apiKey": "test-key"},
        "requiresOpenaiAuth": True,
    }

    assert asyncio.run(adapter.read_account()) == account
    call.assert_awaited_once_with("account/read", {}, timeout=10)


@pytest.mark.parametrize("result", [[], {}, {"account": None}, {"account": []}, {"account": {"email": {}}}])
def test_codex_read_account_rejects_bad_responses(codex_rpc, result):
    adapter, call = codex_rpc
    call.return_value = result

    assert asyncio.run(adapter.read_account()) is None


@pytest.mark.parametrize("method", ["read_account", "read_usage"])
@pytest.mark.parametrize("error", [JsonRpcError(-32601, "Method not found"), TimeoutError()])
def test_codex_account_reads_handle_unavailable_methods(codex_rpc, method, error):
    adapter, call = codex_rpc
    call.side_effect = error

    assert asyncio.run(getattr(adapter, method)()) is None


@pytest.mark.parametrize("method", ["read_account", "read_usage"])
def test_codex_account_reads_propagate_other_rpc_errors(codex_rpc, method):
    adapter, call = codex_rpc
    error = JsonRpcError(-32000, "Upstream error")
    call.side_effect = error

    with pytest.raises(JsonRpcError) as exc:
        asyncio.run(getattr(adapter, method)())
    assert exc.value is error


def test_codex_read_usage_maps_the_last_90_buckets(codex_rpc):
    adapter, call = codex_rpc
    summary = {
        "lifetimeTokens": 123456, "peakDailyTokens": 5000, "longestRunningTurnSec": None,
        "currentStreakDays": 1, "longestStreakDays": 10,
    }
    buckets = [{"startDate": f"2026-{i // 25 + 1:02d}-{i % 25 + 1:02d}", "tokens": i, "token": "test-token"}
               for i in range(100)]
    call.return_value = {"summary": {**summary, "authorization": "test-secret"}, "dailyUsageBuckets": buckets}

    assert asyncio.run(adapter.read_usage()) == {
        "summary": summary,
        "daily": [{"date": row["startDate"], "tokens": row["tokens"]} for row in buckets[10:]],
    }
    call.assert_awaited_once_with("account/usage/read", {}, timeout=10)


@pytest.mark.parametrize("result", [
    {}, {"summary": []}, {"summary": {}, "dailyUsageBuckets": {}},
    {"summary": {}, "dailyUsageBuckets": [{"startDate": "2026-01-01", "tokens": {"apiKey": "test-key"}}]},
])
def test_codex_read_usage_rejects_bad_responses(codex_rpc, result):
    adapter, call = codex_rpc
    call.return_value = result

    assert asyncio.run(adapter.read_usage()) is None


def test_codex_read_usage_accepts_null_buckets(codex_rpc):
    adapter, call = codex_rpc
    call.return_value = {"summary": {"lifetimeTokens": None}, "dailyUsageBuckets": None}

    assert asyncio.run(adapter.read_usage()) == {"summary": {"lifetimeTokens": None}, "daily": []}


@pytest.fixture
def provider_catalog():
    return {
        "all": [{"id": "example", "key": "test-key", "models": {}}, {"name": "Missing ID"}, {"id": "other"}],
        "connected": ["example", 42],
        "default": {"example": "model-a"},
    }


@pytest.mark.parametrize("auth_status", [200, 404, 500])
def test_opencode_read_auth_status_v1(tmp_path, monkeypatch, provider_catalog, auth_status):
    cwd = tmp_path / "workspace"
    paths = []

    def respond(request):
        assert request.method == "GET"
        paths.append(request.url.path)
        if request.url.path == "/api/info":
            return httpx.Response(404)
        assert dict(request.url.params) == {"directory": str(cwd)}
        if request.url.path == "/provider":
            return httpx.Response(200, json=provider_catalog)
        assert request.url.path == "/provider/auth"
        if auth_status != 200:
            return httpx.Response(auth_status)
        return httpx.Response(200, json={
            "example": [
                {"type": "oauth", "label": "Sign in", "name": "browser", "token": "test-token", "prompts": []},
                {"type": "api", "label": 123, "name": None, "apiKey": "test-key"},
                None,
            ],
            "other": {"cookie": "test-cookie"},
        })

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))
    monkeypatch.setattr(adapter, "_default_cwd", cwd, raising=False)

    assert asyncio.run(adapter.read_auth_status()) == {
        "providers": ["example", "other"], "connected": ["example"], "default": {"example": "model-a"},
        "authMethods": {"example": [
            {"type": "oauth", "label": "Sign in", "name": "browser"}, {"type": "api"},
        ]} if auth_status == 200 else {},
    }
    assert paths == ["/api/info", "/provider", "/provider/auth"]


@pytest.mark.parametrize("auth_fallback", [False, True])
def test_opencode_read_auth_status_v2(tmp_path, auth_fallback):
    paths = []

    def respond(request):
        assert request.method == "GET"
        path = request.url.path
        paths.append(path)
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"})
        directory_key = "location[directory]" if path.startswith("/api/") else "directory"
        assert dict(request.url.params) == {directory_key: str(tmp_path)}
        if path == "/api/provider":
            return httpx.Response(200, json={
                "location": {"directory": str(tmp_path)},
                "data": [{"id": "example", "api": {"authorization": "test-secret"}}],
            })
        if auth_fallback and path == "/api/provider/auth":
            return httpx.Response(404)
        assert path == ("/provider/auth" if auth_fallback else "/api/provider/auth")
        return httpx.Response(200, json={"example": [{"type": "api"}]})

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))

    assert asyncio.run(adapter.read_auth_status()) == {
        "providers": ["example"], "connected": [], "default": {}, "authMethods": {"example": [{"type": "api"}]},
    }
    assert paths == ["/api/info", "/api/provider", "/api/provider/auth"] + (["/provider/auth"] if auth_fallback else [])


@pytest.mark.parametrize("provider_found", [False, True])
def test_opencode_read_auth_status_v2_falls_back_on_provider_failure(tmp_path, provider_catalog, provider_found):
    paths = []

    def respond(request):
        path = request.url.path
        paths.append(path)
        if path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"})
        if path == "/api/provider":
            raise httpx.ReadTimeout("test timeout", request=request)
        if path == "/provider" and provider_found:
            assert request.url.params["directory"] == str(tmp_path)
            return httpx.Response(200, json=provider_catalog)
        return httpx.Response(404)

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))
    result = asyncio.run(adapter.read_auth_status())

    if provider_found:
        assert result == {"providers": ["example", "other"], "connected": ["example"],
                          "default": {"example": "model-a"}, "authMethods": {}}
        assert paths == ["/api/info", "/api/provider", "/provider", "/api/provider/auth", "/provider/auth"]
    else:
        assert result is None
        assert paths == ["/api/info", "/api/provider", "/provider"]


def test_opencode_read_auth_status_v1_returns_none_without_providers(tmp_path):
    paths = []

    def respond(request):
        paths.append(request.url.path)
        return httpx.Response(404)

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))

    assert asyncio.run(adapter.read_auth_status()) is None
    assert paths == ["/api/info", "/provider"]


@pytest.mark.parametrize(("proc", "running", "pid"), [
    (None, False, None),
    (SimpleNamespace(returncode=None, pid=123), True, 123),
    (SimpleNamespace(returncode=0, pid=123), False, None),
], ids=["unmanaged", "running", "exited"])
def test_opencode_service_status(tmp_path, monkeypatch, proc, running, pid):
    adapter = OpenCodeAdapter((tmp_path,), serve_url="http://opencode.test", auto_start=True, password="test-secret")
    monkeypatch.setattr(adapter, "_managed_proc", proc)

    assert adapter.service_status() == {
        "serveUrl": "http://opencode.test", "autoStart": True, "managed": proc is not None,
        "running": running, "pid": pid,
    }


def test_opencode_service_status_strips_url_credentials(tmp_path):
    adapter = OpenCodeAdapter((tmp_path,), serve_url="https://user:pw@opencode.test:4096/base?token=secret#key")

    assert adapter.service_status()["serveUrl"] == "https://opencode.test:4096/base"


@pytest.fixture
def provider_command(tmp_path):
    config = NodeConfig(
        core_url="http://127.0.0.1:48197",
        node_token="test-node-token",
        allowed_roots=(tmp_path,),
        direct=DirectTransferConfig(enabled=False),
    )
    adapters = {"codex": SimpleNamespace(), "opencode": SimpleNamespace()}
    daemon = AgentNodeDaemon(config, adapters=adapters, staging_dir=tmp_path / "stage")

    def command(name, provider):
        ws = SimpleNamespace(send=AsyncMock())
        asyncio.run(daemon.handle_command(ws, {"type": name, "provider": provider, "requestId": "req-1"}))
        ws.send.assert_awaited_once()
        return json.loads(ws.send.await_args.args[0])

    return adapters, command


@pytest.fixture(params=[
    ("codex", "provider.account.read", "read_account", "ProviderAccountSnapshot", "account",
     {"type": "apiKey", "email": None, "planType": None, "workspaceName": None}, "账号信息"),
    ("codex", "provider.usage.read", "read_usage", "ProviderUsageSnapshot", "usage",
     {"summary": {"lifetimeTokens": 42}, "daily": [{"date": "2026-01-01", "tokens": 42}]}, "用量信息"),
    ("opencode", "provider.auth.read", "read_auth_status", "ProviderAuthSnapshot", "auth",
     {"providers": ["example"], "connected": [], "default": {}, "authMethods": {}}, "认证状态"),
    ("opencode", "provider.service.status", "service_status", "ProviderServiceSnapshot", "service",
     {"serveUrl": "http://opencode.test", "autoStart": False, "managed": False, "running": False, "pid": None},
     "服务状态"),
], ids=["account", "usage", "auth", "service"])
def provider_read(request):
    return request.param


def test_daemon_returns_provider_snapshots(provider_command, provider_read):
    adapters, command = provider_command
    provider, name, method, frame_type, field, result, _ = provider_read
    mock_type = Mock if method == "service_status" else AsyncMock
    read = mock_type(return_value=result)
    setattr(adapters[provider], method, read)

    assert command(name, provider) == {
        "type": frame_type, "provider": provider, "requestId": "req-1", field: result,
    }
    if isinstance(read, AsyncMock):
        read.assert_awaited_once_with()
    else:
        read.assert_called_once_with()


@pytest.mark.parametrize("failure", ["missing", "empty", "error"])
def test_daemon_reports_provider_read_failures(provider_command, provider_read, failure):
    adapters, command = provider_command
    provider, name, method, _, _, _, label = provider_read
    mock_type = Mock if method == "service_status" else AsyncMock
    if failure == "empty":
        setattr(adapters[provider], method, mock_type(return_value=None))
    elif failure == "error":
        setattr(adapters[provider], method, mock_type(side_effect=JsonRpcError(-32000, "token=test-secret")))
    messages = {"missing": f"当前适配器不支持{label}", "empty": f"上游未返回{label}", "error": f"上游读取{label}失败"}

    assert command(name, provider) == {
        "type": "Failed", "code": "node_execution_error", "provider": provider,
        "sessionId": None, "requestId": "req-1", "message": messages[failure],
    }
