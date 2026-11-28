import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node.adapters.codex import CodexAdapter
from agent_node.adapters.jsonrpc import JsonRpcError
from agent_node.adapters.opencode import OpenCodeAdapter
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon, _redact_config


@pytest.fixture
def codex_rpc(tmp_path, monkeypatch):
    adapter = CodexAdapter((tmp_path,))
    call = AsyncMock()
    monkeypatch.setattr(adapter, "_ensure_proc", AsyncMock(return_value=SimpleNamespace(call=call)))
    return adapter, call


def test_codex_list_skills_flattens_cwds(codex_rpc):
    adapter, call = codex_rpc
    cwds = ["/one", "/two"]
    call.return_value = {"data": [
        {"cwd": "/one", "skills": [
            {"name": "alpha", "description": "First", "path": "/one/SKILL.md",
             "scope": "repo", "enabled": True, "pluginId": "plugin",
             "interface": {"displayName": "Alpha skill"}},
            {"description": "Missing name"},
            None,
        ]},
        None,
        {"cwd": "/broken", "skills": {}},
        {"cwd": "/two", "skills": [
            {"name": "beta", "description": "Second", "enabled": False, "interface": "invalid"},
        ]},
    ]}

    assert asyncio.run(adapter.list_skills(cwds=cwds, force_reload=True)) == [
        {"id": "/one/SKILL.md", "name": "alpha", "title": "Alpha skill", "description": "First",
         "source": "repo", "path": "/one/SKILL.md", "enabled": True, "pluginId": "plugin", "cwd": "/one"},
        {"id": "/two:beta", "name": "beta", "title": "beta", "description": "Second",
         "source": "user", "path": None, "enabled": False, "pluginId": None, "cwd": "/two"},
    ]
    call.assert_awaited_once_with("skills/list", {"cwds": cwds, "forceReload": True}, timeout=15)


@pytest.mark.parametrize("result", [None, {}, {"data": {}}, {"data": []}])
def test_codex_list_skills_handles_empty_and_invalid_responses(codex_rpc, result):
    adapter, call = codex_rpc
    call.return_value = result

    assert asyncio.run(adapter.list_skills()) == []
    call.assert_awaited_once_with("skills/list", {"cwds": [], "forceReload": False}, timeout=15)


@pytest.mark.parametrize(("error", "message"), [
    (JsonRpcError(-32601, "Method not found"), "is not supported"),
    (TimeoutError(), "timed out"),
])
def test_codex_list_skills_handles_unavailable_rpc(codex_rpc, caplog, error, message):
    adapter, call = codex_rpc
    call.side_effect = error

    with caplog.at_level("DEBUG", logger="agent_node.adapters.codex"):
        assert asyncio.run(adapter.list_skills()) == []
    assert f"Codex skills/list {message}" in caplog.messages


def test_codex_read_config_preserves_config_and_layers(codex_rpc):
    adapter, call = codex_rpc
    result = {"config": {"model": "x", "apiKey": "test-value"}, "layers": [{"name": "user"}]}
    call.return_value = result

    assert asyncio.run(adapter.read_config()) == result
    call.assert_awaited_once_with("config/read", {}, timeout=15)


@pytest.mark.parametrize(("result", "expected"), [
    ({"config": {}}, {"config": {}, "layers": []}),
    ({"layers": []}, None),
    ([], None),
])
def test_codex_read_config_handles_missing_fields(codex_rpc, result, expected):
    adapter, call = codex_rpc
    call.return_value = result

    assert asyncio.run(adapter.read_config()) == expected


@pytest.mark.parametrize("error", [JsonRpcError(-32601, "Method not found"), TimeoutError()])
def test_codex_read_config_handles_unavailable_rpc(codex_rpc, error):
    adapter, call = codex_rpc
    call.side_effect = error

    assert asyncio.run(adapter.read_config()) is None


@pytest.mark.parametrize(("prefix", "directory_key"), [
    ("", "directory"),
    ("/api", "location[directory]"),
], ids=["v1", "v2"])
def test_opencode_list_skills_uses_versioned_route(tmp_path, monkeypatch, prefix, directory_key):
    rows = [
        {"name": "alpha", "description": "First", "location": "/skills/alpha/SKILL.md", "content": "body"},
        {"name": "beta", "description": "Second", "content": "body"},
    ]

    def respond(request):
        assert request.method == "GET"
        if request.url.path == "/api/info":
            return httpx.Response(200, json={"version": "2.0.0"}) if prefix else httpx.Response(404)
        assert request.url.path == f"{prefix}/skill"
        assert dict(request.url.params) == {directory_key: str(tmp_path)}
        data = {"location": {"directory": str(tmp_path)}, "data": rows} if prefix else rows
        return httpx.Response(200, json=data)

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))
    monkeypatch.setattr(adapter, "_default_cwd", tmp_path, raising=False)

    assert asyncio.run(adapter.list_skills()) == [
        {"id": "/skills/alpha/SKILL.md", "name": "alpha", "title": "alpha", "description": "First",
         "source": "user", "path": "/skills/alpha/SKILL.md", "enabled": True, "pluginId": None, "cwd": ""},
        {"id": "beta", "name": "beta", "title": "beta", "description": "Second",
         "source": "user", "path": None, "enabled": True, "pluginId": None, "cwd": ""},
    ]


@pytest.mark.parametrize("response", [
    httpx.Response(200, json=[]),
    httpx.Response(200, html="<html>"),
    httpx.Response(404),
    httpx.Response(405),
    httpx.Response(501),
    httpx.Response(500),
], ids=["empty", "html", "404", "405", "501", "500"])
def test_opencode_list_skills_handles_optional_responses(tmp_path, response):
    def respond(request):
        assert request.method == "GET"
        if request.url.path == "/api/info":
            return httpx.Response(404)
        assert request.url.path == "/skill"
        assert request.url.params.get("directory") == str(tmp_path)
        return response

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))

    if response.status_code == 500:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            asyncio.run(adapter.list_skills())
        assert exc.value.response.status_code == 500
    else:
        assert asyncio.run(adapter.list_skills()) == []


@pytest.mark.parametrize(("response", "expected"), [
    (httpx.Response(200, json={"model": "x"}), {"model": "x"}),
    (httpx.Response(200, json=[]), None),
    (httpx.Response(200, html="<html>"), None),
    (httpx.Response(404), None),
], ids=["config", "non-object", "html", "404"])
def test_opencode_read_config_uses_config_route(tmp_path, monkeypatch, response, expected):
    def respond(request):
        assert request.method == "GET"
        assert request.url.path == "/config"
        assert dict(request.url.params) == {"directory": str(tmp_path)}
        return response

    adapter = OpenCodeAdapter((tmp_path,), transport=httpx.MockTransport(respond))
    monkeypatch.setattr(adapter, "_default_cwd", tmp_path, raising=False)

    assert asyncio.run(adapter.read_config()) == expected


@pytest.fixture
def provider_command(tmp_path):
    config = NodeConfig(
        core_url="http://127.0.0.1:48197",
        node_token="test-node-token",
        allowed_roots=(tmp_path,),
        direct=DirectTransferConfig(enabled=False),
    )
    adapter = SimpleNamespace()
    daemon = AgentNodeDaemon(config, adapters={"codex": adapter}, staging_dir=tmp_path / "stage")

    def command(name):
        ws = SimpleNamespace(send=AsyncMock())
        asyncio.run(daemon.handle_command(ws, {"type": name, "provider": "codex", "requestId": "req-1"}))
        ws.send.assert_awaited_once()
        return json.loads(ws.send.await_args.args[0])

    return adapter, command


def test_daemon_lists_native_skills(provider_command):
    adapter, command = provider_command
    skills = [{"name": "alpha"}]
    adapter.list_skills = AsyncMock(return_value=skills)

    assert command("provider.skills.list") == {
        "type": "ProviderSkillsSnapshot", "provider": "codex", "requestId": "req-1", "skills": skills,
    }
    adapter.list_skills.assert_awaited_once_with()


def test_daemon_redacts_native_config_snapshot(provider_command):
    adapter, command = provider_command
    config = {"apiKey": "sk-xxx", "nested": {"token": "t"}, "model": "m"}
    adapter.read_config = AsyncMock(return_value=config)

    assert command("provider.config.read") == {
        "type": "ProviderConfigSnapshot", "provider": "codex", "requestId": "req-1",
        "config": {"apiKey": "[REDACTED]", "nested": {"token": "[REDACTED]"}, "model": "m"},
    }
    adapter.read_config.assert_awaited_once_with()
    assert config == {"apiKey": "sk-xxx", "nested": {"token": "t"}, "model": "m"}


@pytest.mark.parametrize(("name", "method", "message"), [
    ("provider.skills.list", None, "当前适配器不支持原生 skills"),
    ("provider.config.read", None, "当前适配器不支持原生 config"),
    ("provider.config.read", "read_config", "上游未返回配置"),
])
def test_daemon_reports_unavailable_native_reads(provider_command, name, method, message):
    adapter, command = provider_command
    if method is not None:
        setattr(adapter, method, AsyncMock(return_value=None))

    assert command(name) == {
        "type": "Failed", "code": "node_execution_error", "provider": "codex",
        "sessionId": None, "requestId": "req-1", "message": message,
    }


def test_redact_config_handles_lists_other_types_and_cycles():
    cycle = []
    cycle.append(cycle)
    config = {
        "entries": [{"Authorization": {"raw": "secret"}}, "text", 2, True, None, 1.5],
        "custom": b"x" * 600,
        "cycle": cycle,
    }

    assert _redact_config(config) == {
        "entries": [{"Authorization": "[REDACTED]"}, "text", 2, True, None, "1.5"],
        "custom": str(config["custom"])[:500],
        "cycle": [[[[[[["[REDACTED]"]]]]]]],
    }
