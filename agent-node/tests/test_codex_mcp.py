import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from agent_node.adapters import codex
from agent_node.adapters.base import AdapterProbe
from agent_node.adapters.codex import CodexAdapter
from agent_node.adapters.jsonrpc import JsonRpcError


@pytest.fixture
def codex_mcp(tmp_path, monkeypatch):
    adapter = CodexAdapter((tmp_path,))
    proc = Mock(call=AsyncMock())
    monkeypatch.setattr(adapter, "_ensure_proc", AsyncMock(return_value=proc))
    return adapter, proc.call


def test_codex_probe_advertises_mcp(tmp_path, monkeypatch):
    def probe_cli_binary(provider, command, capabilities):
        return AdapterProbe(provider, "codex-cli 0.171.0", "ready", capabilities)

    monkeypatch.setattr(codex, "probe_cli_binary", probe_cli_binary)
    probe = asyncio.run(CodexAdapter((tmp_path,)).probe())

    assert "mcp" in probe.capabilities


def test_codex_mcp_normalizes_server_status_and_tools(codex_mcp):
    adapter, call = codex_mcp
    call.return_value = {"data": [
        {"name": "tool-server", "runtimeStatus": "ready", "tools": {"z_tool": {}, "a_tool": {}}},
        {"name": "resource-server", "runtimeStatus": None, "resources": [{"uri": "test://item"}]},
    ]}

    assert asyncio.run(adapter.list_mcp_servers()) == [
        {"name": "tool-server", "status": "ready", "tools": ["a_tool", "z_tool"]},
        {"name": "resource-server", "status": "available"},
    ]
    call.assert_awaited_once_with("mcpServerStatus/list", {"detail": "full"}, timeout=10)


def test_codex_mcp_maps_string_and_object_errors(codex_mcp):
    adapter, call = codex_mcp
    message = "服务不可用" * 70
    call.return_value = {"data": [
        {"name": "string-error", "toolsError": message},
        {"name": "object-error", "toolsError": {"message": message}},
    ]}

    assert asyncio.run(adapter.list_mcp_servers()) == [
        {"name": "string-error", "status": "unknown", "error": message},
        {"name": "object-error", "status": "unknown", "error": ('{"message": "' + message)[:300]},
    ]


@pytest.mark.parametrize("result", [{"data": []}, {}, {"data": {}}, None])
def test_codex_mcp_returns_no_servers_for_empty_or_invalid_data(codex_mcp, result):
    adapter, call = codex_mcp
    call.return_value = result

    assert asyncio.run(adapter.list_mcp_servers()) == []


@pytest.mark.parametrize("error", [
    JsonRpcError(-32601, "Method not found"),
    TimeoutError(),
    json.JSONDecodeError("Invalid JSON", "", 0),
])
def test_codex_mcp_logs_and_returns_no_servers_on_rpc_failure(codex_mcp, caplog, error):
    adapter, call = codex_mcp
    call.side_effect = error

    with caplog.at_level("DEBUG", logger="agent_node.adapters.codex"):
        assert asyncio.run(adapter.list_mcp_servers()) == []

    assert "Codex MCP status lookup failed" in caplog.text


def test_codex_mcp_skips_invalid_rows_and_filters_tool_lists(codex_mcp):
    adapter, call = codex_mcp
    call.return_value = {"data": [
        None,
        "ignored",
        {"name": ""},
        {"name": "", "serverName": "legacy", "runtimeStatus": "", "tools": ["z_tool", 1, "a_tool"]},
        {"name": "empty", "runtimeStatus": {}, "tools": [], "resources": [], "toolsError": 42},
    ]}

    assert asyncio.run(adapter.list_mcp_servers()) == [
        {"name": "legacy", "status": "available", "tools": ["z_tool", "a_tool"]},
        {"name": "empty", "status": "unknown", "tools": []},
    ]
